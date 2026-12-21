"""Partner Program G2 (0105): the funds-control eligibility writer, fail-closed. Nothing is eligible while the switch
record is off or the funds-control seam returns NULL; when every condition holds, exactly one eligibility row is
written. 0080's block reason and funds hold are read, never the agency status; and never for a donation checked out
before the partnership was active, even one 0073 stored 'accrued' because it posted after the activation (no
retroactive commission). Each refusal is reached with everything else satisfied. Locks: the agencies row FOR SHARE
(an accrual insert is not blocked, a suspension is), the poster's per-donation lock only tried ('busy'); the walker
pages by accruals visited.

The switch, the seam, the activation, the verification, holds and rules are written TEST-ONLY, as the owner."""

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import psycopg
import pytest

from app.agency import eligibility as cli
from tests.agency.test_agency_commission_accrual_db import accrue, recognized, seed_rate
from tests.agency.test_agency_commission_rates_db import affiliation
from tests.agency.test_agency_portal_db import portal  # noqa: F401 (the fixture)
from tests.agency.test_agency_suspension_holds_db import _decide
from tests.integration import DOMAIN, db, fixture_db, make_user, requires_db
from tests.payments.test_accounting_db import _apply
from tests.payments.test_ledger_db import LEDGER, POSTER, _post, _refund, as_role

pytestmark = [requires_db, pytest.mark.usefixtures("accounting_active")]
POST = "SELECT public.agency_commission_eligibility_post(%s)"
PAGE = "SELECT public.agency_commission_eligibility_post_pending(%s, %s)"
LEDGER_LOCK = 1818582885  # 0067's per-donation key space (the poster's)


def post(did: str) -> str:
    with fixture_db() as conn:  # the owner: no role may call the single-donation writer
        return conn.execute(POST, (did,)).fetchone()[0]


def page(limit: int, after=None) -> dict:
    with as_role(POSTER) as conn:
        return conn.execute(PAGE, (limit, after)).fetchone()[0]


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


def ready(app, local: str) -> tuple[str, str, str, str, str]:
    """Everything satisfied: an active verified partner, the switch on, funds evidenced, and one donation checked out
    while active, recognized and accrued. Returns (affiliation, creator, agency, donation, payment id)."""
    aff, streamer, agency = active_partner(app, local, datetime.now(UTC) - timedelta(days=2))
    switch(True)
    funds('{"settlement_id": "setl_test", "utr": "UTR0001"}')
    did, pid = recognized(streamer, "100.00")
    assert accrue(did) == "accrued"
    return aff, streamer, agency, did, pid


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
    assert post(did) == "funds_held:suspended"  # OD-P4: 0080's funds hold, read for an 'accrued' row too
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


# ── each refusal, with everything else satisfied ─────────────────────────────────────────────────────────────────

def _dispute(did: str, pid: str) -> None:  # an open dispute (F-OPEN), nothing reversed
    _apply(did, 0, flags=("F-OPEN",))


def _pay15_refund(did: str, pid: str) -> None:  # PAY-15 moved; the ledger has not mirrored it yet
    _refund(did, pid, 2500, [])


def _ledger_refund(did: str, pid: str) -> None:  # the ledger mirrored it; the commission has not followed
    _refund(did, pid, 2500, [])
    assert _post(did) == "reversed"


@pytest.mark.parametrize("make, reason", [
    (_dispute, "disputed"),
    (_pay15_refund, "reversal_pending"),
    (_ledger_refund, "commission_reversal_pending"),
])
def test_never_ahead_of_the_ledger(portal, make, reason):  # noqa: F811
    _, _, _, did, pid = ready(portal, f"elig-led-{reason[:8]}")
    make(did, pid)
    assert post(did) == reason and eligibility(did) is None


@pytest.mark.parametrize("rule, reason", [
    ("DELETE", "no_rule"),
    ("INSERT INTO public.ledger_payout_rules (provider, payable, requires_funds_control, holdback_days, reserve_bp, "
     "reserve_days, effective_from, reason) VALUES ('razorpay', false, false, 0, 0, 0, now(), "
     "'TEST-ONLY: not payable')", "not_payable"),
    ("INSERT INTO public.ledger_payout_rules (provider, payable, requires_funds_control, holdback_days, reserve_bp, "
     "reserve_days, effective_from, reason) VALUES ('razorpay', true, false, 30, 0, 0, now(), "
     "'TEST-ONLY: a 30-day holdback')", "holdback"),
])
def test_the_payout_rule_in_force_decides(portal, rule, reason):  # noqa: F811
    """TEST-ONLY: the rule tables are append-only and shared, so the change and the writer run in one transaction as
    the owner and are rolled back. The rule is read with clock_timestamp(), so one effective from this transaction's
    start is in force."""
    _, _, _, did, _ = ready(portal, f"elig-rule-{reason[:6]}")
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        if rule == "DELETE":
            conn.execute("ALTER TABLE public.ledger_payout_rules DISABLE TRIGGER USER")
            conn.execute("DELETE FROM public.ledger_payout_rules WHERE provider = 'razorpay'")
        else:
            conn.execute(rule)
        assert conn.execute(POST, (did,)).fetchone()[0] == reason
    assert eligibility(did) is None


