"""ObjectStore.presign_get: only this bucket's media URLs are signed, with the read-only credential, short-lived."""

import logging
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.obs.media import choose
from app.storage.r2 import (IMAGE_SECONDS, LINK_SECONDS, PLAY_SECONDS, image_url, NotPlayable, R2Config, R2Store, StorageError, playable_key,
                            public_url_for)
from tests.obs import test_obs_units as obs_cases

BASE, OLD = "https://media.example.test", "https://pub-old.r2.dev"
SLUG, SID, DID = "creator", "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
VOICE = f"voice-messages/{SLUG}_1800000000000_{'a' * 32}.webm"
KEYS = [VOICE, f"donation-media/{SLUG}_1800000000000_{'a' * 32}.gif",
        f"soundboards/{SLUG}/33333333-3333-3333-3333-333333333333.mp3",
        f"tts-audio/{SID}/{DID}-{'c' * 32}.mp3", f"tts-audio/{SID}/{DID}.mp3", "system/silence.mp3",
        "hypersounds/Door_Knock.mp3", "hypersounds/Air Horn (2).mp3"]


def config(read: bool = True, **kw) -> R2Config:
    return R2Config("https://" + "a" * 32 + ".r2.cloudflarestorage.com", "media-bucket", BASE,
                    SecretStr("WRITEKEYID"), SecretStr("write-secret"),
                    SecretStr("READKEYID") if read else None, SecretStr("read-secret") if read else None, **kw)


@pytest.mark.parametrize("key", KEYS)
def test_media_urls_are_signed_for_that_key_with_the_read_credential(key):
    url = R2Store(config()).presign_get(public_url_for(BASE, key))
    parts, query = urlsplit(url), parse_qs(urlsplit(url).query)
    assert parts.hostname == "a" * 32 + ".r2.cloudflarestorage.com"
    assert parts.path == "/media-bucket/" + public_url_for("", key).lstrip("/")
    assert query["X-Amz-Expires"] == [str(PLAY_SECONDS)] and "X-Amz-Signature" in query
    assert query["X-Amz-Credential"][0].startswith("READKEYID/")  # never the write credential
    assert "WRITEKEYID" not in url


def test_link_lifetime_is_one_hour():
    url = R2Store(config()).presign_get(public_url_for(BASE, VOICE), expires_in=LINK_SECONDS)
    assert parse_qs(urlsplit(url).query)["X-Amz-Expires"] == ["3600"] and LINK_SECONDS == 3600


@pytest.mark.parametrize("url", [
    f"https://evil.example/{VOICE}", f"{BASE}.evil.example/{VOICE}", f"http://media.example.test/{VOICE}",
    f"{BASE}/{VOICE}?x=1", f"{BASE}/{VOICE}#f", f"{BASE}/{VOICE}/", f"{BASE}//{VOICE}",
    f"{BASE}/hypersounds/../{VOICE}", f"{BASE}/hypersounds/%2e%2e.mp3/..", f"{BASE}/hypersounds/a%2Fb.mp3",
    f"{BASE}/hypersounds/a%5Cb.mp3", f"{BASE}/hypersounds/a/b.mp3", f"{BASE}/voice-messages%2Fx.webm",
    f"{BASE}/backups/hyperchat.dump", f"{BASE}/hypersounds/x.wav", f"{BASE}/{VOICE.upper()}", f"{OLD}/{VOICE}",
    "", None,
])
def test_anything_else_is_refused_and_no_url_comes_back(url):
    with pytest.raises(NotPlayable):
        R2Store(config()).presign_get(url)


def test_previous_bases_of_the_same_bucket_keep_existing_references():
    store = R2Store(config(previous_bases=(OLD,)))
    assert urlsplit(store.presign_get(f"{OLD}/{VOICE}")).path == f"/media-bucket/{VOICE}"
    assert playable_key(f"{OLD}/system/silence.mp3", (BASE, OLD)) == "system/silence.mp3"


