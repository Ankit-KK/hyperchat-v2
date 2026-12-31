"""Razorpay REST client (Orders and Payments API) and signature checks.

Credentials are only handed to httpx as basic auth: they are never logged, never part of an exception or a
repr. Every call has a 10 second timeout and nothing is retried here: a retried order creation could open a
second order, and callers of the reads decide themselves (a webhook answers 502 so Razorpay redelivers).
Failures raise RazorpayError whose str() is one secret-free reason:

    auth          401/403: the key id/secret were refused
    not_found     404: no such order/payment on this account
    rejected      400: Razorpay refused the request (e.g. an amount it does not accept)
    network       timeout, connection error, 429 or 5xx: worth retrying later
    bad_response  any other status, or a body that is not the expected JSON
    refused       ReadOnlyRazorpayClient only: not a GET of an allow-listed path; nothing was sent

Ids are checked against Razorpay's formats before they become part of a URL path.
"""

import hashlib
import hmac
import json
import re
from dataclasses import dataclass

import httpx
from pydantic import SecretStr

API_BASE = "https://api.razorpay.com/v1"
TIMEOUT_SECONDS = 10.0
# \Z, never $: Python's $ also matches before a trailing "\n" (migration 0052's SQL parser anchors strictly)
ORDER_ID = re.compile(r"^order_[A-Za-z0-9]{1,40}\Z")
PAYMENT_ID = re.compile(r"^pay_[A-Za-z0-9]{1,40}\Z")
REFUND_ID = re.compile(r"^rfnd_[A-Za-z0-9]{1,40}\Z")
DISPUTE_ID = re.compile(r"^disp_[A-Za-z0-9]{1,40}\Z")
STATE = re.compile(r"^[a-z_]{1,40}\Z")  # a refund or dispute status, or a dispute phase
CURRENCY = re.compile(r"^[A-Z]{3}\Z")
_HEX_SHA256 = re.compile(r"^[0-9a-fA-F]{64}\Z")
_SURROGATE = re.compile("[\ud800-\udfff]")  # a JSON \u escape left unpaired


class RazorpayError(Exception):
    def __init__(self, reason: str, status: int | None = None) -> None:
        super().__init__(reason)
        self.reason, self.status = reason, status


@dataclass(frozen=True, repr=False)
class RazorpayAccount:
    """One configured account. key_id is public (Razorpay Checkout needs it); the secrets are not."""
    name: str
    key_id: str
    key_secret: SecretStr
    webhook_secret: SecretStr | None

    def __repr__(self) -> str:
        return f"RazorpayAccount({self.name}, <redacted>)"


@dataclass(frozen=True)
class Order:
    id: str
    amount: int  # subunits (paise / cents)
    currency: str
    status: str


@dataclass(frozen=True)
class Payment:
    id: str
    order_id: str | None
    status: str  # created | authorized | captured | refunded | failed
    amount: int  # subunits
    currency: str


