"""Operator commands for the legal document registry (migration 0091, docs/legal-acceptance.md).

    python -B -m app.legal.operator publish --repo <hyperchat-frontend clone> --commit <sha> --document creator_terms \\
        --version 2026-10-24 --published-at 2026-10-24T00:00:00+05:30 --effective-at 2026-11-07T00:00:00+05:30 \\
        --operator <your label> --dsn "<libpq conninfo of the migrator>" [--correction] [--dry-run]
    python -B -m app.legal.operator check --repo <clone> --commit <sha> --dsn "<conninfo of hyperchat_readonly>"

The document's bytes are read from the clone's object database (git cat-file blob <commit>:src/data/legal/<file>), never
from a checkout or typed text, and hashed as they are (SHA-256; LF line ends, a CR refuses). The JSON's slug must be the
file's name (the page is /<slug>) and its "published" / "effective" dates must be the dates of --published-at /
--effective-at. publish inserts one row through public.legal_document_publish as hyperchat_owner (SET ROLE after
connecting as the migrator, as the migrations do); --correction marks a version that needs no new acceptance. The
database keeps history in order (an effective time after every earlier one; the first version needs acceptance).

check compares every document kind's file at the website commit with the newest registry row of that kind and exits 1
on any difference (a kind missing from the registry, another hash, another page): the release gate for both
repositories. It only reads. Output is JSON: keys, versions and hashes, never document text.
"""

import argparse
import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

LEGAL_DIR = "src/data/legal"
OWNER = "hyperchat_owner"
_COMMIT = re.compile(r"[0-9a-f]{40}")


class Refused(Exception):
    pass


def _git(repo: Path, *args: str) -> bytes:
    run = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)
    if run.returncode != 0:
        raise Refused(f"git {args[0]} failed: {run.stderr.decode(errors='replace').strip()[:200]}")
    return run.stdout


def resolve_commit(repo: Path, commit: str) -> str:
    full = _git(repo, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}").decode().strip()
    if not _COMMIT.fullmatch(full):
        raise Refused(f"not a commit: {commit}")
    return full


def document_bytes(repo: Path, commit: str, file_name: str) -> bytes:
    data = _git(repo, "cat-file", "blob", f"{commit}:{LEGAL_DIR}/{file_name}")
    if b"\r" in data:
        raise Refused(f"{file_name} has CR line ends at {commit}: the registry hashes LF bytes")
    return data


def describe(data: bytes, file_name: str) -> dict:
    """sha256, the page and the JSON's published / effective dates ("24 October 2026")."""
    try:
        doc = json.loads(data.decode("utf-8"))
        published = datetime.strptime(doc["published"], "%d %B %Y").date()
        effective = datetime.strptime(doc["effective"], "%d %B %Y").date()
    except (ValueError, KeyError, TypeError) as exc:
        raise Refused(f"{file_name}: not a legal document file ({type(exc).__name__})") from None
    if doc.get("slug") != file_name.removesuffix(".json"):
        raise Refused(f"{file_name}: its slug is not its file name")
    return {"sha256": hashlib.sha256(data).hexdigest(), "public_path": "/" + doc["slug"],
            "published": published, "effective": effective}


def _when(value: str) -> datetime:
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        raise argparse.ArgumentTypeError("give a time with its UTC offset, e.g. 2026-11-07T00:00:00+05:30")
    return at


def _kinds(conn) -> dict[str, str]:
    return dict(conn.execute("SELECT document_key, file_name FROM public.legal_document_kinds").fetchall())


def publish(args, conn) -> dict:
    kinds = _kinds(conn)
    if args.document not in kinds:
        raise Refused(f"unknown document kind: {args.document} (known: {', '.join(sorted(kinds))})")
    commit = resolve_commit(args.repo, args.commit)
    info = describe(document_bytes(args.repo, commit, kinds[args.document]), kinds[args.document])
    if info["published"] != args.published_at.date() or info["effective"] != args.effective_at.date():
        raise Refused(f"the file says published {info['published']}, effective {info['effective']}; the arguments "
                      f"say {args.published_at.date()}, {args.effective_at.date()}")
    row = {"document_key": args.document, "version": args.version, "sha256": info["sha256"],
           "public_path": info["public_path"], "website_commit": commit,
           "published_at": args.published_at.isoformat(), "effective_at": args.effective_at.isoformat(),
           "requires_acceptance": not args.correction}
    if args.dry_run:
        return {"result": "dry_run", "document": row}
    with conn.transaction():
        (doc_id,) = conn.execute(
            "SELECT public.legal_document_publish(%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (args.document, args.version, info["sha256"], info["public_path"], commit, args.published_at,
             args.effective_at, not args.correction, args.operator)).fetchone()
    return {"result": "published", "id": doc_id, "document": row}


def check(args, conn) -> dict:
    commit = resolve_commit(args.repo, args.commit)
    newest = {r["document_key"]: r for r in conn.cursor(row_factory=dict_row).execute(
        "SELECT DISTINCT ON (document_key) document_key, version, sha256, public_path, website_commit "
        "FROM public.legal_documents ORDER BY document_key, effective_at DESC")}
    rows = []
    for key, file_name in sorted(_kinds(conn).items()):
        site = describe(document_bytes(args.repo, commit, file_name), file_name)
        reg = newest.get(key)
        rows.append({"document_key": key, "website_sha256": site["sha256"],
                     "registry_version": reg and reg["version"], "registry_sha256": reg and reg["sha256"],
                     "match": bool(reg) and reg["sha256"] == site["sha256"]
                     and reg["public_path"] == site["public_path"]})
    return {"result": "match" if all(r["match"] for r in rows) else "differs", "website_commit": commit,
            "documents": rows}


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m app.legal.operator", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("publish", "check"):
        s = sub.add_parser(name)
        s.add_argument("--repo", type=Path, required=True, help="a hyperchat-frontend clone (read only)")
        s.add_argument("--commit", required=True, help="the website commit")
        s.add_argument("--dsn", required=True, help="libpq conninfo: publish as the migrator (SET ROLE to the "
                       "owner), check as hyperchat_readonly; peer auth, no password on the command line")
        if name == "publish":
            s.add_argument("--document", required=True, help="the document kind, e.g. creator_terms")
            s.add_argument("--version", required=True, help="the version label, e.g. 2026-10-24")
            s.add_argument("--published-at", type=_when, required=True)
            s.add_argument("--effective-at", type=_when, required=True)
            s.add_argument("--operator", required=True, help="your operator label (recorded)")
            s.add_argument("--correction", action="store_true",
                           help="this version needs no new acceptance (earlier acceptances stay valid)")
            s.add_argument("--dry-run", action="store_true", help="show the row, write nothing")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        with psycopg.connect(args.dsn, autocommit=True) as conn:
            if args.command == "publish":
                conn.execute(f"SET ROLE {OWNER}")  # before any read: the migrator itself has no USAGE on public
                out = publish(args, conn)
            else:
                out = check(args, conn)
    except (Refused, psycopg.Error) as exc:
        print(json.dumps({"result": "refused", "reason": str(exc).splitlines()[0][:300]}))
        return 2
    print(json.dumps(out, indent=2))
    return 1 if out["result"] == "differs" else 0


if __name__ == "__main__":
    sys.exit(main())
