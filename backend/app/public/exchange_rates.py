"""Live exchange rates (migration 0050, owner 2026-11-29; F-1 / migration 0065, owner F1-1 2026-12-03): the European
Central Bank's daily reference rates through Frankfurter price the donation page (E2) and non-INR checkout (INR is 1).
They are provisional checkout rates, never settlement FX (that is the ledger's, GP PDP v1.2).

Since 0065 they are recorded only by their own unit, as hyperchat_rates (python -m app.public.exchange_rates,
deploy/systemd/hyperchat[-prod]-rates.*); the API and worker can no longer record them. The database judges each
fetch (exchange_rates_record): a move of MAX_MOVE (10 %) or more against the newest version, or MAX_MOVE_ANCHOR (15 %)
or more against the 7-day reference, a publication date in the future, more than 7 days old or before the newest
version's, and an empty table (the first version is an audited owner override) are refused, each with a protected
alert the database writes itself; the same publication date with the same rates (a weekend, an ECB holiday) is no new
version, it confirms the newest one. This module validates the answer, asks the database, and reports each failed
fetch (exchange_rates_report_failure), from which the database alerts repeated failures and stale rates. The worker's
stale_watch asks the database for staleness hourly, so a stopped rates unit is noticed too. The text below describes
the fetch itself. Before 0065 this module wrote exchange_rates_rejected / _stale / _moved through the runtime alert
writer; 0065 took those kinds off it (requirement 6).

Source: GET https://api.frankfurter.dev/v2/rates?base=EUR&quotes=INR,USD,GBP,AUD,CAD,PHP&providers=ecb (docs:
https://frankfurter.dev/docs/). v2 blends many providers unless `providers=ecb` is given; the old api.frankfurter.app
host redirects to the deprecated v1 API, so the URL is pinned and redirects are never followed. The answer is a JSON
array of {date, base, quote, rate}: one record per quote, all for the latest ECB publication day (a weekend or holiday
answers the last working day's date). AED is not an ECB currency: it is derived from USD at the fixed peg 3.6725.

INR per one unit of a currency = EUR->INR / EUR->currency, kept at 6 decimals. An answer that is not exactly the six
quotes, base EUR, one date and finite positive rates is a failed fetch (reported to the database, never recorded).
The bounds, the reference and the publication-date rules are the database's (migration 0065). Refused or failed
fetches keep the last good rates and donations go on. A real move beyond the bounds is entered by the owner
(docs/payments-api.md, "Exchange rates").

Hardening (security audit run-6): the answer is read streamed, at most MAX_RESPONSE_BYTES within DEADLINE_SECONDS (the
real one is six short records); NaN and Infinity are refused in the JSON and again right before the database call.
"""

import asyncio
import json
import logging
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, DecimalException

import httpx
import psycopg
from psycopg.rows import dict_row

from app.public.pricing import EXCHANGE_RATES_TO_INR

log = logging.getLogger("hyperchat.exchange_rates")

URL = "https://api.frankfurter.dev/v2/rates"
PARAMS = {"base": "EUR", "quotes": "INR,USD,GBP,AUD,CAD,PHP", "providers": "ecb"}
QUOTES = frozenset(PARAMS["quotes"].split(","))
AED_PER_USD = Decimal("3.6725")  # the UAE dirham's fixed peg (owner 2026-11-29)
MAX_MOVE = Decimal("0.10")  # migration 0065 MAX_MOVE_ROW (0050 was 0.25); owner decision F1-1 (approved 2026-12-03)
MAX_MOVE_ANCHOR = Decimal("0.15")  # migration 0065 MAX_MOVE_ANCHOR: against the 7-day reference; owner decision F1-1
MAX_AGE = timedelta(days=7)  # an ECB date older than this (or in the future) is refused: the source is not current
RATE_FRESH_DAYS = 7  # SEC (finding 5): a non-INR donation's stored rate must be at most this old; checkout and
# migration 0056's donations_authenticity_guard share this bound (a test asserts they are equal)
RATE_SUPERSEDE_GRACE_MINUTES = 10  # 0056's guard also refuses a rate row superseded longer ago than this; checkout
# always snapshots the newest row (_LATEST), so this only covers a fetch landing between its read and its INSERT
STALE_AFTER = timedelta(days=3)
FETCH_EVERY = timedelta(hours=24)
STORED = ("USD", "EUR", "GBP", "AED", "AUD", "CAD", "PHP")  # the exchange_rates columns; INR is 1
_PLACES = Decimal("0.000001")
MAX_RESPONSE_BYTES = 64 * 1024
DEADLINE_SECONDS = 30.0  # the whole fetch, however the answer trickles (httpx timeouts are per phase)
ANCHOR_AGE = timedelta(days=7)
assert set(STORED) | {"INR"} == set(EXCHANGE_RATES_TO_INR)


