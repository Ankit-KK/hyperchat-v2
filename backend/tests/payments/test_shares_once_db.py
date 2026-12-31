"""Migration 0150 on PostgreSQL: one calculation says what a creator's fixed amount holds without a payout and with it. Every row
is compared with the function as it was (shares_before.py), and the amounts of each course are also expected by number, in
rupees; the creator's fee is 0 %."""

import pytest

from tests.integration import db, fixture_db, requires_db
from tests.payments import shares_before as old
from tests.payments.test_creator_debt_records_db import (  # noqa: F401 (_ready, new, owner: the fixtures)
    SHARES, _held_40, _ready, new, owner)
from tests.payments.test_creator_reserves_db import _instead, _without
from tests.payments.test_ledger_payout_db import drop_alerts, rule  # noqa: F401 (the fixtures)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active", "drop_alerts", "before")]
COLUMNS = ("o_item_kind, o_item_id, o_worth, o_counted, o_settled, o_change, o_held, o_creator_rate, o_provider_rate, "
           "o_not_back, o_due, o_withheld, o_retained, o_fee_bp, o_free, o_by_rates, o_by_amount, o_left")
NOW = "public.ledger_payout_shares"
ARGS = "(%(sid)s, clock.at, %(without)s, %(amount)s)"


@pytest.fixture
def before():
    with old.installed():
        yield


def _same(c) -> None:
    """Every row and column, both directions, for each payout left out and each amount the owner may look at."""
    with fixture_db() as conn, conn.transaction():
        ids = [i for i, in conn.execute("SELECT id FROM public.ledger_payout_instructions WHERE streamer_id = %s", (c.sid,))]
        fixed = (conn.execute("SELECT amount_inr_paise FROM public.ledger_creator_reserve_events WHERE streamer_id = %s AND "
                              "kind = 'amount' ORDER BY entry_no DESC LIMIT 1", (c.sid,)).fetchone() or (None,))[0] or 0
        for without in (None, *ids):
            for amount in (None, 0, 2500, 30000):
                values = {"sid": c.sid, "without": without, "amount": amount}
                rows = {name: conn.execute(f"SELECT {COLUMNS} FROM (SELECT now() AS at) clock CROSS JOIN LATERAL {name}{ARGS} "
                                           "ORDER BY o_item_kind, o_item_id", values).fetchall() for name in (NOW, old.BEFORE)}
                assert rows[NOW] == rows[old.BEFORE], values
                both = {x for x, in conn.execute("SELECT o_by_amount_with FROM (SELECT now() AS at) clock CROSS JOIN LATERAL "
                                                 f"{NOW}{ARGS}", values)}
                looked = without is not None and (fixed if amount is None else amount) > 0
                was = {x for x, in conn.execute(f"SELECT o_by_amount FROM (SELECT now() AS at) clock CROSS JOIN LATERAL "
                                                f"{old.BEFORE}{ARGS}", {**values, "without": None})}
                assert both == (was if looked else {None} if rows[NOW] else set()), values


def _holds(c) -> tuple[int, int | None]:
    """What the fixed amount holds without the newest payout, and with it."""
    _same(c)
    with db("hyperchat_readonly") as conn:
        rows = conn.execute(f"SELECT DISTINCT o_by_amount, o_by_amount_with FROM {NOW}(%s, clock_timestamp(), %s, NULL)",
                            (c.sid, c.paid[-1])).fetchall()
    assert len(rows) == 1
    return rows[0][0] // 100, rows[0][1] and rows[0][1] // 100


# ── courses with fixed numbers: (without the newest payout, with it) ──

def _a_loss_after_the_batch(new):
    c = _held_40(new)
    c.batch()
    assert _holds(c) == (40, 40)
    c.don("n", 50)  # later earnings never fill it
    c.share("a", 70)
    return c  # without: 70 are there for the 40. With: 60 of the 70 are paid


def _a_percentage_and_a_loss(new):
    c = new()
    c.rate(10)
    c.don("a", 100)
    c.fix(40)
    c.batch()
    assert _holds(c) == (40, 40)
    c.share("a", 70)
    return c  # with: 50 are paid, 7 of the other 20 belong to the percentage


