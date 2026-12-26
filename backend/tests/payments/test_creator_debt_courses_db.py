"""Migration 0125 on PostgreSQL, part 2 of test_creator_debt_records_db.py: longer courses, each as it is and then with one
rule taken out, which changes the answer. Fixed numbers in rupees; the creator's fee is 0 %."""

from contextlib import nullcontext

import psycopg
import pytest

from tests.integration import db, fixture_db, requires_db
from tests.payments.owner_records import NOTES, adjust
from tests.payments.test_creator_debt_records_db import (  # noqa: F401 (_ready, owner, new: the fixtures)
    PROBLEM, SHARES, Creator, _forty, _held_40, _owing, _ready, new, owner)
from tests.payments.test_creator_reserves_db import PROBLEM as BATCH_PROBLEM, RECORD as ADJUST, _count, _instead, _without
from tests.payments.test_ledger_db import LEDGER, as_role
from tests.payments.test_ledger_held_funds_db import _export_event, _problem
from tests.payments.test_ledger_payout_db import BUILD, drop_alerts, rule  # noqa: F401 (the fixtures)
from tests.payments.test_payout_batches_db import _close, _lines, _now, _prepare
from tests.stepup.test_stepup_db import guards_off, present

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active", "drop_alerts")]
BUILDER = "public.ledger_payout_shadow_build(uuid, timestamptz)"
DEBTS = "public.ledger_creator_debts(uuid, timestamptz, uuid[], bigint, boolean, boolean)"
UNMARKED = "public.ledger_reinstatement_unmarked(uuid)"


# ── the fixed amount ──

def test_a_batch_that_pays_the_rest_of_a_donation_is_refused_once_the_donation_is_rejected(new):
    """60 of a were paid before; the batch has the other 40. New money of the same amount does not take their place."""
    c = _held_40(new, pay=True)
    c.fix(0)
    batch = c.batch()
    c.don("n", 40)
    assert _problem(batch) is None
    c.mod("a", False)
    assert _problem(batch) == "balance_changed"
    with _instead(BATCH_PROBLEM, _without("AND h.change_inr_paise > 0", "AND false")):
        assert _problem(batch) is None


@pytest.mark.parametrize("first,old,changed", [
    ("a payout", "GREATEST(o.not_back + GREATEST(-o.rest, 0) -", "GREATEST(GREATEST(-o.rest, 0) -"),
    ("the return", "- o.held END, 0)", "END, 0)")], ids=["kept from payout to payout", "what is held of it stays returned"])
def test_a_loss_that_comes_back_fills_the_fixed_amount_also_with_a_payout_in_between(new, first, old, changed):
    def course() -> tuple:
        c = new()
        c.don("A", 100)
        c.fix(40)
        c.don("N", 60)
        assert c.pay() == 120
        c.share("N", 30)
        assert c.money() == (10, 0, 0)
        c.don("P", 5)
        assert c.pay() == 5
        for step in (("a payout", "the return") if first == "a payout" else ("the return", "a payout")):
            if step == "the return":
                c.share("N", 60)
            else:
                c.don("Q", 5)
                assert c.pay() == 5
        return c.money()
    assert course() == (40, 0, 0)
    with _instead(SHARES, _without(old, changed)):
        assert course() == (10, 0, 30)


# ── the time of a payout and of a write-off ──

@pytest.mark.parametrize("started", [False, True], ids=["after reading", "the start of the transaction"])
def test_a_payout_has_the_time_after_everything_it_has_read(new, started):
    """The transaction starts, then a loss, a rejection and new money are committed, then it calculates. The amount is the
    one of the period; the notes and the checks know everything."""
    c = new()
    c.don("F", 100)
    assert c.pay() == 100
    c.don("N", 10)
    with _instead(BUILDER, _without("clock_timestamp())", "now())")) if started else nullcontext():
        with as_role(LEDGER) as conn:
            conn.execute("BEGIN")
            start, = conn.execute("SELECT now()").fetchone()
            c.share("F", 60)
            c.don("D", 40)
            c.mod("D", False)
            c.don("P", 100)
            outcome, _ = conn.execute(BUILD, (c.sid, start)).fetchone()
            conn.execute("COMMIT")
    result, batch = _close(start)
    assert (outcome, result) == ("instructed", "closed") and _problem(batch) is None
    _export_event(batch)
    assert c.stands() == (60, {("D", "F"): 30}, "records_differ" if started else None)


