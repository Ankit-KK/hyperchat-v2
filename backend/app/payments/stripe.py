"""Stripe Checkout (migration 0058): one Checkout Session per donation, over plain HTTPS (no SDK), and the gateway
routing rule.

The secret key is only ever handed to httpx as a bearer token: never logged, never in an exception or a repr. Every
call has a 10 second timeout and is never retried here; the Idempotency-Key is our order id, so a client-side retry
could never open a second session for one donation. Failures raise StripeError with one secret-free reason:

    auth          401/403: the key was refused
    rejected      400/402: Stripe refused the request (e.g. an amount below its minimum)
    network       timeout, connection error, 409 (idempotency conflict in flight), 429 or 5xx
    bad_response  any other status, or a body that is not the session requested
    refused       ReadOnlyStripeClient only: not a GET of an allow-listed path, or not an rk_ key; nothing was sent

Completion never comes from here: only a signed webhook verified inside PostgreSQL (public.stripe_webhook_receive)
marks a Stripe donation paid.
"""

import hashlib
import os
import re
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from app.core.proxy import cloudflare_country

API_BASE = "https://api.stripe.com/v1"
TIMEOUT_SECONDS = 10.0
ACCOUNT = "stripe"  # donations.payment_account of every Stripe donation (migration 0058's provider-aware CHECK)
TOLERANCE_SECONDS = 300  # migration 0058's signature tolerance (Stripe's libraries' default)
# Two-decimal currencies only (pricing.EXCHANGE_RATES_TO_INR's keys; none is a Stripe zero- or three-decimal
# currency, https://docs.stripe.com/currencies): amount_total = amount * 100 exactly. Anything else is refused.
TWO_DECIMAL = frozenset({"INR", "USD", "EUR", "GBP", "AED", "AUD", "CAD", "PHP"})
# Id formats from Stripe's examples (UNCONFIRMED as rules): a prefix and a generous charset, as migration 0058 checks
SESSION_ID = re.compile(r"^cs_[A-Za-z0-9_]{1,250}\Z")
PAYMENT_INTENT = re.compile(r"^pi_[A-Za-z0-9_]{1,250}\Z")
CHARGE_ID = re.compile(r"^(ch|py)_[A-Za-z0-9_]{1,250}\Z")
REFUND_ID = re.compile(r"^(re|pyr)_[A-Za-z0-9_]{1,250}\Z")
DISPUTE_ID = re.compile(r"^(du|dp)_[A-Za-z0-9_]{1,250}\Z")
# W8 (migration 0088): the read-only list endpoints the monitor and the reconciler use. UNCONFIRMED (sandbox gate S-8,
# a gate before enabling): that each accepts created[gte] / created[lte] with limit and has_more / starting_after
# pagination. The contiguous coverage depends on the created filter being exact; the order of a page does not matter.
LIST_PATHS = {"checkout_sessions": "/checkout/sessions", "refunds": "/refunds", "disputes": "/disputes"}
MAX_LIST_PAGES = 20  # x 100 objects; a longer listing is incomplete, so the run fails (it never moves the watermark)
_STATUS = re.compile(r"^[a-z_]{1,40}\Z")
_KEY = re.compile(r"^(sk|rk)_(test|live)_[A-Za-z0-9]{8,250}\Z")


class StripeError(Exception):
    def __init__(self, reason: str, status: int | None = None) -> None:
        super().__init__(reason)
        self.reason, self.status = reason, status


def key_mode(key: str) -> str | None:
    """'test' or 'live' for a well-formed secret or restricted key, else None."""
    m = _KEY.match(key or "")
    return m.group(2) if m else None


def minor_units(amount, currency: str) -> int:
    """Stripe's integer amount for a two-decimal currency; ValueError for any other (never scaled blindly)."""
    if currency not in TWO_DECIMAL:
        raise ValueError("currency")
    return int((amount * 100).to_integral_exact())


@dataclass(frozen=True)
class Session:
    id: str
    url: str
    amount_total: int
    currency: str  # upper case, as donations.currency


