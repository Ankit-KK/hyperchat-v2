"""Deterministic donor-text moderation (port of legacy supabase/functions/_shared/moderation, mod-1.1.0+dict-1.2.0,
hardened as mod-2.0.0+dict-1.3.0 after the 2026-11-29/30 security audit).

No AI, no external service. Runs at checkout, before any order exists, on the donor name and message or AI prompt
(payments/service.py: an offensive text is refused, owner decision 2026-11-30), and again before EVERY paid
provider call (TTS, music, sound effects). Fails closed: invalid input or any internal error means "blocked". The
dictionaries are vendored in data/moderation_dictionary.json (backend-only: never returned by any API). Decisions
match the legacy golden fixture except the reviewed changes in tests/audio/fixtures/moderation_golden_delta.json.

Decision order (as legacy): normalize -> exact term -> phrase/context -> squeezed/substring/fuzzy (the only
checks the allowlist can cancel) -> worst severity; MEDIUM_RISK or above blocks. Only when that allows the text,
mod-2.0.0 checks the donor's own text (never the streamer name) through the views the legacy one misses: the TR39
confusables skeleton, `*`/digits/symbols inside a word as wildcards, and a word split between name and message.
Every check is a dict lookup, a substring test or a bounded NFA: no regex backtracking, cost linear in the input.
"""

import json
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

_DATA = json.loads((Path(__file__).parent / "data" / "moderation_dictionary.json").read_text(encoding="utf-8"))
MODERATION_VERSION = _DATA["MODERATION_VERSION"]
NORMALIZATION_VERSION = _DATA["NORMALIZATION_VERSION"]
MAX_INPUT_CHARS = 2000  # UTF-16 code units, as legacy (JavaScript string length)
BLOCK_CODE = "TTS_CONTENT_BLOCKED"
RANK = {"SAFE": 0, "LOW_RISK": 1, "MEDIUM_RISK": 2, "HIGH_RISK": 3, "CRITICAL": 4}
BLOCK_AT = RANK["MEDIUM_RISK"]

# ── T29 extra word lists (owner decision O1 decides their content; none ship yet) ───────────────────────────────
# Each data/moderation_lists/<name>.json adds TERMS, PHRASES and ALLOWLIST entries to the vendored dictionary, in
# file-name order, for BOTH the checkout and the audio-time filter (one compiled dictionary). A malformed list, an
# unknown key or an id another entry already uses fails at import, so a bad list stops the API and worker starting
# instead of silently blocking every donation. Each loaded list is named in DICTIONARY_VERSION (+<name>-<version>),
# so a deployed set of lists is identifiable.
LISTS_DIR = Path(__file__).parent / "data" / "moderation_lists"
_LIST_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_LIST_KEYS = {"LIST_VERSION", "TERMS", "PHRASES", "ALLOWLIST"}
_TERM_KEYS = ({"id", "term", "category", "severity"}, {"highRisk", "substring"})
_PHRASE_KEYS = ({"id", "phrase", "category", "severity"}, set())


def _check_entry(entry, keys: tuple[set, set], text: str, where: str) -> None:
    required, optional = keys
    if not isinstance(entry, dict) or not required <= set(entry) or set(entry) - required - optional:
        raise ValueError(f"moderation list {where}: entry keys must be {sorted(required)} (+ {sorted(optional)})")
    if not all(isinstance(entry[k], str) and entry[k].strip() for k in ("id", text, "category")):
        raise ValueError(f"moderation list {where}: id, {text} and category must be non-empty strings")
    if entry["severity"] not in RANK or not all(isinstance(entry[k], bool) for k in optional & set(entry)):
        raise ValueError(f"moderation list {where}: bad severity or flag in {entry['id']}")


