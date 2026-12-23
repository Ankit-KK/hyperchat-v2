"""The media check at approval (step 1, recording only): which files count, and what the storage says about each. No
database: the records themselves are in test_media_review_db.py."""

import asyncio

import pytest

from app.dashboard import media_review
from app.dashboard.media_review import MediaReview, files, fingerprint
from app.storage.memory import InMemoryObjectStore
from app.storage.r2 import ObjectHead

BASE = "https://media.example.test"
SLUG = "authtest-review"
SID, DID = "0f8fad5b-d9cb-469f-a165-70867728950e", "7c9e6679-7425-40de-944b-e07fc1f90ae7"
VOICE = f"voice-messages/{SLUG}_1800000000000_{'a' * 32}.webm"
PICTURE = f"donation-media/{SLUG}_1800000000000_{'b' * 32}.gif"
SOUND = "hypersounds/horn.mp3"
AI = f"tts-audio/{SID}/{DID}-{'c' * 32}.mp3"


def row(**changes) -> dict:
    return {"id": DID, "streamer_id": SID, "voice_message_url": None, "media_url": None, "hypersound_url": None,
            "tts_audio_url": None, "ai_kind": None} | changes


def url(key: str) -> str:
    return f"{BASE}/{key}"


@pytest.fixture
def store():
    s = InMemoryObjectStore(public_base=BASE)
    s.seed_library(SOUND)
    return s


def problems(store, donation: dict) -> dict:
    seen = asyncio.run(MediaReview(None, store).check_files(donation, SLUG))
    return {kind: s.problem for kind, s in seen.items()}


def test_which_files_a_donation_needs_opened():
    assert files(row()) == {}
    assert files(row(voice_message_url="v")) == {"voice": "v"}
    assert files(row(media_url="m")) == {"picture": "m"}
    assert files(row(hypersound_url="h")) == {"hypersound": "h"}
    assert files(row(tts_audio_url="t")) == {}  # speech made from the text the moderator reads
    assert files(row(ai_kind="sfx")) == {"ai_audio": None}  # no audio yet: only the prompt exists
    assert files(row(ai_kind="music", tts_audio_url="t")) == {"ai_audio": "t"}  # made after an earlier approval


def test_the_fingerprint_changes_with_the_name_the_size_and_the_content():
    one = fingerprint("k", ObjectHead(3, "audio/mpeg", etag='"x"'))
    assert len(one) == 64
    others = {fingerprint("l", ObjectHead(3, "audio/mpeg", etag='"x"')),
              fingerprint("k", ObjectHead(4, "audio/mpeg", etag='"x"')),
              fingerprint("k", ObjectHead(3, "audio/mpeg", etag='"y"'))}
    assert len(others | {one}) == 4


def test_a_missing_an_unreachable_and_a_foreign_file_are_told_apart(store):
    d = row(hypersound_url=url(SOUND))
    assert problems(store, d) == {"hypersound": None}
    assert problems(store, row(voice_message_url=url(VOICE))) == {"voice": "missing"}
    for foreign in ("https://evil.example/a.gif", url(PICTURE.replace(SLUG, "authtest-other"))):
        assert problems(store, row(media_url=foreign)) == {"picture": "not_servable"}
    store.fail_with, store.fail_ops = "r2_AccessDenied", {"head"}
    assert problems(store, d) == {"hypersound": "temporarily_unavailable"}
    assert problems(None, d) == {"hypersound": "temporarily_unavailable"}


def test_a_storage_that_does_not_answer_is_unavailable_and_never_missing(store, monkeypatch):
    async def never(url):
        await asyncio.sleep(30)
    store.head_media = never
    monkeypatch.setattr(media_review, "STORAGE_SECONDS", 0.01)
    assert problems(store, row(hypersound_url=url(SOUND))) == {"hypersound": "temporarily_unavailable"}


def test_a_head_without_an_etag_cannot_identify_the_file(store):
    async def no_etag(url):
        return ObjectHead(3, "audio/mpeg")
    store.head_media = no_etag
    assert problems(store, row(hypersound_url=url(SOUND))) == {"hypersound": "temporarily_unavailable"}


def test_an_ai_sound_without_audio_has_no_file_to_check(store):
    assert problems(store, row(ai_kind="sfx")) == {}
    assert problems(store, row(ai_kind="sfx", tts_audio_url=url(AI))) == {"ai_audio": "missing"}


@pytest.mark.parametrize("bot, want", [(False, "not_evaluated"), (True, "dashboard_only")])
def test_a_check_that_did_not_run_is_not_blamed_on_the_storage(bot, want):
    found = asyncio.run(media_review.evaluate(None, DID, row(media_url="m"), None, user_id="u", bot=bot))
    assert found == {"session_id": None, "files": {"picture": {"result": want}}}
