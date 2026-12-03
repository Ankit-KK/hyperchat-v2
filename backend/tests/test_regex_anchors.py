"""Regex anchors in backend/app (audit T24 follow-up). A validation pattern used with .match/.search must end at \\Z:
"$" also matches before a trailing newline, so "abc\\n" passes "^abc$". And it must use [0-9], not \\d, which also
matches other scripts' digits (int() then accepts them too). This walks every re.compile/match/search/fullmatch call
with a literal pattern and fails on either shape. There is no allow-list: payments (6a-2.16, #242) was the last."""

import ast
import re
import sys
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"
RE_CALLS = {"compile", "match", "search", "fullmatch"}


def _literal(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):  # an f-string: its constant parts, with {} for each value
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    return None


def violations() -> list[tuple[str, int, str, str]]:
    found = []
    for path in sorted(APP.rglob("*.py")):
        rel = path.relative_to(APP).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in RE_CALLS
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "re" and node.args):
                continue
            pattern = _literal(node.args[0])
            if pattern is None:
                continue
            problems = []
            if pattern.endswith("$") and not pattern.endswith("\\$"):
                problems.append("ends with $ (use \\Z)")
            if "\\d" in pattern:
                problems.append("uses \\d (use [0-9])")
            if problems:
                found.append((rel, node.lineno, pattern, "; ".join(problems)))
    return found


def test_no_regex_in_the_app_ends_with_dollar_or_uses_backslash_d():
    assert violations() == []


def test_the_guard_catches_both_shapes(tmp_path, monkeypatch):
    (tmp_path / "x.py").write_text('import re\nA = re.compile(r"^a$")\nB = re.fullmatch(rf"{x}\\d+", y)\n'
                                   'C = re.compile(r"^a\\Z")\nD = re.compile(r"\\$")\n')
    monkeypatch.setattr(sys.modules[__name__], "APP", tmp_path)
    assert [(v[1], v[3]) for v in violations()] == [(2, "ends with $ (use \\Z)"), (3, "uses \\d (use [0-9])")]


def test_backslash_z_and_ascii_digits_mean_what_the_guard_assumes():
    assert re.match(r"^abc$", "abc\n") and not re.match(r"^abc\Z", "abc\n")
    assert re.fullmatch(r"\d+", "\u0967\u0968") and not re.fullmatch(r"[0-9]+", "\u0967\u0968")
