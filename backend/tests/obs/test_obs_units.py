"""Phase 10 units (no database): which URL a claimed donation plays (allowlist, hidden messages), token format and
OBS URLs, the "!vaani" rule, the audio-now-playing / vaani-celebration payloads, the publisher's 30 s limit for
now-playing events, and the player page's headers."""

import asyncio
import json
import re
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings
from app.obs.media import choose
from app.obs.queue import Claimed, ClaimResult
from app.obs.service import ObsService
from app.obs.tokens import new_token, obs_urls
from app.payments.rules import VAANI_CREATORS, is_vaani_celebration
from app.realtime import outbox
from app.realtime.outbox import Event, OutboxQueue
from app.realtime.payloads import Renderer, Skip, now_playing
from app.security.obs_token import is_obs_origin_allowed, own_origin

BASE = "https://media.example.test"
SID, DID, OTHER = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
SLUG = "ankit"
VOICE = f"{BASE}/voice-messages/{SLUG}_1800000000000_{'a' * 32}.webm"
TTS = f"{BASE}/tts-audio/{SID}/{DID}.mp3"  # audio generated before the keyed tag (still plays)
TTS_KEYED = f"{BASE}/tts-audio/{SID}/{DID}-{'c' * 32}.mp3"
SILENCE = f"{BASE}/system/silence.mp3"
SOUND_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"
OWN_SOUND = f"{BASE}/soundboards/{SLUG}/{SOUND_ID}.mp3"  # the creator's own soundboard audio
TOKEN_HASH = "ab" * 32  # one active OBS token of the creator (NV-4 per-token channels)
SESSION_ID = "11111111-1111-4111-8111-111111111111"  # one session with dashboard access (NV-4b)


def row(**kw):
    d = {"id": DID, "streamer_id": SID, "hypersound_url": None, "voice_message_url": None, "tts_audio_url": None,
         "message_visible": True}
    d.update(kw)
    return d


# ── media allowlist (P10-D5) and hidden messages (P10-D6) ───────────────────

SERVABLE = [
    ({"hypersound_url": f"{BASE}/hypersounds/Door_Knock.mp3"}, ("hypersound", f"{BASE}/hypersounds/Door_Knock.mp3")),
    ({"hypersound_url": f"{BASE}/hypersounds/Air%20Horn.mp3"}, ("hypersound", f"{BASE}/hypersounds/Air%20Horn.mp3")),
    ({"voice_message_url": VOICE}, ("voice", VOICE)),
    ({"tts_audio_url": TTS}, ("tts", TTS)),
    ({"tts_audio_url": TTS_KEYED}, ("tts", TTS_KEYED)),
    ({"tts_audio_url": SILENCE}, ("silence", SILENCE)),
    ({"hypersound_url": f"{BASE}/hypersounds/x.mp3", "voice_message_url": VOICE, "tts_audio_url": TTS},
     ("hypersound", f"{BASE}/hypersounds/x.mp3")),                         # legacy order: hypersound first
    ({"voice_message_url": VOICE, "tts_audio_url": TTS}, ("voice", VOICE)),  # then voice
    ({"hypersound_url": OWN_SOUND}, ("hypersound", OWN_SOUND)),
]


@pytest.mark.parametrize("cols, expected", SERVABLE)
def test_servable(cols, expected):
    assert choose(row(**cols), BASE, SLUG) == expected


