"""What the payment clients really send. Every public function of the Razorpay client, the Stripe client and the settlement
readers is called with made-up values against a transport that records the request: a reading function may send only GET,
and each function in provider_calls_allowlist.MUTATIONS exactly its one listed request, with exactly the listed fields,
fixed values and headers. A public function that is in
neither list fails.

No network and no real key: the transport answers in-process and refuses every request it does not expect. It covers
the clients only; who may call them is checked by test_provider_calls.py."""

import asyncio
import importlib
import inspect
import json
import re
from datetime import UTC, datetime
from urllib.parse import parse_qsl

import httpx
import pytest
from pydantic import SecretStr

from app.ledger import settlement_sync_clients
from app.payments import razorpay, stripe
from app.payments.razorpay import RazorpayAccount, RazorpayClient, ReadOnlyRazorpayClient
from app.payments.stripe import ReadOnlyStripeClient, StripeClient
from tests.security.provider_calls_allowlist import MUTATIONS, PROVIDER_FILES, READS

ACCOUNT = RazorpayAccount("primary", "rzp_test_TESTONLYkey", SecretStr("TEST-ONLY-key-secret"), None)
ORDER, PAYMENT, SESSION, INTENT = "order_TESTONLY1", "pay_TESTONLY1", "cs_TESTONLY1", "pi_TESTONLY1"
SINCE, UNTIL = datetime(2026, 11, 25, tzinfo=UTC), datetime(2026, 12, 3, tzinfo=UTC)
AT = int(SINCE.timestamp())
# what every request carries: the sign-in and what the library adds by itself
USUAL_HEADERS = {"host", "accept", "accept-encoding", "connection", "user-agent", "authorization", "content-length",
                 "content-type"}
_ID = re.compile(r"[a-z]+_TESTONLY[0-9]")

PAID = {"id": PAYMENT, "order_id": ORDER, "status": "captured", "amount": 4000, "currency": "INR"}
PAGE = {"object": "list", "data": [], "has_more": False}
OPEN = {"id": SESSION, "url": "https://pay.example.test/x", "amount_total": 500, "currency": "usd",
        "client_reference_id": "d_1", "status": "open", "payment_status": "unpaid", "payment_intent": INTENT}
ANSWERS = {
    "api.razorpay.com": {
        "POST /v1/orders": {"id": ORDER, "amount": 4000, "currency": "INR", "status": "created"},
        "GET /v1/orders/{}": {"id": ORDER}, "GET /v1/orders/{}/payments": {"items": [PAID]},
        "GET /v1/payments": {"items": [PAID]}, "GET /v1/payments/{}": PAID,
        "GET /v1/payments/{}/refunds": {"items": []}, "GET /v1/refunds": {"items": []}, "GET /v1/disputes": {"items": []},
        "GET /v1/disputes/{}": {"id": "disp_TESTONLY1"},
        "GET /v1/settlements": {"items": [{"id": "setl_TESTONLY1", "created_at": AT, "amount": 1, "status": "processed"}]},
        "GET /v1/settlements/recon/combined": {"items": []},
    },
    "api.stripe.com": {
        "POST /v1/checkout/sessions": OPEN, "POST /v1/checkout/sessions/{}/expire": OPEN | {"status": "expired"},
        "GET /v1/checkout/sessions/{}": OPEN, "GET /v1/payment_intents/{}": {"id": INTENT, "status": "canceled"},
        "GET /v1/checkout/sessions": PAGE, "GET /v1/refunds": PAGE, "GET /v1/disputes": PAGE,
        "GET /v1/charges/{}": {"id": "ch_TESTONLY1"},
        "GET /v1/payouts": PAGE | {"data": [{"id": "po_TESTONLY1", "created": AT, "automatic": True, "amount": 1,
                                             "currency": "usd", "status": "paid"}]},
        "GET /v1/balance_transactions": PAGE,
    },
}


class Recorder(httpx.AsyncBaseTransport):
    def __init__(self, also: tuple[str, ...] = ()) -> None:
        self.sent, self.bodies, self.headers, self.queries, self.also = [], [], [], [], also

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        line = f"{request.method} {_ID.sub('{}', request.url.path)}"
        self.sent.append(line)
        self.bodies.append(body)
        self.headers.append({name.lower() for name in request.headers} - USUAL_HEADERS)
        self.queries.append(request.url.query)
        answers = ANSWERS.get(request.url.host, {})
        assert request.url.scheme == "https" and (line in answers or line in self.also), f"not expected: {line}"
        return httpx.Response(200, json=answers.get(line, {}))


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    async def refuse(*args, **kwargs):
        raise AssertionError("this test never uses the network")
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)


