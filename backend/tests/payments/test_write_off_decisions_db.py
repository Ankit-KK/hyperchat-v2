"""Migration 0150 on PostgreSQL, part 3: the two decisions about a write-off that was too high (deduct it again, or leave an
exact amount). Fixed numbers in rupees. First every worked example the owner approved on 2026-12-26, one test per row; then
what is refused, two at once, a restore, and single rules taken out, which changes the answer."""

import psycopg
import pytest

from tests.integration import fixture_db, requires_db
from tests.payments.owner_records import adjust, adjust_values, confirm, recorded_owner, shown
from tests.payments.test_creator_debt_records_db import (  # noqa: F401 (_ready, owner, new: the fixtures)
    Creator, _open, _owing, _ready, _unconfirmed, new, owner)
from tests.payments.test_creator_reserves_api_db import A, _send
from tests.payments.test_creator_reserves_db import (
    RECORD as ADJUST, _blocked, _count, _instead, _listed, _together, _without)
from tests.payments.test_ledger_db import LEDGER
from tests.payments.test_ledger_payout_db import BUILD, drop_alerts, rule  # noqa: F401 (the fixtures)
from tests.payments.test_payout_batches_db import _admin_session, api  # noqa: F401 (api: the fixture)
from tests.payments.test_payout_fence_db import _Run
from tests.stepup.test_stepup_db import guards_off

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active", "drop_alerts")]
STOPPED = "written_off_too_much"
WAYS = pytest.mark.parametrize("left", [False, True], ids=["deducted", "left"])
WRITE_OFFS = "public.ledger_write_offs_open(uuid)"
DEBTS = "public.ledger_creator_debts(uuid, timestamptz, uuid[], bigint, boolean, boolean)"


def _late(new, v=60) -> Creator:
    """100 paid, 50 deducted, 50 written off; then a donation N appears that was there before the write-off."""
    c = _owing(new)
    early = c.early()
    c.write_off("w", 50)
    assert c.stands() == (0, {}, None)
    c.don("N", v, late=early)
    return c


def _three(new) -> Creator:
    """D 20 and E 40 pay part of 60, both are rejected, the 60 are written off."""
    c = _owing(new, 60)
    c.don("D", 20)
    c.don("E", 40)
    assert c.money() == (0, 0, 0)
    c.mod("D", False)
    c.mod("E", False)
    assert c.money() == (0, 0, -60)
    c.write_off("w", 60)
    assert c.money() == (0, 0, 0) and c.stop() is None
    return c


def _two(new) -> Creator:
    """Two debts written off one after the other, then a donation of 60 from before both."""
    c = _owing(new)
    early = c.early()
    c.write_off("w", 50)
    c.adj("X2", -30)
    c.write_off("w2", 30)
    c.don("N", 60, late=early)
    assert c.stands() == (60, {}, STOPPED) and c.too_much() == {"w": (50, 0, 0, 50), "w2": (30, 0, 0, 30)}
    return c


def _rows(c) -> list:
    with fixture_db() as conn:
        return [r for r, in conn.execute("SELECT to_jsonb(j) FROM public.ledger_adjustments j WHERE streamer_id = %s ORDER BY id",
                                         (c.sid,))]


def _used(uid: str) -> tuple:
    """(approvals used, their further effects, their audit rows) of this account."""
    with fixture_db() as conn:
        return conn.execute(
            "SELECT (SELECT count(*) FROM public.stepup_grants WHERE user_id = %(u)s AND consumed_at IS NOT NULL), "
            "(SELECT count(*) FROM public.stepup_grant_effects e JOIN public.stepup_grants g ON g.id = e.grant_id "
            "WHERE g.user_id = %(u)s), "
            "(SELECT count(*) FROM public.stepup_events WHERE user_id = %(u)s AND event = 'grant_consumed')", {"u": uid}).fetchone()


# ── the worked examples ──

