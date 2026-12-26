"""Migration 0125 on PostgreSQL: the exact fixed amount, the notes about debts that stand again, and the reasons to stop.
Each test is one worked example with fixed numbers in rupees (the creator's fee is 0 %, so a donation of 100 is worth 100).
The last part takes single rules out and shows that the answer changes."""

import importlib.util
import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest

from tests.integration import db, fixture_db, requires_db
from tests.payments.owner_records import NOTES, adjust, confirm, forget_records, recorded_owner, reserve
from tests.payments.safeguard_standin import restore_confirmed
from tests.payments.test_accounting_db import _apply, _evidence, _ref
from tests.payments.test_creator_reserves_db import (
    RECORD as ADJUST, _blocked, _count, _identity, _instead, _listed, _old_batch, _stages, _steps, _together,
    _without)
from tests.payments.test_ledger_db import LEDGER, _paid_in, _post, _set_rate, as_role
from tests.payments.test_ledger_held_funds_db import _export_event, _problem
from tests.payments.test_ledger_payout_db import BUILD, _admin, _build, drop_alerts, rule  # noqa: F401 (the fixtures)
from tests.payments.test_payout_batches_db import (  # noqa: F401 (api, policy: the fixtures)
    PREPARE, _admin_session, _close, _creator, _lines, _monitor_ran, _resolve_mismatches, _voided, _written, api, policy)
from tests.payments.test_payout_fence_db import _Run
from tests.stepup.test_stepup_db import approver, guards_off

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active", "drop_alerts")]
SHARES = "public.ledger_payout_shares(uuid, timestamptz, bigint, bigint)"
PROBLEM = "public.ledger_debt_problem(uuid)"
RECORD = "public.ledger_reinstatement_record(uuid)"
VOID = ("INSERT INTO public.ledger_payout_instruction_voids (instruction_id, reason) VALUES (%s, 'test only: the payout "
        "came back')")


def _clock() -> datetime:
    with fixture_db() as conn:
        return conn.execute("SELECT clock_timestamp()").fetchone()[0]


def _signed(at: datetime | None) -> str | None:
    """An original time as the register holds it."""
    return at and at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class _Early:
    """A booking that has started and commits much later: it carries the time of its start."""

    def __init__(self):
        self.conn = as_role(LEDGER)
        self.conn.execute("BEGIN")
        self.at, = self.conn.execute("SELECT now()").fetchone()

    def post(self, did: str) -> None:
        assert self.conn.execute("SELECT public.ledger_post_donation(%s)", (did,)).fetchone()[0] == "recognized"
        self.conn.execute("COMMIT")
        self.conn.close()


class Creator:
    """One creator. A donation, a deduction or a credit has a short name; every amount is in rupees."""

    def __init__(self, owner: str, rule_=None):
        self.owner, self.rule = owner, rule_
        self.sid, self.uid = _creator()
        _set_rate(self.sid, 0)
        self.start = _clock()
        self.did, self.pid, self.first, self.status, self.lost, self.open, self.adjustment = {}, {}, {}, {}, {}, set(), {}
        self.step, self.paid, self.n = {}, [], 0

    # ── what happens ──
    now = staticmethod(_clock)
    early = staticmethod(_Early)

    def don(self, k, v, *, status="approved", due=True, old=False, late=None, donor="Donor") -> None:
        """`old`: it arrived first of all and is booked only now. `late`: its booking had started earlier. Two decisions at
        the same time need two donors: each one writes its donor's total."""
        at = late.at if late else self.start if old else _clock()
        self.did[k], self.pid[k] = _paid_in(self.sid, f"{v}.00", f"{v}.00", "INR", at=at, name=donor)
        self.first[k], self.status[k], self.lost[k] = v, status, []
        if status != "approved":
            self.silent(k, status)
        if late:
            late.post(self.did[k])
        else:
            assert _post(self.did[k]) == "recognized"
        if not due:
            self.due(k, False)

    def due(self, k, yes: bool) -> None:
        """A dispute that is open, or no longer: the donation does not count for a payout meanwhile."""
        (self.open.discard if yes else self.open.add)(k)
        self._evaluate(k)

    def _evaluate(self, k) -> None:
        _apply(self.did[k], sum(x for _, x in self.lost[k]), flags=("F-OPEN",) if k in self.open else (),
               refs=tuple(r for r, _ in self.lost[k]))

    def share(self, k, v) -> None:
        """The donation is worth this now: by lost disputes, and by an appeal that is won later."""
        self.n += 2
        for ref, x in self.lost[k]:
            _evidence(self.did[k], self.pid[k], "dispute", ref, "won", x, deducted=x, at=self.n, phase="pre_arbitration")
        self.lost[k], gone = [], (self.first[k] - v) * 100
        if gone:
            self.lost[k] = [(_ref("dispute"), gone)]
            _evidence(self.did[k], self.pid[k], "dispute", self.lost[k][0][0], "lost", gone, deducted=gone, at=self.n + 1)
        self._evaluate(k)
        assert _post(self.did[k]) == "reversed"

    def mod(self, k, ok: bool, *, at=None, conn=None) -> None:
        """The creator's or a moderator's decision, with its history row; `conn`: in this open transaction."""
        before, self.status[k] = self.status[k], "approved" if ok else "rejected"
        sql = ("WITH d AS (UPDATE public.donations SET moderation_status = %(new)s WHERE id = %(did)s RETURNING id) "
               "INSERT INTO public.moderation_actions (streamer_id, moderator_name, donation_id, action_type, action_source, "
               "previous_status, new_status, created_at) SELECT %(sid)s, 'test', d.id, %(act)s, 'dashboard', %(old)s, %(new)s, "
               "COALESCE(%(at)s::timestamptz, clock_timestamp()) FROM d")
        args = {"new": self.status[k], "old": before, "did": self.did[k], "sid": self.sid, "at": at,
                "act": "approve" if ok else "reject"}
        if conn is not None:
            assert conn.execute(sql, args).rowcount == 1
            return
        with fixture_db() as own:
            own.execute("SET lock_timeout = '10s'")  # a wait for the test's own open transaction would never end
            assert own.execute(sql, args).rowcount == 1

    def silent(self, k, status) -> None:
        """Another status without a history row."""
        self.status[k] = status
        with fixture_db() as conn:
            conn.execute("UPDATE public.donations SET moderation_status = %s WHERE id = %s", (status, self.did[k]))

    def adj(self, k, v, *, of=None, at=None, want="recorded", **kw) -> None:
        result = adjust(self.owner, self.sid, "adjustment", v * 100, undoes=of and self.adjustment[of], recorded_at=_signed(at),
                        **kw)
        assert result["result"] == want, result
        self.adjustment[k] = result.get("id")

    def write_off(self, k, v, *, want="recorded", at=None, covers=None) -> None:
        """`covers` and `at`: entered again from the register, {name of the debt: amount}."""
        text = covers and json.dumps({"held_back": [], "debts": [
            {"kind": self._named(d)[0], "id": self._named(d)[1], "amount": x * 100} for d, x in covers.items()]})
        result = adjust(self.owner, self.sid, "write_off", v * 100, recorded_at=_signed(at), covers=text)
        assert result.get("reason", result["result"]) == want, result
        self.adjustment[k] = result.get("id")

    def decide(self, w, v, *, left=False, name="decision", want="recorded", at=None, **kw) -> dict:
        """The owner decides on this much of the write-off `w`: it is deducted again, or left with the creator."""
        result = adjust(self.owner, self.sid, "write_off_left" if left else "adjustment", v * 100 if left else -v * 100,
                        resolves=self.adjustment[w], recorded_at=_signed(at), **kw)
        assert result.get("reason", result["result"]) == want, result
        if want == "recorded":
            self.adjustment[name] = result["id"]
        return result

    def too_much(self) -> dict:
        """{write-off: (too much by what is known today, deducted again, left, still open)}, the oldest first."""
        with fixture_db() as conn:
            rows = conn.execute("SELECT o_write_off_id, o_too_much, o_deducted, o_left, o_open FROM "
                                "public.ledger_write_offs_open(%s)", (self.sid,)).fetchall()
        return {self._name("adjustment", str(w)): tuple(map(_rupees, x)) for w, *x in rows}

    def _step(self, kind, values, at) -> None:
        last, was = self.step.get(kind, (None, "released"))
        step = "released" if values is None else "imposed" if was == "released" else "changed"
        result = reserve(self.owner, self.sid, kind=kind, step=step, previous=last, recorded_at=_signed(at),
                         **{"rate_bp": None, **(values or {})})
        assert result["result"] == "recorded", result
        self.step[kind] = result["id"], step

    def fix(self, v, *, at=None) -> None:
        self._step("amount", {"amount_inr_paise": v * 100} if v else None, at)

    def rate(self, percent, *, at=None) -> None:
        self._step("rate", {"rate_bp": percent * 100} if percent else None, at)

    def provider(self, percent) -> None:
        self.rule(reserve_bp=percent * 100, reserve_days=30 if percent else 0)

    # ── payouts ──
    def build(self, as_of=None) -> str:
        """The outcome, or why it stops."""
        outcome, self.iid = _build(self.sid, as_of)
        if outcome != "blocked":
            return outcome
        with fixture_db() as conn:
            return conn.execute("SELECT block_reason FROM public.ledger_payout_instructions WHERE id = %s", (self.iid,)
                                ).fetchone()[0]

    def batch(self) -> int:
        """The next payout in a batch that nobody has exported."""
        as_of = _clock()
        assert self.build(as_of) == "instructed"
        result, batch = _close(as_of)
        assert result == "closed" and _lines(batch)[self.sid][1] is None, _lines(batch)
        self.paid.append(self.iid)
        return batch

    def pay(self) -> int:
        batch = self.batch()
        _export_event(batch)
        return _lines(batch)[self.sid][0] // 100

    def void(self, n: int) -> None:
        with fixture_db() as conn:
            conn.execute(VOID, (self.paid[n],))

    # ── what stands ──
    def money(self) -> tuple[int, int, int]:
        """(held by the fixed amount, held by the percentages, payable; below 0: owed)."""
        with db("hyperchat_readonly") as conn:
            amount, rates, free = conn.execute(
                "SELECT COALESCE(max(o_by_amount), 0), COALESCE(max(o_by_rates), 0), COALESCE(max(o_free), 0) "
                "FROM public.ledger_payout_shares(%s, clock_timestamp(), NULL, NULL)", (self.sid,)).fetchone()
            assert conn.execute("SELECT o_reserved, o_balance FROM public.ledger_payout_figures(%s, clock_timestamp())",
                                (self.sid,)).fetchone() == (amount + rates, free - amount - rates)
        return _rupees(amount), _rupees(rates), _rupees(free - amount - rates)

    def parts(self) -> tuple[dict, dict]:
        """({item: settled}, {item: held by the fixed amount}) of the newest payout."""
        with fixture_db() as conn:
            rows = conn.execute("SELECT item_kind, item_id, change_inr_paise, held_amount_inr_paise FROM "
                                "public.ledger_payout_instruction_shares WHERE instruction_id = %s", (self.paid[-1],)).fetchall()
        return ({self._name(k, i): _rupees(x) for k, i, x, _ in rows if x},
                {self._name(k, i): _rupees(x) for k, i, _, x in rows if x})

    def notes(self) -> dict:
        """{(rejected donation, debt): how much of the debt stands again because of it}, brought up to date first."""
        with fixture_db() as conn:
            conn.execute("SELECT public.ledger_reinstatement_record(%s)", (self.sid,))
            rows = conn.execute("SELECT donation_id::text, debt_kind, debt_id, sum(amount_inr_paise)::bigint FROM "
                                "public.ledger_reinstatement_notes WHERE streamer_id = %s GROUP BY 1, 2, 3 "
                                "HAVING sum(amount_inr_paise) <> 0", (self.sid,)).fetchall()
        return {(self._name("donation", d), self._name(k, i)): _rupees(x) for d, k, i, x in rows}

    def lines(self) -> int:
        with fixture_db() as conn:
            return conn.execute("SELECT count(*) FROM public.ledger_reinstatement_notes WHERE streamer_id = %s",
                                (self.sid,)).fetchone()[0]

    def stop(self) -> str | None:
        with fixture_db() as conn:
            return conn.execute("SELECT public.ledger_debt_problem(%s)", (self.sid,)).fetchone()[0]

    def stands(self) -> tuple:
        """(payable or below 0 owed, the notes, why payouts stop)."""
        notes = self.notes()
        return self.money()[2], notes, self.stop()

    def _named(self, k) -> tuple[str, str]:
        return ("donation", self.did[k]) if k in self.did else ("adjustment", str(self.adjustment[k]))

    def _name(self, kind, item) -> str:
        return next(k for k in (*self.did, *self.adjustment) if self._named(k) == (kind, item))


