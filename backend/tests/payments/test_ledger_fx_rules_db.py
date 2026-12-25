"""0122 on PostgreSQL: the owner's calculation rules of 2026-12-23, at their boundaries, one donation of 100 USD booked at
8,907.40 INR. The other cases are in test_ledger_fx_evidence_db (rules 2, 3, 8), test_ledger_fx_receipt_verified_db (6)
and test_ledger_fx_shares_db (9 to 11). The limits are test values: the owner has recorded none."""

import secrets

import psycopg
import pytest

from tests.integration import fixture_db, requires_db
from tests.payments.receipt_standin import test_only_receipts_count_as_verified  # noqa: F401 (the fixture)
from tests.payments.test_accounting_db import _paid
from tests.payments.test_ledger_db import ROLES, _check, _creator, _post, _refund, as_role
from tests.payments.test_ledger_fx_evidence_db import (INR, WHEN, _donation, _refund_of_half, _refund_settlement, _row,
                                                       _settled, _unsettled, _walk)
from tests.payments.test_ledger_fx_settlement_db import _alerts, _clean_fx, _record  # noqa: F401 (autouse fixture)
from tests.payments.test_ledger_fx_shares_db import (SWITCH, _blocks, _clean_shares, _final, _marker, _net,  # noqa: F401
                                                     _payable, _refund_rows, _refunded, _shares)
from tests.payments.test_ledger_settlement_db import (_bank_receipt, _clean, _line, _recon, _ref, _synced,  # noqa: F401
                                                      importer)
from tests.payments.test_payout_batches_db import gate_open  # noqa: F401 (autouse fixture)
from tests.payments.test_payout_fence_db import _dispute
from tests.stepup.test_stepup_db import verifier  # noqa: F401 (importer's fixture)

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
        _bank_receipt(settlement_ref=ref, amount=amount)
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
    """A second settlement of the donation holds the account. The provider then reports that one as failed, and the bank
    never credited it: the one line left has its verified receipt, so the evidence is reconciled and the hold ends by
    itself. A dispute of another donation stays in force throughout."""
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
    _synced(again, receipt=False)
    hold = ("creator", did, "fx_unreconciled", f"settlement evidence {held}")
    assert sorted(_blocks(sid)) == sorted([*unrelated, hold])
    marker, net = _marker(did), _net(did)
    assert _final(did).startswith("refused_") and (_marker(did), _net(did)) == (marker, net)
    _synced(again, status="failed", receipt=False)
    assert _blocks(sid) == unrelated
    assert _final(did) == ("already_final" if final else "final") and _net(did) == _shares(INR)


def _rematch_all() -> None:
    with fixture_db() as conn:
        conn.execute("SELECT public.ledger_settlement_rematch(NULL, NULL)")


def _unresolved(did: str) -> tuple:
    return "creator", did, "fx_unreconciled", "settlement evidence unresolved"


@pytest.mark.parametrize("drop", ["failed", "both_failed", "on_hold", "total", "file_line"])
@pytest.mark.parametrize("second, answer", [(INR, "refused_duplicate_evidence"), (INR + 1, "refused_evidence_conflict")],
                         ids=["same_amount", "one_paisa_more"])
