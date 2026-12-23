"""0122 on PostgreSQL: the owner's calculation rules of 2026-12-23, at their boundaries, one donation of 100 USD booked at
8,907.40 INR. The other cases are in test_ledger_fx_evidence_db (rules 2, 3, 8), test_ledger_fx_receipt_verified_db (6)
and test_ledger_fx_shares_db (9 to 11). The limits are test values: the owner has recorded none."""

import psycopg
import pytest

from tests.integration import fixture_db, requires_db
from tests.payments.receipt_standin import test_only_receipts_count_as_verified  # noqa: F401 (the fixture)
from tests.payments.test_accounting_db import _paid
from tests.payments.test_ledger_db import ROLES, _check, _post, _refund, as_role
from tests.payments.test_ledger_fx_evidence_db import (INR, WHEN, _donation, _refund_of_half, _refund_settlement, _row,
                                                       _settled, _unsettled)
from tests.payments.test_ledger_fx_settlement_db import _alerts, _clean_fx, _record  # noqa: F401 (autouse fixture)
from tests.payments.test_ledger_fx_shares_db import (SWITCH, _blocks, _clean_shares, _final, _marker, _net,  # noqa: F401
                                                     _payable, _refund_rows, _refunded, _shares)
from tests.payments.test_ledger_settlement_db import _clean, _line, _receipt_call, _recon, _ref, _synced  # noqa: F401
from tests.payments.test_payout_batches_db import gate_open  # noqa: F401 (autouse fixture)
from tests.payments.test_payout_fence_db import _dispute

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active", "test_only_receipts_count_as_verified")]
NET = INR - 2360  # what the bank must have received for `_row`
HALF = INR // 2   # the principal of a refund of 50 USD, on the final gross


def _new_limit(bp: int) -> None:
    """A second recorded limit after the first one (5 %), as the owner would change it."""
    with fixture_db() as conn:
        conn.execute(SWITCH, (False, bp))


# ── rule 4: the same limit for what a refund cost, and three separate amounts ────

@pytest.mark.parametrize("cost, answer", [(467638, "refund_recorded"), (467639, "refused_rate_limit"),
                                          (423102, "refund_recorded"), (423101, "refused_rate_limit")])
def test_rule_4_the_refund_cost_at_the_limit_is_recorded_and_one_paisa_beyond_is_not(cost, answer):
    did, pid, refund = _refund_of_half()  # measured against 4,453.70, the refunded part at the booked rate: +/- 222.68
    shares = _net(did)
    _refund_settlement(_ref("setl_TEST"), refund, pid, cost)
    assert _refunded(did) == answer and _net(did) == shares  # HyperChat's difference alone, never a share
    recorded = answer == "refund_recorded"
    assert _refund_rows(did) == (([(5000, HALF, cost, HALF - cost, HALF - cost)], [(0, HALF - cost, "fx")])
                                 if recorded else ([], []))
    assert _alerts(did) == ([] if recorded else ["refused_rate_limit"])


def test_rule_4_principal_exchange_difference_and_provider_cost_are_three_amounts():
    did, pid, refund = _refund_of_half()
    ref = _ref("setl_TEST")
    _synced([_line(refund, pid, -445000, kind="refund", settlement=ref, fee=300, tax=54, on_hold=False, when=WHEN),
             _row(ref, "pay_TESTledg" + ref[-8:], 5000000)])
    assert _refunded(did) == "refund_recorded"
    with fixture_db() as conn:
        booked = dict(conn.execute(
            "SELECT entry_kind, sum(amount_inr_paise)::bigint FROM public.ledger_entries WHERE donation_id = %s AND "
            "(entry_kind = 'component_reversal' AND component = 'gross' OR entry_kind = 'fx_refund_difference') "
            "GROUP BY entry_kind", (did,)).fetchall())
        cost = conn.execute("SELECT gross_minor, fee_minor, tax_minor FROM public.ledger_settlement_lines "
                            "WHERE line_ref = %s", (refund,)).fetchall()
    assert booked == {"component_reversal": HALF, "fx_refund_difference": HALF - 445000}
    assert cost == [(-445000, 300, 54)]  # the provider's fee and its tax stay on its line: in neither of the two
    assert _refund_rows(did)[0] == [(5000, HALF, 445000, HALF - 445000, HALF - 445000)]


# ── rule 5: a changed limit reaches what is not final, and nothing that is ───────

@pytest.mark.parametrize("gross, answer", [(908554, "final"), (908555, "refused_rate_limit")])
def test_rule_5_the_newest_limit_decides_what_is_not_final_yet(gross, answer):
    _, did, pid, ref = _donation()
    _synced([_row(ref, pid, gross)])
    _new_limit(200)
    assert _final(did) == answer


def test_rule_5_a_tighter_limit_leaves_a_final_donation_as_it_is():
    sid, did, pid, ref = _donation()
    _synced([_row(ref, pid, 930000)])  # 4.4 % above the booked amount
    assert _final(did) == "final"
    before = _record(did), _marker(did), _net(did), _payable(sid)
    _new_limit(200)
    assert _final(did) == "already_final" and _blocks(sid) == [] and _alerts(did) == []
    assert (_record(did), _marker(did), _net(did), _payable(sid)) == before
    _, second, pid, ref = _donation()
    _synced([_row(ref, pid, 930000)])
    assert _final(second) == "refused_rate_limit" and _record(second) is None


