"""donation_audio_replay and realtime_emit on PostgreSQL, called directly and not through the application: a fully
reversed donation is refused by the functions themselves, a partly reversed one is not, and a donation is replayed once
in 10 seconds. The same rules through the application: tests/obs/test_obs_reversed_db.py, test_obs_replay_dedupe_db.py.
A creator can still decide on a fully reversed donation: the decision is saved, only its event is not written."""

import threading
import time

import pytest
from psycopg.types.json import Jsonb

from tests.dashboard.test_moderation_api import _actions, _donation, _moderate
from tests.integration import db, fixture_db, make_streamer, owned_creator, requires_db
from tests.obs.test_obs_db import outbox_rows, played
from tests.obs.test_obs_replay_dedupe_db import age_replays
from tests.obs.test_obs_reversed_db import paid, refund, replays, waiting_for_a_lock
from tests.payments.test_accounting_db import APPLY, _evidence, _ref

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
RUNTIME = ("hyperchat_app", "hyperchat_worker")
DONATION_EVENTS = ("new-donation", "vaani-celebration", "donation-updated", "audio-ready", "audio-now-playing")
FULL, PARTLY = [(10000,), (4000, 6000)], [(9999,), (4000,)]  # of INR 100


def call_replay(conn, sid, did) -> str:
    return conn.execute("SELECT public.donation_audio_replay(%s, %s, NULL, 'Dashboard')", (sid, did)).fetchone()[0]


def replay(sid, did, role="hyperchat_app") -> str:
    with db(role) as conn:
        return call_replay(conn, sid, did)


def emit(sid, event, did=None, role="hyperchat_app") -> bool:
    """One event as its own transaction; audio-now-playing with the claim of that transaction, as the player makes it."""
    with db(role) as conn, conn.transaction():
        if event == "audio-now-playing":
            conn.execute("UPDATE public.donations SET audio_played_at = now() WHERE id = %s", (did,))
        return conn.execute("SELECT public.realtime_emit(%s, %s, %s, %s)", (sid, event, did, Jsonb({}))).fetchone()[0]


def played_donation(slug, refunds=()) -> tuple[str, str, str]:
    """(creator, donation, payment) of an INR 100 donation that has played and was then refunded in these parts."""
    sid = make_streamer(slug)
    did, pid = paid(sid, audio_played_at="2026-12-01T00:00:00Z")
    for paise in refunds:
        refund(did, pid, paise)
    return sid, did, pid


def state(did) -> tuple:
    with fixture_db() as conn:
        return conn.execute("SELECT audio_played_at, audio_scheduled_at FROM public.donations WHERE id = %s",
                            (did,)).fetchone()


def while_locked(hold, call):
    """The answer of `call` that began while another transaction, after `hold(conn)`, held the donation's row lock."""
    answers = []
    worker = threading.Thread(target=lambda: answers.append(call()))
    with db() as conn, conn.transaction():
        hold(conn)
        worker.start()
        deadline = time.monotonic() + 10
        while not waiting_for_a_lock():
            assert time.monotonic() < deadline, "the call never waited"
            time.sleep(0.02)
        assert not answers
    worker.join(10)
    assert len(answers) == 1
    return answers[0]


# ── a fully reversed donation ───────────────────────────────────────────────

@pytest.mark.parametrize("role", RUNTIME)
@pytest.mark.parametrize("refunds", FULL)
def test_a_fully_reversed_donation_is_not_replayed(role, refunds):
    sid, did, _ = played_donation("authtest-rule-full", refunds)
    before = state(did)
    assert replay(sid, did, role) == "not_replayable"
    assert state(did) == before and replays(did) == 0


@pytest.mark.parametrize("refunds", PARTLY)
def test_a_partly_reversed_donation_is_replayed(refunds):
    sid, did, _ = played_donation("authtest-rule-part", refunds)
    assert replay(sid, did) == "replayed"
    assert played(did) is None and replays(did) == 1


@pytest.mark.parametrize("role", RUNTIME)
@pytest.mark.parametrize("event", DONATION_EVENTS)
@pytest.mark.parametrize("refunds, written", [*((r, False) for r in FULL), *((r, True) for r in PARTLY)])
def test_no_event_about_a_fully_reversed_donation_is_written(role, event, refunds, written):
    sid = make_streamer("authtest-rule-event")
    did, pid = paid(sid, moderation_status="auto_approved")  # what vaani-celebration needs
    for paise in refunds:
        refund(did, pid, paise)
    assert emit(sid, event, did, role) is written
    assert [e[0] for e in outbox_rows(sid)].count(event) == int(written)


