"""Shared ledger W5 (migration 0075), shadow only: provider rules as data (OD-L2), negative carry-forward with the
INR 5,000 manual-review threshold (OD-L3), audited adjustments, waivers and owner-only write-offs (L-ADJ-1, L-WAIVE-1),
the shadow instruction record (P-8: draft only) and OD-7 blocks that keep their evidence and alert."""

import secrets
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

from tests.integration import db, fixture_db, make_user, DOMAIN, requires_db, set_accounting
from tests.payments.owner_records import adjust, adjust_args, adjust_values, call, recorded_owner
from tests.payments.safeguard_standin import restore_confirmed
from tests.payments.test_accounting_db import _apply, _creator, _paid
from tests.payments.test_ledger_db import LEDGER, ROLES, TABLE_PRIVS, _paid_in, _post, _refund, _set_rate, as_role

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
BUILD = "SELECT o_outcome, o_instruction_id FROM public.ledger_payout_shadow_build(%s, %s)"
ADJUST = f"SELECT public.ledger_shadow_adjustment_record({', '.join(['%s'] * 11)})"
TABLES = ("ledger_payout_rules", "ledger_review_thresholds", "ledger_adjustments", "ledger_payout_instructions",
          "ledger_payout_instruction_voids", "ledger_creator_reserve_events", "ledger_payout_restore_confirmations",
          "ledger_payout_instruction_shares", "ledger_reinstatement_marks", "ledger_reinstatement_notes")
APP_READS = "(uuid, uuid, integer, integer)"
FUNCTIONS = {"public.ledger_payout_figures(uuid, timestamp with time zone)": {"hyperchat_readonly"},  # 0111
             "public.ledger_payout_shadow_build(uuid, timestamp with time zone)": {LEDGER},
             # 0150: each needs the recorded owner's passkey or a signed-in administrator; what it calls stays closed
             "public.ledger_shadow_adjustment_record(uuid, text, bigint, text, text, text, bigint, bigint, timestamptz, "
             "text, bigint)": {"hyperchat_app"},
             "public.ledger_creator_reserve_record(uuid, text, text, bigint, bigint, integer, text, text, text, date, "
             "text, text, timestamptz)": {"hyperchat_app"},
             "public.ledger_payout_restore_confirm(text, text, bigint, bigint, bigint, bigint, text, text, text)": {"hyperchat_app"},
             f"public.ledger_creator_reserves_list{APP_READS}": {"hyperchat_app"},
             f"public.ledger_creator_adjustments_list{APP_READS}": {"hyperchat_app"},
             f"public.ledger_creator_reinstatements_list{APP_READS}": {"hyperchat_app"},
             "public.ledger_creator_reserve_preview(uuid, uuid, bigint)": {"hyperchat_app"},
             "public.ledger_payout_batch_stopped(bigint)": {"hyperchat_app"},
             "public.ledger_payout_restore_state(uuid)": {"hyperchat_app"},
             "public.ledger_creator_reserve_own(uuid)": {"hyperchat_app"},
             "public.ledger_donation_arrived(uuid)": {"hyperchat_readonly"},
             "public.ledger_creator_reserve_steps(uuid)": {"hyperchat_readonly"},
             "public.ledger_payout_shares(uuid, timestamptz, bigint, bigint)": {"hyperchat_readonly"},
             **{f"public.{f}": set() for f in (
                 "ledger_creator_facts(uuid)", "ledger_standing_rejections(uuid)", "ledger_not_counting(uuid, timestamptz)",
                 "ledger_creator_debts(uuid, timestamptz, uuid[], bigint, boolean, boolean)",
                 "ledger_reinstatements_due(uuid)", "ledger_reinstatements_missing(uuid)",
                 "ledger_reinstatement_unmarked(uuid)", "ledger_reinstatement_record(uuid)", "ledger_debt_problem(uuid)",
                 "ledger_write_offs_open(uuid)",
                 "ledger_payout_open(uuid)", "ledger_payout_stop(uuid)", "ledger_creator_money(uuid, bigint)",
                 "payout_blocks_of(uuid[], timestamptz)")},
             "public.ledger_owner_records_state()": set(), "public.ledger_payout_restore_confirmed()": set(),
             "public.ledger_payout_restore_guard()": set(),
             "public.ledger_creator_exported_batches(uuid, timestamp with time zone)": set(),
             "public.ledger_adjustments_guard()": set()}
