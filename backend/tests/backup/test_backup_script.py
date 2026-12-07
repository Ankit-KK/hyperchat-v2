"""deploy/backup/hyperchat-pgbackup.sh, run for real with stub PostgreSQL tools in a temporary directory: profiles and
refusals, atomic sets, integrity, overlap, retention and the KYC witness copy. No database, no live path."""

import fcntl
import hashlib
import os
import re
import subprocess
import time
from pathlib import Path

import pytest

from app.backup.sets import SetError, load
from tests.backup.helpers import SCRIPT, env_for, manifest, needs_bash, run_script, sets_in, stub_bin

pytestmark = needs_bash


@pytest.fixture
def box(tmp_path):
    bin_dir = stub_bin(tmp_path)
    (tmp_path / "test.witness").write_text('{"chain": "c1", "generation": 1, "state": "active"}\n')
    return tmp_path, bin_dir


# ── profiles and refusals ───────────────────────────────────────────────────────

def test_the_production_profile_is_unchanged_and_dev_is_separate():
    text = SCRIPT.read_text()
    assert re.search(r"prod\) P_DB=hyperchat; +P_PORT=5432; P_CLUSTER=17/hyperchat; +P_DIR=/var/backups/hyperchat\n", text)
    assert re.search(r"dev\) +P_DB=hyperchat_dev; P_PORT=5433; P_CLUSTER=15/restoretest; P_DIR=/var/backups/hyperchat-dev\n",
                     text)
    assert 'ENV_NAME="${HYPERCHAT_BACKUP_ENV:-prod}"' in text  # the installed unit without settings = production
    assert "KEEP_DAYS=\"${HYPERCHAT_BACKUP_KEEP_DAYS:-14}\"" in text  # 14-day retention, as before


@pytest.mark.parametrize("over,reason", [
    ({"HYPERCHAT_BACKUP_ENV": "staging"}, "must be prod, dev or test"),
    ({"HYPERCHAT_BACKUP_ENV": "prod", "HYPERCHAT_BACKUP_DB": "hyperchat_dev"}, "prod backs up hyperchat"),
    ({"HYPERCHAT_BACKUP_ENV": "prod", "HYPERCHAT_BACKUP_DIR": "/var/backups/hyperchat-dev"}, "prod backs up hyperchat"),
    ({"HYPERCHAT_BACKUP_ENV": "dev", "HYPERCHAT_BACKUP_DB": "hyperchat"}, "dev backs up hyperchat_dev"),
    ({"HYPERCHAT_BACKUP_ENV": "dev", "HYPERCHAT_BACKUP_DIR": "/var/backups/hyperchat"}, "dev backs up hyperchat_dev"),
    ({"HYPERCHAT_BACKUP_ENV": "dev", "HYPERCHAT_BACKUP_CLUSTER": "17/hyperchat"}, "dev backs up hyperchat_dev"),
    ({"HYPERCHAT_BACKUP_ENV": "dev", "HYPERCHAT_BACKUP_WITNESS": "/var/lib/hyperchat-kyc/prod.witness"},
     "dev backs up hyperchat_dev"),
    ({"HYPERCHAT_BACKUP_DB": "hyperchat"}, "test backs up hc_backuptest_"),
    ({"HYPERCHAT_BACKUP_DB": "hc_backuptest_x;rm -rf /"}, "invalid database name"),
    ({"HYPERCHAT_BACKUP_DB": "hc_backuptest_X"}, "invalid database name"),
    ({"HYPERCHAT_BACKUP_DIR": "relative/dir"}, "absolute, normalised"),
    ({"HYPERCHAT_BACKUP_DIR": "/tmp/a/../b"}, "absolute, normalised"),
    ({"HYPERCHAT_BACKUP_DIR": "/"}, "absolute, normalised"),
    ({"HYPERCHAT_BACKUP_DIR": "/var/backups/hyperchat-test"}, "never writes under /var/backups"),
    ({"HYPERCHAT_BACKUP_WITNESS": "/var/lib/hyperchat-kyc/prod.witness"}, "never reads a real witness"),
    ({"HYPERCHAT_BACKUP_KEEP_DAYS": "0"}, "KEEP_DAYS"),
    ({"HYPERCHAT_BACKUP_KEEP_MIN": "0"}, "KEEP_MIN"),
    ({"HYPERCHAT_BACKUP_CLUSTER": "17"}, "invalid cluster"),
    ({"HYPERCHAT_BACKUP_PORT": "54x"}, "invalid port"),
    ({"HYPERCHAT_BACKUP_LOCK_WAIT": "0s"}, "LOCK_WAIT"),
    ({"HYPERCHAT_BACKUP_LOCK_WAIT": "120"}, "LOCK_WAIT"),  # a bare number would mean milliseconds
    ({"HYPERCHAT_BACKUP_LOCK_WAIT": "2min"}, "LOCK_WAIT"),
    ({"HYPERCHAT_BACKUP_LOCK_WAIT": "1s;x"}, "LOCK_WAIT"),
])
def test_invalid_or_crossed_configurations_are_refused_before_anything_runs(box, over, reason):
    tmp, bin_dir = box
    r = run_script(env_for(tmp, bin_dir, **over))
    assert r.returncode == 2 and reason in r.stderr, r.stderr
    assert not (tmp / "backups").exists() or not any((tmp / "backups").iterdir())