@WAYS
@pytest.mark.parametrize("late,open_,deducted,kept", [(60, 50, 10, 60), (30, 30, 0, 30)], ids=["example 1", "example 2"])
def test_a_late_donation_from_before_the_write_off(new, left, late, open_, deducted, kept):
    c = _late(new, late)
    assert c.stands() == (late, {}, STOPPED) and c.build() == STOPPED
    assert c.too_much() == {"w": (open_, 0, 0, open_)}
    c.decide("w", open_, left=left)
    pays = kept if left else deducted
    assert c.stands() == (pays, {}, None)
    assert c.too_much() == {"w": (open_, 0 if left else open_, open_ if left else 0, 0)}
    assert (c.pay() if pays else c.build()) == (pays or "nothing_payable")


@WAYS
def test_two_rejections_written_off_and_approved_again_one_by_one(new, left):
    """Example 3."""
    c = _three(new)
    c.mod("D", True)
    assert c.stands()[::2] == (20, STOPPED) and c.too_much() == {"w": (20, 0, 0, 20)}
    c.decide("w", 20, left=left)
    assert c.stands()[::2] == (20 if left else 0, None)
    c.mod("E", True)  # 40 more: not decided yet
    assert c.stands()[::2] == (60 if left else 40, STOPPED) and c.too_much()["w"][3] == 40
    c.decide("w", 40, left=left, name="second")
    assert c.stands()[::2] == (60 if left else 0, None)


def test_the_same_when_the_first_part_was_paid_in_between(new):
    c = _three(new)
    c.mod("D", True)
    c.decide("w", 20, left=True)
    assert c.pay() == 20
    c.mod("E", True)
    assert c.stands()[::2] == (40, STOPPED) and c.too_much()["w"][3] == 40
    c.decide("w", 40, left=True, name="second")
    assert c.pay() == 40


def test_the_same_amount_again_stays_decided_and_a_larger_one_does_not(new):
    c = _owing(new)
    one, two, three = c.early(), c.early(), c.early()
    c.write_off("w", 50)
    c.don("N", 30, late=one)
    c.decide("w", 30, left=True)
    c.mod("N", False)
    assert c.stands()[::2] == (0, None)
    c.don("N2", 30, late=two)
    assert c.stands()[::2] == (30, None)  # the same 30 again
    c.don("N3", 15, late=three)
    assert c.stands()[::2] == (45, STOPPED) and c.too_much() == {"w": (45, 0, 30, 15)}


@WAYS
def test_the_late_donation_is_refunded_before_the_decision(new, left):
    c = _late(new)
    c.share("N", 0)
    assert c.stands()[::2] == (0, STOPPED)  # a later refund does not end the stop
    c.decide("w", 50, left=left)
    assert c.stands()[::2] == (0 if left else -50, None)


@WAYS
def test_the_late_donation_is_refunded_after_the_decision(new, left):
    c = _late(new)
    c.decide("w", 50, left=left)
    c.share("N", 0)
    assert c.stands()[::2] == (0 if left else -50, None)


@WAYS
def test_the_late_donation_is_refunded_after_the_payout(new, left):
    c = _late(new)
    c.decide("w", 50, left=left)
    assert c.pay() == (60 if left else 10)
    c.share("N", 0)
    assert c.stands()[::2] == (-60, None)


def test_the_late_donation_is_rejected_before_the_decision(new):
    c = _late(new)
    c.mod("N", False)
    assert c.stands()[::2] == (0, None)  # it ends by itself
    c.decide("w", 1, want="above_unresolved")


@WAYS
def test_the_late_donation_is_rejected_after_the_decision_and_approved_again(new, left):
    c = _late(new)
    c.decide("w", 50, left=left)
    c.mod("N", False)
    assert c.stands()[::2] == (0 if left else -50, None)
    c.mod("N", True)
    assert c.stands() == (60 if left else 10, {}, None)


def test_both_ways_together(new):
    c = _late(new)
    c.decide("w", 30)
    assert c.stands()[::2] == (30, STOPPED) and c.too_much() == {"w": (50, 30, 0, 20)}
    assert c.decide("w", 21, left=True, want="above_unresolved")["unresolved_inr_paise"] == 2000
    c.decide("w", 20, left=True, name="rest")
    assert c.stands()[::2] == (30, None) and c.pay() == 30


# ── several write-offs, credits and later money ──

