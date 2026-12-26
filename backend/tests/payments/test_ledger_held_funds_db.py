"""0123 on PostgreSQL (Q-25, Q-132): only an approved donation is payable, and a rejected one's money is held apart."""

import importlib.util
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest

from tests.agency.test_agency_commission_accrual_db import accrue, seed_rate
from tests.agency.test_agency_commission_rates_db import affiliation
from tests.agency.test_agency_portal_db import portal  # noqa: F401 (the fixture)
from tests.integration import db, fixture_db, requires_db
from tests.payments.receipt_standin import test_only_receipts_count_as_verified  # noqa: F401 (the fixture)
from tests.payments.test_accounting_db import _apply, _paid
from tests.payments.test_ledger_db import ROLES, _check, _post, _refund, as_role
from tests.payments.test_ledger_fx_settlement_db import _clean_fx, _rzp_usd, _settled_line  # noqa: F401
from tests.payments.test_ledger_fx_shares_db import _clean_shares, _final, _payable, _shares  # noqa: F401
from tests.payments.test_ledger_payout_db import _admin, _build, _export_event, _now
from tests.payments.test_ledger_settlement_db import _clean, importer  # noqa: F401 (fixtures)
from tests.payments.test_payout_batches_db import (  # noqa: F401 (confirmed, gate_open, policy: the fixtures)
    _close, _creator, _earn, _lines, _written, confirmed, gate_open, policy)
from tests.payments.test_payout_fence_db import _Run, _staged, _waiting
from tests.stepup.test_sec_a_f_db import api  # noqa: F401 (the fixture)
from tests.stepup.test_stepup_db import guards_off, verifier  # noqa: F401 (verifier: importer's fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active",
                                                   "test_only_receipts_count_as_verified")]
SYNC = "SELECT public.ledger_held_sync(%s)"
GATED = "SELECT public.ledger_held_pending_gated(%s)"
SWITCH = "SELECT public.ledger_set_held_funds(%s, 'authtest-operator', 'authtest-reference', 'test only: switch')"
TABLES = ("ledger_held_moves", "ledger_held_funds_switch")


@pytest.fixture(autouse=True)
def _clean_held(_clean_shares):  # noqa: F811 (after it, so torn down first)
    yield
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.ledger_entries DISABLE TRIGGER ledger_entries_append_only")
        conn.execute("DELETE FROM public.ledger_entries WHERE entry_kind = 'held_move'")
        conn.execute("ALTER TABLE public.ledger_entries ENABLE TRIGGER ledger_entries_append_only")
        for t in TABLES:
            conn.execute(f"ALTER TABLE public.{t} DISABLE TRIGGER {t}_append_only")
            conn.execute(f"DELETE FROM public.{t}")
            conn.execute(f"ALTER TABLE public.{t} ENABLE TRIGGER {t}_append_only")


@pytest.fixture
def started():
    """The owner switched the walker on before the donations of the test were booked."""
    with fixture_db() as conn:
        conn.execute(SWITCH, (True,))


def _moderate(did: str, status: str) -> None:
    with fixture_db() as conn:
        conn.execute("UPDATE public.donations SET moderation_status = %s WHERE id = %s", (status, did))


def _sync(did: str) -> str:
    with fixture_db() as conn:
        return conn.execute(SYNC, (did,)).fetchone()[0]


def _booked(did: str) -> dict:
    """{component: INR paise}, net of refunds and of what moved to or from the held account."""
    with fixture_db() as conn:
        return {k: v for k, v in conn.execute(
            "SELECT component, sum(CASE WHEN entry_kind = 'component_reversal' THEN -amount_inr_paise ELSE "
            "amount_inr_paise END)::bigint FROM public.ledger_entries WHERE donation_id = %s AND component NOT IN "
            "('gross', 'fx') GROUP BY component", (did,)).fetchall() if v}


def _moves(did: str) -> int:
    with db("hyperchat_readonly") as conn:
        return conn.execute("SELECT count(*) FROM public.ledger_held_moves WHERE donation_id = %s", (did,)).fetchone()[0]


