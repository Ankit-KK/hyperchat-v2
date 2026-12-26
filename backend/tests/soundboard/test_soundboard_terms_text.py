"""The API serves only the terms' version id; the text the owner reads is the frontend's copy (TERMS_TEXT). The two
must not drift: docs/soundboard-terms.md (current section) and the dashboard's text for VERSION are compared clause by
clause. No database."""

import json
import re
from pathlib import Path

import pytest

from app.soundboard import terms

REPO = Path(__file__).resolve().parents[3]


def documented() -> list[tuple[str, str]]:
    current = (REPO / "docs" / "soundboard-terms.md").read_text(encoding="utf-8").split("\n---\n")[1]
    clauses = re.split(r"^\d+\. ", current, flags=re.MULTILINE)[1:]
    return [tuple(" ".join(c.split()).replace("`", "").split(" — ", 1)) for c in clauses]


def test_the_documented_current_terms_have_nine_clauses_and_no_penalty():
    clauses = documented()
    assert len(clauses) == 9 and all(len(c) == 2 for c in clauses)
    assert "penalty" not in str(clauses).lower()


def test_the_dashboard_shows_the_documented_text_for_the_current_version():
    # found by content, not by path: moving the file must not silently switch the comparison off
    sources = [p for p in (REPO / "frontend" / "apps" / "web").rglob("*.tsx")
               if "node_modules" not in p.parts and ".next" not in p.parts
               and "const TERMS_TEXT" in p.read_text(encoding="utf-8")]
    if not sources:
        pytest.skip("the acceptance screen (#425) is not in this tree: the backend must not be released without it")
    [source] = sources
    text = source.read_text(encoding="utf-8")
    block = re.search(rf'"{terms.VERSION}": \[\n(.*?)\n  \],', text, re.DOTALL)
    assert block, f"the dashboard has no text for {terms.VERSION}: its owners could not accept"
    strings = [json.loads(f'"{s}"') for s in re.findall(r'"((?:[^"\\\n]|\\.)*)"', block.group(1))]
    assert list(zip(strings[0::2], strings[1::2])) == documented()