def _rupees(paise: int) -> int:
    assert paise % 100 == 0, paise
    return paise // 100


@contextmanager
def _unconfirmed():
    """The database after a restore, before the owner has confirmed it."""
    with _identity("'another database'"):
        yield


@pytest.fixture(autouse=True)
def _ready():
    forget_records()
    _resolve_mismatches()
    _monitor_ran()
    with restore_confirmed():
        yield
    forget_records()


@pytest.fixture
def owner():
    uid = _admin()
    approver(uid)
    with recorded_owner(uid):
        yield uid


@pytest.fixture
def new(owner, rule):  # noqa: F811
    return lambda: Creator(owner, rule)


# ── the fixed amount ──

def _held_40(new, *, pay=False) -> Creator:
    """100 earned, 40 held; `pay`: the other 60 paid."""
    c = new()
    c.don("a", 100)
    c.fix(40)
    if pay:
        assert c.pay() == 60
    return c


def test_40_held_60_paid_80_refunded_50_new_leaves_10_payable(new):
    c = _held_40(new)
    assert c.money() == (40, 0, 60)
    assert c.pay() == 60
    c.share("a", 20)
    assert c.money() == (0, 0, -40)
    c.don("n", 50)
    assert c.money() == (0, 0, 10)


def test_a_refund_uses_up_the_fixed_amount_first(new):
    c = _held_40(new, pay=True)
    c.share("a", 80)
    assert c.money() == (20, 0, 0)


def test_new_earnings_never_fill_the_fixed_amount_after_a_deduction(new):
    c = _held_40(new)
    c.adj("x", -80)
    assert c.money() == (20, 0, 0)
    c.don("n", 50)
    assert c.money() == (20, 0, 50)
    c.fix(15)
    assert c.money() == (15, 0, 55)


def test_raising_the_fixed_amount_reaches_what_has_arrived_by_then(new):
    c = _held_40(new)
    c.adj("x", -80)
    c.don("n", 50)
    c.fix(45)
    assert c.money() == (45, 0, 25)


def test_an_old_donation_that_counts_again_may_fill_the_fixed_amount(new):
    c = new()
    c.don("o", 30, status="pending")
    c.don("a", 100)
    c.fix(40)
    c.adj("x", -80)
    c.don("n", 50)
    assert c.money() == (20, 0, 50)
    c.mod("o", True)
    assert c.money() == (40, 0, 60)


def test_with_two_old_donations_a_loss_of_one_is_not_filled_by_new_money(new):
    c = new()
    c.don("a", 40)
    c.rate(100)
    c.don("b", 40)
    assert c.pay() == 40
    c.rate(0)
    c.fix(40)
    c.share("a", 0)
    assert c.money() == (0, 0, 0)
    c.don("n", 50)
    assert c.money() == (0, 0, 50)


def test_a_loss_that_comes_back_restores_the_old_money_at_most(new):
    c = _held_40(new)
    c.don("n", 50)
    assert c.pay() == 110
    c.share("n", 0)
    assert c.money() == (0, 0, -10)
    c.don("k", 60)
    assert c.money() == (0, 0, 50) and c.pay() == 50 and c.money() == (0, 0, 0)
    c.share("n", 50)  # the dispute is won: as if it had never been
    assert c.money() == (40, 0, 10)