@pytest.mark.parametrize("role", [r for r in ROLES if r != "public"])
def test_rule_5_no_runtime_role_changes_what_is_final(role):
    """The schema owner is refused as well: test_the_records_are_append_only_for_the_owner_too, for these and the entries."""
    _, did, _, _ = _settled()
    before = _record(did), _marker(did), _net(did)
    for table in ("ledger_fx_settlements", "ledger_fx_share_settlements", "ledger_fx_refund_settlements", "ledger_entries"):
        for sql in (f"UPDATE public.{table} SET donation_id = donation_id", f"DELETE FROM public.{table}",
                    f"TRUNCATE public.{table} CASCADE"):
            with as_role(role) as conn:
                conn.execute("SET default_transaction_read_only = off")  # hyperchat_readonly: the privilege refuses too
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(sql)
    assert (_record(did), _marker(did), _net(did)) == before


# ── rule 7: no unexplained difference, in paise ──────────────────────────────────

@pytest.mark.parametrize("parts, state", [([NET], "matched"), ([NET - 1], "short"), ([NET + 1], "over"),
                                          ([NET - 1, 1], "matched"), ([NET - 2, 1], "short"), ([NET, 1], "over")])
def test_rule_7_one_paisa_between_the_bank_and_the_settlement_is_enough(parts, state):
    sid, did, pid, ref = _donation()
    before = _net(did)
    _synced([_row(ref, pid)], receipt=False)
    for amount in parts:
        assert _receipt_call(settlement_ref=ref, reference=_ref("BANK"), amount=amount)["result"] == "recorded"
    assert _recon("razorpay", ref)[0][1:] == (state, NET, sum(parts), sum(parts) - NET)
    if state == "matched":
        assert _final(did) == "final"
    else:
        _unsettled(sid, did, before)


# ── rule 9: the creator's share falls at once, the unknown cost is named ─────────

@pytest.mark.parametrize("minor", [5000, 10000], ids=["half", "full"])
def test_rule_9_a_refund_reverses_the_creators_share_while_its_cost_is_unknown(minor):
    sid, did, pid, _ = _settled()
    _refund(did, pid, minor, [], "USD")
    assert _post(did) == "reversed"
    left = _shares(INR - INR * minor // 10000)
    assert _net(did) == left and _payable(sid) == (left["creator"], 0) and _blocks(sid) == []
    assert _refunded(did) == "missing_evidence" and _refund_rows(did) == ([], [])
    assert did in _check()["refund_cost_missing"]["donations"]


# ── rules 10 and 11: how the evidence hold comes and goes ────────────────────────

@pytest.mark.parametrize("final", [False, True], ids=["not_final", "final"])
@pytest.mark.parametrize("second, held", [(INR, "duplicate"), (INR + 1, "conflict")], ids=["same_amount", "one_paisa_more"])
def test_rules_10_and_11_the_hold_ends_when_one_settlement_never_arrived_and_only_that_hold(second, held, final):
    """A second settlement of the donation holds the account. The provider then reports that one as failed: the evidence is
    one line again and the hold ends by itself. A dispute of another donation stays in force throughout."""
    sid, did, pid, ref = _donation()
    _synced([_row(ref, pid)])
    if final:
        assert _final(did) == "final"
    disputed, other = _paid(sid, 50)
    with fixture_db() as conn:
        _dispute(conn, disputed, other)
    unrelated = _blocks(sid)
    assert "chargeback_open" in {b[2] for b in unrelated} and "fx_unreconciled" not in {b[2] for b in unrelated}
    again = [_row(_ref("setl_TEST"), pid, second)]
    _synced(again)
    hold = ("creator", did, "fx_unreconciled", f"settlement evidence {held}")
    assert sorted(_blocks(sid)) == sorted([*unrelated, hold])
    marker, net = _marker(did), _net(did)
    assert _final(did).startswith("refused_") and (_marker(did), _net(did)) == (marker, net)
    _synced(again, status="failed", receipt=False)
    assert _blocks(sid) == unrelated
    assert _final(did) == ("already_final" if final else "final") and _net(did) == _shares(INR)


def test_rule_11_the_same_settlement_read_again_is_not_a_second_one():
    sid, did, pid, ref = _settled()
    before = _marker(did), _net(did), _payable(sid)
    for _ in range(3):
        assert _synced([_row(ref, pid)], receipt=False)["result"] == "already_applied"
        assert _final(did) == "already_final" and _blocks(sid) == [] and _alerts(did) == []
    assert (_marker(did), _net(did), _payable(sid)) == before


def test_rule_11_a_second_settlement_not_confirmed_by_the_provider_is_not_evidence_yet():
    """Known limit: not sent yet, or with a total that is not its lines, it does not count until the provider confirms it."""
    sid, did, pid, _ = _settled()
    again = [_row(_ref("setl_TEST"), pid)]
    _synced(again, status="created", receipt=False)
    assert _blocks(sid) == [] and _final(did) == "already_final"
    _synced(again, status="processed", receipt=False)
    assert _blocks(sid) == [("creator", did, "fx_unreconciled", "settlement evidence duplicate")]