def load_lists(directory: Path, base: dict) -> tuple[list, list, list, str]:
    """(terms, phrases, allowlist, dictionary version): `base` plus every list file in `directory`, validated."""
    terms, phrases, allow, version = list(base["TERMS"]), list(base["PHRASES"]), list(base["ALLOWLIST"]), \
        base["DICTIONARY_VERSION"]
    ids = {e["id"] for e in terms + phrases}
    for path in sorted(directory.glob("*.json")) if directory.is_dir() else ():
        name = path.stem
        if not _LIST_NAME.fullmatch(name):
            raise ValueError(f"moderation list file name: {path.name}")
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or set(data) - _LIST_KEYS or not isinstance(data.get("LIST_VERSION"), str) \
                or not re.fullmatch(r"[0-9A-Za-z.]{1,16}", data["LIST_VERSION"]):
            raise ValueError(f"moderation list {name}: keys {sorted(_LIST_KEYS)}, LIST_VERSION like 1.0")
        new_terms, new_phrases, new_allow = (data.get(k, []) for k in ("TERMS", "PHRASES", "ALLOWLIST"))
        if not all(isinstance(x, list) for x in (new_terms, new_phrases, new_allow)):
            raise ValueError(f"moderation list {name}: TERMS, PHRASES and ALLOWLIST must be lists")
        for e in new_terms:
            _check_entry(e, _TERM_KEYS, "term", name)
        for e in new_phrases:
            _check_entry(e, _PHRASE_KEYS, "phrase", name)
        if not all(isinstance(a, str) and a.strip() for a in new_allow):
            raise ValueError(f"moderation list {name}: ALLOWLIST entries must be non-empty strings")
        for e in new_terms + new_phrases:
            if e["id"] in ids:
                raise ValueError(f"moderation list {name}: duplicate id {e['id']}")
            ids.add(e["id"])
        terms, phrases, allow = terms + new_terms, phrases + new_phrases, allow + new_allow
        version += f"+{name}-{data['LIST_VERSION']}"
    return terms, phrases, allow, version


_TERMS, _PHRASES, _ALLOWLIST, DICTIONARY_VERSION = load_lists(LISTS_DIR, _DATA)

# ── normalization (legacy engine/normalize.ts) ──────────────────────────────
_INVISIBLE = re.compile("[\u00AD\u034F\u061C\u115F\u1160\u17B4\u17B5\u180B-\u180F\u200B-\u200F\u202A-\u202E"
                        "\u2060-\u206F\u3164\uFE00-\uFE0F\uFEFF\uFFA0\U000E0000-\U000E007F]")
_HOMOGLYPHS = {
    "а": "a", "в": "b", "с": "c", "е": "e", "ё": "e", "һ": "h", "н": "h", "і": "i", "ї": "i",
    "ј": "j", "к": "k", "м": "m", "о": "o", "р": "p", "г": "r", "ѕ": "s", "т": "t", "у": "y",
    "х": "x", "ԁ": "d", "ԛ": "q", "ԝ": "w", "п": "n", "и": "u", "ь": "b", "з": "3",
    "α": "a", "β": "b", "ε": "e", "η": "n", "ι": "i", "κ": "k", "ν": "v", "ο": "o", "ρ": "p",
    "τ": "t", "υ": "u", "χ": "x", "γ": "y", "ω": "w", "μ": "u", "ς": "s", "σ": "o",
    "ı": "i", "ł": "l", "ø": "o", "đ": "d", "ħ": "h", "ŧ": "t", "ß": "ss", "æ": "ae", "œ": "oe",
}
_LEET = {"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "6": "g", "7": "t", "8": "b", "9": "g",
         "@": "a", "$": "s", "!": "i", "|": "i", "+": "t", "€": "e", "£": "l", "¡": "i"}
_TOKEN_SYMBOLS = set("@$!|+€£¡")
_LATIN_MARKS = re.compile("([a-z])[̀-ͯ]+")
_RUN3 = re.compile(r"(.)\1{2,}", re.DOTALL)
_RUN2 = re.compile(r"(.)\1+", re.DOTALL)


def base_normalize(text: str) -> str:
    """Case, Unicode, invisible chars, Latin diacritics, homoglyphs. Keeps spaces/punctuation."""
    if not isinstance(text, str):
        raise TypeError("normalize: input must be a string")
    s = _INVISIBLE.sub("", unicodedata.normalize("NFKC", text)).lower()
    s = unicodedata.normalize("NFC", _LATIN_MARKS.sub(r"\1", unicodedata.normalize("NFD", s)))
    return "".join(_HOMOGLYPHS.get(ch, ch) for ch in s)


