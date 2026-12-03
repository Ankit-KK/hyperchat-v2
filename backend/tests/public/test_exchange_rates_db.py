"""Migrations 0050 and 0065 (F-1, owner F1-1) against the database, through the application: the newest version pricing
the donation page and checkout, the donation's snapshot and its CHECK, INR checkout untouched, and the rates unit's
database steps (record, republication, failure report, the worker's stale check). The writer's rules themselves are
tested at the database level (database/tests/test_migrations.py, test_0065_*). Rate rows carry today's publication
date while a test runs (0065 refuses historical ones); the autouse fixture below re-dates them before 2002 afterwards,
so integration.cleanup_synthetic_rows removes them. The fetch itself is mocked (test_exchange_rates_units)."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import psycopg
import pytest

from app.cli import connection_factory
from app.core.config import Settings
from app.public import exchange_rates as fx
from tests.integration import db, fixture_db, make_streamer, requires_db
from tests.payments.test_payments_db import checkout, client, rz_env  # noqa: F401 - the checkout fixtures

pytestmark = requires_db
P = "/api/v1/public/streamers"
SYNTHETIC = date(2001, 1, 2)  # where the fixture moves this test's rows: no real ECB date is this old
BASE = {"USD": Decimal("93.003500"), "EUR": Decimal("101.904000"), "GBP": Decimal("122.034000"),
        "AED": Decimal("25.324302"), "AUD": Decimal("62.019000"), "CAD": Decimal("65.290000"),
        "PHP": Decimal("1.459357")}
COLUMNS = "rate_date, source, usd, eur, gbp, aed, aud, cad, php"


def today() -> date:
    return datetime.now(UTC).date()


@pytest.fixture(autouse=True)
def synthetic_rates(env):  # after env: its cleanup runs before this setup and after this teardown
    """Every rate row a test writes is re-dated before 2002 afterwards (cleanup_synthetic_rows removes those)."""
    with fixture_db() as owner:
        before = owner.execute("SELECT coalesce(max(id), 0) FROM public.exchange_rates").fetchone()[0]
        assert owner.execute("SELECT count(*) FROM public.exchange_rates").fetchone()[0] == 0, "a clean rates table"
    yield
    with fixture_db() as owner:
        owner.execute("UPDATE public.exchange_rates SET rate_date = %s WHERE id > %s", (SYNTHETIC, before))


def record(rates: dict, day: date | None = None, role: str = fx.ROLE) -> int | None:
    with db(role) as conn:
        return conn.execute("SELECT public.exchange_rates_record(%s, %s, %s, %s, %s, %s, %s, %s)",
                            (day or today(), *(rates[c] for c in fx.STORED))).fetchone()[0]


def override(rates: dict, day: date | None = None) -> int:
    """The owner's audited override (docs/payments-api.md): the first version on an empty table, or a real move."""
    with fixture_db() as owner:
        return owner.execute(f"INSERT INTO public.exchange_rates ({COLUMNS}) VALUES (%s, 'owner_override', "
                             "%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                             (day or today(), *(rates[c] for c in fx.STORED))).fetchone()[0]


def age(rid: int, interval: str = "1 day") -> None:
    """As if the version was fetched (and last confirmed) `interval` ago."""
    with fixture_db() as owner:
        owner.execute(f"UPDATE public.exchange_rates SET fetched_at = fetched_at - interval '{interval}', "
                      f"confirmed_at = confirmed_at - interval '{interval}' WHERE id = %s", (rid,))


def test_only_the_rates_role_records_and_no_runtime_role_writes_the_table(app):
    seed = override(BASE, today() - timedelta(days=1))
    age(seed)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):  # 0065: the API / worker credential no longer records
        record({**BASE, "USD": BASE["USD"] * Decimal("1.01")}, role="hyperchat_app")
    assert record({**BASE, "USD": BASE["USD"] * Decimal("1.01")}) > seed  # today: a new publication
    with db() as conn:
        for sql in (f"INSERT INTO public.exchange_rates ({COLUMNS}) VALUES (current_date, 'frankfurter_ecb', "
                    "1, 1, 1, 1, 1, 1, 1)", "UPDATE public.exchange_rates SET usd = 1",
                    "DELETE FROM public.exchange_rates"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
                conn.execute(sql)
    with db("hyperchat_worker") as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("SELECT count(*) FROM public.exchange_rates")


def test_the_newest_version_prices_the_donation_page(app):
    make_streamer("authtest-fx-page")
    before = app.get(f"{P}/authtest-fx-page/pricing", params={"currency": "USD"}).json()
    assert before["min_text"] == 0.5  # built-in: 40 / 89
    seed = override({**BASE, "USD": Decimal("80")}, today() - timedelta(days=1))
    age(seed)
    record({**BASE, "USD": Decimal("87")})  # 8.75 %: within 10 % of the newest and 15 % of the reference
    override({**BASE, "USD": Decimal("20")})  # the owner's audited override (a real move that large)
    after = app.get(f"{P}/authtest-fx-page/pricing", params={"currency": "USD"}).json()
    assert after["min_text"] == 2.0  # the newest version: 40 / 20


def test_checkout_snapshots_the_newest_rate_and_its_row_and_the_check_holds_the_identity(client):  # noqa: F811
    sid = make_streamer("authtest-fx-co")
    rate_id = override(BASE, today() - timedelta(days=1))  # checkout (0056) takes a rate dated within 7 days
    out = checkout(client, "authtest-fx-co", amount="10", currency="USD")
    with db() as conn:
        row = conn.execute("SELECT amount, amount_inr, exchange_rate_inr, exchange_rate_id FROM public.donations "
                           "WHERE order_id = %s", (out["order_id"],)).fetchone()
    assert row == (Decimal("10.00"), Decimal("930.04"), Decimal("93.003500"), rate_id)
    insert = ("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, amount_inr, "
              "exchange_rate_inr, exchange_rate_id, payment_status, moderation_status) "
              "VALUES (%s, %s, 'D', 10, 'USD', %s, %s, %s, 'success', 'pending')")
    with fixture_db() as owner:  # the audit identity and the reference rule, for every role (the owner included)
        for inr, rate, ref in ((Decimal("930.05"), BASE["USD"], rate_id), (Decimal("930.04"), None, rate_id)):
            with pytest.raises(psycopg.errors.CheckViolation), owner.transaction():
                owner.execute(insert, (sid, "authtest-fx-bad", inr, rate, ref))
    # requirement 7: a later version (and a later override) never changes an existing donation's snapshot
    age(rate_id)
    assert record({**BASE, "USD": BASE["USD"] * Decimal("1.05")}) is not None  # a new version (today)
    override({**BASE, "USD": BASE["USD"] * Decimal("2")})
    with db() as conn:
        assert conn.execute("SELECT amount, amount_inr, exchange_rate_inr, exchange_rate_id FROM public.donations "
                            "WHERE order_id = %s", (out["order_id"],)).fetchone() == row


def test_inr_checkout_is_unaffected_and_needs_no_rate(client):  # noqa: F811
    """INR is 1: an INR checkout snapshots 1 and no rate row, whether or not rates exist (an empty table here)."""
    make_streamer("authtest-fx-none")
    out = checkout(client, "authtest-fx-none", amount="100")
    with db() as conn:
        assert conn.execute("SELECT exchange_rate_inr, exchange_rate_id FROM public.donations WHERE order_id = %s",
                            (out["order_id"],)).fetchone() == (Decimal("1.000000"), None)


def test_the_units_database_steps_record_republish_report_and_the_worker_checks_staleness(app):
    rates_factory = connection_factory(Settings(db_user=fx.ROLE))  # 0065: the rates unit's own role
    u = fx.RatesUpdater(rates_factory, None)
    assert asyncio.run(u._newest()) is fx.BUILT_IN
    assert asyncio.run(u._record(today(), BASE)) is None  # empty table: no reference (an owner override seeds it)
    seed = override(BASE)
    newest = asyncio.run(u._newest())
    assert (newest.id, newest.rate_date, newest.to_inr["USD"], newest.to_inr["INR"]) == (seed, today(), BASE["USD"], 1)
    assert newest.fetched_at > datetime.now(UTC) - timedelta(minutes=5) and newest.confirmed_at >= newest.fetched_at
    age(seed, "2 days")
    assert asyncio.run(u._record(today(), BASE)) == seed  # the same publication and rates: no new version
    again = asyncio.run(u._newest())
    assert again.id == seed and again.confirmed_at > newest.confirmed_at  # confirmed now: current, not stale
    for _ in range(3):  # three failed fetches since the last confirmed one: one fetch_failing alert
        asyncio.run(u._report_failure("http_503"))
    app_factory = connection_factory(Settings())  # the worker's role: its stale check derives the fact itself
    assert asyncio.run(fx.check_stale(app_factory)) is False  # confirmed just now
    age(seed, "4 days")
    assert asyncio.run(fx.check_stale(app_factory)) is True
    assert asyncio.run(fx.check_stale(app_factory)) is False  # once a day
    with fixture_db() as owner:
        kinds = [r[0] for r in owner.execute("SELECT context->>'kind' FROM public.system_alerts WHERE source = "
                                             "'exchange_rates' ORDER BY created_at").fetchall()]
    assert kinds == ["exchange_rates_refused", "exchange_rates_owner_override", "exchange_rates_fetch_failing",
                     "exchange_rates_not_current"]