async def _no_sleep(seconds: float) -> None:
    raise AssertionError("nothing is repeated here")


def _razorpay(t):
    return RazorpayClient(transport=t)


def _stripe(t):
    return StripeClient("sk_test_TESTONLYkey", transport=t)


def _razorpay_reader(t):
    return ReadOnlyRazorpayClient(transport=t)


def _stripe_reader(t):
    return ReadOnlyStripeClient("rk_test_TESTONLYkey", transport=t)


async def _all(items) -> list:
    return [item async for item in items]


async def _each_list(t):
    for kind in stripe.LIST_PATHS:
        await _stripe(t).list_created(kind, AT, AT + 60)


R, S = "backend/app/payments/razorpay.py::RazorpayClient.", "backend/app/payments/stripe.py::"
L = "backend/app/ledger/settlement_sync_clients.py::"
RO, SO = "backend/app/payments/razorpay.py::ReadOnlyRazorpayClient.", S + "ReadOnlyStripeClient."
CALLS = {
    R + "create_order": lambda t: _razorpay(t).create_order(ACCOUNT, amount=4000, currency="INR", receipt="r"),
    R + "evidence": lambda t: _razorpay(t).evidence(ACCOUNT, f"/orders/{ORDER}"),
    R + "order_payments": lambda t: _razorpay(t).order_payments(ACCOUNT, ORDER),
    R + "fetch_payment": lambda t: _razorpay(t).fetch_payment(ACCOUNT, PAYMENT),
    R + "captured_payments": lambda t: _razorpay(t).captured_payments(ACCOUNT, AT, AT + 60),
    R + "probe": lambda t: _razorpay(t).probe(ACCOUNT),
    S + "StripeClient.create_session": lambda t: _stripe(t).create_session(
        order_id="d_1", amount=500, currency="USD", description="x", success_url="https://example.test/a",
        cancel_url="https://example.test/b"),
    S + "StripeClient.expire_session": lambda t: _stripe(t).expire_session(SESSION),
    S + "StripeClient.list_created": _each_list,
    S + "StripeClient.retrieve_raw": lambda t: _stripe(t).retrieve_raw("/charges/ch_TESTONLY1"),
    S + "StripeClient.session_state": lambda t: _stripe(t).session_state(SESSION),
    S + "StripeClient.payment_intent_status": lambda t: _stripe(t).payment_intent_status(INTENT),
    RO + "refunds": lambda t: _razorpay_reader(t).refunds(ACCOUNT, AT, AT + 60),
    RO + "disputes": lambda t: _razorpay_reader(t).disputes(ACCOUNT, AT, AT + 60),
    RO + "dated_payment": lambda t: _razorpay_reader(t).dated_payment(ACCOUNT, PAYMENT),
    RO + "dated_refunds": lambda t: _razorpay_reader(t).dated_refunds(ACCOUNT, PAYMENT, 100),
    RO + "dated_dispute": lambda t: _razorpay_reader(t).dated_dispute(ACCOUNT, "disp_TESTONLY1"),
    SO + "dated_session": lambda t: _stripe_reader(t).dated_session(SESSION),
    SO + "dated_intent": lambda t: _stripe_reader(t).dated_intent(INTENT),
    SO + "dated_charge": lambda t: _stripe_reader(t).dated_charge("ch_TESTONLY1"),
    SO + "dated_refunds": lambda t: _stripe_reader(t).dated_refunds(INTENT, 100),
    SO + "dated_disputes": lambda t: _stripe_reader(t).dated_disputes(INTENT, 100),
    S + "StaticCountry.country": lambda t: stripe.StaticCountry("US").country("192.0.2.1"),
    S + "CloudflareCountry.country": lambda t: stripe.CloudflareCountry().country("192.0.2.1"),
    L + "RazorpaySettlementClient.settlements": lambda t: _all(settlement_sync_clients.RazorpaySettlementClient(
        "rzp_test_TESTONLYkey", "TEST-ONLY-secret", transport=t, sleep=_no_sleep).settlements(SINCE, UNTIL)),
    L + "StripeSettlementClient.settlements": lambda t: _all(settlement_sync_clients.StripeSettlementClient(
        "rk_test_TESTONLYkey", transport=t, sleep=_no_sleep).settlements(SINCE, UNTIL)),
}


