"""0155 on PostgreSQL: the HyperChat hold shown for a settlement line's donation. Every expected value is written out;
none is taken from the functions the read asks. Synthetic rows only."""

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tests.agency.test_agency_commission_accrual_db import accrue, seed_rate
from tests.agency.test_agency_commission_rates_db import affiliation
from tests.agency.test_agency_portal_db import portal  # noqa: F401 (the fixture)
from tests.integration import fixture_db, requires_db
from tests.payments.receipt_standin import test_only_receipts_count_as_verified  # noqa: F401 (the fixture)
from tests.payments.test_ledger_creator_fee_read_db import _signed_in_admin
from tests.payments.test_ledger_fx_settlement_db import _clean_fx, _rzp_usd, _settled_line  # noqa: F401
from tests.payments.test_ledger_fx_shares_db import _clean_shares  # noqa: F401
from tests.payments.test_ledger_held_funds_db import (_clean_held, _export_event, _moderate, _one, _sync,  # noqa: F401
                                                      started)
from tests.payments.test_ledger_payout_db import _admin, _build, _now
from tests.payments.test_ledger_settlement_db import _clean, _line, _ref, importer  # noqa: F401 (fixtures)
from tests.payments.test_payout_batches_db import _close, _creator, confirmed, gate_open  # noqa: F401 (the two fixtures)
from tests.payments.test_payout_fence_db import _dispute
from tests.stepup.test_stepup_db import verifier  # noqa: F401 (importer's fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active", "gate_open",
                                                   "test_only_receipts_count_as_verified")]
READ = "SELECT o_result, o_data FROM public.ledger_admin_settlement_lines(%s, 'razorpay', 'setl_TEST1', 200, 0)"
NOT_APPROVED = ("donation", "donation_not_approved")
COMMISSION_BLOCKED = ("agency_commission", "donation_not_approved")


def _hold(did: str, conn=None) -> tuple[str, list]:
    """(status, [(scope, reason)]) of the one line of this donation."""
    if conn is None:
        with fixture_db() as own:
            return _hold(did, own)
    result, data = conn.execute(READ, (_signed_in_admin(),)).fetchone()
    assert result == "ok"
    (hold,) = [x["hyperchat_hold"] for x in data["lines"] if x["hyperchat_hold"].get("donation_id") == did]
    assert all(set(r) == {"source", "scope", "reason", "since"} and r["source"] == "hyperchat" for r in hold["reasons"])
    return hold["status"], [(r["scope"], r["reason"]) for r in hold["reasons"]]


def _settled(importer, pid: str) -> None:  # noqa: F811
    assert importer([_line(_ref("pay_"), pid, 10000)])[0]["result"] == "imported"


def _partnership(portal, name: str, active: bool) -> str:  # noqa: F811
    """A creator with an agency rate; `active`: as agency_affiliation_activate records it."""
    since = datetime.now(UTC) - timedelta(days=2)
    aff, sid = affiliation(portal, name)
    seed_rate(aff, 500, since)
    if active:
        with fixture_db() as conn:
            conn.execute("UPDATE public.agency_affiliations SET state = 'active', activated_at = %s, activated_by = %s "
                         "WHERE id = %s", (since, _admin(), aff))
    return sid


@pytest.mark.parametrize("moderation, shown", [
    ("approved", ("not_held", [])), ("auto_approved", ("not_held", [])),
    ("pending", ("held", [NOT_APPROVED])), ("rejected", ("held", [NOT_APPROVED]))])
def test_a_donation_without_agency_commission_is_held_only_while_it_is_not_approved(importer, moderation, shown):  # noqa: F811
    did, pid = _one(_creator()[0], moderation=moderation)
    _settled(importer, pid)
    assert _hold(did) == shown


def test_a_donation_rejected_after_its_payout_was_exported_is_not_held(importer):  # noqa: F811
    sid, _ = _creator()
    did, pid = _one(sid)
    _settled(importer, pid)
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    _, batch = _close(as_of)
    _moderate(did, "rejected")
    assert _hold(did) == ("held", [NOT_APPROVED])  # instructed, not exported: the money has not left
    _export_event(batch)
    assert _hold(did) == ("not_held", [])


def test_the_commission_of_a_rejected_donation_stays_blocked_after_the_export(importer, portal):  # noqa: F811
    """The donation itself is no longer withheld; what the agency gets for it still is."""
    aff, _ = affiliation(portal, "hold-exported")
    sid, _ = _creator()
    did, pid = _one(sid)
    with fixture_db() as conn:  # TEST-ONLY: an accrual written by the owner, for a creator with a payout account
        conn.execute("INSERT INTO public.agency_commission_accruals (donation_id, affiliation_id, agency_id, streamer_id, "
                     "currency, rate_bp, fee_bp, applied_bp, amount_minor, amount_inr_paise, state, ledger_entry_id) "
                     "SELECT %s, a.id, a.agency_id, %s, 'INR', 300, 1100, 300, 300, 300, 'accrued', (SELECT "
                     "COALESCE(max(ledger_entry_id), 0) + 900000000 FROM public.agency_commission_accruals) "
                     "FROM public.agency_affiliations a WHERE a.id = %s", (did, sid, aff))
    _settled(importer, pid)
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    _, batch = _close(as_of)
    assert _hold(did) == ("not_held", [])
    _export_event(batch)
    _moderate(did, "rejected")
    assert _hold(did) == ("held", [COMMISSION_BLOCKED])