# ── hardened views (mod-2.0.0): run only after the legacy decision allowed the text ─────────────────
# TR39 confusables skeleton, filtered to non-ASCII -> ASCII letters/digits (data/confusables_skeleton.json,
# generated by scripts/gen_confusables.py; source, version and sha256 in its header). The hand table wins.
_SKELETON = json.loads((Path(__file__).parent / "data" / "confusables_skeleton.json")
                       .read_text(encoding="utf-8"))["map"] | _HOMOGLYPHS
_IL_LIKE = frozenset(ch for ch, t in _SKELETON.items() if t in ("i", "l"))  # palochka, dotless i, ...: either
WILD = "?"
EPS = "\u0002"  # an apostrophe or hyphen inside a word: stands for nothing, never for a letter ("rap's")
_EPS_CHARS = frozenset("'\u2019\u02bc`-\u2010\u2011\u2013\u2014")
WILD_MIN_LETTERS = 3
IL = "\u0001"  # marked view: an i/l look-alike, read as either letter (a donor U+0001 can only add blocks)
_FLAG_LETTERS = re.compile("[\U0001F1E6-\U0001F1FF]+")  # regional indicators: a word of their own ("Pakistan🇵🇰")


def _skeleton(text: str, il: str | None = None) -> str:
    """`text` with every confusable mapped (before the Latin mark strip, so an accent on a Cyrillic letter goes
    too); the i/l look-alikes become `il` when given. Same spaces/punctuation as the input."""
    def fold(t: str) -> str:
        return "".join(ch if ch in _IL_LIKE else _SKELETON.get(ch, ch)
                       for ch in unicodedata.normalize("NFD", t.lower()))

    # mapped once before NFKC too: NFKC turns some look-alikes into others (lunate sigma c -> final sigma s)
    text = _FLAG_LETTERS.sub(lambda r: f" {r.group()} ", _INVISIBLE.sub("", text))
    s = unicodedata.normalize("NFD", unicodedata.normalize("NFKC", fold(text)).lower())
    s = "".join(il if il is not None and ch in _IL_LIKE else _SKELETON.get(ch, ch) for ch in s)
    return unicodedata.normalize("NFC", _LATIN_MARKS.sub(r"\1", s))


def skeletons(text: str) -> tuple[list[str], str | None]:
    """The skeleton views for the dictionary checks (plus all-i and all-l ones when the text has i/l look-alikes),
    and the IL-marked view for wild_words (None without look-alikes)."""
    views = [_skeleton(text)]
    if not any(ch in _IL_LIKE for ch in unicodedata.normalize("NFD", unicodedata.normalize("NFKC", text).lower())):
        return views, None
    return list(dict.fromkeys(views + [_skeleton(text, "i"), _skeleton(text, "l")])), _skeleton(text, IL)


def wild_words(text: str) -> list[str]:
    """Words (split on white space) with a digit, `*` or any symbol between letters (each becomes WILD, an
    apostrophe or hyphen EPS; leading and trailing ones are dropped) or with an IL mark. Only those words, with
    >= WILD_MIN_LETTERS letters."""
    out = []
    for word in text.split():
        w = "".join(ch if ch == IL or unicodedata.category(ch)[0] in "LM" else EPS if ch in _EPS_CHARS else WILD
                    for ch in word).strip(WILD + EPS)
        if (WILD in w or EPS in w or IL in w) and sum(ch not in (WILD, EPS) for ch in w) >= WILD_MIN_LETTERS:
            out.append(collapse2(w))
    return out


def wild_match(word: str, term: str, fills: int, anywhere: bool) -> bool:
    """Does `word` (letters, WILD, EPS and IL) spell `term`? Each WILD stands for nothing or for one letter (at
    most `fills` of them for a letter), EPS for nothing; IL stands for i or l. anywhere=True: `term` may sit inside the word
    (compounds). An NFA over (term position, fills used): O(len(word) x len(term) x fills), no backtracking."""
    n = len(term)
    states = {(0, 0)}
    for ch in word:
        if anywhere:
            states.add((0, 0))
        nxt = set()
        for j, k in states:
            if ch == EPS:
                nxt.add((j, k))
            elif ch == WILD:
                nxt.add((j, k))
                if j < n and k < fills:
                    nxt.add((j + 1, k + 1))
            elif j < n and (term[j] == ch or (ch == IL and term[j] in "il")):
                nxt.add((j + 1, k))
        if anywhere and any(j == n for j, _ in nxt):
            return True
        states = nxt
        if not states and not anywhere:
            return False
    return any(j == n for j, _ in states)