SHA = "ab" * 32


@pytest.fixture(autouse=True)
def confirmed():
    """0150: a calculation, a batch, its events and its voids need the owner's confirmation of this database."""
    with restore_confirmed():
        yield


def _now() -> datetime:
    with fixture_db() as conn:
        return conn.execute("SELECT now()").fetchone()[0]


def _build(sid: str, as_of: datetime | None = None) -> tuple:
    with as_role(LEDGER) as conn:
        return conn.execute(BUILD, (sid, as_of or _now())).fetchone()


def _export_event(batch: int) -> None:
    """TEST-ONLY: the export step's own record, without the passkey round trip (the API path has its own tests)."""
    with fixture_db() as conn, conn.transaction():
        uid, grant = conn.execute("SELECT gen_random_uuid(), gen_random_uuid()").fetchone()
        conn.execute("ALTER TABLE public.ledger_payout_batch_events DISABLE TRIGGER USER")
        conn.execute("INSERT INTO public.ledger_payout_batch_events (batch_id, event, actor_user_id, grant_id) "
                     "VALUES (%s, 'exported', %s, %s)", (batch, uid, grant))
        conn.execute("ALTER TABLE public.ledger_payout_batch_events ENABLE TRIGGER USER")


def _exported(sid: str, iid: int) -> None:
    """The payout in a batch that was exported: 0150 calculates no next one before that."""
    from tests.payments.test_payout_batches_db import _account, _close, _lines  # it imports this module
    from tests.payments.test_reversals_b_db import _monitor_ran, _resolve_mismatches
    _account(sid)
    _resolve_mismatches()
    _monitor_ran()
    result, batch = _close(_row(iid)["as_of"])
    assert result == "closed" and _lines(batch)[sid][1] is None, _lines(batch)
    _export_event(batch)


def _row(iid: int) -> dict:
    with fixture_db() as conn:
        cur = conn.execute("SELECT * FROM public.ledger_payout_instructions WHERE id = %s", (iid,))
        return dict(zip([c.name for c in cur.description], cur.fetchone()))


def _admin() -> str:
    return make_user(f"payout-admin-{secrets.token_hex(4)}{DOMAIN}", role="admin")


def _adjust(sid, kind, amount, actor, **kw) -> tuple:
    """(answer, id): `actor` is the recorded owner for this one record and approves it with a passkey."""
    with recorded_owner(actor):
        result = adjust(actor, sid, kind, amount, **kw)
    return result["result"], result.get("id")


def _creator_share(did: str) -> int:
    with fixture_db() as conn:
        return conn.execute("SELECT sum(amount_inr_paise) FROM public.ledger_entries WHERE donation_id = %s "
                            "AND component = 'creator'", (did,)).fetchone()[0]


def _alerts(sid: str) -> list[tuple]:
    with fixture_db() as conn:
        return conn.execute("SELECT severity, message, source FROM public.system_alerts WHERE context ->> 'kind' = "
                            "'ledger_payout_blocked' AND context ->> 'streamer_id' = %s ORDER BY created_at",
                            (sid,)).fetchall()


@pytest.fixture
def drop_alerts():
    yield
    with fixture_db() as conn:
        conn.execute("DELETE FROM public.system_alerts WHERE context ->> 'kind' = 'ledger_payout_blocked'")


