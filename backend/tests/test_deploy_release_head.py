"""deploy/tools/check-release-head.sh (migration 0118): nothing starts unless the release `current` names and the
database are at the same migration. Fake releases under a fake root; psql is a fake, or the real one."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.integration import PG_HOST, fixture_db, requires_db, target

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "deploy" / "tools" / "check-release-head.sh"
VERSIONS = REPO / "database/migrations/versions"
ID, OTHER = "0123456789ab", "ba9876543210"
ROOTS = {"dev": "opt/hyperchat", "prod": "opt/hyperchat-prod"}
posix = pytest.mark.skipif(shutil.which("bash") is None or os.name == "nt", reason="needs a POSIX bash")


def release(tmp_path, *migrations, env="prod", current=ID) -> None:
    root = tmp_path / "root" / ROOTS[env]
    for name in (ID, OTHER):
        (root / "releases" / name / "database/migrations/versions").mkdir(parents=True)
    for m in migrations:
        (root / "releases" / ID / f"database/migrations/versions/{m}_x.py").write_text("")
    if current:
        (root / "current").symlink_to(root / "releases" / current)


def check(tmp_path, *args, psql="false") -> tuple[int, str]:
    fake = tmp_path / "psql"
    fake.write_text(f"#!/usr/bin/env bash\n{psql}\n")
    fake.chmod(0o755)
    out = subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, timeout=60,
                         env={**os.environ, "HYPERCHAT_CHECK_PSQL": str(fake),
                              "HYPERCHAT_CHECK_PREFIX": str(tmp_path / "root")})
    return out.returncode, out.stdout


def answers(head, reads) -> str:
    return f'case "$*" in *alembic_version*) echo "{head}" ;; *) echo "{reads}" ;; esac'


def test_the_release_steps_name_the_check_and_it_only_reads():
    for doc in ("deploy/README.md", "docs/operations/sign-in-release-0118/README.md"):
        assert "deploy/tools/check-release-head.sh" in (REPO / doc).read_text(encoding="utf-8")
    script = SCRIPT.read_text(encoding="utf-8")
    assert not re.search(r"\b(INSERT|UPDATE|DELETE|ALTER|CREATE|DROP|GRANT|TRUNCATE)\b", script)


@posix
@pytest.mark.parametrize("env", ["dev", "prod"])
@pytest.mark.parametrize("migrations, head, reads", [(("0117", "0118"), "0118", "f"), (("0116", "0117"), "0117", "t")])
def test_a_matching_release_passes_before_and_after_0118(tmp_path, env, migrations, head, reads):
    release(tmp_path, *migrations, env=env)
    code, out = check(tmp_path, env, ID, psql=answers(head, reads))
    assert code == 0 and out.startswith("OK"), out


@posix
@pytest.mark.parametrize("migrations, current, psql, says", [
    (("0117",), ID, answers("0118", "f"), "needs database head 0117, the database is at 0118"),  # old code on 0118
    (("0117", "0118"), ID, answers("0117", "t"), "needs database head 0118, the database is at 0117"),  # without it
    (("0117", "0118"), OTHER, answers("0118", "f"), "current is not release"),
    (("0117", "0118"), None, answers("0118", "f"), "current is not release"),
    ((), ID, answers("0118", "f"), "has no migrations"),
    (("0118",), ID, answers("0118", "t"), "right on password hashes"),  # given back by hand
    (("0117",), ID, answers("0117", "f"), "right on password hashes"),
    (("0118",), ID, answers("0118", ""), "right on password hashes"),
    (("0118",), ID, answers("", "f"), "head could not be read"),
    (("0118",), ID, "exit 2", "head could not be read"),
])
def test_every_mix_and_every_doubt_is_a_fail(tmp_path, migrations, current, psql, says):
    release(tmp_path, *migrations, current=current)
    code, out = check(tmp_path, "prod", ID, psql=psql)
    assert code == 1 and out.startswith("FAIL") and says in out and "Start nothing" in out, out


@posix
@pytest.mark.parametrize("args", [(), ("prod",), ("stage", ID), ("prod", "../etc"), ("prod", "")])
def test_wrong_use_is_never_a_pass(tmp_path, args):
    assert check(tmp_path, *args)[0] == 2


@posix
@requires_db
def test_against_the_real_database(tmp_path):
    name, port = target()  # a later option replaces the script's own
    real = f'exec psql "$@" -h {PG_HOST} -p {port} -d {name} -U hyperchat_readonly'
    release(tmp_path, max(p.name[:4] for p in VERSIONS.glob("[0-9]*_*.py")))
    assert check(tmp_path, "prod", ID, psql=real)[0] == 0
    with fixture_db() as conn:
        conn.execute("GRANT SELECT (password_hash) ON public.users TO hyperchat_app")
        try:
            code, out = check(tmp_path, "prod", ID, psql=real)
            assert code == 1 and "right on password hashes" in out, out
        finally:
            conn.execute("REVOKE SELECT (password_hash) ON public.users FROM hyperchat_app")
    assert check(tmp_path, "prod", ID, psql=real)[0] == 0