@dataclass(frozen=True)
class Rates:
    """INR per one unit of each supported currency. id None = the built-in table (no successful fetch yet)."""
    to_inr: dict[str, Decimal]
    id: int | None = None
    rate_date: date | None = None
    fetched_at: datetime | None = None  # the version's first fetch
    confirmed_at: datetime | None = None  # its last fetch (a republication confirms it; migration 0065)


BUILT_IN = Rates({k: Decimal(str(v)) for k, v in EXCHANGE_RATES_TO_INR.items()})


class Rejected(ValueError):
    """A fetched answer that is not used; the message is a short reason code."""


def _rate(value) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise Rejected("bad_rate")
    rate = Decimal(value)
    if not rate.is_finite() or rate <= 0:
        raise Rejected("bad_rate")
    return rate


def parse(payload) -> tuple[date, dict[str, Decimal]]:
    """(ECB date, INR per unit of each supported currency) from the v2 answer (parsed with parse_float=Decimal)."""
    if not isinstance(payload, list) or len(payload) != len(QUOTES):
        raise Rejected("bad_shape")
    eur, days = {}, set()
    for record in payload:
        if (not isinstance(record, dict) or record.get("base") != "EUR" or not isinstance(record.get("quote"), str)
                or record["quote"] not in QUOTES or not isinstance(record.get("date"), str)):
            raise Rejected("bad_shape")
        eur[record["quote"]] = _rate(record.get("rate"))
        days.add(record["date"])
    if set(eur) != QUOTES or len(days) != 1:
        raise Rejected("bad_shape")
    try:
        day = date.fromisoformat(days.pop())
    except ValueError:
        raise Rejected("bad_date") from None
    try:
        inr = eur["INR"]
        to_inr = {"EUR": inr, **{q: inr / eur[q] for q in QUOTES - {"INR"}}}
        to_inr["AED"] = to_inr["USD"] / AED_PER_USD
        rates = {k: v.quantize(_PLACES, ROUND_HALF_UP) for k, v in to_inr.items()}
    except (DecimalException, ZeroDivisionError):  # Overflow too, not only InvalidOperation (run-6)
        raise Rejected("bad_rate") from None
    finite(rates)
    return day, rates


def finite(rates: dict[str, Decimal]) -> None:
    """Every rate a finite, positive number (no NaN, no Infinity): checked again right before the database call."""
    if not all(isinstance(v, Decimal) and v.is_finite() and v > 0 for v in rates.values()):
        raise Rejected("bad_rate")


_LATEST = (f"SELECT id, rate_date, fetched_at, confirmed_at, {', '.join(STORED)} FROM public.exchange_rates "
           "ORDER BY id DESC LIMIT 1")


def _rates(row) -> Rates:
    return Rates({"INR": Decimal(1), **{c: row[c.lower()] for c in STORED}}, id=row["id"], rate_date=row["rate_date"],
                 fetched_at=row["fetched_at"], confirmed_at=row.get("confirmed_at"))


async def latest(cur) -> Rates:
    """The newest stored rates, or the built-in table while there are none (a dict_row cursor)."""
    await cur.execute(_LATEST)
    row = await cur.fetchone()
    return BUILT_IN if row is None else _rates(row)


def _no_constant(name: str):
    raise ValueError(name)  # NaN, Infinity, -Infinity: never a rate


async def fetch(client: httpx.AsyncClient) -> list:
    async def read() -> bytes:
        async with client.stream("GET", URL, params=PARAMS, follow_redirects=False) as response:
            if response.status_code != 200:
                raise Rejected(f"http_{response.status_code}")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > MAX_RESPONSE_BYTES:
                    raise Rejected("too_large")
            return bytes(body)
    raw = await asyncio.wait_for(read(), DEADLINE_SECONDS)
    try:
        return json.loads(raw, parse_float=Decimal, parse_constant=_no_constant)
    except ValueError:
        raise Rejected("bad_json") from None