def _retained(sid: str) -> int:
    with db("hyperchat_readonly") as conn:
        return conn.execute("SELECT o_retained_platform FROM public.ledger_payout_figures(%s, now())", (sid,)).fetchone()[0]


def _one(sid: str, amount: int = 100, moderation: str = "approved") -> tuple[str, str]:
    did, pid = _paid(sid, amount, moderation=moderation)
    assert _post(did) == "recognized"
    return did, pid


def _listed(did: str) -> set:
    funds = _check()["held_funds"]
    return {k for k, v in funds.items() if isinstance(v, dict) and did in v["donations"]}


def _assert_clean(did: str) -> None:
    assert {k for k, v in _check()["invariants"].items() if did in v.get("donations", ())} == set()


# ── payable needs approval (no switch) ───────────────────────────────────────────

@pytest.mark.parametrize("status, payable", [("approved", 8900), ("auto_approved", 8900), ("pending", 0), ("rejected", 0)])
def test_only_an_approved_donation_is_payable(status, payable):
    sid, _ = _creator()
    did, _ = _one(sid, moderation=status)
    assert _payable(sid) == (payable, 8900 - payable)
    assert _retained(sid) == (0 if status == "rejected" else 1100)  # a rejected one is no revenue either
    assert _booked(did) == {"creator": 8900, "platform": 1100} and _moves(did) == 0  # nothing is posted for it


def test_a_payout_pays_the_eligible_donations_of_a_creator_only(importer):  # noqa: F811
    """Mixed: approved, pending, rejected, unsettled and disputed donations of one creator."""
    sid, _ = _creator()
    _one(sid, 100)
    _one(sid, 200, "pending")
    _one(sid, 300, "rejected")
    _rzp_usd(sid)
    disputed, _ = _one(sid, 400)
    _apply(disputed, 0, flags=("F-OPEN",))
    as_of = _now()
    outcome, iid = _build(sid, as_of)
    with db("hyperchat_readonly") as conn:
        row = conn.execute("SELECT amount_inr_paise, donations_recorded, (SELECT count(*) FROM "
                           "public.ledger_payout_instruction_donations n WHERE n.instruction_id = p.id) FROM "
                           "public.ledger_payout_instructions p WHERE id = %s", (iid,)).fetchone()
    assert outcome == "instructed" and row == (8900, True, 1)


def test_an_approval_alone_releases_nothing_else(importer):  # noqa: F811
    sid, _ = _creator()
    did, pid = _rzp_usd(sid)
    _moderate(did, "pending")
    _moderate(did, "approved")
    assert _payable(sid)[0] == 0  # still waits for its settlement evidence
    _settled_line(importer, pid, 889900)
    assert _final(did) == "final" and _payable(sid)[0] == _shares(889900)["creator"]


# ── the held account ─────────────────────────────────────────────────────────────

def test_a_rejection_moves_both_shares_and_an_approval_moves_them_back_once_per_change(started):
    sid, _ = _creator()
    did, _ = _one(sid)
    assert _sync(did) == "unchanged"  # approved: nothing to move
    for n in range(1, 4):  # approve and reject alternate without limit
        _moderate(did, "rejected")
        before = _payable(sid)
        assert _sync(did) == "moved_to_held" and _sync(did) == "unchanged"
        assert _booked(did) == {"held": 10000} and _moves(did) == 2 * n - 1
        assert _payable(sid) == before == (0, 8900) and _retained(sid) == 0  # the figures never depended on the walker
        _assert_clean(did)
        _moderate(did, "pending")
        assert _sync(did) == "pending" and _booked(did) == {"held": 10000}
        _moderate(did, "approved")
        assert _payable(sid) == (0, 8900)  # approved, but its money is still held: not payable before it is back
        assert "awaiting_return" in _listed(did)
        assert _sync(did) == "moved_back" and _sync(did) == "unchanged"
        assert _booked(did) == {"creator": 8900, "platform": 1100} and _payable(sid) == (8900, 0)
        _assert_clean(did)