def public_functions() -> set[str]:
    """Every public function of a client class (one that takes a transport), and every other public async function."""
    found = set()
    for path in PROVIDER_FILES:
        module = importlib.import_module(path.removeprefix("backend/").removesuffix(".py").replace("/", "."))
        own = [v for v in vars(module).values() if getattr(v, "__module__", None) == module.__name__]
        functions = [f for f in own if inspect.isfunction(f) and _waits(f)]
        for cls in filter(inspect.isclass, own):
            client = "transport" in inspect.signature(cls.__init__).parameters or hasattr(cls, "_get")
            functions += [f for _, f in inspect.getmembers(cls, inspect.isfunction) if client or _waits(f)]
        found |= {f"{path}::{f.__qualname__}" for f in functions if not f.__name__.startswith("_")}
    return found


def _waits(function) -> bool:
    return inspect.iscoroutinefunction(function) or inspect.isasyncgenfunction(function)


def fields(body: bytes) -> list[tuple[str, object]]:
    """Every field of a request with its value; a field sent twice is there twice."""
    if body.startswith(b"{"):
        return json.loads(body, object_pairs_hook=list)
    return parse_qsl(body.decode(), keep_blank_values=True, strict_parsing=True) if body else []


def content_problems(name: str, transport: Recorder) -> set[str]:
    """What is wrong with the content of the one request that a listed mutation sent."""
    listed, sent = MUTATIONS[name], fields(transport.bodies[0])
    wrong = {f"field {key}" for key in {key for key, _ in sent} ^ listed["fields"].keys()}
    wrong |= {f"field {key} twice" for key, _ in sent if [k for k, _ in sent].count(key) > 1}
    wrong |= {f"value of {key}" for key, value in sent if listed["fields"].get(key) not in (None, value)}
    wrong |= {f"header {h}" for h in transport.headers[0] ^ {h.lower() for h in listed["headers"]}}
    return wrong | ({"something behind the address"} if transport.queries[0] else set())


def problems(name: str, transport: Recorder | None = None) -> set[str]:
    """What is wrong with the requests of one public function."""
    if name not in MUTATIONS and name not in READS:
        return {"not listed"}
    transport = transport or Recorder()
    failed = set()
    try:
        asyncio.run(CALLS[name](transport))
    except AssertionError:
        failed = {"refused by the transport"}
    if name in MUTATIONS:
        if transport.sent != [MUTATIONS[name]["sent"]]:
            return failed | {"not exactly its request"}
        return failed | content_problems(name, transport)
    return (failed | ({"a reading function sent something else than GET"}
                      if any(not line.startswith("GET ") for line in transport.sent) else set())
            | ({"a reading function sent a content or another header"} if any(transport.bodies) or any(transport.headers)
               else set())
            | ({"reads something else than listed"} if set(transport.sent) != set(READS[name][0]) else set()))


@pytest.mark.parametrize("name", sorted(MUTATIONS.keys() | READS.keys()))
def test_each_listed_function_sends_only_what_is_listed(name):
    assert problems(name) == set()


def test_every_public_function_is_in_exactly_one_list_and_called_here():
    assert public_functions() == MUTATIONS.keys() | READS.keys() == CALLS.keys()
    assert not MUTATIONS.keys() & READS.keys()


@pytest.mark.parametrize("call, line", [
    (lambda t: _razorpay(t).evidence(ACCOUNT, f"/payments/{PAYMENT}/refund"), "GET /v1/payments/{}/refund"),
    (lambda t: _stripe(t).retrieve_raw("/refunds"), "GET /v1/refunds")])
def test_a_function_that_takes_any_path_still_only_reads(call, line):
    transport = Recorder(also=(line,))
    asyncio.run(call(transport))
    assert transport.sent == [line] and transport.bodies == [b""]


