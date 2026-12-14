"""Phase 2B: the environment of a reference run (what the evidence was produced on), as JSON.

    python database/phase2b/environment.py --admin "<superuser conninfo>" --pg-bin <dir> --out environment.json

Records: the repository commit and the migrations tree, SHA-256 of every bootstrap / derivation input, the server's
own version and settings, the installed package version, the OS image (os-release, kernel, GitHub runner image
variables when present), and the Python tool versions. No secret is read: no environment variable outside the
listed names is recorded.
"""
import argparse
import hashlib
import importlib.metadata
import json
import os
import pathlib
import platform
import shutil
import subprocess
import sys

import psycopg

ROOT = pathlib.Path(__file__).resolve().parents[2]
HASHED = ("deploy/postgres/roles.sql", "deploy/postgres/setup_cluster.sh", "database/migrations/env.py",
          "database/alembic.ini", "database/phase2b/reference_run.sh", "database/phase2b/derive_i10.py",
          "database/phase2b/capture_i10.py", "database/phase2b/compare_i10.py",
          "database/phase2b/derived/i10-derivation-pg17.json", ".github/scripts/pgdg-install.sh",
          ".github/scripts/setup-test-db.sh", "backend/app/payments/verify.py")
ENV_NAMES = ("ImageOS", "ImageVersion", "RUNNER_OS", "RUNNER_ARCH", "RUNNER_ENVIRONMENT", "GITHUB_SHA", "GITHUB_REF",
             "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_REPOSITORY", "GITHUB_WORKFLOW", "GITHUB_JOB",
             "PHASE2B_PG_VERSION", "PHASE2B_PG_DEB", "PHASE2B_VENUE")


def run(*cmd) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=True, cwd=ROOT).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        return f"<unavailable: {exc}>"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--admin", required=True)
    ap.add_argument("--pg-bin", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    with psycopg.connect(a.admin) as c:
        server = {k: c.execute(q).fetchone()[0] for k, q in {
            "version": "SELECT version()", "server_version": "SHOW server_version",
            "server_version_num": "SHOW server_version_num", "data_checksums": "SHOW data_checksums",
            "server_encoding": "SHOW server_encoding", "lc_collate": "SELECT datcollate FROM pg_database "
            "WHERE datname = 'template1'", "lc_ctype": "SELECT datctype FROM pg_database WHERE datname = 'template1'",
            "listen_addresses": "SHOW listen_addresses", "port": "SHOW port"}.items()}
    pg_bin = pathlib.Path(a.pg_bin)
    env = {
        "commit": run("git", "rev-parse", "HEAD"),
        "migrations_tree": run("git", "rev-parse", "HEAD:database/migrations"),
        "worktree_clean": run("git", "status", "--porcelain") == "",
        "sha256": {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in HASHED},
        "server": server,
        "binaries": {"postgres": run(str(pg_bin / "postgres"), "--version"),
                     "pg_config": run(str(pg_bin / "pg_config"), "--version") if (pg_bin / "pg_config").exists()
                     else run("pg_config", "--version"),
                     "package": run("dpkg-query", "-W", "-f=${Package} ${Version}\n", "postgresql-17",
                                    "postgresql-client-17", "libpq5") if shutil.which("dpkg-query") else None},
        "os": {"os_release": pathlib.Path("/etc/os-release").read_text() if pathlib.Path("/etc/os-release").exists()
               else None, "kernel": platform.platform(), "machine": platform.machine()},
        "ci": {k: os.environ.get(k) for k in ENV_NAMES},
        "python": {"version": sys.version, **{d: importlib.metadata.version(d) for d in
                                              ("psycopg", "alembic", "SQLAlchemy", "pytest")}},
    }
    pathlib.Path(a.out).write_text(json.dumps(env, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"commit": env["commit"], "server": server["version"], "image": env["ci"]["ImageVersion"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
