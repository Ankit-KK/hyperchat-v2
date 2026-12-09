"""Historical PostgreSQL 15 backup sets (owner decision 2026-12-09: PostgreSQL 17 is the only application version; PG15 stays
only to restore the retained historical sets, which are PG15 dumps).

restore_check refuses any pg_restore whose major differs from the set's source (pg_restore_major_differs_from_the_source), so
those sets can only be checked with PostgreSQL 15 tools. With the PG15 CI job gone, this file keeps that path tested for real,
inside the PostgreSQL 17 job (which installs the PG15 binaries next to the 17 ones):

  * test_a_real_pg15_set_...: a genuine PG15-format set (a private PG15 cluster, the migrations at head, the real backup script
    with PG15 tools) is checked and restored by restore_check --pg-bin <15>/bin into a scratch PG15 cluster, and the 17 tools
    refuse it;
  * test_missing_pg15_tools_...: when the PG15 tools are missing the test FAILS in CI (HYPERCHAT_REQUIRE_PG15_TOOLS=1) and is
    skipped elsewhere with the text tests/ci_guard.py turns into a failing job; wrong-major tools count as missing.
"""

import getpass
import os
import re
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest

from app.backup import restore_check
from tests.backup.helpers import REPO, env_for, needs_bash, run_script, sets_in
from tests.backup.test_restore_check import check
from tests.ci_guard import DB_SKIP

PG15_BIN = Path(os.environ.get("HYPERCHAT_TEST_PG15_BIN") or "/usr/lib/postgresql/15/bin")
CURRENT_BIN = Path(os.environ.get("HYPERCHAT_TEST_PG_BIN") or "/usr/lib/postgresql/17/bin")
TOOLS = ("pg_dump", "pg_restore", "initdb", "pg_ctl", "psql")
RUNTIME_ROLES = ("hyperchat_migrator, hyperchat_app, hyperchat_worker, hyperchat_readonly, hyperchat_lifecycle, hyperchat_auth, "
                 "hyperchat_stepup, hyperchat_payrecovery, hyperchat_paymonitor, hyperchat_alertdelivery, hyperchat_rates, "
                 "hyperchat_invoice_scan")


def tools_major(bin_dir: Path) -> int | None:
    """The major of the PostgreSQL tools in bin_dir, or None when a tool is missing or unreadable."""
    if not all((bin_dir / t).is_file() for t in TOOLS):
        return None
    try:
        out = subprocess.run([str(bin_dir / "pg_dump"), "--version"], capture_output=True, text=True, timeout=30).stdout
        return restore_check._major(out)
    except (OSError, subprocess.SubprocessError, restore_check.CheckError):
        return None


def require_tools(bin_dir: Path, major: int, required: bool) -> Path:
    """The tools of `major` in bin_dir. Missing (or of another major): FAIL when required (CI), otherwise skip with the text
    tests/ci_guard.py fails a job on, so a configuration that lost the tools can never pass green."""
    if tools_major(bin_dir) == major:
        return bin_dir
    if required:
        pytest.fail(f"no PostgreSQL {major} binaries matching the historical backup sets in {bin_dir}: CI installs them "
                    f"(.github/scripts/pgdg-install.sh {major}); the PG15 restore path would go untested")
    pytest.skip(f"no PostgreSQL {major} binaries matching the test server ({bin_dir})")


def _fake_tools(directory: Path, major: int) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    for tool in TOOLS:
        (directory / tool).write_text(f"#!/bin/sh\necho '{tool} (PostgreSQL) {major}.4'\n")
        (directory / tool).chmod(0o755)
    return directory


@pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX shell for the fake tools")
def test_missing_or_wrong_major_pg15_tools_fail_in_ci_and_skip_elsewhere(tmp_path):
    empty = tmp_path / "none"
    wrong = _fake_tools(tmp_path / "pg17", 17)
    right = _fake_tools(tmp_path / "pg15", 15)
    assert require_tools(right, 15, True) == right and require_tools(right, 15, False) == right
    for missing in (empty, wrong):  # absent directory and tools of another major are both "missing"
        with pytest.raises(pytest.fail.Exception, match="no PostgreSQL 15 binaries"):
            require_tools(missing, 15, True)
        with pytest.raises(pytest.skip.Exception) as skipped:
            require_tools(missing, 15, False)
        assert DB_SKIP.search(str(skipped.value)), "the CI skip guard must turn this skip into a failed job"
    (right / "pg_ctl").unlink()  # one tool missing is also missing
    with pytest.raises(pytest.fail.Exception):
        require_tools(right, 15, True)