def test_a_loss_in_part_that_comes_back_in_full(new):
    c = _held_40(new)
    c.don("n", 100)
    assert c.pay() == 160
    c.share("n", 60)
    c.don("k", 60)
    assert c.money() == (0, 0, 60) and c.pay() == 60
    c.share("n", 100)
    assert c.money() == (40, 0, 0)
    c.don("z", 5)
    assert c.money() == (40, 0, 5)


def test_a_credit_that_names_its_deduction_brings_the_old_money_back(new):
    c = _held_40(new, pay=True)
    c.adj("x", -80)
    c.don("n", 50)
    assert c.money() == (0, 0, 10) and c.pay() == 10
    c.adj("y", 80, of="x")
    assert c.money() == (40, 0, 40) and c.pay() == 40
    assert c.parts() == ({"y": 40}, {"y": 40})


def test_a_credit_without_a_name_is_new_money(new):
    c = _held_40(new, pay=True)
    c.adj("x", -80)
    c.don("n", 50)
    assert c.pay() == 10
    c.adj("y", 80)
    assert c.money() == (0, 0, 80)


def test_a_deduction_from_before_the_reserve(new):
    c = new()
    c.don("a", 100)
    c.adj("x", -80)
    c.fix(40)
    assert c.money() == (20, 0, 0)
    c.don("n", 50)
    assert c.money() == (20, 0, 50)
    c.adj("y", 80, of="x")
    assert c.money() == (40, 0, 110)


def test_a_deduction_settled_before_the_reserve(new):
    c = new()
    c.don("a", 100)
    c.adj("x", -80)
    assert c.pay() == 20
    c.don("b", 30)
    c.fix(40)
    assert c.money() == (30, 0, 0)
    c.adj("y", 80, of="x")
    assert c.money() == (40, 0, 70)


def test_the_loss_a_payout_carried_on_is_not_forgotten(new):
    c = new()
    c.don("a", 100)
    c.fix(90)
    assert c.pay() == 10
    c.share("a", 30)
    assert c.money() == (20, 0, 0)
    c.adj("x", -80)
    c.don("n", 100)
    assert c.money() == (0, 0, 40) and c.pay() == 40
    c.adj("y", 80, of="x")
    assert c.money() == (20, 0, 60)


def test_the_newest_old_money_is_held_first_and_a_released_reserve_frees_exactly_what_it_held(new):
    for rejected, payable in (("b", 0), ("a", 40)):
        c = new()
        c.don("a", 100)
        c.don("b", 100)
        c.fix(40)
        assert c.pay() == 160
        assert c.parts() == ({"a": 100, "b": 60}, {"b": 40})
        c.fix(0)
        assert c.money() == (0, 0, 40)
        c.mod(rejected, False)  # the 40 were a part of b
        assert c.money() == (0, 0, payable)


def test_a_batch_whose_payment_would_shrink_the_fixed_amount_is_refused(new):
    c = _held_40(new)
    batch = c.batch()
    c.don("n", 50)
    assert _problem(batch) is None
    c.share("a", 70)
    assert _problem(batch) == "reserve_smaller"


# ── the percentages ──

def test_creator_and_provider_rate_are_stored_apart_and_never_hold_more_than_the_donation(new):
    c = new()
    c.provider(95)
    c.rate(10)
    c.don("d", 100)
    assert c.money() == (0, 100, 0)
    c.don("e", 100)
    c.provider(30)
    assert c.money() == (0, 80, 120) and c.pay() == 120
    with fixture_db() as conn:
        assert conn.execute("SELECT held_creator_rate_inr_paise, held_provider_rate_inr_paise, held_amount_inr_paise FROM "
                            "public.ledger_payout_instruction_shares WHERE instruction_id = %s", (c.paid[-1],)
                            ).fetchall() == [(1000, 3000, 0)] * 2


def test_a_rate_never_holds_more_than_what_is_not_paid_yet(new):
    c = new()
    c.rate(40)
    c.don("d", 100)
    assert c.money() == (0, 40, 60) and c.pay() == 60
    c.share("d", 80)
    assert c.money() == (0, 20, 0)  # 40 % of 80 would be 32, but only 20 are left
    c.don("n", 50)
    assert c.money() == (0, 40, 30)
    c.mod("d", False)
    assert c.money() == (0, 20, 30)


def test_a_rate_is_no_debt_and_a_deduction_beside_it_is_one(new):
    c = new()
    c.rate(40)
    c.don("d", 100)
    assert c.pay() == 60
    c.adj("x", -10)
    assert c.money() == (0, 30, 0)
    c.write_off("w", 1, want="above_outstanding")  # held, not owed
    c.mod("d", False)
    assert c.money() == (0, 0, -10) and c.notes() == {("d", "x"): 10}


def test_a_rate_first_then_a_fixed_amount_share_one_donation(new):
    c = new()
    c.rate(90)
    c.don("a", 100)
    c.fix(40)
    assert c.money() == (10, 90, 0)


def test_the_end_of_the_providers_reserve_frees_what_it_held(new):
    c = new()
    c.provider(30)
    c.don("a", 100)
    assert c.pay() == 70 and c.money() == (0, 30, 0)
    c.provider(0)
    assert c.money() == (0, 0, 30)


