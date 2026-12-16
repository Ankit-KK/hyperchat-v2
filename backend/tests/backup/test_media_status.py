"""E7: the media manifest is bound to its database set, and the status never calls an incomplete or stale set
restorable (app.backup.media)."""

import hashlib
import json
import os
import sys

import pytest

from app.backup import media
from app.backup.sets import load

DB = "hc_backuptest_media"
SHA = "ab" * 32


def make_set(directory, stamp: str, body: bytes = b"PGDMP body") -> str:
    base = f"{DB}_{stamp}"
    sha = hashlib.sha256(body).hexdigest()
    (directory / f"{base}.dump").write_bytes(body)
    (directory / f"{base}.dump.sha256").write_text(f"{sha}  {base}.dump\n")
    (directory / f"{base}.manifest.json").write_text(json.dumps({
        "format": 1, "database": DB, "environment": "test", "created_at": stamp, "alembic_version": "0086",
        "dump": {"file": f"{base}.dump", "sha256": sha}}))
    return base


@pytest.fixture
def dirs(tmp_path):
    local, state = tmp_path / "sets", tmp_path / "state"
    local.mkdir()
    state.mkdir(mode=0o700)
    if sys.platform != "win32":
        os.chmod(state, 0o700)
    return local, state


REQUIRED = {"voice-messages/a_1_ff.webm": "donations.voice_message_url",
            "hypersounds/boom.mp3": "library"}


def test_manifest_records_the_set_its_dump_hash_and_the_missing_keys(dirs):
    local, _ = dirs
    bset = load(local, make_set(local, "20261206T010000Z"))
    m = media.build_manifest(bset, REQUIRED, {"hypersounds/boom.mp3": {"sha256": SHA, "size": 3,
                                                                        "content_type": "audio/mpeg"}})
    assert (m["set"], m["database"], m["alembic_version"]) == (bset.base, DB, "0086")
    assert m["dump_sha256"] == bset.manifest["dump"]["sha256"]
    assert m["missing"] == [{"key": "voice-messages/a_1_ff.webm", "why": "donations.voice_message_url"}]
    assert m["objects"] == [{"key": "hypersounds/boom.mp3", "why": "library", "sha256": SHA, "size": 3,
                             "content_type": "audio/mpeg"}]
    assert (m["required"], m["present"], m["restorable"]) == (2, 1, False)


@pytest.mark.parametrize("required,found,reason", [
    ({"../etc/passwd": "x"}, {}, "bad_object_key"),
    ({"a/./b": "x"}, {}, "bad_object_key"),
    ({"/abs": "x"}, {}, "bad_object_key"),
    ({"a?b=1": "x"}, {}, "bad_object_key"),
    ({"a/b": ""}, {}, "bad_reason"),
    ({"a/b": "x"}, {"c/d": {"sha256": SHA, "size": 1}}, "unrequired_object"),
    ({"a/b": "x"}, {"a/b": {"sha256": "nothex", "size": 1}}, "bad_object_entry"),
    ({"a/b": "x"}, {"a/b": {"sha256": SHA, "size": -1}}, "bad_object_entry"),
    ({"a/b": "x"}, {"a/b": {"sha256": SHA, "size": True}}, "bad_object_entry"),
])
def test_manifest_refuses_bad_input(dirs, required, found, reason):
    local, _ = dirs
    bset = load(local, make_set(local, "20261206T010000Z"))
    with pytest.raises(ValueError, match=reason):
        media.build_manifest(bset, required, found)