class RatesUpdater:
    """One pass of the rates unit (migration 0065, F-1): fetch once a day (due by the newest version's last CONFIRMED
    fetch, so a weekend or holiday republication counts as a healthy fetch), validate the answer's shape and date, and
    let the database record it. The database alone judges moves against the newest version and the 7-day reference,
    and writes the protected alerts (refused moves, recorded moves, stale rates, repeated failures); this pass only
    reports each failed fetch to it (exchange_rates_report_failure). Each step is one short transaction; donations are
    never blocked."""

    def __init__(self, connection_factory, client: httpx.AsyncClient, *, poll_seconds: float = 3600,
                 clock=lambda: datetime.now(UTC)) -> None:
        self._conn, self.client, self.poll_seconds, self.clock = connection_factory, client, poll_seconds, clock

    async def _newest(self) -> Rates:
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            return await latest(cur)

    async def _record(self, day: date, rates: dict[str, Decimal]) -> int | None:
        """The new or republished version's id, or None when the database refused it (it alerted that itself)."""
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT public.exchange_rates_record(%s, %s, %s, %s, %s, %s, %s, %s)",
                              (day, *(rates[c] for c in STORED)))
            return (await cur.fetchone())[0]

    async def _report_failure(self, code: str) -> None:
        """Counted by the database, which alerts repeated failures and stale rates (never this process)."""
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT public.exchange_rates_report_failure(%s)", (code,))

    async def run_once(self) -> str:
        """One pass: 'not_due', 'recorded', 'republished', or the refusal / failure code."""
        newest = await self._newest()
        now = self.clock()
        if newest.confirmed_at is not None and now - newest.confirmed_at < FETCH_EVERY:
            return "not_due"
        try:
            day, rates = parse(await fetch(self.client))
            if day > now.date() or now.date() - day > MAX_AGE:  # answering, but not a current publication
                raise Rejected("old_date")
            finite(rates)  # never a NaN or Infinity to the database
        except (Rejected, httpx.HTTPError, asyncio.TimeoutError) as exc:
            code = str(exc) if isinstance(exc, Rejected) else "unavailable"
            log.warning("exchange rates not updated", extra={"reason": code})
            await self._report_failure(code)
            return code
        try:
            rate_id = await self._record(day, rates)
        except psycopg.errors.CheckViolation:  # a second version within 20 hours (a concurrent pass) or a bad rate
            rate_id, code = None, "refused_by_database"
        else:
            code = "refused_by_database"
        if rate_id is None:  # refused: the database wrote its protected alert (or the call raised)
            log.warning("exchange rates not updated", extra={"reason": code})
            await self._report_failure(code)
            return code
        if rate_id == newest.id:
            log.info("exchange rates republished", extra={"rate_id": rate_id, "rate_date": day.isoformat()})
            return "republished"
        log.info("exchange rates recorded", extra={"rate_id": rate_id, "rate_date": day.isoformat()})
        return "recorded"


async def check_stale(connection_factory) -> bool:
    """The worker's watchdog (migration 0065): the database derives staleness itself and alerts once a day, so the
    rates being stale is reported even while the rates unit is down. True when it wrote an alert."""
    async with connection_factory() as conn, conn.cursor() as cur:
        await cur.execute("SELECT public.exchange_rates_check_stale()")
        return bool((await cur.fetchone())[0])


async def stale_watch(connection_factory, stop: asyncio.Event, every_seconds: float = 3600) -> None:
    while not stop.is_set():
        try:
            if await check_stale(connection_factory):
                log.warning("exchange rates stale (alerted by the database)")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - e.g. the database is down: check again next hour
            log.warning("exchange rates stale check failed", extra={
                "reason": "database_unavailable" if isinstance(exc, psycopg.Error) else "internal_error",
                "error": type(exc).__name__})
        try:
            await asyncio.wait_for(stop.wait(), timeout=every_seconds)
        except TimeoutError:
            pass


# ── F-1 (migration 0065): the writer runs under its own role, never the API's credential ──────────────────────────
ROLE = "hyperchat_rates"


def build_client() -> httpx.AsyncClient:
    # run-6: no proxy or CA settings from the environment, a bound for each phase (fetch() caps the body)
    return httpx.AsyncClient(timeout=httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0), trust_env=False,
                             headers={"User-Agent": "HyperChat-exchange-rates/1.0"})


async def run_cli(settings) -> int:
    """One pass (deploy/systemd/hyperchat-rates.timer runs it hourly; run_once answers not_due within FETCH_EVERY).
    Exit 0 recorded or not due, 1 refused or failed, 2 refused to start."""
    if settings.db_user != ROLE:  # fail closed: the API's credential can no longer record (0065), and must not try
        print(f"refused: HYPERCHAT_DB_USER must be {ROLE}", file=sys.stderr)
        return 2
    if not settings.exchange_rates_enabled:
        print("exchange rates: disabled (HYPERCHAT_EXCHANGE_RATES_ENABLED is not true)")
        return 0
    from app.cli import connection_factory  # the CLI's one-connection factory
    client = build_client()
    try:
        code = await RatesUpdater(connection_factory(settings), client).run_once()
    finally:
        await client.aclose()
    print(f"exchange rates: {code}")
    return 0 if code in ("recorded", "republished", "not_due") else 1


def main() -> int:
    from app.core.config import get_settings
    from app.core.logging import configure_logging
    settings = get_settings()
    configure_logging(settings.log_level)
    return asyncio.run(run_cli(settings))


if __name__ == "__main__":
    raise SystemExit(main())