def _int(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse_order(data) -> Order:
    if not isinstance(data, dict):
        raise RazorpayError("bad_response")
    oid, amount, currency, status = data.get("id"), _int(data.get("amount")), data.get("currency"), data.get("status")
    if (not isinstance(oid, str) or not ORDER_ID.match(oid) or amount is None or not isinstance(currency, str)
            or not CURRENCY.match(currency) or not isinstance(status, str)):
        raise RazorpayError("bad_response")
    return Order(oid, amount, currency, status)


def parse_payment(data) -> Payment:
    if not isinstance(data, dict):
        raise RazorpayError("bad_response")
    pid, order_id = data.get("id"), data.get("order_id")
    amount, currency, status = _int(data.get("amount")), data.get("currency"), data.get("status")
    if (not isinstance(pid, str) or not PAYMENT_ID.match(pid) or not (order_id is None or isinstance(order_id, str))
            or amount is None or not isinstance(currency, str) or not CURRENCY.match(currency)
            or not isinstance(status, str)):
        raise RazorpayError("bad_response")
    return Payment(pid, order_id, status, amount, currency)


def parse_reversal(kind: str, data) -> dict:
    """One listed refund or dispute as Razorpay states it (Q92-G4): ids, status, phase, amount, currency; no person or
    payment method. A status or phase we do not know is kept: it can agree with no evidence, so it becomes a finding."""
    if not isinstance(data, dict):
        raise RazorpayError("bad_response")
    ref, pid, amount = data.get("id"), data.get("payment_id"), _int(data.get("amount"))
    currency, status, phase = data.get("currency"), data.get("status"), data.get("phase") if kind == "disputes" else None
    deducted = _int(data.get("amount_deducted"))  # a dispute's; None when Razorpay does not say
    if (not isinstance(ref, str) or not (REFUND_ID if kind == "refunds" else DISPUTE_ID).match(ref)
            or not isinstance(pid, str) or not PAYMENT_ID.match(pid) or amount is None or amount < 0
            or not isinstance(currency, str) or not CURRENCY.match(currency)
            or not isinstance(status, str) or not STATE.match(status)
            or not (phase is None or isinstance(phase, str) and STATE.match(phase))):
        raise RazorpayError("bad_response")
    return {"kind": kind[:-1], "provider_ref": ref, "payment_id": pid, "status": status, "phase": phase,
            "amount": amount, "currency": currency,
            **({"deducted": deducted if deducted is not None and deducted >= 0 else None} if kind == "disputes" else {})}


class RazorpayClient:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None, base_url: str = API_BASE,
                 timeout: float = TIMEOUT_SECONDS) -> None:
        self._transport, self._base_url, self._timeout = transport, base_url, timeout

    async def _request(self, account: RazorpayAccount, method: str, path: str, *, json: dict | None = None,
                       params: dict | None = None) -> dict:
        return (await self._exchange(account, method, path, json=json, params=params))[0]

    async def evidence(self, account: RazorpayAccount, path: str) -> tuple[dict, str, str | None]:
        """GET `path` for the operator's payment recovery (migration 0053, §8.1): (the parsed answer, the SHA-256 hex
        of the exact response bytes, Razorpay's request id header). The body itself (payer details) is never kept."""
        data, response = await self._exchange(account, "GET", path)
        return data, hashlib.sha256(response.content).hexdigest(), response.headers.get("x-razorpay-request-id")

    async def _exchange(self, account: RazorpayAccount, method: str, path: str, *, json: dict | None = None,
                        params: dict | None = None) -> tuple[dict, httpx.Response]:
        try:
            async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport, timeout=self._timeout,
                                         auth=(account.key_id, account.key_secret.get_secret_value()),
                                         follow_redirects=False) as client:
                response = await client.request(method, path, json=json, params=params)
        except httpx.HTTPError:
            raise RazorpayError("network") from None
        status = response.status_code
        if status in (401, 403):
            raise RazorpayError("auth", status)
        if status == 404:
            raise RazorpayError("not_found", status)
        if status == 400:
            raise RazorpayError("rejected", status)
        if status == 429 or status >= 500:
            raise RazorpayError("network", status)
        if not 200 <= status < 300:
            raise RazorpayError("bad_response", status)
        try:
            data = response.json()
        except ValueError:
            raise RazorpayError("bad_response", status) from None
        if not isinstance(data, dict):
            raise RazorpayError("bad_response", status)
        return data, response

    async def create_order(self, account: RazorpayAccount, *, amount: int, currency: str, receipt: str) -> Order:
        """POST /orders. Never retried. The returned order must be exactly the one requested."""
        order = parse_order(await self._request(account, "POST", "/orders",
                                                json={"amount": amount, "currency": currency, "receipt": receipt}))
        if order.amount != amount or order.currency != currency:
            raise RazorpayError("bad_response")
        return order

    async def order_payments(self, account: RazorpayAccount, order_id: str) -> list[Payment]:
        if not ORDER_ID.match(order_id or ""):
            raise RazorpayError("not_found")
        items = (await self._request(account, "GET", f"/orders/{order_id}/payments")).get("items")
        if not isinstance(items, list):
            raise RazorpayError("bad_response")
        return [parse_payment(item) for item in items]

    async def fetch_payment(self, account: RazorpayAccount, payment_id: str) -> Payment:
        if not PAYMENT_ID.match(payment_id or ""):
            raise RazorpayError("not_found")
        return parse_payment(await self._request(account, "GET", f"/payments/{payment_id}"))

    async def captured_payments(self, account: RazorpayAccount, from_ts: int, to_ts: int, *, page_size: int = 100,
                                max_pages: int = 20) -> list[Payment]:
        """GET /payments created in [from_ts, to_ts] (epoch seconds), page by page (count/skip) until a short page;
        only the captured ones. Read-only (SEC-06 monitor, app.paymonitor). More than max_pages full pages raises
        RazorpayError("page_cap"): the window is never silently cut."""
        captured: list[Payment] = []
        for page in range(max_pages):
            items = (await self._request(account, "GET", "/payments", params={
                "from": from_ts, "to": to_ts, "count": page_size, "skip": page * page_size})).get("items")
            if not isinstance(items, list):
                raise RazorpayError("bad_response")
            captured += [p for p in map(parse_payment, items) if p.status == "captured"]
            if len(items) < page_size:
                return captured
        raise RazorpayError("page_cap")

    async def probe(self, account: RazorpayAccount) -> str:
        """Credential health (legacy probeRazorpayCredentials): "ok", "invalid_key" or "network_error"."""
        try:
            await self._request(account, "GET", "/payments", params={"count": 1})
        except RazorpayError as exc:
            return "invalid_key" if exc.reason == "auth" else "network_error"
        return "ok"


