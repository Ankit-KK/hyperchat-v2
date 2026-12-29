"""0122 on PostgreSQL (Q-10): the creator's and the platform's INR at the evidenced final rate.

Settlement evidence is imported through #345's real path (its `importer` fixture), refunds go through PAY-15's own
functions, and every expected figure is recomputed here from the approved rule (app.ledger.check), never read back."""

import re
import secrets
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import psycopg
import pytest

from app.ledger import check, shadow
from tests.agency.test_agency_commission_accrual_db import accrue, seed_rate
from tests.agency.test_agency_commission_rates_db import affiliation
from tests.agency.test_agency_portal_db import portal  # noqa: F401 (the fixture)
from tests.integration import db, fixture_db, requires_db
from tests.payments.receipt_standin import test_only_receipts_count_as_verified  # noqa: F401 (the fixture)
from tests.payments.test_accounting_db import _creator, _evidence, _paid
from tests.payments.test_ledger_db import ROLES, _check, _post, _refund, _set_rate
from tests.payments.test_ledger_fx_settlement_db import (PROVISIONAL, _alerts, _clean_fx, _record,  # noqa: F401
                                                         _rematch, _rzp_usd, _settle, _settled_line)
from tests.payments.test_ledger_payout_db import _alerts as _payout_alerts, _build, _now
from tests.payments.test_ledger_settlement_db import _clean, _line, _ref, _synced, importer  # noqa: F401 (fixtures)
from tests.payments.test_ledger_shadow_db import _run, _v1
from tests.payments.test_ledger_stripe_db import _fx_entry, _rate, _spost, _stripe_paid
from tests.payments.test_payout_batches_db import _close, _earn, _lines, gate_open  # noqa: F401 (autouse fixture)
from tests.payments.test_payout_batches_db import _creator as _payout_creator
from tests.payments.test_payout_batches_db import _voided, policy  # noqa: F401 (policy: the fixture)
from tests.payments.test_payout_fence_db import _dispute, _staged
from tests.stepup.test_sec_a_f_db import api  # noqa: F401 (the fixture)
from tests.stepup.test_stepup_db import verifier  # noqa: F401 (importer's fixture)

# the receipts of these tests count as verified (TEST-ONLY); without that: test_ledger_fx_receipt_verified_db
pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active", "test_only_receipts_count_as_verified")]
FINAL = "SELECT public.ledger_fx_shares_settle(%s)"
WALK = "SELECT public.ledger_fx_shares_settle_pending(%s)"
TABLES = ("ledger_fx_refund_settlements", "ledger_fx_shares_switch", "ledger_fx_share_settlements")
REFUND = "SELECT public.ledger_fx_refund_settle(%s)"
GATED = "SELECT public.ledger_fx_shares_pending_gated(%s)"
SWITCH = "SELECT public.ledger_set_fx_shares(%s, %s, 'authtest-operator', 'authtest-reference', 'test only: switch')"
GROSS = 10000  # 100.00 USD


@pytest.fixture(autouse=True)
def _clean_shares(_clean_fx):  # noqa: F811 (set up after it, so torn down before it: these rows reference its records)
    yield
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.ledger_entries DISABLE TRIGGER ledger_entries_append_only")
        conn.execute("DELETE FROM public.ledger_entries WHERE donation_id IN "
                     "(SELECT donation_id FROM public.ledger_fx_share_settlements)")
        conn.execute("ALTER TABLE public.ledger_entries ENABLE TRIGGER ledger_entries_append_only")
        for t in TABLES:
            conn.execute(f"ALTER TABLE public.{t} DISABLE TRIGGER {t}_append_only")
            conn.execute(f"DELETE FROM public.{t}")
            conn.execute(f"ALTER TABLE public.{t} ENABLE TRIGGER {t}_append_only")


def _final(did: str) -> str:
    with fixture_db() as conn:
        return conn.execute(FINAL, (did,)).fetchone()[0]


def _forget(sql: str, table: str, *params) -> None:
    """TEST-ONLY: delete append-only rows, as a restore to an earlier point loses them."""
    with fixture_db() as conn, conn.transaction():
        conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {table}_append_only")
        conn.execute(f"DELETE FROM public.{table} WHERE {sql}", params)
        conn.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {table}_append_only")


def _shares(gross: int, fee: int = 1100) -> dict:
    creator = check.creator_share(gross, fee, 0)
    return {"gross": gross, "creator": creator, "tds": 0, "platform": gross - creator}


def _left(gross: int, reversed_minor: int) -> int:
    return gross - gross * reversed_minor // GROSS


def _net(did: str) -> dict:
    with fixture_db() as conn:
        rows = dict(conn.execute(
            "SELECT component, sum(CASE WHEN entry_kind = 'component_reversal' THEN -amount_inr_paise ELSE "
            "amount_inr_paise END)::bigint FROM public.ledger_entries WHERE donation_id = %s AND component <> 'fx' "
            "GROUP BY component", (did,)).fetchall())
    return rows


def _final_entries(did: str) -> dict:
    with fixture_db() as conn:
        rows = conn.execute("SELECT component, amount_inr_paise, amount_minor, source_version = (SELECT id FROM "
                            "public.ledger_fx_settlements s WHERE s.donation_id = l.donation_id) FROM "
                            "public.ledger_entries l WHERE donation_id = %s AND entry_kind = 'fx_final_share'",
                            (did,)).fetchall()
    assert all(minor == 0 and cited for _, _, minor, cited in rows)
    return {component: inr for component, inr, _, _ in rows}


def _marker(did: str) -> tuple | None:
    with db("hyperchat_readonly") as conn:
        return conn.execute("SELECT final_gross_inr_paise, reversed_minor, gross_change_paise, creator_change_paise, "
                            "platform_change_paise, commission_change_paise FROM public.ledger_fx_share_settlements "
                            "WHERE donation_id = %s", (did,)).fetchone()


def _payable(sid: str) -> tuple[int, int]:
    """(what the figures pay, what they withhold), read as the read-only role (0111)."""
    with db("hyperchat_readonly") as conn:
        return conn.execute("SELECT o_eligible_net, o_held FROM public.ledger_payout_figures(%s, now())",
                            (sid,)).fetchone()


