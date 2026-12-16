"""Sealing OBS links (app.obs.links, Q-42) without a database: the key file, the binding to one row, and no value in a log."""

import base64
import uuid

import pytest

from app.obs import links

KEY, OTHER = b"k" * 32, b"o" * 32
TOKEN = "obs_" + "ab" * 32
ROW, CREATOR = str(uuid.uuid4()), str(uuid.uuid4())


def line(number, key=KEY) -> str:
    return f"{number}:{base64.b64encode(key).decode()}"


def test_the_highest_key_id_seals_and_an_older_key_still_opens():
    old, both = links.parse_keys(line(1)), links.parse_keys(line(2, OTHER) + "\n" + line(1) + "\n")
    assert both == {1: KEY, 2: OTHER}
    sealed, key_id = links.seal(old, TOKEN, ROW, CREATOR)
    assert key_id == 1 and len(sealed) == 96 and TOKEN.encode() not in sealed
    assert links.unseal(both, sealed, 1, ROW, CREATOR) == TOKEN
    assert links.seal(both, TOKEN, ROW, CREATOR)[1] == 2
    assert links.seal(old, TOKEN, ROW, CREATOR)[0] != sealed  # a fresh nonce every time


def test_a_sealed_value_opens_only_on_its_own_row_with_its_own_key():
    keys = {1: KEY, 2: KEY}
    sealed, _ = links.seal({1: KEY}, TOKEN, ROW, CREATOR)
    assert links.unseal(keys, sealed, 1, str(uuid.uuid4()), CREATOR) is None  # another link
    assert links.unseal(keys, sealed, 1, ROW, str(uuid.uuid4())) is None  # another creator
    assert links.unseal(keys, sealed, 2, ROW, CREATOR) is None  # another key id
    assert links.unseal(keys, sealed, 3, ROW, CREATOR) is None  # the key is gone
    assert links.unseal({1: OTHER}, sealed, 1, ROW, CREATOR) is None
    assert links.unseal(keys, sealed[:-1] + bytes([sealed[-1] ^ 1]), 1, ROW, CREATOR) is None


@pytest.mark.parametrize("text", ["1", "0:" + line(1)[2:], "x" + line(1), "1:not-base64", line(1, b"short"),
                                  line(1) + "\n" + line(1, OTHER), line(1) + "\n2:", line(40000), "²:" + line(1)[2:]])
def test_a_malformed_key_file_switches_the_feature_off_and_logs_no_value(text, caplog):
    assert links.parse_keys(text) == {}
    assert "malformed" in caplog.text and base64.b64encode(KEY).decode() not in caplog.text


def test_without_the_credential_nothing_is_sealed(monkeypatch, caplog):
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    assert links.load_keys() == {} and links.seal({}, TOKEN, ROW, CREATOR) == (None, None)
    assert caplog.text == ""


def test_the_key_comes_from_the_systemd_credential(monkeypatch, tmp_path):
    (tmp_path / "obs-link-keys").write_text(line(7) + "\n", encoding="utf-8")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    assert links.load_keys() == {7: KEY}
