"""Migration 0150 on PostgreSQL: the batch check calculates each creator once, in one statement, after every earlier refusal.
That it answers as before is tests/payments/conftest.py's part: the existing tests of the check run with both."""

import importlib
import inspect

import psycopg
import pytest

from tests.integration import fixture_db, requires_db, set_accounting
from tests.payments.batch_check_before import COMPARED
from tests.payments.test_creator_debt_records_db import (  # noqa: F401 (_ready, new, owner: the fixtures)
    SHARES, _held_40, _ready, new, owner)
from tests.payments.test_creator_reserves_db import PROBLEM, _instead, _without
from tests.payments.test_ledger_held_funds_db import _problem
from tests.payments.test_ledger_payout_db import _admin, drop_alerts, rule  # noqa: F401 (the fixtures)
from tests.payments.test_payout_batches_db import _batch, _build, _close, _creator, _earn, _now, policy  # noqa: F401
from tests.stepup.test_stepup_db import guards_off

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active", "drop_alerts")]
FIXED = "COALESCE(p_amount, chosen.amount) AS amount"
LOOK = "SELECT true FROM fixed WHERE p_without IS NOT NULL"
CALLS = "public.test_calculations"


def _ask(batch: int, step: str = "approve") -> str | None:
    with fixture_db() as conn:
        return conn.execute("SELECT public.ledger_payout_batch_problem(%s, %s)", (batch, step)).fetchone()[0]


def test_every_compared_test_exists():
    for module, names in COMPARED.items():
        tests = importlib.import_module(f"tests.payments.{module}")
        assert len(set(names)) == len(names) and all(inspect.isfunction(getattr(tests, n, None)) for n in names), module


def test_the_check_sees_one_state():
    """Its answers come from one statement, and its later parts see the same state: that is what STABLE means here."""
    with fixture_db() as conn:
        assert conn.execute("SELECT provolatile FROM pg_proc WHERE oid = %s::regprocedure", (PROBLEM,)).fetchone()[0] == "s"


def test_an_earlier_refusal_calculates_nothing(policy):  # noqa: F811
    """Every calculation is an error here, so an answer shows that there was none."""
    sid, _ = _creator()
    batch = _batch(sid)
    left_out, _ = _creator(None)  # no payout account
    _earn(left_out)
    as_of = _now()
    assert _build(left_out, as_of)[0] == "instructed"
    _, empty = _close(as_of)
    with _instead(SHARES, _without("SELECT o.item_kind, o.item_id, o.worth,", "SELECT o.item_kind, o.item_id, o.worth + 1 / 0,")):
        assert (_ask(batch, "bogus"), _ask(-1), _ask(batch, "export")) == ("bad_request", "not_found", "not_manifested")
        assert _ask(batch) == "owner_unset"
        approver = _admin()
        policy(approver)
        with pytest.raises(psycopg.errors.DivisionByZero):
            _ask(batch)
        assert _ask(empty) == "nothing_to_pay"
        with fixture_db() as conn:
            conn.execute("UPDATE public.users SET is_active = false WHERE id = %s", (approver,))
        assert _ask(batch) == "owner_inactive"
        with fixture_db() as conn:
            conn.execute("UPDATE public.users SET is_active = true WHERE id = %s", (approver,))
        set_accounting("frozen")
        assert _ask(batch) == "blocks_present"
        set_accounting("active", "apply")
        with guards_off("ledger_payout_batches") as conn:
            conn.execute("UPDATE public.ledger_payout_batches SET built_at = now() - interval '4 days' WHERE id = %s", (batch,))
        assert _ask(batch) == "not_open"


@pytest.mark.parametrize("reserve,second", [("none", False), ("percentage", False), ("released", False), ("amount", True)])
def test_only_a_fixed_amount_needs_the_second_look(new, reserve, second):  # noqa: F811
    """The look with this batch's own payout is an error here."""
    c = new()
    c.don("a", 100)
    if reserve == "percentage":
        c.rate(40)
    elif reserve != "none":
        c.fix(40)
    if reserve == "released":
        c.fix(0)
    batch = c.batch()
    assert _problem(batch) is None
    with _instead(SHARES, _without(LOOK, "SELECT 1 / (0 * fixed.amount) = 0 FROM fixed WHERE p_without IS NOT NULL")):
        if second:
            with pytest.raises(psycopg.errors.DivisionByZero):
                _problem(batch)
        else:
            assert _problem(batch) is None


def test_each_creator_is_calculated_once_with_or_without_a_fixed_amount(new):  # noqa: F811
    plain, fixed = new(), new()
    fixed.don("f", 100)
    fixed.fix(40)
    plain.don("p", 100)
    as_of = _now()
    assert plain.build(as_of) == fixed.build(as_of) == "instructed"
    result, batch = _close(as_of)
    assert result == "closed"
    try:
        with fixture_db() as conn:
            conn.execute(f"CREATE SEQUENCE {CALLS}")
        with _instead(SHARES, _without(FIXED, f"COALESCE(p_amount, chosen.amount) + 0 * nextval('{CALLS}') AS amount")):
            assert _problem(batch) is None
        with fixture_db() as conn:
            assert conn.execute(f"SELECT last_value, is_called FROM {CALLS}").fetchone() == (2, True)
    finally:
        with fixture_db() as conn:
            conn.execute(f"DROP SEQUENCE IF EXISTS {CALLS}")


def test_without_the_included_donations_other_earnings_cover_one_that_is_disputed(new):  # noqa: F811
    c = new()
    c.don("a", 100)
    batch = c.batch()
    c.don("n", 100)
    assert _problem(batch) is None
    c.due("a", False)
    assert _problem(batch) == "balance_changed"
    with _instead(PROBLEM, _without("CASE WHEN v_gone THEN 'balance_changed' END", "NULL")):
        assert _problem(batch) is None


@pytest.mark.parametrize("function,old,changed", [
    (PROBLEM, "CASE WHEN v_smaller THEN 'reserve_smaller' END", "NULL"),
    (SHARES, "fixed.amount > 0)", "fixed.amount < 0)")], ids=["the answer", "the second look"])
def test_without_the_second_look_a_batch_shrinks_the_fixed_amount(new, function, old, changed):  # noqa: F811
    c = _held_40(new)
    batch = c.batch()
    c.don("n", 50)
    c.share("a", 70)
    assert _problem(batch) == "reserve_smaller"
    with _instead(function, _without(old, changed)):
        assert _problem(batch) is None