def test_the_creators_other_events_are_still_written_after_a_reversal():
    sid, _, _ = played_donation("authtest-rule-totals", (10000,))
    with fixture_db() as conn:  # the reversal wrote its own totals events or not: start without one
        conn.execute("DELETE FROM public.realtime_outbox WHERE streamer_id = %s", (sid,))
    assert emit(sid, "goal-progress") and emit(sid, "leaderboard-updated")


@pytest.mark.parametrize("call, answer", [(replay, "not_replayable"), (lambda s, d: emit(s, "audio-ready", d), False)])
def test_a_call_that_waits_for_the_reversal_sees_it(call, answer):
    sid, did, pid = played_donation("authtest-rule-race")
    ref = _ref("refund")
    _evidence(did, pid, "refund", ref, "processed", 10000)
    got = while_locked(lambda conn: conn.execute(APPLY, (did, 10000, None, [], [ref])), lambda: call(sid, did))
    assert got == answer
    assert replays(did) == 0 and "audio-ready" not in [e[0] for e in outbox_rows(sid)]


# ── a creator's decision about a reversed donation ─────────────────────────

@pytest.mark.parametrize("before, action, after, totals", [
    ("pending", "approve", "approved", True), ("pending", "reject", "rejected", False),
    ("approved", "reject", "rejected", True)])
@pytest.mark.parametrize("paise, told", [(10000, False), (4000, True)])
def test_a_decision_is_saved_and_its_event_written_only_if_money_is_left(app, before, action, after, totals, paise, told):
    slug = "authtest-rule-decide"
    sid, headers = owned_creator(app, slug)
    did, pid = paid(sid, moderation_status=before)
    refund(did, pid, paise)
    with fixture_db() as conn:  # only the decision's own events count
        conn.execute("DELETE FROM public.realtime_outbox WHERE streamer_id = %s", (sid,))
    answer = _moderate(app, slug, did, action, headers)
    assert answer.status_code == 200, answer.text
    assert (answer.json()["result"], answer.json()["new_status"]) == ("applied", after)
    assert _donation(did)["status"] == after
    assert [(a["action_type"], a["previous_status"], a["new_status"]) for a in _actions(sid)] == [(action, before, after)]
    assert sorted(e[0] for e in outbox_rows(sid)) == (
        ["donation-updated"] * told + ["goal-progress", "leaderboard-updated"] * totals)


# ── one replay in 10 seconds ────────────────────────────────────────────────

def test_two_simultaneous_calls_give_exactly_one_replay():
    sid, did, _ = played_donation("authtest-rule-two")
    first = []
    second = while_locked(lambda conn: first.append(call_replay(conn, sid, did)), lambda: replay(sid, did))
    assert (first, second) == (["replayed"], "replayed_just_now") and replays(did) == 1


def test_a_second_replay_in_the_same_transaction_is_refused():
    sid, did, _ = played_donation("authtest-rule-same")
    with db() as conn, conn.transaction():
        assert [call_replay(conn, sid, did) for _ in range(2)] == ["replayed", "replayed_just_now"]
    assert replays(did) == 1


def test_a_refused_call_changes_nothing_and_a_later_one_passes():
    sid, did, _ = played_donation("authtest-rule-later")
    assert replay(sid, did) == "replayed"
    with fixture_db() as conn:  # the player claims it
        conn.execute("UPDATE public.donations SET audio_played_at = now() WHERE id = %s", (did,))
    before = state(did)
    age_replays(did, 5)
    assert replay(sid, did) == "replayed_just_now" and state(did) == before and replays(did) == 1
    age_replays(did, 6)
    assert replay(sid, did) == "replayed" and played(did) is None and replays(did) == 2


def test_the_wait_is_per_donation():
    sid, did, _ = played_donation("authtest-rule-other")
    other, _ = paid(sid)
    assert [replay(sid, did), replay(sid, other), replay(sid, did)] == ["replayed", "replayed", "replayed_just_now"]


def test_thirty_an_hour_per_creator_stays():
    sid, did, _ = played_donation("authtest-rule-rate")
    answers = []
    for _ in range(31):
        answers.append(replay(sid, did))
        age_replays(did, 11)
    assert answers == ["replayed"] * 30 + ["rate_limited"]
