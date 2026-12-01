"""Live exchange rates (migration 0050, owner 2026-11-29): the European Central Bank's daily reference rates through
Frankfurter, refreshed once a day by the worker, price the donation page (E2) and checkout.

Source: GET https://api.frankfurter.dev/v2/rates?base=EUR&quotes=INR,USD,GBP,AUD,CAD,PHP&providers=ecb (docs:
https://frankfurter.dev/docs/). v2 blends many providers unless `providers=ecb` is given; the old api.frankfurter.app
host redirects to the deprecated v1 API, so the URL is pinned and redirects are never followed. The answer is a JSON
array of {date, base, quote, rate}: one record per quote, all for the latest ECB publication day (a weekend or holiday
answers the last working day's date). AED is not an ECB currency: it is derived from USD at the fixed peg 3.6725.

INR per one unit of a currency = EUR->INR / EUR->currency, kept at 6 decimals. A fetch is refused (and alerted once,
`exchange_rates_rejected`) unless it has exactly the six quotes, base EUR, one date (not in the future, at most 7 days
old) and finite positive rates, and no currency moved 25 % or more from the newest stored rates (or the built-in table
before the first fetch); the database function public.exchange_rates_record refuses the same move, and a second row
within 20 hours. Refused or failed fetches keep the last good rates and
donations go on; once the newest rates were fetched more than 3 days ago (by fetch time, not the ECB date, so a long
holiday weekend with a healthy source is not stale) `exchange_rates_stale` is alerted once, until a fetch succeeds.
A real move of 25 % or more is entered by the owner (docs/payments-api.md, "Exchange rates").

Hardening (security audit run-6): the answer is read streamed, at most MAX_RESPONSE_BYTES within DEADLINE_SECONDS (the
real one is six short records); NaN and Infinity are refused in the JSON and again right before the database call; and
because the band is per fetch, accepted moves that together reach it against the rates stored a week earlier
(ANCHOR_AGE, or the oldest row) raise `exchange_rates_moved` for the owner to check. Nothing is refused for that.
"""

import asyncio
import json
import logging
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
MAX_MOVE = Decimal("0.25")  # database/migrations/versions/0050_exchange_rates.py MAX_MOVE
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
    fetched_at: datetime | None = None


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


def check_move(new: dict[str, Decimal], previous: Rates) -> None:
    """Refuse a move of 25 % or more in any currency against the newest rates (or the built-in table)."""
    for code in STORED:
        if abs(new[code] / previous.to_inr[code] - 1) >= MAX_MOVE:
            raise Rejected(f"moved_{code.lower()}")


_LATEST = f"SELECT id, rate_date, fetched_at, {', '.join(STORED)} FROM public.exchange_rates ORDER BY id DESC LIMIT 1"


# the newest row fetched at least ANCHOR_AGE ago, else the oldest row
_ANCHOR = f"""
    SELECT id, rate_date, fetched_at, {', '.join(STORED)} FROM (
        (SELECT 0 AS rank, * FROM public.exchange_rates WHERE fetched_at <= %s ORDER BY id DESC LIMIT 1)
        UNION ALL (SELECT 1 AS rank, * FROM public.exchange_rates ORDER BY id LIMIT 1)) r
    ORDER BY rank LIMIT 1"""