@pytest.mark.parametrize("cols", [
    {"hypersound_url": "https://pub-fff13c27bb0d4a1e807dfc596462b7d5.r2.dev/hypersounds/x.mp3"},  # legacy bucket
    {"tts_audio_url": "https://vsevsjvtrshgeiudrnth.supabase.co/storage/v1/object/public/x.mp3"},  # Supabase
    {"tts_audio_url": f"https://media.example.test.evil.com/tts-audio/{SID}/{DID}.mp3"},
    {"tts_audio_url": f"http://media.example.test/tts-audio/{SID}/{DID}.mp3"},
    {"tts_audio_url": f"{BASE}/tts-audio/{OTHER}/{DID}.mp3"},                # another creator's folder
    {"tts_audio_url": f"{BASE}/tts-audio/{SID}/{OTHER}.mp3"},                # another donation's audio
    {"tts_audio_url": f"{BASE}/tts-audio/{SID}/{OTHER}-{'c' * 32}.mp3"},
    {"tts_audio_url": f"{BASE}/tts-audio/{SID}/{DID}-{'C' * 32}.mp3"},
    {"tts_audio_url": f"{BASE}/tts-audio/{SID}/{DID}-{'c' * 31}.mp3"},
    {"tts_audio_url": f"{TTS}?x=1"}, {"tts_audio_url": f"{TTS}#f"},
    {"tts_audio_url": f"{BASE}/tts-audio/{SID}/../{SID}/{DID}.mp3"},
    {"tts_audio_url": f"{BASE}/system/silence.mp3.exe"},
    {"voice_message_url": f"{BASE}/voice-messages/other_1800000000000_{'a' * 32}.webm"},  # another creator's voice
    {"voice_message_url": f"{BASE}/voice-messages/{SLUG}_1800000000000_{'a' * 32}.mp3"},
    {"hypersound_url": f"{BASE}/hypersounds/../voice-messages/x.mp3"},
    {"hypersound_url": f"{BASE}/hypersounds/a/b.mp3"}, {"hypersound_url": f"{BASE}/hypersounds/a%2Fb.mp3"},
    {"hypersound_url": f"{BASE}/hypersounds/%2e%2e.mp3"}, {"hypersound_url": f"{BASE}/hypersounds/a%5cb.mp3"},
    {"hypersound_url": f"{BASE}/hypersounds/x.wav"}, {"hypersound_url": f"{BASE}\\hypersounds\\x.mp3"},
    {"hypersound_url": "javascript:alert(1)"}, {},
    # soundboard audio: this creator's exact slug, the server's key shape, MP3 only
    {"hypersound_url": f"{BASE}/soundboards/other/{SOUND_ID}.mp3"},
    {"hypersound_url": f"{BASE}/soundboards/{SLUG}x/{SOUND_ID}.mp3"},
    {"hypersound_url": f"{BASE}/soundboards/{SLUG[:-1]}/{SOUND_ID}.mp3"},
    {"hypersound_url": f"{BASE}/soundboards/{SLUG.upper()}/{SOUND_ID}.mp3"},
    {"hypersound_url": f"{BASE}/soundboards/{SLUG}/{SOUND_ID}.png"},
    {"hypersound_url": f"{BASE}/soundboards/{SLUG}/{SOUND_ID}.MP3"},
    {"hypersound_url": f"{BASE}/soundboards/{SLUG}/{SOUND_ID.upper()}.mp3"},
    {"hypersound_url": f"{BASE}/soundboards/{SLUG}/name.mp3"},
    {"hypersound_url": f"{BASE}/soundboards/{SLUG}/a/{SOUND_ID}.mp3"},
    {"hypersound_url": f"{BASE}/soundboards/{SLUG}/../other/{SOUND_ID}.mp3"},
    {"hypersound_url": f"{BASE}/soundboards/{SLUG}%2F{SOUND_ID}.mp3"},
    {"hypersound_url": f"{OWN_SOUND}?x=1"}, {"hypersound_url": f"{OWN_SOUND}%0a"},
    {"hypersound_url": f"https://elsewhere.example.test/soundboards/{SLUG}/{SOUND_ID}.mp3"},
    {"voice_message_url": OWN_SOUND}, {"tts_audio_url": OWN_SOUND},
])
def test_never_served(cols):
    assert choose(row(**cols), BASE, SLUG) is None


def test_no_bucket_means_nothing_is_served():
    assert choose(row(tts_audio_url=TTS), None, SLUG) is None


def test_hidden_message_is_never_spoken():
    assert choose(row(tts_audio_url=TTS, message_visible=False), BASE, SLUG) == ("silence", SILENCE)
    assert choose(row(voice_message_url=VOICE, message_visible=False), BASE, SLUG) == ("voice", VOICE)  # donor's own
    assert choose(row(tts_audio_url=SILENCE, message_visible=False), BASE, SLUG) == ("silence", SILENCE)


# ── tokens and URLs (P10-D1) ────────────────────────────────────────────────