def _figures_of_0123(sid: str) -> tuple:
    """TEST-ONLY, rolled back: what the figures were before this migration, and what they are."""
    path = Path(__file__).resolve().parents[3] / "database/migrations/versions/0123_ledger_held_funds.py"
    spec = importlib.util.spec_from_file_location("_debts_0123", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    before = module.FIGURES_SQL.replace("OR REPLACE ", "").replace("public.ledger_payout_figures(", "public.figures_before(", 1)
    assert "FUNCTION public.figures_before(" in before
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        conn.execute(before)
        return tuple(conn.execute(f"SELECT * FROM public.{f}(%s, now())", (sid,)).fetchone()
                     for f in ("figures_before", "ledger_payout_figures"))


def test_with_all_rates_zero_no_figure_changes(new):
    c, seen = new(), []

    def same() -> None:
        before, now = _figures_of_0123(c.sid)
        assert before == now, seen
        seen.append(now)
    same()
    c.don("a", 100)
    same()
    c.don("p", 30, status="pending")
    c.don("r", 20)
    c.mod("r", False)
    same()
    assert c.pay() == 100
    same()
    c.share("a", 70)
    same()
    c.adj("x", -10)
    same()
    c.don("b", 60, due=False)
    same()
    c.due("b", True)
    c.mod("p", True)
    same()
    assert c.money() == (0, 0, 50) and len(seen) == 8


def test_the_shares_are_right_from_changes_only(new):
    """Each payout stores what it changed; together they are what was settled, also after a loss."""
    c = new()
    c.don("a", 100)
    c.fix(40)
    assert c.pay() == 60 and c.parts() == ({"a": 60}, {"a": 40})
    c.fix(0)
    c.don("b", 50)
    assert c.pay() == 90 and c.parts() == ({"a": 40, "b": 50}, {})
    c.share("a", 70)
    c.don("n", 45)
    assert c.pay() == 15 and c.parts() == ({"a": -30, "n": 45}, {})
    assert c.money() == (0, 0, 0)


# ── a debt that stands again ──

def _two(new) -> Creator:
    """100 paid, then D1 40 and D2 40, then a deduction X of 50."""
    c = new()
    c.don("F", 100)
    assert c.pay() == 100
    c.don("D1", 40)
    c.don("D2", 40, donor="Another donor")
    c.adj("X", -50)
    return c


def _owing(new, x=50) -> Creator:
    """100 paid, then a deduction X."""
    c = new()
    c.don("F", 100)
    assert c.pay() == 100
    c.adj("X", -x)
    return c


def test_a_rejection_names_the_debt_it_uncovers_and_books_nothing(new):
    c = _owing(new)
    c.don("D", 40)
    assert c.stands() == (-10, {}, None)
    entries = _count("ledger_entries"), _count("ledger_adjustments")
    c.mod("D", False)
    assert c.stands() == (-50, {("D", "X"): 40}, None)
    assert (_count("ledger_entries"), _count("ledger_adjustments")) == entries


def test_each_of_two_rejections_names_its_own_part_and_an_approval_takes_it_back(new):
    c = _two(new)
    c.mod("D1", False)
    c.mod("D2", False)
    both = {("D1", "X"): 10, ("D2", "X"): 40}
    assert c.stands() == (-50, both, None)
    c.don("n", 30)
    assert c.stands() == (-20, both, None)
    c.mod("D1", True)
    assert c.stands() == (20, {("D2", "X"): 10}, None)
    lines = c.lines()
    assert c.notes() == {("D2", "X"): 10} and c.lines() == lines
    c.mod("D1", False)
    assert c.stands() == (-20, {("D1", "X"): 20, ("D2", "X"): 10}, None)
    c.adj("Y", -15)  # a later deduction changes no note
    assert c.stands() == (-35, {("D1", "X"): 20, ("D2", "X"): 10}, None)


def test_a_payout_in_between_settles_the_debt_for_good(new):
    c = _two(new)
    c.mod("D1", False)
    c.mod("D2", False)
    c.don("n", 30)
    c.mod("D1", True)
    assert c.pay() == 20
    c.mod("D1", False)  # what was paid stays paid
    assert c.stands() == (0, {("D2", "X"): 10}, None)


def test_a_repayment_that_is_rejected_too_uncovers_the_debt_again(new):
    c = _owing(new)
    c.don("D", 50)
    c.mod("D", False)
    assert c.stands() == (-50, {("D", "X"): 50}, None)
    c.don("N", 50)
    assert c.stands() == (0, {("D", "X"): 50}, None)
    c.mod("N", False)
    assert c.stands() == (-50, {("D", "X"): 50, ("N", "X"): 50}, None)  # two notes, and 50 are owed, not 100


def test_repayment_and_rejection_five_times(new):
    c = _owing(new)
    for i in range(5):
        c.don(f"r{i}", 50)
        assert c.money()[2] == 0
        c.mod(f"r{i}", False)
        assert c.build() == "carried_forward"
        assert c.lines() == i + 1
    assert c.stands() == (-50, {(f"r{i}", "X"): 50 for i in range(5)}, None) and c.lines() == 5


def test_five_partial_repayments_with_a_payout_between_and_two_debts(new):
    c = _owing(new, 20)
    c.adj("Y", -30)
    for i in range(2):
        c.don(f"r{i}", 30)
        c.mod(f"r{i}", False)
        assert c.stands()[0] == -50
    assert c.notes() == {(f"r{i}", d): x for i in range(2) for d, x in (("X", 20), ("Y", 10))}
    c.don("n", 60)
    assert c.pay() == 10
    kept = c.notes()
    c.adj("Z", -25)
    for i in range(2, 5):
        c.don(f"r{i}", 10)
        c.mod(f"r{i}", False)
    assert c.stands() == (-25, kept | {(f"r{i}", "Z"): 10 for i in range(2, 5)}, None)


def test_a_partial_repayment_covers_the_older_debt_first(new):
    c = _owing(new, 20)
    c.don("D", 40)
    c.adj("Y", -30)
    c.mod("D", False)
    assert c.stands() == (-50, {("D", "X"): 20, ("D", "Y"): 20}, None)
    c = _owing(new, 20)
    c.don("D", 100)
    c.adj("Y", -30)
    c.mod("D", False)
    assert c.stands() == (-50, {("D", "X"): 20, ("D", "Y"): 30}, None)


def test_a_deduction_that_was_undone_is_no_debt(new):
    c = _owing(new, 20)
    c.adj("C", 20, of="X")
    c.share("F", 70)
    c.don("D", 40)
    c.mod("D", False)
    assert c.stands() == (-30, {("D", "F"): 30}, None)


def test_a_credit_whose_deduction_a_payout_has_settled_is_money_like_any_other(new):
    c = new()
    c.don("F", 100)
    c.adj("X", -80)
    assert c.pay() == 20
    c.adj("Y", 80, of="X")
    c.adj("Z", -50)
    c.don("D", 40)
    c.mod("D", False)
    assert c.stands() == (30, {}, None)


def test_a_rejection_alone_never_makes_a_debt(new):
    c = new()
    c.don("D", 40)
    c.mod("D", False)
    assert c.stands() == (0, {}, None)
    c.adj("X", -20)  # the rejection came first: it uncovered nothing
    assert c.stands() == (-20, {}, None)


def test_an_event_without_a_line_is_not_handled_again(new):
    c = _owing(new)
    c.don("P", 30, status="pending")
    c.mod("P", False)
    assert c.stands() == (-50, {}, None)
    marks = _count(NOTES[0])
    assert c.stands() == (-50, {}, None) and _count(NOTES[0]) == marks and c.lines() == 0


def test_a_debt_that_grows_later_changes_no_note(new):
    c = new()
    c.don("C", 100)
    assert c.pay() == 100
    c.don("E", 100)
    assert c.pay() == 100
    c.share("C", 80)
    c.share("E", 70)
    c.don("D", 40)
    c.mod("D", False)
    notes = {("D", "C"): 20, ("D", "E"): 20}
    assert c.notes() == notes
    c.share("C", 75)
    assert c.stands() == (-55, notes, None)


def test_a_dispute_on_paid_money_needs_no_note(new):
    c = new()
    c.don("F", 100)
    assert c.pay() == 100
    c.don("D", 40)
    c.due("F", False)
    c.mod("D", False)
    assert c.stands() == (-100, {}, None)
    c.due("F", True)
    assert c.stands() == (0, {}, None)


def test_a_rejection_never_raises_what_is_payable(new):
    """Whatever the donation was: not paid, paid in full, paid in part or used for a debt."""
    c = new()
    c.don("paid", 100)
    assert c.pay() == 100
    c.rate(40)
    c.don("part", 100)
    assert c.pay() == 60
    c.rate(0)
    c.share("paid", 80)
    c.don("new", 50)
    for k in ("part", "paid", "new"):
        before = c.money()[2]
        c.mod(k, False)
        assert c.money()[2] <= before, k


# ── what counts at which moment ──

@pytest.mark.parametrize("beside", [False, True])
def test_money_that_is_not_payable_covers_no_debt(new, beside):
    c = _owing(new)
    c.don("D", 40)
    if beside:
        c.don("S", 100, due=False)
    c.mod("D", False)
    assert c.stands() == (-50, {("D", "X"): 40}, None)
    if beside:
        c.due("S", True)  # becoming payable later changes no note
        assert c.stands() == (50, {("D", "X"): 40}, None)


def test_a_write_off_beside_money_that_is_not_payable(new):
    c = _owing(new)
    c.don("S", 100, due=False)
    c.write_off("w", 50)
    assert c.stands() == (0, {}, None)
    c.due("S", True)
    assert c.stands() == (100, {}, None)


def test_a_donation_not_approved_for_the_first_time_yet_covers_no_debt(new):
    c = new()
    c.don("F", 100)
    assert c.pay() == 100
    c.don("P", 30, status="pending")
    c.adj("X", -20)
    c.don("D", 20)
    c.mod("D", False)
    assert c.stands() == (-20, {("D", "X"): 20}, None)
    c.mod("P", True)
    assert c.stands() == (10, {("D", "X"): 20}, None) and c.lines() == 1


def test_a_disputed_amount_cannot_be_written_off(new):
    c = new()
    c.don("F", 100)
    assert c.pay() == 100
    c.don("D", 60)
    c.due("F", False)
    assert c.stands() == (-40, {}, None)
    c.write_off("w", 40, want="above_outstanding")


def _forty(new) -> Creator:
    """F 100 is paid out, then D 40 comes in: 40 are payable."""
    c = new()
    c.don("F", 100)
    assert c.pay() == 100
    c.don("D", 40)
    return c


def test_a_payout_for_a_past_period_uses_everything_known_now(new):
    """Calculated on Tuesday for Sunday: Monday's refund and rejection are in the notes and in the checks."""
    c = _forty(new)
    sunday = c.now()
    c.share("F", 60)
    c.mod("D", False)
    # The rule: only the amount of the payout uses the chosen time, the notes and the checks use everything known now. On
    # Sunday F was still worth its 100, all of them paid, and D counts for nothing because it is rejected: nothing is owed
    # for Sunday in either direction. The 40 that F lost on Monday are owed today, and today's payout carries them forward.
    assert c.build(sunday) == "nothing_payable"
    with fixture_db() as conn:
        assert conn.execute(
            "SELECT eligible_net_inr_paise, adjustments_inr_paise, instructed_before_inr_paise, balance_inr_paise, "
            "amount_inr_paise, carried_forward_inr_paise FROM public.ledger_payout_instructions WHERE id = %s",
            (c.iid,)).fetchone() == (10000, 0, 10000, 0, 0, 0)
    lines = c.lines()
    assert lines == 1 and c.stands() == (-40, {("D", "F"): 40}, None) and c.lines() == lines
    assert c.build() == "carried_forward" and c.lines() == lines
    c.don("N", 100)
    assert c.pay() == 60 and c.money() == (0, 0, 0) and c.lines() == lines  # the debt is taken off once
    c.don("O", 10)
    assert c.pay() == 10
    c.mod("D", True)
    assert c.stands()[0] == 40 and c.pay() == 40 and c.money() == (0, 0, 0)


def test_a_refund_before_the_past_period_is_owed_in_it(new):
    """The same facts, but only the rejection came after Sunday."""
    c = _forty(new)
    c.share("F", 60)
    sunday = c.now()
    c.mod("D", False)
    assert c.build(sunday) == "carried_forward" and c.stands() == (-40, {("D", "F"): 40}, None)


# what happens, and what is payable afterwards (below 0: owed)
LOSSES = {"nothing": (lambda c: None, 40), "refund of all 40": (lambda c: c.share("F", 60), 0),
          "refund of a part": (lambda c: c.share("F", 80), 20), "refund of more": (lambda c: c.share("F", 10), -50),
          "refund of the new one": (lambda c: c.share("D", 10), 10), "deduction": (lambda c: c.adj("X", -30), 10),
          "refund and deduction": (lambda c: (c.share("F", 80), c.adj("X", -10)), 10)}


@pytest.mark.parametrize("closed_first", [True, False], ids=["after the batch", "before the calculation"])
@pytest.mark.parametrize("loss", LOSSES)
def test_a_payout_for_a_past_period_is_not_approved_for_more_than_is_payable_today(new, loss, closed_first):
    happens, today = LOSSES[loss]
    c = _forty(new)
    sunday = c.now()
    if not closed_first:
        happens(c)
        assert c.money()[2] == today
    assert c.build(sunday) == "instructed"
    result, batch = _close(sunday)
    assert result == "closed" and _lines(batch)[c.sid][0] == 4000
    if closed_first:
        happens(c)
    assert c.money()[2] == today - 40  # the 40 in the batch count as paid until it is rejected
    with fixture_db() as conn:
        answers = [conn.execute("SELECT public.ledger_payout_batch_problem(%s, %s)", (batch, step)).fetchone()[0]
                   for step in ("approve", "manifest")]
    assert answers == [None if today >= 40 else "balance_changed"] * 2


@pytest.mark.parametrize("change,more", [
    (lambda c: c.adj("Y", 5), 5), (lambda c: c.share("D", 10), None), (lambda c: c.share("F", 80), None),
    (lambda c: c.adj("X", -30), None), (lambda c: c.mod("D", False), None)],
    ids=["a credit", "refund of the new one", "refund of a paid one", "deduction", "rejection"])
@pytest.mark.parametrize("stage", ["approve", "manifest", "export"])
def test_a_loss_after_a_step_refuses_the_next_one(api, policy, rule, stage, change, more):  # noqa: F811
    """Each step looks again by itself, the export also at what happened after the payment list was made."""
    *session, uid = _admin_session(api, "loss")
    policy(uid)
    c = _forty(lambda: Creator(uid, rule))
    batch = c.batch()
    steps = _steps(session, batch)
    for name, act in steps.items():
        if name == stage:
            break
        assert act().status_code == 200, name
    written = _written(batch)
    change(c)
    r = steps[stage]()
    if more:  # more is payable now: the batch still pays its 40, and the rest comes next
        assert r.status_code == 200, r.text
        assert _lines(batch)[c.sid][0] == 4000 and c.money()[2] == more
        return
    assert (r.status_code, r.json()["code"]) == (409, "balance_changed") and "NOT EXECUTED" not in r.text, r.text
    assert _written(batch) == written


def test_a_payout_is_dated_after_everything_it_has_read(new):
    c = _owing(new)
    before = c.now()
    c.don("D", 40)
    c.mod("D", False)
    c.don("N", 100)
    assert c.pay() == 50
    assert c.stands() == (0, {("D", "X"): 40}, None)
    with guards_off("ledger_payout_instructions") as conn:  # dated by its period or its start, the notes would not fit
        conn.execute("UPDATE public.ledger_payout_instructions SET calculated_at = %s WHERE id = %s", (before, c.paid[-1]))
    assert c.stop() == "records_differ"


def test_only_a_change_between_rejected_and_not_rejected_is_an_event(new):
    """A history row is also written when the status stays the same, for example when a message is hidden."""
    c = _owing(new)
    c.don("D", 40)
    c.mod("D", False)
    assert c.notes() == {("D", "X"): 40}
    marks = _count(NOTES[0])
    c.mod("D", False)  # rejected and rejected again
    assert c.stands() == (-50, {("D", "X"): 40}, None) and c.lines() == 1 and _count(NOTES[0]) == marks


# ── write-offs ──

def test_a_write_off_takes_a_loss_back_and_is_no_new_money(new):
    c = _held_40(new, pay=True)
    c.adj("x", -80)
    c.write_off("w", 40)
    assert c.money() == (0, 0, 0)
    c.don("o", 30, old=True)
    assert c.money() == (30, 0, 0)


def test_a_debt_written_off_and_then_the_donation_is_approved_again(new):
    c = new()
    c.don("D", 40)
    c.adj("X", -20)
    c.mod("D", False)
    c.write_off("w", 20)
    assert c.stands() == (0, {("D", "X"): 20}, None)
    c.mod("D", True)
    assert c.build() == "written_off_too_much" and c.money()[2] == 40
    c.mod("D", False)  # the cause is gone: so is the stop
    assert c.build() == "nothing_payable"


def test_a_payout_between_the_write_off_and_the_approval_changes_nothing(new):
    c = new()
    c.don("D", 40)
    c.adj("X", -20)
    c.mod("D", False)
    c.write_off("w", 20)
    c.don("n", 10)
    assert c.pay() == 10
    c.mod("D", True)
    assert c.build() == "written_off_too_much"


def test_the_stop_looks_at_the_amount_not_at_which_donation_has_the_note(new):
    c = new()
    c.don("D1", 40)
    c.don("E", 40)
    c.adj("X", -40)
    c.mod("D1", False)
    c.mod("E", False)
    assert c.notes() == {("E", "X"): 40}
    c.write_off("w", 40)
    c.mod("D1", True)
    assert c.build() == "written_off_too_much"


def test_a_write_off_that_was_right_without_the_rejection_too(new):
    c = new()
    c.don("D", 40)
    c.adj("X", -60)
    c.mod("D", False)
    c.write_off("w", 20)
    c.mod("D", True)
    assert c.money() == (0, 0, 0) and c.build() == "nothing_payable"


def test_a_write_off_and_then_the_loss_comes_back(new):
    c = _held_40(new, pay=True)
    c.share("a", 0)
    c.write_off("w", 60)
    c.share("a", 100)
    assert c.build() == "written_off_too_much"
    c.share("a", 0)
    assert c.stands() == (0, {}, None)


def test_a_loss_that_comes_back_in_part_beside_a_partial_write_off(new):
    c = _held_40(new, pay=True)
    c.share("a", 0)
    c.write_off("w", 20)
    c.share("a", 40)
    assert c.stop() is None and c.money() == (0, 0, 0)


def test_the_stop_after_a_write_off_grows_with_each_donation_approved_again(new):
    c = _owing(new, 60)
    c.don("D", 20)
    c.don("E", 40)
    c.mod("D", False)
    c.mod("E", False)
    c.write_off("w", 60)
    assert c.stands() == (0, {("D", "X"): 20, ("E", "X"): 40}, None)
    c.mod("D", True)
    assert c.stands() == (20, {("E", "X"): 40}, "written_off_too_much")
    c.mod("E", True)
    assert c.stands() == (60, {}, "written_off_too_much")


def test_a_write_off_settled_by_a_payout_and_then_a_new_loss(new):
    c = new()
    c.don("F", 100)
    assert c.pay() == 100
    c.share("F", 80)
    c.write_off("w", 20)
    c.don("n", 10)
    assert c.pay() == 10
    c.share("F", 50)
    c.don("D", 30)
    c.mod("D", False)
    assert c.stands() == (-30, {("D", "F"): 30}, None)


def test_a_credit_never_undoes_what_was_written_off_or_more_than_the_deduction(new):
    c = new()
    c.don("a", 100)
    c.adj("X", -150)
    c.write_off("w", 50)
    c.adj("Y", 101, of="X", want="above_deduction")
    c.adj("Y", 100, of="X")
    assert c.money() == (0, 0, 100)
    c.adj("X2", -20)
    c.adj("Y2", 15, of="X2")
    c.adj("Z", 6, of="X2", want="above_deduction")
    other = new()
    other.adjustment = c.adjustment  # another creator's deduction
    other.adj("Z", 1, of="X2", want="deduction_mismatch")


def test_a_write_off_is_refused_whenever_the_calculation_waits_or_stops(new):
    c = _owing(new)
    with _unconfirmed():
        c.write_off("w", 1, want="restore_unconfirmed")
    c.don("n", 60)
    batch = c.batch()
    c.adj("Z", -40)
    c.write_off("w", 1, want="earlier_payout_open")
    _export_event(batch)
    c.void(-1)
    c.write_off("w", 1, want="exported_payout_voided")


# ── facts without a row, and facts that become visible late ──

def test_a_rejection_without_a_row_stops_only_a_creator_who_owes(new):
    c = _owing(new)
    c.don("D", 60)
    assert c.stands() == (10, {}, None)
    c.silent("D", "rejected")
    assert c.stands() == (-50, {}, "debt_not_explained") and c.build() == "debt_not_explained"
    c.don("n", 70)
    assert c.stands() == (20, {}, None) and c.build() == "instructed"


def test_a_rejection_that_becomes_visible_late_writes_the_difference(new):
    c = _two(new)
    earlier = c.now()
    c.mod("D2", False)
    assert c.notes() == {("D2", "X"): 10}
    c.mod("D1", False, at=earlier)
    assert c.stands() == (-50, {("D1", "X"): 10, ("D2", "X"): 40}, None)


@pytest.mark.parametrize("due", [True, False])
def test_a_booking_that_becomes_visible_late_writes_the_difference(new, due):
    c = _owing(new)
    c.don("D", 40)
    early = c.early()
    c.mod("D", False)
    assert c.notes() == {("D", "X"): 40}
    c.don("N", 60, late=early, due=due)
    if due:
        assert c.stands() == (10, {}, None) and c.lines() == 2
        assert c.notes() == {} and c.lines() == 2
    else:
        assert c.stands() == (-50, {("D", "X"): 40}, None) and c.lines() == 1


def test_a_late_booking_from_before_a_write_off(new):
    c = _owing(new, 150)
    first, second = c.early(), c.early()
    c.write_off("w", 50)
    c.don("N", 60, late=first)
    assert c.stands() == (-40, {}, None)  # 90 were owed: the 50 were right
    c.don("N2", 90, late=second)
    assert c.stands() == (50, {}, "written_off_too_much")


def test_notes_that_nothing_late_explains_stop_the_creator(new):
    c = _owing(new)
    c.don("D", 40)
    c.mod("D", False)
    assert c.notes() == {("D", "X"): 40}
    with guards_off(NOTES[1]) as conn:
        conn.execute("UPDATE public.ledger_reinstatement_notes SET amount_inr_paise = 3900 WHERE streamer_id = %s", (c.sid,))
    assert c.stands() == (-50, {("D", "X"): 39}, "records_differ") and c.build() == "records_differ"
    assert c.lines() == 1


def test_an_event_is_recorded_once_however_often_it_runs(new):
    c = _owing(new)
    c.don("D", 40)
    c.mod("D", False)
    for _ in range(3):
        assert c.build() == "carried_forward"
    assert c.lines() == 1
    with fixture_db() as conn, pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("INSERT INTO public.ledger_reinstatement_notes (streamer_id, event_kind, event_id, rejection_id, "
                     "donation_id, debt_kind, debt_id, amount_inr_paise) SELECT streamer_id, event_kind, event_id, "
                     "rejection_id, donation_id, debt_kind, debt_id, 1 FROM public.ledger_reinstatement_notes "
                     "WHERE streamer_id = %s", (c.sid,))


# ── payouts that come back ──

def test_an_exported_payout_that_is_voided_frees_nothing_and_stops_the_creator(new):
    c = new()
    c.don("a", 100)
    assert c.pay() == 100
    c.void(-1)
    assert c.money() == (0, 0, 0)
    c.don("n", 50)
    assert c.money() == (0, 0, 50) and c.build() == "exported_payout_voided"


def test_a_donation_paid_in_two_parts_whose_first_part_comes_back(new):
    c = _held_40(new, pay=True)
    c.fix(0)
    assert c.pay() == 40
    c.void(0)
    c.mod("a", False)
    assert c.money() == (0, 0, 0)  # both parts still count as paid


def test_a_batch_with_a_voided_line_is_not_handed_out_again_and_says_that_it_is_stopped(api, policy):  # noqa: F811
    sid, batch, _, steps = _stages(api, policy, "debt-voided")
    for name in ("approve", "manifest", "export", "redeliver"):
        assert steps[name]().status_code == 200, name
    stopped = "SELECT public.ledger_payout_batch_stopped(%s)"
    with db() as conn:
        assert conn.execute(stopped, (batch,)).fetchone()[0] is False
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.ledger_payout_instruction_voids (instruction_id, reason) SELECT l.instruction_id, "
                     "'test only: the payout came back' FROM public.ledger_payout_batch_lines l WHERE l.batch_id = %s", (batch,))
    r = steps["redeliver"]()
    assert (r.status_code, r.json()["code"]) == (409, "instruction_voided") and "NOT EXECUTED" not in r.text, r.text
    with db() as conn:
        assert conn.execute(stopped, (batch,)).fetchone()[0] is True