def test_rule_10_a_hold_never_ends_because_a_settlement_stopped_counting(importer, second, answer, drop):  # noqa: F811
    """Owner 2026-12-24: a later provider status "must not, by itself, release an existing settlement-evidence hold".
    Nor does anything else that takes a line out of the evidence. Placement and every change are alerted with the
    final-shares switch off; another hold stays as it is. This one ends when the line left has its verified receipt AND the
    provider calls the other settlement failed: money that is only on hold or disputed can still come."""
    sid, did, pid, ref = _donation()
    disputed, other = _paid(sid, 50)
    with fixture_db() as conn:
        _dispute(conn, disputed, other)
    unrelated, before = _blocks(sid), _net(did)
    second_ref = _ref("setl_TEST")
    first, again = [_row(ref, pid)], [_row(second_ref, pid, second)]
    _synced(first, receipt=False)
    assert _blocks(sid) == unrelated and _alerts(did) == []
    _synced(again, receipt=False)
    assert len(_blocks(sid)) == len(unrelated) + 1
    placed = _alerts(did)

    if drop == "on_hold":
        _synced([{**again[0], "on_hold": True}], receipt=False)
    elif drop == "total":
        _synced(again, reported=1, receipt=False)
    elif drop == "file_line":
        importer([_row(second_ref, "pay_TESTledg" + secrets.token_hex(5), 100000), again[0]])
    else:
        _synced(again, status="failed", receipt=False)
        if drop == "both_failed":
            _synced(first, status="failed", receipt=False)
    _rematch_all()
    held = sorted([*unrelated, _unresolved(did)])
    assert sorted(_blocks(sid)) == held
    assert placed == [answer]  # when it was placed; the switch is still off
    assert _alerts(did) == [answer, "refused_unresolved_evidence"]

    _unsettled(sid, did, before, "awaiting_evidence" if drop == "both_failed" else "refused_unresolved_evidence")
    _walk(), _walk(), _rematch_all()
    _synced(first, receipt=False)  # the provider reports the first one again, as sent
    assert sorted(_blocks(sid)) == held and _record(did) is None and _net(did) == before
    alerted = [answer, "refused_unresolved_evidence"]
    if drop == "both_failed":  # it counts again: another incident, not a repetition
        alerted.append("refused_unresolved_evidence")
    assert _alerts(did) == alerted

    assert importer.receipt(settlement_ref=ref, reference=_ref("BANK"), amount=NET)["result"] == "recorded"
    if drop not in ("failed", "both_failed"):
        assert sorted(_blocks(sid)) == held and _final(did) == "refused_unresolved_evidence" and _record(did) is None
        assert _alerts(did) == [*alerted, "refused_unresolved_evidence"]  # a new receipt, and still no answer
        _synced(again, status="failed", receipt=False)
    assert _blocks(sid) == unrelated and _final(did) == "final" and _net(did) == _shares(INR)


@pytest.mark.parametrize("final", [False, True], ids=["not_final", "final"])
def test_rule_10_a_bank_credit_for_the_settlement_that_dropped_out_keeps_the_hold(importer, final):  # noqa: F811
    """The provider says that settlement failed, the bank says its money came: contradictory evidence, not a reconciled one."""
    sid, did, pid, ref = _donation()
    _synced([_row(ref, pid)])
    if final:
        assert _final(did) == "final"
    second_ref = _ref("setl_TEST")
    again = [_row(second_ref, pid)]
    _synced(again)
    _synced(again, status="failed", receipt=False)
    marker, net = _marker(did), _net(did)
    state, answer = ("withdrawn", "evidence_withdrawn") if final else ("unresolved", "refused_unresolved_evidence")
    for _ in range(2):
        assert _blocks(sid) == [("creator", did, "fx_unreconciled", f"settlement evidence {state}")]
        assert _final(did) == answer and (_marker(did), _net(did)) == (marker, net)
        _walk()
    assert _alerts(did) == ["refused_duplicate_evidence", answer]
    with fixture_db() as conn:
        receipt, = conn.execute("SELECT id FROM public.ledger_settlement_receipts WHERE settlement_ref = %s",
                                (second_ref,)).fetchone()
    # owner 2026-12-24: an entry of zero is typed in, it "is not independently verified bank evidence"
    zero = importer.receipt(settlement_ref=second_ref, reference=_ref("BANK"), amount=0, supersedes=receipt)
    assert zero["result"] == "recorded"
    assert _blocks(sid) == [("creator", did, "fx_unreconciled", f"settlement evidence {state}")]
    assert _final(did) == answer and (_marker(did), _net(did)) == (marker, net)
    assert _alerts(did) == ["refused_duplicate_evidence", answer, answer]
    # a verified receipt says whose money it was: that ends it
    assert importer.receipt(settlement_ref=_ref("setl_TEST"), reference=_ref("BANK"), amount=NET,
                         supersedes=zero["receipt_id"])["result"] == "recorded"
    assert _blocks(sid) == [] and _final(did) == ("already_final" if final else "final")