def test_the_postgres_tools_run_through_runuser_never_sudo():
    """F-1 X3 (2026-11-28): under the units' NoNewPrivileges=yes, sudo-rs refuses to run; runuser works."""
    code = [line.split("#", 1)[0] for line in SCRIPT.read_text().splitlines()]
    assert not any(re.search(r"\bsudo\b", line) for line in code)
    assert sum('runuser -u "$RUN_AS" -- "$@"' in line for line in code) == 1


@pytest.mark.skipif(os.geteuid() == 0, reason="runs as a non-root user")
def test_running_the_tools_as_another_user_without_root_is_refused_before_anything_runs(box):
    tmp, bin_dir = box
    r = run_script(env_for(tmp, bin_dir, HYPERCHAT_BACKUP_RUN_AS="nobody"))
    assert r.returncode == 2 and "through runuser, which needs root" in r.stderr, r.stderr
    assert not (tmp / "backups").exists() or not any((tmp / "backups").iterdir())


DEV_PROFILE = {"HYPERCHAT_BACKUP_ENV": "dev", "HYPERCHAT_BACKUP_DB": "hyperchat_dev", "HYPERCHAT_BACKUP_PORT": "5433",
               "HYPERCHAT_BACKUP_DIR": "/var/backups/hyperchat-dev",
               "HYPERCHAT_BACKUP_WITNESS": "/var/lib/hyperchat-kyc/dev.witness"}


@pytest.mark.parametrize("cluster", ["15/restoretest", "17/hyperchat_dev"])
def test_dev_accepts_exactly_its_two_clusters_on_its_one_port(box, cluster):
    """Oracle/PG17: DEV's own host is 17/hyperchat_dev on the same port; the guard passes and the next fixed check
    (owner, host, run-as outside test) is what stops this test run, never the environment guard."""
    tmp, bin_dir = box
    r = run_script(env_for(tmp, bin_dir, **DEV_PROFILE, HYPERCHAT_BACKUP_CLUSTER=cluster))
    assert r.returncode == 2 and "dev backs up" not in r.stderr and "fixed outside test" in r.stderr, r.stderr


@pytest.mark.parametrize("cluster,port", [("17/hyperchat", "5433"), ("17/hyperchat", "5432"), ("17/hyperchat_dev", "5432"),
                                          ("15/restoretest", "5432"), ("18/hyperchat_dev", "5433"),
                                          ("15/hyperchat_dev", "5433"), ("17/restoretest", "5433")])
def test_dev_refuses_production_and_any_third_cluster_or_port(box, cluster, port):
    tmp, bin_dir = box
    r = run_script(env_for(tmp, bin_dir, **{**DEV_PROFILE, "HYPERCHAT_BACKUP_PORT": port}, HYPERCHAT_BACKUP_CLUSTER=cluster))
    assert r.returncode == 2 and "dev backs up hyperchat_dev" in r.stderr, r.stderr


