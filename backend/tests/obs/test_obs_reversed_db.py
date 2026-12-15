"""REQ-P1 / REQ-P2 on PostgreSQL: a fully refunded or reversed donation is never replayed, claimed, announced or shown;
a partly refunded one still is. Reversals are applied as the API does it: evidence rows plus donation_accounting_apply.
"""

import threading
import time

import pytest

from app.obs import queue
from app.obs.queue import AudioQueue, NotReplayable
from app.payments.figures import FULLY_REVERSED
from app.realtime.outbox import OutboxQueue
from app.realtime.payloads import RealtimeRepository, Renderer, Skip
from tests.integration import DOMAIN, db, fixture_db, make_streamer, requires_db
from tests.jobs.test_jobs_db import factory, run
from tests.obs.test_obs_db import claim, obs, obs_token, outbox_rows, owner, played, queued, tts  # noqa: F401
from tests.obs.test_obs_picture_db import picture
from tests.payments.test_accounting_db import APPLY, _evidence, _paid, _ref, _settle, _state

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]


def paid(sid: str, *, minutes_ago: float = 1.0, **cols) -> tuple[str, str]:
    """A paid, approved INR 100 V2 donation waiting in the queue with its TTS: (donation id, payment id)."""
    did, pid = _paid(sid)
    cols = {"tts_audio_url": tts(sid, did), **cols}
    with fixture_db() as conn:
        conn.execute("UPDATE public.donations SET audio_scheduled_at = now() - make_interval(secs => %s) WHERE id = %s",
                     (minutes_ago * 60, did))
        for k, v in cols.items():
            conn.execute(f"UPDATE public.donations SET {k} = %s WHERE id = %s", (v, did))
    return did, pid


def refund(did: str, pid: str, paise: int) -> None:
    _evidence(did, pid, "refund", _ref("refund"), "processed", paise)
    _settle(did)


def replay(sid: str, did: str):
    return run(AudioQueue(factory()).replay(sid, did, actor_user_id=None, actor_label="Dashboard"))


def replays(did: str) -> int:
    with db() as conn:
        return conn.execute("SELECT count(*) FROM public.moderation_actions WHERE donation_id = %s AND "
                            "action_type = 'replay'", (did,)).fetchone()[0]


def now_playing(sid: str) -> int:
    return [e[0] for e in outbox_rows(sid)].count("audio-now-playing")


def rendered(event_name: str, sid: str):
    """What the publisher would send for the creator's newest open event of that name."""
    repo = RealtimeRepository(factory())
    for event in iter_events(sid):
        if event.event == event_name:
            return run(Renderer(repo).render(event))
    raise AssertionError(f"no {event_name} event")


def iter_events(sid: str):
    q = OutboxQueue(factory())
    while batch := [e for e in run(q.claim("authtest", 50)) if e.streamer_id == sid]:
        for e in batch:
            yield e
            run(q.finish(e, "published"))


# ── the claim ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("parts, plays", [((10000,), False), ((4000, 6000), False), ((9999,), True), ((4000,), True)])
def test_only_a_full_refund_leaves_the_queue(parts, plays):
    slug = "authtest-rev-claim"
    sid = make_streamer(slug)
    did, pid = paid(sid)
    for paise in parts:
        refund(did, pid, paise)
    assert _state(did)[0] == sum(parts)
    r = claim(sid, slug)
    assert (r.item is not None and r.item.donation["id"] == did) is plays
    assert (played(did) is not None) is plays and now_playing(sid) == int(plays)


def test_a_lost_dispute_for_the_full_amount_leaves_the_queue_and_the_next_item_plays():
    slug = "authtest-rev-lost"
    sid = make_streamer(slug)
    lost, pid = paid(sid, minutes_ago=5)
    _evidence(lost, pid, "dispute", _ref("dispute"), "lost", deducted=10000)
    _settle(lost)
    nxt, _ = paid(sid, minutes_ago=1)
    r = claim(sid, slug)
    assert r.item.donation["id"] == nxt and r.skipped == 0 and played(lost) is None


def test_no_retry_hint_for_a_reversed_item():
    slug = "authtest-rev-hint"
    sid = make_streamer(slug)
    did, pid = paid(sid, minutes_ago=-0.25)
    assert claim(sid, slug).retry_after is not None
    refund(did, pid, 10000)
    assert claim(sid, slug).retry_after is None


# ── replay ──────────────────────────────────────────────────────────────────