@pytest.mark.parametrize("names", ["utr", "utr_other_case", "reference_other_case"])
def test_rule_10_a_bank_credit_with_the_reference_of_the_failed_settlement_holds_the_account(importer, names):  # noqa: F811
    """Its bank reference is the UTR the provider gave the failed settlement, or it names that one; in any case."""
    sid, did, pid, ref = _donation()
    _synced([_row(ref, pid)])
    utr = _ref("UTRTEST")
    second = _ref("setl_TEST")
    again = [_row(second, pid, utr=utr)]
    _synced(again, receipt=False)
    _synced(again, status="failed", receipt=False)
    assert _blocks(sid) == []  # reconciled so far
    alerts = _alerts(did)
    typed = {"utr": (None, utr), "utr_other_case": (None, utr.swapcase()),
             "reference_other_case": (second.swapcase(), _ref("BANK"))}[names]
    late = importer.receipt(settlement_ref=typed[0], reference=typed[1], amount=NET)
    assert _blocks(sid) == [_unresolved(did)] and _final(did) == "refused_unresolved_evidence"
    assert _alerts(did) == [*alerts, "refused_unresolved_evidence"]
    assert importer.receipt(settlement_ref=_ref("setl_TEST"), reference=_ref("BANK"), amount=NET,
                            supersedes=late["receipt_id"])["result"] == "recorded"
    assert _blocks(sid) == [] and _final(did) == "final"


@pytest.mark.parametrize("case", [str, str.swapcase], ids=["same_case", "other_case"])
def test_a_bank_credit_with_the_utr_of_a_settlement_that_ends_in_zero_stops_it(importer, case):  # noqa: F811
    """Also for the settlement that is left: a credit with its UTR that nobody explained is no reconciled evidence."""
    sid, did, pid, ref = _donation()
    utr = _ref("UTRTEST")
    _synced([_row(ref, pid, utr=utr)])
    assert _final(did) == "final" and _blocks(sid) == []
    late = importer.receipt(settlement_ref=None, reference=case(utr), amount=NET)
    importer.receipt(settlement_ref=None, amount=0, supersedes=late["receipt_id"])
    assert _blocks(sid) == [("creator", did, "fx_unreconciled", "settlement evidence withdrawn")]
    assert _alerts(did) == ["evidence_withdrawn"]


@pytest.mark.parametrize("case", [str, str.swapcase], ids=["same_case", "other_case"])
def test_every_bank_credit_that_names_a_settlement_is_in_its_total(importer, case):  # noqa: F811
    sid, did, _, ref = _settled()
    second = importer.receipt(settlement_ref=case(ref), reference=_ref("BANK"), amount=NET)
    assert _blocks(sid) == [("creator", did, "fx_unreconciled", "settlement evidence withdrawn")]
    assert _alerts(did) == ["evidence_withdrawn"]
    importer.receipt(settlement_ref=_ref("setl_TEST"), reference=_ref("BANK"), amount=NET, supersedes=second["receipt_id"])
    assert _blocks(sid) == []


def test_a_bank_credit_that_names_a_settlement_in_another_case_settles_nothing(importer):  # noqa: F811
    _, did, pid, ref = _donation()
    _synced([_row(ref, pid)], receipt=False)
    wrong = importer.receipt(settlement_ref=ref.swapcase(), reference=_ref("BANK"), amount=NET)
    assert _final(did) == "awaiting_evidence"
    importer.receipt(settlement_ref=ref, reference=_ref("BANK"), amount=NET, supersedes=wrong["receipt_id"])
    assert _final(did) == "final"