@pytest.fixture
def rule():
    """Insert a razorpay rule in force from now (owner: configuration is data); removed afterwards."""
    def insert(**kw):
        values = {"payable": True, "requires_funds_control": False, "holdback_days": 0, "reserve_bp": 0,
                  "reserve_days": 0, **kw}
        with fixture_db() as conn:
            conn.execute("INSERT INTO public.ledger_payout_rules (provider, payable, requires_funds_control, "
                         "holdback_days, reserve_bp, reserve_days, effective_from, reason) VALUES ('razorpay', "
                         "%(payable)s, %(requires_funds_control)s, %(holdback_days)s, %(reserve_bp)s, "
                         "%(reserve_days)s, now(), 'test: a payout rule')", values)
    yield insert
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.ledger_payout_rules DISABLE TRIGGER ledger_payout_rules_append_only")
        conn.execute("DELETE FROM public.ledger_payout_rules WHERE reason = 'test: a payout rule'")
        conn.execute("ALTER TABLE public.ledger_payout_rules ENABLE TRIGGER ledger_payout_rules_append_only")


# ── grants, seeds, untouched seams ──────────────────────────────────────────────

def test_grants_are_exact_and_the_seeds_are_the_approved_defaults():
    with fixture_db() as conn:
        for role in ROLES:
            for table in TABLES:
                for priv in TABLE_PRIVS:
                    held = conn.execute("SELECT has_table_privilege(%s, %s, %s)",
                                        (role, f"public.{table}", priv)).fetchone()[0]
                    assert held == (role == "hyperchat_readonly" and priv == "SELECT"), (role, table, priv)
            for fn, holders in FUNCTIONS.items():
                assert conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                                    (role, fn)).fetchone()[0] == (role in holders), (role, fn)
        rules = conn.execute("SELECT provider, payable, requires_funds_control, holdback_days, reserve_bp "
                             "FROM public.ledger_payout_rules WHERE effective_from = '-infinity' ORDER BY provider"
                             ).fetchall()
        assert rules == [("razorpay", True, False, 0, 0), ("stripe", False, True, 0, 0)]  # OD-L2: no blanket hold
        assert conn.execute("SELECT threshold_inr_paise FROM public.ledger_review_thresholds "
                            "WHERE effective_from = '-infinity'").fetchone()[0] == 500000  # OD-L3: INR 5,000


def test_the_0072_seams_still_refuse():
    """P-8: 0075 replaces none of them; every call still refuses, the owner's too."""
    calls = ("SELECT public.ledger_holdback_apply(gen_random_uuid(), 1)",
             "SELECT public.ledger_carry_forward(gen_random_uuid(), 1)",
             "SELECT public.ledger_adjustment_post(gen_random_uuid(), 1, 'x')",
             "SELECT public.ledger_settlement_record(gen_random_uuid(), 'x')")
    for sql in calls:
        with fixture_db() as conn, pytest.raises(psycopg.errors.FeatureNotSupported):
            conn.execute(sql)


def test_the_tables_are_append_only_and_nothing_can_be_approved_or_executed():
    sid = _creator()
    _, iid = _build(sid)
    with fixture_db() as conn:
        for sql in ("UPDATE public.ledger_payout_instructions SET state = 'draft' WHERE id = %s",
                    "DELETE FROM public.ledger_payout_instructions WHERE id = %s"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql, (iid,))
        for state in ("approved", "exported", "executed"):
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute("INSERT INTO public.ledger_payout_instructions (streamer_id, as_of, outcome, state, "
                             "block_reason) VALUES (%s, now(), 'blocked', %s, 'evaluation_failed')", (sid, state))
        with pytest.raises(psycopg.errors.CheckViolation):  # L-TDS-2: preparation only
            conn.execute("INSERT INTO public.ledger_payout_instructions (streamer_id, as_of, outcome, tds_inr_paise, "
                         "block_reason) VALUES (%s, now(), 'blocked', 1, 'evaluation_failed')", (sid,))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):  # the owner's direct adjustment is refused too
            conn.execute("INSERT INTO public.ledger_adjustments (streamer_id, kind, amount_inr_paise, reason, "
                         "evidence_ref, evidence_sha256, actor_user_id, actor_email) VALUES (%s, 'adjustment', 1, "
                         "'a direct insert', 'x', %s, gen_random_uuid(), 'x@x.invalid')", (sid, SHA))