def test_an_excluded_line_of_an_exported_batch_is_free(owner):
    (paid, _), (missing, _) = _creator(), _creator(None)
    for sid in (paid, missing):
        did, _ = _paid_in(sid, "100.00", "100.00", "INR", at=_clock())
        assert _post(did) == "recognized"
    as_of = _clock()
    assert _build(paid, as_of)[0] == _build(missing, as_of)[0] == "instructed"
    _, batch = _close(as_of)
    assert _lines(batch)[missing][1] == "account_missing"
    _export_event(batch)
    assert _voided(missing) == 1 and _build(missing)[0] == "instructed"  # it never left
    assert _build(paid)[0] == "nothing_payable"


def test_one_payout_at_a_time(new):
    c = new()
    c.don("a", 100)
    batch = c.batch()
    c.don("n", 50)
    assert c.build() == "earlier_payout_open"
    _export_event(batch)
    assert c.pay() == 50


# ── after a restore ──

def _forget(*tables: str) -> None:
    """The restored database lacks these rows."""
    for table in tables:
        with guards_off(table) as conn:
            conn.execute(f"DELETE FROM public.{table}")


def test_after_a_restore_nothing_is_built_until_the_confirmation(new):
    c = new()
    c.don("F", 100)
    assert c.pay() == 100
    with _unconfirmed():
        c.share("F", 0)
        c.adj("X", -50)
        c.don("D", 80)
        c.mod("D", False)
        assert c.build() == "restore_unconfirmed"
        with fixture_db() as conn:
            assert conn.execute("SELECT count(*) FROM public.ledger_payout_instructions WHERE streamer_id = %s", (c.sid,)
                                ).fetchone()[0] == 1
        assert _count(NOTES[0]) == _count(NOTES[1]) == 0
    assert c.stands() == (-150, {("D", "F"): 80}, None)