def test_a_second_correction_of_a_receipt_reaches_the_settlement_it_named_first(importer):  # noqa: F811
    sid, did, _, ref = _settled()
    with fixture_db() as conn:
        first, = conn.execute("SELECT id FROM public.ledger_settlement_receipts WHERE settlement_ref = %s",
                              (ref,)).fetchone()
    moved = importer.receipt(settlement_ref=_ref("setl_TEST"), reference=_ref("BANK"), amount=NET, supersedes=first)
    assert _alerts(did) == ["evidence_withdrawn"]
    assert importer.receipt(settlement_ref=ref, reference=_ref("BANK"), amount=NET)["result"] == "recorded"
    assert _blocks(sid) == []
    importer.receipt(settlement_ref=None, amount=0, supersedes=moved["receipt_id"])
    assert _blocks(sid) == [("creator", did, "fx_unreconciled", "settlement evidence withdrawn")]
    assert _alerts(did) == ["evidence_withdrawn"] * 2


def test_the_same_evidence_is_alerted_once_and_new_evidence_again():
    sid, did, pid, ref = _donation()
    _synced([_row(ref, pid)], receipt=False)
    again = [_row(_ref("setl_TEST"), pid)]
    expected = []
    for status, message in [("processed", "refused_duplicate_evidence"), ("failed", "refused_unresolved_evidence")] * 2:
        _synced(again, status=status, receipt=False)
        expected.append(message)
        for _ in range(2):
            _synced(again, status=status, receipt=False), _rematch_all(), _walk()
            assert _alerts(did) == expected


def test_rule_10_a_settlement_that_failed_before_the_next_one_came_is_no_contradiction():
    sid, did, pid, ref = _donation()
    failed = [_row(ref, pid)]
    _synced(failed, receipt=False)
    _synced(failed, status="failed", receipt=False)
    _synced([_row(_ref("setl_TEST"), pid, INR + 1)], receipt=False)
    _rematch_all()
    assert _blocks(sid) == [] and _alerts(did) == [] and _final(did) == "awaiting_evidence"


def test_rule_10_a_settlement_on_hold_before_the_next_one_came_is_no_contradiction():
    sid, did, pid, ref = _donation()
    _synced([_row(ref, pid)], receipt=False)
    _synced([_row(ref, pid, on_hold=True)], receipt=False)
    _synced([_row(_ref("setl_TEST"), pid)], receipt=False)
    _rematch_all()
    assert _blocks(sid) == [] and _alerts(did) == [] and _final(did) == "awaiting_evidence"


@pytest.mark.parametrize("receipt", ["before", "after", "zero"])
def test_rule_10_a_settlement_that_failed_before_the_next_one_came_contradicts_it_if_it_had_a_bank_receipt(importer, receipt):  # noqa: F811
    """In whichever order they came: the bank says the first one was paid, the provider says it failed and names another."""
    sid, did, pid, ref = _donation()
    utr, second = _ref("UTRTEST"), _ref("setl_TEST")
    first = [_row(ref, pid, utr=utr)]
    _synced(first, receipt=False)
    if receipt != "after":
        newest = importer.receipt(settlement_ref=ref, reference=_ref("BANK"), amount=NET)["receipt_id"]
    if receipt == "zero":  # the entry of zero names no settlement; the receipt it corrects did
        newest = importer.receipt(settlement_ref=None, amount=0, supersedes=newest)["receipt_id"]
    _synced(first, status="failed", receipt=False)
    assert _blocks(sid) == [] and _alerts(did) == []  # one settlement alone contradicts nothing
    _synced([_row(second, pid, utr=_ref("UTRTEST"))], receipt=False)
    if receipt == "after":
        assert _blocks(sid) == [] and _alerts(did) == []
        newest = importer.receipt(settlement_ref=ref, reference=_ref("BANK"), amount=NET)["receipt_id"]
    assert _blocks(sid) == [_unresolved(did)] and _alerts(did) == ["refused_unresolved_evidence"]

    assert importer.receipt(settlement_ref=second, reference=_ref("BANK"), amount=NET)["result"] == "recorded"
    assert _blocks(sid) == [_unresolved(did)] and _final(did) == "refused_unresolved_evidence"
    # a correction that still carries the failed settlement's own bank reference does not end it
    newest = importer.receipt(settlement_ref=_ref("setl_TEST"), reference=utr, amount=NET, supersedes=newest)["receipt_id"]
    assert _blocks(sid) == [_unresolved(did)] and _final(did) == "refused_unresolved_evidence"
    importer.receipt(settlement_ref=_ref("setl_TEST"), reference=_ref("BANK"), amount=NET, supersedes=newest)
    assert _blocks(sid) == [] and _final(did) == "final"