def test_a_deduction_makes_a_later_write_off_less_wrong(new):
    c = _two(new)
    assert c.decide("w2", 30, want="earlier_write_off_first")["id"] == c.adjustment["w"]
    c.decide("w", 50)
    assert c.stands()[::2] == (10, STOPPED) and c.too_much()["w2"] == (10, 0, 0, 10)
    c.decide("w2", 10, name="second")
    assert c.stands()[::2] == (0, None)


def test_an_amount_that_is_left_changes_nothing_for_a_later_write_off(new):
    c = _two(new)
    c.decide("w", 50, left=True)
    assert c.stands()[::2] == (60, STOPPED) and c.too_much()["w2"] == (30, 0, 0, 30)


def test_a_credit_that_takes_the_deduction_back_opens_the_question_again(new):
    c = _late(new)
    c.decide("w", 50)
    c.adj("back", 50, of="decision")
    assert c.stands()[::2] == (60, STOPPED) and c.too_much() == {"w": (50, 0, 0, 50)}


def _credited(new, second_first: bool) -> Creator:
    """The same facts in two orders: W1 is decided by a deduction, a second write-off follows a deduction of 30, and a credit
    takes the first deduction back. `second_first`: the second write-off comes before the decision."""
    c = _owing(new)
    early = c.early()
    c.write_off("w", 50)

    def second():
        c.adj("X2", -30)
        c.write_off("w2", 20)
    if second_first:
        second()
    c.don("N", 60, late=early)
    c.decide("w", 50)
    if not second_first:
        second()
    assert c.stands()[2] is None
    c.adj("back", 50, of="decision")
    assert c.stands()[2] == STOPPED and c.too_much()["w"] == (50, 0, 0, 50)
    c.decide("w", 50, left=True, name="kept")
    return c


ORDERS = pytest.mark.parametrize("second_first", [False, True], ids=["decided first", "second write-off first"])


@ORDERS
def test_a_credit_counts_for_a_later_write_off_in_every_order(new, second_first):
    """Without the second write-off the creator would have 30 now, so its 20 are too much."""
    c = _credited(new, second_first)
    assert c.stands()[::2] == (50, STOPPED) and c.too_much() == {"w": (50, 0, 50, 0), "w2": (20, 0, 0, 20)}
    c.decide("w2", 20, name="last")
    assert c.stands()[::2] == (30, None)


def test_a_rejection_after_the_deduction_is_repaired_by_a_credit(new, owner):
    c = _late(new)

    def listed() -> tuple:
        x, = _listed("ledger_creator_adjustments_list", owner, c.sid)["written_off_too_much"]
        return tuple(x[k] // 100 for k in ("too_much_inr_paise", "deducted_inr_paise", "unresolved_inr_paise",
                                           "decided_above_inr_paise"))
    c.decide("w", 50)
    assert listed() == (50, 50, 0, 0)
    c.mod("N", False)
    assert c.stands()[::2] == (-50, None) and listed() == (0, 50, 0, 50)
    c.adj("above", 51, of="decision", want="above_deduction")
    c.adj("back", 50, of="decision")
    assert c.stands() == (0, {("N", "decision"): 50}, None)  # nothing is owed; the note about the rejection stays, as every note
    assert _listed("ledger_creator_adjustments_list", owner, c.sid)["written_off_too_much"] == []
    c.mod("N", True)  # and the question is open again
    assert c.stands()[::2] == (60, STOPPED) and c.too_much() == {"w": (50, 0, 0, 50)}


@WAYS
def test_later_earnings_are_paid_as_ever_and_the_debt_is_explained_once(new, left):
    c = _late(new)
    c.decide("w", 50, left=left)
    c.don("Z", 7)
    assert c.stands() == (67 if left else 17, {}, None)
    c.mod("N", False)  # after a deduction 50 are owed again, 7 of them covered by Z
    assert c.stands() == ((7, {}, None) if left else (-43, {("N", "decision"): 43}, None))


# ── what a decision never touches ──

