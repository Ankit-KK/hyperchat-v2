"""The migration order check (.github/scripts/migration_order.py) on made-up commits. They are built from git objects,
never from files on disk, so a link, a submodule or an odd file name is the same on every system."""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".github/scripts/migration_order.py"
_spec = importlib.util.spec_from_file_location("migration_order", SCRIPT)
order = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(order)
GROUP = "# groups\n0007+0008 approved 2026-01-31\n"
FOLDER = f"{order.FOLDER} is not a plain folder here"
ODD = "is not a plain migration file (0001_name.py)"
MANY = "new migrations: only one, or one approved group, at a time"
APART = "differs from main: merge main in; a change there and a migration are separate pull requests"
HUB = f".github/ {APART}"


def git(*args: str, data: bytes = b"") -> str:
    return subprocess.run(["git", *args], input=data, check=True, capture_output=True).stdout.decode().strip()


def migration(number: int, parent: int | None = None, *, revision: str | None = None) -> str:
    before = number - 1 if parent is None else parent
    return (f'"""Synthetic."""\nrevision = "{revision or f"{number:04}"}"\n'
            f'down_revision = {f"{chr(34)}{before:04}{chr(34)}" if before else None}\n')


def tree(content: dict) -> str:
    """{name: text, a nested dict, or (mode, type, object)} -> the tree's id."""
    lines = b""
    for name, value in content.items():
        if isinstance(value, dict):
            entry = ("040000", "tree", tree(value))
        elif isinstance(value, tuple):
            entry = value
        elif value is None:
            continue
        else:
            entry = ("100644", "blob", git("hash-object", "-w", "--stdin", data=value.encode()))
        lines += " ".join(entry).encode() + b"\t" + name.encode() + b"\0"
    return git("mktree", "-z", "--missing", data=lines)


def commit(versions, **github) -> str:
    """A repository with this migration folder, .github/ and the files beside the migrations; `groups`, `workflows`,
    `database` and `beside` (database/migrations/) replace or add to the usual ones, None takes a file away."""
    hub = {"migration-groups.txt": github.get("groups", GROUP),
           "workflows": {"ci.yml": "name: CI\n", order.OWN: f"name: {order.NAME}\n", **github.get("workflows", {})}}
    inner = {"env.py": "env", "load_once.py": "load", "runtime_roles.py": "roles", "versions": versions}
    inner |= github.get("beside", {})
    outer = {"alembic.ini": "ini", "README.md": "read", "etl": {"a.py": "a"}, "migrations": inner}
    outer |= github.get("database", {})
    content = {".github": hub, "database": outer}
    return git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit-tree", "-m", "x", tree(content))


def files(*numbers: int) -> dict:
    return {f"{n:04}_m{n}.py": migration(n) for n in numbers}


def upto(last: int) -> dict:
    return files(*range(1, last + 1))


MAIN = files(1, 2, 3)