def test_no_runtime_role_can_build_or_adjust():
    sid = _creator()
    args = adjust_args(sid, adjust_values("adjustment", 1))
    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_readonly"):
        with db(role) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(BUILD, (sid, _now()))
        if role != "hyperchat_app":
            with db(role) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(ADJUST, args)
    with recorded_owner(_admin()):  # the API role may ask, but never without the owner's passkey
        assert call("ledger_shadow_adjustment_record", args) == {"result": "step_up_required"}


# ── the instruction model ───────────────────────────────────────────────────────

def test_an_eligible_razorpay_donation_is_instructed_once_then_nothing_is_payable():
    sid = _creator()
    did, _ = _paid(sid, 100)
    assert _post(did) == "recognized"
    outcome, iid = _build(sid)
    share = _creator_share(did)
    assert (outcome, share) == ("instructed", 8900)  # 89 % of INR 100, no blanket holdback (OD-L2)
    row = _row(iid)
    assert (row["amount_inr_paise"], row["state"], row["mode"], row["tds_inr_paise"]) == (8900, "draft", "shadow", 0)
    assert set(row["rules"]) == {"razorpay", "stripe"}  # the rules in force are kept as evidence
    assert _build(sid) == ("earlier_payout_open", None)  # one payout at a time
    _exported(sid, iid)
    for earlier in (timedelta(seconds=1), timedelta(0)):  # periods only move forward
        assert _build(sid, row["as_of"] - earlier)[0] == "not_after_latest"
    outcome, iid2 = _build(sid)
    assert outcome == "nothing_payable" and _row(iid2)["instructed_before_inr_paise"] == 8900


def test_a_refund_after_an_instruction_carries_the_full_shortfall_forward():
    sid = _creator()
    did, pid = _paid(sid, 100)
    _post(did)
    outcome, iid = _build(sid)
    assert outcome == "instructed"
    _exported(sid, iid)
    _refund(did, pid, 10000, [])
    assert _post(did) == "reversed"
    outcome, iid = _build(sid)
    assert outcome == "carried_forward" and _row(iid)["carried_forward_inr_paise"] == 8900


def test_the_review_threshold_is_strictly_above_inr_5000_and_never_caps_the_balance():
    sid, admin = _creator(), _admin()
    assert _adjust(sid, "adjustment", -500000, admin)[0] == "recorded"  # a deduction with no earnings to absorb it
    outcome, iid = _build(sid)
    assert (outcome, _row(iid)["carried_forward_inr_paise"]) == ("carried_forward", 500000)
    assert _adjust(sid, "adjustment", -1, admin)[0] == "recorded"
    outcome, iid = _build(sid)
    row = _row(iid)
    assert (outcome, row["carried_forward_inr_paise"], row["review_threshold_inr_paise"]) == (
        "manual_review", 500001, 500000)


def test_a_write_off_needs_the_owners_approval_and_never_exceeds_the_outstanding_balance():
    sid, admin = _creator(), _admin()
    _adjust(sid, "adjustment", -1000, admin)
    assert _adjust(sid, "write_off", 1001, admin)[0] == "above_outstanding"
    result, number = _adjust(sid, "write_off", 1000, admin)
    assert result == "recorded"
    with fixture_db() as conn:  # the approval is the passkey's
        assert conn.execute("SELECT approval_ref = 'passkey ' || grant_id, actor_user_id::text FROM "
                            "public.ledger_adjustments WHERE id = %s", (number,)).fetchone() == (True, admin)
    assert _build(sid)[0] == "nothing_payable"