def test_without_a_cluster_setting_dev_keeps_the_shared_vps_cluster():
    text = SCRIPT.read_text()  # absent HYPERCHAT_BACKUP_CLUSTER = today's DEV cluster, unchanged
    assert re.search(r"dev\) +P_DB=hyperchat_dev; P_PORT=5433; P_CLUSTER=15/restoretest;", text)
    assert 'CLUSTER="${HYPERCHAT_BACKUP_CLUSTER:-$P_CLUSTER}"' in text


def test_outside_test_the_owner_host_and_run_as_are_fixed(box):
    tmp, bin_dir = box
    r = run_script(env_for(tmp, bin_dir, HYPERCHAT_BACKUP_ENV="prod", HYPERCHAT_BACKUP_DB="hyperchat",
                           HYPERCHAT_BACKUP_PORT="5432", HYPERCHAT_BACKUP_CLUSTER="17/hyperchat",
                           HYPERCHAT_BACKUP_DIR="/var/backups/hyperchat",
                           HYPERCHAT_BACKUP_WITNESS="/var/lib/hyperchat-kyc/prod.witness"))
    assert r.returncode == 2 and "fixed outside test" in r.stderr


def test_pg_dump_gets_a_lock_wait_timeout_fixed_outside_test(box):
    """T27: pg_dump never waits forever for a table lock (120 s outside test; behaviour: test_backup_schemas)."""
    tmp, bin_dir = box
    args = tmp / "dump-args"
    r = run_script(env_for(tmp, bin_dir, STUB_DUMP_ARGS=str(args)))
    assert r.returncode == 0, r.stderr
    assert "--lock-wait-timeout=120s" in args.read_text().splitlines()
    r = run_script(env_for(tmp, bin_dir, HYPERCHAT_BACKUP_ENV="prod", HYPERCHAT_BACKUP_DB="hyperchat",
                           HYPERCHAT_BACKUP_PORT="5432", HYPERCHAT_BACKUP_CLUSTER="17/hyperchat",
                           HYPERCHAT_BACKUP_DIR="/var/backups/hyperchat", HYPERCHAT_BACKUP_OWNER="root",
                           HYPERCHAT_BACKUP_HOST="/var/run/postgresql", HYPERCHAT_BACKUP_RUN_AS="postgres",
                           HYPERCHAT_BACKUP_WITNESS="/var/lib/hyperchat-kyc/prod.witness",
                           HYPERCHAT_BACKUP_LOCK_WAIT="1s"))
    assert r.returncode == 2 and "the lock wait are fixed outside test" in r.stderr, r.stderr


@pytest.mark.parametrize("over,reason", [
    ({"STUB_DUMP_MAJOR": "16"}, "pg_dump is version 16"),          # tools of another major than the cluster
    ({"STUB_MAJOR": "15"}, "pg_dump is version 15"),
    ({"STUB_SERVER_NUM": "150019"}, "server is version 150019"),  # the cluster answering is not the one named
    ({"STUB_CURRENT_DB": "hyperchat"}, "wrong database"),
])
def test_postgresql_versions_and_the_connected_database_must_match_the_cluster(box, over, reason):
    tmp, bin_dir = box
    r = run_script(env_for(tmp, bin_dir, **over))
    assert r.returncode == 2 and reason in r.stderr, r.stderr
    assert sets_in(tmp / "backups") == [] if (tmp / "backups").exists() else True


def test_the_directory_must_be_private_and_never_a_symlink(box):
    tmp, bin_dir = box
    (tmp / "real").mkdir(mode=0o700)
    (tmp / "link").symlink_to(tmp / "real")
    r = run_script(env_for(tmp, bin_dir, HYPERCHAT_BACKUP_DIR=str(tmp / "link")))
    assert r.returncode == 2 and "not a plain directory" in r.stderr
    open_dir = tmp / "open"
    open_dir.mkdir()
    open_dir.chmod(0o755)
    r = run_script(env_for(tmp, bin_dir, HYPERCHAT_BACKUP_DIR=str(open_dir)))
    assert r.returncode == 2 and "mode 700" in r.stderr


