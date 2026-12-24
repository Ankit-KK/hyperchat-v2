"""Migration order against main: may this commit follow main's migrations?

    python3 -I .github/scripts/migration_order.py <main's commit> <the commit to judge>

Both commits must already be in the local repository. Everything is read from git's objects as text: nothing of the
judged commit is checked out, imported or run (.github/workflows/migration-order.yml runs main's copy of this file).

1. A migration that is on main stays exactly as it is.
2. New files: none, one, or one whole group of .github/migration-groups.txt, read from main.
3. The first new number follows main's last. File name, revision and parent agree, from 0001 to the end.
4. A commit with any change of the migrations has main's .github/, and no other workflow file contains this check's
   name.

It proves the order only, not that a migration is correct, reviewed or approved.
"""

import re
import subprocess
import sys

NAME = "Migration order against main"
FOLDER = "database/migrations/versions"
GROUPS = ".github/migration-groups.txt"
WORKFLOWS, OWN = ".github/workflows", "migration-order.yml"
MAX_BYTES, MAX_NEW = 1_000_000, 50  # the largest migration has 60 kB
FILE = re.compile(r"([0-9]{4})_[a-z0-9_]+\.py")
GROUP = re.compile(r"([0-9]{4}(?:\+[0-9]{4})+) approved [0-9]{4}-[0-9]{2}-[0-9]{2}")
# every plain assignment of one of the two names, wherever it stands in its line
DECLARED = re.compile(rb"(?<![\w.])(?:down_)?revision[ \t]*(?::[^=\n]*)?=(?!=)")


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


def problems(main: str, judged: str) -> list[str]:
    old, new = folder(main, FOLDER), folder(judged, FOLDER)
    if not old:
        raise SystemExit("no migrations on main: wrong commit?")
    if new is None:
        return [f"{FOLDER} is not a plain folder here"]
    found = []
    for name in sorted(old):
        if name not in new:
            found.append(f"{show(name)} is on main and missing here: removed, renamed, or main must be merged in")
        elif new[name] != old[name]:
            found.append(f"{show(name)} is on main and was changed")

    added = sorted(set(new) - set(old))
    if len(added) > MAX_NEW:
        return found + [f"{len(added)} new entries in {FOLDER}"]  # nothing more is read
    odd = [name for name in added if not FILE.fullmatch(name) or text(new[name]) is None]
    if odd:
        return found + [f"{show(name)} is not a plain migration file (0001_name.py)" for name in odd]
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
        parent = b"None" if number == "0001" else b'"%04d"' % (int(number) - 1)
        lines = [line for line in body.splitlines() if DECLARED.search(line)]
        if sorted(lines) != [b"down_revision = " + parent, b'revision = "%s"' % number.encode()]:
            found.append(f"{show(name)} must say once each: revision = \"{number}\", down_revision = {parent.decode()}")

    if new != old and git("ls-tree", main, "--", ".github") != git("ls-tree", judged, "--", ".github"):
        found.append(".github/ differs from main: merge main in; "
                     "a change there and a migration are separate pull requests")
    for name, entry in (folder(judged, WORKFLOWS) or {}).items():
        body = text(entry)
        if body is None:
            found.append(f"workflow {show(name)} is not a plain file")
        elif name != OWN and NAME.lower().encode() in b" ".join(body.split()).lower():
            found.append(f"workflow {show(name)} carries the name of this check")
    return found


if __name__ == "__main__":
    result = problems(*sys.argv[1:])
    print(f"{NAME}: {'FAILED' if result else 'passed'}")
    for line in result[:20]:
        print(f"- {line}")
    if len(result) > 20:
        print(f"- and {len(result) - 20} more")
    sys.exit(bool(result))