def test_rule_10_the_next_settlement_does_not_end_the_hold_of_a_final_donation_whose_own_was_paid_and_failed(importer):  # noqa: F811
    sid, did, pid, ref = _settled()
    _synced([_row(ref, pid)], status="failed", receipt=False)
    held = [("creator", did, "fx_unreconciled", "settlement evidence withdrawn")]
    assert _blocks(sid) == held and _alerts(did) == ["evidence_withdrawn"]
    _synced([_row(_ref("setl_TEST"), pid)])  # with its own verified receipt
    assert _blocks(sid) == held and _final(did) == "evidence_withdrawn"
    with fixture_db() as conn:
        own, = conn.execute("SELECT id FROM public.ledger_settlement_receipts WHERE settlement_ref = %s", (ref,)).fetchone()
    importer.receipt(settlement_ref=_ref("setl_TEST"), reference=_ref("BANK"), amount=NET, supersedes=own)
    assert _blocks(sid) == [] and _final(did) == "already_final"


def test_rule_10_a_contradiction_stored_before_0122_holds_from_its_installation_on():
    """Two matches as the earlier class rule stored them. 0122's upgrade ends with this rematch: the lines are classed by the
    new rule, the contradiction stays and is reported."""
    sid, did, pid, ref = _donation()
    for r in (ref, _ref("setl_TEST")):
        _synced([_row(r, pid)], status="created", receipt=False)
    assert _blocks(sid) == [] and _alerts(did) == []
    with fixture_db() as conn:
        assert conn.execute(
            "INSERT INTO public.ledger_settlement_matches (line_id, class, donation_id, ledger_entry_id, "
            "expected_inr_paise, settled_inr_paise, diff_paise) SELECT DISTINCT line_id, 'exact', donation_id, "
            "ledger_entry_id, %s::bigint, %s::bigint, 0 FROM public.ledger_settlement_matches WHERE donation_id = %s",
            (INR, INR, did)).rowcount == 2
    _rematch_all()
    assert _blocks(sid) == [_unresolved(did)] and _alerts(did) == ["refused_unresolved_evidence"]


def test_rule_11_leaves_a_rupee_donation_through_razorpay_unchanged():
    """Unchanged (owner 2026-12-23: "Preserve [...] all existing Razorpay INR behaviour")."""
    sid = _creator()
    did, pid = _paid(sid)
    assert _post(did) == "recognized"
    for gross in (10000, 10000, 10001):
        _synced([_row(_ref("setl_TEST"), pid, gross)], receipt=False)
    _rematch_all()
    assert _blocks(sid) == [] and _alerts(did) == []


def test_rule_11_the_same_settlement_read_again_is_not_a_second_one():
    sid, did, pid, ref = _settled()
    before = _marker(did), _net(did), _payable(sid)
    for _ in range(3):
        assert _synced([_row(ref, pid)], receipt=False)["result"] == "already_applied"
        assert _final(did) == "already_final" and _blocks(sid) == [] and _alerts(did) == []
    assert (_marker(did), _net(did), _payable(sid)) == before


def test_rule_11_a_second_settlement_not_confirmed_by_the_provider_is_not_evidence_yet():
    """Not sent yet, or with a total that is not its lines, it does not count until the provider confirms it."""
    sid, did, pid, _ = _settled()
    again = [_row(_ref("setl_TEST"), pid)]
    _synced(again, status="created", receipt=False)
    assert _blocks(sid) == [] and _final(did) == "already_final"
    _synced(again, status="processed", receipt=False)
    assert _blocks(sid) == [("creator", did, "fx_unreconciled", "settlement evidence duplicate")]