def test_adjustments_validate_their_actor_evidence_and_waiver_cap():
    sid, admin = _creator(), _admin()
    with recorded_owner(make_user(f"payout-user-{secrets.token_hex(4)}{DOMAIN}")):  # no longer an administrator
        assert call("ledger_shadow_adjustment_record", adjust_args(sid, adjust_values("adjustment", 1))) == {
            "result": "owner_inactive"}
    for kind, amount, kw in (("adjustment", 1, {"evidence_sha256": "nothex"}), ("adjustment", 1, {"reason": "short"}),
                             ("adjustment", 1, {"evidence_ref": " padded "}), ("adjustment", 0, {}),
                             ("fee_waiver", -1, {}), ("write_off", -1, {}), ("other", 1, {})):
        assert call("ledger_shadow_adjustment_record", adjust_args(sid, adjust_values(kind, amount, **kw))) == {
            "result": "bad_request"}, (kind, amount, kw)
    did, _ = _paid(sid, 100)
    _post(did)  # platform 1100 paise, no commission
    assert _adjust(sid, "fee_waiver", 1101, admin)[0] == "above_platform_share"
    assert _adjust(sid, "fee_waiver", 1100, admin)[0] == "recorded"
    assert _adjust(sid, "fee_waiver", 1, admin)[0] == "above_platform_share"
    outcome, iid = _build(sid)
    assert (outcome, _row(iid)["amount_inr_paise"]) == ("instructed", 10000)


# ── provider rules (OD-L2) ──────────────────────────────────────────────────────

def test_rules_are_data_holdback_reserve_and_not_payable(rule):
    sid = _creator()
    old, _ = _paid_in(sid, "100.00", "100.00", "INR", at=datetime.now(timezone.utc) - timedelta(days=40))
    new, _ = _paid_in(sid, "100.00", "100.00", "INR")
    _post(old), _post(new)
    rule(holdback_days=30, reserve_bp=1000, reserve_days=30)
    outcome, iid = _build(sid)
    row = _row(iid)
    # only the 40-day-old donation is past the holdback; it is still inside holdback + reserve (60 days): 10 % kept
    assert (outcome, row["eligible_net_inr_paise"], row["reserved_inr_paise"], row["amount_inr_paise"]) == (
        "instructed", 8900, 890, 8010)
    _exported(sid, iid)
    rule(holdback_days=0, reserve_bp=1000, reserve_days=30)
    outcome, iid = _build(sid)
    row = _row(iid)  # both eligible; only the new one is inside its reserve window; the old reserve is released
    assert (row["eligible_net_inr_paise"], row["reserved_inr_paise"], row["amount_inr_paise"]) == (17800, 890, 8900)
    _exported(sid, iid)
    rule(payable=False)
    outcome, iid = _build(sid)  # nothing eligible any more: what was instructed is carried, whole
    assert (outcome, _row(iid)["carried_forward_inr_paise"]) == ("carried_forward", 16910)


# ── OD-7 blocks ─────────────────────────────────────────────────────────────────

def test_a_block_keeps_its_evidence_and_alerts_critically_once_a_day(drop_alerts):
    sid = _creator()
    set_accounting("frozen")
    try:
        outcome, iid = _build(sid)
        assert outcome == "blocked" and _row(iid)["block_reason"] == "accounting_not_active"
        assert _build(sid)[0] == "blocked"  # a block may repeat; each keeps its row
        assert _alerts(sid) == [("critical", "accounting_not_active", "ledger")]
    finally:
        set_accounting("active", "apply")


def test_a_pay15_hold_withholds_only_that_donation_until_it_clears(drop_alerts):
    """OD-4 (a): the donation's amount at risk is held, with a critical alert; never the creator's whole payout."""
    sid = _creator()
    held, _ = _paid(sid, 100)
    clean, _ = _paid(sid, 200)
    _post(held), _post(clean)
    assert _apply(held, None, hold="H-CONFLICT") == "hold"
    outcome, iid = _build(sid)
    row = _row(iid)
    assert (outcome, row["eligible_net_inr_paise"], row["held_inr_paise"], row["amount_inr_paise"]) == (
        "instructed", 17800, 8900, 17800)
    assert _alerts(sid) == [("critical", "pay15_hold", "ledger")]
    with fixture_db() as conn:
        assert conn.execute("SELECT context ->> 'held_inr_paise', context ->> 'instruction_id' FROM "
                            "public.system_alerts WHERE context ->> 'streamer_id' = %s", (sid,)).fetchone() == (
            "8900", str(iid))
    assert _apply(held, 0) == "resolved"  # the hold clears: the held share counts again
    _exported(sid, iid)
    outcome, iid = _build(sid)
    row = _row(iid)
    assert (outcome, row["held_inr_paise"], row["instructed_before_inr_paise"], row["amount_inr_paise"]) == (
        "instructed", 0, 17800, 8900)
    assert len(_alerts(sid)) == 1