def test_a_donation_the_payout_rule_does_not_answer_for_is_held(importer):  # noqa: F811
    did, pid = _one(_creator()[0])
    _settled(importer, pid)
    with fixture_db() as conn, conn.transaction(force_rollback=True):  # TEST-ONLY: outside the rule's as-of time
        conn.execute("ALTER TABLE public.ledger_entries DISABLE TRIGGER ledger_entries_append_only")
        conn.execute("UPDATE public.ledger_entries SET posted_at = now() + interval '1 day' WHERE donation_id = %s", (did,))
        assert _hold(did, conn) == ("held", [("donation", "withheld_by_payout_rule")])


def test_money_in_the_held_account_is_held_until_it_was_moved_back(started, importer):  # noqa: F811
    did, pid = _one(_creator()[0])
    _settled(importer, pid)
    _moderate(did, "rejected")
    assert _sync(did) == "moved_to_held" and _hold(did) == ("held", [NOT_APPROVED])
    _moderate(did, "approved")
    assert _hold(did) == ("held", [NOT_APPROVED])
    assert _sync(did) == "moved_back" and _hold(did) == ("not_held", [])


def test_a_foreign_donation_without_its_final_rate_is_held_by_the_payout_rule(importer):  # noqa: F811
    did, pid = _rzp_usd(_creator()[0])
    assert importer([_line(_ref("pay_"), pid, 890740, settled=False)])[0]["result"] == "imported"
    assert _hold(did) == ("held", [("donation", "withheld_by_payout_rule")])


@pytest.mark.parametrize("active, moderation, shown", [
    (True, "approved", ("not_held", [])),
    (False, "approved", ("held", [("agency_commission", "affiliation_not_active")])),
    (True, "rejected", ("held", [NOT_APPROVED, COMMISSION_BLOCKED]))])
def test_a_commission_on_hold_is_shown_with_its_own_reason(importer, portal, active, moderation, shown):  # noqa: F811
    did, pid = _one(_partnership(portal, f"hold-{active}-{moderation}".lower(), active))
    assert accrue(did) == ("accrued" if active else "on_hold")
    _settled(importer, pid)
    _moderate(did, moderation)
    assert _hold(did) == shown


def test_a_commission_entry_without_its_accrual_is_named_never_shown_as_not_held(importer):  # noqa: F811
    did, pid = _one(_creator()[0])
    _settled(importer, pid)
    assert _hold(did) == ("not_held", [])
    with fixture_db() as conn, conn.transaction(force_rollback=True):  # TEST-ONLY: no writer leaves this behind
        conn.execute("INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, "
                     "amount_minor, amount_inr_paise, provider, account, provider_payment_id, source_version, "
                     "agreement_id, rate_bp, rule_digest) SELECT donation_id, streamer_id, 'agency_commission_accrued', "
                     "'commission', currency, 500, 500, provider, account, provider_payment_id, 0, %s, 500, rule_digest "
                     "FROM public.ledger_entries WHERE donation_id = %s AND entry_kind = 'gross_recognized'",
                     (uuid.uuid4(), did))
        assert _hold(did, conn) == ("held", [("agency_commission", "commission_record_missing")])


def test_a_hold_of_the_whole_account_is_shown_whichever_donation_caused_it(importer):  # noqa: F811
    sid, _ = _creator()
    did, pid = _one(sid)
    _settled(importer, pid)
    cause, other = _rzp_usd(sid)
    assert _hold(did) == ("not_held", [])
    _settled_line(importer, other, 891500)
    _settled_line(importer, other, 891000)  # two settled lines that disagree
    assert _hold(did) == ("held", [("creator", "fx_unreconciled")])
    with fixture_db() as conn:  # the read of this settlement never names the donation that caused it
        assert cause not in json.dumps(conn.execute(READ, (_signed_in_admin(),)).fetchone()[1])


def test_a_stop_by_another_donation_is_shown_without_naming_it(importer):  # noqa: F811
    sid, _ = _creator()
    (did, pid), (disputed, other) = _one(sid), _one(sid)
    assert importer([_line(_ref("pay_"), pid, 10000), _line(_ref("pay_"), other, 10000)])[0]["result"] == "imported"
    with fixture_db() as conn:
        _dispute(conn, disputed, other)
    status, reasons = _hold(disputed)
    assert status == "held" and ("donation", "chargeback_open") in reasons
    assert ("creator", "stopped_by_another_donation") not in reasons  # its own dispute is not another donation's
    assert _hold(did) == ("held", [("creator", "stopped_by_another_donation")])
    with fixture_db() as conn:  # the line of the first donation names neither the other one nor its reason
        lines = conn.execute(READ, (_signed_in_admin(),)).fetchone()[1]["lines"]
    line = json.dumps(next(x for x in lines if x["provider_payment_id"] == pid))
    assert disputed not in line and "chargeback" not in line


def test_a_stop_of_one_creator_is_not_shown_on_anothers_line(importer):  # noqa: F811
    (did, pid), (disputed, other) = _one(_creator()[0]), _one(_creator()[0])
    assert importer([_line(_ref("pay_"), pid, 10000), _line(_ref("pay_"), other, 10000)])[0]["result"] == "imported"
    with fixture_db() as conn:
        _dispute(conn, disputed, other)
    assert _hold(disputed)[0] == "held"
    assert _hold(did) == ("not_held", [])
