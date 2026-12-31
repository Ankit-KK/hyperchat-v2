"""Q-106 condition 1: the reading processes' provider clients send nothing but a GET of an allow-listed path. Every
refusal happens before the transport: the transport here fails the test if it is reached at all. No network; the
credentials are TEST-ONLY literals."""

import asyncio
import secrets

import httpx
import pytest
from pydantic import SecretStr

from app.payments.razorpay import ReadOnlyRazorpayClient, RazorpayAccount, RazorpayError
from app.payments.stripe import ReadOnlyStripeClient, StripeError

ACCOUNT = RazorpayAccount("primary", "rzp_test_TESTONLYkey", SecretStr("TEST-ONLY-key-secret"), None)
RK, SK = (f"{kind}_test_" + "TESTONLY" + secrets.token_hex(12) for kind in ("rk", "sk"))  # never a literal


def never(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"sent {request.method} {request.url.path}")


def answer(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"object": "list", "data": [], "has_more": False, "items": []})


def run(coro):
    return asyncio.run(coro)


RAZORPAY_REFUSED = [
    ("POST", "/orders"), ("POST", "/payments/pay_A1/refund"), ("POST", "/payments/pay_A1/capture"),
    ("PATCH", "/payments/pay_A1"), ("DELETE", "/refunds/rfnd_A1"), ("POST", "/disputes/disp_A1/accept"),
    ("POST", "/disputes/disp_A1/contest"), ("GET", "/payments/pay_A1/refund"), ("GET", "/payouts"),
    ("GET", "/payments/pay_A1/../../payouts"), ("GET", "/payments/pay_A1%2Frefund"), ("GET", "/orders/order_A1"),
    ("GET", "/refunds/rfnd_A1"), ("GET", "/orders/order_A1/payments/x"),  # nobody reads these
    ("GET", "/disputes/disp_A1/x"), ("GET", "/disputes/pay_A1"),
    ("GET", "/payments?x=1"), ("GET", "https://evil.invalid/payments"), ("GET", "/payments/pay_A1\n"), ("GET", ""),
]


@pytest.mark.parametrize("method,path", RAZORPAY_REFUSED)
def test_razorpay_refuses_anything_but_an_allow_listed_get_before_sending(method, path):
    client = ReadOnlyRazorpayClient(transport=httpx.MockTransport(never))
    with pytest.raises(RazorpayError) as e:
        run(client._exchange(ACCOUNT, method, path))
    assert e.value.reason == "refused"


def test_razorpay_refuses_a_get_with_a_body_and_create_order_before_sending():
    client = ReadOnlyRazorpayClient(transport=httpx.MockTransport(never))
    with pytest.raises(RazorpayError) as e:
        run(client._exchange(ACCOUNT, "GET", "/payments", json={"a": 1}))
    assert e.value.reason == "refused"
    with pytest.raises(RazorpayError) as e:
        run(client.create_order(ACCOUNT, amount=4000, currency="INR", receipt="r"))
    assert e.value.reason == "refused"


@pytest.mark.parametrize("path", [
    "/payments", "/orders/order_A1/payments", "/payments/pay_A1", "/payments/pay_A1/refunds", "/refunds", "/disputes",
    "/disputes/disp_A1"])
def test_razorpay_sends_the_allow_listed_gets(path):
    seen = []
    client = ReadOnlyRazorpayClient(transport=httpx.MockTransport(lambda r: seen.append(r) or answer(r)))
    run(client._exchange(ACCOUNT, "GET", path, params={"count": 1}))
    assert [(r.method, r.url.path) for r in seen] == [("GET", "/v1" + path)]


STRIPE_REFUSED = [
    ("POST", "/checkout/sessions"), ("POST", "/checkout/sessions/cs_A1/expire"), ("POST", "/refunds"),
    ("POST", "/disputes/du_A1/close"), ("POST", "/payment_intents/pi_A1/capture"), ("DELETE", "/refunds/re_A1"),
    ("GET", "/payouts"), ("GET", "/balance"), ("GET", "/checkout/sessions/cs_A1/../../payouts"),
    ("GET", "/checkout/sessions/cs_A1/x"), ("GET", "/checkout/sessions/cs_A1%2F"),
    ("GET", "/charges/ch_A1/x"), ("GET", "/charges?limit=1"), ("GET", "/refunds/re_A1"),
    ("GET", "/disputes/du_A1"), ("GET", "/refunds"),  # nobody reads these
    ("GET", "https://evil.invalid/refunds"), ("GET", ""),
]