def test_a_fully_refunded_donation_is_not_replayed(obs):  # noqa: F811
    slug = "authtest-rev-api"
    sid, h = owner(obs, slug, "revapi" + DOMAIN)
    did, pid = paid(sid)
    claim(sid, slug)
    at, events = played(did), len(outbox_rows(sid))
    refund(did, pid, 10000)
    r = obs.post(f"/api/v1/dashboard/streamers/{slug}/donations/{did}/replay", headers=h)
    assert r.status_code == 409 and "refunded" in r.json()["error"]
    assert played(did) == at and replays(did) == 0
    assert [e[0] for e in outbox_rows(sid)[events:]].count("audio-ready") == 0


def test_a_partly_refunded_donation_is_replayed_subject_to_moderation():
    slug = "authtest-rev-part"
    sid = make_streamer(slug)
    did, pid = paid(sid)
    claim(sid, slug)
    refund(did, pid, 5000)
    replay(sid, did)
    assert claim(sid, slug).item.donation["id"] == did
    with fixture_db() as conn:
        conn.execute("UPDATE public.donations SET moderation_status = 'rejected' WHERE id = %s", (did,))
    with pytest.raises(NotReplayable):
        replay(sid, did)


# ── a reversal at the same moment ───────────────────────────────────────────

def waiting_for_a_lock() -> bool:
    with db() as conn:
        return bool(conn.execute("SELECT count(*) FROM pg_locks WHERE NOT granted").fetchone()[0])


def test_a_replay_that_waits_for_the_reversal_sees_it():
    """The reversal holds the donation's row lock, the replay waits for it and must judge what was committed."""
    slug = "authtest-rev-race"
    sid = make_streamer(slug)
    did, pid = paid(sid)
    claim(sid, slug)
    ref, outcome = _ref("refund"), []
    _evidence(did, pid, "refund", ref, "processed", 10000)

    def go():
        try:
            outcome.append(replay(sid, did))
        except NotReplayable:
            outcome.append("refused")
    worker = threading.Thread(target=go)
    with db() as conn, conn.transaction():
        conn.execute(APPLY, (did, 10000, None, [], [ref]))
        worker.start()
        deadline = time.monotonic() + 10
        while not waiting_for_a_lock():
            assert time.monotonic() < deadline, "the replay never waited"
            time.sleep(0.02)
    worker.join(10)
    assert outcome == ["refused"] and replays(did) == 0 and played(did) is not None


def test_a_claim_skips_an_item_its_reversal_still_holds():
    slug = "authtest-rev-held"
    sid = make_streamer(slug)
    did, pid = paid(sid)
    ref = _ref("refund")
    _evidence(did, pid, "refund", ref, "processed", 10000)
    with db() as conn, conn.transaction():
        conn.execute(APPLY, (did, 10000, None, [], [ref]))
        assert claim(sid, slug).item is None  # locked: skipped, not waited for
    assert claim(sid, slug).item is None and played(did) is None


def test_a_claim_judges_the_reversal_again_once_it_holds_the_row(monkeypatch):
    """A reversal can commit between the pick's snapshot and its row lock: the pick then still offers the donation.
    Modelled by a pick that does not see reversals at all; the claim must refuse it and leave it unplayed."""
    slug = "authtest-rev-stale"
    sid = make_streamer(slug)
    did, pid = paid(sid)
    refund(did, pid, 10000)
    stale = queue._PICK.replace(f"AND NOT {FULLY_REVERSED}", "")
    assert stale != queue._PICK
    monkeypatch.setattr(queue, "_PICK", stale)
    assert claim(sid, slug).item is None and played(did) is None and now_playing(sid) == 0


# ── what is announced and shown ─────────────────────────────────────────────

def test_a_reversal_before_publishing_stops_the_alert():
    slug = "authtest-rev-event"
    sid = make_streamer(slug)
    obs_token(sid)
    did, pid = paid(sid)
    claim(sid, slug)
    refund(did, pid, 10000)
    assert rendered("audio-now-playing", sid) == Skip("reversed")


def test_audio_ready_is_not_announced_for_a_reversed_donation():
    slug = "authtest-rev-ready"
    sid = make_streamer(slug)
    obs_token(sid)
    did, pid = paid(sid)
    claim(sid, slug)
    replay(sid, did)
    refund(did, pid, 10000)
    assert rendered("audio-ready", sid) == Skip("reversed")


def test_no_picture_of_a_reversed_donation(obs):  # noqa: F811
    slug = "authtest-rev-pic"
    sid = make_streamer(slug)
    hdr = {"x-obs-token": obs_token(sid)}
    did, pid = paid(sid, media_url=picture(slug), media_type="image")
    claim(sid, slug)
    path = f"/api/v1/obs/donations/{did}/picture"
    refund(did, pid, 4000)
    assert obs.post(path, headers=hdr).status_code == 200  # partly refunded: still shown
    refund(did, pid, 6000)
    assert obs.post(path, headers=hdr).status_code == 404
