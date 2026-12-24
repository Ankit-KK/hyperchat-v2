"""0122 on PostgreSQL: a bank receipt somebody typed in is not a verified one (owner, 2026-12-23: "Keep donations unsettled
when verification is incomplete or contradictory."). The first tests run on the migration as it is, without the stand-in;
the last ones need it (tests.payments.receipt_standin) to show what the settlement rule does with an answer. The tests of
which receipts count run both ways."""

import re

import psycopg
import pytest

from tests.integration import db, fixture_db, requires_db
from tests.payments.receipt_standin import FUNCTION, installed, pinned, standin_sql, \
    test_only_receipts_count_as_verified  # noqa: F401 (the fixture)
from tests.payments.test_accounting_db import _creator
from tests.payments.test_ledger_db import ROLES, _post, _refund, as_role
from tests.payments.test_ledger_fx_evidence_db import (INR, WHEN, _donation, _refund_settlement, _row,  # noqa: F401
                                                       _settled, _unsettled, _walk, _withdrawn)
from tests.payments.test_ledger_fx_settlement_db import _alerts, _clean_fx, _limit, _settle  # noqa: F401 (autouse fixture)
from tests.payments.test_ledger_fx_shares_db import (_blocks, _clean_shares, _final, _marker, _net,  # noqa: F401
                                                     _refund_rows, _refunded)
from tests.payments.test_ledger_settlement_db import (_clean, _line, _receipt_call, _recon, _ref, _synced,  # noqa: F401
                                                      importer)
from tests.payments.test_ledger_stripe_db import _spost, _stripe_paid
from tests.payments.test_payout_batches_db import gate_open  # noqa: F401 (autouse fixture)
from tests.stepup.test_stepup_db import verifier  # noqa: F401 (importer's fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
NET = INR - 2360  # what the bank must have received for `_row`
ASK = f"SELECT public.{FUNCTION}(%s)"
RUNTIME = (*(r for r in ROLES if r != "public"), "hyperchat_settle", "hyperchat_history")


def test_a_typed_receipt_of_exactly_the_net_leaves_the_donation_unsettled():
    """Everything else agrees: the provider's record, its total, the limit and the amount received."""
    sid, did, pid, ref = _donation()
    before = _net(did)
    _synced([_row(ref, pid)])
    assert _recon("razorpay", ref)[0][1:] == ("matched", NET, NET, 0)
    _walk()
    _unsettled(sid, did, before)


def test_an_administrators_import_with_a_passkey_does_not_verify_a_receipt(importer):  # noqa: F811
    sid, did, pid, ref = _donation()
    before = _net(did)
    _synced([_row(ref, pid)])
    # the grant is accepted: a passkey for the FILE says nothing of the bank
    assert importer([_row(ref, pid)])[0]["classes"] == {"fx_difference": 1}
    with db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):  # the application acts for an administrator
        conn.execute(ASK, (1,))
    _unsettled(sid, did, before)


@pytest.mark.parametrize("role", RUNTIME)
def test_no_runtime_role_can_ask_replace_or_write_what_decides_it(role):
    _, _, pid, ref = _donation()
    _synced([_row(ref, pid)])
    for sql in (ASK.replace("%s", "1"), standin_sql("true"), f"DROP FUNCTION public.{FUNCTION}(bigint)",
                f"ALTER FUNCTION public.{FUNCTION}(bigint) OWNER TO {role}",
                "UPDATE public.ledger_settlement_receipts SET note = 'verified'",
                "SELECT public.ledger_settlement_receipt_record('razorpay', 'bank_credit', 'setl_x', 'UTRX', 'INR', 1, "
                "current_date, NULL, NULL, NULL)"):
        with as_role(role) as conn:
            conn.execute("SET default_transaction_read_only = off")  # hyperchat_readonly: the privilege refuses too
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)
    assert installed() == pinned()