def test_a_suspended_creator_blocks(drop_alerts):
    other = _creator()
    with fixture_db() as conn:
        conn.execute("UPDATE public.streamers SET status = 'suspended' WHERE id = %s", (other,))
    assert _row(_build(other)[1])["block_reason"] == "creator_not_active"


def test_a_kyc_hold_blocks_until_it_is_cleared(drop_alerts):
    sid = _creator()
    _post(_paid(sid, 100)[0])
    with fixture_db() as conn:
        user = make_user(f"payout-kyc-{secrets.token_hex(4)}{DOMAIN}", role="streamer")
        conn.execute("UPDATE public.streamers SET user_id = %s WHERE id = %s", (user, sid))
        conn.execute("INSERT INTO public.kyc_payout_holds (user_id, reason) VALUES (%s, 'non_pan_kyc')", (user,))
    assert _row(_build(sid)[1])["block_reason"] == "kyc_payout_hold"
    with fixture_db() as conn:
        conn.execute("UPDATE public.kyc_payout_holds SET cleared_at = now(), cleared_reason = 'pan_verified' "
                     "WHERE user_id = %s", (user,))
    assert _build(sid)[0] == "instructed"


def test_a_fee_above_the_ceiling_blocks(drop_alerts):
    sid = _creator()
    _set_rate(sid, 1101, 1)  # TEST-ONLY: written as the owner, past the definer that would refuse it
    _post(_paid(sid, 100)[0])
    assert _row(_build(sid)[1])["block_reason"] == "fee_above_ceiling"


def test_an_unmirrored_reversal_blocks(drop_alerts):
    sid = _creator()
    did, pid = _paid(sid, 100)
    _post(did)
    _refund(did, pid, 5000, [])  # PAY-15 reversed half; the ledger has not posted it yet
    assert _row(_build(sid)[1])["block_reason"] == "ledger_behind"
    _post(did)
    assert _build(sid)[0] == "instructed"


def test_an_evaluation_error_commits_the_blocked_evidence_and_the_alert(drop_alerts):
    sid = _creator()
    with fixture_db() as conn:
        conn.execute("CREATE FUNCTION public.w5_test_fail() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                     "IF NEW.outcome <> 'blocked' THEN RAISE EXCEPTION 'forced' USING ERRCODE = 'P0001'; END IF; "
                     "RETURN NEW; END $$")
        conn.execute("CREATE TRIGGER w5_test_fail BEFORE INSERT ON public.ledger_payout_instructions "
                     "FOR EACH ROW EXECUTE FUNCTION public.w5_test_fail()")
    try:
        outcome, iid = _build(sid)
    finally:
        with fixture_db() as conn:
            conn.execute("DROP TRIGGER w5_test_fail ON public.ledger_payout_instructions")
            conn.execute("DROP FUNCTION public.w5_test_fail()")
    row = _row(iid)  # read on a new connection: committed
    assert (outcome, row["block_reason"], row["block_detail"]) == ("blocked", "evaluation_failed", "P0001")
    assert _alerts(sid) == [("critical", "evaluation_failed", "ledger")]
    assert _build(sid)[0] == "nothing_payable"  # the next successful evaluation is the reconciliation


def test_a_future_as_of_is_refused():
    with as_role(LEDGER) as conn, pytest.raises(psycopg.errors.InvalidParameterValue):
        conn.execute(BUILD, (_creator(), datetime.now(timezone.utc) + timedelta(hours=1)))