@pytest.mark.parametrize("decision, reason", [(None, "blocked:for_cause_hold"), ("withheld", "blocked:withheld")])
def test_a_for_cause_hold_or_a_withheld_decision_blocks(portal, decision, reason):  # noqa: F811
    aff, _, agency, did, _ = ready(portal, f"elig-fc-{decision or 'open'}")
    with fixture_db() as conn:  # the owner's hold on this partnership only (the agency's funds stay unheld)
        hold = conn.execute("INSERT INTO public.agency_for_cause_holds (agency_id, affiliation_id, opened_by, note, "
                            "recorded_by) VALUES (%s, %s, 'owner', 'test hold', 'test') RETURNING id::text",
                            (agency, aff)).fetchone()[0]
    if decision:
        _decide(hold, decision)
    assert post(did) == reason and eligibility(did) is None


def test_a_pay15_hold_is_held(portal):  # noqa: F811
    """A PAY-15 hold (H-CONFLICT) on the donation, everything else satisfied: 'held'."""
    _, _, _, did, pid = ready(portal, "elig-held")
    _refund(did, pid, 2500, [])
    assert _apply(did, None, hold="H-CONFLICT") == "hold"
    assert post(did) == "held" and eligibility(did) is None


def test_a_revoked_verification_is_unverified_until_verified_again(portal):  # noqa: F811
    aff, _, agency, did, _ = ready(portal, "elig-unver")
    with fixture_db() as conn:  # a revocation, as the admin route records it
        conn.execute("INSERT INTO public.agency_payee_verifications (agency_id, evidence, verified_by, action, reason) "
                     "SELECT %s, '{\"fixture\": true}', activated_by, 'revoked', 'test' FROM public.agency_affiliations "
                     "WHERE id = %s", (agency, aff))
    assert post(did) == "agency_unverified" and eligibility(did) is None
    with fixture_db() as conn:  # a new 'verified' record for the agency's country: the same donation is eligible again
        conn.execute("INSERT INTO public.agency_payee_verifications (agency_id, evidence, verified_by, country_code, "
                     "legal_name, registered_address, payout_method, account_last4, bank_code) SELECT g.id, "
                     "'{\"fixture\": true}', f.activated_by, g.country_code, 'Northwind Talent LLP', '1 MG Road', "
                     "'bank_transfer', '1234', 'HDFC0001234' FROM public.agencies g JOIN public.agency_affiliations f "
                     "ON f.agency_id = g.id WHERE f.id = %s", (aff,))
    assert post(did) == "eligible" and eligibility(did) is not None


# ── locks and paging ─────────────────────────────────────────────────────────────────────────────────────────────

def _start(statement: str, args: tuple) -> tuple[threading.Thread, threading.Event]:
    """Run `statement` as the owner in a thread; the event is set when it has finished."""
    done = threading.Event()

    def run():
        with fixture_db() as c:
            c.execute(statement, args)
        done.set()
    worker = threading.Thread(target=run)
    worker.start()
    return worker, done


def test_an_open_eligibility_transaction_never_blocks_an_accrual_but_holds_a_suspension(portal):  # noqa: F811
    aff, streamer, agency, did, _ = ready(portal, "elig-lock")
    with fixture_db() as conn:
        conn.execute("BEGIN")
        assert conn.execute(POST, (did,)).fetchone()[0] == "eligible"  # the agencies row FOR SHARE, held to commit
        # 0073's accrual insert (its foreign key takes FOR KEY SHARE on the agency) goes through at once
        w1, inserted = _start(
            "INSERT INTO public.agency_commission_accruals (donation_id, affiliation_id, agency_id, streamer_id, "
            "currency, rate_bp, fee_bp, applied_bp, amount_minor, amount_inr_paise, state, hold_reason, ledger_entry_id) "
            "VALUES (gen_random_uuid(), %s, %s, %s, 'INR', 300, 1100, 300, 1, 1, 'accrued', NULL, (SELECT "
            "COALESCE(max(ledger_entry_id), 0) + 900000000 FROM public.agency_commission_accruals))",
            (aff, agency, streamer))
        insert_done = inserted.wait(3)
        w2, suspended = _start("UPDATE public.agencies SET status = 'suspended' WHERE id = %s", (agency,))
        suspension_waited = not suspended.wait(1.5)
        conn.execute("COMMIT")
    w1.join(10)
    w2.join(10)
    assert insert_done, "an accrual insert waited for the eligibility writer"
    assert suspension_waited and suspended.is_set(), "a suspension did not wait for the eligibility writer"