def test_a_creator_with_an_open_payout_waits_for_the_confirmation(new, owner):
    c = new()
    c.don("a", 100)
    batch = c.batch()
    with _unconfirmed():
        assert c.build() == "restore_unconfirmed"
        assert confirm(owner)["result"] == "recorded"
        assert c.build() == "earlier_payout_open"  # it is exported or voided first
        _export_event(batch)
        assert c.build() == "nothing_payable"


def test_a_reserve_entered_again_keeps_its_time(new):
    c = new()
    c.don("a", 100)
    original = c.now()
    c.fix(40)
    assert c.pay() == 60
    c.don("n", 50)
    c.share("a", 70)
    assert c.money() == (10, 0, 50)
    for at, money in ((None, (40, 0, 20)), (original, (10, 0, 50))):  # with the time of today it would hold new money
        _forget("ledger_creator_reserve_events")
        c.step = {}
        with _unconfirmed():
            c.fix(40, at=at)
        assert c.money() == money


def test_a_rate_entered_again_keeps_its_time(new):
    c = new()
    original = c.now()
    c.rate(25)
    c.don("a", 100)
    assert c.money() == (0, 25, 75)
    for at, money in ((None, (0, 0, 100)), (original, (0, 25, 75))):
        _forget("ledger_creator_reserve_events")
        c.step = {}
        with _unconfirmed():
            c.rate(25, at=at)
        assert c.money() == money