def _is_letter(ch: str) -> bool:
    return unicodedata.category(ch).startswith("L")


def leet(token: str) -> str:
    if not any(_is_letter(ch) for ch in token):
        return token
    return "".join(_LEET.get(ch, ch) for ch in token)


def collapse2(token: str) -> str:
    """Runs of 3+ identical chars -> 2 ("niiiice" -> "niice")."""
    return _RUN3.sub(r"\1\1", token)


def collapse1(token: str) -> str:
    """Every run -> 1 (used only with allowlist protection)."""
    return _RUN2.sub(r"\1", token)


def _raw_tokens(text: str) -> list[str]:
    """Runs of letters, marks, digits and the leet symbols (legacy TOKEN_RE)."""
    out, cur = [], []
    for ch in text:
        if unicodedata.category(ch)[0] in "LMN" or ch in _TOKEN_SYMBOLS:
            cur.append(ch)
        elif cur:
            out.append("".join(cur))
            cur = []
    if cur:
        out.append("".join(cur))
    return out


@dataclass(frozen=True)
class Normalized:
    base: str
    tokens: list[str]
    squeezed: list[str]
    joined: list[str]  # runs of 3+ fragments of <= 2 chars glued together (high-risk checks only)
    lengths: tuple = ()  # mod-2.0.0: each token's length before the repeat collapse


def normalize_text(text: str) -> Normalized:
    base = base_normalize(text)
    raw = _raw_tokens(base)
    tokens = [t for t in (collapse2(leet(r)) for r in raw) if t]
    joined, run = [], []
    for r in raw:
        if len(r) <= 2:
            run.append(r)
        else:
            if len(run) >= 3:
                joined.append(collapse2(leet("".join(run))))
            run = []
    if len(run) >= 3:
        joined.append(collapse2(leet("".join(run))))
    return Normalized(base, tokens, [collapse1(t) for t in tokens], joined, tuple(len(leet(r)) for r in raw))


# ── compiled dictionaries ───────────────────────────────────────────────────
@dataclass(frozen=True)
class Entry:
    id: str
    category: str
    severity: str
    high_risk: bool = False
    min_len: int = 0  # mod-2.0.0: letters the token needs before collapse ("kkk" is 3, so "kk" is not kkk)


@dataclass(frozen=True)
class Compiled:
    exact: dict
    squeezed: dict
    high_risk_singles: list
    substr: list
    phrases: list
    allow: frozenset
    wild: tuple = ()  # (entry, term, fills, compound) for the WILD view: every blocking single-word term


def _toks(s: str) -> list[str]:
    return normalize_text(s).tokens


def compile_dictionaries(terms: list, phrases: list, allowlist: list) -> Compiled:
    if not terms:
        raise ValueError("dictionary_unavailable")
    if not phrases:
        raise ValueError("phrases_unavailable")
    exact, squeezed, high, substr, compiled_phrases, wild = {}, {}, [], [], [], []

    def keep(m: dict, k: str, e: Entry) -> None:
        cur = m.get(k)
        if cur is None or RANK[e.severity] > RANK[cur.severity]:
            m[k] = e

    for t in terms:
        if not t.get("id") or not t.get("term") or t.get("severity") not in RANK:
            raise ValueError("malformed_dictionary_entry")
        words = _toks(t["term"])
        raw = [leet(r) for r in _raw_tokens(base_normalize(t["term"]))]
        e = Entry(t["id"], t["category"], t["severity"], bool(t.get("highRisk")),
                  len(raw[0]) if len(words) == 1 and len(raw[0]) > len(words[0]) else 0)
        if not words:
            continue
        if len(words) > 1:
            compiled_phrases.append((e, words))
            continue
        c2 = words[0]
        keep(exact, c2, e)
        keep(squeezed, collapse1(c2), e)
        if e.high_risk and len(c2) >= 5:
            high.append((e, c2))
        if t.get("substring") and len(c2) >= 4:
            substr.append((e, c2, collapse1(c2)))
        if RANK[e.severity] >= BLOCK_AT and len(c2) >= 4:
            wild.append((e, c2, 2 if len(c2) >= 7 else 1, bool(t.get("substring")) and len(c2) >= COMPOUND_ANYWHERE))
    for p in phrases:
        words = _toks(p["phrase"])
        if words:
            compiled_phrases.append((Entry(p["id"], p["category"], p["severity"]), words))
    allow = frozenset(t for a in allowlist for t in _toks(a))
    return Compiled(exact, squeezed, high, substr, compiled_phrases, allow, tuple(wild))