def test_refunds_of_a_held_donation_reduce_the_held_money_and_a_later_approval_returns_the_rest(started):
    sid, _ = _creator()
    did, pid = _one(sid)
    _moderate(did, "rejected")
    assert _sync(did) == "moved_to_held"
    refs = []
    _refund(did, pid, 2500, refs)
    assert _sync(did) == "reversal_pending"  # the ledger has not mirrored the refund: what is left is unknown
    assert _post(did) == "reversed" and _sync(did) == "adjusted"
    assert _booked(did) == {"held": 7500}
    _assert_clean(did)
    _moderate(did, "approved")
    assert _sync(did) == "moved_back" and _booked(did) == {"creator": 6675, "platform": 825}
    _moderate(did, "rejected")
    assert _sync(did) == "moved_to_held"
    _refund(did, pid, 10000, refs)
    assert _post(did) == "reversed" and _sync(did) == "adjusted"
    assert _booked(did) == {}  # refunded in full: nothing is held
    _assert_clean(did)


@pytest.mark.parametrize("settled", [889900, 900100])
def test_the_final_rate_of_a_held_foreign_donation_changes_the_held_money(started, importer, settled):  # noqa: F811
    sid, _ = _creator()
    did, pid = _rzp_usd(sid)
    _moderate(did, "rejected")
    assert _sync(did) == "moved_to_held"
    _settled_line(importer, pid, settled)
    assert _final(did) == "final" and _sync(did) == "adjusted"
    assert _booked(did) == {"held": settled}
    _assert_clean(did)
    with fixture_db() as conn:  # and the account hold (Q-135) does not take the move for a wrong split
        assert conn.execute("SELECT count(*) FROM public.ledger_fx_account_holds(%s)", (sid,)).fetchone()[0] == 0
    _moderate(did, "approved")
    want = _shares(settled)
    assert _sync(did) == "moved_back"
    assert _booked(did) == {"creator": want["creator"], "platform": want["platform"]}
    assert _payable(sid) == (want["creator"], 0)


def test_the_commission_of_a_rejected_donation_is_reversed_and_none_accrues_meanwhile(started, portal):  # noqa: F811
    since = datetime.now(UTC) - timedelta(days=2)
    aff, sid = affiliation(portal, "held-k")
    seed_rate(aff, 500, since)
    on_hold, _ = _one(sid)
    assert accrue(on_hold) == "on_hold"  # the partnership is not active yet
    actor = _admin()
    with fixture_db() as conn:  # as agency_affiliation_activate records it
        conn.execute("UPDATE public.agency_affiliations SET state = 'active', activated_at = %s, activated_by = %s "
                     "WHERE id = %s", (since, actor, aff))
    accrued, _ = _one(sid)
    assert accrue(accrued) == "accrued" and _booked(accrued)["commission"] == 500
    fresh, _ = _one(sid)
    _moderate(on_hold, "rejected")
    _moderate(accrued, "rejected")
    _moderate(fresh, "rejected")
    with fixture_db() as conn:
        assert conn.execute("SELECT public.agency_commission_block_reason(%s)", (accrued,)).fetchone()[0] == (
            "donation_not_approved")  # by status: no switch, no walk
        assert conn.execute("SELECT public.agency_commission_block_reason(%s)", (on_hold,)).fetchone()[0] == (
            "affiliation_not_active")  # 0080's own reasons still come first
        platform, commission = conn.execute(
            "SELECT sum(platform_minor)::bigint, sum(commission_minor)::bigint FROM "
            "public.agency_commission_margins((SELECT agency_id FROM public.agency_affiliations WHERE id = %s))",
            (aff,)).fetchone()
    assert (platform, commission) == (0, 0)
    assert accrue(fresh) == "not_approved"
    assert _sync(accrued) == "moved_to_held" and _booked(accrued) == {"held": 10000}
    _assert_clean(accrued)
    _moderate(accrued, "approved")
    _moderate(fresh, "approved")
    assert _sync(accrued) == "moved_back"
    assert _booked(accrued) == {"creator": 8900, "platform": 1100, "commission": 500}
    assert accrue(fresh) == "accrued"