@WAYS
def test_nothing_earlier_changes_and_an_amount_left_is_no_money(new, left):
    c = _late(new)
    before = _rows(c)
    with fixture_db() as conn:
        entries = conn.execute("SELECT count(*) FROM public.ledger_entries").fetchone()
    c.decide("w", 50, left=left)
    rows = _rows(c)
    assert rows[:-1] == before and rows[-1]["resolves_id"] == c.adjustment["w"]
    assert (rows[-1]["kind"], rows[-1]["amount_inr_paise"], rows[-1]["left_inr_paise"]) == (
        ("write_off_left", 0, 5000) if left else ("adjustment", -5000, None))
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.ledger_entries").fetchone() == entries


@pytest.mark.parametrize("change", ["amount_inr_paise = 5000", "left_inr_paise = NULL", "resolves_id = NULL",
                                    "undoes_id = resolves_id", "kind = 'adjustment'"])
def test_a_row_that_leaves_money_is_never_an_amount(new, change):
    c = _late(new)
    c.decide("w", 50, left=True)
    with pytest.raises(psycopg.errors.CheckViolation), guards_off("ledger_adjustments") as conn:
        conn.execute(f"UPDATE public.ledger_adjustments SET {change} WHERE id = %s", (c.adjustment["decision"],))


@WAYS
def test_a_reserve_stays(new, left):
    c = _late(new)
    c.fix(20)
    assert c.money() == (20, 0, 40)
    c.decide("w", 50, left=left)
    assert c.stop() is None and c.money() == ((20, 0, 40) if left else (10, 0, 0))  # a deduction uses the held money first


@WAYS
def test_another_stop_stays_and_refuses_the_decision(new, left):
    c = _late(new)
    assert c.stands()[2] == STOPPED
    with _unconfirmed():
        c.decide("w", 50, left=left, want="restore_unconfirmed")
    c.void(0)
    c.decide("w", 50, left=left, want="exported_payout_voided")
    assert c.build() == "exported_payout_voided" and c.too_much()["w"][3] == 50


@WAYS
def test_a_decision_waits_for_the_open_payout(new, left):
    c = _owing(new)
    early = c.early()
    c.write_off("w", 50)
    c.don("m", 5)
    c.batch()
    c.don("N", 60, late=early)
    c.decide("w", 50, left=left, want="earlier_payout_open")


# ── what is refused ──

@WAYS
def test_one_paisa_above_the_open_amount_is_refused_and_nothing_is_stored(new, owner, left):
    c = _late(new)
    before, marks = _rows(c), _count("ledger_reinstatement_marks")
    kind, amount = ("write_off_left", 5001) if left else ("adjustment", -5001)
    assert adjust(owner, c.sid, kind, amount, resolves=c.adjustment["w"]) == {"result": "above_unresolved",
                                                                              "unresolved_inr_paise": 5000}
    assert _rows(c) == before and _count("ledger_reinstatement_marks") == marks


def test_the_amount_is_measured_when_the_decision_is_stored(new, owner):
    """The donation is rejected after the owner has signed."""
    c = _late(new)
    result = adjust(owner, c.sid, "write_off_left", 5000, resolves=c.adjustment["w"], before=lambda _: c.mod("N", False))
    assert result == {"result": "above_unresolved", "unresolved_inr_paise": 0}


def test_only_an_earlier_write_off_of_this_creator_can_be_named(new, owner):
    c, other = _late(new), _late(new)
    for wrong in (c.adjustment["X"], other.adjustment["w"], 9_000_000_000):
        for kind, amount in (("adjustment", -100), ("write_off_left", 100)):
            assert adjust(owner, c.sid, kind, amount, resolves=wrong) == {"result": "write_off_mismatch"}


@pytest.mark.parametrize("kind,amount,more", [
    ("write_off_left", 100, {"resolves": None}), ("write_off_left", -100, {}), ("adjustment", 100, {}), ("write_off", 100, {}),
    ("fee_waiver", 100, {}), ("adjustment", -100, {"undoes": "X"})])
def test_a_decision_has_one_of_two_forms(new, owner, kind, amount, more):
    c = _late(new)
    values = {"resolves": c.adjustment["w"], **{k: v and c.adjustment[v] for k, v in more.items()}}
    assert adjust(owner, c.sid, kind, amount, **values) == {"result": "bad_request"}


@pytest.mark.parametrize("signed", [{"resolves": None}, {"kind": "adjustment"}, {"amount_inr_paise": 4000},
                                    {"reason": "test: another reason"}])