COMPOUND_ANYWHERE = 6  # mod-2.0.0: a substring term this long matches anywhere in a word ...
COMPOUND_EDGE_REST = 3  # ... a shorter one (4-5) only at its start or end, next to 3+ more letters ("megaX")


def _inside(word: str, key: str) -> bool:
    """A substring term inside a longer word. Short keys only at an edge: "Monika", "Nigam", "tycoons" stay."""
    if len(key) >= COMPOUND_ANYWHERE:
        return key in word
    return len(key) >= 4 and len(word) - len(key) >= COMPOUND_EDGE_REST and (
        word.startswith(key) or word.endswith(key))


@lru_cache(maxsize=1)
def default_compiled() -> Compiled:
    return compile_dictionaries(_TERMS, _PHRASES, _ALLOWLIST)


def _set_of(words: list[str]) -> frozenset:
    out = set()
    for w in words:
        for t in _toks(w):
            out.add(t)
            out.add(collapse1(t))
    return frozenset(out)


_VERBS = _set_of(_DATA["THREAT_VERBS"])
_DIE = _set_of(_DATA["DIE_WORDS"])
_MARKERS = _set_of(_DATA["DIE_MARKERS"])
_TARGETS = _set_of(_DATA["TARGET_WORDS"])
_MINORS = _set_of(_DATA["MINOR_WORDS"])
_CHILD_SEX = _set_of(_DATA["CHILD_SEXUAL_WORDS"])
_TSEX = _set_of(_DATA["TARGETED_SEXUAL_WORDS"])
_AGE = re.compile(r"\b([1-9]|1[0-7])\s?(yo|y/o|yrs?|years?|saal)\b", re.ASCII)


def _in(s: frozenset, t: str) -> bool:
    return t in s or collapse1(t) in s


def _levenshtein(a: str, b: str, limit: int) -> int:
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i]
        row_min = i
        for j in range(1, len(b) + 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (0 if a[i - 1] == b[j - 1] else 1)))
            row_min = min(row_min, cur[j])
        if row_min > limit:
            return limit + 1
        prev = cur
    return prev[len(b)]