def gateways(country: str | None, preferred: str | None = None) -> tuple[str, ...]:
    """The gateways a donor may use, best first. India: Razorpay only. Unknown country: Razorpay only (Stripe is never
    offered without a trusted country). Anywhere else: Stripe, then Razorpay. A preference only reorders what is
    allowed; it never adds a gateway."""
    allowed = ("razorpay",) if country is None or country == "IN" else ("stripe", "razorpay")
    return tuple(sorted(allowed, key=lambda g: g != preferred)) if preferred in allowed else allowed


class StaticCountry:
    """The country resolver until a geo-IP vendor is chosen: a fixed, server-configured country (never the request's).
    None (the default) means unknown, so Stripe is never offered. Startup refuses a fixed country in production.
    `source` is what the routing record (migration 0076, donation_intents.country_source) stores for its answers."""

    source = "static"

    def __init__(self, country: str | None = None) -> None:
        self.value = country

    async def country(self, client_ip: str | None) -> str | None:
        return self.value


class CloudflareCountry:
    """Register P-3 (W2): Cloudflare's CF-IPCountry, used only when HYPERCHAT_CLOUDFLARE_TRUST_ENABLED is on. The
    header is vetted once, in app.core.proxy.UnixSocketProxyHeaders: trusted only when nginx's hop is a Cloudflare
    edge; XX, T1, malformed or missing means None (unknown: Razorpay only)."""

    source = "cloudflare"  # migration 0076 (W1): donation_intents.country_source

    async def country(self, client_ip: str | None) -> str | None:
        return cloudflare_country()