def test_token_format_and_urls():
    tokens = {new_token() for _ in range(50)}
    assert len(tokens) == 50 and all(re.fullmatch(r"obs_[0-9a-f]{64}", t) for t in tokens)
    t = new_token()
    urls = obs_urls("https://api.example.test/", t)
    assert urls["player_url"] == f"https://api.example.test/obs/player#token={t}"  # fragment: never sent or logged
    assert urls["media_source_url"] == f"https://api.example.test/api/v1/obs/audio/next?token={t}"


@pytest.mark.parametrize("origin, host, ok", [
    (None, "api.example.test", True), ("https://api.example.test", "api.example.test", True),
    ("https://evil.example", "api.example.test", False), ("http://api.example.test", "api.example.test", False),
    ("https://api.example.test", None, False), ("https://hyperchat.space", "x", True),
])
def test_obs_origin(origin, host, ok):
    assert is_obs_origin_allowed(origin, frozenset({"https://hyperchat.space"}), own_origin(host)) is ok


def test_own_origin_rejects_odd_hosts():
    assert own_origin("evil.com/x") is None and own_origin("a@b") is None and own_origin("") is None


# ── "!vaani" (P10-D13) ──────────────────────────────────────────────────────

@pytest.mark.parametrize("slug, message, voice, hyper, media, expected", [
    ("ankit", "!vaani", False, False, False, True),
    ("captain_vaani", "  !VAANI \n", False, False, False, True),
    ("ankit", "!vaani hi", False, False, False, False),
    ("ankit", "vaani", False, False, False, False),
    ("ankit", "!vaani", True, False, False, False),
    ("ankit", "!vaani", False, True, False, False),
    ("ankit", "!vaani", False, False, True, False),
    ("someone", "!vaani", False, False, False, False),
    ("ankit", None, False, False, False, False),
])
def test_vaani_rule(slug, message, voice, hyper, media, expected):
    assert is_vaani_celebration(slug=slug, message=message, has_voice=voice, has_hypersound=hyper, has_media=media,
                                creators=VAANI_CREATORS) is expected


def test_vaani_creators_setting():
    assert Settings(_env_file=None).vaani_slugs == {"ankit", "captain_vaani"}
    assert Settings(_env_file=None, vaani_creators=" A ,b,, ").vaani_slugs == {"a", "b"}
    assert Settings(_env_file=None, vaani_creators="").vaani_slugs == frozenset()


# ── payloads ────────────────────────────────────────────────────────────────

def donation(**kw):
    d = dict(id=DID, name="Ravi", amount=Decimal("100"), currency="INR", message="secret words", message_visible=True,
             moderation_status="approved", payment_status="success", fully_reversed=False,
             voice_message_url=None,
             tts_audio_url=TTS, hypersound_url=None, media_url=None, media_type=None, ai_kind=None,
             created_at=datetime(2026, 1, 1, tzinfo=UTC))
    d.update(kw)
    return d


DISPLAY_KEYS = {"id", "name", "amount", "currency", "message", "kind", "has_media", "media_url", "media_type",
                "ai_kind", "created_at"}


def test_now_playing_display():
    shown = now_playing(donation(), "tts")
    assert set(shown) == DISPLAY_KEYS and shown["message"] == "secret words" and shown["amount"] == 100.0
    assert now_playing(donation(message_visible=False), "silence")["message"] is None


class Repo:
    def __init__(self, d=None, streamer=True):
        self.d, self.s = d, streamer

    async def streamer(self, sid):
        return {"slug": "ankit", "status": "active", "pusher_group": 1} if self.s else None

    async def dashboard_session_ids(self, sid, idle_hours, absolute_hours):  # sessions with access now (NV-4b)
        self.session_query = (sid, idle_hours, absolute_hours)
        return getattr(self, "sessions", [SESSION_ID])

    async def obs_token_hashes(self, sid):  # the creator's active OBS tokens (NV-4)
        return getattr(self, "hashes", [TOKEN_HASH])

    async def donation(self, did, sid):
        return self.d


def event(name, facts=None, subject=DID):
    return Event(1, str(uuid.uuid4()), SID, outbox.EVENT_CHANNELS[name], name, subject, facts or {}, 1, 6,
                 datetime.now(UTC), "w", False)


