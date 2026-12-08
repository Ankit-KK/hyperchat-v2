"""The registry's operator commands (app.legal.operator) end to end on a FRESH database copy (verify_db): publish as the
migrator (SET ROLE to the owner) from a throwaway hyperchat-frontend-shaped git repository, and check as
hyperchat_readonly. Needs git (the CI runner has it)."""

import hashlib
import json
import shutil
import subprocess
from datetime import datetime

import pytest

from app.legal import operator
from tests.integration import PG_HOST, target

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
FILES = {"terms-and-conditions.json": "creator_terms", "privacy-policy.json": "privacy_policy",
         "cancellation-refunds.json": "refund_policy", "viewer-terms.json": "viewer_terms"}
WHEN = ("--published-at", "2026-10-24T00:00:00+05:30", "--effective-at", "2026-11-07T00:00:00+05:30")


def doc(file_name: str, published="24 October 2026", effective="7 November 2026", text="v1") -> bytes:
    body = {"slug": file_name.removesuffix(".json"), "title": "T", "published": published, "effective": effective,
            "sections": [{"id": "a", "blocks": [{"kind": "paragraph", "text": text}]}]}
    return (json.dumps(body, indent=2) + "\n").encode()


def git(repo, *args) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, files: dict[str, bytes]) -> str:
    legal = repo / "src" / "data" / "legal"
    legal.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (legal / name).write_bytes(data)
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "docs")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def site(tmp_path):
    repo = tmp_path / "site"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "core.autocrlf", "false")
    return repo


def dsn(name: str, user: str) -> str:
    return f"host={PG_HOST} port={target()[1]} dbname={name} user={user}"


def run(capsys, *argv) -> tuple[int, dict]:
    code = operator.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def publish(capsys, repo, sha, db, document, version, *extra):
    return run(capsys, "publish", "--repo", str(repo), "--commit", sha, "--dsn", dsn(db, "hyperchat_migrator"),
               "--document", document, "--version", version, "--operator", "test-operator", *WHEN, *extra)


def check(capsys, repo, sha, db):
    return run(capsys, "check", "--repo", str(repo), "--commit", sha, "--dsn", dsn(db, "hyperchat_readonly"))


def test_publish_hashes_the_committed_bytes_and_check_gates_on_any_difference(verify_db, site, capsys):
    first = commit(site, {n: doc(n) for n in FILES})
    code, out = check(capsys, site, first, verify_db)  # empty registry: every kind differs
    assert code == 1 and out["result"] == "differs" and not any(d["match"] for d in out["documents"])
    code, out = publish(capsys, site, first[:7], verify_db, "creator_terms", "2026-10-24", "--dry-run")
    assert code == 0 and out["result"] == "dry_run"
    assert out["document"]["sha256"] == hashlib.sha256(doc("terms-and-conditions.json")).hexdigest()
    assert out["document"]["website_commit"] == first and out["document"]["public_path"] == "/terms-and-conditions"
    for name, key in FILES.items():
        code, out = publish(capsys, site, first, verify_db, key, "2026-10-24")
        assert code == 0 and out["result"] == "published" and out["document"]["requires_acceptance"] is True, out
    code, out = check(capsys, site, first, verify_db)
    assert code == 0 and out["result"] == "match" and len(out["documents"]) == 4
    # a later website commit with a changed privacy text: check fails until a new version is published
    later = commit(site, {"privacy-policy.json": doc("privacy-policy.json", published="1 December 2026",
                                                     effective="8 December 2026", text="v2")})
    code, out = check(capsys, site, later, verify_db)
    assert code == 1 and [d["document_key"] for d in out["documents"] if not d["match"]] == ["privacy_policy"]
    code, out = run(capsys, "publish", "--repo", str(site), "--commit", later, "--dsn", dsn(verify_db, "hyperchat_migrator"),
                    "--document", "privacy_policy", "--version", "2026-12-01", "--operator", "test-operator",
                    "--published-at", "2026-12-01T00:00:00+05:30", "--effective-at", "2026-12-08T00:00:00+05:30",
                    "--correction")
    assert code == 0 and out["document"]["requires_acceptance"] is False
    assert check(capsys, site, later, verify_db)[0] == 0


def test_publish_refuses_dates_line_ends_slugs_and_reordering(verify_db, site, capsys):
    sha = commit(site, {n: doc(n) for n in FILES})
    code, out = run(capsys, "publish", "--repo", str(site), "--commit", sha, "--dsn", dsn(verify_db, "hyperchat_migrator"),
                    "--document", "creator_terms", "--version", "x", "--operator", "o",
                    "--published-at", "2026-10-25T00:00:00+05:30", "--effective-at", "2026-11-07T00:00:00+05:30")
    assert code == 2 and out["result"] == "refused" and "the file says" in out["reason"]
    crlf = commit(site, {"terms-and-conditions.json": doc("terms-and-conditions.json").replace(b"\n", b"\r\n")})
    code, out = publish(capsys, site, crlf, verify_db, "creator_terms", "x")
    assert code == 2 and "CR line ends" in out["reason"]
    wrong = commit(site, {"terms-and-conditions.json": doc("privacy-policy.json")})  # another slug
    code, out = publish(capsys, site, wrong, verify_db, "creator_terms", "x")
    assert code == 2 and "slug" in out["reason"]
    code, out = publish(capsys, site, "f" * 40, verify_db, "creator_terms", "x")
    assert code == 2
    code, out = publish(capsys, site, sha, verify_db, "no_such_kind", "x")
    assert code == 2 and "unknown document kind" in out["reason"]
    code, out = publish(capsys, site, sha, verify_db, "creator_terms", "2026-10-24", "--correction")
    assert code == 2 and "must require acceptance" in out["reason"]
    assert publish(capsys, site, sha, verify_db, "creator_terms", "2026-10-24")[0] == 0
    code, out = publish(capsys, site, sha, verify_db, "creator_terms", "again")  # the same effective time
    assert code == 2 and "never reordered" in out["reason"]
    with pytest.raises(SystemExit):  # a time without its offset
        operator.parser().parse_args(["publish", "--repo", ".", "--commit", "x", "--dsn", "x", "--document", "x",
                                      "--version", "x", "--operator", "x", "--published-at", "2026-10-24T00:00:00",
                                      "--effective-at", "2026-11-07T00:00:00+05:30"])
    assert datetime.fromisoformat(WHEN[1]).utcoffset() is not None