def test_every_receipt_is_answered_no():
    _, _, pid, ref = _donation()
    _synced([_row(ref, pid)])
    with fixture_db() as conn:
        rows = conn.execute(f"SELECT public.{FUNCTION}(id) FROM public.ledger_settlement_receipts "
                            "UNION ALL SELECT public.ledger_settlement_receipt_verified(NULL)").fetchall()
    assert len(rows) >= 2 and set(rows) == {(False,)}


@pytest.mark.parametrize("second, answer, held", [(INR, "refused_duplicate_evidence", "duplicate"),
                                                  (INR - 1, "refused_evidence_conflict", "conflict")])
@pytest.mark.parametrize("receipt", [False, True])
def test_a_donation_in_two_settlements_holds_the_account_before_any_receipt_is_verified(second, answer, held, receipt):
    """The provider alone says it twice: nobody waits for the bank to notice."""
    sid, did, pid, ref = _donation()
    before = _net(did)
    _synced([_row(ref, pid)], receipt=receipt)
    assert _blocks(sid) == []
    _synced([_row(_ref("setl_TEST"), pid, second)], receipt=receipt)
    assert _blocks(sid) == [("creator", did, "fx_unreconciled", f"settlement evidence {held}")]
    _walk(), _walk()
    _unsettled(sid, did, before, answer)
    assert _alerts(did) == [answer]


def test_under_0122_alone_a_hold_that_began_does_not_end():
    """No receipt can be verified yet, so nothing the provider reports and no recorded receipt ends it."""
    sid, did, pid, ref = _donation()
    before = _net(did)
    again = [_row(_ref("setl_TEST"), pid)]
    _synced([_row(ref, pid)])
    _synced(again, receipt=False)
    _synced(again, status="failed", receipt=False)
    for _ in range(2):
        assert _blocks(sid) == [("creator", did, "fx_unreconciled", "settlement evidence unresolved")]
        _unsettled(sid, did, before, "refused_unresolved_evidence")
        _walk()
    assert _alerts(did) == ["refused_duplicate_evidence", "refused_unresolved_evidence"]


def test_the_bank_credit_in_two_parts_of_which_one_is_verified(test_only_receipts_count_as_verified):  # noqa: F811
    """The figures of the owner's rule 6: a net of 8,599.41 INR arrives as 5,000.00 and 3,599.41."""
    sid, did, pid, ref = _donation()
    before = _net(did)
    _synced([_line(pid, pid, INR, settlement=ref, fee=26745, tax=4814, on_hold=False)], receipt=False)
    first, second = (_receipt_call(settlement_ref=ref, reference=_ref("BANK"), amount=a)["receipt_id"]
                     for a in (500000, 359941))
    assert _recon("razorpay", ref)[0][1:] == ("matched", 859941, 859941, 0)
    test_only_receipts_count_as_verified(f"p_receipt = {first}")
    _unsettled(sid, did, before)
    test_only_receipts_count_as_verified(f"p_receipt IN ({first}, {second})")
    assert _final(did) == "final"


def test_every_receipt_counted_for_the_settlement_must_be_verified(test_only_receipts_count_as_verified):  # noqa: F811
    """Two receipts make up the net. One verified is not enough, whichever it is, and no answer is not a yes."""
    sid, did, pid, ref = _donation()
    before = _net(did)
    _synced([_row(ref, pid)], receipt=False)
    first, second = (_receipt_call(settlement_ref=ref, reference=_ref("BANK"), amount=a)["receipt_id"]
                     for a in (NET - 5000, 5000))
    assert _recon("razorpay", ref)[0][1] == "matched"
    for answer in (f"p_receipt = {first}", f"p_receipt = {second}", f"CASE WHEN p_receipt = {first} THEN true END"):
        test_only_receipts_count_as_verified(answer)
        _unsettled(sid, did, before)
    test_only_receipts_count_as_verified(f"p_receipt IN ({first}, {second})")
    assert _final(did) == "final"