def test_the_passkey_names_every_value(new, owner, signed):
    """The database refuses it as an error of the approval, not as an answer, and everything is undone."""
    c = _late(new)
    before = _rows(c), _used(owner)
    with pytest.raises(psycopg.errors.InsufficientPrivilege,
                       match=f"presented a step-up grant: ledger.creator.adjustment on creator-adjustment:{c.sid} needs its own"):
        adjust(owner, c.sid, "write_off_left", 5000, resolves=c.adjustment["w"], signed=signed)
    assert (_rows(c), _used(owner)) == before and c.too_much()["w"] == (50, 0, 0, 50)
    # the same request with an approval of exactly its values
    assert adjust(owner, c.sid, "write_off_left", 5000, resolves=c.adjustment["w"])["result"] == "recorded"
    assert len(_rows(c)) == len(before[0]) + 1 and c.too_much()["w"] == (50, 0, 50, 0)
    used, effects, audited = before[1]  # an effect is a second write of the same action; here is only one
    assert _used(owner) == (used + 1, effects, audited + 1)


# ── again, and two at once ──

@WAYS
def test_the_same_request_again_gives_the_first_result(new, owner, left):
    c = _late(new)
    kind, amount = ("write_off_left", 5000) if left else ("adjustment", -5000)
    same = {"resolves": c.adjustment["w"], "evidence_ref": "Letter 9", "evidence_sha256": "9" * 64}
    first = adjust(owner, c.sid, kind, amount, **same)
    assert first["result"] == "recorded"
    assert adjust(owner, c.sid, kind, amount, **same) == {"result": "already_recorded", "id": first["id"]}
    assert len(_rows(c)) == 3


@pytest.mark.parametrize("ways", [(False, False), (False, True), (True, False), (True, True)],
                         ids=["deduct twice", "deduct and leave", "leave and deduct", "leave twice"])
def test_two_decisions_at_once_are_together_never_above_the_open_amount(new, owner, ways):
    c = _late(new)

    def decide(left, **kw):
        return adjust(owner, c.sid, "write_off_left" if left else "adjustment", 3000 if left else -3000,
                      resolves=c.adjustment["w"], **kw)
    one, two = _together(lambda after: decide(ways[0], after=after), lambda ok: decide(ways[1], approved=ok))
    assert one["result"] == "recorded" and two == {"result": "above_unresolved", "unresolved_inr_paise": 2000}
    with fixture_db() as conn:
        assert conn.execute("SELECT o_open FROM public.ledger_write_offs_open(%s)", (c.sid,)).fetchone()[0] == 2000


def test_the_same_request_twice_at_once_is_one_decision(new, owner):
    c = _late(new)
    same = {"resolves": c.adjustment["w"], "evidence_ref": "Letter 9", "evidence_sha256": "9" * 64}
    one, two = _together(lambda after: adjust(owner, c.sid, "write_off_left", 2000, after=after, **same),
                         lambda ok: adjust(owner, c.sid, "write_off_left", 2000, approved=ok, **same))
    assert (one["result"], two) == ("recorded", {"result": "already_recorded", "id": one["id"]})


def test_a_decision_beside_a_calculation_waits_and_then_sees_its_payout(new, owner):
    c = _late(new)
    c.decide("w", 50, left=True)
    with _open(BUILD, (c.sid, c.now()), LEDGER) as one:
        two = _Run(lambda: adjust(owner, c.sid, "adjustment", -100, resolves=c.adjustment["w"]))
        assert _blocked(), "the decision did not wait"
    assert one[0] == "instructed" and two.value() == {"result": "earlier_payout_open"}


# ── after a restore ──

@WAYS
def test_a_lost_decision_is_entered_again_with_its_time_before_the_confirmation(new, left):
    c = _late(new)
    original = c.now()
    assert c.stands()[::2] == (60, STOPPED)  # the restored database has lost the decision
    with _unconfirmed():
        c.decide("w", 50, left=left, want="restore_unconfirmed")  # a new one waits
        c.decide("w", 50, left=left, at=original)
    assert c.stands()[::2] == (60 if left else 10, None)
    row = _rows(c)[-1]
    assert row["recorded_at"] < row["entered_at"]
    c.decide("w", 50, left=left, at=original, want="already_confirmed", name="late")