@pytest.fixture(autouse=True)
def repository(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    git("init", "-q")


def review(versions, main=MAIN, **changes) -> tuple[list[str], list[str]]:
    return order.problems(commit(main), commit(versions, **changes))


def judge(versions, main=MAIN, **changes) -> list[str]:
    found, look = review(versions, main, **changes)
    assert look == []
    return found


def test_no_migration_the_next_one_and_the_whole_approved_group_pass():
    assert judge(MAIN) == []
    assert judge(MAIN, workflows={"other.yml": "name: Other\n"}, groups="0004+0005 approved 2026-02-01\n") == []
    assert judge(upto(4)) == []
    assert judge(upto(8), main=upto(6)) == []


NEXT = upto(4)
LINK = ("120000", "blob", "ce013625030ba8dba906f756967f9e9ca394464a")
SUBMODULE = ("160000", "commit", "1" * 40)
SAY = "'0004_x.py' must say once each, and in no other form: revision = \"0004\", down_revision = \"0003\""
CASES = {
    "gap": (files(1, 2, 3, 5), ["'0005_m5.py': the number at this place in the sequence is 0004"]),
    "duplicate": (MAIN | {"0003_other.py": migration(3)},
                  ["'0003_other.py': the number at this place in the sequence is 0004"]),
    "placeholder": (MAIN | {"9004_x.py": migration(9004, 3)}, ["'9004_x.py' still has a placeholder number"]),
    "wrong parent": (MAIN | {"0004_x.py": migration(4, 2)},
                     [SAY]),
    "name and revision differ": (MAIN | {"0004_x.py": migration(4, revision="0005")},
                                 [SAY]),
    "two that are no group": (upto(5), [f"2 {MANY}"]),
    "edited": (MAIN | {"0002_m2.py": migration(2) + "# later\n"}, ["'0002_m2.py' is on main and was changed"]),
    "renamed": (files(1, 3) | {"0002_new.py": migration(2)},
                ["'0002_m2.py' is on main and missing here: removed, renamed, or main must be merged in"]),
    "behind main": (upto(2), ["'0003_m3.py' is on main and missing here: removed, renamed, or main must be merged in"]),
    "folder is a file": ("not a folder", [FOLDER]),
    "folder is a link": (LINK, [FOLDER]),
    "folder is a submodule": (SUBMODULE, [FOLDER]),
    "migration is a link": (MAIN | {"0004_x.py": LINK}, [f"'0004_x.py' {ODD}"]),
    "migration is a submodule": (MAIN | {"0004_x.py": SUBMODULE}, [f"'0004_x.py' {ODD}"]),
    "migration is a folder": (MAIN | {"0004_x.py": {"a.py": "x"}}, [f"'0004_x.py' {ODD}"]),
    "migration is huge": (MAIN | {"0004_x.py": migration(4) + "#" * order.MAX_BYTES}, [f"'0004_x.py' {ODD}"]),
    "another kind of file": (MAIN | {"notes.txt": "x"}, [f"'notes.txt' {ODD}"]),
    "other digits": (MAIN | {"\u0660\u0660\u0660\u0664_x.py": migration(4)},
                     [f"'\\u0660\\u0660\\u0660\\u0664_x.py' {ODD}"]),
    "very many files": (MAIN | {f"{n:04}_x.py": LINK for n in range(4, 60)}, [f"56 new entries in {order.FOLDER}"]),
}


@pytest.mark.parametrize("case", CASES)
def test_everything_else_fails_and_says_why(case):
    versions, expected = CASES[case]
    assert judge(versions) == expected


def test_a_migration_that_became_executable_is_refused():
    same_text = git("hash-object", "-w", "--stdin", data=migration(2).encode())
    assert judge(MAIN | {"0002_m2.py": ("100755", "blob", same_text)}) == [
        "'0002_m2.py' is on main and was changed", f"'0002_m2.py' {ODD}"]


def test_a_group_counts_only_whole_and_only_from_main():
    for number in (7, 8):
        assert judge(upto(number), main=upto(number - 1)) == [
            f"000{number} comes only together with its group 0007+0008"]
    assert judge(upto(5), groups=GROUP + "0004+0005 approved 2026-02-01\n") == [f"2 {MANY}", HUB]
    with pytest.raises(SystemExit, match="cannot be read"):
        order.problems(commit(MAIN, groups="0004+0005\n"), commit(NEXT))


def test_a_stacked_branch_is_seen_with_everything_it_brings():
    assert judge(files(1, 2, 3, 4, 9)) == [
        f"2 {MANY}", "'0009_m9.py': the number at this place in the sequence is 0005"]


def test_the_check_and_a_migration_never_change_together():
    for change in ({order.OWN: "name: weaker\n"}, {"other.yml": "name: Other\n"}):
        assert judge(MAIN, workflows=change) == []
        assert judge(NEXT, workflows=change) == [HUB]
        assert HUB in judge(MAIN | {"0002_m2.py": "x"}, workflows=change)
    newer = commit(MAIN, workflows={"other.yml": "name: Other\n"})
    assert order.problems(newer, commit(NEXT)) == ([HUB], [])  # only main changed .github/: merging main in solves it


@pytest.mark.parametrize(("path", "change"), {
    "database/ 'alembic.ini'": {"database": {"alembic.ini": "script_location = elsewhere"}},
    "database/ 'pyproject.toml'": {"database": {"pyproject.toml": "[tool.alembic]"}},  # Alembic reads one there
    "database/ 'psycopg.py'": {"database": {"psycopg.py": "x"}},  # database/ comes first on Python's import path
    "database/ 'psycopg'": {"database": {"psycopg": {"__init__.py": "x"}}},
    "database/migrations/ 'env.py'": {"beside": {"env.py": "x"}},
    "database/migrations/ 'load_once.py'": {"beside": {"load_once.py": None}},
    "database/migrations/ '__pycache__'": {"beside": {"__pycache__": {"env.cpython-314.pyc": "x"}}},
    "database/migrations/ 'runtime_roles.py'": {"beside": {"runtime_roles.py": LINK}},
}.items(), ids=lambda value: value if isinstance(value, str) else "")
def test_what_decides_how_migrations_run_never_changes_together_with_one(path, change):
    assert review(NEXT, **change) == ([f"{path} {APART}"], [])
    found, look = review(MAIN, **change)  # on its own it may change, and the output says so
    if "runtime_roles" not in path:
        assert (found, look) == ([], [f"{path} differs from main: it decides how every migration runs"])
    if "env.py" in path:  # only main changed it: taking main in solves it
        assert order.problems(commit(MAIN, **change), commit(NEXT)) == ([f"{path} {APART}"], [])


def test_the_role_list_may_change_with_a_migration_and_is_reported():
    told = "database/migrations/ 'runtime_roles.py' differs from main: migrations that are already on main read it too"
    for versions in (NEXT, MAIN):
        assert review(versions, beside={"runtime_roles.py": "a new role"}) == ([], [told])
    assert judge(NEXT, database={"README.md": "x", "etl": {"a.py": "b", "c.py": "c"}}) == []  # decide nothing here


PLAIN = migration(4)
FORMS = {
    "a second line": PLAIN + 'if True: revision = "0009"\n',
    "the same line twice": PLAIN + 'revision = "0004"\n',
    "in brackets": PLAIN + '(down_revision) = "0001"\n',
    "a tuple": PLAIN + 'down_revision, x = "0001", 1\n',
    "a list with a star": PLAIN + '[*down_revision] = "0001"\n',
    "a loop": PLAIN + 'for down_revision in ("0001",): pass\n',
    "a chain": PLAIN + 'x = down_revision = "0001"\n',
    "added to": PLAIN + 'revision += "9"\n',
    "annotated": PLAIN + 'revision: str = "0009"\n',
    "walrus": PLAIN + '(revision := "0009")\n',
    "with": PLAIN + 'with open("x") as revision: pass\n',
    "except": PLAIN + "try: pass\nexcept Exception as revision: pass\n",
    "match": PLAIN + "match 1:\n    case revision: pass\n",
    "deleted": PLAIN + "del down_revision\n",
    "a function": PLAIN + "def revision(): pass\n",
    "a class": PLAIN + "class down_revision: pass\n",
    "global": PLAIN + "def f():\n    global revision\n",
    "imported": PLAIN + "import revision.x\n",
    "imported as": PLAIN + "import os as revision\n",
    "imported with a star": PLAIN + "from os import *\n",
    "by its text": PLAIN + 'globals()["down_revision"] = "0001"\n',
    "another alphabet": PLAIN + "\uff52evision = '0009'\n",  # a wide letter r: the same name to Python
    "lines that are only text": f'x = """\n{PLAIN.replace(chr(34) * 3, "")}"""\n',
    "lines that are not at the top": "if True:\n" + "".join(f"    {line}\n" for line in PLAIN.splitlines()),
    "a number": 'revision = 4\ndown_revision = "0003"\n',
    "in another module": PLAIN + 'x.down_revision = "0001"\n',
    "computed": 'revision = "00" + "04"\ndown_revision = "0003"\n',
    "one is missing": 'revision = "0004"\n',
}


@pytest.mark.parametrize("form", FORMS)
def test_the_two_names_are_set_once_and_plainly(form):
    assert judge(MAIN | {"0004_x.py": FORMS[form]}) == [SAY]


def test_reading_the_two_names_is_allowed():
    text = PLAIN + "TITLE = f'{revision} after {down_revision}'\ndef upgrade():\n    print(revision, x.revision)\n"
    assert judge(MAIN | {"0004_x.py": text}) == []


@pytest.mark.parametrize("text", ["revision = (", "\0", "# coding: nothing\n", "x = " + "(" * 5000,
                                  "x = " + "-" * 200_000 + "1", "x = a" + ".b" * 200_000, "if 1:\n" * 3 + "\tx"],
                         ids=("syntax", "zero byte", "coding", "brackets", "signs", "attributes", "tabs"))
def test_what_python_cannot_read_fails_and_nothing_is_run(text):
    judged = commit(MAIN | {"0004_x.py": text})  # a process of its own: whatever happens there, it must not pass
    run = subprocess.run([sys.executable, "-I", str(SCRIPT), commit(MAIN), judged], capture_output=True, text=True)
    assert run.returncode != 0 and "passed" not in run.stdout
    ran = MAIN | {"0004_x.py": PLAIN + "raise SystemExit('this was run')\n"}
    assert judge(ran) == []


def test_the_migrations_that_are_on_main_pass_the_reading():
    found = sorted((ROOT / order.FOLDER).glob("*.py"))[:122]  # later ones may still wait for their parent on a branch
    for i, path in enumerate(found, 1):
        parent = f"{i - 1:04}" if i > 1 else None
        assert order.declares(order.ast.parse(path.read_bytes()), f"{i:04}", parent), path.name
    assert len(found) == 122


def test_no_other_workflow_carries_the_name():
    folded = order.NAME.upper().replace(" ", "\n      ")
    copy = {"copy.yml": f"jobs:\n  x:\n    name: >-\n      {folded}\n"}
    assert judge(MAIN, workflows=copy) == ["workflow 'copy.yml' carries the name of this check"]
    assert judge(MAIN, workflows={"copy.yml": LINK}) == ["workflow 'copy.yml' is not a plain file"]


def test_two_entries_of_one_name_are_refused():
    first, second = (git("hash-object", "-w", "--stdin", data=migration(n).encode()) for n in (4, 5))
    raw = b"".join(b"100644 0004_x.py\0" + bytes.fromhex(oid) for oid in (first, second))
    twice = git("hash-object", "-t", "tree", "-w", "--literally", "--stdin", data=raw)
    assert judge(("040000", "tree", twice)) == ["database/migrations/versions is not a plain folder here"]


def test_the_command_fails_closed_and_prints_names_safely():
    def run(judged: str):
        command = [sys.executable, "-I", str(SCRIPT), commit(MAIN), judged]
        return subprocess.run(command, capture_output=True, text=True)

    good = run(commit(NEXT))
    assert (good.returncode, good.stdout) == (0, f"{order.NAME}: passed\n")
    hostile = "x\n::error::made up\r\x1b[31m\u202e" + "y" * 240
    bad = run(commit(MAIN | {hostile: "x"} | {f"z{i}": "x" for i in range(30)}))
    lines = bad.stdout.splitlines()
    assert bad.returncode == 1 and len(lines) == 22 and lines[-1] == "- and 11 more"
    assert lines[1].startswith("- 'x\\n::error::made up\\r\\x1b[31m\\u202eyyy") and bad.stdout.isascii()
    assert all(line.startswith("- ") and len(line) < 250 for line in lines[1:])
    assert run("0" * 40).returncode == 1  # a commit that is not there
    noted = run(commit(NEXT, beside={"runtime_roles.py": "x"}))  # seen in the review although it passes
    assert noted.returncode == 0 and noted.stdout.startswith("::warning::Look at this in the review: database/")
    new = run(commit(MAIN, database={hostile: "x"}))
    assert len(new.stdout.splitlines()) == 2 and new.stdout.isascii()


def test_the_workflow_only_reads():
    text = (ROOT / ".github/workflows" / order.OWN).read_text(encoding="utf-8")
    code = [line.split(" #")[0].rstrip() for line in text.splitlines() if not line.lstrip().startswith("#")]
    assert f"    name: {order.NAME}" in code
    assert code[code.index("permissions:") + 1:][:2] == ["  contents: read", ""]
    assert sum("permissions" in line for line in code) == 1
    for never in ("secrets", "GITHUB_TOKEN", "github.token", "install", "ref:", "allow-unsafe", "checkout -", "cache"):
        assert not any(never in line for line in code), never
    assert [line.strip() for line in code if "uses:" in line] == ["- uses: actions/checkout@v4"]
    assert "          persist-credentials: false" in code
    # an updated pull request also has event.before, its own earlier commit: only a push may be compared with it
    assert [line.strip() for line in code if "before" in line] == [
        "MAIN: ${{ github.event_name == 'push' && github.event.before || 'refs/heads/main' }}"]
    script = code[code.index("        run: |"):]
    assert not any("${{" in line for line in script)  # values reach the shell as environment variables only
    listed = (ROOT / order.GROUPS).read_text(encoding="utf-8").splitlines()
    assert all(line.startswith("#") or order.GROUP.fullmatch(line) for line in listed)
