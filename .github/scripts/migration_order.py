"""Migration order against main: may this commit follow main's migrations?

    python3 -I .github/scripts/migration_order.py <main's commit> <the commit to judge>

Both commits must already be in the local repository. Everything is read from git's objects as text: nothing of the
judged commit is checked out, imported or run (.github/workflows/migration-order.yml runs main's copy of this file).

1. A migration that is on main stays exactly as it is.
2. New files: none, one, or one whole group of .github/migration-groups.txt, read from main.
3. The first new number follows main's last. File name, revision and parent agree, from 0001 to the end. Each file sets
   the two names once, plainly, and nowhere else; it is read as a syntax tree, never run.
4. A commit with any change of the migrations has main's .github/ and main's copy of what decides how migrations run:
   database/alembic.ini, everything in database/migrations/ except versions/ and runtime_roles.py, and no new name
   directly in database/ (Alembic puts that folder on Python's import path). runtime_roles.py changes together with a
   migration by design: it is reported, not refused.
5. No other workflow file contains this check's name.

A help against mistakes, not enforcement. It proves the order only, not that a migration is correct, reviewed or
approved. Do not make it a required check before a real run of it was seen on a pull request (see the workflow).
"""

import ast
import re
import subprocess
import sys

NAME = "Migration order against main"
DATABASE, BESIDE = "database", "database/migrations"
FOLDER = f"{BESIDE}/versions"
ROLES = "runtime_roles.py"
GROUPS = ".github/migration-groups.txt"
WORKFLOWS, OWN = ".github/workflows", "migration-order.yml"
MAX_BYTES, MAX_NEW = 1_000_000, 50  # the largest migration has 60 kB
FILE = re.compile(r"([0-9]{4})_[a-z0-9_]+\.py")
GROUP = re.compile(r"([0-9]{4}(?:\+[0-9]{4})+) approved [0-9]{4}-[0-9]{2}-[0-9]{2}")


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], check=True, capture_output=True, timeout=60).stdout


def show(name: str) -> str:
    """A name from the judged commit, safe to print: one line, ASCII, short."""
    return ascii(name if len(name) <= 100 else name[:100] + "...")


def folder(commit: str, path: str) -> dict[str, tuple[str, str, str]] | None:
    """{name: (mode and type, object, size)}, or None when there is no such folder (a link or a file is none)."""
    try:
        listed = git("ls-tree", "-z", "-l", f"{commit}:{path}")
    except subprocess.CalledProcessError:
        return None
    entries = {}
    for line in listed.split(b"\0")[:-1]:
        facts, name = line.split(b"\t", 1)
        mode, kind, oid, size = facts.decode("ascii").split()
        name = name.decode("utf-8", "backslashreplace")
        if name in entries:
            return None  # two entries of one name: which one counts would depend on the reader
        entries[name] = (f"{mode} {kind}", oid, size)
    return entries


def text(entry: tuple[str, str, str]) -> bytes | None:
    """The content of a plain file of reasonable size; None for a link, a submodule, a folder or a huge file."""
    mode, oid, size = entry
    return git("cat-file", "blob", oid) if mode == "100644 blob" and int(size) <= MAX_BYTES else None


def approved_groups(commit: str) -> list[str]:
    listed = folder(commit, ".github") or {}
    if "migration-groups.txt" not in listed:
        return []
    lines = (text(listed["migration-groups.txt"]) or b"unreadable").decode("ascii", "replace").splitlines()
    matches = [GROUP.fullmatch(line) for line in lines if line and not line.startswith("#")]
    if None in matches:
        raise SystemExit(f"{GROUPS} on main cannot be read: one group per line, like 0001+0002 approved 2026-01-31")
    return [m[1] for m in matches]


def declares(module: ast.Module, number: str, parent: str | None) -> bool:
    """Whether the file sets revision and down_revision to these values, once each as a plain line of its own, and has
    the two names nowhere else except to read them: no other target, import, function, parameter or text."""
    wanted = {"revision": number, "down_revision": parent}
    plain = [node.targets[0].id for node in module.body
             if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
             and node.targets[0].id in wanted and isinstance(node.value, ast.Constant)
             and node.value.value == wanted[node.targets[0].id]]
    uses = 0
    for node in ast.walk(module):
        if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
            continue
        for _, value in ast.iter_fields(node):
            for word in value if isinstance(value, list) else [value]:
                uses += isinstance(word, str) and word in wanted
        uses += isinstance(node, ast.alias) and (node.name == "*" or node.name.split(".")[0] in wanted)
    return sorted(plain) == sorted(wanted) and uses == 2