def _assert_clean(did: str) -> None:
    found = {k: v["donations"] for k, v in _check()["invariants"].items() if did in v.get("donations", ())}
    assert found == {}


# ── higher, lower and equal rate ────────────────────────────────────────────────

@pytest.mark.parametrize("gross", [891500, 889900, PROVISIONAL])
def test_both_shares_move_to_the_final_rate_once_and_only_then_become_payable(importer, gross):  # noqa: F811
    sid = _creator()
    did, pid = _rzp_usd(sid)
    before, after = _shares(PROVISIONAL), _shares(gross)
    assert _net(did) == before and _payable(sid) == (0, before["creator"])
    assert _final(did) == "awaiting_evidence"
    _settled_line(importer, pid, gross, fee=25000, tax=4500)  # fees and tax are never FX
    assert _settle(did) in ("settled", "settled_zero")
    assert _net(did) == before and _payable(sid) == (0, before["creator"])  # the record alone pays nothing

    assert _final(did) == "final"
    assert _net(did) == after and _payable(sid) == (after["creator"], 0)
    change = {k: after[k] - before[k] for k in after}
    assert _final_entries(did) == {k: v for k, v in change.items() if v}
    assert _marker(did) == (gross, 0, change["gross"], change["creator"], change["platform"], 0)
    assert _final(did) == "already_final" and _net(did) == after
    assert _record(did)[3:8:2] == (PROVISIONAL, gross, gross - PROVISIONAL)  # both rates stay readable side by side
    _assert_clean(did)


def test_the_shadow_comparison_reads_the_final_figures_with_the_final_rate(importer):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, 891500)

    def read() -> tuple:
        with fixture_db() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            (row,) = [r for r in cur.execute(shadow.V2_ROWS).fetchall() if r["donation"] == did]
        assert shadow._convert(GROSS, row["rate"]) == row["gross_inr"]
        return row["final"], row["rate"], row["rate_id"] is None, row["gross_inr"], row["creator_inr"]

    assert read()[0] is False and read()[3] == PROVISIONAL
    assert _final(did) == "final"
    assert read() == (True, Decimal("89.15"), True, 891500, _shares(891500)["creator"])
    # the whole report, read as hyperchat_readonly: V1's static rate against the final one, explained and complete
    with fixture_db() as conn:
        slug = conn.execute("SELECT s.streamer_slug FROM public.streamers s JOIN public.donations d ON d.streamer_id "
                            "= s.id WHERE d.id = %s", (did,)).fetchone()[0]
    v1 = _v1({slug: [pid]})
    v1["transactions"][0].update(currency="USD", amount_inr="8907.40", net_amount_inr="7927.59")
    v1["currency_rates"] = [{"currency": "USD", "rate": "89.074"}]
    report = _run(v1)
    (row,) = [d for p in report["periods"] if p["creator"] == slug for d in p["donations"]]
    assert row["class"] == "explained_difference" and row["fx"]["v2_basis"] == "evidenced settlement rate (0122)"
    assert row["fx"]["delta_inr"] == {"gross_inr": 760, "creator_inr": _shares(891500)["creator"] - 792759}
    assert not [p for p in report["v2_ledger"]["postings"] if p["creator"] == slug]
    assert not [b for b in report["blocked"] if b["creator"] == slug]
    (payable,) = [p for p in report["payable"] if p["creator"] == slug]
    assert (payable["class"], payable["reasons"], payable["differs"]) == ("explained_difference", [], [])


@pytest.mark.parametrize("lost", ["shares", "record_too"])
def test_a_restore_that_lost_the_final_shares_writes_the_same_ones_again(importer, lost):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    _refund(did, pid, 3333, [], "USD")
    assert _post(did) == "reversed"
    _settled_line(importer, pid, 889900)
    assert _final(did) == "final"
    marker, entries, net, record = _marker(did), _final_entries(did), _net(did), _record(did)[3:8]
    kinds = ["fx_final_share"] + (["fx_settlement_adjustment"] if lost == "record_too" else [])
    _forget("donation_id = %s", "ledger_fx_share_settlements", did)
    _forget("donation_id = %s AND entry_kind = ANY(%s)", "ledger_entries", did, kinds)
    if lost == "record_too":
        _forget("donation_id = %s", "ledger_fx_settlements", did)
    assert _net(did) == _shares(_left(PROVISIONAL, 3333))
    assert _final(did) == "final"
    assert (_marker(did), _final_entries(did), _net(did), _record(did)[3:8]) == (marker, entries, net, record)
    _assert_clean(did)


def test_a_zero_fee_creator_gets_the_whole_difference(importer):  # noqa: F811
    sid = _creator()
    _set_rate(sid, 0)
    did, pid = _rzp_usd(sid)
    assert _net(did)["platform"] == 0
    _settled_line(importer, pid, 891500)
    assert _final(did) == "final"
    assert _final_entries(did) == {"gross": 760, "creator": 760} and _net(did) == _shares(891500, 0)
    _assert_clean(did)


# ── refunds before and after ────────────────────────────────────────────────────

@pytest.mark.parametrize("gross", [891500, 889900])
@pytest.mark.parametrize("before, after", [((), (3333, 10000)), ((5000,), (10000,)), ((3333,), (3334, 6667, 10000)),
                                           ((10000,), ())])
def test_a_refund_before_and_after_the_final_rate_always_leaves_the_rule_on_what_remains(importer, gross, before, after):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    refs: list = []
    for total in before:
        _refund(did, pid, total, refs, "USD")
        assert _post(did) == "reversed" and _net(did) == _shares(_left(PROVISIONAL, total))
    _settled_line(importer, pid, gross)
    assert _final(did) == "final"
    assert _net(did) == _shares(_left(gross, before[-1] if before else 0))
    assert _marker(did)[:2] == (gross, before[-1] if before else 0)
    _assert_clean(did)
    for total in after:
        _refund(did, pid, total, refs, "USD")
        assert _post(did) == "reversed" and _net(did) == _shares(_left(gross, total))
        assert _post(did) == "unchanged"
        _assert_clean(did)
    assert set(_net(did).values()) == {0}  # a full refund leaves nothing with anyone
    assert _final(did) == "already_final"


