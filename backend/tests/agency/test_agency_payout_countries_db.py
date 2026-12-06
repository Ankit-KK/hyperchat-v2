"""Partner Program (9001): international agency support, fail-closed. No country is enabled by default; a country row
is an owner-only record (written here as the owner, TEST-ONLY, in user-assigned ISO codes X? so no other suite sees it).

Covered: every agency starts 'country_not_enabled'; the newest country row is in force; a country row needs known,
distinct currencies (and at least one when enabled); thresholds and invoices refuse an unknown currency (route and
trigger); the portal dashboard and the admin agency view show availability without evidence; grants and append-only."""

import uuid

import psycopg
import pytest

from tests.agency.test_agency_commission_rates_db import admin
from tests.agency.test_agency_invoicing_db import claim, partner, store, submit, threshold, upload  # noqa: F401
from tests.agency.test_agency_portal_db import AGENCY, owner, portal  # noqa: F401 (portal: the fixture)
from tests.integration import db, fixture_db, requires_db

pytestmark = requires_db
AG = "/api/v1/admin/agencies"


def relocate(agency_id: str, code: str) -> None:
    """TEST-ONLY: move the agency to a user-assigned country code nobody else enables."""
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET country_code = %s WHERE id = %s", (code, agency_id))


def country(code: str, enabled: bool, currencies: tuple = ("INR",), required: dict | None = None) -> None:
    """TEST-ONLY: the owner's country record (the real one carries G2 / tax evidence)."""
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.agency_payout_countries (country_code, payouts_enabled, currencies, "
                     "required_fields, evidence, reason, recorded_by) VALUES (%s, %s, %s, %s, '{\"fixture\": true}', "
                     "'test', 'test')", (code, enabled, list(currencies), psycopg.types.json.Jsonb(required or {})))


@pytest.fixture(autouse=True)
def _forget_countries():
    yield
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.agency_payout_countries DISABLE TRIGGER agency_payout_countries_append_only")
        conn.execute("DELETE FROM public.agency_payout_countries WHERE reason = 'test'")
        conn.execute("ALTER TABLE public.agency_payout_countries ENABLE TRIGGER agency_payout_countries_append_only")


def availability(agency_id: str) -> tuple:
    with db() as conn:
        return conn.execute("SELECT o_available, o_reason, o_currencies FROM public.agency_payout_availability(%s)",
                            (agency_id,)).fetchone()


def test_no_country_is_enabled_by_default_and_the_newest_row_decides(portal):  # noqa: F811
    b, headers, agency_id = owner(portal, "apc-default")
    assert availability(agency_id) == (False, "country_not_enabled", [])
    assert b.get("/api/v1/agency/dashboard", headers=AGENCY).json()["payouts"] == {
        "available": False, "reason": "country_not_enabled", "currencies": []}
    assert availability(str(uuid.uuid4())) == (False, "not_found", [])
    relocate(agency_id, "XA")
    country("XA", True, ("INR", "USD"))
    assert availability(agency_id) == (False, "unverified", ["INR", "USD"])  # 9002: the country, then a verification
    ab, ah = admin(portal, "apc-default-root")
    r = ab.get(f"{AG}/{agency_id}", headers=ah)
    assert r.status_code == 200 and r.json()["payouts"] == {"available": False, "reason": "unverified",
                                                             "currencies": ["INR", "USD"]}
    assert "evidence" not in r.text and "required_fields" not in r.text
    country("XA", False, ())  # a later record turns it off again
    assert availability(agency_id) == (False, "country_not_enabled", [])


@pytest.mark.parametrize("currencies, enabled", [(("ZZZ",), True), (("INR", "INR"), True), ((), True),
                                                 (("inr",), False)])
def test_a_country_row_needs_known_distinct_currencies(currencies, enabled):
    with pytest.raises(psycopg.errors.CheckViolation):
        country("XB", enabled, currencies)


def test_an_unknown_currency_is_refused_for_thresholds_and_invoices(portal, store):  # noqa: F811
    b, headers, agency_id, aff = partner(portal, "apc-currency")
    r = threshold(portal, agency_id, 5000, currency="XYZ")
    assert (r.status_code, r.json()["error"]) == (422, "This currency is not supported for agency invoices")
    with fixture_db() as conn, pytest.raises(psycopg.errors.CheckViolation, match="unknown_currency"):
        conn.execute("INSERT INTO public.agency_invoice_thresholds (agency_id, currency, minimum_minor, set_by, "
                     "reason) VALUES (%s, 'XYZ', 1, (SELECT id FROM public.users WHERE role = 'admin' LIMIT 1), 'x')",
                     (agency_id,))
    r = submit(b, headers, claim(upload(portal, b, headers), 100, "INV-X", currency="XYZ"))
    assert (r.status_code, r.json()["code"]) == (422, "unknown_currency")
    ab, ah = admin(portal, "apc-currency-usd")  # threshold() already signed in its own admin once
    r = ab.post(f"{AG}/{agency_id}/invoice-thresholds", json={"currency": "USD", "minimum_minor": 5000,
                                                               "reason": "negotiated"}, headers=ah)
    assert r.status_code == 201, r.text  # a seeded currency is accepted


def test_runtime_roles_read_only_the_currencies_and_nothing_is_rewritten():
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.agency_currency_precision WHERE minor_digits = 2"
                            ).fetchone()[0] >= 8
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT 1 FROM public.agency_payout_countries")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("INSERT INTO public.agency_currency_precision VALUES ('XTS', 2)")
    country("XC", False, ())
    with fixture_db() as conn:  # append-only for the owner too
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE public.agency_payout_countries SET payouts_enabled = true WHERE country_code = 'XC'")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM public.agency_currency_precision WHERE currency = 'INR'")