def test_a_credit_entered_again_keeps_its_time(new):
    c = new()
    original = c.now()
    c.don("o", 1)
    c.fix(40)
    with _unconfirmed():
        c.adj("C", 100, at=original)
    assert c.money() == (40, 0, 61)


def test_a_lost_deduction_from_before_a_rejection(new):
    c = new()
    c.don("F", 100)
    assert c.pay() == 100
    original = c.now()
    c.don("D", 40)
    c.mod("D", False)
    assert c.stands() == (0, {}, None)
    with _unconfirmed():
        c.adj("X", -50, at=original)
    assert c.stands() == (-50, {("D", "X"): 40}, None)


def test_a_lost_write_off_is_entered_with_its_debts(new):
    c = _owing(new)
    c.don("D", 40)
    c.mod("D", False)
    assert c.notes() == {("D", "X"): 40}
    original = c.now()
    with _unconfirmed():
        c.write_off("w", 50, at=original, covers={"X": 50})
    assert c.stands() == (0, {("D", "X"): 40}, None)
    c.mod("D", True)
    assert c.stands() == (40, {}, "written_off_too_much")


def _written_off_and_lost(new) -> tuple[Creator, dict, int]:
    """A deduction X of 50 and its write-off w, both lost in a restore: (the creator, their times, the old number of X)."""
    c = _owing(new)
    c.write_off("w", 50)
    with fixture_db() as conn:
        times = {k: conn.execute("SELECT recorded_at FROM public.ledger_adjustments WHERE id = %s", (c.adjustment[k],)
                                 ).fetchone()[0] for k in ("X", "w")}
    _forget(*reversed(NOTES), "ledger_adjustments")
    return c, times, c.adjustment["X"]


def test_a_write_off_entered_again_names_the_new_number_of_its_deduction(new):
    c, times, old = _written_off_and_lost(new)
    with _unconfirmed():
        c.adj("X", -50, at=times["X"])
        number = c.adjustment["X"]
        assert number != old
        c.adjustment["X"] = old  # as the register still says
        c.write_off("w", 50, at=times["w"], covers={"X": 50}, want="deduction_mismatch")
        c.adjustment["X"] = number
        c.write_off("w", 50, at=times["w"], covers={"X": 50})
    assert c.stands() == (0, {}, None)
    c.adj("Y", 1, of="X", want="above_deduction")  # all of it was written off


def test_a_write_off_entered_again_names_only_earlier_deductions_of_its_creator(new):
    c, times, _ = _written_off_and_lost(new)
    other = new()
    with _unconfirmed():
        c.adj("a credit", 50, at=times["X"])
        c.adj("a later deduction", -50, at=c.now())
        other.adj("of another creator", -50, at=times["X"])
        c.adjustment |= other.adjustment
        for wrong in ("a credit", "a later deduction", "of another creator"):
            c.write_off("w", 50, at=times["w"], covers={wrong: 50}, want="deduction_mismatch")
    assert _count("ledger_adjustments") == 3


def test_an_original_time_is_accepted_only_before_the_confirmation_and_never_from_the_future(new):
    c = new()
    at = c.now()
    c.adj("x", -10, at=at, want="already_confirmed")
    with _unconfirmed():
        c.adj("x", -10, at=at + timedelta(days=1), want="time_mismatch")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):  # the time is one of the approved values
            c.adj("x", -10, at=at, signed={"recorded_at": None})
        c.adj("x", -10, at=at)


def test_records_are_calculated_again_after_a_restore(new):
    c = _two(new)
    c.mod("D1", False)
    c.mod("D2", False)
    kept = c.notes()
    assert kept == {("D1", "X"): 10, ("D2", "X"): 40}
    _forget(*reversed(NOTES))
    assert c.lines() == 0
    assert c.stands() == (-50, kept, None) and c.lines() == 2
    _forget(NOTES[1])  # only the notes are gone: nothing late explains it
    assert c.stop() == "records_differ"


# ── two things at the same moment ──

@contextmanager
def _open(sql: str, args: tuple, role: str | None = None):
    """The answer of a statement whose transaction stays open for the block, and commits after it."""
    with (as_role(role) if role else fixture_db()) as conn:
        conn.execute("BEGIN")
        yield conn.execute(sql, args).fetchone()
        conn.execute("COMMIT")


def _uncovered(new) -> Creator:
    c = _owing(new)
    c.don("D", 40)
    c.mod("D", False)
    return c


def test_two_calculations_at_once_write_one_record(new):
    c = _uncovered(new)
    as_of = c.now()
    with _open(BUILD, (c.sid, as_of), LEDGER) as one:
        two = _Run(lambda: _build(c.sid, as_of))
        assert _blocked(), "the second calculation did not wait"
    assert (one[0], two.value()[0]) == ("carried_forward", "not_after_latest")
    assert c.lines() == 1 and c.stands() == (-50, {("D", "X"): 40}, None)


def test_a_write_off_beside_a_calculation(new):
    c = _uncovered(new)
    with _open(BUILD, (c.sid, c.now()), LEDGER) as one:
        two = _Run(lambda: c.write_off("w", 50))
        assert _blocked(), "the write-off did not wait"
    two.value()
    assert one[0] == "carried_forward" and c.lines() == 1 and c.stands() == (0, {("D", "X"): 40}, None)


def test_a_rejection_during_the_calculation(new):
    c = _two(new)
    with fixture_db() as conn:
        conn.execute("BEGIN")
        c.mod("D1", False, conn=conn)  # its time is earlier than what the calculation sees
        c.mod("D2", False)
        assert c.build() == "carried_forward" and c.lines() == 1
        conn.execute("COMMIT")
    assert c.build() == "carried_forward"
    assert c.stands() == (-50, {("D1", "X"): 10, ("D2", "X"): 40}, None)


def test_an_approval_during_the_calculation(new):
    c = _two(new)
    c.mod("D1", False)
    with fixture_db() as conn:
        conn.execute("BEGIN")
        c.mod("D1", True, conn=conn)
        c.mod("D2", False)
        assert c.build() == "carried_forward"
        conn.execute("COMMIT")
    assert c.build() == "carried_forward" and c.stands() == (-10, {("D2", "X"): 10}, None)


def test_a_calculation_beside_an_export(new):
    c = new()
    c.don("a", 100)
    batch = c.batch()
    with guards_off("ledger_payout_batch_events") as conn:
        conn.execute("INSERT INTO public.ledger_payout_batch_events (batch_id, event, actor_user_id, grant_id) VALUES "
                     "(%s, 'exported', gen_random_uuid(), gen_random_uuid())", (batch,))
        assert c.build() == "earlier_payout_open"  # not exported yet for anyone else
    assert c.build() == "nothing_payable" and c.money() == (0, 0, 0)