def test_a_donation_the_poster_holds_is_busy_at_once(portal):  # noqa: F811
    _, _, _, did, _ = ready(portal, "elig-busy")
    with fixture_db() as holder:
        holder.execute("BEGIN")
        holder.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (LEDGER_LOCK, did))
        started = datetime.now(UTC)
        assert post(did) == "busy" and eligibility(did) is None
        assert datetime.now(UTC) - started < timedelta(seconds=2)  # tried, never waited
        holder.execute("COMMIT")
    assert post(did) == "eligible"  # the next pass


def test_the_walker_pages_by_accruals_visited(portal):  # noqa: F811
    """With max 1, a permanently ineligible oldest accrual takes its page and the next one is still reached."""
    now = datetime.now(UTC)
    _, streamer, _ = active_partner(portal, "elig-page", now - timedelta(days=1))
    switch(True)
    funds('{"settlement_id": "setl_test"}')
    never = recognized(streamer, "10.00", at=now - timedelta(days=2))[0]  # before the activation: never eligible
    assert accrue(never) == "accrued"
    later = recognized(streamer, "10.00")[0]
    assert accrue(later) == "accrued"
    with fixture_db() as conn:
        ids = dict(conn.execute("SELECT donation_id::text, ledger_entry_id FROM public.agency_commission_accruals "
                                "WHERE donation_id = ANY(%s::uuid[])", ([never, later],)).fetchall())
    assert ids[never] < ids[later]
    first = page(1, ids[never] - 1)
    assert first == {"counts": {"not_active_at_checkout": 1}, "last": ids[never]}
    second = page(1, first["last"])
    assert second["counts"].get("eligible") == 1 and eligibility(later) is not None
    switch(False)
    assert page(5) == {"counts": {"disabled": 1}, "last": None}


def test_the_pending_runner_bounds_and_grants(portal):  # noqa: F811
    assert page(5) == {"counts": {"disabled": 1}, "last": None}
    with as_role(POSTER) as conn, pytest.raises(psycopg.errors.InvalidParameterValue):
        conn.execute(PAGE, (0, None))
    with db() as conn:
        for sql in ("SELECT public.agency_commission_eligibility_post(gen_random_uuid())",
                    "SELECT public.agency_commission_eligibility_post_pending(1, NULL)",
                    "SELECT public.agency_finance_switch_on('eligibility')",
                    "SELECT public.agency_funds_control_evidence(gen_random_uuid())",
                    "SELECT 1 FROM public.agency_finance_switches"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)
    for role, sql in ((POSTER, "SELECT public.agency_commission_eligibility_post(gen_random_uuid())"),
                      (LEDGER, "SELECT public.agency_commission_eligibility_post_pending(1, NULL)")):
        with as_role(role) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(sql)  # the poster runs the walker only, as 0087 grants it
    switch(False)
    with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):  # append-only, the owner too
        conn.execute("UPDATE public.agency_finance_switches SET enabled = true WHERE reason = 'test'")


def test_the_cli_is_off_by_default_and_refuses_another_role(capsys):
    off = SimpleNamespace(agency_eligibility_enabled=False, db_user="hyperchat_ledger_poster")
    assert asyncio.run(cli.run_cli(off, [])) == 0 and "disabled" in capsys.readouterr().out
    api = SimpleNamespace(agency_eligibility_enabled=True, db_user="hyperchat_app")
    assert asyncio.run(cli.run_cli(api, [])) == 2
    assert asyncio.run(cli.run_cli(off, ["--max", "0"])) == 2


def test_the_cli_loops_over_pages_until_done():
    calls = []

    class Cursor:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, sql, args):
            calls.append(args)

        async def fetchone(self):
            after = calls[-1][1]
            return ({"counts": {"eligible": 1}, "last": None if after == 2 else (after or 0) + 1},)

    class Conn:
        def cursor(self):
            return Cursor()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    totals = asyncio.run(cli.run_once(lambda: Conn(), 1))
    assert [c[1] for c in calls] == [None, 1, 2] and totals == {"eligible": 3}