def test_a_refund_the_ledger_has_not_posted_or_a_hold_makes_it_wait(importer):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, 891500)
    _refund(did, pid, 5000, [], "USD")
    assert _final(did) == "reversal_pending" and _marker(did) is None and _final_entries(did) == {}
    assert _record(did) is not None  # the evidenced rate itself is recorded
    assert _post(did) == "reversed"
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        conn.execute("UPDATE public.donation_reversals SET hold = 'H-CONFLICT' WHERE donation_id = %s", (did,))
        assert conn.execute(FINAL, (did,)).fetchone()[0] == "held"
    assert _final(did) == "final" and _net(did) == _shares(_left(891500, 5000))


def test_two_runs_at_once_move_the_shares_once(importer):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, 891500)
    start, out = threading.Barrier(2), []

    def run():
        start.wait(timeout=10)
        out.append(_final(did))

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert sorted(out) == ["already_final", "final"] and _net(did) == _shares(891500)


def test_the_walker_follows_the_records_and_a_waiting_donation_holds_back_nobody(importer):  # noqa: F811
    sid = _creator()
    (waits, p1), (first, p2), (second, p3) = _rzp_usd(sid), _rzp_usd(sid), _rzp_usd(sid)
    for pid in (p1, p2, p3):
        _settled_line(importer, pid, 891500)
    with fixture_db() as conn:
        assert conn.execute(WALK, (1000,)).fetchone()[0] == {}  # no record yet: 0098's walker comes first
        for did in (waits, first, second):  # as 0098 wrote them before 0122
            assert conn.execute("SELECT public.ledger_fx_settle(%s)", (did,)).fetchone()[0] == "settled"
        _refund(waits, p1, 5000, [], "USD")
        assert conn.execute(WALK, (1,)).fetchone()[0] == {"reversal_pending": 1, "final": 1}
        assert conn.execute(WALK, (1000,)).fetchone()[0] == {"reversal_pending": 1, "final": 1}
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            conn.execute(WALK, (0,))
    assert _marker(waits) is None and _marker(first) and _marker(second)


# ── agency commission (Q-134) ────────────────────────────────────────────────────

@pytest.mark.parametrize("gross", [891500, 889900])
def test_commission_follows_the_final_share_and_a_later_refund_is_still_mirrored(importer, portal, gross):  # noqa: F811
    aff, sid = affiliation(portal, "fxshare-" + secrets.token_hex(3))
    seed_rate(aff, 1100, datetime.now(UTC) - timedelta(days=1))  # equal to the fee: the cap binds
    did, pid = _rzp_usd(sid)
    late, late_pid = _rzp_usd(sid)  # accrued only after its final rate
    assert accrue(did) == "on_hold"
    refs: list = []
    _refund(did, pid, 2500, refs, "USD")
    assert (_post(did), accrue(did)) == ("reversed", "reversed")
    with fixture_db() as conn:  # a settlement record's id above every refund event's: it must never look like a refund
        conn.execute("SELECT setval(pg_get_serial_sequence('public.ledger_fx_settlements', 'id'), 1000000000 + "
                     "nextval(pg_get_serial_sequence('public.ledger_fx_settlements', 'id')) % 1000000000)")

    def commission(reversed_minor: int) -> int:
        left = _left(gross, reversed_minor)
        return min(check.tds_share(left, 1100), _shares(left)["platform"])

    for d, p in ((did, pid), (late, late_pid)):
        _settled_line(importer, p, gross)
        assert _final(d) == "final"
    assert _net(did)["commission"] == commission(2500) and accrue(did) == "unchanged"
    assert "commission" not in _net(late) and accrue(late) == "on_hold" and _net(late)["commission"] == commission(0)
    _refund(did, pid, 6000, refs, "USD")
    assert (_post(did), accrue(did)) == ("reversed", "reversed") and _net(did)["commission"] == commission(6000)
    with fixture_db() as conn:
        margins = conn.execute("SELECT gross_inr_paise, platform_inr_paise, commission_inr_paise FROM "
                               "public.agency_commission_margins(NULL) WHERE affiliation_id = %s", (aff,)).fetchone()
    assert margins == (_left(gross, 6000) + gross, _shares(_left(gross, 6000))["platform"] + _shares(gross)["platform"],
                       commission(6000) + commission(0))
    _refund(did, pid, 10000, refs, "USD")
    assert (_post(did), accrue(did)) == ("reversed", "reversed") and set(_net(did).values()) == {0}
    for d in (did, late):
        _assert_clean(d)


@pytest.mark.parametrize("ceiling, rate, expected_bp", [(500, 900, 500), (1100, 300, 300)])
def test_commission_is_capped_by_the_recorded_ceiling_and_keeps_the_donations_own_rate(importer, portal, ceiling, rate, expected_bp):  # noqa: F811,E501
    aff, sid = affiliation(portal, "fxceil-" + secrets.token_hex(3))
    seed_rate(aff, rate, datetime.now(UTC) - timedelta(days=1))
    (did, pid), (late, late_pid) = _rzp_usd(sid), _rzp_usd(sid)
    assert accrue(did) == "on_hold" and _net(did)["commission"] == check.tds_share(PROVISIONAL, rate)
    with fixture_db() as conn:
        conn.execute("UPDATE public.agency_commission_policy SET ceiling_bp = NULL")
    try:
        for p in (pid, late_pid):
            _settled_line(importer, p, 891500)
        assert _final(did) == "no_ceiling" and _marker(did) is None  # fail closed: still withheld, nothing moved
        assert _net(did)["creator"] == _shares(PROVISIONAL)["creator"]
        assert _final(late) == "final" and accrue(late) == "no_ceiling" and "commission" not in _net(late)
        with fixture_db() as conn:
            conn.execute("UPDATE public.agency_commission_policy SET ceiling_bp = %s", (ceiling,))
        assert _final(did) == "final" and accrue(late) == "on_hold"
        for d in (did, late):
            assert _net(d)["commission"] == check.tds_share(891500, expected_bp)
            with fixture_db() as conn:  # the adjustment makes nothing payable: funds control (0105) decides that
                assert conn.execute("SELECT public.agency_commission_eligibility_post(%s)", (d,)).fetchone()[0] == "disabled"
                assert not conn.execute("SELECT 1 FROM public.agency_commission_eligibility WHERE donation_id = %s",
                                        (d,)).fetchall()
        with fixture_db() as conn:  # a later policy change does not reach a donation already final
            conn.execute("UPDATE public.agency_commission_policy SET ceiling_bp = 1100")
        refs: list = []
        _refund(did, pid, 5000, refs, "USD")
        assert (_post(did), accrue(did)) == ("reversed", "reversed")
        assert _net(did)["commission"] == check.tds_share(_left(891500, 5000), expected_bp)
        for d in (did, late):
            _assert_clean(d)
    finally:
        with fixture_db() as conn:
            conn.execute("UPDATE public.agency_commission_policy SET ceiling_bp = 1100")