def test_without_the_read_credential_nothing_is_signed_and_the_write_one_is_never_used():
    store = R2Store(config(read=False))
    assert store.can_sign is False
    with pytest.raises(StorageError) as exc:
        store.presign_get(public_url_for(BASE, VOICE))
    assert str(exc.value) == "r2_read_credential_missing" and not isinstance(exc.value, NotPlayable)


def test_signing_logs_nothing_signed(caplog):
    caplog.set_level(logging.DEBUG)
    R2Store(config()).presign_get(public_url_for(BASE, VOICE))
    assert "X-Amz-Signature" not in caplog.text and "read-secret" not in caplog.text


@pytest.mark.parametrize("column, url", [
    ("hypersound_url", f"{BASE}/hypersounds/Air%20Horn.mp3"), ("hypersound_url", f"{BASE}/hypersounds/Door_Knock.mp3"),
    ("voice_message_url", f"{BASE}/{VOICE}"), ("tts_audio_url", f"{BASE}/tts-audio/{SID}/{DID}.mp3"),
])
def test_what_the_obs_allow_list_serves_can_be_signed(column, url):
    chosen = choose({"id": DID, "streamer_id": SID, column: url}, BASE, SLUG)
    assert chosen is not None and R2Store(config()).presign_get(chosen[1])


@pytest.mark.parametrize("cols, expected", obs_cases.SERVABLE)
def test_every_url_the_obs_unit_tests_serve_can_be_signed(cols, expected):
    """choose() skipping nothing that presign_get would refuse: a refusal after choose() drops the alert."""
    store = R2Store(R2Config("https://acct.r2.cloudflarestorage.com", "b", obs_cases.BASE, SecretStr("w"),
                             SecretStr("ws"), SecretStr("r"), SecretStr("rs")))
    assert store.presign_get(expected[1])


def test_the_write_credential_is_never_accepted_as_the_read_one():
    s = Settings(db_enabled=False, r2_access_key_id="same", r2_read_access_key_id="same", r2_read_secret_access_key="x")
    assert s.r2_signing_configured is False


def test_obs_allow_list_accepts_previous_bases_and_serves_silence_from_the_current_one():
    row = {"id": DID, "streamer_id": SID, "tts_audio_url": f"{OLD}/system/silence.mp3"}
    assert choose(row, BASE, SLUG) is None
    assert choose(row, BASE, SLUG, (OLD,)) == ("silence", f"{BASE}/system/silence.mp3")
    voice = {"id": DID, "streamer_id": SID, "voice_message_url": f"{OLD}/{VOICE}"}
    assert choose(voice, BASE, SLUG, (OLD,)) == ("voice", f"{OLD}/{VOICE}")


def test_image_url_signs_pictures_only_and_passes_foreign_urls_through():
    store = R2Store(config())
    logo = f"{BASE}/creator-assets/{SID}/logo/{'a' * 64}.webp"
    signed = image_url(store, logo)
    assert "X-Amz-Signature" in signed and f"X-Amz-Expires={IMAGE_SECONDS}" in signed
    assert image_url(store, logo) == signed  # reused while at least half its life is left
    assert image_url(store, f"{BASE}/hypersound-thumbs/Air%20Horn.GIF")
    for protected in (f"{BASE}/{VOICE}", f"{BASE}/{KEYS[1]}", f"{BASE}/{KEYS[2]}", f"{BASE}/system/silence.mp3",
                      f"{BASE}/creator-assets/../{VOICE}"):
        assert image_url(store, protected) is None, protected  # never audio or donor media, never the identifier
    for foreign in ("/assets/x.png", "https://example.com/a.png", None, ""):
        assert image_url(store, foreign) == foreign
    assert image_url(None, logo) == logo
    assert image_url(R2Store(config(read=False)), logo) is None


def test_settings_read_credential_and_previous_bases():
    s = Settings(db_enabled=False, r2_previous_public_base_urls=f" {OLD}/ , http://not-https.example ,")
    assert s.r2_previous_public_bases == (OLD,) and s.r2_signing_configured is False
    s = Settings(db_enabled=False, r2_read_access_key_id="a", r2_read_secret_access_key="b")
    assert s.r2_signing_configured is True