# ── made-up changes: each is noticed ──────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("name, method, path, expected", [
    ("fetch_payment", "POST", f"/payments/{PAYMENT}/refund", "a reading function sent something else than GET"),
    ("probe", "GET", "/settlements", "reads something else than listed"),
    ("create_order", "POST", "/payouts", "not exactly its request"),
])
def test_a_changed_request_is_noticed(monkeypatch, name, method, path, expected):
    async def made_up(self, account, *args, **kwargs):
        await self._request(account, method, path)
    monkeypatch.setattr(RazorpayClient, name, made_up)
    # the transport would accept the request, so only the comparison with the list can notice it
    sent = f"{method} /v1{_ID.sub('{}', path)}"
    assert problems(R + name, Recorder(also=(sent,))) >= {expected}
    assert "refused by the transport" not in problems(R + name, Recorder(also=(sent,)))


@pytest.mark.parametrize("client, name, change, expected", [
    ("stripe", "create_session", {"form": {"payment_intent_data[transfer_data][destination]": "acct_1"}},
     {"field payment_intent_data[transfer_data][destination]"}),
    ("stripe", "create_session", {"form": {"mode": "subscription"}}, {"value of mode"}),
    ("stripe", "create_session", {"form": {"payment_method_types[0]": "us_bank_account"}},
     {"value of payment_method_types[0]"}),
    ("stripe", "create_session", {"without": "adaptive_pricing[enabled]"}, {"field adaptive_pricing[enabled]"}),
    ("stripe", "create_session", {"headers": {"Stripe-Account": "acct_1"}}, {"header stripe-account"}),
    ("stripe", "create_session", {"path": "?application_fee_amount=1"}, {"something behind the address"}),
    ("stripe", "expire_session", {"form": {"expand[]": "x"}}, {"field expand[]"}),
    ("stripe", "session_state", {"headers": {"Stripe-Account": "acct_1"}},
     {"a reading function sent a content or another header"}),
    ("razorpay", "create_order", {"form": {"transfers": []}}, {"field transfers"}),
])
def test_a_changed_content_is_noticed(monkeypatch, client, name, change, expected):
    """The method and the address stay as listed; only the content, a header or the part behind the address changes."""
    cls, inner = (StripeClient, "_call") if client == "stripe" else (RazorpayClient, "_exchange")
    once = getattr(cls, inner)

    def changed(content: dict | None) -> dict | None:
        out = {k: v for k, v in ((content or {}) | change.get("form", {})).items() if k != change.get("without")}
        return out or None

    async def stripe_call(self, method, path, form=None, headers=None, *, raw=False):
        return await once(self, method, path + change.get("path", ""), changed(form),
                          (headers or {}) | change.get("headers", {}), raw=raw)

    async def razorpay_exchange(self, account, method, path, *, json=None, params=None):
        return await once(self, account, method, path, json=changed(json), params=params)
    monkeypatch.setattr(cls, inner, stripe_call if client == "stripe" else razorpay_exchange)
    assert problems((S + "StripeClient." if client == "stripe" else R) + name) == expected


def test_a_field_sent_twice_is_noticed():
    transport = Recorder()
    transport.bodies, transport.headers, transport.queries = [b"amount=1&amount=2&currency=INR&receipt=r"], [set()], [b""]
    assert content_problems(R + "create_order", transport) == {"field amount twice"}


def test_a_request_sent_twice_is_noticed(monkeypatch):
    once = RazorpayClient.create_order

    async def twice(self, account, **kwargs):
        await once(self, account, **kwargs)
        return await once(self, account, **kwargs)
    monkeypatch.setattr(RazorpayClient, "create_order", twice)
    assert problems(R + "create_order") == {"not exactly its request"}


def test_a_new_public_function_is_noticed(monkeypatch):
    async def refund(self, account, payment_id):
        await self._request(account, "POST", f"/payments/{payment_id}/refund")
    refund.__qualname__ = "RazorpayClient.refund"
    monkeypatch.setattr(RazorpayClient, "refund", refund, raising=False)
    assert public_functions() - (MUTATIONS.keys() | READS.keys()) == {R + "refund"}
    assert problems(R + "refund") == {"not listed"}


def test_the_transport_refuses_what_it_does_not_expect():
    transport = Recorder()
    with pytest.raises(AssertionError, match="not expected: POST /v1/payouts"):
        asyncio.run(_razorpay(transport)._request(ACCOUNT, "POST", "/payouts"))
    with pytest.raises(AssertionError, match="never uses the network"):
        asyncio.run(RazorpayClient()._request(ACCOUNT, "GET", "/payments"))
    assert razorpay.API_BASE == "https://api.razorpay.com/v1"
