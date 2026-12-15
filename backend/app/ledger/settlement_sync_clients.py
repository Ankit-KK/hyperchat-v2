"""Read-only settlement clients for automated settlement synchronization (owner decision A5, migration 0099).

NOTHING HERE CAN MOVE MONEY. Each client has ONE request method, `_get`. It sends only GET, and only to the paths in
its `PATHS` allowlist. Those are the providers' read-only settlement endpoints:

  Razorpay  GET /v1/settlements                    the settlements (setl_...) created in a time window
            GET /v1/settlements/recon/combined     the settlement reconciliation rows of one day (UTC and IST)
  Stripe    GET /v1/payouts                        the payouts (po_...) created in a time window
            GET /v1/balance_transactions           a payout's balance transactions (?payout=po_...)

No path that creates or changes anything (payments, refunds, settlements, payouts, transfers) is in an allowlist, and
`_get` refuses any path that is not. A test drives every public method through a recording transport and asserts this.

Pagination is bounded by MAX_PAGES. A 429, a 5xx or a network error is retried with exponential backoff (a provider's
Retry-After wins, within the cap) up to MAX_TRIES. Any other 4xx is never retried. Errors carry a reason code, never a
provider body, key or id (`SyncError.reason`).

Normalisation: a provider settlement becomes a report in the providers' documented settlement-report columns (amounts
in minor units). The persistence step (migration 0099) runs it through #345's own file parser
(app.ledger.settlement_import), so an API batch and a file batch of the same settlement give identical lines (except
Stripe's customer-facing amount, left empty until a real export settles its sign), and the sign arithmetic and the
refusals (unknown type, bad totals) live in one place. Donor-identifying fields (notes, description, email, contact,
card details) are never copied: only the whitelisted columns below are written.

Credentials: `configured_clients` builds a client only for a provider whose read-only credential is set. The settings
default to unset, and unset means no client and no network call.
"""

import asyncio
import csv
import io
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal

import httpx

from app.jobs.retry import Backoff

RAZORPAY_BASE = "https://api.razorpay.com"
STRIPE_BASE = "https://api.stripe.com"
MAX_PAGES = 200
MAX_TRIES = 5
BACKOFF = Backoff(base_seconds=1.0, cap_seconds=30.0)
TIMEOUT = httpx.Timeout(connect=5.0, read=20.0, write=5.0, pool=5.0)
RAZORPAY_PAGE, RAZORPAY_RECON_PAGE, STRIPE_PAGE = 100, 1000, 100
_REF = re.compile(r"^[A-Za-z0-9_]{1,80}\Z")
STATUSES = ("created", "processed", "failed", "pending", "in_transit", "paid", "canceled")  # 0094's settlement states


