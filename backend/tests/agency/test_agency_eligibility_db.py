"""Partner Program G2 (9004): the funds-control eligibility writer, fail-closed. Nothing is eligible while the switch
record is off or the funds-control seam returns NULL; when every condition holds, exactly one eligibility row is
written. 0080's block reason and funds hold are read, never the agency status; and never for a donation checked out
before the partnership was active, even one 0073 stored 'accrued' because it posted after the activation (no
retroactive commission).

The switch, the seam, the activation and the verification are written TEST-ONLY, as the owner."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import psycopg
import pytest

from app.agency import eligibility as cli
from tests.agency.test_agency_commission_accrual_db import accrue, recognized, seed_rate
from tests.agency.test_agency_commission_rates_db import affiliation
from tests.agency.test_agency_portal_db import portal  # noqa: F401 (the fixture)
from tests.integration import DOMAIN, db, fixture_db, make_user, requires_db
from tests.payments.test_accounting_db import _apply
from tests.payments.test_ledger_db import LEDGER, _refund, as_role

pytestmark = [requires_db, pytest.mark.usefixtures("accounting_active")]
POST = "SELECT public.agency_commission_eligibility_post(%s)"


def post(did: str) -> str:
    with as_role(LEDGER) as conn:
        return conn.execute(POST, (did,)).fetchone()[0]


def switch(enabled: bool) -> None:
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.agency_finance_switches (switch, enabled, evidence, reason) "
                     "VALUES ('eligibility', %s, '{\"fixture\": true}', 'test')", (enabled,))


def funds(evidence: str | None) -> None:
    """TEST-ONLY: what W9's settlement reconciliation would answer (restored to NULL by the tests)."""
    body = "NULL::jsonb" if evidence is None else f"'{evidence}'::jsonb"
    with fixture_db() as conn:
        conn.execute("CREATE OR REPLACE FUNCTION public.agency_funds_control_evidence(p_donation uuid) RETURNS jsonb "
                     f"LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$ SELECT {body} $$")


@pytest.fixture(autouse=True)
def _forget_switches():
    yield
    funds(None)
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.agency_finance_switches DISABLE TRIGGER agency_finance_switches_append_only")
        conn.execute("DELETE FROM public.agency_finance_switches WHERE reason = 'test'")
        conn.execute("ALTER TABLE public.agency_finance_switches ENABLE TRIGGER agency_finance_switches_append_only")


def active_partner(app, local: str, activated: datetime) -> tuple[str, str, str]:
    """An affiliation activated at `activated` (as agency_affiliation_activate would record it) with a rate since
    before it, and its agency verified for its own country. Returns (affiliation, creator, agency)."""
    aff, streamer = affiliation(app, local)
    seed_rate(aff, 1100, activated - timedelta(days=5))
    actor = make_user(local + "-root" + DOMAIN, role="admin")
    with fixture_db() as conn:
        agency = conn.execute("UPDATE public.agency_affiliations SET state = 'active', activated_at = %s, "
                              "activated_by = %s WHERE id = %s RETURNING agency_id::text",
                              (activated, actor, aff)).fetchone()[0]
        conn.execute("INSERT INTO public.agency_payee_verifications (agency_id, evidence, verified_by, country_code, "
                     "legal_name, registered_address, payout_method, account_last4, bank_code) SELECT g.id, "
                     "'{\"fixture\": true}', %s, g.country_code, 'Northwind Talent LLP', '1 MG Road', 'bank_transfer', "
                     "'1234', 'HDFC0001234' FROM public.agencies g WHERE g.id = %s", (actor, agency))
    return aff, streamer, agency


def eligibility(did: str) -> dict | None:
    with db("hyperchat_readonly") as conn:
        row = conn.execute("SELECT evidence, recorded_by FROM public.agency_commission_eligibility WHERE donation_id = %s",
                           (did,)).fetchone()
    return None if row is None else {**row[0], "recorded_by": row[1]}


def test_every_condition_must_hold_and_it_writes_once(portal):  # noqa: F811
    now = datetime.now(UTC)
    _, streamer, agency = active_partner(portal, "elig-main", now - timedelta(days=2))
    did = recognized(streamer, "100.00")[0]
    assert accrue(did) == "accrued"  # the affiliation is active at posting: no hold
    assert post(did) == "disabled"  # no switch record: off
    switch(True)
    assert post(did) == "funds_unconfirmed"  # the seam: nothing proves the settlement reached the bank
    funds('{"settlement_id": "setl_test", "utr": "UTR0001"}')
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET status = 'suspended' WHERE id = %s", (agency,))
    # OD-P4: a suspension holds eligibility (0080's funds hold, read for 'accrued' rows too); a resume lets a later
    # run write
    assert post(did) in ("funds_held:suspended", "blocked:agency_suspended"), post(did)
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET status = 'active' WHERE id = %s", (agency,))
    assert post(did) == "eligible" and post(did) == "already_eligible"
    row = eligibility(did)
    assert row["funds_control"] == {"settlement_id": "setl_test", "utr": "UTR0001"}
    assert row["recorded_by"] == "agency_commission_eligibility_post" and row["payout_rule_id"] and row["verification_id"]
    switch(False)  # a later record turns it off again: nothing new, nothing removed
    other = recognized(streamer, "20.00")[0]
    assert accrue(other) == "accrued" and post(other) == "disabled" and eligibility(did) is not None