# ── a set: atomic, verified, private ────────────────────────────────────────────

def test_a_successful_run_writes_one_verified_private_set_with_the_witness(box):
    tmp, bin_dir = box
    r = run_script(env_for(tmp, bin_dir))
    assert r.returncode == 0, r.stderr
    d = tmp / "backups"
    (base,) = sets_in(d)
    m = manifest(d, base)
    assert (m["environment"], m["database"], m["cluster"], m["server_version_num"]) == ("test", "hc_backuptest_a",
                                                                                          "17/test", 170004)
    assert m["alembic_version"] == "0028" and m["kyc_enforcement"] == {"state": "draft", "generation": 0}
    assert m["dump"]["toc_entries"] == 2 and m["witness_status"] == "copied"
    loaded = load(d, base, expect_env="test")
    assert loaded.witness.read_bytes() == (tmp / "test.witness").read_bytes()
    assert (d / f"{base}.dump.sha256").read_text() == f"{hashlib.sha256(loaded.dump.read_bytes()).hexdigest()}  {base}.dump\n"
    for f in loaded.files:
        assert f.stat().st_mode & 0o077 == 0, f
    assert not list(d.glob(".partial-*")) and oct(d.stat().st_mode)[-3:] == "700"
    assert "good archive body" not in r.stdout and "sha256=" in r.stdout  # names and hashes only


@pytest.mark.parametrize("over,reason", [
    ({"STUB_DUMP_FAIL": "1"}, "pg_dump failed"),
    ({"STUB_DUMP_BODY": "CORRUPT body"}, "cannot read the new archive"),
])
def test_a_failed_or_unreadable_dump_leaves_no_set_behind(box, over, reason):
    tmp, bin_dir = box
    r = run_script(env_for(tmp, bin_dir, **over))
    assert r.returncode == 1 and reason in r.stderr, r.stderr
    d = tmp / "backups"
    assert sets_in(d) == [] and not list(d.glob("*.dump")) and not list(d.glob(".partial-*"))


def test_a_set_altered_after_it_was_written_is_never_trusted(box):
    tmp, bin_dir = box
    assert run_script(env_for(tmp, bin_dir)).returncode == 0
    d = tmp / "backups"
    (base,) = sets_in(d)
    dump = d / f"{base}.dump"
    dump.write_bytes(dump.read_bytes()[:-3])  # truncated
    with pytest.raises(SetError, match="dump_checksum_mismatch"):
        load(d, base)
    (d / f"{base}.manifest.json").unlink()  # a set without its manifest is not complete
    with pytest.raises(SetError, match="incomplete_set"):
        load(d, base)