def _rates(row) -> Rates:
    return Rates({"INR": Decimal(1), **{c: row[c.lower()] for c in STORED}}, id=row["id"], rate_date=row["rate_date"],
                 fetched_at=row["fetched_at"])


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
    """The worker loop: fetch once a day (due by the newest row's fetch time), retry sooner after a failure, alert once
    per refused or stale episode. Each pass is one short transaction; donations are never blocked."""

    def __init__(self, connection_factory, alerts, client: httpx.AsyncClient, *, poll_seconds: float,
                 clock=lambda: datetime.now(UTC)) -> None:
        self._conn, self.alerts, self.client, self.poll_seconds, self.clock = (connection_factory, alerts, client,
                                                                               poll_seconds, clock)

    async def _newest(self) -> Rates:
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            return await latest(cur)

    async def _anchor(self) -> Rates | None:
        """The stored rates the accepted walk is measured against (None while there are none)."""
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(_ANCHOR, (self.clock() - ANCHOR_AGE,))
            row = await cur.fetchone()
            return None if row is None else _rates(row)

    async def _alerted_since(self, kind: str, since: datetime | None) -> bool:
        async with self._conn() as conn, conn.cursor() as cur:
            await cur.execute("SELECT EXISTS (SELECT 1 FROM public.system_alerts WHERE context->>'kind' = %s "
                              "AND (%s::timestamptz IS NULL OR created_at > %s))", (kind, since, since))
            return (await cur.fetchone())[0]

    async def _alert_once(self, kind: str, code: str, newest: Rates) -> None:
        if await self._alerted_since(kind, newest.fetched_at):
            return
        await self.alerts.record(kind=kind, source="worker", code=code,
                                 rate_id=str(newest.id) if newest.id else "built_in",
                                 rate_date=newest.rate_date.isoformat() if newest.rate_date else "none")

    async def _record(self, day: date, rates: dict[str, Decimal]) -> int:
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT public.exchange_rates_record(%s, %s, %s, %s, %s, %s, %s, %s)",
                              (day, *(rates[c] for c in STORED)))
            return (await cur.fetchone())[0]

    async def run_once(self) -> str:
        """One pass: 'not_due', 'recorded', or the refusal / failure code."""
        newest = await self._newest()
        now = self.clock()
        if newest.fetched_at is not None and now - newest.fetched_at < FETCH_EVERY:
            return "not_due"
        try:
            day, rates = parse(await fetch(self.client))
            if day > now.date() or now.date() - day > MAX_AGE:  # answering, but not today's publication
                raise Rejected("old_date")
            finite(rates)  # never a NaN or Infinity to the database (exchange_rates_record does not refuse NaN yet)
            check_move(rates, newest)
        except (Rejected, httpx.HTTPError, asyncio.TimeoutError) as exc:
            code = str(exc) if isinstance(exc, Rejected) else "unavailable"
            log.warning("exchange rates not updated", extra={"reason": code})
            if isinstance(exc, Rejected) and not code.startswith("http_"):  # the answer itself is wrong
                await self._alert_once("exchange_rates_rejected", code, newest)
            if newest.fetched_at is None or now - newest.fetched_at > STALE_AFTER:
                await self._alert_once("exchange_rates_stale", code, newest)
            return code
        try:
            rate_id = await self._record(day, rates)
        except psycopg.errors.CheckViolation:  # the database's own band check (a concurrent row moved the base)
            log.warning("exchange rates not updated", extra={"reason": "refused_by_database"})
            await self._alert_once("exchange_rates_rejected", "refused_by_database", newest)
            return "refused_by_database"
        log.info("exchange rates recorded", extra={"rate_id": rate_id, "rate_date": day.isoformat()})
        anchor = await self._anchor()
        moved = [c for c in STORED if anchor is not None and abs(rates[c] / anchor.to_inr[c] - 1) >= MAX_MOVE]
        if moved:  # within the band per fetch, past it in total: the owner checks it (run-6 hardening)
            await self.alerts.record(kind="exchange_rates_moved", source="worker", code=f"moved_{moved[0].lower()}",
                                     rate_id=str(rate_id), anchor_id=str(anchor.id),
                                     anchor_date=anchor.rate_date.isoformat() if anchor.rate_date else "none")
        return "recorded"

    async def run(self, stop: asyncio.Event) -> None:
        log.info("exchange rates started", extra={"poll_s": self.poll_seconds})
        while not stop.is_set():
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - e.g. the database is down: try again next pass
                log.warning("exchange rates pass failed", extra={
                    "reason": "database_unavailable" if isinstance(exc, psycopg.Error) else "internal_error",
                    "error": type(exc).__name__})
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.poll_seconds)
            except TimeoutError:
                pass
        log.info("exchange rates stopped")
