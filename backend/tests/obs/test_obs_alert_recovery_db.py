"""REQ-OBS-1 on PostgreSQL (docs/obs-alert-recovery.md): an overlay that connects after the audio started gets the newest
alert of the last 30 seconds, as its event was sent; audio needs no overlay and never plays twice."""

import pytest

from app.realtime.outbox import OutboxQueue
from app.realtime.payloads import RealtimeRepository, Renderer
from tests.integration import FRONT, db, fixture_db, make_streamer, requires_db
from tests.jobs.test_jobs_db import factory, run
from tests.obs.test_obs_db import obs, obs_token, queued  # noqa: F401 (obs: a fixture)
from tests.obs.test_obs_picture_db import picture
from tests.obs.test_obs_reversed_db import paid, refund

pytestmark = [requires_db, pytest.mark.usefixtures("env")]
CURRENT = "/api/v1/obs/alerts/current"


def play(client, token) -> str | None:
    """What a player claims (no overlay is ever connected in these tests)."""
    r = client.post("/api/v1/obs/audio/claim", headers={"x-obs-token": token})
    return r.json()["donation_id"] if r.status_code == 200 else None


def current(client, token):
    r = client.get(CURRENT, headers={"x-obs-token": token})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    return r.json()["alert"]


def as_owner(sql, *params):
    with fixture_db() as conn:
        conn.execute(sql, params)


def started(slug) -> tuple[str, str]:
    sid = make_streamer(slug)
    return sid, obs_token(sid)


def test_the_missed_alert_is_the_event_as_published(obs):  # noqa: F811
    sid, token = started("authtest-rec-same")
    assert current(obs, token) is None
    did = queued(sid, name="Asha")
    assert play(obs, token) == did  # audio with no overlay and realtime off
    before = current(obs, token)
    queue = OutboxQueue(factory())
    (event,) = [e for e in run(queue.claim("authtest", 50)) if e.streamer_id == sid]
    sent = run(Renderer(RealtimeRepository(factory()), "/obs/silence.mp3").render(event))
    assert before == {"event": "audio-now-playing", "data": sent.data} and sent.data["donation"]["name"] == "Asha"
    for status in ("published", "skipped", "failed"):  # whatever became of the delivery
        as_owner("UPDATE public.realtime_outbox SET status = %s, locked_by = NULL, locked_until = NULL WHERE id = %s",
                 status, event.id)
        assert current(obs, token) == before


def test_only_the_newest_and_only_for_30_seconds(obs):  # noqa: F811
    sid, token = started("authtest-rec-window")
    queued(sid, minutes_ago=3)
    second = queued(sid, minutes_ago=2)
    play(obs, token), play(obs, token)
    assert current(obs, token)["data"]["donation"]["id"] == second
    as_owner("UPDATE public.realtime_outbox SET created_at = now() - interval '25 seconds' WHERE streamer_id = %s", sid)
    assert current(obs, token) is not None
    as_owner("UPDATE public.realtime_outbox SET created_at = now() - interval '31 seconds' WHERE streamer_id = %s", sid)
    assert current(obs, token) is None


@pytest.mark.parametrize("change", ["moderation_status = 'rejected'", "moderation_status = 'pending'"])
def test_a_donation_rejected_since_is_not_recovered_nor_is_an_older_one(obs, change):  # noqa: F811
    sid, token = started("authtest-rec-rejected")
    queued(sid, minutes_ago=3)
    did = queued(sid, minutes_ago=2)
    play(obs, token), play(obs, token)
    as_owner(f"UPDATE public.donations SET {change} WHERE id = %s", did)
    assert current(obs, token) is None


def test_a_fully_reversed_donation_is_not_recovered_a_partly_reversed_one_is(obs, accounting_active):  # noqa: F811
    sid, token = started("authtest-rec-reversed")
    did, pid = paid(sid)
    assert play(obs, token) == did
    refund(did, pid, 4000)
    assert current(obs, token)["data"]["donation"]["id"] == did
    refund(did, pid, 6000)
    assert current(obs, token) is None


def test_a_hidden_message_stays_hidden_and_nothing_is_signed(obs):  # noqa: F811
    slug = "authtest-rec-hidden"
    sid, token = started(slug)
    queued(sid, message="do not show this", visible=False)
    play(obs, token)
    r = obs.get(CURRENT, headers={"x-obs-token": token})
    assert r.json()["alert"]["data"]["donation"]["message"] is None and "do not show this" not in r.text
    did = queued(sid, message=None, media_url=picture(slug), media_type="image")
    assert play(obs, token) == did
    r = obs.get(CURRENT, headers={"x-obs-token": token})
    assert r.json()["alert"]["data"]["donation"]["id"] == did and "Signature" not in r.text  # the picture route signs
    assert obs.post(f"/api/v1/obs/donations/{did}/picture", headers={"x-obs-token": token}).status_code == 200


def test_only_the_tokens_own_creator_and_a_valid_token(obs):  # noqa: F811
    sid, token = started("authtest-rec-mine")
    _, other = started("authtest-rec-theirs")
    queued(sid)
    play(obs, token)
    assert current(obs, other) is None
    assert obs.get(CURRENT).status_code == 401
    assert obs.get(CURRENT, headers={"x-obs-token": token, "origin": "https://evil.example"}).status_code == 403
    assert obs.get(CURRENT, headers={"x-obs-token": token, "origin": FRONT}).status_code == 200
    as_owner("UPDATE public.obs_tokens SET pusher_channel_scope = '{settings}' WHERE streamer_id = %s", sid)
    assert obs.get(CURRENT, headers={"x-obs-token": token}).status_code == 403
    as_owner("UPDATE public.obs_tokens SET is_active = false WHERE streamer_id = %s", sid)
    assert obs.get(CURRENT, headers={"x-obs-token": token}).status_code == 401


def test_audio_never_plays_twice_after_a_restart_a_second_player_or_a_recovery(obs):  # noqa: F811
    sid, token = started("authtest-rec-once")
    second = obs_token(sid)
    did = queued(sid)
    assert play(obs, token) == did
    for t in (token, second):  # the player restarts, and a second source opens: each loads its session and claims
        assert obs.get("/api/v1/obs/session", headers={"x-obs-token": t}).status_code == 200
        assert current(obs, t)["data"]["donation"]["id"] == did  # reading it claims nothing
        assert play(obs, t) is None
    with db() as conn:
        n = conn.execute("SELECT count(*) FROM public.realtime_outbox WHERE streamer_id = %s AND "
                         "event = 'audio-now-playing'", (sid,)).fetchone()[0]
    assert n == 1


def test_a_missed_celebration_is_recovered_too(obs):  # noqa: F811
    sid, token = started("authtest-rec-vaani")
    did = queued(sid, message="!vaani")
    as_owner("INSERT INTO public.realtime_outbox (streamer_id, channel, event, subject_id) "
             "VALUES (%s, 'alerts', 'vaani-celebration', %s)", sid, did)
    alert = current(obs, token)
    assert alert["event"] == "vaani-celebration" and alert["data"]["donation_id"] == did