def test_an_overlapping_run_is_refused_without_touching_anything(box):
    tmp, bin_dir = box
    d = tmp / "backups"
    d.mkdir(mode=0o700)
    with open(d / ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        r = run_script(env_for(tmp, bin_dir))
    assert r.returncode == 75 and "another backup" in r.stderr
    assert sets_in(d) == []


def test_two_concurrent_runs_produce_exactly_one_set(box):
    tmp, bin_dir = box
    env = env_for(tmp, bin_dir, STUB_DUMP_SLEEP="2")
    first = subprocess.Popen(["bash", str(SCRIPT)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    time.sleep(0.7)
    second = run_script(env)
    first.communicate(timeout=30)
    assert (first.returncode, second.returncode) == (0, 75)
    assert len(sets_in(tmp / "backups")) == 1


@pytest.mark.parametrize("kyc", [{"STUB_KYC": "draft 0"}, {"STUB_KYC_TABLE": "f"}])
def test_no_witness_file_without_kyc_history_is_not_applicable(box, kyc):
    tmp, bin_dir = box  # production before its first enforcement change: app.kyc.witness has written nothing yet
    (tmp / "test.witness").unlink()
    r = run_script(env_for(tmp, bin_dir, **kyc))
    assert r.returncode == 0, r.stderr
    assert "witness=not_applicable" in r.stdout and "WARNING" not in r.stderr
    d = tmp / "backups"
    (base,) = sets_in(d)
    m = manifest(d, base)
    assert m["witness_status"] == "not_applicable" and m["witness"] is None and load(d, base).witness is None
    assert "retention verified=1 unverified=0" in r.stdout


@pytest.mark.parametrize("kyc", ["draft 1", "active 0", "closed 4"])
def test_a_missing_witness_with_kyc_history_keeps_the_set_but_fails_visibly(box, kyc):
    tmp, bin_dir = box
    (tmp / "test.witness").unlink()
    r = run_script(env_for(tmp, bin_dir, STUB_KYC=kyc))
    assert r.returncode == 3 and "witness" in r.stderr
    d = tmp / "backups"
    (base,) = sets_in(d)
    assert manifest(d, base)["witness_status"] == "missing" and load(d, base).witness is None


def test_an_unreadable_witness_fails_visibly_even_without_kyc_history(box):
    tmp, bin_dir = box
    (tmp / "test.witness").unlink()
    (tmp / "test.witness").mkdir()  # exists, but is not a plain file
    r = run_script(env_for(tmp, bin_dir))
    assert r.returncode == 3 and "witness" in r.stderr
    (base,) = sets_in(tmp / "backups")
    assert manifest(tmp / "backups", base)["witness_status"] == "missing"


def test_a_witness_symlink_is_never_followed(box):
    tmp, bin_dir = box
    (tmp / "test.witness").unlink()
    (tmp / "elsewhere").write_text("secret\n")
    (tmp / "test.witness").symlink_to(tmp / "elsewhere")
    r = run_script(env_for(tmp, bin_dir))
    assert r.returncode == 3
    assert not list((tmp / "backups").glob("*.witness"))


# ── schemas before the enforcement tables (production 0009, DEV 0019) and the facts' integrity ──────────────────

@pytest.mark.parametrize("alembic", ["0009", "0019"])
def test_a_schema_without_the_enforcement_tables_backs_up_with_empty_facts(box, alembic):
    tmp, bin_dir = box
    r = run_script(env_for(tmp, bin_dir, STUB_ALEMBIC=alembic, STUB_KYC_TABLE="f", STUB_STEPUP_TABLE="f"))
    assert r.returncode == 0, r.stderr
    d = tmp / "backups"
    (base,) = sets_in(d)
    m = manifest(d, base)
    assert m["alembic_version"] == alembic and f"alembic={alembic}" in r.stdout
    assert m["kyc_enforcement"] == {"state": "", "generation": 0} and m["stepup_enforcement"] == ""  # no table, no row
    assert m["witness_status"] == "copied" and load(d, base, expect_env="test")
    assert "retention verified=1 unverified=0" in r.stdout  # the set verifies (no KYC history needs a witness)


def test_the_newest_schema_records_its_enforcement_rows(box):
    tmp, bin_dir = box
    r = run_script(env_for(tmp, bin_dir, STUB_KYC="active 3", STUB_STEPUP="active"))
    assert r.returncode == 0, r.stderr
    d = tmp / "backups"
    (base,) = sets_in(d)
    m = manifest(d, base)
    assert m["kyc_enforcement"] == {"state": "active", "generation": 3} and m["stepup_enforcement"] == "active"
    assert m["witness_status"] == "copied" and "retention verified=1 unverified=0" in r.stdout


def test_enforcement_history_without_its_witness_is_written_but_never_trusted(box):
    tmp, bin_dir = box
    (tmp / "test.witness").unlink()
    r = run_script(env_for(tmp, bin_dir, STUB_KYC="active 3"))
    assert r.returncode == 3 and "witness" in r.stderr  # fails visibly, as before
    d = tmp / "backups"
    (base,) = sets_in(d)
    assert manifest(d, base)["kyc_enforcement"] == {"state": "active", "generation": 3}
    assert "retention verified=0 unverified=1" in r.stdout  # a KYC history without its witness never counts


@pytest.mark.parametrize("over,reason,code", [
    ({"STUB_REGCLASS_FAIL": "1"}, "cannot tell whether public.alembic_version exists", 1),  # a failed query ...
    ({"STUB_KYC_TABLE": "maybe"}, "cannot tell whether public.kyc_enforcement exists", 1),  # ... or an odd answer
    ({"STUB_KYC_FAIL": "1"}, "cannot read public.kyc_enforcement", 1),                      # permission denied
    ({"STUB_KYC": ""}, "public.kyc_enforcement must hold exactly one row", 1),               # table, no row
    ({"STUB_KYC": "draft 0\\nactive 2"}, "public.kyc_enforcement must hold exactly one row", 1),
    ({"STUB_STEPUP": ""}, "public.stepup_enforcement must hold exactly one row", 1),
    ({"STUB_KYC": "draft"}, "unexpected database facts", 2),                                 # no generation
    ({"STUB_KYC": "Active 2"}, "unexpected database facts", 2),
    ({"STUB_KYC": "active -1"}, "unexpected database facts", 2),
])
def test_an_unreadable_or_ambiguous_fact_is_never_recorded_as_absent(box, over, reason, code):
    tmp, bin_dir = box
    r = run_script(env_for(tmp, bin_dir, **over))
    assert r.returncode == code and reason in r.stderr, (r.returncode, r.stderr)
    d = tmp / "backups"
    assert sets_in(d) == [] and not list(d.glob("*.dump")) and not list(d.glob(".partial-*"))


# ── retention ───────────────────────────────────────────────────────────────────

def test_retention_keeps_the_newest_sets_and_touches_nothing_else(box):
    tmp, bin_dir = box
    d = tmp / "backups"
    d.mkdir(mode=0o700)
    for i in range(1, 6):
        _valid_set(d, "hc_backuptest_a", f"2026010{i}T020000Z", 40)
    _valid_set(d, "hc_backuptest_other", "20260101T020000Z", 40)        # another database: never touched
    (d / "hc_backuptest_a_20251201T020000Z.dump").write_text("old layout")  # before manifests
    (d / "notes.txt").write_text("keep")
    (d / "hc_backuptest_a_20251101T020000Z.manifest.json").symlink_to(tmp / "test.witness")  # a symlink: never followed
    stale = d / ".partial-20250101T000000Z-abc"
    stale.mkdir()
    os.utime(stale, (time.time() - 3 * 86400,) * 2)
    for p in d.iterdir():
        if p.name.startswith("hc_backuptest_a_2025") and not p.is_symlink():
            os.utime(p, (time.time() - 60 * 86400,) * 2)
    r = run_script(env_for(tmp, bin_dir, HYPERCHAT_BACKUP_KEEP_MIN=3))
    assert r.returncode == 0, r.stderr
    left = [s for s in sets_in(d) if s.startswith("hc_backuptest_a_")]
    assert len(left) == 3 + 1  # the new set, the two newest old ones, and the untouchable symlinked name
    assert "hc_backuptest_a_20260105T020000Z" in left and "hc_backuptest_a_20260104T020000Z" in left
    assert "hc_backuptest_a_20260101T020000Z" not in left
    assert (d / "hc_backuptest_other_20260101T020000Z.dump").exists() and (d / "notes.txt").exists()
    assert not (d / "hc_backuptest_a_20251201T020000Z.dump").exists()  # old layout, superseded
    assert (tmp / "test.witness").exists() and (d / "hc_backuptest_a_20251101T020000Z.manifest.json").is_symlink()
    assert not stale.exists()


def _valid_set(d: Path, db: str, stamp: str, days: int, *, kyc_generation: int = 0, witness: bool = True) -> str:
    """A set exactly as the script writes it (hashes and manifest consistent), aged `days`."""
    import json
    base = f"{db}_{stamp}"
    dump = b"PGDMP old valid archive " + stamp.encode()
    (d / f"{base}.dump").write_bytes(dump)
    sha = hashlib.sha256(dump).hexdigest()
    (d / f"{base}.dump.sha256").write_text(f"{sha}  {base}.dump\n")
    w = None
    if witness:
        (d / f"{base}.witness").write_text('{"chain": "c", "generation": 1, "state": "active"}\n')
        w = {"file": f"{base}.witness", "sha256": hashlib.sha256((d / f"{base}.witness").read_bytes()).hexdigest(),
             "bytes": 50}
    (d / f"{base}.manifest.json").write_text(json.dumps({
        "format": 1, "environment": "test", "database": db, "cluster": "17/test", "server_version_num": 170004,
        "created_at": stamp, "alembic_version": "0028", "kyc_enforcement": {"state": "active" if kyc_generation else
                                                                           "draft", "generation": kyc_generation},
        "stepup_enforcement": "draft", "dump": {"file": f"{base}.dump", "sha256": sha, "bytes": len(dump),
                                                "toc_entries": 2},
        "witness_status": "copied" if witness else "missing", "witness": w}))
    t = time.time() - days * 86400
    for p in d.glob(f"{base}*"):
        os.utime(p, (t, t))
    return base


def test_retention_counts_only_verified_sets_toward_the_minimum(box):
    """Review of PR #79 (reproduced first): manifests whose sets are broken must not count, or they would let the
    only recoverable older set be pruned."""
    tmp, bin_dir = box
    d = tmp / "backups"
    d.mkdir(mode=0o700)
    good = _valid_set(d, "hc_backuptest_a", "20260101T020000Z", 40)
    missing = _valid_set(d, "hc_backuptest_a", "20260102T020000Z", 30)
    (d / f"{missing}.dump").unlink()
    corrupt = _valid_set(d, "hc_backuptest_a", "20260103T020000Z", 30)
    (d / f"{corrupt}.dump").write_bytes(b"PGDMP changed")
    unreadable = _valid_set(d, "hc_backuptest_a", "20260104T020000Z", 30)
    (d / f"{unreadable}.manifest.json").write_text("{not json")
    r = run_script(env_for(tmp, bin_dir, HYPERCHAT_BACKUP_KEEP_MIN=3))
    assert (d / f"{good}.dump").exists() and (d / f"{good}.manifest.json").exists(), r.stdout + r.stderr
    # the broken sets are kept (never pruned automatically), reported, and the unit fails visibly
    assert r.returncode == 4 and all(b in r.stderr for b in (missing, corrupt, unreadable))
    assert (d / f"{corrupt}.manifest.json").exists() and (d / f"{unreadable}.manifest.json").exists()
    assert "verified=2 unverified=3 pruned_sets=0" in r.stdout


@pytest.mark.parametrize("damage", ["checksum_file", "witness_required_but_missing", "witness_changed",
                                    "dump_is_a_symlink", "manifest_of_another_database"])
def test_every_kind_of_broken_set_is_never_counted(box, damage):
    tmp, bin_dir = box
    d = tmp / "backups"
    d.mkdir(mode=0o700)
    oldest = _valid_set(d, "hc_backuptest_a", "20260101T020000Z", 40)
    for day in (2, 3):
        _valid_set(d, "hc_backuptest_a", f"2026010{day}T020000Z", 30)
    broken = _valid_set(d, "hc_backuptest_a", "20260104T020000Z", 20, kyc_generation=3,
                        witness=damage != "witness_required_but_missing")
    if damage == "checksum_file":
        (d / f"{broken}.dump.sha256").write_text("0" * 64 + f"  {broken}.dump\n")
    elif damage == "witness_changed":
        (d / f"{broken}.witness").write_text('{"chain": "x", "generation": 9, "state": "active"}\n')
    elif damage == "dump_is_a_symlink":
        real = d / f"{broken}.dump"
        (tmp / "outside.dump").write_bytes(real.read_bytes())
        real.unlink()
        real.symlink_to(tmp / "outside.dump")
    elif damage == "manifest_of_another_database":
        import json
        m = json.loads((d / f"{broken}.manifest.json").read_text())
        (d / f"{broken}.manifest.json").write_text(json.dumps({**m, "database": "hc_backuptest_other"}))
    # new + 3 valid = 4 verified with KEEP_MIN 4: the oldest must stay, because the broken set does not count
    r = run_script(env_for(tmp, bin_dir, HYPERCHAT_BACKUP_KEEP_MIN=4))
    assert r.returncode == 4 and broken in r.stderr
    assert (d / f"{oldest}.manifest.json").exists() and (d / f"{oldest}.dump").exists()
    assert (tmp / "outside.dump").exists() if damage == "dump_is_a_symlink" else True


def test_a_witness_is_not_required_for_an_untouched_kyc_history(box):
    tmp, bin_dir = box
    d = tmp / "backups"
    d.mkdir(mode=0o700)
    _valid_set(d, "hc_backuptest_a", "20260101T020000Z", 40, witness=False)  # draft / generation 0: recoverable
    r = run_script(env_for(tmp, bin_dir, HYPERCHAT_BACKUP_KEEP_MIN=2))
    assert r.returncode == 0 and "verified=2 unverified=0" in r.stdout


def test_an_interrupted_prune_never_counts_and_its_leftovers_are_cleaned_safely(box):
    tmp, bin_dir = box
    d = tmp / "backups"
    d.mkdir(mode=0o700)
    half = _valid_set(d, "hc_backuptest_a", "20260101T020000Z", 60)
    (d / f"{half}.manifest.json").unlink()  # a prune stopped after removing the manifest (it goes first)
    for day in (2, 3):
        _valid_set(d, "hc_backuptest_a", f"2026010{day}T020000Z", 30)
    r = run_script(env_for(tmp, bin_dir, HYPERCHAT_BACKUP_KEEP_MIN=3))
    assert r.returncode == 0, r.stderr
    assert not list(d.glob(f"{half}*"))  # its leftovers went, once 3 verified sets exist
    for day in (2, 3):
        assert (d / f"hc_backuptest_a_2026010{day}T020000Z.manifest.json").exists()


def test_leftovers_stay_while_too_few_sets_verify(box):
    tmp, bin_dir = box
    d = tmp / "backups"
    d.mkdir(mode=0o700)
    half = _valid_set(d, "hc_backuptest_a", "20260101T020000Z", 60)
    (d / f"{half}.manifest.json").unlink()
    r = run_script(env_for(tmp, bin_dir, HYPERCHAT_BACKUP_KEEP_MIN=3))
    assert r.returncode == 0 and (d / f"{half}.dump").exists() and (d / f"{half}.witness").exists()


def test_when_verification_itself_fails_nothing_is_pruned(box):
    tmp, bin_dir = box
    d = tmp / "backups"
    d.mkdir(mode=0o700)
    for day in range(1, 6):
        _valid_set(d, "hc_backuptest_a", f"2026010{day}T020000Z", 40)
    broken = tmp / "broken-python"
    broken.mkdir()
    (broken / "python3").write_text("#!/bin/sh\nexit 1\n")
    (broken / "python3").chmod(0o755)
    env = env_for(tmp, bin_dir, HYPERCHAT_BACKUP_KEEP_MIN=1)
    env["PATH"] = f"{broken}:{env['PATH']}"
    r = run_script(env)
    assert r.returncode == 4 and len(sets_in(d)) == 6  # verification impossible: everything kept, reported


def test_retention_never_removes_the_last_sets_however_old(box):
    tmp, bin_dir = box
    d = tmp / "backups"
    d.mkdir(mode=0o700)
    for i in range(1, 3):
        _valid_set(d, "hc_backuptest_a", f"2026010{i}T020000Z", 400)
    r = run_script(env_for(tmp, bin_dir, HYPERCHAT_BACKUP_KEEP_MIN=3, HYPERCHAT_BACKUP_KEEP_DAYS=1))
    assert r.returncode == 0 and len(sets_in(d)) == 3