@WAYS
def test_decisions_entered_again_are_together_never_above_the_write_off(new, left):
    c = _late(new)
    original = c.now()
    with _unconfirmed():
        c.decide("w", 30, at=original)
        assert c.decide("w", 21, left=left, at=original, want="above_unresolved", name="more")["unresolved_inr_paise"] == 2000
        c.decide("w", 20, left=left, at=original, name="more")


@WAYS
def test_a_deduction_and_its_credit_entered_again_leave_room_for_no_more_than_the_write_off(new, left):
    c = _late(new)
    one, two, three = c.now(), c.now(), c.now()
    with _unconfirmed():
        c.decide("w", 50, at=one)
        assert c.decide("w", 1, left=left, at=three, want="above_unresolved", name="early")["unresolved_inr_paise"] == 0
        c.adj("back", 50, of="decision", at=two)
        c.adj("more", 1, of="decision", at=two, want="above_deduction")
        c.decide("w", 50, left=left, at=three, name="second")
        assert c.decide("w", 1, left=left, at=three, want="above_unresolved", name="more")["unresolved_inr_paise"] == 0
    assert c.stands()[::2] == (60 if left else 10, None)


def test_the_owner_sees_before_the_confirmation_where_more_was_decided_than_is_too_much(new, owner):
    """Shown, not refused."""
    c, other = _late(new), _late(new)
    other.decide("w", 50)
    c.decide("w", 30)
    c.decide("w", 20, left=True, name="rest")
    assert _listed("ledger_payout_restore_state", owner)["decided_above"] == []
    c.mod("N", False)
    with _unconfirmed():
        state = _listed("ledger_payout_restore_state", owner)
        assert state["confirmed"] is False and state["decided_above"] == [
            {"streamer_id": str(c.sid), "write_off_id": c.adjustment["w"], "too_much_inr_paise": 0, "deducted_inr_paise": 3000,
             "left_inr_paise": 2000, "decided_above_inr_paise": 5000}]
        assert confirm(owner)["result"] == "recorded"


def test_a_decision_is_never_entered_with_a_time_before_its_write_off(new):
    c = _owing(new)
    before = c.now()
    c.write_off("w", 50)
    with _unconfirmed():
        c.decide("w", 50, left=True, at=before, want="write_off_mismatch")


def test_the_confirmation_covers_what_was_decided(new):
    c = _late(new)
    before = shown()
    c.decide("w", 50, left=True)
    first = shown()
    assert first["adjustments"] == before["adjustments"] + 1
    with guards_off("ledger_adjustments") as conn:
        conn.execute("UPDATE public.ledger_adjustments SET left_inr_paise = 4000 WHERE id = %s", (c.adjustment["decision"],))
    assert shown()["fingerprint_sha256"] != first["fingerprint_sha256"]


# ── the routes ──