def render(e, d):
    return asyncio.run(Renderer(Repo(d)).render(e))


def test_a_historical_hyperemote_row_plays_without_any_hyperemote_field():
    """HyperEmotes are discontinued (owner decision 2026-11-13): the claim display and audio-now-playing never carry
    the flag, even for an imported row that still has it in the database."""
    shown = now_playing(donation(is_hyperemote=True), "tts")
    assert set(shown) == DISPLAY_KEYS and not any("hyperemote" in k for k in shown)
    r = render(event("audio-now-playing", {"kind": "tts"}), donation(is_hyperemote=True))
    assert "hyperemote" not in json.dumps(r.data).lower()


def test_audio_now_playing_payload():
    r = render(event("audio-now-playing", {"kind": "tts"}), donation())
    assert r.channel == "private-ankit-alerts" and set(r.data) == {"event_id", "v", "donation"}
    assert set(r.data["donation"]) == DISPLAY_KEYS and r.data["donation"]["kind"] == "tts"
    silent = render(event("audio-now-playing", {"kind": "silence"}), donation(message_visible=False))
    assert silent.data["donation"]["kind"] == "silence" and silent.data["donation"]["message"] is None
    assert render(event("audio-now-playing", {"kind": "tts"}), donation(moderation_status="rejected")) == \
        Skip("not_approved")
    assert render(event("audio-now-playing", {}), donation()) == Skip("subject_missing")
    # No creator id, also not inside an address: generated TTS keys are tts-audio/<creator id>/<donation id>.mp3
    assert "streamer_id" not in json.dumps(r.data) and SID not in json.dumps(r.data)


STORED = {"voice_message_url": VOICE, "tts_audio_url": TTS_KEYED, "hypersound_url": OWN_SOUND,
          "media_url": f"{BASE}/donation-media/{SLUG}_1800000000000_{'b' * 32}.png", "media_type": "image"}
HAS = {"has_voice": "voice_message_url", "has_tts": "tts_audio_url", "has_hypersound": "hypersound_url",
       "has_media": "media_url"}


def storage_traces(value) -> list[str]:
    """What of STORED an answer still shows: an address, the host, a folder or a file name of the bucket."""
    text = json.dumps(value)
    parts = {p for k, url in STORED.items() if k in HAS.values()
             for p in (url, url.removeprefix(BASE + "/").split("/")[0] + "/", url.rsplit("/", 1)[1])}
    return sorted(p for p in {"http:", "https:", "media.example.test", "r2.", *parts} if p in text)


@pytest.mark.parametrize("name", sorted(set(outbox.EVENT_CHANNELS) - outbox.COALESCED))
@pytest.mark.parametrize("kind", ["hypersound", "voice", "tts", "silence"])
def test_no_event_says_where_a_file_is_stored(name, kind):
    """SRP-RAW-URLS: every media bucket is private, and events also pass through Pusher. (The coalesced events render no
    donation: their exact fields are pinned in tests/realtime.)"""
    r = render(event(name, {"kind": kind}), donation(**STORED))
    assert not isinstance(r, Skip) and storage_traces(r.data) == []


def test_the_claim_answer_carries_one_signed_address_and_nothing_else_of_the_bucket():
    signed = "https://r2.example.test/bucket/x.mp3?X-Amz-Signature=test"
    body = ObsService.claim_body(ClaimResult(Claimed(donation(**STORED), "tts", signed), 0, None))
    assert body.pop("audio_url") == signed and storage_traces(body) == []
    assert body["display"] == render(event("audio-now-playing", {"kind": "tts"}), donation(**STORED)).data["donation"]


@pytest.mark.parametrize("flag, column", HAS.items())
@pytest.mark.parametrize("stored", [None, "", "an address"])
def test_the_flags_are_booleans_that_say_a_file_is_stored(flag, column, stored):
    """has_hypersound: a stored file only, so an AI sound (ai_kind) does not set it."""
    columns = {c: None for c in HAS.values()} | {column: stored}
    for name in ("new-donation", "donation-updated"):
        shown = render(event(name), donation(**columns, ai_kind="sfx")).data["donation"]
        assert {f: shown[f] for f in HAS} == {f: f == flag and bool(stored) for f in HAS}
        assert all(type(shown[f]) is bool for f in HAS)
        assert "media_url" not in shown
    playing = now_playing(donation(**columns, ai_kind="sfx"), "tts")
    assert playing["has_media"] is (flag == "has_media" and bool(stored))


