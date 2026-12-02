"""T29: the extra moderation word-list mechanism (app.audio.moderation.load_lists). The list CONTENT waits for owner
decision O1 (filtered-text policy), so every term here is a made-up placeholder, never a real word."""

import json
from pathlib import Path

import pytest

from app.audio import moderation as m

LATIN = "zqxvortle"            # placeholder Latin-script (Hinglish-style) term
DEVANAGARI = "ठडढण"  # placeholder Devanagari term (four unrelated letters)
PHRASE = "plim plom"           # placeholder two-word phrase


def write(directory: Path, name: str, body) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.json").write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")


def good(prefix: str = "t29", term: str = LATIN) -> dict:
    return {"LIST_VERSION": "0.1",
            "TERMS": [{"id": f"{prefix}-1", "term": term, "category": "harassment", "severity": "HIGH_RISK"},
                      {"id": f"{prefix}-2", "term": DEVANAGARI, "category": "harassment", "severity": "MEDIUM_RISK",
                       "substring": True}],
            "PHRASES": [{"id": f"{prefix}-p1", "phrase": PHRASE, "category": "threats", "severity": "HIGH_RISK"}],
            "ALLOWLIST": []}


def engine(tmp_path: Path):
    terms, phrases, allow, version = m.load_lists(tmp_path, m._DATA)
    compiled = m.compile_dictionaries(terms, phrases, allow)
    return (lambda name, text, **kw: m.moderate_for_tts(name, text, "Streamer", compiled=lambda: compiled, **kw)), \
        version


def test_the_repository_ships_no_list_content_until_o1():
    assert not list(m.LISTS_DIR.glob("*.json"))
    assert m.DICTIONARY_VERSION == m._DATA["DICTIONARY_VERSION"]  # behaviour on main is unchanged


def test_no_directory_or_an_empty_one_is_exactly_the_base_dictionary(tmp_path):
    for d in (tmp_path / "absent", tmp_path):
        terms, phrases, allow, version = m.load_lists(d, m._DATA)
        assert (terms, phrases, allow) == (m._DATA["TERMS"], m._DATA["PHRASES"], m._DATA["ALLOWLIST"])
        assert version == m._DATA["DICTIONARY_VERSION"]


@pytest.mark.parametrize("at_checkout", [False, True])
def test_a_loaded_list_blocks_at_checkout_and_at_audio_time(tmp_path, at_checkout):
    write(tmp_path, "hinglish", good())
    run, version = engine(tmp_path)
    assert version == m._DATA["DICTIONARY_VERSION"] + "+hinglish-0.1"
    for text in (f"hey {LATIN} lol", f"hey {LATIN.upper()} lol", "hey zqxv0rtle lol",  # normalization applies
                 # a 4-letter substring term matches at a word's edge with 3+ more letters (the engine's own rule)
                 f"hey {DEVANAGARI} lol", f"{DEVANAGARI}कखग", f"well {PHRASE} now"):
        assert not run("Viewer", text, at_checkout=at_checkout).allowed, text
    assert run("Viewer", "nice stream", at_checkout=at_checkout).allowed
    # without the list the same texts pass: the block comes from the list, not the base dictionary
    bare = m.compile_dictionaries(m._DATA["TERMS"], m._DATA["PHRASES"], m._DATA["ALLOWLIST"])
    assert m.moderate_for_tts("Viewer", f"hey {LATIN} lol", "Streamer", compiled=lambda: bare).allowed


def test_lists_load_in_file_name_order_and_an_allowlist_entry_applies(tmp_path):
    write(tmp_path, "b-second", {"LIST_VERSION": "2", "TERMS": [], "PHRASES": [], "ALLOWLIST": ["zzallowed"]})
    write(tmp_path, "a-first", good())
    terms, _, allow, version = m.load_lists(tmp_path, m._DATA)
    assert version.endswith("+a-first-0.1+b-second-2") and allow[-1] == "zzallowed"
    assert terms[-2]["id"] == "t29-1"


@pytest.mark.parametrize("name, body, match", [
    ("Bad Name", None, "file name"),
    ("ok", {"TERMS": []}, "LIST_VERSION"),
    ("ok", {"LIST_VERSION": "1", "EXTRA": []}, "keys"),
    ("ok", {"LIST_VERSION": "1 2"}, "LIST_VERSION"),
    ("ok", {"LIST_VERSION": "1", "TERMS": {}}, "must be lists"),
    ("ok", {"LIST_VERSION": "1", "TERMS": [{"id": "x", "term": "y", "category": "c"}]}, "entry keys"),
    ("ok", {"LIST_VERSION": "1", "TERMS": [{"id": "x", "term": "y", "category": "c", "severity": "BAD"}]},
     "severity"),
    ("ok", {"LIST_VERSION": "1", "TERMS": [{"id": "x", "term": "y", "category": "c", "severity": "HIGH_RISK",
                                            "note": "n"}]}, "entry keys"),
    ("ok", {"LIST_VERSION": "1", "TERMS": [{"id": "x", "term": " ", "category": "c", "severity": "HIGH_RISK"}]},
     "non-empty"),
    ("ok", {"LIST_VERSION": "1", "TERMS": [{"id": "x", "term": "y", "category": "c", "severity": "HIGH_RISK",
                                            "substring": "yes"}]}, "flag"),
    ("ok", {"LIST_VERSION": "1", "PHRASES": [{"id": "x", "phrase": "a b", "category": "c", "severity": "LOW_RISK",
                                              "substring": True}]}, "entry keys"),
    ("ok", {"LIST_VERSION": "1", "ALLOWLIST": [""]}, "ALLOWLIST"),
    ("ok", [], "keys"),
])
def test_a_malformed_list_fails_loudly(tmp_path, name, body, match):
    write(tmp_path, name, body if body is not None else good())
    with pytest.raises(ValueError, match=match):
        m.load_lists(tmp_path, m._DATA)


def test_an_id_already_used_by_the_base_or_another_list_is_refused(tmp_path):
    base_id = m._DATA["TERMS"][0]["id"]
    write(tmp_path, "one", {"LIST_VERSION": "1", "TERMS": [{"id": base_id, "term": LATIN, "category": "c",
                                                             "severity": "HIGH_RISK"}]})
    with pytest.raises(ValueError, match="duplicate id"):
        m.load_lists(tmp_path, m._DATA)
    (tmp_path / "one.json").unlink()
    write(tmp_path, "one", good("dup"))
    write(tmp_path, "two", good("dup", term="otherplaceholder"))
    with pytest.raises(ValueError, match="duplicate id"):
        m.load_lists(tmp_path, m._DATA)


def test_invalid_json_fails_loudly(tmp_path):
    tmp_path.joinpath("broken.json").write_text("{", encoding="utf-8")
    with pytest.raises(ValueError):
        m.load_lists(tmp_path, m._DATA)