def _analyze(n: Normalized, targets: set, c: Compiled, fuzzy: bool = True) -> list[tuple[str, str, str]]:
    hits: list[tuple[str, str, str]] = []  # (rule id, category, severity) in legacy order
    add = hits.append
    tokens = n.tokens
    matched = set()
    # 1. exact term (never cancelled by the allowlist)
    for i, t in enumerate(tokens):
        e = c.exact.get(t)
        if e and (not e.min_len or not n.lengths or n.lengths[i] >= e.min_len):
            add((e.id, e.category, e.severity))
            matched.add(i)
    for j in n.joined:  # joined split-letter view: high-risk entries only
        e = c.exact.get(j)
        if e is None and j not in c.allow:
            e = c.squeezed.get(collapse1(j))
        if e is not None and (e.high_risk or RANK[e.severity] >= BLOCK_AT):  # mod-2.0.0: any blocking term
            add((e.id, e.category, e.severity))
        elif j not in c.allow:
            for entry, c2, _ in c.substr:
                if c2 in j:
                    add((entry.id, entry.category, entry.severity))
                    break
        for entry, words in c.phrases:  # mod-2.0.0: a blocking phrase spelled out letter by letter ("k m s y o u")
            if RANK[entry.severity] >= BLOCK_AT and "".join(words) in j:
                add((entry.id, entry.category, entry.severity))
                break
    # 2. phrases (consecutive tokens, tolerant to repeated letters)
    squeezed = n.squeezed  # collapse1 of every token, computed once (mod-2.0.0: same result, linear cost)
    for entry, words in c.phrases:
        size = len(words)
        sq_words = [collapse1(w) for w in words]
        for i in range(0, len(tokens) - size + 1):
            if all(tokens[i + k] == w or squeezed[i + k] == sq_words[k] for k, w in enumerate(words)):
                add((entry.id, entry.category, entry.severity))
                break

    # 2b. context / combination rules
    def is_target(t: str) -> bool:
        return _in(_TARGETS, t) or _in(targets, t)

    for i, t in enumerate(tokens):
        if _in(_VERBS, t):
            for j in range(i + 1, min(i + 4, len(tokens))):
                if is_target(tokens[j]):
                    add(("ctx.threat.verb_target", "threats", "CRITICAL"))
                    break
        if is_target(t):
            for j in range(max(0, i - 3), min(i + 4, len(tokens))):
                e = c.exact.get(tokens[j])
                if j != i and e is not None and e.category == "sexual_violence":
                    add(("ctx.sv.target", "sexual_violence", "CRITICAL"))
                    break
        if _in(_DIE, t):
            win = tokens[max(0, i - 5):i + 4]
            if any(_in(_MARKERS, w) for w in win) and any(is_target(w) for w in win):
                add(("ctx.threat.die_target", "threats", "HIGH_RISK"))
        if _in(_TSEX, t):
            for j in range(i + 1, min(i + 3, len(tokens))):
                if is_target(tokens[j]):
                    add(("ctx.harass.sexual_target", "harassment", "LOW_RISK"))
                    break
    has_minor = any(_in(_MINORS, t) for t in tokens) or _AGE.search(n.base) is not None
    has_sexual = any(_in(_CHILD_SEX, t) or (c.exact.get(t) is not None and c.exact[t].category == "sexual")
                     for t in tokens)
    if has_minor and has_sexual:
        add(("ctx.child.minor_sexual", "child_safety", "CRITICAL"))

    # 3. squeezed / substring / fuzzy: the only checks the allowlist can cancel
    for i, t in enumerate(tokens):
        if i in matched or t in c.allow:
            continue
        t1 = squeezed[i]
        sq = c.squeezed.get(t1) if len(t1) >= 3 else None  # mod-2.0.0: a lone "k" is not kkk
        if sq is not None:
            add((sq.id, sq.category, sq.severity))
            continue
        hit = next(((e.id, e.category, e.severity) for e, c2, c1 in c.substr
                    if _inside(t, c2)),  # never on the repeat-collapsed word: "trapping" is not a compound
                   None)
        if hit:
            add(hit)
            continue
        if len(t) < 5 or not fuzzy:  # at checkout the edit-distance rule is off: "never", "racing", "china"
            continue
        for e, c2 in c.high_risk_singles:
            if c2[0] != t[0]:
                continue
            limit = 2 if len(c2) >= 7 else 1
            if _levenshtein(t, c2, limit) <= limit:
                add((e.id, e.category, e.severity))
                break
    return hits


def _has(word: str, term: str) -> bool:
    return term in word if IL not in word else wild_match(word, term, 0, True)


def _wild_hits(text: str, c: Compiled, whole_only: bool = False) -> list[tuple[str, str, str]]:
    hits = []
    for w in wild_words(text):
        plain = w.replace(WILD, "").replace(EPS, "")
        allowed = plain in c.allow  # cancels only the compound check: a filled WILD is a deliberate substitution
        parts = re.split(f"[{WILD}{EPS}]", w)
        for e, term, fills, compound in c.wild:
            # the whole word, or (long compound terms) inside it across a separator, which then stands for nothing
            # (each letter run alone is already a token, with the allowlist: "grapes,apples" stays)
            whole = len(term) - fills <= len(plain) <= len(term) and wild_match(w, term, fills, False)
            if whole or (compound and not allowed and not whole_only and len(plain) >= len(term) and _has(plain, term)
                         and not any(_has(part, term) for part in parts)):
                hits.append((e.id, e.category, e.severity))
                break
    return hits


def _glued_hits(name: str, text: str, c: Compiled, normalize) -> list[tuple[str, str, str]]:
    """A word split across the two fields: the name's last word + the message's first word, matched whole only
    (exact or squeezed term), so a name never forms a compound with the message ("Rahul" + "grapes")."""
    if not name.split() or not text.split():
        return []
    hits = []
    left, right = name.split()[-1], text.split()[0]
    views, marked = skeletons(left + right)
    for view in views:
        own = {t for side in (left, right) for v in skeletons(side)[0] for t in normalize(v).tokens}
        for t in normalize(view).tokens:
            if t in own:  # not across the boundary: the name and message views already checked it
                continue
            e = c.exact.get(t)
            e = e if e and not e.min_len else None if t in c.allow or len(collapse1(t)) < 3 else c.squeezed.get(
                collapse1(t))
            if e is not None:
                hits.append((e.id, e.category, e.severity))
    return hits + _wild_hits(marked or views[0], c, whole_only=True)