class SyncError(Exception):
    """A refused or failed provider read: `reason` is a fixed code, never a body, key or id."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ProviderSettlement:
    """One provider settlement: its report (CSV bytes, documented columns, minor units), or why none was built."""
    provider: str
    ref: str
    status: str | None
    utr: str | None
    currency: str
    reported_net_minor: int
    report: bytes | None
    refusal: str | None = None


Sleep = Callable[[float], Awaitable[None]]


class _ReadOnlyClient:
    PATHS: frozenset = frozenset()
    BASE = ""

    def __init__(self, auth, *, transport: httpx.AsyncBaseTransport | None = None, sleep: Sleep = asyncio.sleep,
                 base_url: str | None = None) -> None:
        self._auth, self._transport, self._sleep = auth, transport, sleep
        self._base = base_url or self.BASE
        self.pages = 0

    def __repr__(self) -> str:
        return f"{type(self).__name__}(<redacted>)"

    async def _get(self, path: str, params: list | dict) -> dict:
        """The ONLY request this module makes: GET, an allowlisted path, retried on 429 / 5xx / network errors."""
        if path not in self.PATHS:
            raise SyncError("path_not_allowed")  # a write-capable or unknown endpoint is never called
        self.pages += 1
        if self.pages > MAX_PAGES:
            raise SyncError("page_cap")
        for attempt in range(1, MAX_TRIES + 1):
            retry_after = None
            try:
                async with httpx.AsyncClient(base_url=self._base, transport=self._transport, timeout=TIMEOUT,
                                             follow_redirects=False, trust_env=False,
                                             headers={"User-Agent": "HyperChat-settlement-sync/1.0"}) as client:
                    response = await client.request("GET", path, params=params, auth=self._auth)
            except httpx.HTTPError:
                status = None
            else:
                status = response.status_code
                if 200 <= status < 300:
                    try:
                        data = response.json()
                    except ValueError:
                        raise SyncError("bad_response") from None
                    if not isinstance(data, dict):
                        raise SyncError("bad_response")
                    return data
                if status in (401, 403):
                    raise SyncError("auth")
                if status != 429 and status < 500:
                    raise SyncError("rejected")  # any other 4xx: never retried
                try:
                    retry_after = float(response.headers.get("Retry-After", ""))
                except ValueError:
                    retry_after = None
            if attempt == MAX_TRIES:
                raise SyncError("rate_limited" if status == 429 else "unavailable")
            await self._sleep(BACKOFF.delay(attempt, retry_after))
        raise AssertionError("unreachable")


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):  # a small exchange rate: 0.000061, never 6.1e-05, which the parser refuses
        return format(Decimal(repr(value)), "f")
    return str(value)


def _csv(header: tuple, items: list[dict]) -> bytes:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(header)
    for item in items:
        writer.writerow([_cell(item.get(h)) for h in header])
    return out.getvalue().encode("utf-8")


def _int(value) -> int:
    if type(value) is not int:
        raise SyncError("bad_response")
    return value


def _ref(value) -> str:
    if not isinstance(value, str) or not _REF.match(value):
        raise SyncError("bad_response")
    return value


def _status(value) -> str | None:
    return value if value in STATUSES else None


# ── Razorpay ──────────────────────────────────────────────────────────────────────────────────────────────────────
RAZORPAY_COLUMNS = ("entity_id", "type", "settlement_id", "settlement_utr", "currency", "credit", "debit", "amount",
                    "fee", "tax", "payment_id", "settled", "on_hold", "settled_at", "created_at")


class RazorpaySettlementClient(_ReadOnlyClient):
    PATHS = frozenset({"/v1/settlements", "/v1/settlements/recon/combined"})
    BASE = RAZORPAY_BASE

    def __init__(self, key_id: str, key_secret: str, **kw) -> None:
        super().__init__(httpx.BasicAuth(key_id, key_secret), **kw)

    async def _collection(self, path: str, params: dict, page: int) -> list[dict]:
        items, skip = [], 0
        while True:
            data = await self._get(path, {**params, "count": page, "skip": skip})
            batch = data.get("items")
            if not isinstance(batch, list) or not all(isinstance(i, dict) for i in batch):
                raise SyncError("bad_response")
            items.extend(batch)
            if len(batch) < page:
                return items
            skip += page

    async def settlements(self, since: datetime, until: datetime) -> AsyncIterator[ProviderSettlement]:
        """One settlement at a time, oldest first: a failure later in the window leaves the earlier ones applied."""
        listed = await self._collection("/v1/settlements", {"from": int(since.timestamp()),
                                                            "to": int(until.timestamp())}, RAZORPAY_PAGE)
        days: dict[date, list[dict]] = {}
        for s in sorted(listed, key=lambda s: (_int(s.get("created_at")), _ref(s.get("id")))):
            ref = _ref(s.get("id"))
            rows, seen = [], set()
            for day in recon_days(datetime.fromtimestamp(_int(s.get("created_at")), UTC)):
                if day not in days:  # each day is read once per pass
                    days[day] = await self._collection("/v1/settlements/recon/combined", {
                        "year": day.year, "month": f"{day.month:02d}", "day": f"{day.day:02d}"}, RAZORPAY_RECON_PAGE)
                for r in days[day]:
                    if r.get("settlement_id") != ref:
                        continue
                    key = (r.get("entity_id"), r.get("type"))
                    if isinstance(key[0], str) and key in seen:
                        continue  # the same line listed under two days
                    seen.add(key)
                    rows.append(r)
            yield normalise_razorpay(s, rows)


IST = timezone(timedelta(hours=5, minutes=30))
NEAR_MIDNIGHT = timedelta(hours=1)


def recon_days(created: datetime) -> list[date]:
    """The days whose settlement reconciliation may list a settlement's lines. Razorpay keys recon/combined by a day
    whose time zone it does not document, so read the UTC day AND the IST day of the settlement's creation, and the
    neighbouring IST day too when it was created within an hour of IST midnight. Lines are matched by settlement id
    and deduplicated by their entity id, so reading a day too many never doubles a line."""
    local = created.astimezone(IST)
    days = {created.astimezone(UTC).date(), local.date()}
    into = local - local.replace(hour=0, minute=0, second=0, microsecond=0)
    if into < NEAR_MIDNIGHT:
        days.add(local.date() - timedelta(days=1))
    if into >= timedelta(days=1) - NEAR_MIDNIGHT:
        days.add(local.date() + timedelta(days=1))
    return sorted(days)


def normalise_razorpay(settlement: dict, recon: list[dict]) -> ProviderSettlement:
    ref = _ref(settlement.get("id"))
    utr = settlement.get("utr") if isinstance(settlement.get("utr"), str) else None
    base = dict(provider="razorpay", ref=ref, status=_status(settlement.get("status")), utr=utr, currency="INR",
                reported_net_minor=_int(settlement.get("amount")))
    if not recon:
        return ProviderSettlement(**base, report=None, refusal="no_lines")
    return ProviderSettlement(**base, report=_csv(RAZORPAY_COLUMNS, recon))


# ── Stripe ────────────────────────────────────────────────────────────────────────────────────────────────────────
STRIPE_COLUMNS = ("automatic_payout_id", "balance_transaction_id", "reporting_category", "currency", "gross", "fee",
                  "net", "payment_intent_id", "exchange_rate", "created", "available_on")


class StripeSettlementClient(_ReadOnlyClient):
    PATHS = frozenset({"/v1/payouts", "/v1/balance_transactions"})
    BASE = STRIPE_BASE

    def __init__(self, restricted_key: str, **kw) -> None:
        super().__init__(httpx.BasicAuth(restricted_key, ""), **kw)  # Stripe's documented basic-auth form

    async def _list(self, path: str, params: list) -> list[dict]:
        items, after = [], None
        while True:
            data = await self._get(path, params + ([("starting_after", after)] if after else []))
            batch = data.get("data")
            if not isinstance(batch, list) or not all(isinstance(i, dict) for i in batch):
                raise SyncError("bad_response")
            items.extend(batch)
            if not data.get("has_more") or not batch:
                return items
            after = _ref(batch[-1].get("id"))

    async def settlements(self, since: datetime, until: datetime) -> AsyncIterator[ProviderSettlement]:
        """One payout at a time, oldest first (as Razorpay's)."""
        payouts = await self._list("/v1/payouts", [("limit", STRIPE_PAGE), ("created[gte]", int(since.timestamp())),
                                                   ("created[lte]", int(until.timestamp()))])
        for p in sorted(payouts, key=lambda p: (_int(p.get("created")), _ref(p.get("id")))):
            ref = _ref(p.get("id"))
            if p.get("automatic") is not True:  # only an automatic payout can list its balance transactions
                yield ProviderSettlement("stripe", ref, _status(p.get("status")), None,
                                         str(p.get("currency", "")).upper(), _int(p.get("amount")), None,
                                         "payout_not_automatic")
                continue
            txns = await self._list("/v1/balance_transactions", [("payout", ref), ("limit", STRIPE_PAGE),
                                                                 ("expand[]", "data.source")])
            yield normalise_stripe(p, txns)


def _intent(txn: dict) -> str | None:
    source = txn.get("source")
    if isinstance(source, dict):
        intent = source.get("payment_intent")
        if isinstance(intent, dict):
            intent = intent.get("id")
        return intent if isinstance(intent, str) else None
    return None


def normalise_stripe(payout: dict, txns: list[dict]) -> ProviderSettlement:
    ref = _ref(payout.get("id"))
    currency = payout.get("currency")
    base = dict(provider="stripe", ref=ref, status=_status(payout.get("status")), utr=None,
                currency=currency.upper() if isinstance(currency, str) else "", reported_net_minor=_int(payout.get("amount")))
    # the payout's own balance transactions move the money out, and back in if it failed; they are not its lines.
    # Without None: a line with no id must reach the parser and be refused, never dropped
    own = {t.get("id") if isinstance(t, dict) else t
           for t in (payout.get("balance_transaction"), payout.get("failure_balance_transaction"))} - {None}
    items = [{"automatic_payout_id": ref, "balance_transaction_id": t.get("id"),
              "reporting_category": t.get("reporting_category"),
              "currency": t.get("currency", "").upper() if isinstance(t.get("currency"), str) else "",
              "gross": t.get("amount"), "fee": t.get("fee"), "net": t.get("net"), "payment_intent_id": _intent(t),
              "exchange_rate": t.get("exchange_rate"), "created": t.get("created"), "available_on": t.get("available_on")}
             for t in txns if t.get("id") not in own]
    if not items:
        return ProviderSettlement(**base, report=None, refusal="no_lines")
    return ProviderSettlement(**base, report=_csv(STRIPE_COLUMNS, items))


def configured_clients(settings) -> dict:
    """The providers whose read-only credential is set; nothing else is ever contacted."""
    clients = {}
    key_id = settings.settlement_sync_razorpay_key_id
    secret = settings.settlement_sync_razorpay_key_secret
    if key_id and secret and key_id.get_secret_value() and secret.get_secret_value():
        clients["razorpay"] = RazorpaySettlementClient(key_id.get_secret_value(), secret.get_secret_value())
    stripe = settings.settlement_sync_stripe_key
    if stripe and stripe.get_secret_value():
        clients["stripe"] = StripeSettlementClient(stripe.get_secret_value())
    return clients