def test_a_pay15_hold_freezes_the_move(started):
    sid, _ = _creator()
    did, _ = _one(sid)
    _moderate(did, "rejected")
    assert _apply(did, None, hold="H-CONFLICT") == "hold"
    assert _sync(did) == "pay15_hold" and _moves(did) == 0


def test_parallel_walks_move_the_money_once(started):
    sid, _ = _creator()
    did, _ = _one(sid)
    _moderate(did, "rejected")
    results = []
    threads = [threading.Thread(target=lambda: results.append(_sync(did))) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == ["moved_to_held"] + ["unchanged"] * 5
    assert _booked(did) == {"held": 10000} and _moves(did) == 1


@pytest.mark.parametrize("first, then", [("rejected", "approved"), ("approved", "rejected")])
def test_a_status_change_during_an_open_walk_is_withheld_and_moved_once_next_pass(started, first, then):
    """The walker takes no row lock (0067): moderation commits while a walk is open, which acted on the old status."""
    sid, _ = _creator()
    did, _ = _one(sid)
    if first == "approved":  # held money of a donation approved again: the open walk moves it back
        _moderate(did, "rejected")
        assert _sync(did) == "moved_to_held"
    _moderate(did, first)
    with fixture_db() as walk, walk.transaction():
        assert walk.execute(SYNC, (did,)).fetchone()[0] == ("moved_to_held" if first == "rejected" else "moved_back")
        _moderate(did, then)  # commits at once: nothing waits on the open walk
        if then == "rejected":
            assert _payable(sid) == (0, 8900)  # rejected: never payable, whatever the walk does
    # the walk committed a move for the old status: the figures withhold the donation until the next pass
    assert _payable(sid) == (0, 8900)
    assert _sync(did) == ("moved_back" if then == "approved" else "moved_to_held") and _sync(did) == "unchanged"
    held = {"held": 10000} if then == "rejected" else {"creator": 8900, "platform": 1100}
    assert _booked(did) == held and _payable(sid) == ((0, 8900) if then == "rejected" else (8900, 0))
    _assert_clean(did)


# ── already paid out ─────────────────────────────────────────────────────────────

def _problem(batch: int) -> str | None:
    with fixture_db() as conn:
        return conn.execute("SELECT public.ledger_payout_batch_problem(%s, 'approve')", (batch,)).fetchone()[0]


def test_a_rejection_before_the_export_counts_as_unpaid_and_after_it_moves_nothing(started, policy):  # noqa: F811
    policy(_admin())
    sid, _ = _creator()
    did, _ = _one(sid)
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    _, batch = _close(as_of)
    assert _lines(batch)[sid] == (8900, None, "4321") and _problem(batch) is None
    _moderate(did, "rejected")
    with db("hyperchat_readonly") as conn:  # instructed, not exported: the money has not left, so it is withheld
        assert conn.execute("SELECT o_eligible_net, o_balance FROM public.ledger_payout_figures(%s, now())",
                            (sid,)).fetchone() == (0, -8900)
    assert _problem(batch) == "balance_changed"  # and the batch is refused
    _export_event(batch)
    with db("hyperchat_readonly") as conn:  # exported: nothing moves by itself, so the next payout is not lowered
        assert conn.execute("SELECT o_eligible_net, o_balance FROM public.ledger_payout_figures(%s, now())",
                            (sid,)).fetchone() == (8900, 0)
    assert _sync(did) == "already_paid" and _moves(did) == 0
    assert _listed(did) == {"paid_out_before_rejection"}


def test_a_donation_rejected_later_that_no_payout_included_is_never_taken_for_paid(started):
    """Pending while the exported payout was built, rejected afterwards: it must not become payable by that payout."""
    sid, _ = _creator()
    _earn(sid)
    did, _ = _one(sid, 200, "pending")
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    _, batch = _close(as_of)
    _export_event(batch)
    _moderate(did, "rejected")
    with db("hyperchat_readonly") as conn:
        assert conn.execute("SELECT o_balance, o_held FROM public.ledger_payout_figures(%s, now())",
                            (sid,)).fetchone() == (0, 17800)
    assert _sync(did) == "moved_to_held"


@pytest.mark.parametrize("exported", [False, True])
def test_every_payout_stores_what_it_settled_and_only_that_record_makes_a_donation_paid(started, policy, exported):  # noqa: F811
    """0125 is not installed while an earlier payout without a record counts (database/tests/test_migrations.py). Each payout
    calculated since then has one; the record is taken away here by hand, to show what the answer rests on."""
    policy(_admin())
    sid, _ = _creator()
    did, _ = _one(sid)
    as_of = _now()
    outcome, iid = _build(sid, as_of)
    _, batch = _close(as_of)
    assert outcome == "instructed" and _problem(batch) is None
    with fixture_db() as conn:
        assert conn.execute(
            "SELECT p.donations_recorded, ARRAY(SELECT i.donation_id::text FROM public.ledger_payout_instruction_donations i WHERE "
            "i.instruction_id = p.id), (SELECT jsonb_object_agg(s.item_id, s.settled_inr_paise) FROM "
            "public.ledger_payout_instruction_shares s WHERE s.instruction_id = p.id) FROM public.ledger_payout_instructions p "
            "WHERE p.id = %s", (iid,)).fetchone() == (True, [did], {did: 8900})
    with guards_off("ledger_payout_instruction_donations") as conn:
        conn.execute("DELETE FROM public.ledger_payout_instruction_donations WHERE instruction_id = %s", (iid,))
    with guards_off("ledger_payout_instructions") as conn:
        conn.execute("UPDATE public.ledger_payout_instructions SET donations_recorded = false WHERE id = %s", (iid,))
    assert _problem(batch) == "balance_changed"  # without its list of donations no batch goes on
    if exported:
        _export_event(batch)
    _moderate(did, "rejected")
    if exported:
        assert _sync(did) == "already_paid" and "paid_out_before_rejection" in _listed(did)  # its share still says so
        with guards_off("ledger_payout_instruction_shares") as conn:
            conn.execute("DELETE FROM public.ledger_payout_instruction_shares WHERE instruction_id = %s", (iid,))
    assert _sync(did) == "moved_to_held"  # not exported, or nothing names the donation


def test_only_the_calculation_writes_a_payout():
    """So none exists without its record."""
    with fixture_db() as conn:
        assert conn.execute("SELECT proname FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND prosrc ~* "
                            "'insert\\s+into\\s+public\\.ledger_payout_instructions\\M'").fetchall() == [
                                ("ledger_payout_shadow_build",)]
        assert not any(conn.execute("SELECT has_table_privilege(%s, 'public.ledger_payout_instructions', 'INSERT, UPDATE')",
                                    (role,)).fetchone()[0] for role in ROLES)


@pytest.mark.parametrize("stage", ["approve", "manifest", "export"])
def test_no_payout_stage_passes_after_a_rejection(api, policy, stage):  # noqa: F811
    step, sid, batch = _staged(api, policy, stage, f"held-{stage}")
    with fixture_db() as conn:
        did = conn.execute("SELECT id::text FROM public.donations WHERE streamer_id = %s", (sid,)).fetchone()[0]
    _moderate(did, "rejected")
    refused = step()
    assert refused.status_code == 409 and refused.json()["code"] == "balance_changed", refused.text
    _moderate(did, "approved")
    assert step().status_code == 200


# ── every donation a batch includes must be payable, whatever else the creator earned ──

def _figures(sid: str) -> tuple[int, int, int]:
    """(eligible, instructed, balance) now."""
    with db("hyperchat_readonly") as conn:
        return conn.execute("SELECT o_eligible_net, o_instructed_before, o_balance FROM "
                            "public.ledger_payout_figures(%s, now())", (sid,)).fetchone()


def _only(sid: str) -> str:
    with fixture_db() as conn:
        (row,) = conn.execute("SELECT id::text FROM public.donations WHERE streamer_id = %s", (sid,)).fetchall()
    return row[0]


def _next_payout(sid: str) -> tuple[int, set]:
    """Build the next instruction: (amount, the donations it includes)."""
    outcome, iid = _build(sid, _now())
    assert outcome == "instructed"
    with fixture_db() as conn:
        return conn.execute("SELECT amount_inr_paise FROM public.ledger_payout_instructions WHERE id = %s",
                            (iid,)).fetchone()[0], {r[0] for r in conn.execute(
                                "SELECT donation_id::text FROM public.ledger_payout_instruction_donations "
                                "WHERE instruction_id = %s", (iid,)).fetchall()}


def _balance_only_problem(batch: int, stage: str) -> str | None:
    """TEST-ONLY, rolled back: the answer without the check of each donation."""
    path = Path(__file__).resolve().parents[3] / "database/migrations/versions/0097_ledger_payout_export.py"
    spec = importlib.util.spec_from_file_location("_held_funds_0097", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        conn.execute(module.PROBLEM_SQL.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1))
        return conn.execute("SELECT public.ledger_payout_batch_problem(%s, %s)", (batch, stage)).fetchone()[0]


@pytest.mark.parametrize("walker", [False, True])
@pytest.mark.parametrize("stage", ["approve", "manifest", "export"])
def test_other_earnings_never_cover_a_rejected_donation(api, policy, stage, walker):  # noqa: F811
    """Two donations of 8,900 each: the included one is rejected while the other became payable, so the balance is 0."""
    if walker:
        with fixture_db() as conn:
            conn.execute(SWITCH, (True,))
    step, sid, batch = _staged(api, policy, stage, f"cover-{stage}-{walker}")
    first = _only(sid)
    assert _figures(sid) == (8900, 8900, 0)
    second, _ = _one(sid, 100, "pending")
    _moderate(second, "approved")
    assert _figures(sid) == (17800, 8900, 8900)
    _moderate(first, "rejected")
    if walker:
        assert _sync(first) == "moved_to_held"
    assert _figures(sid) == (8900, 8900, 0)
    assert _balance_only_problem(batch, stage) is None  # so it is the check of each donation that refuses
    before = _written(batch)
    refused = step()
    assert refused.status_code == 409 and refused.json()["code"] == "balance_changed", refused.text
    assert _written(batch) == before
    with fixture_db() as conn:  # TEST-ONLY: as the rejection of the batch voids its instruction
        conn.execute("INSERT INTO public.ledger_payout_instruction_voids (instruction_id, reason) SELECT "
                     "l.instruction_id, 'test only: voided' FROM public.ledger_payout_batch_lines l "
                     "WHERE l.batch_id = %s", (batch,))
    assert _next_payout(sid) == (8900, {second})  # the approved donation and nothing else


def test_without_a_rejection_other_earnings_change_nothing_and_no_payout_row_is_ever_edited(api, policy):  # noqa: F811
    step, sid, batch = _staged(api, policy, "export", "cover-control")
    second, _ = _one(sid)
    assert step().status_code == 200
    assert _figures(sid) == (17800, 8900, 8900) and _next_payout(sid) == (8900, {second})
    for table, column in (("ledger_payout_batches", "built_at"), ("ledger_payout_batch_lines", "batch_id"),
                          ("ledger_payout_batch_events", "batch_id"), ("ledger_payout_manifests", "batch_id"),
                          ("ledger_payout_exports", "batch_id"), ("ledger_payout_export_deliveries", "batch_id")):
        key = "id" if table == "ledger_payout_batches" else "batch_id"
        for sql in (f"UPDATE public.{table} SET {column} = {column} WHERE {key} = %s",
                    f"DELETE FROM public.{table} WHERE {key} = %s"):
            with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
                conn.execute(sql, (batch,))


def test_one_rejected_donation_of_several_refuses_the_batch(policy):  # noqa: F811
    policy(_admin())
    sid, _ = _creator()
    included = [_one(sid, amount)[0] for amount in (100, 200)]
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    _, batch = _close(as_of)
    _one(sid, 500)  # more than either of them
    assert _problem(batch) is None
    for did in included:
        for status in ("rejected", "pending"):
            _moderate(did, status)
            assert _figures(sid)[2] > 0 and _problem(batch) == "balance_changed"
        _moderate(did, "approved")
        assert _problem(batch) is None


def test_a_dispute_a_hold_and_a_refund_that_other_earnings_cover(policy):  # noqa: F811
    """A dispute flag or a PAY-15 hold on an included donation refuses the batch. A refund stays in the figures as a lower
    share, so what is paid in total is right and the batch may go on."""
    policy(_admin())
    for change in ("dispute", "hold", "refund"):
        sid, _ = _creator()
        did, pid = _one(sid)
        as_of = _now()
        assert _build(sid, as_of)[0] == "instructed"
        _, batch = _close(as_of)
        _one(sid)
        assert _problem(batch) is None
        if change == "dispute":
            _apply(did, 0, flags=("F-OPEN",))
            assert _figures(sid)[2] == 0 and _problem(batch) == "balance_changed"
        elif change == "hold":
            assert _apply(did, None, hold="H-CONFLICT") == "hold"
            assert _figures(sid)[2] == 0 and _problem(batch) == "payout_block"  # 0084's own block answers first
        else:
            _refund(did, pid, 10000, [])
            assert _problem(batch) == "blocks_present"  # not in the ledger yet
            assert _post(did) == "reversed"
            assert _figures(sid) == (8900, 8900, 0) and _problem(batch) is None
            _export_event(batch)
            assert _figures(sid) == (8900, 8900, 0)  # nothing more is owed: 8,900 in total, for the second donation


def test_a_batch_without_a_record_of_its_donations_is_refused(policy):  # noqa: F811
    policy(_admin())
    sid, _ = _creator()
    _one(sid)
    as_of = _now()
    _, iid = _build(sid, as_of)
    _, batch = _close(as_of)
    assert _problem(batch) is None
    with fixture_db() as conn, conn.transaction():  # TEST-ONLY: as built before 0123
        conn.execute("ALTER TABLE public.ledger_payout_instructions DISABLE TRIGGER USER")
        conn.execute("UPDATE public.ledger_payout_instructions SET donations_recorded = false WHERE id = %s", (iid,))
        conn.execute("ALTER TABLE public.ledger_payout_instructions ENABLE TRIGGER USER")
    assert _problem(batch) == "balance_changed"  # nothing changed, and nothing says so


def test_a_rejection_and_an_export_exclude_each_other(api, policy):  # noqa: F811
    """0097's fence: the one that has the payout lock first is finished before the other decides."""
    step, sid, batch = _staged(api, policy, "export", "cover-race-a")
    first = _only(sid)
    _one(sid)
    with fixture_db() as w:  # the rejection first: the export waits for it, and sees it
        w.execute("BEGIN")
        w.execute("UPDATE public.donations SET moderation_status = 'rejected' WHERE id = %s", (first,))
        export = _Run(step)
        assert _waiting(), "the export did not wait for the open rejection"
        w.execute("COMMIT")
    r = export.value()
    assert r.status_code == 409 and r.json()["code"] == "balance_changed", r.text
    _moderate(first, "approved")
    with fixture_db() as holder:  # the export first: the rejection waits, and finds the donation paid out
        holder.execute("BEGIN")
        holder.execute("SELECT public.ledger_payout_lock()")
        export = _Run(step)
        assert _waiting(1), "the export did not queue"
        rejection = _Run(lambda: _moderate(first, "rejected"))
        assert _waiting(2), "the rejection did not queue behind the export"
        holder.execute("COMMIT")
    r = export.value()
    assert r.status_code == 200 and r.headers["x-export-result"] == "exported", r.text
    rejection.value()
    assert _figures(sid) == (17800, 8900, 8900)  # paid out before the rejection: the next payout is not lowered
    assert "paid_out_before_rejection" in _listed(first)


# ── switch, start and access ─────────────────────────────────────────────────────

def test_the_walker_is_off_until_the_owner_switches_it_on_and_older_bookings_are_only_listed():
    sid, _ = _creator()
    old, _ = _one(sid)
    _moderate(old, "rejected")
    with db("hyperchat_ledger_poster") as conn:
        assert conn.execute(GATED, (100,)).fetchone()[0] == {"disabled": 0}
    assert _sync(old) == "before_start"
    with fixture_db() as conn:
        conn.execute(SWITCH, (True,))
    new, _ = _one(sid)
    _moderate(new, "rejected")
    with db("hyperchat_ledger_poster") as conn:
        counts = conn.execute(GATED, (1000,)).fetchone()[0]
    assert counts["moved_to_held"] >= 1 and counts["before_start"] >= 1
    assert _booked(new) == {"held": 10000} and _booked(old) == {"creator": 8900, "platform": 1100}
    assert _listed(old) == {"not_moved"} and _listed(new) == {"held"}
    assert _payable(sid) == (0, 17800)  # neither is payable
    with fixture_db() as conn:
        conn.execute(SWITCH, (False,))
    with db("hyperchat_ledger_poster") as conn:
        assert conn.execute(GATED, (100,)).fetchone()[0] == {"disabled": 0}


def test_nobody_but_the_owner_moves_reads_or_switches_and_the_records_are_append_only(started):
    did, _ = _one(_creator()[0])
    _moderate(did, "rejected")
    assert _sync(did) == "moved_to_held"
    for role in (r for r in ROLES if r != "public"):
        for sql, args, allowed in ((SYNC, (did,), ()), (SWITCH, (True,), ()),
                                   ("SELECT count(*) FROM public.ledger_held_funds_switch", (), ()),
                                   ("SELECT count(*) FROM public.ledger_held_moves", (), ("hyperchat_readonly",)),
                                   (GATED, (1,), ("hyperchat_ledger_poster",))):
            if role in allowed:
                continue
            with as_role(role) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql, args)
    for table in ("ledger_held_moves", "ledger_held_funds_switch"):
        with fixture_db() as conn, pytest.raises(psycopg.Error):
            conn.execute(f"DELETE FROM public.{table}")


def test_no_function_releases_the_held_money():
    """Only ledger_held_sync writes the held account, and only back to the shares it came from."""
    with fixture_db() as conn:
        writers = {r[0] for r in conn.execute(
            "SELECT proname FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND prosrc ~ "
            "'INSERT INTO public.ledger_(entries|held_moves)' AND prosrc ~ '''held_move'', '").fetchall()}
    assert writers == {"ledger_held_sync"}


def test_the_checker_flags_a_move_that_does_not_balance(started):
    did, _ = _one(_creator()[0])
    _moderate(did, "rejected")
    assert _sync(did) == "moved_to_held"
    with fixture_db() as conn, conn.transaction():  # TEST-ONLY: a tampered entry
        conn.execute("ALTER TABLE public.ledger_entries DISABLE TRIGGER ledger_entries_append_only")
        conn.execute("UPDATE public.ledger_entries SET amount_inr_paise = amount_inr_paise + 1 WHERE donation_id = %s "
                     "AND component = 'held'", (did,))
        conn.execute("ALTER TABLE public.ledger_entries ENABLE TRIGGER ledger_entries_append_only")
    assert did in _check()["invariants"]["L9"]["donations"]