# Owner 2026-11-30: real given names that are also dictionary terms. Accepted only as the WHOLE donor name
# (case-insensitive, exact): inside a message, a compound or a word glued from name + message they still block.
DONOR_NAMES = frozenset({"nigar", "nikka"})


def is_allowed_donor_name(name: str) -> bool:
    return name.strip().casefold() in DONOR_NAMES


def split_word_blocked(name: str, text: str) -> bool:
    """Does the name's last word glued to the message's first word form a blocking term? True on any failure."""
    try:
        return any(RANK[h[2]] >= BLOCK_AT for h in _glued_hits(name, text, default_compiled(), normalize_text))
    except Exception:  # noqa: BLE001 - fail closed
        return True


def _hardened_hits(name: str, text: str, targets: set, c: Compiled, normalize,
                   fuzzy: bool) -> list[tuple[str, str, str]]:
    """The views the legacy engine misses, on the donor's own text only (never the streamer's name): confusables
    skeleton, WILD letters, and a word split between the name and the message."""
    hits = _glued_hits(name, text, c, normalize)
    views, marked = skeletons(" ".join(p for p in (name, text) if p))
    for view in views:
        hits += _analyze(normalize(view), targets, c, fuzzy)
    return hits + _wild_hits(marked or views[0], c)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    severity: str = "SAFE"
    category: str | None = None
    rule_id: str | None = None
    invalid: bool = False


def _utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


_INVALID = Decision(False, "HIGH_RISK", "invalid", "invalid_input", invalid=True)


def moderate_for_tts(supporter_name: str | None, content: str | None, streamer_name: str | None,
                     *, compiled=default_compiled, normalize=normalize_text, at_checkout: bool = False) -> Decision:
    """allowed=False on a block, invalid input or ANY internal failure (fail closed).

    at_checkout (payments/service.py): the streamer name is a target for the context rules but never part of
    the analysed text (legacy appends it, so "nice shot" + "Ankit" reads as a threat), the donor's own name is not
    a target ("Kill Bill"), and the edit-distance rule is off (it refuses "never", "racing", "china")."""
    try:
        parts = [supporter_name, content, streamer_name]
        if any(p is not None and not isinstance(p, str) for p in parts):
            return _INVALID
        name, text, streamer = (p or "" for p in parts)
        if _utf16_len(name) + _utf16_len(text) + _utf16_len(streamer) in (0,) \
                or _utf16_len(name) + _utf16_len(text) + _utf16_len(streamer) > MAX_INPUT_CHARS \
                or not (name + text).strip().strip("﻿").strip():
            return _INVALID
        c = compiled()
        n = normalize(" ".join([name, text] if at_checkout else [name, text, streamer]))
        if n is None or not isinstance(n.tokens, list):
            raise ValueError("normalization_failed")
        targets = set()
        for who in (streamer_name,) if at_checkout else (streamer_name, supporter_name):
            for t in normalize(who or "").tokens:
                if len(t) >= 3:
                    targets.add(t)
                    targets.add(collapse2(t))
        worst = None
        for h in _analyze(n, targets, c, not at_checkout):
            if worst is None or RANK[h[2]] > RANK[worst[2]]:
                worst = h
        if worst is not None and RANK[worst[2]] >= BLOCK_AT:
            return Decision(False, worst[2], worst[1], worst[0])
        for h in _hardened_hits(name, text, targets, c, normalize, not at_checkout):  # only when the legacy views allowed it
            if RANK[h[2]] >= BLOCK_AT and (worst is None or RANK[h[2]] > RANK[worst[2]]):
                worst = h
        if worst is not None and RANK[worst[2]] >= BLOCK_AT:
            return Decision(False, worst[2], worst[1], worst[0])
        return Decision(True, *(worst[2], worst[1], worst[0]) if worst else ("SAFE", None, None))
    except Exception:  # noqa: BLE001 - fail closed; never logs the input
        return Decision(False, "CRITICAL", "engine_error", "engine_error")
