"""Migration 0111 (gate P-9 item 5, Q-72): hyperchat_readonly may run the two payout calculation functions. The
owner's conditions, each proven here: both are strictly read-only, the role sees nothing its own SELECT rights do not
already give it, and it can create no payout instruction. That no other role gains anything, over every role, function
and table: database/tests/test_migrations.py."""

import os
from contextlib import contextmanager

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from tests.integration import db, fixture_db, requires_db, target
from tests.payments.test_accounting_db import _creator
from tests.payments.test_ledger_db import _paid_in, _post

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
READER = "hyperchat_readonly"
FIGURES = "SELECT to_jsonb(f) FROM public.ledger_payout_figures(%s, now()) f"
# every relation ledger_payout_figures reads (0075); nothing in it is new to the role
SOURCES = ("ledger_payout_rules", "ledger_entries", "donations", "donation_reversals", "ledger_adjustments",
           "ledger_payout_instructions", "ledger_payout_instruction_voids")
DENIED = psycopg.errors.InsufficientPrivilege


@contextmanager
def _rolled_back():
    """One transaction of the test cluster's admin that is always rolled back: it can change a rule or a grant and
    then act as the reader, and leaves nothing behind."""
    conn = psycopg.connect(make_conninfo(os.environ["HYPERCHAT_TEST_VERIFY_ADMIN"], dbname=target()[0]))
    try:
        yield conn
    finally:
        conn.rollback()
        conn.close()


def _earning() -> str:
    sid = _creator()
    did, _ = _paid_in(sid, "1000.00", "1000.00", "INR")
    assert _post(did) == "recognized"
    return sid


def _reserve(conn) -> None:
    """A 10 % reserve in force, so that the figures call the rounding rule (ledger_rule_tds) as well."""
    conn.execute("INSERT INTO public.ledger_payout_rules (provider, payable, requires_funds_control, holdback_days, "
                 "reserve_bp, reserve_days, effective_from, reason) VALUES ('razorpay', true, false, 0, 1000, 30, "
                 "now(), 'test: a reserve for 0111')")


def test_the_reader_gets_the_owners_figure_in_a_read_only_transaction():
    """The same numbers as the owner's call, the rounding rule included, where PostgreSQL itself refuses any write."""
    sid = _earning()
    with _rolled_back() as conn:
        _reserve(conn)
        owner = conn.execute(FIGURES, (sid,)).fetchone()[0]
        conn.execute(f"SET LOCAL ROLE {READER}")
        conn.execute("SET TRANSACTION READ ONLY")
        assert conn.execute("SELECT current_user, current_setting('transaction_read_only')").fetchone() == (READER, "on")
        assert conn.execute(FIGURES, (sid,)).fetchone()[0] == owner
        assert owner["o_eligible_net"] == 89000 and owner["o_reserved"] == 8900 and owner["o_balance"] == 80100
    with db(READER) as conn:  # its own login, not only SET ROLE
        assert conn.execute(FIGURES, (sid,)).fetchone()[0]["o_balance"] == 89000


def test_both_run_with_the_callers_rights_and_neither_may_write():
    with fixture_db() as conn:
        rows = dict(conn.execute("SELECT proname, (prosecdef, provolatile)::text FROM pg_proc WHERE proname IN "
                                 "('ledger_payout_figures', 'ledger_rule_tds') AND pronamespace = "
                                 "'public'::regnamespace").fetchall())
    assert rows == {"ledger_payout_figures": "(f,s)", "ledger_rule_tds": "(f,i)"}  # no definer; STABLE, IMMUTABLE


@pytest.mark.parametrize("table", SOURCES)
def test_the_figure_shows_only_what_the_reader_may_already_select(table):
    """The reader may read every source itself, and without that right the function gives it nothing either."""
    sid = _earning()
    with _rolled_back() as conn:
        assert conn.execute("SELECT has_table_privilege(%s, %s, 'SELECT')", (READER, f"public.{table}")).fetchone()[0]
        conn.execute(f"REVOKE SELECT ON public.{table} FROM {READER}")
        conn.execute(f"SET LOCAL ROLE {READER}")
        with pytest.raises(DENIED, match=f"(?m)for table {table}$"):
            conn.execute(FIGURES, (sid,))


def test_the_reader_can_create_no_payout_instruction():
    """Neither through a function (every ledger_payout_* one but the figures) nor by writing a payout table."""
    sid = _earning()
    with fixture_db() as conn:
        held = dict(conn.execute(
            "SELECT p.proname, (p.prosecdef, p.provolatile)::text FROM pg_proc p WHERE "
            "p.pronamespace = 'public'::regnamespace AND p.proname LIKE "
            "'ledger%%' AND has_function_privilege(%s, p.oid, 'EXECUTE')", (READER,)).fetchall())
        tables = [r[0] for r in conn.execute(
            "SELECT c.relname FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' "
            "AND c.relname LIKE 'ledger%'").fetchall()]
        before = conn.execute("SELECT count(*) FROM public.ledger_payout_instructions").fetchone()
    assert held == {  # each with the caller's rights (f), and each a read: STABLE (s) or IMMUTABLE (i), never VOLATILE
        "ledger_payout_figures": "(f,s)", "ledger_rule_tds": "(f,i)",
        "ledger_payout_donations": "(f,s)", "ledger_payout_exported": "(f,s)",  # 0123: what the figures call
        "ledger_payout_shares": "(f,s)", "ledger_donation_arrived": "(f,s)", "ledger_creator_reserve_steps": "(f,s)"}  # 0125
    assert {"ledger_payout_instructions", "ledger_payout_batches"} <= set(tables)
    with db(READER) as conn:
        conn.execute("SET default_transaction_read_only = off")  # the missing right refuses, not the role's default
        for sql, args in (("SELECT public.ledger_payout_shadow_build(%s, now())", (sid,)),
                          ("SELECT public.ledger_payout_batch_close(now())", ()),
                          ("INSERT INTO public.ledger_payout_instructions (streamer_id, as_of, outcome, block_reason) "
                           "VALUES (%s, now(), 'blocked', 'evaluation_failed')", (sid,))):
            with pytest.raises(DENIED):
                conn.execute(sql, args)
        for table in tables:
            assert not conn.execute("SELECT has_table_privilege(%s, 'INSERT, UPDATE, DELETE, TRUNCATE')",
                                    (f"public.{table}",)).fetchone()[0], table
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.ledger_payout_instructions").fetchone() == before