@pytest.mark.parametrize("started", [False, True], ids=["after reading", "the start of the transaction"])
def test_a_write_off_has_the_time_after_everything_it_has_read(new, started):
    c = new()
    c.don("F", 100)
    assert c.pay() == 100
    with _instead(ADJUST, _without("COALESCE(p_recorded_at, clock_timestamp())", "COALESCE(p_recorded_at, now())")
                  ) if started else nullcontext():
        assert adjust(c.owner, c.sid, "write_off", 4000, before=lambda _: c.share("F", 60))["result"] == "recorded"
    assert c.money() == (0, 0, 0) and c.stop() == ("written_off_too_much" if started else None)


# ── which debt is made smaller first ──

def _credit(c: Creator) -> None:
    c.don("D", 40)
    c.adj("X", -10)
    c.adj("Z", -20)
    c.adj("C", 10, of="Z")
    c.mod("D", False)


def _written_off(c: Creator) -> None:
    c.don("D", 20)
    c.adj("X", -10)
    c.adj("Z", -50)
    c.write_off("W", 40)
    c.mod("D", False)


def _whole_debts(text: str) -> str:
    """The parts of a write-off are measured without what is covered."""
    return _without("COALESCE(sum(q.o_owed - q.o_covered) OVER", "COALESCE(sum(q.o_owed) OVER")(
        _without("q.o_owed - q.o_covered AS owed", "q.o_owed AS owed")(text))


OWN_DEBT_FIRST = {
    "a credit": (_credit, DEBTS, _without("j.undoes_id::text AS id, u.net AS amount",
                                          "j.undoes_id::text AS id, 0::bigint AS amount")),
    "a write-off": (_written_off, DEBTS, _without("SELECT v.kind, v.id, v.amount", "SELECT v.kind, v.id, 0::bigint")),
    "only what is not covered": (_written_off, ADJUST, _whole_debts)}


@pytest.mark.parametrize("course,function,change", OWN_DEBT_FIRST.values(), ids=OWN_DEBT_FIRST)
def test_a_credit_or_a_write_off_makes_its_own_debt_smaller_first(new, course, function, change):
    c = new()
    course(c)
    assert c.stands() == (-20, {("D", "X"): 10, ("D", "Z"): 10}, None)
    c = new()
    with _instead(function, change):
        course(c)
        assert c.notes() == {("D", "Z"): 20}


def test_a_lost_dispute_and_then_a_rejection_of_a_paid_donation_is_a_debt_that_explains_itself(new):
    c = new()
    c.don("D", 20)
    assert c.pay() == 20
    c.share("D", 0)
    c.mod("D", False)
    assert c.stands() == (-20, {}, None) and c.build() == "carried_forward"
    with _instead(DEBTS, _without("THEN LEAST(n.net, 0) ELSE n.net END", "THEN 0 ELSE n.net END")):
        assert c.stop() == "debt_not_explained"


# ── a line voided by hand ──

def _expire(c: Creator, batch: int) -> None:
    assert _prepare(_now())[0] >= 1


def _reject(c: Creator, batch: int, voided: int = 0) -> None:
    reason = "test: not this batch"
    with db() as conn, conn.transaction():
        present(conn, c.owner, "payout.batch.reject", f"payout-batch:{batch}", {"reason": reason})
        assert conn.execute("SELECT o_result, o_voided FROM public.ledger_payout_batch_reject(%s, %s)", (batch, reason)
                            ).fetchone() == ("rejected", voided)


@pytest.mark.parametrize("event,end,function", [("expired", _expire, "public.ledger_payout_walk_prepare(timestamptz)"),
                                                ("rejected", _reject, "public.ledger_payout_batch_reject(bigint, text)")],
                         ids=["expired", "rejected"])