def test_the_owner_decides_over_the_api_and_a_deduction_is_the_default(new, api):  # noqa: F811
    c = _late(new)
    session = b, *_, uid = _admin_session(api, "decideapi")
    path, target = f"/ledger/creators/{c.sid}/adjustments", f"creator-adjustment:{c.sid}"

    def send(amount: int, kind=None):
        values = adjust_values(kind or "adjustment", amount, resolves=c.adjustment["w"])
        signed = {**{k: v for k, v in values.items() if k != "covers"}, "currency": "INR", "covers_sha256": None}
        body = values if kind else {k: v for k, v in values.items() if k != "kind"}
        return _send(session, path, body, "ledger.creator.adjustment", target, signed)

    def listed() -> tuple:
        x, = b.get(A + path).json()["written_off_too_much"]
        assert (x["write_off_id"], x["amount_inr_paise"], x["too_much_inr_paise"]) == (c.adjustment["w"], 5000, 5000)
        open_ = x["unresolved_inr_paise"]
        assert x.get("ways") == ([
            {"way": "deduct", "default": True, "kind": "adjustment", "amount_inr_paise": -open_},
            {"way": "leave", "default": False, "kind": "write_off_left", "amount_inr_paise": open_}] if open_ else None)
        assert "text" not in x
        return x["deducted_inr_paise"], x["left_inr_paise"], open_
    with recorded_owner(uid):
        assert listed() == (0, 0, 5000)
        r = send(-5001)
        assert (r.status_code, r.json()["code"]) == (409, "above_unresolved") and "5000 paise" in r.text
        with fixture_db() as conn:  # the passkey approval is not used up
            assert conn.execute("SELECT count(*) FROM public.stepup_grants WHERE target = %s AND consumed_at IS NULL",
                                (target,)).fetchone()[0] == 1
        assert send(100).json()["code"] == "bad_request"  # leaving is never a side effect
        assert send(-3000).status_code == 201 and listed() == (3000, 0, 2000)
        assert send(2000, kind="write_off_left").status_code == 201 and listed() == (3000, 2000, 0)
    kept, deducted, *_ = b.get(A + path).json()["adjustments"]
    assert (deducted["kind"], deducted["amount_inr_paise"], deducted["left_with_creator"]) == ("adjustment", -3000, None)
    assert (kept["kind"], kept["amount_inr_paise"]) == ("write_off_left", 0) and "left_inr_paise" not in kept
    assert kept["left_with_creator"] == {"write_off_id": c.adjustment["w"], "inr_paise": 2000, "reason": kept["reason"]}
    c.mod("N", False)
    x, = b.get(A + path).json()["written_off_too_much"]
    assert (x["decided_above_inr_paise"], "ways" in x) == (5000, False) and "credit that names the deduction" in x["text"]


def test_the_list_over_all_creators_names_no_open_write_off(new, owner):
    c = _late(new)
    assert _listed("ledger_creator_adjustments_list", owner, c.sid)["written_off_too_much"][0]["unresolved_inr_paise"] == 5000
    assert _listed("ledger_creator_adjustments_list", owner, None)["written_off_too_much"] is None


# ── single rules taken out ──

@WAYS
def test_without_what_was_decided_the_stop_would_never_end(new, left):
    c = _late(new)
    c.decide("w", 50, left=left)
    assert c.stands()[2] is None
    with _instead(WRITE_OFFS, _without("GREATEST(m.too_much - r.deducted - r.kept, 0)", "GREATEST(m.too_much - r.deducted, 0)"
                                       if left else "GREATEST(m.too_much - r.kept, 0)")):
        assert c.stop() == STOPPED


@WAYS
def test_without_the_limit_more_than_the_open_amount_would_be_decided(new, left):
    c = _late(new)
    with _instead(ADJUST, _without("abs(p_amount_inr_paise) > w.unresolved", "false")):
        c.decide("w", 51, left=left)
    assert c.too_much()["w"][1:3] == ((0, 51) if left else (51, 0))


def test_without_the_order_the_creator_would_pay_twice(new):
    c = _two(new)
    with _instead(ADJUST, _without("w.unresolved > 0 AND w.oldest <> p_resolves", "false")):
        c.decide("w2", 30, name="first")
        c.decide("w", 50, name="second")
    assert c.money() == (0, 0, -20)


def test_without_the_effect_on_later_write_offs_the_creator_would_pay_twice(new):
    c = _two(new)
    with _instead(DEBTS, _without("- COALESCE(cut.amount, 0) -", "-")):
        c.decide("w", 50)
        assert c.too_much()["w2"][3] == 30
        c.decide("w2", 30, name="second")
        assert c.money() == (0, 0, -20)


@ORDERS
def test_without_the_credit_the_answer_would_depend_on_the_order(new, second_first):
    c = _credited(new, second_first)
    with _instead(DEBTS, _without("OR v.undoes_id = k.id", "OR (v.undoes_id = k.id AND k.recorded_at > p_at)")):
        assert c.too_much()["w2"][3] == (20 if second_first else 0)
        assert c.stop() == (STOPPED if second_first else None)


def test_without_the_exception_the_decision_itself_would_be_refused(new):
    c = _late(new)
    with _instead(ADJUST, _without("WHEN p_resolves IS NULL OR w.problem <> 'written_off_too_much' THEN", "WHEN true THEN")):
        c.decide("w", 50, want=STOPPED)