@pytest.mark.parametrize("method,path", STRIPE_REFUSED)
def test_stripe_refuses_anything_but_an_allow_listed_get_before_sending(method, path):
    client = ReadOnlyStripeClient(RK, transport=httpx.MockTransport(never))
    with pytest.raises(StripeError) as e:
        run(client._call(method, path))
    assert e.value.reason == "refused"


def test_stripe_refuses_a_full_secret_key_and_a_body_before_sending():
    with pytest.raises(StripeError) as e:
        run(ReadOnlyStripeClient(SK, transport=httpx.MockTransport(never))._call("GET", "/checkout/sessions/cs_A1"))
    assert e.value.reason == "refused"
    with pytest.raises(StripeError) as e:
        run(ReadOnlyStripeClient(RK, transport=httpx.MockTransport(never))._call("GET", "/refunds?a=1", {"a": "1"}))
    assert e.value.reason == "refused"
    with pytest.raises(StripeError) as e:
        run(ReadOnlyStripeClient(RK, transport=httpx.MockTransport(never)).expire_session("cs_A1"))
    assert e.value.reason == "refused"


def test_stripe_sends_the_allow_listed_gets_and_lists():
    seen = []
    client = ReadOnlyStripeClient(RK, transport=httpx.MockTransport(lambda r: seen.append(r) or answer(r)))
    run(client._call("GET", "/checkout/sessions/cs_A1"))
    for kind in ("checkout_sessions", "refunds", "disputes"):
        run(client.list_created(kind, 1, 2))
    assert all(r.method == "GET" for r in seen) and len(seen) == 4


# the owner's record: one request for each function, and only the data and the time leave the client
DATE = "Mon, 21 Dec 2026 10:00:05 GMT"
DATED = {
    "razorpay": [("dated_payment", ("pay_A1",), "/payments/pay_A1", {}),
                 ("dated_refunds", ("pay_A1", 100), "/payments/pay_A1/refunds", {"count": "100"}),
                 ("dated_dispute", ("disp_A1",), "/disputes/disp_A1", {})],
    "stripe": [("dated_session", ("cs_A1",), "/checkout/sessions/cs_A1", {}),
               ("dated_intent", ("pi_A1",), "/payment_intents/pi_A1", {}),
               ("dated_charge", ("ch_A1",), "/charges/ch_A1", {}),
               ("dated_refunds", ("pi_A1", 100), "/refunds", {"payment_intent": "pi_A1", "limit": "100"}),
               ("dated_disputes", ("pi_A1", 100), "/disputes", {"payment_intent": "pi_A1", "limit": "100"})]}


def dated(provider: str, name: str, values: tuple, handler):
    transport = httpx.MockTransport(handler)
    if provider == "razorpay":
        return run(getattr(ReadOnlyRazorpayClient(transport=transport), name)(ACCOUNT, *values))
    return run(getattr(ReadOnlyStripeClient(RK, transport=transport), name)(*values))


@pytest.mark.parametrize("provider, name, values, path, query", [(p, *case) for p, cases in DATED.items() for case in cases])
def test_each_dated_read_sends_its_one_get_and_gives_back_the_data_and_the_time_only(provider, name, values, path, query):
    seen, data = [], {"id": values[0], "entity": "x"}

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=data, headers={"date": DATE})
    assert dated(provider, name, values, handler) == (data, DATE)
    assert [(r.method, r.url.path, dict(r.url.params), r.content) for r in seen] == [("GET", "/v1" + path, query, b"")]
    assert dated(provider, name, values, lambda r: httpx.Response(200, json=data)) == (data, None)


@pytest.mark.parametrize("provider, name, values", [(p, name, values) for p, cases in DATED.items()
                                                    for name, values, _, _ in cases])
@pytest.mark.parametrize("wrong", [None, "", "x_A1", "/payouts", "{}/x", "{}?a=1", "{}&a=1", "{}\n"])
def test_a_dated_read_sends_nothing_for_an_id_of_another_form(provider, name, values, wrong):
    with pytest.raises((RazorpayError, StripeError)):
        dated(provider, name, (wrong and wrong.replace("{}", values[0]), *values[1:]), never)


def test_a_dispute_other_than_the_one_asked_for_is_refused():
    for other in ({"id": "disp_B2"}, {}):
        with pytest.raises(RazorpayError, match="bad_response"):
            dated("razorpay", "dated_dispute", ("disp_A1",), lambda r, other=other: httpx.Response(200, json=other))