def test_the_database_job_installs_the_pg15_tools_and_requires_them():
    """The workflow side of the same rule: the PostgreSQL 17 job installs the PG15 binaries and sets the variable that makes
    a missing tool a failure, and the skip guard still covers the skip text."""
    import yaml
    job = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]["integration"]
    runs = [str(s.get("run", "")) for s in job["steps"]]
    assert "sudo bash .github/scripts/pgdg-install.sh 15" in runs and "sudo bash .github/scripts/pgdg-install.sh 17" in runs
    assert job["env"]["HYPERCHAT_REQUIRE_PG15_TOOLS"] == "1"
    assert job["env"]["HYPERCHAT_TEST_PG15_BIN"] == "/usr/lib/postgresql/15/bin"
    assert job["env"]["HYPERCHAT_TEST_PG_BIN"] == "/usr/lib/postgresql/17/bin"


def test_the_grant_list_is_the_one_setup_cluster_uses():
    assert RUNTIME_ROLES in (REPO / "deploy/postgres/setup_cluster.sh").read_text(encoding="utf-8")


@pytest.mark.timeout(900)
@needs_bash
def test_a_real_pg15_set_is_checked_and_restored_with_pg15_tools_and_refused_by_pg17_tools(tmp_path):
    required = os.environ.get("HYPERCHAT_REQUIRE_PG15_TOOLS") == "1"
    pg15 = require_tools(PG15_BIN, 15, required)
    pg17 = require_tools(CURRENT_BIN, 17, required)
    as_root = hasattr(os, "geteuid") and os.geteuid() == 0
    user_args = ["--scratch-user", "nobody"] if as_root else []
    db = "hc_backuptest_pg15"

    # 1. a genuine PG15 source: a private PG15 cluster, the roles, the database, the migrations at head
    with restore_check.scratch_cluster(pg15, "nobody" if as_root else None) as src:
        restore_check._psql_file(pg15, src, "postgres", REPO / "deploy/postgres/roles.sql")
        with psycopg.connect(host=src["host"], port=src["port"], user=src["user"], dbname="postgres", autocommit=True) as admin:
            assert admin.execute("SHOW server_version_num").fetchone()[0].startswith("15")
            admin.execute(f'CREATE DATABASE "{db}" OWNER hyperchat_owner')
            admin.execute(f'REVOKE ALL ON DATABASE "{db}" FROM PUBLIC')
            admin.execute(f'GRANT CONNECT ON DATABASE "{db}" TO {RUNTIME_ROLES}')
        # shortcut: builds the PG15 set at current head; if a migration ever needs PostgreSQL 16+, pin this to the retained
        # sets' revision (0077) instead of dropping the test
        migrate = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=REPO / "database", capture_output=True,
                                 text=True, timeout=600,
                                 env={**os.environ, "HYPERCHAT_MIGRATION_DSN":
                                      f"postgresql+psycopg://hyperchat_migrator@/{db}?host={src['host']}&port={src['port']}"})
        assert migrate.returncode == 0, migrate.stderr[-2000:]

        # 2. the real backup script with the PG15 tools: a PG15-format set (dump, hashes, witness, manifest)
        (tmp_path / "test.witness").write_text("")
        env = env_for(tmp_path, pg15, HYPERCHAT_BACKUP_DB=db, HYPERCHAT_BACKUP_PORT=src["port"], HYPERCHAT_BACKUP_CLUSTER="15/test",
                      HYPERCHAT_BACKUP_HOST=src["host"], HYPERCHAT_BACKUP_OWNER=getpass.getuser(), PGUSER=src["user"])
        done = run_script(env, timeout=300)
        assert done.returncode == 0, done.stderr
    (base,) = sets_in(tmp_path / "backups")  # the source cluster is gone: only the retained files remain, as in real life

    # 3. the PG15 tools check and restore it into a scratch PG15 cluster
    code, out = check("--dir", str(tmp_path / "backups"), "--set", base, "--env", "test", "--pg-bin", str(pg15), "--scratch", *user_args)
    assert code == 0 and out["structurally_valid"] and out["backup_valid"] and out["restore_valid"], out
    assert int(out["source_server_version_num"]) // 10000 == 15
    assert out["target"] == {"mode": "scratch"}
    assert out["invariants"]["alembic_version"] == restore_check.expected_head() and out["invariants"]["alembic_matches_manifest"]
    assert out["kyc_witness"] == "consistent" and out["invariants"]["runtime_role_privilege_leaks"] == []

    # 4. the same major rule from the other side: the PostgreSQL 17 tools refuse a PG15 set
    code, out = check("--dir", str(tmp_path / "backups"), "--set", base, "--env", "test", "--pg-bin", str(pg17), "--scratch", *user_args)
    assert code == 1 and out["backup_valid"] is False and out["restore_valid"] is False
    assert out["error"] == "pg_restore_major_differs_from_the_source"
    assert re.fullmatch(r"15\d{4}", str(out["source_server_version_num"]))