def test_checked_out_before_activation_posted_after_it_is_never_eligible(portal):  # noqa: F811
    """0073 judges the partnership when it POSTS: a donation checked out before the activation but posted after it is
    stored 'accrued', with no hold, and 0080's block reason is NULL for it. Only the writer's own check, the
    partnership active at the donation's checkout, keeps it out."""
    now = datetime.now(UTC)
    aff, streamer, _ = active_partner(portal, "elig-pre", now - timedelta(days=1))
    switch(True)
    funds('{"settlement_id": "setl_test"}')
    before = recognized(streamer, "10.00", at=now - timedelta(days=2))[0]  # checked out before the activation
    assert accrue(before) == "accrued"  # posted after it: no hold
    with fixture_db() as conn:
        assert conn.execute("SELECT state FROM public.agency_commission_accruals WHERE donation_id = %s",
                            (before,)).fetchone()[0] == "accrued"
        assert conn.execute("SELECT public.agency_commission_block_reason(%s)", (before,)).fetchone()[0] is None
    assert post(before) == "not_active_at_checkout" and eligibility(before) is None
    after = recognized(streamer, "10.00")[0]  # the same partnership, checked out while active: eligible
    assert accrue(after) == "accrued" and post(after) == "eligible"


def test_never_ahead_of_the_ledger_or_the_verification(portal):  # noqa: F811
    now = datetime.now(UTC)
    aff, streamer, agency = active_partner(portal, "elig-retro", now - timedelta(days=1))
    switch(True)
    funds('{"settlement_id": "setl_test"}')
    held, pid = recognized(streamer, "50.00")
    assert accrue(held) == "accrued"
    _refund(held, pid, 2500, [])
    assert _apply(held, None, hold="H-CONFLICT") == "hold"
    assert post(held) == "held"
    with fixture_db() as conn:  # an unverified agency (a revocation, as the admin route records it)
        conn.execute("INSERT INTO public.agency_payee_verifications (agency_id, evidence, verified_by, action, reason) "
                     "SELECT %s, '{\"fixture\": true}', activated_by, 'revoked', 'test' FROM public.agency_affiliations "
                     "WHERE id = %s", (agency, aff))
    fresh = recognized(streamer, "30.00")[0]
    assert accrue(fresh) == "accrued" and post(fresh) == "agency_unverified"
    with as_role(LEDGER) as conn:
        counts = conn.execute("SELECT public.agency_commission_eligibility_post_pending(10)").fetchone()[0]
    assert counts.get("eligible", 0) == 0 and counts.get("agency_unverified", 0) >= 1


def test_the_pending_runner_and_grants(portal):  # noqa: F811
    with as_role(LEDGER) as conn:
        assert conn.execute("SELECT public.agency_commission_eligibility_post_pending(5)").fetchone()[0] == {
            "disabled": 1}
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            conn.execute("SELECT public.agency_commission_eligibility_post_pending(0)")
    with db() as conn:
        for sql in ("SELECT public.agency_commission_eligibility_post(gen_random_uuid())",
                    "SELECT public.agency_finance_switch_on('eligibility')",
                    "SELECT public.agency_funds_control_evidence(gen_random_uuid())",
                    "SELECT 1 FROM public.agency_finance_switches"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)
    switch(False)
    with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):  # append-only, the owner too
        conn.execute("UPDATE public.agency_finance_switches SET enabled = true WHERE reason = 'test'")


def test_the_cli_is_off_by_default_and_refuses_another_role(capsys):
    off = SimpleNamespace(agency_eligibility_enabled=False, db_user="hyperchat_ledger")
    assert asyncio.run(cli.run_cli(off, [])) == 0 and "disabled" in capsys.readouterr().out
    api = SimpleNamespace(agency_eligibility_enabled=True, db_user="hyperchat_app")
    assert asyncio.run(cli.run_cli(api, [])) == 2
    assert asyncio.run(cli.run_cli(off, ["--max", "0"])) == 2