class StripeClient:
    def __init__(self, secret_key: str, *, transport: httpx.AsyncBaseTransport | None = None,
                 base_url: str = API_BASE, timeout: float = TIMEOUT_SECONDS) -> None:
        self._key, self._transport, self._base_url, self._timeout = secret_key, transport, base_url, timeout

    def __repr__(self) -> str:
        return "StripeClient(<redacted>)"

    async def create_session(self, *, order_id: str, amount: int, currency: str, description: str,
                             success_url: str, cancel_url: str) -> Session:
        """POST /checkout/sessions: a hosted, card-only, one-line payment session bound to our order id
        (client_reference_id, which the webhook definer checks). Never retried; the returned session must be exactly
        the one requested.

        Adaptive Pricing is off per session: the donor pays in the donation's own currency, never a Stripe-converted
        one (W3 F-1/F-8: INR presentment with a conversion fee changed the disputed amount). Link is hidden: with it,
        a card-only session still offered Link-funded Bank and Klarna (W3 F-7). Card wallets (Apple Pay, Google Pay)
        are part of `card` and stay."""
        form = {
            "mode": "payment", "client_reference_id": order_id, "payment_method_types[0]": "card",
            "adaptive_pricing[enabled]": "false", "wallet_options[link][display]": "never",
            "line_items[0][quantity]": "1", "line_items[0][price_data][currency]": currency.lower(),
            "line_items[0][price_data][unit_amount]": str(amount),
            "line_items[0][price_data][product_data][name]": description,
            "metadata[order_id]": order_id, "success_url": success_url, "cancel_url": cancel_url,
        }
        data = await self._call("POST", "/checkout/sessions", form, {"Idempotency-Key": f"hyperchat-{order_id}"})
        status = 200
        sid, url, total, cur = data.get("id"), data.get("url"), data.get("amount_total"), data.get("currency")
        ap = data.get("adaptive_pricing")
        adaptive = ap.get("enabled", True) if isinstance(ap, dict) else ap  # absent is fine; present must say off
        if (not isinstance(sid, str) or not SESSION_ID.match(sid) or not isinstance(url, str)
                or not url.startswith("https://") or type(total) is not int or total != amount
                or cur != currency.lower() or data.get("client_reference_id") != order_id
                or adaptive not in (None, False)):  # Stripe ignored the switch: never a converted presentment
            raise StripeError("bad_response", status)
        return Session(sid, url, total, currency)

    async def list_created(self, kind: str, created_gte: int, created_lte: int, *,
                           max_pages: int = MAX_LIST_PAGES) -> list[dict]:
        """W8: every object of `kind` (LIST_PATHS) created in [created_gte, created_lte] (epoch seconds), page by
        page. StripeError("incomplete") when the page cap is reached: a partial listing never counts as covered."""
        path, out, after = LIST_PATHS[kind], [], None
        for _ in range(max_pages):
            query = {"created[gte]": str(int(created_gte)), "created[lte]": str(int(created_lte)), "limit": "100"}
            if after is not None:
                query["starting_after"] = after
            data = await self._call("GET", f"{path}?{urlencode(query)}")
            items = data.get("data")
            if data.get("object") != "list" or not isinstance(items, list) or not isinstance(data.get("has_more"),
                                                                                              bool):
                raise StripeError("bad_response", 200)
            out.extend(items)
            if not data["has_more"]:
                return out
            last = items[-1].get("id") if items and isinstance(items[-1], dict) else None
            if not isinstance(last, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,255}", last):
                raise StripeError("bad_response", 200)
            after = last
        raise StripeError("incomplete")

    async def retrieve_raw(self, path: str) -> tuple[dict, str]:
        """W8 recovery: GET one object; (its JSON object, the SHA-256 hex of the raw body). The body is never kept."""
        data, response = await self._call(path=path, method="GET", raw=True)
        return data, hashlib.sha256(response.content).hexdigest()

    async def _call(self, method: str, path: str, form: dict | None = None, headers: dict | None = None, *,
                    raw: bool = False):
        """One request, never retried; the JSON object answered (with raw: and the response), or StripeError (the
        reasons in the module doc)."""
        try:
            async with httpx.AsyncClient(base_url=self._base_url, transport=self._transport, timeout=self._timeout,
                                         follow_redirects=False) as client:
                response = await client.request(method, path, data=form, headers={
                    "Authorization": f"Bearer {self._key}", **(headers or {})})
        except httpx.HTTPError:
            raise StripeError("network") from None
        status = response.status_code
        if status in (401, 403):
            raise StripeError("auth", status)
        if status in (400, 402):
            raise StripeError("rejected", status)
        if status in (409, 429) or status >= 500:
            raise StripeError("network", status)
        if not 200 <= status < 300:
            raise StripeError("bad_response", status)
        try:
            data = response.json()
        except ValueError:
            raise StripeError("bad_response", status) from None
        if not isinstance(data, dict):
            raise StripeError("bad_response", status)
        return (data, response) if raw else data

    # ── W1 / migration 0076: the provider-level finality check (P-1 amended), with the read-only key (OD-S2) ──
    async def session_state(self, session_id: str) -> SessionState:
        """GET /checkout/sessions/{id}: the session's own status, payment status and PaymentIntent, as Stripe says."""
        data = await self._call("GET", f"/checkout/sessions/{_safe(SESSION_ID, session_id)}")
        return _session_state(data, session_id)

    async def expire_session(self, session_id: str) -> None:
        """POST /checkout/sessions/{id}/expire (checkout key): an open session can no longer be completed. Stripe
        refuses it for a session that is not open (400, 'rejected'); the caller reads the state back either way."""
        await self._call("POST", f"/checkout/sessions/{_safe(SESSION_ID, session_id)}/expire")

    async def payment_intent_status(self, payment_intent: str) -> str:
        """GET /payment_intents/{id}: its status ('canceled' is terminal: it can never be confirmed again)."""
        data = await self._call("GET", f"/payment_intents/{_safe(PAYMENT_INTENT, payment_intent)}")
        status = data.get("status")
        if data.get("id") != payment_intent or not isinstance(status, str) or not _STATUS.match(status):
            raise StripeError("bad_response", 200)
        return status


@dataclass(frozen=True)
class SessionState:
    id: str
    status: str  # open | complete | expired
    payment_status: str  # paid | unpaid | no_payment_required
    payment_intent: str | None


def _safe(pattern: re.Pattern, value: str) -> str:
    """An id put in a URL path only when it matches its format (never a path of the caller's choosing)."""
    if not isinstance(value, str) or not pattern.match(value):
        raise StripeError("bad_response")
    return value