def test_a_replaced_receipt_is_not_counted_and_its_correction_must_be_verified_itself(
        test_only_receipts_count_as_verified):  # noqa: F811
    sid, did, pid, ref = _donation()
    before = _net(did)
    _synced([_row(ref, pid)], receipt=False)
    old = _receipt_call(settlement_ref=ref, reference=_ref("BANK"), amount=NET)["receipt_id"]
    new = _receipt_call(settlement_ref=ref, reference=_ref("BANK"), amount=NET, supersedes=old)["receipt_id"]
    test_only_receipts_count_as_verified(f"p_receipt = {old}")
    _unsettled(sid, did, before)  # the verification of the old one does not pass to the new one
    test_only_receipts_count_as_verified(f"p_receipt = {new}")
    assert _final(did) == "final"


def test_a_verification_that_ends_after_the_final_rate_holds_the_account(test_only_receipts_count_as_verified):  # noqa: F811
    sid, did, _, _ = _settled()
    test_only_receipts_count_as_verified("false")
    _withdrawn(sid, did)


# ── the receipts that count now decide, not an earlier comparison ────────────────

@pytest.fixture(params=["as_installed", "with_stand_in"])
def verified(request) -> bool:
    """Is a current receipt verified? As installed: never. With the stand-in: always."""
    if request.param == "with_stand_in":
        request.getfixturevalue("test_only_receipts_count_as_verified")
        return True
    assert installed() == pinned()
    return False


def _receipt(ref: str | None, amount: int = NET, **kw) -> int:
    out = _receipt_call(settlement_ref=ref, reference=_ref("BANK"), amount=amount, **kw)
    assert out["result"] == "recorded"
    return out["receipt_id"]


def _evidence(contradicted: bool) -> tuple[str, str, str, str, dict]:
    """A donation with one settlement left and no receipt; contradicted: a second one was confirmed and then failed."""
    sid, did, pid, ref = _donation()
    before, second = _net(did), _ref("setl_TEST")
    _synced([_row(ref, pid)], receipt=False)
    if contradicted:
        _synced([_row(second, pid)], receipt=False)
        _synced([_row(second, pid)], status="failed", receipt=False)
    return sid, did, ref, second, before


def _still_open(sid: str, did: str, before: dict, contradicted: bool) -> None:
    """Asked twice, with the walker in between: the hold stays and nothing becomes final."""
    for _ in range(2):
        assert _blocks(sid) == ([("creator", did, "fx_unreconciled", "settlement evidence unresolved")]
                                if contradicted else [])
        _unsettled(sid, did, before, "refused_unresolved_evidence" if contradicted else "awaiting_evidence")
        _walk()


def test_one_settlement_that_comes_back_and_a_refund_in_another_one_contradict_nothing():
    sid, did, pid, ref = _donation()
    _synced([_row(ref, pid)])
    for hold in (True, False):
        _synced([_row(ref, pid, on_hold=hold)], receipt=False)
        assert _blocks(sid) == [] and _alerts(did) == []
    refs: list = []
    _refund(did, pid, 5000, refs, "USD")
    assert _post(did) == "reversed"
    _refund_settlement(_ref("setl_TEST"), refs[0][0], pid, 445000)
    assert _blocks(sid) == [] and _alerts(did) == [] and _final(did) == "awaiting_evidence"