def test_a_calculation_beside_an_expiry(owner):
    sid, _ = _creator()
    _old_batch(sid)
    with _open(PREPARE, (_clock(),), LEDGER) as (expired, _):
        assert expired >= 1
        assert _build(sid)[0] == "earlier_payout_open"  # not voided yet for anyone else
    assert _voided(sid) == 1 and _build(sid)[0] == "instructed"


def test_two_credits_at_once_never_undo_more_than_the_deduction(new, owner):
    c = new()
    c.don("a", 100)
    c.adj("x", -80)
    credit = {"undoes": c.adjustment["x"]}
    one, two = _together(lambda after: adjust(owner, c.sid, "adjustment", 6000, after=after, **credit),
                         lambda ok: adjust(owner, c.sid, "adjustment", 6000, approved=ok, **credit))
    assert one["result"] == "recorded" and two == {"result": "above_deduction", "left_inr_paise": 2000}
    assert c.money() == (0, 0, 80)


def test_an_error_after_the_records_leaves_none(new):
    c = _uncovered(new)

    def fails(text: str) -> str:
        return text.replace("    BEGIN\n", "    BEGIN\n        RAISE EXCEPTION 'test: after the notes';\n", 1)
    with _instead(PROBLEM, fails):
        assert c.build() == "evaluation_failed"
        assert c.lines() == 0 and _count(NOTES[0]) == 0
    assert c.build() == "carried_forward" and c.lines() == 1


# ── what the owner sees ──

def test_the_owner_sees_the_notes_apart_from_what_is_owed_and_why_a_reserve_is_smaller(new, owner):
    c = _owing(new)
    for k in ("D", "N"):
        c.don(k, 50)
        c.mod(k, False)
        assert c.notes()[(k, "X")] == 50
    listed = _listed("ledger_creator_reinstatements_list", owner, c.sid)
    assert [n["amount_inr_paise"] for n in listed["notes"]] == [5000, 5000] and listed["total"] == 2
    assert listed["owed_now_inr_paise"] == 5000  # from the balance, never the sum of the notes
    c = _held_40(new)
    money = {"held_by_creator_rate_inr_paise": 0, "held_by_provider_rate_inr_paise": 0, "owed_inr_paise": 0}
    with db() as conn:
        result, preview = conn.execute("SELECT o_result, o_data FROM public.ledger_creator_reserve_preview(%s, %s, %s)",
                                       (owner, c.sid, 7000)).fetchone()
    assert result == "ok" and preview == {
        "now": {**money, "held_by_amount_inr_paise": 4000, "payable_inr_paise": 6000},
        "then": {**money, "held_by_amount_inr_paise": 7000, "payable_inr_paise": 3000}}
    assert c.pay() == 60
    c.share("a", 80)
    listed = _listed("ledger_creator_reserves_list", owner, c.sid)
    assert listed["now"]["held_by_amount_inr_paise"] == 2000
    assert [(x["what"], x["item_id"], x["amount_inr_paise"]) for x in listed["amount_explained"]["changes"]] == [
        ("lost", c.did["a"], -2000)]


# ── each rule is needed: without it the answer changes ──

def test_without_the_time_of_the_reserve_new_money_would_fill_it(new):
    c = _held_40(new, pay=True)
    c.share("a", 20)
    c.don("n", 60)
    assert c.money() == (0, 0, 20)
    with _instead(SHARES, _without("COALESCE(v.arrived <= fixed.cut, false) OR v.linked", "true")):
        assert c.money() == (20, 0, 0)


def test_without_the_name_of_the_deduction_a_credit_would_be_new_money(new):
    c = _held_40(new, pay=True)
    c.adj("x", -80)
    c.don("n", 50)
    assert c.pay() == 10
    c.adj("y", 80, of="x")
    with _instead(SHARES, _without("COALESCE(v.arrived <= fixed.cut, false) OR v.linked",
                                   "COALESCE(v.arrived <= fixed.cut, false)")):
        assert c.money() == (0, 0, 80)
    assert c.money() == (40, 0, 40)


def test_without_the_limit_a_rate_would_make_a_debt(new):
    c = new()
    c.rate(40)
    c.don("d", 100)
    assert c.pay() == 60
    c.share("d", 60)
    assert c.money() == (0, 0, 0)
    with _instead(SHARES, _without("LEAST(r.by_creator, GREATEST(r.unsettled, 0) - r.provider_part)", "r.by_creator")):
        with db("hyperchat_readonly") as conn:  # 24 held of a donation of which nothing is left
            assert conn.execute("SELECT o_creator_rate FROM public.ledger_payout_shares(%s, now(), NULL, NULL)",
                                (c.sid,)).fetchone()[0] == 2400


def test_without_the_list_of_what_did_not_count_the_note_would_be_missing(new):
    c = _owing(new)
    c.don("D", 40)
    c.don("S", 100, due=False)
    c.mod("D", False)
    with _instead("public.ledger_not_counting(uuid, timestamptz)", _without("ORDER BY b.o_donation_id)", "LIMIT 0)")):
        assert c.notes() == {}


def test_without_the_filter_a_repeated_rejection_would_be_an_event(new):
    c = _owing(new)
    c.don("D", 40)
    c.mod("D", False)
    assert c.notes() == {("D", "X"): 40}
    c.mod("D", False)
    with _instead("public.ledger_creator_facts(uuid)", _without(
            "AND (a.new_status = 'rejected') <> (a.previous_status IS NOT DISTINCT FROM 'rejected')", "")):
        c.notes()
        assert c.lines() > 1


def test_without_the_rule_for_late_facts_the_creator_would_stay_stopped(new):
    c = _owing(new)
    c.don("D", 40)
    early = c.early()
    c.mod("D", False)
    assert c.notes() == {("D", "X"): 40}
    c.don("N", 60, late=early)
    with _instead(RECORD, _without("IF v_loss AND (e.o_kind = 'moderation' OR v_late) THEN",
                                   "IF v_loss AND e.o_kind = 'moderation' THEN")):
        assert c.stands() == (10, {("D", "X"): 40}, "records_differ")


@pytest.mark.parametrize("reason", ["records_differ", "debt_not_explained", "written_off_too_much"])
def test_without_the_check_the_payout_would_go_on(new, reason):
    c, otherwise = _owing(new), "carried_forward"
    c.don("D", 60)
    if reason == "debt_not_explained":
        c.silent("D", "rejected")
    else:
        c.mod("D", False)
        assert c.notes() == {("D", "X"): 50}
        if reason == "records_differ":
            with guards_off(NOTES[1]) as conn:
                conn.execute("UPDATE public.ledger_reinstatement_notes SET amount_inr_paise = 1 WHERE streamer_id = %s", (c.sid,))
        else:
            c.write_off("w", 50)
            c.mod("D", True)
            otherwise = "instructed"
    assert c.build() == reason
    with _instead(PROBLEM, _without(f"RETURN '{reason}';", "NULL;")):
        assert c.build() == otherwise


def test_without_the_stop_a_payout_would_follow_one_that_came_back(new):
    c = new()
    c.don("a", 100)
    assert c.pay() == 100
    c.void(-1)
    c.don("n", 50)
    assert c.build() == "exported_payout_voided"
    with _instead("public.ledger_payout_stop(uuid)", _without("RETURN 'exported_payout_voided';", "RETURN NULL;")):
        assert c.build() == "instructed"


def test_without_the_check_of_its_debts_a_written_off_deduction_could_be_credited(new):
    c, times, old = _written_off_and_lost(new)
    with _instead(ADJUST, _without("d.kind = 'adjustment' AND NOT EXISTS (", "false AND NOT EXISTS (")), _unconfirmed():
        c.adj("X", -50, at=times["X"])
        number, c.adjustment["X"] = c.adjustment["X"], old
        c.write_off("w", 50, at=times["w"], covers={"X": 50})
        c.adjustment["X"] = number
    c.adj("Y", 50, of="X")
    assert c.money() == (0, 0, 50)  # the same 50 a second time