def test_a_zero_fee_creator_generates_no_commission_before_or_after_the_final_rate(importer, portal):  # noqa: F811
    aff, sid = affiliation(portal, "fxzero-" + secrets.token_hex(3))
    seed_rate(aff, 300, datetime.now(UTC) - timedelta(days=1))
    _set_rate(sid, 0)
    did, pid = _rzp_usd(sid)
    assert accrue(did) == "zero_fee"
    _settled_line(importer, pid, 891500)
    assert _final(did) == "final" and accrue(did) == "zero_fee" and "commission" not in _net(did)


# ── payouts ─────────────────────────────────────────────────────────────────────

def test_only_the_unsettled_donation_is_withheld_and_a_later_difference_goes_to_the_next_payout(importer):  # noqa: F811
    sid, _ = _payout_creator()
    _earn(sid, 100)  # 100.00 INR: 89.00
    did, pid = _rzp_usd(sid)
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    _, batch = _close(as_of)
    assert _lines(batch)[sid] == (8900, None, "4321")  # paid for the INR donation, not excluded for the foreign one
    assert _payout_alerts(sid) == []  # waiting for a settlement is routine: 0075's critical alert is for PAY-15 holds
    _settled_line(importer, pid, 889900)
    assert _final(did) == "final"
    later = _now()
    _, instruction = _build(sid, later)
    with fixture_db() as conn:
        assert conn.execute("SELECT amount_inr_paise FROM public.ledger_payout_instructions WHERE id = %s",
                            (instruction,)).fetchone()[0] == _shares(889900)["creator"]


def _blocks(sid: str) -> list[tuple]:
    with fixture_db() as conn:
        return conn.execute("SELECT scope, donation_id::text, reason, detail FROM "
                            "public.payout_blocks_in_force(%s, now()) ORDER BY 1, 2, 3", (sid,)).fetchall()


def _stage_block(batch: int) -> str | None:
    """What approval, manifest, export and re-delivery all ask (0097)."""
    with fixture_db() as conn:
        return conn.execute("SELECT public.ledger_payout_batch_payment_block(%s)", (batch,)).fetchone()[0]


@pytest.mark.parametrize("change", ["conflict", "duplicate", "withdrawn"])
def test_changed_evidence_holds_the_whole_account_at_once_with_no_walker_and_releases_it(importer, change):  # noqa: F811
    """Q-135: no job has to notice it first. The close, and every stage of a batch closed before, read it live."""
    sid, _ = _payout_creator()
    _earn(sid, 100)
    did, pid = _rzp_usd(sid)
    _settled_line(importer, pid, 891500)
    assert _final(did) == "final" and _blocks(sid) == []
    final = _shares(891500)["creator"]
    before = _now()
    assert _build(sid, before)[0] == "instructed"
    _, batch = _close(before)
    assert _lines(batch)[sid][:2] == (8900 + final, None) and _stage_block(batch) is None

    if change != "withdrawn":
        _settled_line(importer, pid, 891000 if change == "conflict" else 891500)
    else:
        _rematch(did, "pending")
    assert _blocks(sid) == [("creator", did, "fx_unreconciled", f"settlement evidence {change}")]
    assert _stage_block(batch) == "payout_block"
    assert _final(did) == {"conflict": "refused_conflict", "duplicate": "refused_duplicate_evidence",
                           "withdrawn": "evidence_withdrawn"}[change]
    assert _net(did) == _shares(891500)  # nothing is overwritten
    _earn(sid, 200)
    after = _now()
    assert _build(sid, after)[0] == "instructed"
    _, held = _close(after)
    assert _lines(held)[sid][1] == "fx_unreconciled" and _voided(sid) == 1  # the other money waits too, and stays owed
    if change == "withdrawn":  # the same evidence settles again: only then is the account released
        _rematch(did, "settled")
        assert _blocks(sid) == [] and _stage_block(batch) is None and _final(did) == "already_final"


def test_two_settled_lines_that_disagree_before_any_record_hold_the_account(importer):  # noqa: F811
    sid = _creator()
    did, pid = _rzp_usd(sid)
    _settled_line(importer, pid, 891500)
    _settled_line(importer, pid, 891000)
    assert _blocks(sid) == [("creator", did, "fx_unreconciled", "settlement evidence conflict")]
    assert _final(did) == "refused_evidence_conflict" and _marker(did) is None


def test_no_share_becomes_final_on_evidence_that_was_withdrawn(importer):  # noqa: F811
    sid = _creator()
    did, pid = _rzp_usd(sid)
    _settled_line(importer, pid, 891500)
    assert _settle(did) == "settled"
    _rematch(did, "pending")
    assert _final(did) == "evidence_withdrawn" and _marker(did) is None and _net(did) == _shares(PROVISIONAL)
    assert _blocks(sid)[0][2] == "fx_unreconciled"
    _rematch(did, "settled")
    assert _final(did) == "final" and _blocks(sid) == []


@pytest.mark.parametrize("final", [False, True])
def test_booked_shares_that_are_not_the_approved_split_hold_the_account(importer, final):  # noqa: F811
    """A tampered or half-posted ledger row: the amount cannot be isolated, so the account is held."""
    sid = _creator()
    did, pid = _rzp_usd(sid)
    if final:
        _settled_line(importer, pid, 891500)
        assert _final(did) == "final"
    assert _blocks(sid) == []
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        conn.execute("ALTER TABLE public.ledger_entries DISABLE TRIGGER USER")
        conn.execute("UPDATE public.ledger_entries SET amount_inr_paise = amount_inr_paise + 1 WHERE donation_id = %s "
                     "AND entry_kind = 'creator_entitlement'", (did,))
        rows = conn.execute("SELECT scope, reason, detail FROM public.payout_blocks_in_force(%s, now())",
                            (sid,)).fetchall()
    assert rows == [("creator", "fx_unreconciled", "the booked shares are not the approved split of what is left")]