def test_a_settlement_that_counts_again_after_another_one_ends_no_hold_by_itself(
        test_only_receipts_count_as_verified):  # noqa: F811
    """Owner 2026-12-24: a contradiction ends with verified evidence. The hold began when the second settlement came; it ends
    when the first one's receipt is verified AND the provider calls the second one failed AND no receipt of that one is open."""
    answers = test_only_receipts_count_as_verified
    answers("false")
    sid, did, pid, ref = _donation()
    second = _ref("setl_TEST")
    alerts: list = []

    def held() -> None:
        assert _blocks(sid) == [("creator", did, "fx_unreconciled", "settlement evidence unresolved")]
        assert _final(did) == "refused_unresolved_evidence" and _alerts(did) == alerts

    _synced([_row(ref, pid)], receipt=False)
    own = _receipt(ref)
    _synced([_row(ref, pid, on_hold=True)], receipt=False)
    assert _blocks(sid) == [] and _alerts(did) == []
    _synced([_row(second, pid)], receipt=False)
    alerts.append("refused_unresolved_evidence")
    held()
    _synced([_row(second, pid, on_hold=True)], receipt=False)
    _synced([_row(ref, pid)], receipt=False)  # the first one counts again: new evidence, and alerted as such
    alerts.append("refused_unresolved_evidence")
    held()
    answers(f"p_receipt = {own}")  # verified, but the second one is only on hold
    held()
    answers("false")
    _synced([_row(second, pid, on_hold=True)], status="failed", receipt=False)  # failed, but nothing is verified
    held()
    answers(f"p_receipt = {own}")
    # 0145: the stand-in writes no evidence row, so nothing judged the hold again and the recorded one stands
    assert _blocks(sid) == [("creator", did, "fx_unreconciled", "recorded hold: unresolved")]
    with fixture_db() as conn:  # what a migration that changes how evidence is judged runs
        conn.execute("SELECT public.ledger_fx_hold_reassess('installation')")
        event, reasons, origin, evidence = conn.execute(
            "SELECT event, reasons, origin, evidence FROM public.ledger_fx_hold_events WHERE donation_id = %s "
            "ORDER BY seq DESC LIMIT 1", (did,)).fetchone()
    assert (event, reasons, origin, evidence["state"]) == ("cleared", [], "installation", "agrees")
    assert [(r["receipt"], r["verified"]) for r in evidence["receipts"]] == [(own, True)]
    assert sorted(s["status"] for s in evidence["settlements"]) == ["failed", "processed"]
    assert _blocks(sid) == []
    late = _receipt(second)
    alerts.append("refused_unresolved_evidence")
    held()
    answers(f"p_receipt <> {late}")
    _receipt(_ref("setl_TEST"), supersedes=late)
    assert _blocks(sid) == [] and _final(did) == "final" and _alerts(did) == alerts


@pytest.mark.parametrize("contradicted", [True, False], ids=["contradicted", "one_settlement"])
@pytest.mark.parametrize("names, amount", [("another", NET), ("another", 0), ("the_second", NET), ("the_second", 0),
                                           ("the_same", 0), ("none", 0)])
def test_a_replaced_receipt_counts_for_no_settlement(verified, names, amount, contradicted):
    """A correction may name another settlement, or withdraw the receipt. The settlement it named before has none then."""
    sid, did, ref, second, before = _evidence(contradicted)
    first = _receipt(ref)
    assert _recon("razorpay", ref)[0][1] == "matched"
    if not verified:
        _still_open(sid, did, before, contradicted)
    else:
        assert _blocks(sid) == []  # the evidence is complete here; nobody has asked for the final rate yet
    moved = _receipt({"another": _ref("setl_TEST"), "the_second": second, "the_same": ref, "none": None}[names], amount,
                     supersedes=first)
    _still_open(sid, did, before, contradicted)
    assert _recon("razorpay", ref)[0][1] in ("no_receipt", "late")  # the administrators' list says so too
    _receipt(ref, supersedes=moved)  # corrected back
    assert _recon("razorpay", ref)[0][1] == "matched"
    if verified:
        assert _blocks(sid) == [] and _final(did) == "final"
    else:
        _still_open(sid, did, before, contradicted)


@pytest.mark.parametrize("contradicted", [True, False], ids=["contradicted", "one_settlement"])
@pytest.mark.parametrize("amount, currency", [(None, None), (NET - 1, "INR"), (NET + 1, "INR"), (NET, "USD")],
                         ids=["none", "short", "over", "other_currency"])
