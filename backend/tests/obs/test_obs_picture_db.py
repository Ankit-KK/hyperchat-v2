"""POST /api/v1/obs/donations/{id}/picture on PostgreSQL: the alerts overlay's donor picture. One signed URL for an alert
the token's creator is playing now; every other case is the same 404, and the URL is never logged."""

from datetime import UTC, datetime, timedelta

import pytest

from app.routers.obs import obs_router
from app.security.crypto import sha256_hex
from tests.integration import db, make_streamer, requires_db
from tests.obs.test_obs_db import BASE, STORE, obs, obs_token, queued  # noqa: F401 (obs is a fixture)

pytestmark = requires_db
NOT_FOUND = {"error": "Picture not found"}  # error bodies carry the message only


def picture(slug: str, n: int = 1) -> str:
    return f"{BASE}/donation-media/{slug}_{1800000000000 + n}_{'a' * 32}.png"


def ask(client, token: str, did: str, **headers):
    return client.post(f"/api/v1/obs/donations/{did}/picture", headers={"x-obs-token": token, **headers})


def playing(client, token: str) -> str:
    r = client.post("/api/v1/obs/audio/claim", headers={"x-obs-token": token})
    assert r.status_code == 200
    return r.json()["donation_id"]


def test_the_picture_of_an_alert_playing_now(obs):
    slug = "authtest-pic-ok"
    sid = make_streamer(slug)
    token = obs_token(sid)
    url = picture(slug)
    did = queued(sid, message=None, media_url=url, media_type="image")
    assert ask(obs, token, did).status_code == 404  # not played yet
    assert playing(obs, token) == did
    r = ask(obs, token, did)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store" and "set-cookie" not in r.headers
    assert r.json() == {"media_url": STORE.presign_get(url), "expires_in": 120}
    assert ask(obs, token, did, origin="https://evil.example").status_code == 403
    assert obs.post(f"/api/v1/obs/donations/{did}/picture").status_code == 401


@pytest.mark.parametrize("cols", [
    {"payment": "pending"}, {"payment": "failed"}, {"moderation": "pending"}, {"moderation": "rejected"},
])
def test_only_a_paid_approved_donation(obs, cols):
    slug = "authtest-pic-rules"
    sid = make_streamer(slug)
    token = obs_token(sid)
    did = queued(sid, message=None, media_url=picture(slug), audio_played_at=datetime.now(UTC), **cols)
    assert ask(obs, token, did).json() == NOT_FOUND


def test_only_while_it_was_played_recently(obs):
    slug = "authtest-pic-recent"
    sid = make_streamer(slug)
    token = obs_token(sid)
    old = queued(sid, message=None, media_url=picture(slug), audio_played_at=datetime.now(UTC) - timedelta(minutes=10))
    fresh = queued(sid, message=None, media_url=picture(slug, 2), audio_played_at=datetime.now(UTC) - timedelta(minutes=1))
    assert ask(obs, token, old).json() == NOT_FOUND
    assert ask(obs, token, fresh).status_code == 200


def test_never_another_creators_donation_or_picture(obs):
    a, b = "authtest-pic-a", "authtest-pic-b"
    sid_a, sid_b = make_streamer(a), make_streamer(b)
    token_a = obs_token(sid_a)
    now = datetime.now(UTC)
    theirs = queued(sid_b, message=None, media_url=picture(b), audio_played_at=now)
    assert ask(obs, token_a, theirs).json() == NOT_FOUND
    for foreign in (picture(b, 3), f"https://elsewhere.example/donation-media/{a}_1800000000004_{'b' * 32}.png",
                    f"{BASE}/donation-media/{a}_1800000000005_{'b' * 32}.png?x=1", f"{BASE}/tts-audio/x.mp3"):
        did = queued(sid_a, message=None, media_url=foreign, audio_played_at=now)
        assert ask(obs, token_a, did).json() == NOT_FOUND, foreign
    without = queued(sid_a, audio_played_at=now)
    assert ask(obs, token_a, without).json() == NOT_FOUND
    assert ask(obs, token_a, "not-a-uuid").json() == NOT_FOUND