def test_one_creator_with_settled_unsettled_and_disputed_donations(importer):  # noqa: F811
    """Mixed: only the unsettled one is withheld and the rest is payable; a dispute still holds the whole account, and
    finalising a donation never releases it."""
    sid, _ = _payout_creator()
    _earn(sid, 100)
    (done, p1), (waits, p2) = _rzp_usd(sid), _rzp_usd(sid)
    _settled_line(importer, p1, 891500)
    assert _final(done) == "final"
    final = _shares(891500)["creator"]
    assert _payable(sid) == (8900 + final, _shares(PROVISIONAL)["creator"]) and _blocks(sid) == []
    disputed, pid = _paid(sid, 50)
    with fixture_db() as conn:
        _dispute(conn, disputed, pid)
    before = {b[2] for b in _blocks(sid)}
    assert "chargeback_open" in before
    _settled_line(importer, p2, 889900)
    assert _final(waits) == "final"  # the donation itself is released ...
    assert {b[2] for b in _blocks(sid)} == before  # ... the account is not
    as_of = _now()
    _build(sid, as_of)
    _, batch = _close(as_of)
    assert _lines(batch).get(sid, (None, "payout_block"))[1] == "payout_block"


def test_the_account_hold_stays_while_another_donation_of_the_creator_is_released(importer):  # noqa: F811
    """Q-135: one donation in conflict holds the account; a second one becoming final leaves the withheld amount and
    releases nothing else, at the block, at the close and in the summary of what is withheld."""
    sid, _ = _payout_creator()
    _earn(sid, 100)
    (bad, p1), (good, p2) = _rzp_usd(sid), _rzp_usd(sid)
    _settled_line(importer, p1, 891500)
    _settled_line(importer, p1, 891000)
    held = [("creator", bad, "fx_unreconciled", "settlement evidence conflict")]
    one = _shares(PROVISIONAL)["creator"]
    assert _payable(sid) == (8900, 2 * one) and _blocks(sid) == held
    _settled_line(importer, p2, 889900)
    assert _final(good) == "final"
    assert _payable(sid) == (8900 + _shares(889900)["creator"], one)  # that one amount is released ...
    assert _blocks(sid) == held  # ... and the account is not
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    _, batch = _close(as_of)
    assert _lines(batch)[sid][1] == "fx_unreconciled" and _voided(sid) == 1  # nothing of it is paid


def test_the_same_settlement_event_repeated_and_in_parallel_moves_the_shares_once(importer):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    rows = [_line(_ref("pay_"), pid, 891500, fee=2000, tax=360, settlement=_ref("setl_TEST"), on_hold=False)]
    for receipt in (True, False):  # one settlement, read twice
        _synced(rows, receipt=receipt)
    start, out = threading.Barrier(4), []

    def run():
        start.wait(timeout=10)
        out.append(_final(did))

    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert sorted(out) == ["already_final"] * 3 + ["final"]
    assert _synced(rows, receipt=False)["result"] == "already_applied"
    assert _final(did) == "already_final" and _net(did) == _shares(891500)
    assert _final_entries(did)["gross"] == 760
    _assert_clean(did)


@pytest.mark.parametrize("second", [891000, 891500], ids=["other_amount", "same_amount"])
@pytest.mark.parametrize("stage", ["approve", "manifest", "export", "redeliver"])
def test_every_payout_stage_refuses_while_a_foreign_donation_is_not_reconciled(importer, api, policy, stage, second):  # noqa: F811
    step, sid, _ = _staged(api, policy, stage, f"fxshare-{stage}")
    did, pid = _rzp_usd(sid)
    _settled_line(importer, pid, 891500)
    _settled_line(importer, pid, second)  # a second settlement of the same donation
    r = step()
    assert r.status_code == 409 and r.json()["code"] == "payout_block", r.text


# ── what a refund really cost (Q-133) ───────────────────────────────────────────

def _refund_line(importer, ref: str, pid: str, inr: int, *, settled=True) -> None:  # noqa: F811
    """In a settlement that still pays out: a payment of somebody else covers it, so there is a bank receipt."""
    setl = _ref("setl_TEST")
    result = _synced([_line(ref, pid, -inr, kind="refund", settlement=setl, settled=settled, on_hold=False),
                      _line(_ref("pay_"), "pay_TESTledg" + secrets.token_hex(5), 5000000, settlement=setl, on_hold=False)])
    assert result["result"] == "applied", result


def _refunded(did: str) -> str:
    with fixture_db() as conn:
        return conn.execute(REFUND, (did,)).fetchone()[0]


def _refund_rows(did: str) -> tuple[list, list]:
    """(records, entries) of the refund rate difference."""
    with fixture_db() as conn:
        records = conn.execute("SELECT refunded_minor, reversed_inr_paise, refund_inr_paise, difference_paise, "
                               "change_paise FROM public.ledger_fx_refund_settlements WHERE donation_id = %s "
                               "ORDER BY id", (did,)).fetchall()
        entries = conn.execute("SELECT amount_minor, amount_inr_paise, component FROM public.ledger_entries WHERE "
                               "donation_id = %s AND entry_kind = 'fx_refund_difference' ORDER BY id", (did,)).fetchall()
    return records, entries


@pytest.mark.parametrize("cost", [900000, 891500, 880000])
def test_a_full_refund_at_another_rate_is_hyperchats_own_difference(importer, cost):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, 891500)
    assert _refunded(did) == "not_final"
    assert _final(did) == "final" and _refunded(did) == "no_refund"
    refs: list = []
    _refund(did, pid, 10000, refs, "USD")
    assert _refunded(did) == "reversal_pending" and _post(did) == "reversed"
    zero = _net(did)
    assert _refunded(did) == "missing_evidence" and _refund_rows(did) == ([], [])  # missing, never zero
    _refund_line(importer, refs[0][0], pid, cost, settled=False)
    assert _refunded(did) == "missing_evidence"  # a line the provider has not settled is not evidence
    _refund_line(importer, refs[0][0], pid, cost)
    difference = 891500 - cost  # negative: the refund cost more than the donation brought
    assert _refunded(did) == "refund_recorded" and _refunded(did) == "already_recorded"
    record = (10000, 891500, cost, difference, difference)
    assert _refund_rows(did) == ([record], [(0, difference, "fx")] if difference else [])
    assert _net(did) == zero and set(zero.values()) == {0}  # creator, platform and gross never see it
    _assert_clean(did)