def test_a_stored_comparison_is_no_receipt(verified, amount, currency, contradicted):
    """TEST-ONLY row: the newest stored comparison says `matched`, the receipts that count now do not."""
    sid, did, ref, _, before = _evidence(contradicted)
    if amount:
        _receipt(ref, amount, currency=currency)
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.ledger_settlement_reconciliations (provider, stage, settlement_ref, basis, "
                     "currency, provider_net_minor, receipt_total_minor, diff_minor, class, receipts_count) VALUES "
                     "('razorpay', 'bank_credit', %s, 'line_sum', 'INR', %s, %s, 0, 'matched', 1)", (ref, NET, NET))
    assert _recon("razorpay", ref)[0][1] == "matched"
    _still_open(sid, did, before, contradicted)


@pytest.mark.parametrize("names, amount", [("another", NET), ("another", 0), ("the_same", 0)])
def test_a_final_donation_whose_receipt_is_replaced_is_held_and_alerted_at_once(
        test_only_receipts_count_as_verified, names, amount):  # noqa: F811
    """The alert comes with the correction: the final-shares switch is off and no walker has run."""
    sid, did, _, ref = _settled()
    with fixture_db() as conn:
        first, = conn.execute("SELECT id FROM public.ledger_settlement_receipts WHERE settlement_ref = %s",
                              (ref,)).fetchone()
    assert _alerts(did) == []
    _receipt(ref if names == "the_same" else _ref("setl_TEST"), amount, supersedes=first)
    assert _alerts(did) == ["evidence_withdrawn"]
    _withdrawn(sid, did)


# ── the owner's rules 2 to 11, with the receipt rule as it is installed ──────────
# Everything else each rule asks for is there. Rules 6, 10 and 11: the first tests of this file.

def _rate_state(expected: int, actual: int) -> str | None:
    with fixture_db() as conn:
        return conn.execute("SELECT public.ledger_fx_rate_state(%s, %s)", (expected, actual)).fetchone()[0]


@pytest.mark.parametrize("gross, limits, answer", [
    (INR, [None], "awaiting_limit"),                             # rule 2: no limit is recorded
    (935277, [500], None), (935278, [500], "refused_rate_limit"),  # rule 3: at the limit, and one paisa beyond
    (846203, [500], None), (846202, [500], "refused_rate_limit"),
    (908554, [200], None), (908555, [200], "refused_rate_limit")],  # rule 5: the newest limit
    ids=["rule_2", "rule_3_top", "rule_3_above", "rule_3_bottom", "rule_3_below", "rule_5_at", "rule_5_beyond"])
def test_rules_2_3_and_5_as_installed(gross, limits, answer):
    assert installed() == pinned()
    sid, did, pid, ref = _donation()
    before = _net(did)
    _limit(limits[0])
    assert _rate_state(before["gross"], gross) == answer
    _synced([_row(ref, pid, gross)])
    _unsettled(sid, did, before)  # inside the limit too