def _a_loss_covered_by_later_earnings(new):
    c = _held_40(new, pay=True)
    c.share("a", 30)
    c.don("n", 60)
    c.batch()
    assert _holds(c) == (0, 0)
    c.share("a", 80)
    return c  # 60 of the 80 were paid out; the later earnings that covered the loss do not stay in the fixed amount


def _a_later_donation_lost_and_back(new):
    c = new()
    c.don("A", 100)
    c.fix(40)
    c.don("N", 60)
    assert c.pay() == 120
    c.share("N", 30)
    c.don("P", 5)
    c.batch()
    assert _holds(c) == (10, 10)
    c.share("N", 60)
    return c


def _two_donations(new):
    c = new()
    c.don("a", 100)
    c.don("b", 100)
    c.fix(150)
    c.batch()
    return c


COURSES = {"loss": (_a_loss_after_the_batch, (40, 10)), "percentage": (_a_percentage_and_a_loss, (40, 13)),
           "shortfall": (_a_loss_covered_by_later_earnings, (20, 20)), "back": (_a_later_donation_lost_and_back, (40, 40)),
           "two": (_two_donations, (150, 150))}


@pytest.mark.parametrize("name", COURSES)
def test_the_fixed_amount_without_a_payout_and_with_it(new, name):  # noqa: F811
    course, holds = COURSES[name]
    assert _holds(course(new)) == holds


@pytest.mark.parametrize("name,text,changed", [
    ("loss", "fixed.amount > 0)", "fixed.amount < 0)"),
    ("loss", "FROM look JOIN m ON look.complete OR m.id", "FROM look JOIN m ON m.id"),
    ("loss", "a.place ELSE 0 END) OVER (PARTITION BY a.complete)", "a.place ELSE 0 END) OVER ()"),
    ("percentage", "sum(a.unsettled) OVER (PARTITION BY a.complete)", "sum(a.unsettled) OVER ()"),
    ("percentage", "sum(a.provider_part + a.creator_part) OVER (PARTITION BY a.complete)",
     "sum(a.provider_part + a.creator_part) OVER ()"),
    ("shortfall", "WHERE look.complete OR p.id IS DISTINCT", "WHERE p.id IS DISTINCT"),
    ("back", "lost.complete = look.complete AND", "NOT lost.complete AND"),
    ("two", "OVER (PARTITION BY a.complete\n", "OVER (\n")],
    ids=["no second look", "settled", "left", "free", "percentages", "previous payout", "not back", "newer places"])
def test_with_the_two_looks_mixed_the_comparison_fails(new, name, text, changed):  # noqa: F811
    course, holds = COURSES[name]
    c = course(new)
    assert _holds(c) == holds
    with _instead(SHARES, _without(text, changed)), pytest.raises(AssertionError):
        _same(c)


# ── everything else that changes the shares, compared after each step ──

def test_both_agree_after_every_kind_of_event(new):  # noqa: F811
    c = new()
    _same(c)  # nothing earned yet
    for step in (
            lambda: c.don("a", 100), lambda: c.fix(40), c.pay,
            lambda: c.don("b", 80), lambda: c.rate(20), lambda: c.don("d", 50), lambda: c.provider(10), c.pay,
            lambda: c.fix(70), lambda: c.fix(20),  # raised, lowered
            lambda: c.due("b", False), lambda: c.due("b", True),  # a dispute, and its end
            lambda: c.mod("d", False), lambda: c.mod("d", True),  # rejected after it was paid, approved again
            lambda: c.don("p", 25, status="pending"), lambda: c.don("e", 90), c.pay,
            lambda: c.share("e", 40), lambda: c.share("e", 90),
            lambda: c.adj("x", -15), lambda: c.adj("y", 15, of="x"), lambda: c.adj("z", -10),
            lambda: c.don("g", 60), c.batch,
            lambda: c.don("o", 30, old=True),  # it arrived first of all and is booked now
            lambda: c.void(-1), lambda: c.rate(None), lambda: c.provider(0), lambda: c.fix(0), c.batch):
        step()
        _same(c)
    assert len(c.paid) == 5


def test_both_agree_with_a_write_off(new):  # noqa: F811
    c = _held_40(new, pay=True)
    c.adj("x", -80)
    _same(c)
    c.write_off("w", 40)
    assert c.money() == (0, 0, 0)
    _same(c)
    c.don("o", 30, old=True)
    assert c.money() == (30, 0, 0)
    _same(c)