def test_a_batch_whose_line_was_voided_by_hand_still_ends(new, event, end, function):
    c = new()
    c.don("a", 100)
    batch = c.batch()
    c.void(-1)
    with guards_off("ledger_payout_batches") as conn:  # past its approval window
        conn.execute("UPDATE public.ledger_payout_batches SET built_at = now() - interval '4 days' WHERE id = %s", (batch,))
    with _instead(function, _without("ON CONFLICT (instruction_id) DO NOTHING", "")):
        with pytest.raises(psycopg.errors.UniqueViolation):
            end(c, batch)
    end(c, batch)
    with fixture_db() as conn:
        assert conn.execute("SELECT array_agg(event) FROM public.ledger_payout_batch_events WHERE batch_id = %s", (batch,)
                            ).fetchone()[0] == [event]
        assert conn.execute("SELECT count(*) FROM public.ledger_payout_instruction_voids WHERE instruction_id = %s",
                            (c.paid[-1],)).fetchone()[0] == 1
    assert c.pay() == 100  # owed again, once


@pytest.mark.parametrize("end", ["expired", "rejected"])
def test_a_debt_is_taken_off_once_although_the_first_batch_ends_unpaid(new, end):
    """40 owed and 100 new: 60, in the batch that ends and in the next one. After that nothing is owed any more."""
    c = _owing(new, 40)
    c.don("N", 100)
    batch = c.batch()
    assert _lines(batch)[c.sid][0] == 6000
    if end == "expired":
        with guards_off("ledger_payout_batches") as conn:
            conn.execute("UPDATE public.ledger_payout_batches SET built_at = now() - interval '4 days' WHERE id = %s", (batch,))
        _expire(c, batch)
    else:
        _reject(c, batch, voided=1)
    assert c.money() == (0, 0, 60) and c.pay() == 60
    c.don("O", 10)
    assert c.pay() == 10


@pytest.mark.parametrize("worth,today", [(60, 0), (80, 20)])
def test_after_a_refused_batch_for_a_past_period_is_rejected_today_pays_what_is_left(new, worth, today):
    c = _forty(new)
    sunday = c.now()
    assert c.build(sunday) == "instructed"
    batch = _close(sunday)[1]
    c.share("F", worth)
    assert _problem(batch) == "balance_changed"
    _reject(c, batch, voided=1)
    assert c.money() == (0, 0, today)
    if today:
        assert c.pay() == today
    else:
        assert c.build() == "nothing_payable"


# ── what the calculation stores ──

def test_what_the_calculation_stores_is_never_changed_or_removed(new):
    c = _owing(new)
    c.don("D", 40)
    c.mod("D", False)
    assert c.notes() == {("D", "X"): 40}
    for table, column in (("ledger_payout_instruction_shares", "change_inr_paise"), (NOTES[0], "mark_no"),
                          (NOTES[1], "amount_inr_paise")):
        rows, update = _count(table), f"UPDATE public.{table} SET {column} = {column}"
        assert rows > 0
        for sql in (update, f"DELETE FROM public.{table}", f"TRUNCATE public.{table} CASCADE"):
            with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
                conn.execute(sql)  # the schema owner itself
        assert _count(table) == rows
        with guards_off(table) as conn:  # it is the trigger that refuses
            assert conn.execute(update).rowcount == rows


# ── the two safety nets of the calculation ──

def test_shares_that_do_not_add_up_are_never_stored(new):
    c = new()
    c.don("a", 100)
    with _instead(SHARES, _without("(o.rest - o.held)::bigint", "(o.rest - o.held + 1)::bigint")):
        assert c.build() == "evaluation_failed"
        with _instead(BUILDER, _without("RAISE EXCEPTION 'the shares do not add up to the payout and the reserve';", "NULL;")):
            assert c.build() == "instructed"


def test_facts_that_keep_changing_end_the_calculation_and_the_write_off(new):
    c = _owing(new)
    always = ("CREATE OR REPLACE FUNCTION public.ledger_reinstatement_unmarked(p_streamer uuid) RETURNS boolean LANGUAGE sql "
              "STABLE SET search_path = pg_catalog, pg_temp AS $$ SELECT true $$")
    with _instead(UNMARKED, lambda _: always):
        assert c.build() == "evaluation_failed"
        with pytest.raises(psycopg.errors.RaiseException, match="keep changing"):
            c.write_off("w", 50)
        assert c.lines() == 0 and _count(NOTES[0]) == 0
    assert c.build() == "carried_forward"
