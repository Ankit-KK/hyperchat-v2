"""The ledger poster on PostgreSQL, acting as hyperchat_ledger: a settled Razorpay donation is posted exactly once,
a re-run is a no-op, a PAY-15 refund is mirrored by the next pass, and the poster's role reads no table."""

import psycopg
import pytest

from app.ledger import poster
from tests.integration import requires_db
from tests.payments.test_accounting_db import _creator, _paid
from tests.payments.test_ledger_db import LEDGER, _assert_mirrors_pay15, _entries, _refund, as_role

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]


def _pass() -> dict:
    with as_role(LEDGER) as conn:
        return poster.run_pass(conn, batch=1000, max_batches=100)  # drains every pending donation of the suite


def test_a_settled_donation_is_posted_exactly_once_and_a_rerun_is_a_no_op():
    did, pid = _paid(_creator())
    assert _entries(did) == []
    first = _pass()
    assert first["ledger"]["posted"] >= 1
    rows = _entries(did)
    assert sorted(r[0] for r in rows) == ["creator_entitlement", "gross_recognized", "platform_allocation",
                                          "tds_withheld"]
    again = _pass()
    assert again["ledger"]["posted"] == 0 and again["agency_commission"]["posted"] == 0
    assert _entries(did) == rows
    _assert_mirrors_pay15(did)


def test_a_refund_after_recognition_is_mirrored_by_the_next_pass_once():
    did, pid = _paid(_creator())
    _pass()
    _refund(did, pid, 4000, [])
    assert _pass()["ledger"]["posted"] >= 1
    _assert_mirrors_pay15(did)
    rows = _entries(did)
    assert _pass()["ledger"]["posted"] == 0 and _entries(did) == rows


@pytest.mark.parametrize("rel", ["donations", "ledger_entries", "donation_reversals", "agency_commission_accruals",
                                 "ledger_payout_instructions"])
def test_the_poster_role_cannot_read_tables(rel):
    with as_role(LEDGER) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(f"SELECT 1 FROM public.{rel} LIMIT 1")


def test_another_role_cannot_run_a_pass():
    with as_role("hyperchat_worker") as conn, pytest.raises(PermissionError):
        poster.run_pass(conn, batch=1, max_batches=1)