def test_a_revoked_token_gets_nothing(obs):
    slug = "authtest-pic-revoked"
    sid = make_streamer(slug)
    token = obs_token(sid)
    did = queued(sid, message=None, media_url=picture(slug), audio_played_at=datetime.now(UTC))
    with db() as conn:
        conn.execute("UPDATE public.obs_tokens SET revoked_at = now() - interval '1 minute' WHERE token_hash = %s",
                     (sha256_hex(token),))
    assert ask(obs, token, did).status_code == 401


def test_rate_limit_per_token(obs):
    sid = make_streamer("authtest-pic-rl")
    token = obs_token(sid)
    codes = [ask(obs, token, "00000000-0000-4000-8000-000000000000").status_code for _ in range(31)]
    assert codes == [404] * 30 + [429]


def test_unavailable_without_signing(obs):
    slug = "authtest-pic-503"
    sid = make_streamer(slug)
    token = obs_token(sid)
    did = queued(sid, message=None, media_url=picture(slug), audio_played_at=datetime.now(UTC))
    obs.app_state.obs.store = None
    r = ask(obs, token, did)
    assert r.status_code == 503 and r.json() == {"error": "Media playback is not available"}


def test_no_url_or_token_in_the_logs(obs):
    slug = "authtest-pic-log"
    sid = make_streamer(slug)
    token = obs_token(sid)
    url = picture(slug)
    did = queued(sid, message=None, media_url=url, audio_played_at=datetime.now(UTC))
    signed = ask(obs, token, did).json()["media_url"]
    text = "\n".join(obs.app_state.log_capture.records)
    for secret in (token, sha256_hex(token), url, signed, "donation-media"):
        assert secret not in text, secret[:20]


def test_no_obs_answer_says_where_a_file_is_stored(obs):
    """SRP-RAW-URLS, every OBS-token answer: the only addresses are the claim's audio_url and the picture route's
    media_url, both signed. A new OBS route fails here until it is added."""
    assert {(m, r.path) for r in obs_router.routes for m in r.methods} == {
        ("GET", "/api/v1/obs/session"), ("GET", "/api/v1/obs/overlay-config"), ("GET", "/api/v1/obs/leaderboard"),
        ("GET", "/api/v1/obs/alerts/current"), ("POST", "/api/v1/obs/audio/claim"), ("GET", "/api/v1/obs/audio/next"),
        ("POST", "/api/v1/obs/donations/{donation_id}/picture")}
    slug = "authtest-pic-raw"
    sid = make_streamer(slug)
    token = obs_token(sid)
    did = queued(sid, message=None, media_url=picture(slug), media_type="image")
    claimed = obs.post("/api/v1/obs/audio/claim", headers={"x-obs-token": token}).json()
    assert claimed["donation_id"] == did and "X-Amz-Signature=" in claimed.pop("audio_url")
    assert claimed["display"]["has_media"] is True and claimed["display"]["media_url"] == "stored"
    signed = ask(obs, token, did).json()
    assert "X-Amz-Signature=" in signed.pop("media_url")
    reads = [obs.get(f"/api/v1/obs/{path}", headers={"x-obs-token": token})
             for path in ("session", "overlay-config", "leaderboard", "alerts/current")]
    assert [r.status_code for r in reads] == [200] * 4 and reads[-1].json()["alert"]["data"]["donation"]["id"] == did
    assert reads[-1].json()["alert"]["data"]["donation"]["media_url"] == "stored"  # a marker, not an address
    for text in (str(claimed), str(signed), *(r.text for r in reads)):
        assert not [x for x in ("http", BASE.split("//")[1], "tts-audio", "donation-media", "X-Amz") if x in text], text