# Q-106 condition 1: the reading processes (the payment monitor, the reversal monitor and the owner's record) use a
# client that sends nothing but a GET of these exact paths. Anchored, ids in Razorpay's
# formats: no other method, path, query-in-path or encoded segment ever reaches the network. Only what is read below.
READ_ONLY_PATHS = tuple(re.compile(p) for p in (
    r"/payments", r"/orders/order_[A-Za-z0-9]{1,40}/payments",
    r"/payments/pay_[A-Za-z0-9]{1,40}", r"/payments/pay_[A-Za-z0-9]{1,40}/refunds",
    r"/refunds", r"/disputes", r"/disputes/disp_[A-Za-z0-9]{1,40}",
))


async def _reversal_pages(get, kind: str, from_ts: int, to_ts: int, page_size: int, max_pages: int) -> list[dict]:
    """Every refund or dispute (`kind`) created in [from_ts, to_ts], page by page as captured_payments, each as a
    payment_razorpay_reconciler_record item (Q92-G4). Any object that is not understood is
    RazorpayError("bad_response"), more than max_pages full pages "page_cap": never silently cut.
    shortcut: 2,000 objects per listing; raise max_pages when 50 days hold more refunds than that."""
    found = {}
    for page in range(max_pages):
        items = (await get({"from": from_ts, "to": to_ts, "count": page_size, "skip": page * page_size})).get("items")
        if not isinstance(items, list):
            raise RazorpayError("bad_response")
        for item in items:
            parsed = parse_reversal(kind, item)
            found[parsed["provider_ref"]] = parsed  # an object listed twice while the pages moved
        if len(items) < page_size:
            return list(found.values())
    raise RazorpayError("page_cap")


def _dated(answer: tuple[dict, httpx.Response]) -> tuple[dict, str | None]:
    """(the data, the answer's Date header). Never the response: it holds the request with the account's key."""
    data, response = answer
    return data, response.headers.get("date")