def test_partial_refunds_before_and_after_the_final_rate_add_up_to_one_difference(importer):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    refs: list = []
    _refund(did, pid, 3333, refs, "USD")
    assert _post(did) == "reversed"
    _settled_line(importer, pid, 891500)
    assert _final(did) == "final"
    _refund_line(importer, refs[0][0], pid, 300000)
    assert _refunded(did) == "refund_recorded"
    first = 891500 * 3333 // GROSS
    _refund(did, pid, 6000, refs, "USD")
    assert _post(did) == "reversed" and _refunded(did) == "missing_evidence"  # one of the two has no line yet
    assert len(_refund_rows(did)[0]) == 1
    _refund_line(importer, refs[1][0], pid, 230000)
    assert _refunded(did) == "refund_recorded"
    both = 891500 * 6000 // GROSS
    assert _refund_rows(did) == (
        [(3333, first, 300000, first - 300000, first - 300000),
         (6000, both, 530000, both - 530000, both - 530000 - (first - 300000))],
        [(0, first - 300000, "fx"), (0, both - 530000 - (first - 300000), "fx")])
    assert _net(did) == _shares(_left(891500, 6000))
    _assert_clean(did)


def test_a_refund_settled_twice_is_refused_and_alerted_once(importer):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, 891500)
    assert _final(did) == "final"
    refs: list = []
    _refund(did, pid, 5000, refs, "USD")
    assert _post(did) == "reversed"
    for cost in (445000, 446000):
        _refund_line(importer, refs[0][0], pid, cost)
    assert _refunded(did) == "refused_refund_evidence" and _refunded(did) == "refused_refund_evidence"
    assert _refund_rows(did) == ([], []) and _alerts(did) == ["refused_refund_evidence"]


@pytest.mark.parametrize("shown", ["processed", "failed"])
def test_a_refund_with_contradictory_evidence_records_nothing(importer, shown):  # noqa: F811
    """A stand-in for 0132's held reference, always rolled back: today a processed Razorpay refund contradicts nothing.
    Whatever status the view shows for it, what was refunded is unknown."""
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, 891500)
    assert _final(did) == "final"
    refs: list = []
    for total in (3000, 5000):
        _refund(did, pid, total, refs, "USD")
        assert _post(did) == "reversed"
    for (ref, _), cost in zip(refs, (267000, 178000), strict=True):
        _refund_line(importer, ref, pid, cost)
    with fixture_db() as conn:
        old = conn.execute("SELECT pg_get_viewdef('public.payment_integrity_current'::regclass)").fetchone()[0].rstrip(" ;")
        columns = [c for c, in conn.execute("SELECT attname FROM pg_attribute WHERE attnum > 0 AND attrelid = "
                                            "'public.payment_integrity_current'::regclass ORDER BY attnum")]
        this = f"q.provider_ref = '{refs[0][0]}'"
        new = {"conflicting": f"(q.conflicting OR {this})", "status": f"CASE WHEN {this} THEN '{shown}' ELSE q.status END"}
        with conn.transaction():
            conn.execute("CREATE OR REPLACE VIEW public.payment_integrity_current AS SELECT "
                         + ", ".join(f"{new.get(c, 'q.' + c)} AS {c}" for c in columns) + f" FROM ({old}) q")
            out = conn.execute(REFUND, (did,)).fetchone()[0]
            count = conn.execute("SELECT count(*) FROM public.ledger_fx_refund_settlements WHERE donation_id = %s",
                                 (did,)).fetchone()[0]
            raise psycopg.Rollback
    assert (out, count) == ("missing_evidence", 0)
    assert _refunded(did) == "refund_recorded"  # the same evidence without the contradiction


@pytest.mark.parametrize("lost", ["entry", "record"])
@pytest.mark.parametrize("gross", [891500, 889900])
def test_l7_a_settlement_record_and_its_entry_stand_only_together(importer, gross, lost):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, gross)
    assert _settle(did) == "settled"
    _assert_clean(did)
    if lost == "entry":
        _forget("donation_id = %s AND entry_kind = 'fx_settlement_adjustment'", "ledger_entries", did)
    else:
        _forget("donation_id = %s", "ledger_fx_settlements", did)
    assert did in _check()["invariants"]["L7"]["donations"]


def test_l7_a_settlement_without_a_difference_needs_no_entry(importer):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, PROVISIONAL)
    assert _settle(did) == "settled_zero"
    _assert_clean(did)


@pytest.mark.parametrize("change", ["amount_minor = amount_minor + 1, actual_rate = round(settled_inr_paise::numeric / "
                                    "(amount_minor + 1), 8)",
                                    "provisional_inr_paise = provisional_inr_paise + 1, difference_paise = "
                                    "difference_paise - 1", "gross_entry_id = -1"])
def test_l7_a_settlement_record_states_its_own_recognition(importer, change):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, 891500)
    assert _settle(did) == "settled"
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        assert did not in [r[0] for r in conn.execute(check.FX_ORPHANS).fetchall()]
        conn.execute("ALTER TABLE public.ledger_fx_settlements DISABLE TRIGGER ledger_fx_settlements_append_only")
        conn.execute(f"UPDATE public.ledger_fx_settlements SET {change} WHERE donation_id = %s", (did,))
        assert [r[0] for r in conn.execute(check.FX_ORPHANS).fetchall()].count(did) == 1


def test_an_fx_entry_does_not_hide_that_a_refund_is_not_posted_yet():
    """The entry names its record, whose id is no accounting event: with the highest id the answer is still `behind`."""
    did, pid = _rzp_usd(_creator())
    _refund(did, pid, 5000, [], "USD")

    def answer(conn) -> tuple:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            (row,) = [r for r in cur.execute(check.LEDGER_ROWS).fetchall() if str(r["donation_id"]) == did]
        (state,) = shadow.posting_states([], [row], {})
        return check._l3(row), state["state"], row["pay15_event"]

    with fixture_db() as conn, conn.transaction(force_rollback=True):
        before = answer(conn)
        assert before[:2] == ("behind", "reversal_behind") and before[2] < 10 ** 12
        conn.execute(_fx_entry(did, version=10 ** 12))
        assert answer(conn) == before