@pytest.mark.parametrize("stored, marker", [(None, None), ("", None), (STORED["media_url"], "stored"),
                                            ("https://elsewhere.example/x.png", "stored")])
def test_media_url_is_only_a_marker_for_overlay_pages_from_before_has_media(stored, marker):
    """The event (GET /obs/alerts/current renders the same one) and the claim's display: "stored" or null, whatever the
    row holds. An OBS source left open on the old page only checks that it is a string."""
    d = donation(media_url=stored, media_type="image")
    sent = render(event("audio-now-playing", {"kind": "tts"}), d).data["donation"]
    assert sent["media_url"] == marker and sent["has_media"] is (marker is not None)
    assert now_playing(d, "tts")["media_url"] == marker


def test_vaani_payload():
    r = render(event("vaani-celebration"), donation(message="!vaani", tts_audio_url=None))
    assert r.channel == "private-ankit-alerts"
    assert set(r.data) == {"event_id", "v", "donation_id", "name", "amount", "currency", "created_at"}
    assert SID not in json.dumps(r.data) and "streamer_id" not in r.data


def test_now_playing_expires_after_30_seconds():
    calls = []

    class Fake:  # connection, transaction and cursor in one
        rowcount = 0

        def transaction(self):
            return self

        def cursor(self, **kw):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, sql, params):
            calls.append((sql, params))

    asyncio.run(OutboxQueue(Fake).expire())
    ((sql, params),) = calls
    assert "CASE event WHEN 'audio-now-playing' THEN %s ELSE %s END" in sql and params == (30, 600)
    assert outbox.EVENT_CHANNELS["audio-now-playing"] == outbox.EVENT_CHANNELS["vaani-celebration"] == "alerts"


# ── the player page ─────────────────────────────────────────────────────────

@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_DB_ENABLED", "false")
    monkeypatch.setenv("HYPERCHAT_R2_PUBLIC_BASE_URL", BASE)
    monkeypatch.setenv("HYPERCHAT_R2_ACCOUNT_ID", "acct")
    get_settings.cache_clear()
    from app.main import create_app
    with TestClient(create_app()) as c:
        yield c
    get_settings.cache_clear()


def test_player_page_headers_and_assets(client):
    r = client.get("/obs/player")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    csp = r.headers["content-security-policy"]
    for part in ("default-src 'none'", "script-src 'self'", "connect-src 'self' wss://*.pusher.com",
                 "media-src 'self' https://acct.r2.cloudflarestorage.com/;", "frame-ancestors 'none'", "form-action 'none'"):
        assert part in csp
    assert "<script src=\"/obs/player.js\"></script>" in r.text and "<script>" not in r.text  # no inline script
    js = client.get("/obs/player.js")
    assert js.status_code == 200 and js.headers["content-type"].startswith("text/javascript")
    assert "history.replaceState" in js.text and 'credentials: "omit"' in js.text and "location.reload" not in js.text
    # the fragment is removed only outside OBS: an OBS refresh reloads the current URL, which must keep the token
    assert 'if (!("obsstudio" in window)) history.replaceState(null, "", location.pathname);' in js.text
    assert js.text.count("history.replaceState") == 1
    assert "localStorage" not in js.text and "sessionStorage" not in js.text
    assert client.get("/obs/player.css").status_code == 200


def test_obs_endpoints_need_the_database(client):
    assert client.post("/api/v1/obs/audio/claim", headers={"x-obs-token": "obs_" + "0" * 64}).status_code == 503


def test_the_obs_queue_never_reads_an_ai_prompt():
    """Migration 0047: the OBS overlay shows an AI sound's kind (its label), never the donor's prompt."""
    from app.obs import queue
    assert "d.ai_kind" in queue._DONATION and "ai_prompt" not in queue._DONATION
    shown = now_playing(donation(ai_kind="music"), "tts")
    assert shown["ai_kind"] == "music" and "ai_prompt" not in shown