def _session_state(data: dict, session_id: str) -> SessionState:
    status, paid, pi = data.get("status"), data.get("payment_status"), data.get("payment_intent")
    if isinstance(pi, dict):  # expanded
        pi = pi.get("id")
    if (data.get("id") != session_id or not isinstance(status, str) or not _STATUS.match(status)
            or not isinstance(paid, str) or not _STATUS.match(paid)
            or not (pi is None or (isinstance(pi, str) and PAYMENT_INTENT.match(pi)))):
        raise StripeError("bad_response", 200)
    return SessionState(session_id, status, paid, pi)



# Q-106 condition 1: the reading processes hold a restricted rk_ key with read rights only (set in the Dashboard: the
# prefix proves restricted, not read-only), and their client also sends nothing but a GET of these paths.
READ_ONLY_PATHS = tuple(re.compile(p) for p in (
    r"/(checkout/sessions|refunds|disputes)\?[A-Za-z0-9_%=&]+", r"/checkout/sessions/cs_[A-Za-z0-9_]{1,250}",
    r"/payment_intents/pi_[A-Za-z0-9_]{1,250}", r"/charges/(ch|py)_[A-Za-z0-9_]{1,250}",
))


def _dated(answer: tuple[dict, httpx.Response]) -> tuple[dict, str | None]:
    """(the data, the answer's Date header). Never the response: it holds the request with the key."""
    data, response = answer
    return data, response.headers.get("date")


class ReadOnlyStripeClient(StripeClient):
    """StripeClient that refuses (StripeError("refused"), before any request) a key that is not rk_ and everything but
    a GET of READ_ONLY_PATHS without a body."""

    async def _call(self, method: str, path: str, form: dict | None = None, headers: dict | None = None, *,
                    raw: bool = False):
        if (not self._key.startswith("rk_") or method != "GET" or form is not None
                or not any(p.fullmatch(path or "") for p in READ_ONLY_PATHS)):
            raise StripeError("refused")
        return await super()._call(method, path, None, headers, raw=raw)

    # for the owner's record (app.payments.lost_reversals): one request each, with the time of its answer
    async def dated_session(self, session_id: str) -> tuple[dict, str | None]:
        """GET /checkout/sessions/{id}."""
        return _dated(await self._call("GET", f"/checkout/sessions/{_safe(SESSION_ID, session_id)}", raw=True))

    async def dated_intent(self, payment_intent: str) -> tuple[dict, str | None]:
        """GET /payment_intents/{id}."""
        return _dated(await self._call("GET", f"/payment_intents/{_safe(PAYMENT_INTENT, payment_intent)}", raw=True))

    async def dated_charge(self, charge_id: str) -> tuple[dict, str | None]:
        """GET /charges/{id}."""
        return _dated(await self._call("GET", f"/charges/{_safe(CHARGE_ID, charge_id)}", raw=True))

    async def dated_refunds(self, payment_intent: str, limit: int) -> tuple[dict, str | None]:
        """GET /refunds: the first `limit` refunds of one payment."""
        return _dated(await self._call(
            "GET", f"/refunds?payment_intent={_safe(PAYMENT_INTENT, payment_intent)}&limit={int(limit)}", raw=True))

    async def dated_disputes(self, payment_intent: str, limit: int) -> tuple[dict, str | None]:
        """GET /disputes: the first `limit` disputes of one payment."""
        return _dated(await self._call(
            "GET", f"/disputes?payment_intent={_safe(PAYMENT_INTENT, payment_intent)}&limit={int(limit)}", raw=True))


def expected_mode(app_env: str) -> str:
    """The key mode config.py requires: live in production, test everywhere else."""
    return "live" if app_env == "production" else "test"


def restricted_key(key: str | None, mode: str) -> str | None:
    """OD-S2 / S08-4: the key, only when it is a restricted rk_ key of the expected mode (a full sk_ key is refused
    for read-only use; a test key in production would list an empty account and open the gate)."""
    return key if isinstance(key, str) and key.startswith("rk_") and key_mode(key) == mode else None


def credential(name: str) -> str | None:
    """A systemd credential (LoadCredential=<name>:...), read from $CREDENTIALS_DIRECTORY; None when absent. The value
    is never logged or put in an exception."""
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if not directory or not re.fullmatch(r"[a-z0-9-]{1,64}", name):
        return None
    try:
        with open(os.path.join(directory, name), encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None