def test_the_checker_names_a_refund_whose_real_cost_is_missing(importer):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, 891500)
    assert _final(did) == "final"
    refs: list = []
    _refund(did, pid, 5000, refs, "USD")
    assert _post(did) == "reversed"
    assert did in _check()["refund_cost_missing"]["donations"]
    _refund_line(importer, refs[0][0], pid, 445000)
    assert _refunded(did) == "refund_recorded" and did not in _check()["refund_cost_missing"]["donations"]


# ── activation ──────────────────────────────────────────────────────────────────

def test_the_poster_role_moves_nothing_until_the_owner_switches_it_on(importer):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    refs: list = []
    _refund(did, pid, 5000, refs, "USD")
    assert _post(did) == "reversed"
    _settled_line(importer, pid, 891500)
    _refund_line(importer, refs[0][0], pid, 445000)

    def run() -> dict:
        with db("hyperchat_ledger_poster") as conn:
            return conn.execute(GATED, (1000,)).fetchone()[0]

    assert run() == {"disabled": 0} and _record(did) is None and _marker(did) is None
    for args in ((None, 500, "a", "b", "c" * 10), (True, None, "a", "b", "c" * 10), (True, 0, "a", "b", "c" * 10),
                 (True, 500, " ", "b", "c" * 10), (True, 500, "a", "", "c" * 10), (True, 500, "a", "b", "x")):
        with fixture_db() as conn, pytest.raises(psycopg.errors.DataError if args[0] is None
                                                 else psycopg.errors.CheckViolation):
            conn.execute("SELECT public.ledger_set_fx_shares(%s, %s, %s, %s, %s)", args)
    with fixture_db() as conn:
        assert conn.execute(SWITCH, (True, 500)).fetchone()[0] is True
    out = run()
    assert out["rates"]["settled"] >= 1 and out["shares"]["final"] >= 1 and out["shares"]["refund_recorded"] >= 1
    assert _net(did) == _shares(_left(891500, 5000)) and len(_refund_rows(did)[0]) == 1
    with fixture_db() as conn:
        conn.execute(SWITCH, (False, None))
    assert run() == {"disabled": 0}


def test_a_stripe_donation_waits_for_its_record_and_its_poster_carries_the_same_final_reversal():
    sid = _creator()
    did = _stripe_paid(sid, rate_id=_rate("89.074"))
    assert _spost(did) == "recognized" and _final(did) == "awaiting_settlement_record"
    paid, _ = _payable(sid)
    assert paid == 0
    with fixture_db() as conn:  # 0124 brings Stripe's evidence; until then the shared text is the proof
        bodies = [conn.execute("SELECT prosrc FROM pg_proc WHERE proname = %s", (n,)).fetchone()[0]
                  for n in ("ledger_post_donation", "ledger_post_stripe_donation")]
    blocks = [re.search(r"SELECT f\.final_gross_inr_paise.*?END IF;", b, re.S).group(0) for b in bodies]
    assert blocks[0] == blocks[1]


# ── Q-115: an INR donation paid through Stripe ───────────────────────────────────

def _stripe_payable(conn) -> None:
    """TEST-ONLY, rolled back: Stripe is not payable today (0075's rule), which would hide the withholding."""
    conn.execute("INSERT INTO public.ledger_payout_rules (provider, payable, requires_funds_control, holdback_days, "
                 "reserve_bp, reserve_days, effective_from, reason) VALUES ('stripe', true, false, 0, 0, 0, clock_timestamp(), 'test: Stripe payable')")


FIGURES_NOW = "SELECT o_eligible_net, o_held FROM public.ledger_payout_figures(%s, clock_timestamp())"


def test_an_inr_donation_through_stripe_waits_for_settlement_evidence_as_a_foreign_one_does():
    """No evidence: it alone is withheld and listed as unsettled; the creator's Razorpay money is paid as before."""
    sid = _creator()
    own, _ = _paid(sid)
    assert _post(own) == "recognized"
    did = _stripe_paid(sid, "100", "INR")
    assert _spost(did) == "recognized"
    booked = _net(did)
    assert _final(did) == _settle(did) == "awaiting_settlement_record"
    assert _final(own) == "out_of_scope"  # an INR donation through Razorpay is not converted
    assert _net(did) == booked and _marker(did) is None and _record(did) is None
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        assert conn.execute("SELECT o_donation_id::text FROM public.ledger_fx_unsettled(%s, now())",
                            (sid,)).fetchall() == [(did,)]
        assert conn.execute("SELECT count(*) FROM public.ledger_fx_account_holds(%s)", (sid,)).fetchone()[0] == 0
        _stripe_payable(conn)
        assert conn.execute(FIGURES_NOW, (sid,)).fetchone() == (8900, 8900)
    with fixture_db() as conn, pytest.raises(psycopg.errors.CheckViolation):  # and nothing can record a rate yet
        conn.execute("INSERT INTO public.ledger_fx_settlements (donation_id, streamer_id, provider, currency, "
                     "amount_minor, provisional_inr_paise, provisional_rate, settled_inr_paise, actual_rate, "
                     "difference_paise, gross_entry_id, evidence_kind, evidence_line_id, evidence_match_id, evidence_ref) "
                     "SELECT donation_id, streamer_id, 'stripe', 'INR', 10000, 10000, 1, 9710, 0.971, -290, id, "
                     "'razorpay_settlement_line', 1, 1, 'x' FROM public.ledger_entries WHERE donation_id = %s AND "
                     "entry_kind = 'gross_recognized'", (did,))