def beside(main: str, judged: str) -> list[tuple[str, str]]:
    """[(path, how to print it)]: what differs from main among the files beside versions/ that decide what runs."""
    different = []
    for path in (DATABASE, BESIDE):
        old, new = folder(main, path) or {}, folder(judged, path) or {}
        for name in sorted(set(old) | set(new)):
            free = name == "versions" if path == BESIDE else name in old and name != "alembic.ini"
            if not free and old.get(name) != new.get(name):
                different.append((f"{path}/{name}", f"{path}/ {show(name)}"))
    return different


def problems(main: str, judged: str) -> tuple[list[str], list[str]]:
    """What fails the check, and what only has to be looked at."""
    old, new = folder(main, FOLDER), folder(judged, FOLDER)
    if not old:
        raise SystemExit("no migrations on main: wrong commit?")
    if new is None:
        return [f"{FOLDER} is not a plain folder here"], []
    found, look = [], []
    roles_plain = (folder(judged, BESIDE) or {}).get(ROLES, ("",))[0] == "100644 blob"
    for path, shown in beside(main, judged):
        if path == f"{BESIDE}/{ROLES}" and roles_plain:
            look.append(f"{shown} differs from main: migrations that are already on main read it too")
        elif new == old:
            look.append(f"{shown} differs from main: it decides how every migration runs")
        else:
            found.append(f"{shown} differs from main: merge main in; "
                         "a change there and a migration are separate pull requests")
    for name in sorted(old):
        if name not in new:
            found.append(f"{show(name)} is on main and missing here: removed, renamed, or main must be merged in")
        elif new[name] != old[name]:
            found.append(f"{show(name)} is on main and was changed")

    added = sorted(set(new) - set(old))
    if len(added) > MAX_NEW:
        return found + [f"{len(added)} new entries in {FOLDER}"], look  # nothing more is read
    odd = [name for name in added if not FILE.fullmatch(name) or text(new[name]) is None]
    if odd:
        return found + [f"{show(name)} is not a plain migration file (0001_name.py)" for name in odd], look
    numbers, groups = [name[:4] for name in added], approved_groups(main)
    if len(added) > 1 and "+".join(numbers) not in groups:
        found.append(f"{len(added)} new migrations: only one, or one approved group, at a time")
    if len(added) == 1:
        found += [f"{numbers[0]} comes only together with its group {g}" for g in groups if numbers[0] in g.split("+")]

    for i, name in enumerate(sorted(new), 1):
        number, body = name[:4], text(new[name])
        if not FILE.fullmatch(name) or body is None:
            found.append(f"{show(name)} is not a plain migration file (0001_name.py)")
            continue
        if number[0] == "9":
            found.append(f"{show(name)} still has a placeholder number")
            continue
        if i != int(number):
            found.append(f"{show(name)}: the number at this place in the sequence is {i:04}")
        try:
            module = ast.parse(body)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            found.append(f"{show(name)} cannot be read by Python {sys.version_info[0]}.{sys.version_info[1]}")
            continue
        parent = None if number == "0001" else f"{int(number) - 1:04}"
        if not declares(module, number, parent):
            shown = f'"{parent}"' if parent else None
            found.append(f"{show(name)} must say once each, and in no other form: "
                         f'revision = "{number}", down_revision = {shown}')

    if new != old and git("ls-tree", main, "--", ".github") != git("ls-tree", judged, "--", ".github"):
        found.append(".github/ differs from main: merge main in; "
                     "a change there and a migration are separate pull requests")
    for name, entry in (folder(judged, WORKFLOWS) or {}).items():
        body = text(entry)
        if body is None:
            found.append(f"workflow {show(name)} is not a plain file")
        elif name != OWN and NAME.lower().encode() in b" ".join(body.split()).lower():
            found.append(f"workflow {show(name)} carries the name of this check")
    return found, look


if __name__ == "__main__":
    result, notes = problems(*sys.argv[1:])
    for line in notes[:20]:
        print(f"::warning::Look at this in the review: {line}")
    print(f"{NAME}: {'FAILED' if result else 'passed'}")
    for line in result[:20]:
        print(f"- {line}")
    if len(result) > 20:
        print(f"- and {len(result) - 20} more")
    sys.exit(bool(result))
