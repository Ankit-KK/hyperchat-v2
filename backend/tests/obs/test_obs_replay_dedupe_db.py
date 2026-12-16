"""REQ-P3 on PostgreSQL: repeated or simultaneous replay requests for a donation give one replay; a later one works."""

import asyncio

import pytest

from app.obs.queue import REPLAY_COOLDOWN_SECONDS, AudioQueue, ReplayedJustNow
from tests.integration import DOMAIN, fixture_db, make_streamer, requires_db
from tests.jobs.test_jobs_db import factory, run
from tests.obs.test_obs_db import claim, obs, outbox_rows, owner, played, queued  # noqa: F401 (obs: a fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env")]


def replay(sid, did):
    return AudioQueue(factory()).replay(sid, did, actor_user_id=None, actor_label="Dashboard")


def events(sid, name):
    return [e[0] for e in outbox_rows(sid)].count(name)


def age_replays(did, seconds):
    with fixture_db() as conn:  # the audit is append-only for the runtime roles
        conn.execute("UPDATE public.moderation_actions SET created_at = created_at - make_interval(secs => %s) "
                     "WHERE donation_id = %s", (seconds, did))


def test_ten_requests_play_once_even_when_the_player_claims_in_between(obs):  # noqa: F811
    slug = "authtest-dup-ten"
    sid, h = owner(obs, slug, "dupten" + DOMAIN)
    did = queued(sid)
    claim(sid, slug)
    url = f"/api/v1/dashboard/streamers/{slug}/donations/{did}/replay"
    codes, plays = [], 0
    for _ in range(10):
        r = obs.post(url, headers=h)
        codes.append(r.status_code)
        plays += claim(sid, slug).item is not None
    assert codes == [200] + [409] * 9 and plays == 1
    assert "moment ago" in r.json()["error"]
    assert events(sid, "audio-ready") == 1


def test_simultaneous_requests_cannot_both_succeed():
    slug = "authtest-dup-race"
    sid = make_streamer(slug)
    did = queued(sid)
    claim(sid, slug)

    async def go():
        return await asyncio.gather(*(replay(sid, did) for _ in range(8)), return_exceptions=True)
    results = run(go())
    assert sorted(type(r).__name__ for r in results) == ["ReplayedJustNow"] * 7 + ["dict"]
    assert events(sid, "audio-ready") == 1 and played(did) is None


def test_a_later_replay_and_another_donations_replay_work():
    slug = "authtest-dup-later"
    sid = make_streamer(slug)
    did, other = queued(sid, minutes_ago=2), queued(sid)
    claim(sid, slug), claim(sid, slug)
    run(replay(sid, did))
    run(replay(sid, other))  # the cooldown is per donation; a replay touches only the donation it names (REQ-P4)
    assert [claim(sid, slug).item.donation["id"] for _ in range(2)] == [did, other]
    with pytest.raises(ReplayedJustNow):
        run(replay(sid, did))
    assert played(did) is not None
    age_replays(did, REPLAY_COOLDOWN_SECONDS + 1)
    run(replay(sid, did))
    assert claim(sid, slug).item.donation["id"] == did


def test_thirty_an_hour_stays(obs):  # noqa: F811
    slug = "authtest-dup-rate"
    sid, h = owner(obs, slug, "duprate" + DOMAIN)
    did = queued(sid)
    url = f"/api/v1/dashboard/streamers/{slug}/donations/{did}/replay"
    codes = []
    for _ in range(31):
        codes.append(obs.post(url, headers=h).status_code)
        age_replays(did, REPLAY_COOLDOWN_SECONDS + 1)
    assert codes == [200] * 30 + [429]