@pytest.mark.parametrize("settled", [9710, 10340, 10000])  # INR 100.00 -> foreign currency -> INR 97.10, 103.40, 100.00
def test_the_shares_of_an_inr_donation_through_stripe_follow_what_arrived(importer, settled):  # noqa: F811
    """STAND-IN evidence, always rolled back: no real Stripe evidence exists yet (P-14). An imported line plays its part,
    0098's two CHECKs are off and its rate step is stubbed; everything after the rate is the real code."""
    sid = _creator()
    did = _stripe_paid(sid, "100", "INR")
    assert _spost(did) == "recognized"
    _settled_line(importer, "pay_" + secrets.token_hex(7), settled, fee=300, tax=54)  # a cost, never deducted from a share
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        def one(sql, *params):
            return conn.execute(sql, params).fetchone()

        def net() -> dict:
            return dict(conn.execute(
                "SELECT component, sum(CASE WHEN entry_kind = 'component_reversal' THEN -amount_inr_paise ELSE "
                "amount_inr_paise END)::bigint FROM public.ledger_entries WHERE donation_id = %s AND component <> 'fx' "
                "GROUP BY component", (did,)).fetchall())

        line = one("SELECT max(id) FROM public.ledger_settlement_lines WHERE gross_minor = %s", settled)[0]
        entry = one("SELECT id FROM public.ledger_entries WHERE donation_id = %s AND entry_kind = 'gross_recognized'", did)[0]
        match = one("INSERT INTO public.ledger_settlement_matches (line_id, donation_id, ledger_entry_id, class) VALUES "
                    "(%s, %s, %s, 'fx_difference') RETURNING id", line, did, entry)[0]
        for name, in conn.execute("SELECT conname FROM pg_constraint WHERE conrelid = 'public.ledger_fx_settlements'"
                                  "::regclass AND contype = 'c' AND pg_get_constraintdef(oid) ~ 'INR|razorpay''::text[)]'").fetchall():
            conn.execute(f"ALTER TABLE public.ledger_fx_settlements DROP CONSTRAINT {name}")
        conn.execute("INSERT INTO public.ledger_fx_settlements (donation_id, streamer_id, provider, currency, amount_minor, "
                     "provisional_inr_paise, provisional_rate, settled_inr_paise, actual_rate, difference_paise, "
                     "gross_entry_id, evidence_kind, evidence_line_id, evidence_match_id, evidence_ref) VALUES (%s, %s, "
                     "'stripe', 'INR', 10000, 10000, 1, %s, %s, %s, %s, 'razorpay_settlement_line', %s, %s, 'stand-in')",
                     (did, sid, settled, Decimal(settled) / GROSS, settled - GROSS, entry, line, match))
        conn.execute("CREATE OR REPLACE FUNCTION public.ledger_fx_settle(p_donation uuid) RETURNS text LANGUAGE sql "
                     "SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$ SELECT 'already_settled'::text $$")
        _stripe_payable(conn)
        assert one(FIGURES_NOW, sid) == (0, 8900)  # the evidence alone pays nothing

        assert one(FINAL, did)[0] == "final"
        assert net() == _shares(settled)  # the approved fee on what arrived, no cost taken from it
        assert [one(FINAL, did)[0] for _ in range(3)] == ["already_final"] * 3 and net() == _shares(settled)
        assert one(FIGURES_NOW, sid) == (_shares(settled)["creator"], 0)

        for before, reversed_minor in ((0, 4000), (4000, GROSS)):  # a partial refund, then the rest: pro rata on what arrived, then zero
            conn.execute("INSERT INTO public.donation_credit_events (donation_id, streamer_id, donator_name_lower, cause, "
                         "payment_status, moderation_status, credited_before, credited_after, delta_inr, delta_count, "
                         "actor, reversed_before_paise, reversed_after_paise) VALUES (%s, %s, 'fan', 'evaluation', "
                         "'success', 'approved', 0, 0, 0, 0, 'stand-in', %s, %s)",
                         (did, sid, before, reversed_minor))  # PAY-15's figure, all the poster reads
            assert one("SELECT public.ledger_post_stripe_donation(%s)", did)[0] == "reversed"
            assert {k: v for k, v in net().items() if v} == {
                k: v for k, v in _shares(_left(settled, reversed_minor)).items() if v}
            assert one("SELECT count(*) FROM public.ledger_fx_account_holds(%s)", sid)[0] == 0
        # what the donor paid is untouched: the dashboard and the history read it from the donation
        assert one("SELECT amount, currency, amount_inr FROM public.donations WHERE id = %s", did) == (
            Decimal("100.00"), "INR", Decimal("100.00"))
    assert _marker(did) is None and _final(did) == "awaiting_settlement_record"  # nothing of it stayed


# ── least privilege ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("role", ROLES)
def test_no_runtime_role_settles_shares_or_writes_and_only_readonly_reads(role):
    with fixture_db() as conn:
        assert conn.execute("SELECT has_function_privilege(%s, 'public.ledger_fx_shares_pending_gated(integer)', "
                            "'EXECUTE')", (role,)).fetchone()[0] == (role == "hyperchat_ledger_poster")
        for f in ("ledger_fx_shares_settle(uuid)", "ledger_fx_shares_settle_pending(integer)",
                  "ledger_fx_refund_settle(uuid)", "ledger_fx_account_holds(uuid)", "ledger_fx_evidence_state(uuid)",
                  "ledger_set_fx_shares(boolean, integer, text, text, text)"):
            assert not conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, f)).fetchone()[0]
        for t in TABLES:
            assert conn.execute("SELECT has_table_privilege(%s, %s, 'SELECT'), has_table_privilege(%s, %s, "
                                "'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')",
                                (role, f"public.{t}") * 2).fetchone() == (role == "hyperchat_readonly" and t != "ledger_fx_shares_switch", False)


@pytest.mark.parametrize("table", TABLES)
def test_the_records_are_append_only_for_the_owner_too(importer, table):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, 891500)
    assert _final(did) == "final"
    refs: list = []
    _refund(did, pid, 5000, refs, "USD")
    assert _post(did) == "reversed"
    _refund_line(importer, refs[0][0], pid, 445000)
    assert _refunded(did) == "refund_recorded"
    with fixture_db() as conn:
        conn.execute(SWITCH, (False, None))  # one row in each table
    column = {"ledger_fx_shares_switch": "enabled"}.get(table, "donation_id")
    cascade = " CASCADE" if table == "ledger_fx_share_settlements" else ""
    for sql in (f"UPDATE public.{table} SET {column} = {column}", f"DELETE FROM public.{table}",
                f"TRUNCATE public.{table}{cascade}"):
        with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
            conn.execute(sql)