@pytest.mark.parametrize("cost, answer", [(467638, None), (467639, "refused_rate_limit")])
def test_rules_4_and_9_as_installed(cost, answer):
    """The refund reverses the creator's share at once; its cost is not recorded, inside the limit or not."""
    assert installed() == pinned()
    sid, did, pid, ref = _donation()
    before, refs = _net(did), []
    _synced([_row(ref, pid)])
    _refund(did, pid, 5000, refs, "USD")
    assert _post(did) == "reversed"
    left = _net(did)
    assert left["gross"] == before["gross"] - before["gross"] // 2 and left["creator"] < before["creator"]
    assert _rate_state(before["gross"] // 2, cost) == answer
    _refund_settlement(_ref("setl_TEST"), refs[0][0], pid, cost)
    assert _refunded(did) == "not_final" and _refund_rows(did) == ([], [])
    _unsettled(sid, did, left)


@pytest.mark.parametrize("parts, state", [([NET - 1], "short"), ([NET + 1], "over"), ([NET - 1, 1], "matched")])
def test_rule_7_as_installed(parts, state):
    assert installed() == pinned()
    sid, did, pid, ref = _donation()
    before = _net(did)
    _synced([_row(ref, pid)], receipt=False)
    for amount in parts:
        _receipt(ref, amount)
    assert _recon("razorpay", ref)[0][1] == state
    _unsettled(sid, did, before)


def test_rule_8_as_installed():
    assert installed() == pinned()
    did = _stripe_paid(_creator(), "100", "INR")
    assert _spost(did) == "recognized"
    with fixture_db() as conn:
        pi, = conn.execute("SELECT provider_payment_id FROM public.ledger_entries WHERE donation_id = %s LIMIT 1",
                           (did,)).fetchone()
    _synced([_line(_ref("txn_TEST"), pi, 10000, settlement=_ref("po_TEST"), utr=None, settled=None, status="available",
                   when=WHEN)], provider="stripe", status="paid")
    assert _final(did) == "awaiting_settlement_record" and _marker(did) is None


# ── every way to a final foreign donation ────────────────────────────────────────

def _final_rows(did: str) -> list[int]:
    with fixture_db() as conn:
        return [conn.execute(f"SELECT count(*) FROM public.{t} WHERE donation_id = %s", (did,)).fetchone()[0]
                for t in ("ledger_fx_settlements", "ledger_fx_share_settlements", "ledger_fx_refund_settlements",
                          "ledger_entries")]


@pytest.mark.parametrize("recorded", [False, True], ids=["no_record", "rate_recorded_before"])
def test_no_way_to_a_final_donation_passes_an_unverified_receipt(request, recorded):
    """Everything but the verification is there: limit, provider, receipt of the net, a refund and what it cost."""
    sid, did, pid, ref = _donation()
    _synced([_row(ref, pid)])
    if recorded:
        answers = request.getfixturevalue("test_only_receipts_count_as_verified")
        assert _settle(did) == "settled"
        answers("false")
    else:
        assert installed() == pinned()
    refs = []
    _refund(did, pid, 5000, refs, "USD")
    assert _post(did) == "reversed"
    _refund_settlement(_ref("setl_TEST"), refs[0][0], pid, INR // 2)
    before = _final_rows(did)
    assert before[:3] == [int(recorded), 0, 0]
    assert _settle(did) == ("already_settled" if recorded else "awaiting_evidence")
    assert _final(did) == ("evidence_withdrawn" if recorded else "awaiting_evidence")
    assert _refunded(did) == "not_final"
    with fixture_db() as conn:
        for walker in ("ledger_fx_settle_pending", "ledger_fx_shares_settle_pending"):
            conn.execute(f"SELECT public.{walker}(1000)")
    _walk()  # the poster role's gated walker, with the switch on
    assert _final_rows(did) == before and _marker(did) is None
    if not recorded:
        answers = request.getfixturevalue("test_only_receipts_count_as_verified")
    answers("true")  # nothing else was missing
    assert _final(did) == "final" and _refunded(did) == "refund_recorded"


def test_only_three_functions_write_a_final_record_and_each_asks_for_the_verification():
    with fixture_db() as conn:
        text = {name: re.sub(r"--.*", "", src) for name, src in conn.execute(
            "SELECT proname, prosrc FROM pg_proc WHERE pronamespace = 'public'::regnamespace")}
    records = r"INSERT INTO public\.ledger_fx_(settlements|share_settlements|refund_settlements)\b"
    assert {n for n, src in text.items() if re.search(records, src)} == {
        "ledger_fx_settle", "ledger_fx_shares_settle", "ledger_fx_refund_settle"}
    for name, asks in [("ledger_fx_settle", "ledger_fx_line_usable"), ("ledger_fx_refund_settle", "ledger_fx_line_usable"),
                       ("ledger_fx_shares_settle", "ledger_fx_evidence_state"),
                       ("ledger_fx_evidence_state", "ledger_fx_line_usable"),
                       ("ledger_fx_line_usable", "ledger_fx_settlement_usable"), ("ledger_fx_settlement_usable", FUNCTION)]:
        assert f"public.{asks}(" in text[name], name
