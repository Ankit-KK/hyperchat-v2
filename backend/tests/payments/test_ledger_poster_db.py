"""The ledger poster on PostgreSQL, logged in as hyperchat_ledger_poster (migration 0087): a settled Razorpay donation
is posted exactly once, a re-run is a no-op, a PAY-15 refund is mirrored by the next pass, and the poster's role reads
no table and calls nothing but the pending walkers (the Stripe gate, 9101: test_ledger_stripe_switch_db)."""

import psycopg
import pytest

from app.ledger import poster
from tests.integration import db, requires_db
from tests.payments.test_accounting_db import _creator, _paid
from tests.payments.test_ledger_db import POSTER, _assert_mirrors_pay15, _entries, _refund

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]


def _pass() -> dict:
    with db(POSTER) as conn:  # a real login: LOGIN, peer-mapped in deploy, trust in CI
        return poster.run_pass(conn, batch=1000, max_batches=100)  # drains every pending donation of the suite


def test_the_poster_role_is_the_one_the_process_refuses_to_run_without():
    assert poster.ROLE == POSTER
    with db(POSTER) as conn:
        assert conn.execute("SELECT current_user, rolconnlimit, rolinherit FROM pg_roles "
                            "WHERE rolname = current_user").fetchone() == (POSTER, 1, False)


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


@pytest.mark.parametrize("sql", [
    "SELECT 1 FROM public.donations LIMIT 1",
    "SELECT 1 FROM public.ledger_entries LIMIT 1",
    "SELECT 1 FROM public.donation_reversals LIMIT 1",
    "SELECT 1 FROM public.agency_commission_accruals LIMIT 1",
    "SELECT 1 FROM public.ledger_payout_instructions LIMIT 1",
    "INSERT INTO public.ledger_entries (donation_id) VALUES (gen_random_uuid())",
    "SELECT public.ledger_post_donation(gen_random_uuid())",
    "SELECT public.agency_commission_post(gen_random_uuid())",
    "SELECT * FROM public.ledger_payout_shadow_build(gen_random_uuid(), now())",
])
def test_the_poster_role_reads_no_table_and_calls_only_the_walkers(sql):
    with db(POSTER) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(sql)


def test_another_role_cannot_run_a_pass():
    with db("hyperchat_worker") as conn, pytest.raises(PermissionError):
        poster.run_pass(conn, batch=1, max_batches=1)
