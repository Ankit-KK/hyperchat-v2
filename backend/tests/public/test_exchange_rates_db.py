"""Migration 0050 against the database: the record function (the runtime roles' only write, with the 25 % band), the
newest row pricing the donation page and checkout, the donation's snapshot and its CHECK, and the loop's database
steps. Rate rows use synthetic ECB dates before 2002 (integration.cleanup_synthetic_rows removes them); the fetch
itself is mocked (test_exchange_rates_units)."""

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
DAY = date(2001, 1, 2)  # synthetic: no real ECB date is this old
BASE = {"USD": Decimal("93.003500"), "EUR": Decimal("101.904000"), "GBP": Decimal("122.034000"),
        "AED": Decimal("25.324302"), "AUD": Decimal("62.019000"), "CAD": Decimal("65.290000"),
        "PHP": Decimal("1.459357")}


def record(rates: dict, day: date = DAY, role: str = "hyperchat_app") -> int:
    with db(role) as conn:
        return conn.execute("SELECT public.exchange_rates_record(%s, %s, %s, %s, %s, %s, %s, %s)",
                            (day, *(rates[c] for c in fx.STORED))).fetchone()[0]


def age_newest() -> None:
    """As if the newest row was fetched a day ago (the function refuses a second row within 20 hours)."""
    with fixture_db() as owner:
        owner.execute("UPDATE public.exchange_rates SET fetched_at = fetched_at - interval '1 day' WHERE id = "
                      "(SELECT max(id) FROM public.exchange_rates)")


def test_the_record_function_is_the_only_write_and_refuses_a_25_percent_move_a_bad_rate_or_a_second_row_too_soon(app):
    first = record(BASE)
    with pytest.raises(psycopg.errors.CheckViolation, match="20 hours"):  # repeated calls cannot walk the rates
        record(BASE)
    age_newest()
    second = record({**BASE, "USD": BASE["USD"] * Decimal("1.2"), "PHP": BASE["PHP"] * Decimal("0.8")})
    assert second > first
    age_newest()
    for bad in ({**BASE, "USD": BASE["USD"] * Decimal("1.2") * Decimal("1.3")},  # vs the NEWEST row
                {**BASE, "USD": BASE["USD"] * Decimal("1.2"), "PHP": BASE["PHP"] * Decimal("0.8") * Decimal("0.7")},
                {**BASE, "PHP": Decimal("0")}, {**BASE, "GBP": Decimal("-1")}):
        with pytest.raises(psycopg.errors.CheckViolation):
            record(bad)
    with db() as conn:
        for sql in ("INSERT INTO public.exchange_rates (rate_date, source, usd, eur, gbp, aed, aud, cad, php) "
                    "VALUES ('2001-01-03', 'frankfurter_ecb', 1, 1, 1, 1, 1, 1, 1)",
                    "UPDATE public.exchange_rates SET usd = 1", "DELETE FROM public.exchange_rates"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
                conn.execute(sql)
    with db("hyperchat_worker") as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("SELECT count(*) FROM public.exchange_rates")
    with fixture_db() as owner:  # the owner's override for a real move that large (docs/payments-api.md)
        owner.execute("INSERT INTO public.exchange_rates (rate_date, source, usd, eur, gbp, aed, aud, cad, php) "
                      "VALUES (%s, 'owner_override', 200, 101.904, 122.034, 54.457, 62.019, 65.29, 1.459357)", (DAY,))


def test_the_newest_row_prices_the_donation_page(app):
    make_streamer("authtest-fx-page")
    before = app.get(f"{P}/authtest-fx-page/pricing", params={"currency": "USD"}).json()
    assert before["min_text"] == 0.5  # built-in: 40 / 89
    record({**BASE, "USD": Decimal("80")})
    age_newest()
    record({**BASE, "USD": Decimal("99.9")})  # within 25 % of the row before it
    with fixture_db() as owner:
        owner.execute("INSERT INTO public.exchange_rates (rate_date, source, usd, eur, gbp, aed, aud, cad, php) "
                      "VALUES (%s, 'owner_override', 20, 101.904, 122.034, 25.324302, 62.019, 65.29, 1.459357)",
                      (DAY,))
    after = app.get(f"{P}/authtest-fx-page/pricing", params={"currency": "USD"}).json()
    assert after["min_text"] == 2.0  # the newest row: 40 / 20


def test_checkout_snapshots_the_newest_rate_and_its_row_and_the_check_holds_the_identity(client):  # noqa: F811
    sid = make_streamer("authtest-fx-co")
    rate_id = record(BASE, day=datetime.now(UTC).date())  # checkout (0056) takes only a rate dated within 7 days
    try:
        out = checkout(client, "authtest-fx-co", amount="10", currency="USD")
    finally:  # back to a synthetic date, so cleanup_synthetic_rows removes the row (with this test's donations)
        with fixture_db() as owner:
            owner.execute("UPDATE public.exchange_rates SET rate_date = %s WHERE id = %s", (DAY, rate_id))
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


def test_before_any_row_checkout_snapshots_the_built_in_rate(client):  # noqa: F811
    make_streamer("authtest-fx-none")
    out = checkout(client, "authtest-fx-none", amount="100")
    with db() as conn:
        assert conn.execute("SELECT exchange_rate_inr, exchange_rate_id FROM public.donations WHERE order_id = %s",
                            (out["order_id"],)).fetchone() == (Decimal("1.000000"), None)


def test_the_loops_database_steps_record_read_and_alert_once(app):
    factory = connection_factory(Settings())  # the API / worker role
    newest = asyncio.run(_newest(factory))
    assert newest is fx.BUILT_IN
    u = fx.RatesUpdater(factory, None, None, poll_seconds=60)
    rate_id = asyncio.run(u._record(DAY, BASE))
    newest = asyncio.run(_newest(factory))
    assert (newest.id, newest.rate_date, newest.to_inr["USD"], newest.to_inr["INR"]) == (rate_id, DAY, BASE["USD"], 1)
    assert newest.fetched_at > datetime.now(UTC) - timedelta(minutes=5)
    assert asyncio.run(u._alerted_since("exchange_rates_stale", newest.fetched_at)) is False
    with fixture_db() as owner:
        owner.execute("INSERT INTO public.system_alerts (source, severity, message, context) VALUES ('worker', "
                      "'error', 'http_503', '{\"kind\": \"exchange_rates_stale\"}')")
        try:
            assert asyncio.run(u._alerted_since("exchange_rates_stale", newest.fetched_at)) is True
            assert asyncio.run(u._alerted_since("exchange_rates_rejected", newest.fetched_at)) is False
        finally:
            owner.execute("DELETE FROM public.system_alerts WHERE context->>'kind' = 'exchange_rates_stale'")


async def _newest(factory):
    return await fx.RatesUpdater(factory, None, None, poll_seconds=60)._newest()