def test_status_restorable_only_for_the_newest_set_with_nothing_missing(dirs):
    local, state = dirs
    assert media.check(local, DB, state)[0] == media.EXIT_NO_STATUS  # no local set
    old = load(local, make_set(local, "20261206T010000Z"))
    assert media.check(local, DB, state) == (media.EXIT_NO_STATUS, {
        "ok": False, "restorable": False, "set": old.base, "reason": "no_media_status"})

    everything = {k: {"sha256": SHA, "size": 1} for k in REQUIRED}
    media.write_status(state, media.build_manifest(old, REQUIRED, everything))
    code, result = media.check(local, DB, state)
    assert (code, result["restorable"], result["missing"]) == (media.EXIT_RESTORABLE, True, 0)

    new = load(local, make_set(local, "20261207T010000Z", b"PGDMP newer"))  # a newer DB set: the status is stale
    code, result = media.check(local, DB, state)
    assert (code, result["restorable"], result["reason"]) == (media.EXIT_NO_STATUS, False, "status_not_for_newest_set")

    media.write_status(state, media.build_manifest(new, REQUIRED, {}))  # nothing found: incomplete, every run
    for _ in range(2):
        code, result = media.check(local, DB, state)
        assert (code, result["restorable"], result["missing"]) == (media.EXIT_INCOMPLETE, False, 2)
        assert result["missing_keys"] == sorted(REQUIRED)


def test_status_for_another_dump_with_the_same_name_is_not_restorable(dirs):
    local, state = dirs
    bset = load(local, make_set(local, "20261206T010000Z"))
    media.write_status(state, media.build_manifest(bset, REQUIRED, {k: {"sha256": SHA, "size": 1} for k in REQUIRED}))
    status = json.loads((state / media.STATUS_FILE).read_text())
    (state / media.STATUS_FILE).write_text(json.dumps({**status, "dump_sha256": "cd" * 32}))
    assert media.check(local, DB, state)[1]["reason"] == "status_not_for_newest_set"


@pytest.mark.parametrize("edit", [
    {"missing": 1}, {"complete": False}, {"present": 1}, {"complete": "true"},
])
def test_a_tampered_or_inconsistent_status_is_never_restorable(dirs, edit):
    local, state = dirs
    bset = load(local, make_set(local, "20261206T010000Z"))
    media.write_status(state, media.build_manifest(bset, REQUIRED, {k: {"sha256": SHA, "size": 1} for k in REQUIRED}))
    status = json.loads((state / media.STATUS_FILE).read_text())
    (state / media.STATUS_FILE).write_text(json.dumps({**status, **edit}))
    assert media.check(local, DB, state)[0] == media.EXIT_INCOMPLETE


def test_an_unreadable_status_is_no_status(dirs):
    local, state = dirs
    make_set(local, "20261206T010000Z")
    (state / media.STATUS_FILE).write_text("{not json")
    assert media.check(local, DB, state)[1]["reason"] == "no_media_status"


def test_the_status_lists_at_most_the_cap_but_counts_every_missing_key(dirs):
    local, state = dirs
    bset = load(local, make_set(local, "20261206T010000Z"))
    many = {f"tts-audio/c/{i:05d}.mp3": "donations.tts_audio_url" for i in range(media.MISSING_LISTED + 5)}
    status = media.write_status(state, media.build_manifest(bset, many, {}))
    assert status["missing"] == media.MISSING_LISTED + 5 and len(status["missing_keys"]) == media.MISSING_LISTED


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_status_refuses_a_shared_state_directory(dirs):
    local, state = dirs
    bset = load(local, make_set(local, "20261206T010000Z"))
    os.chmod(state, 0o755)
    with pytest.raises(media.Refused, match="state_dir_not_private"):
        media.write_status(state, media.build_manifest(bset, REQUIRED, {}))


def test_cli_status_prints_json_and_exits_nonzero_without_a_status(monkeypatch, dirs, capsys):
    local, state = dirs
    make_set(local, "20261206T010000Z")
    monkeypatch.setitem(media.LOCAL_DIRS, "dev", str(local))
    monkeypatch.setitem(media.DATABASES, "dev", DB)
    monkeypatch.setattr(media, "STATE_ROOT", str(state.parent))
    state.rename(state.parent / "dev")
    assert media.main(["status", "--env", "dev"]) == media.EXIT_NO_STATUS
    assert json.loads(capsys.readouterr().out)["restorable"] is False
