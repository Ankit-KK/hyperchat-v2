"""Opaque identifiers (app.security.media_ids): the encoding is unambiguous and fixed, and an identifier is only a
reference: another creator, another kind or another secret never reaches the same file."""

import hashlib
import hmac
import re

import pytest
from pydantic import SecretStr

from app.security.media_ids import VERSION, MediaIds, encode
from app.security.upload_grant import issue_upload_grant, verify_upload_grant
from app.storage.r2 import UPLOAD_KEY

SECRET = "TEST-ONLY-media-ids"
NOW = 1_800_000_000_000
R = "ab" * 16
ids = MediaIds(SecretStr(SECRET))


@pytest.mark.parametrize("a, b", [
    (("sound", "ab"), ("sounda", "b")),
    (("creator1", "800000000000"), ("creator", "1800000000000")),
    ((R + "a", "bc"), (R, "abc")),
    (("x/", "y"), ("x", "/y")),
])
def test_field_boundaries_change_the_result_although_the_joined_text_is_the_same(a, b):
    assert "".join(a) == "".join(b)  # what a plain join would hash
    assert encode(*a) != encode(*b) and ids._hash(*a) != ids._hash(*b)


@pytest.mark.parametrize("a, b", [
    (("a", "3:abc,"), ("a", "abc")),                # a field that contains an encoded field
    (("a,3:abc",), ("a", "abc")),
    (("a", ""), ("a",)),                            # an empty field is not a missing one
    (("", "a"), ("a", "")),
    (("a.b",), ("a", "b")), (("a:b",), ("a", "b")), (("a,b",), ("a", "b")), (("a\x00b",), ("a", "b")),
])
def test_no_separator_or_empty_field_can_imitate_another_list(a, b):
    assert encode(*a) != encode(*b) and ids._hash(*a) != ids._hash(*b)


def test_lengths_count_bytes_and_the_encoding_is_fixed():
    assert encode("é") == b"2:\xc3\xa9," and encode() == b"" and encode("") == b"0:,"
    message = b"21:hyperchat-media-id-v1,5:sound,20:hypersounds/horn.mp3,"
    assert encode(VERSION, "sound", "hypersounds/horn.mp3") == message
    expected = hmac.new(SECRET.encode(), message, hashlib.sha256).hexdigest()[:32]
    assert ids.sound_id("hypersounds/horn.mp3") == expected == "231ea2639702daeeeaabc51a7d55fb23"


def test_a_sound_is_found_only_among_the_offered_keys():
    a, b = "hypersounds/a.mp3", "hypersounds/b.mp3"
    assert ids.find_sound(ids.sound_id(a), [b, a]) == a
    assert ids.find_sound(ids.sound_id(a), [b]) is None
    for wrong in ("", a, ids.sound_id(a)[:-1], ids.sound_id(a).upper(), "é" * 32):
        assert ids.find_sound(wrong, [a, b]) is None


def test_an_upload_id_gives_its_key_only_for_its_creator_and_kind():
    upload_id, key = ids.new_upload("media", "creator-a", NOW, "gif")
    assert re.fullmatch(rf"{NOW}\.[0-9a-f]{{32}}\.gif", upload_id) and UPLOAD_KEY.match(key)
    assert ids.upload_key(upload_id, "creator-a", "media") == key
    assert upload_id.split(".")[1] not in key  # the stored name does not give the identifier away
    assert ids.upload_key(upload_id, "creator-b", "media").split("_")[2] != key.split("_")[2]
    assert ids.upload_key(upload_id, "creator-a", "voice") is None
    _, random, _ = upload_id.split(".")
    for changed in (f"{NOW + 1}.{random}.gif", f"{NOW}.{R}.gif", f"{NOW}.{random}.png"):
        assert ids.upload_key(changed, "creator-a", "media").split("_")[2][:32] != key.split("_")[2][:32]


@pytest.mark.parametrize("bad", ["", "x", f"{NOW}.{R}", f"{NOW}.{R}.webm.webm", f"{NOW}.{R}.webm\n", f" {NOW}.{R}.webm",
                                 f"{NOW}.{R.upper()}.webm", f"{NOW}.{R}.mp3", f"{NOW}/../{R}.webm", f"1{NOW}.{R}.webm",
                                 f"١٨٠٠٠٠٠٠٠٠٠٠٠.{R}.webm"])
def test_malformed_upload_ids_name_nothing(bad):
    assert ids.upload_key(bad, "creator-a", "voice") is None


@pytest.mark.parametrize("secret", [None, SecretStr(""), SecretStr("  ")])
def test_without_a_secret_nothing_is_offered_or_accepted(secret):
    none = MediaIds(secret)
    assert none.sound_id("hypersounds/a.mp3") is None
    assert none.find_sound(ids.sound_id("hypersounds/a.mp3"), ["hypersounds/a.mp3"]) is None
    assert none.upload_key(f"{NOW}.{R}.webm", "creator-a", "voice") is None
    with pytest.raises(ValueError):
        none.new_upload("voice", "creator-a", NOW, "webm")


def test_another_secret_gives_other_values():
    other = MediaIds(SecretStr("TEST-ONLY-other"))
    assert other.sound_id("hypersounds/a.mp3") != ids.sound_id("hypersounds/a.mp3")


def test_an_upload_grant_and_an_identifier_never_pass_for_each_other():
    """Both are made with the same secret."""
    key = "hypersounds/a.mp3"
    grant, _ = issue_upload_grant(SECRET, "creator-a", kind="voice", now_ms=NOW)
    message, _, signature = grant.rpartition(".")
    assert ":" not in message  # so no grant message is ever an identifier's message
    nonce = grant.split(".")[3]
    for value in (grant, signature, signature[:32], signature[32:], nonce):
        assert ids.find_sound(value, [key]) is None and ids.upload_key(value, "creator-a", "voice") is None

    def check(value):
        return verify_upload_grant(SECRET, value, "creator-a", kind="voice", now_ms=NOW).ok
    assert check(grant)
    upload_id, stored = ids.new_upload("voice", "creator-a", NOW, "webm")
    for value in (ids.sound_id(key), upload_id, stored.split("_")[2][:32]):
        assert not check(value) and not check(f"{message}.{value}") and not check(f"{message}.{value * 2}")
