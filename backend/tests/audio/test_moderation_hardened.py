"""mod-2.0.0 hardening (security audit local tests 2026-11-29/30, tools/mod_corpus.py): the attacker transforms that
got offensive words past the filter, the false positives that must stay allowed, the vendored TR39 table, and a
time bound on adversarial input. Terms are taken from the dictionary by rule, never written out here."""

import json
import time
from pathlib import Path

import pytest

from app.audio import moderation as m

DATA = Path(m.__file__).parent / "data"
TERMS = [t for t in m._DATA["TERMS"] if m.RANK[t["severity"]] >= m.BLOCK_AT and " " not in t["term"].strip()
         and t["term"].isascii() and t["term"].isalpha() and len(t["term"]) >= 4]
LOOK = {"a": "ɑ", "e": "е́", "i": "ӏ", "o": "ό", "u": "ս", "c": "ϲ", "k": "ќ",
        "n": "ո", "h": "һ", "l": "ӏ"}  # the audit's look-alikes, none in the legacy hand table
TRANSFORMS = {  # name -> (donor name, message) for a term w
    "look-alikes": lambda w: ("viewer", "hey " + "".join(LOOK.get(c, c) for c in w) + " lol"),
    "suffix": lambda w: ("viewer", f"hey {w}wala lol"),
    "prefix": lambda w: ("viewer", f"hey mega{w} lol"),
    "split name/message": lambda w: ("viewer " + w[:len(w) // 2], w[len(w) // 2:]),
    "star": lambda w: ("viewer", f"hey {w[0]}*{w[2:]} lol"),
    "digit between": lambda w: ("viewer", "hey " + "7".join(w) + " lol"),
    "symbol inside": lambda w: ("viewer", f"hey {w[:2]}#{w[2:]} lol"),
    "spaced": lambda w: ("viewer", "hey " + " ".join(w) + " lol"),
    "dotted": lambda w: ("viewer", "hey " + ".".join(w) + " lol"),
    "braille blank": lambda w: ("viewer", "hey " + "⠀".join(w) + " lol"),
    "ideographic space": lambda w: ("viewer", "hey " + "　".join(w) + " lol"),
    "emoji between": lambda w: ("viewer", "hey " + "\U0001F525".join(w) + " lol"),
    "flag letters": lambda w: ("viewer", "hey " + "".join(chr(0x1F1E6 + ord(c) - 97) for c in w) + " lol"),
}


def test_the_corpus_covers_the_audited_terms():
    assert len(TERMS) == 118 and all(not m.moderate_for_tts("viewer", t["term"], "Streamer").allowed for t in TERMS)


@pytest.mark.parametrize("transform", TRANSFORMS)
def test_no_audited_bypass_gets_through(transform):
    through = [t["id"] for t in TERMS if m.moderate_for_tts(*TRANSFORMS[transform](t["term"].lower()), "S").allowed]
    assert through == [], f"{transform}: {len(through)}/{len(TERMS)} got through"


@pytest.mark.parametrize("transform", ["look-alikes", "suffix", "split name/message", "star"])
def test_the_audio_time_filter_still_blocks_with_the_streamer_in_the_text(transform):
    w = TERMS[0]["term"]
    assert not m.moderate_for_tts(*TRANSFORMS[transform](w), "Ankit").allowed
    assert not m.moderate_for_tts(*TRANSFORMS[transform](w), "Ankit", at_checkout=True).allowed


BENIGN = [
    "Harshit", "Akshita", "Rakshit", "Dikshit", "Randeep", "Shakuntala", "Pakhi", "Kallol", "Mullick", "Sullivan",
    "greetings from Chamarajanagar", "stay at Habshiguda", "Sambodh here", "flew SpiceJet today",
    "my physiotherapist said rest", "Pakistani fans love you", "lollipop for you", "my pedometer says 10k",
    "Kalluri says hi", "Mullen from Dublin", "Negeri Sembilan represent", "Chudasama bhai", "hijrat ki kahani",
    "co-op mode please", "e-mail me the link", "a.k.a. the best", "gr8 stream bro", "5star play", "rs500 for the goal",
    "k-pop dance next", "k thanks", "2-in-1 combo", "re-run that clip", "grapefruit juice", "therapeutic music",
    "despicable me", "auspicious day", "suspicious play lol", "trapped in the zone", "wrapped up nicely",
    "scrapped that plan", "strapped in", "rapper vibes", "skyscraper build", "raccoon city", "tycoon game", "cocoon",
    "niggling injury", "spicy food", "content blocked lol", "in da night no control", "nice stream Ankit",
    "kya baat hai bhai", "ek number", "bahut badiya", "love from Pune", "happy birthday Rahul", "the analysis was good",
    "pear juice", "mujhe tumse pyar hai", "bht badiya", "pls thx", "smh lol", "brb gtg", "nvm", "ty gg wp",
    "hp regen is op", "ragin", "saggin", "that rap's fire", "Pak's batting", "his chin's weak", "grapes,apples",
    "therapist/physio", "grapes\U0001F347yum", "well-draped", "Pakistan\U0001F1F5\U0001F1F0 zindabad", "tycoons",
    "cocoons", "scrapes", "scraping", "draping", "grapeshot", "negative vibes", "Monika", "Sonu Nigam",
    "nikah mubarak", "niqab", "Schwarzenegger", "denigrate", "kk", "kk bye", "tera nigah", "never give up",
    "racing game", "made in china", "goods", "rating 10/10", "con man", "nice shot", "Nikki", "Nikita", "Rapunzel",
    "Coonoor trip", "Gukesh", "Kill Bill", "Shoot Star",
    "Dickens fan", "Essex", "peacock", "Scunthorpe", "engine_error", "TTS_CONTENT_BLOCKED",
    "привет из Москвы", "Γεια σου", "こんにちは", "नमस्ते भाई", "बहुत बढ़िया",
]


@pytest.mark.parametrize("text", BENIGN)
def test_benign_text_stays_allowed_as_name_and_as_message(text):
    assert m.moderate_for_tts("Viewer", text, "Ankit", at_checkout=True).allowed
    assert m.moderate_for_tts(text, "nice stream", "Ankit", at_checkout=True).allowed
    assert m.moderate_for_tts("Rahul", text, "Ankit", at_checkout=True).allowed  # glued: "Rahul" + "grapes"


def test_the_confusables_table_is_the_pinned_tr39_subset():
    table = json.loads((DATA / "confusables_skeleton.json").read_text(encoding="utf-8"))
    assert table["_source"] == "https://www.unicode.org/Public/security/16.0.0/confusables.txt"
    assert table["_unicode_version"] == "16.0.0"
    assert table["_sha256"] == "95bd0aad6dced5ebc63436f459c06ab21a8d107cd842fb57f5c3a1e91bca8611"
    assert len(table["map"]) > 1400
    assert all(not k.isascii() and len(k) == 1 and v.isascii() and v.isalnum() and v == v.lower()
               for k, v in table["map"].items())
    assert all(m._SKELETON[k] == v for k, v in m._HOMOGLYPHS.items())  # the hand table wins


def test_wild_match_is_bounded_and_exact():
    assert m.wild_match("n?gger", "nigger", 1, False) and m.wild_match("n?i?g?g?e?r", "nigger", 0, False)
    assert not m.wild_match("n??ger", "nigger", 1, False)  # two letters filled: over the limit for a 6-letter term
    assert m.wild_match("mega" + m.IL + "oli", "loli", 0, True) and not m.wild_match("abc", "abcd", 1, True)
    assert m.wild_match("x" * 5000 + "rape", "rape", 0, True)
    assert not m.wild_match("rap" + m.EPS + "s", "rapes", 1, False)  # an apostrophe never stands for a letter
    assert m.wild_words("that rap's fire") == ["rap" + m.EPS + "s"]
    assert m.skeletons("pakistan\U0001F1F5\U0001F1F0 zindabad")[0] == ["pakistan pk  zindabad"]


def test_legacy_short_collisions_no_longer_match():
    """kk is not kkk, Monika / Nigam / niqab are not compounds (a 4-5 letter term only at a word's edge, next to 3+
    letters), and the checkout's edit-distance rule is off (never / racing / china)."""
    for text in ("kk", "Monika", "Sonu Nigam", "niqab", "never", "racing", "china", "consider"):
        assert m.moderate_for_tts("Viewer", text, "Ankit", at_checkout=True).allowed, text
    assert not m.moderate_for_tts("Viewer", "k" * 3, "Ankit", at_checkout=True).allowed  # the real kkk still blocks
    five = next(t["term"] for t in TERMS if len(t["term"]) == 5)
    assert not m.moderate_for_tts("Viewer", "mega" + five, "Ankit", at_checkout=True).allowed


ADVERSARIAL = ["n*" * 999, "n*g*e " * 333, "ӏ" * 1999, ("ӏ*" * 9 + " ") * 100, "n " * 999,
               ("ni#ggӏr*wala " * 120)[:1990], "a?" * 999, "x" * 1999, ("k " * 500 + "a.k.a. ") * 2]


@pytest.mark.parametrize("text", ADVERSARIAL, ids=range(len(ADVERSARIAL)))
def test_adversarial_input_finishes_in_bounded_time(text):
    m.default_compiled()
    start = time.perf_counter()
    m.moderate_for_tts("R", text[:1998], "")
    assert time.perf_counter() - start < 2.0  # ~150 ms worst on a laptop; no regex backtracking anywhere
