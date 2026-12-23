"""0122 on PostgreSQL: a bank receipt somebody typed in is not a verified one (owner, 2026-12-23: "Keep donations unsettled
when verification is incomplete or contradictory."). The first tests run on the migration as it is, without the stand-in;
the last ones need it (tests.payments.receipt_standin) to show what the settlement rule does with an answer."""

import psycopg
import pytest

from tests.integration import db, fixture_db, requires_db
from tests.payments.receipt_standin import FUNCTION, installed, pinned, standin_sql, \
    test_only_receipts_count_as_verified  # noqa: F401 (the fixture)
from tests.payments.test_ledger_db import ROLES, as_role
from tests.payments.test_ledger_fx_evidence_db import (INR, _donation, _row, _settled, _unsettled, _walk,  # noqa: F401
                                                       _withdrawn)
from tests.payments.test_ledger_fx_settlement_db import _alerts, _clean_fx  # noqa: F401 (autouse fixture)
from tests.payments.test_ledger_fx_shares_db import _blocks, _clean_shares, _final, _net  # noqa: F401 (autouse fixture)
from tests.payments.test_ledger_settlement_db import (_bank_receipt, _clean, _line, _recon, _ref, _synced,  # noqa: F401
                                                      importer)
from tests.payments.test_payout_batches_db import gate_open  # noqa: F401 (autouse fixture)
from tests.stepup.test_stepup_db import verifier  # noqa: F401 (importer's fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
NET = INR - 2360  # what the bank must have received for `_row`
ASK = f"SELECT public.{FUNCTION}(%s)"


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


def test_a_receipt_recorded_with_the_owners_passkey_is_not_a_verified_one(importer):  # noqa: F811
    """9018: the passkey names what was recorded; verifying stored bank evidence is a later step."""
    sid, did, pid, ref = _donation()
    before = _net(did)
    _synced([_row(ref, pid)], receipt=False)
    got = importer.receipt(settlement_ref=ref, reference=_ref("BANK"), amount=NET)
    assert got["result"] == "recorded" and _recon("razorpay", ref)[0][1:] == ("matched", NET, NET, 0)
    with fixture_db() as conn:
        assert conn.execute(ASK, (got["receipt_id"],)).fetchone() == (False,)
    _walk()
    _unsettled(sid, did, before)


@pytest.mark.parametrize("role", [r for r in ROLES if r != "public"])
def test_no_runtime_role_can_ask_replace_or_write_what_decides_it(role):
    _, _, pid, ref = _donation()
    _synced([_row(ref, pid)])
    for sql in (ASK.replace("%s", "1"), standin_sql("true"), f"DROP FUNCTION public.{FUNCTION}(bigint)",
                f"ALTER FUNCTION public.{FUNCTION}(bigint) OWNER TO {role}",
                "UPDATE public.ledger_settlement_receipts SET note = 'verified'",
                # the application may ask for this one (9018): without the owner's passkey it records nothing
                *([] if role == "hyperchat_app" else [
                    "SELECT public.ledger_settlement_receipt_record('razorpay', 'bank_credit', 'setl_x', 'UTRX', 'INR', "
                    "1, current_date, NULL, NULL, NULL, '[]')"])):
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
    first, second = (_bank_receipt(settlement_ref=ref, amount=a) for a in (500000, 359941))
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
    first, second = (_bank_receipt(settlement_ref=ref, amount=a) for a in (NET - 5000, 5000))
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
    old = _bank_receipt(settlement_ref=ref, amount=NET)
    new = _bank_receipt(settlement_ref=ref, amount=NET, supersedes=old)
    test_only_receipts_count_as_verified(f"p_receipt = {old}")
    _unsettled(sid, did, before)  # the verification of the old one does not pass to the new one
    test_only_receipts_count_as_verified(f"p_receipt = {new}")
    assert _final(did) == "final"


def test_a_verification_that_ends_after_the_final_rate_holds_the_account(test_only_receipts_count_as_verified):  # noqa: F811
    sid, did, _, _ = _settled()
    test_only_receipts_count_as_verified("false")
    _withdrawn(sid, did)