class ReadOnlyRazorpayClient(RazorpayClient):
    """RazorpayClient that refuses (RazorpayError("refused"), before any request) everything but a GET of
    READ_ONLY_PATHS. For the processes that only read."""

    async def _exchange(self, account: RazorpayAccount, method: str, path: str, *, json: dict | None = None,
                        params: dict | None = None):
        if method != "GET" or json is not None or not any(p.fullmatch(path or "") for p in READ_ONLY_PATHS):
            raise RazorpayError("refused")
        return await super()._exchange(account, method, path, params=params)

    async def refunds(self, account: RazorpayAccount, from_ts: int, to_ts: int, *, page_size: int = 100,
                      max_pages: int = 20) -> list[dict]:
        """GET /refunds created in a period."""
        return await _reversal_pages(lambda page: self._request(account, "GET", "/refunds", params=page), "refunds",
                                     from_ts, to_ts, page_size, max_pages)

    async def disputes(self, account: RazorpayAccount, from_ts: int, to_ts: int, *, page_size: int = 100,
                       max_pages: int = 20) -> list[dict]:
        """GET /disputes created in a period."""
        return await _reversal_pages(lambda page: self._request(account, "GET", "/disputes", params=page), "disputes",
                                     from_ts, to_ts, page_size, max_pages)

    # for the owner's record (app.payments.lost_reversals): one request each, with the time of its answer
    async def dated_payment(self, account: RazorpayAccount, payment_id: str) -> tuple[dict, str | None]:
        """GET /payments/{id}."""
        if not PAYMENT_ID.match(payment_id or ""):
            raise RazorpayError("not_found")
        return _dated(await self._exchange(account, "GET", f"/payments/{payment_id}"))

    async def dated_refunds(self, account: RazorpayAccount, payment_id: str, count: int) -> tuple[dict, str | None]:
        """GET /payments/{id}/refunds: the first `count` refunds of one payment."""
        if not PAYMENT_ID.match(payment_id or ""):
            raise RazorpayError("not_found")
        return _dated(await self._exchange(account, "GET", f"/payments/{payment_id}/refunds", params={"count": count}))

    async def dated_dispute(self, account: RazorpayAccount, dispute_id: str) -> tuple[dict, str | None]:
        """GET /disputes/{id}: exactly the dispute asked for."""
        if not DISPUTE_ID.match(dispute_id or ""):
            raise RazorpayError("not_found")
        data, date = _dated(await self._exchange(account, "GET", f"/disputes/{dispute_id}"))
        if data.get("id") != dispute_id:
            raise RazorpayError("bad_response")
        return data, date


def _no_constant(name: str):
    raise ValueError(f"{name} is not JSON")


INT_DIGITS = 4300  # sys.int_info.default_max_str_digits; razorpay_integrity_parse (0052) reads no longer integer
# Razorpay's payloads nest under 10 levels; 512 is far beyond them and well under PostgreSQL's default stack limit
MAX_DEPTH = 512


def _json_int(text: str):
    """A JSON integer; one longer than int() may parse is kept as a (non-integer) float, never a ValueError."""
    return int(text) if len(text.lstrip("-")) <= INT_DIGITS else float(text)


def webhook_json(body: bytes):
    """The webhook body as strict JSON, as the route reads it (ValueError when malformed): UTF-8 only (no BOM, no
    UTF-16 / 32), no NaN / Infinity, no string holding NUL or an unpaired surrogate. That is what PostgreSQL's jsonb
    accepts, so migration 0052's razorpay_integrity_parse and this read agree on every body (the shadow comparison,
    app.payments.shadow, uses this same function). Also no object or array nested deeper than MAX_DEPTH (the
    outermost value is depth 1): that rule is ours alone, not reproduced in SQL."""
    try:
        payload = json.loads(body.decode("utf-8"), parse_constant=_no_constant, parse_int=_json_int)
    except RecursionError:  # a fallback only: MAX_DEPTH below is the rule (some interpreters parse far deeper)
        raise ValueError("nested too deeply") from None
    todo = [(payload, 1)]
    while todo:  # iterative: a deeply nested body cannot exhaust the stack here
        node, depth = todo.pop()
        if isinstance(node, (dict, list)) and depth > MAX_DEPTH:
            raise ValueError("nested too deeply")
        if isinstance(node, dict):
            todo += [(x, depth + 1) for x in (*node.keys(), *node.values())]
        elif isinstance(node, list):
            todo += [(x, depth + 1) for x in node]
        elif isinstance(node, str) and ("\x00" in node or _SURROGATE.search(node)):
            raise ValueError("a string PostgreSQL cannot hold")
    return payload


def signature_matches(secret: str, message: bytes, signature: str | None) -> bool:
    """HMAC-SHA256(secret, message) as hex, compared in constant time. Malformed signatures never match."""
    if not secret or not isinstance(signature, str) or not _HEX_SHA256.match(signature):
        return False
    expected = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.lower())


def checkout_signature_matches(key_secret: str, order_id: str, payment_id: str, signature: str | None) -> bool:
    """Razorpay Checkout's razorpay_signature: HMAC-SHA256(key secret, "<order id>|<payment id>")."""
    return signature_matches(key_secret, f"{order_id}|{payment_id}".encode(), signature)
