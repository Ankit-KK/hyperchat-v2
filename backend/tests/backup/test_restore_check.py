"""app.backup.restore_check: refusals and verification failures without a database (stub tools), and full restores of a
real backup set into disposable targets (a scratch cluster and a declared-disposable test server) when PostgreSQL
binaries of the test server's major version are available. Nothing touches a live database or socket."""

import getpass
import json
import os
import re
import secrets
import shutil
import subprocess
from pathlib import Path

import psycopg
import pytest

from app.backup import restore_check
from app.backup.sets import BackupSet, load
from tests.backup.helpers import NO_BASH, REPO, env_for, needs_bash, run_script, sets_in, stub_bin
from tests.integration import PG_HOST, requires_db, target


def check(*argv: str) -> tuple[int, dict]:
    import contextlib
    import io
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = restore_check.main(list(argv))
    return code, json.loads(out.getvalue())


@pytest.fixture
def stub_set(tmp_path):
    if NO_BASH:
        pytest.skip("needs bash and flock (Linux)")
    bin_dir = stub_bin(tmp_path)
    (tmp_path / "test.witness").write_text("")
    assert run_script(env_for(tmp_path, bin_dir)).returncode == 0
    (base,) = sets_in(tmp_path / "backups")
    return tmp_path, bin_dir, base


# ── refusals and backup validity (no database) ──────────────────────────────────

@pytest.mark.parametrize("dsn,reason", [
    ("host=/var/run/postgresql port=5432 user=postgres", "refused_live_socket_directory"),
    ("host=/run/postgresql/ port=5433", "refused_live_socket_directory"),
    ("port=5432", "refused_live_socket_directory"),  # no host = the default live socket
    ("host=127.0.0.1 port=55432 dbname=hyperchat", "refused_live_database"),
    ("host=127.0.0.1 port=55432 dbname=hyperchat_dev", "refused_live_database"),
])
def test_live_targets_are_refused(dsn, reason):
    with pytest.raises(restore_check.CheckError, match=reason):
        restore_check.server_target(dsn)


def test_server_mode_must_be_declared_disposable(stub_set):
    tmp, bin_dir, base = stub_set
    code, out = check("--dir", str(tmp / "backups"), "--set", base, "--pg-bin", str(bin_dir), "--server",
                      "host=127.0.0.1 port=1")
    assert code == 1 and out["backup_valid"] and out["error"] == "server_mode_needs_--disposable-server"


def test_scratch_mode_without_the_roles_file_stops_before_creating_a_cluster(stub_set, monkeypatch):
    """A server release holds only backend/ and database/, so the default --roles-sql does not exist there: the check
    names it instead of failing inside a half-built scratch cluster."""
    tmp, bin_dir, base = stub_set
    monkeypatch.setattr(restore_check, "scratch_cluster", lambda *a: pytest.fail("a scratch cluster was created"))
    code, out = check("--dir", str(tmp / "backups"), "--set", base, "--pg-bin", str(bin_dir), "--scratch",
                      "--roles-sql", str(tmp / "no-such-roles.sql"))
    assert code == 1 and out["backup_valid"] and out["restore_valid"] is False
    assert out["error"] == "roles_sql_not_found" and out["structurally_valid"] is False


def test_scratch_mode_as_root_needs_an_unprivileged_user(monkeypatch, tmp_path):
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    with pytest.raises(restore_check.CheckError, match="scratch-user"):
        with restore_check.scratch_cluster(tmp_path, None):
            pass
    with pytest.raises(restore_check.CheckError, match="scratch-user"):
        with restore_check.scratch_cluster(tmp_path, "root"):
            pass


@pytest.mark.parametrize("damage,reason", [
    ("truncate", "dump_checksum_mismatch"),
    ("corrupt_but_rehashed", "archive_unreadable"),
    ("wrong_toc", "archive_toc_differs_from_manifest"),
    ("wrong_env", "wrong_environment"),
    ("traversal", "bad_set_name"),
])
def test_an_untrustworthy_set_is_never_restored(stub_set, damage, reason):
    tmp, bin_dir, base = stub_set
    d = tmp / "backups"
    argv = ["--dir", str(d), "--set", base, "--pg-bin", str(bin_dir), "--server", "host=127.0.0.1 port=1",
            "--disposable-server", "--env", "test"]
    manifest_path = d / f"{base}.manifest.json"
    m = json.loads(manifest_path.read_text())
    if damage == "truncate":
        (d / f"{base}.dump").write_bytes((d / f"{base}.dump").read_bytes()[:-4])
    elif damage == "corrupt_but_rehashed":  # someone replaced the archive AND its hashes: the archive itself is checked
        body = b"PGDMP CORRUPT"
        (d / f"{base}.dump").write_bytes(body)
        import hashlib
        sha = hashlib.sha256(body).hexdigest()
        m["dump"]["sha256"] = sha
        (d / f"{base}.dump.sha256").write_text(f"{sha}  {base}.dump\n")
        manifest_path.write_text(json.dumps(m))
    elif damage == "wrong_toc":
        m["dump"]["toc_entries"] = 99
        manifest_path.write_text(json.dumps(m))
    elif damage == "wrong_env":
        argv[argv.index("test")] = "prod"
    elif damage == "traversal":
        argv[argv.index(base)] = "../../etc/hc_backuptest_a_20260101T000000Z"
    code, out = check(*argv)
    assert code == 1 and out["backup_valid"] is False and out["restore_valid"] is False
    assert out["error"] == reason


def test_restore_tools_must_be_the_source_major(stub_set, monkeypatch):
    tmp, bin_dir, base = stub_set
    monkeypatch.setenv("STUB_MAJOR", "16")  # the set came from a 17 server
    code, out = check("--dir", str(tmp / "backups"), "--set", base, "--pg-bin", str(bin_dir), "--server",
                      "host=127.0.0.1 port=1", "--disposable-server")
    assert code == 1 and out["error"] == "pg_restore_major_differs_from_the_source"


def test_the_expected_head_is_this_checkouts_newest_migration():
    newest = sorted(p.name[:4] for p in (REPO / "database/migrations/versions").glob("[0-9]*_*.py"))[-1]
    assert restore_check.expected_head() == newest


def test_the_runtime_roles_are_every_login_role_of_roles_sql_but_the_migrator():
    """T26: a role added to deploy/postgres/roles.sql is checked by restore_check too (it lacked three roles)."""
    sql = (REPO / "deploy/postgres/roles.sql").read_text(encoding="utf-8")
    declared = set(re.findall(r"\('(hyperchat_[a-z_]+)',\s*(?:true|false)\)", sql))  # 0077: an underscore in a name
    assert len(declared) == 17  # 0065: rates; 0067: ledger (NOLOGIN); 0077: invoice_scan; 0087: ledger_poster;
    # 0099 (A5): hyperchat_settle; 0114 (Q-87): hyperchat_history (NOLOGIN)
    assert set(restore_check.RUNTIME_ROLES) == declared - {"hyperchat_owner", "hyperchat_migrator"}


def test_the_protected_objects_reach_0059_with_their_from_revisions():
    """T26 (the file is regenerated and compared in test_the_protected_objects_file_matches_a_clean_migration)."""
    spec = restore_check.protected_objects()
    assert spec["through"] == restore_check.PROTECTED_THROUGH >= "0059"
    t, f = spec["tables"], spec["functions"]
    assert t["streamer_donator_totals"]["UPDATE"] == {"roles": [], "from": "0031"}  # FU-3: older sets wrote them
    assert t["donations"]["DELETE"] == {"roles": [], "from": "0059"}  # 0059: no runtime role deletes a donation
    assert t["donations"]["UPDATE"]["roles"] == ["hyperchat_app", "hyperchat_worker"]
    assert t["moderation_actions"]["UPDATE"] == {"roles": [], "from": "0054"}
    assert t["payment_webhook_secrets"]["SELECT"]["roles"] == [] and t["kyc_provider_accounts"]["SELECT"]["roles"] == []
    assert f["public.stepup_enforcement_draft(text,text)"]["roles"] == []
    dedicated = {"hyperchat_payrecovery": "public.payment_recover_captured(", "hyperchat_paymonitor":
                 "public.payment_monitor_alert(", "hyperchat_alertdelivery": "public.system_alert_claim("}
    for role, prefix in dedicated.items():  # each dedicated role is allowed its own function and nothing else
        allowed = sorted(sig for sig, e in f.items() if role in e["roles"] and not e.get("public"))  # not via PUBLIC
        assert allowed and all(sig.split("(")[0] in {"public.payment_recover_captured", "public.payment_monitor_alert",
                                                        "public.payment_monitor_heartbeat", "public.system_alert_claim",
                                                        "public.system_alert_delivered",
                                                        # 0107 (ALERT-1): summaries of non-critical alerts
                                                        "public.system_alert_claim_batch",
                                                        "public.system_alert_batch_delivered",
                                                        "public.system_alert_channel_wait",
                                                        # 0084 (W4 B): the paymonitor's payout gate and reversal monitor
                                                        "public.payment_payout_gate", "public.payment_reversal_monitor",
                                                        "public.payment_reversal_monitor_failed",
                                                        # 0088 (W8): the Stripe monitor, reconciler and recovery
                                                        "public.payment_monitor_expiry_alerts",
                                                        "public.payment_reconciler_record",
                                                        "public.payment_stripe_coverage",
                                                        # 0157 (Q92-G4): the same for Razorpay
                                                        "public.payment_razorpay_coverage",
                                                        "public.payment_razorpay_reconciler_record",
                                                        "public.payment_owner_reversal_record",  # Q92-G5
                                                        "public.provider_cases_unread",  # 9159 (read)
                                                        "public.payment_recover_captured_stripe"} for sig in allowed), allowed
        assert any(sig.startswith(prefix) for sig in allowed)


@requires_db
def test_the_invariants_notice_a_disabled_guard_or_a_leaked_privilege(env):
    """Run against the migrated test database inside a transaction that is rolled back: nothing persists."""
    from tests.integration import fixture_db
    with fixture_db() as conn:
        version = conn.execute("SELECT version_num FROM public.alembic_version").fetchone()[0]
        kyc_generation = conn.execute("SELECT generation FROM public.kyc_enforcement").fetchone()[0]
        bset = BackupSet(Path("/nonexistent"), "hc_backuptest_x_20260101T000000Z",
                         {"alembic_version": version, "kyc_enforcement": {"generation": kyc_generation}})
        conn.execute("BEGIN")
        try:
            assert restore_check.invariants(conn, bset, version)["ok"] is True
            conn.execute("ALTER TABLE public.streamers DISABLE TRIGGER aac_stepup_guard_streamers")
            broken = restore_check.invariants(conn, bset, version)
            assert broken["ok"] is False and broken["guard_triggers_disabled"] == 1
            conn.execute("ALTER TABLE public.streamers ENABLE TRIGGER aac_stepup_guard_streamers")
            conn.execute("GRANT EXECUTE ON FUNCTION public.stepup_enforcement_draft(text, text) TO hyperchat_app")
            leaked = restore_check.invariants(conn, bset, version)
            assert leaked["ok"] is False
            assert "hyperchat_app EXECUTE public.stepup_enforcement_draft(text,text)" in leaked["runtime_role_privilege_leaks"]
            conn.execute("REVOKE EXECUTE ON FUNCTION public.stepup_enforcement_draft(text, text) FROM hyperchat_app")
            conn.execute("GRANT UPDATE ON public.kyc_enforcement TO hyperchat_worker")
            assert "hyperchat_worker UPDATE kyc_enforcement" in \
                restore_check.invariants(conn, bset, version)["runtime_role_privilege_leaks"]
            assert restore_check.invariants(conn, bset, "9999")["ok"] is False  # another head
            conn.execute("REVOKE UPDATE ON public.kyc_enforcement FROM hyperchat_worker")
            conn.execute("GRANT UPDATE ON public.streamer_donator_totals TO hyperchat_app")
            assert "hyperchat_app UPDATE streamer_donator_totals" in \
                restore_check.invariants(conn, bset, version)["runtime_role_privilege_leaks"]
            conn.execute("UPDATE public.alembic_version SET version_num = '0029'")  # a pre-0031 set: legitimate
            assert "hyperchat_app UPDATE streamer_donator_totals" not in \
                restore_check.invariants(conn, bset, None)["runtime_role_privilege_leaks"]
        finally:
            conn.execute("ROLLBACK")


@requires_db
def test_the_invariants_check_every_runtime_role_per_object_privilege_and_revision(env, monkeypatch):
    """T26: the three roles restore_check used to skip, a privilege allowed to one role but not another, the 0059
    DELETE rule that an 0058 set legitimately predates, and a runtime role missing from the target (rolled back)."""
    from tests.integration import fixture_db
    with fixture_db() as conn:
        version = conn.execute("SELECT version_num FROM public.alembic_version").fetchone()[0]
        assert version >= "0059"
        kyc_generation = conn.execute("SELECT generation FROM public.kyc_enforcement").fetchone()[0]
        bset = BackupSet(Path("/nonexistent"), "hc_backuptest_x_20260101T000000Z",
                         {"alembic_version": version, "kyc_enforcement": {"generation": kyc_generation}})
        leaks = lambda: restore_check.invariants(conn, bset, None)["runtime_role_privilege_leaks"]  # noqa: E731
        conn.execute("BEGIN")
        try:
            clean = restore_check.invariants(conn, bset, version)
            assert clean["ok"] is True and clean["runtime_roles_missing"] == []
            assert clean["runtime_roles_present"] == sorted(restore_check.RUNTIME_ROLES)
            planted = {
                "GRANT UPDATE ON public.donations TO hyperchat_payrecovery": "hyperchat_payrecovery UPDATE donations",
                "GRANT EXECUTE ON FUNCTION public.payment_recover_captured(text, jsonb, text, text, text) "
                "TO hyperchat_paymonitor":
                    "hyperchat_paymonitor EXECUTE public.payment_recover_captured(text,jsonb,text,text,text)",
                "GRANT SELECT ON public.payment_webhook_secrets TO hyperchat_alertdelivery":
                    "hyperchat_alertdelivery SELECT payment_webhook_secrets",
                "GRANT EXECUTE ON FUNCTION public.system_alert_claim(integer, double precision) TO hyperchat_app":
                    "hyperchat_app EXECUTE public.system_alert_claim(integer,double precision)",  # allowed to another role
            }
            for grant, leak in planted.items():
                conn.execute("SAVEPOINT s")
                conn.execute(grant)
                assert leaks() == [leak], grant
                conn.execute("ROLLBACK TO SAVEPOINT s")
            conn.execute("GRANT DELETE ON public.donations TO hyperchat_worker")
            assert leaks() == ["hyperchat_worker DELETE donations"]
            conn.execute("UPDATE public.alembic_version SET version_num = '0058'")  # before 0059: a legitimate grant
            assert leaks() == []
            conn.execute("UPDATE public.alembic_version SET version_num = %s", (version,))
            conn.execute("REVOKE DELETE ON public.donations FROM hyperchat_worker")
            assert restore_check.invariants(conn, bset, version)["ok"] is True
            # A runtime role the target does not have (roles are cluster-wide: name one that does not exist).
            monkeypatch.setattr(restore_check, "RUNTIME_ROLES", (*restore_check.RUNTIME_ROLES, "hyperchat_nosuchrole"))
            gone = restore_check.invariants(conn, bset, version)
            assert gone["ok"] is False and gone["runtime_roles_missing"] == ["hyperchat_nosuchrole"]
        finally:
            conn.execute("ROLLBACK")


# One Python + Alembic process per revision, about 2.8 s each in CI (287-291 s at 0101-0108), grows with every
# migration: 900 s leaves room for about 320 revisions. Only this test; the 300 s default stays for all others.
@pytest.mark.timeout(900)
@requires_db
@pytest.mark.timeout(900)  # migrates a disposable database one revision at a time: ~5 minutes on a loaded runner
def test_the_protected_objects_file_matches_a_clean_migration_through_0059(env):
    """T26: regenerate from a disposable database migrated step by step to PROTECTED_THROUGH (an explicit revision, not
    the head, so a later migration never changes this test) and require the committed file to be exactly that."""
    from tests.backup.protected_objects_gen import generate, render
    name, port = target()
    server = f"host={PG_HOST} port={port} user={os.environ.get('PGUSER', 'postgres')}"
    assert render(generate(server)) == restore_check.PROTECTED_OBJECTS.read_text(encoding="utf-8")


# ── real restores (disposable targets only) ─────────────────────────────────────

def _server_major() -> int:
    name, port = target()
    with psycopg.connect(host=PG_HOST, port=port, dbname=name, user=os.environ.get("PGUSER", "postgres")) as c:
        return int(c.execute("SHOW server_version_num").fetchone()[0]) // 10000


def _pg_bin(major: int) -> Path | None:
    for candidate in (os.environ.get("HYPERCHAT_TEST_PG_BIN"), f"/usr/lib/postgresql/{major}/bin"):
        if candidate and Path(candidate, "pg_dump").is_file() and Path(candidate, "initdb").is_file():
            out = subprocess.run([str(Path(candidate, "pg_dump")), "--version"], capture_output=True, text=True).stdout
            if restore_check._major(out) == major:
                return Path(candidate)
    return None


@pytest.fixture
def real_set(env, tmp_path):
    """A backup set of a disposable copy of the migrated test database, made by the real backup script."""
    if NO_BASH:
        pytest.skip("needs bash and flock (Linux)")
    major = _server_major()
    pg_bin = _pg_bin(major)
    if pg_bin is None:
        pytest.skip(f"no PostgreSQL {major} binaries matching the test server")
    name, port = target()
    user = os.environ.get("PGUSER", "postgres")
    db = f"hc_backuptest_{secrets.token_hex(4)}"
    conn = dict(host=PG_HOST, port=port, user=user)
    archive = tmp_path / "source.dump"
    subprocess.run([str(pg_bin / "pg_dump"), "-h", PG_HOST, "-p", str(port), "-U", user, "-Fc", "-f", str(archive),
                    name], check=True, capture_output=True)
    with psycopg.connect(dbname="postgres", autocommit=True, **conn) as admin:
        admin.execute(f'CREATE DATABASE "{db}" OWNER hyperchat_owner')
    try:
        subprocess.run([str(pg_bin / "pg_restore"), "--exit-on-error", "-h", PG_HOST, "-p", str(port), "-U", user,
                        "-d", db, str(archive)], check=True, capture_output=True)
        (tmp_path / "test.witness").write_text("")  # a fresh witness: nothing enforced yet
        env_vars = env_for(tmp_path, pg_bin, HYPERCHAT_BACKUP_DB=db, HYPERCHAT_BACKUP_PORT=port,
                           HYPERCHAT_BACKUP_CLUSTER=f"{major}/test", HYPERCHAT_BACKUP_HOST=PG_HOST,
                           HYPERCHAT_BACKUP_OWNER=getpass.getuser(), PGUSER=user)
        r = run_script(env_vars, timeout=300)
        assert r.returncode == 0, r.stderr
        (base,) = sets_in(tmp_path / "backups")
        yield tmp_path, pg_bin, base, f"host={PG_HOST} port={port} user={user}"
    finally:
        with psycopg.connect(dbname="postgres", autocommit=True, **conn) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
            leftovers = admin.execute("SELECT count(*) FROM pg_database WHERE datname LIKE 'hc_restorecheck_%'").fetchone()
        assert leftovers == (0,)  # every disposable restore target was dropped


@requires_db
@needs_bash
def test_a_real_set_restores_at_the_head_with_its_security_invariants(real_set, tmp_path):
    tmp, pg_bin, base, dsn = real_set
    out_file = tmp / "result.json"
    code, out = check("--dir", str(tmp / "backups"), "--set", base, "--env", "test", "--pg-bin", str(pg_bin),
                      "--server", dsn, "--disposable-server", "--output", str(out_file))
    assert code == 0 and out["structurally_valid"] and out["backup_valid"] and out["restore_valid"], out
    assert out["kyc_witness"] == "consistent" and "ok" not in out
    assert out["live_operation_approved"] is False  # never approved by this tool
    assert out["live_operation_blockers"] == ["sessions_revoke_required", "obs_links_revoke_required",
                                              "authority_reapply_required", "stepup_state_unconfirmed",
                                              "transcription_restart_required", "external_reconciliation_required",
                                              "owner_approval_required"]
    inv = out["invariants"]
    assert inv["alembic_version"] == restore_check.expected_head() and inv["alembic_matches_manifest"]
    assert inv["objects_not_owned_by_hyperchat_owner"] == 0 and inv["public_table_privileges"] == 0
    assert inv["guard_triggers_enabled"] > 0 and inv["guard_triggers_disabled"] == 0
    assert inv["runtime_role_privilege_leaks"] == [] and inv["stepup_enforcement"] == "draft"
    assert inv["stepup_matches_manifest"]
    assert out["witness"] == {"checked": True, "verdict": "consistent", "problem": None, "database_generation": 0,
                              "witness_generation": 0, "meaning": "consistent: new donations allowed"}
    assert json.loads(out_file.read_text())["structurally_valid"] is True


@requires_db
@needs_bash
def test_a_newer_witness_marks_the_restored_database_as_blocked_without_hiding_validity(real_set):
    tmp, pg_bin, base, dsn = real_set
    newer = tmp / "newest.witness"
    newer.write_text('{"at": "t", "chain": "c4", "generation": 4, "state": "active"}\n')
    before = newer.read_bytes()
    code, out = check("--dir", str(tmp / "backups"), "--set", base, "--pg-bin", str(pg_bin), "--server", dsn,
                      "--disposable-server", "--witness", str(newer))
    assert code == 3 and out["structurally_valid"] and out["restore_valid"]  # the backup itself is fine ...
    assert out["kyc_witness"] == "inconsistent" and out["witness"]["problem"] == "restore_suspected"  # ... blocked
    assert out["live_operation_approved"] is False and "kyc_witness_inconsistent" in out["live_operation_blockers"]
    assert "never automatic" in out["witness"]["meaning"]
    assert newer.read_bytes() == before  # never acknowledged, re-anchored or replaced


@requires_db
@needs_bash
def test_without_a_witness_only_an_untouched_kyc_history_passes(real_set):
    tmp, pg_bin, base, dsn = real_set
    code, out = check("--dir", str(tmp / "backups"), "--set", base, "--pg-bin", str(pg_bin), "--server", dsn,
                      "--disposable-server", "--witness", str(tmp / "absent.witness"))
    assert code == 0 and out["kyc_witness"] == "consistent", out  # draft, generation 0: nothing to protect yet
    assert out["live_operation_approved"] is False


class _RestoredDb:
    """A restored database with KYC history (active, generation 2), for witness_status without PostgreSQL."""

    def execute(self, sql, *_):
        row = (False,) if "to_regclass" in sql else ("active", 2, "c2")
        return type("Row", (), {"fetchone": lambda self: row})()


def test_the_verdict_names_a_missing_witness_for_a_database_with_kyc_history(tmp_path):
    assert restore_check.witness_status(_RestoredDb(), None)["verdict"] == "missing"
    assert restore_check.witness_status(_RestoredDb(), tmp_path / "gone.witness")["verdict"] == "missing"
    same = tmp_path / "same.witness"
    same.write_text('{"at": "t", "chain": "c2", "generation": 2, "state": "active"}\n')
    assert restore_check.witness_status(_RestoredDb(), same)["verdict"] == "consistent"


@requires_db
@needs_bash
def test_a_restore_at_another_head_or_on_another_major_is_not_valid(real_set):
    tmp, pg_bin, base, dsn = real_set
    code, out = check("--dir", str(tmp / "backups"), "--set", base, "--pg-bin", str(pg_bin), "--server", dsn,
                      "--disposable-server", "--expect-head", "9999")
    assert code == 1 and out["backup_valid"] and not out["restore_valid"]
    assert out["invariants"]["alembic_matches_expected_head"] is False
    m = tmp / "backups" / f"{base}.manifest.json"
    data = json.loads(m.read_text())
    data["server_version_num"] = 140019  # claims a 14 source (the test servers are 15 and 17, never 14)
    m.write_text(json.dumps(data))
    code, out = check("--dir", str(tmp / "backups"), "--set", base, "--pg-bin", str(pg_bin), "--server", dsn,
                      "--disposable-server")
    assert code == 1 and out["error"] == "pg_restore_major_differs_from_the_source"


@requires_db
@needs_bash
def test_a_scratch_cluster_restores_and_is_removed(real_set):
    tmp, pg_bin, base, _ = real_set
    if not shutil.which("runuser") and os.geteuid() == 0:
        pytest.skip("needs runuser as root")
    before = {p.name for p in Path(os.environ.get("TMPDIR", "/tmp")).glob("hc-restorecheck-*")}
    argv = ["--dir", str(tmp / "backups"), "--set", base, "--pg-bin", str(pg_bin), "--scratch"]
    if os.geteuid() == 0:
        argv += ["--scratch-user", "nobody"]
    code, out = check(*argv)
    assert code == 0 and out["structurally_valid"] and out["target"] == {"mode": "scratch"}, out
    assert {p.name for p in Path(os.environ.get("TMPDIR", "/tmp")).glob("hc-restorecheck-*")} == before
    assert load(tmp / "backups", base)  # the set itself is untouched


def test_restore_runbooks_end_every_session_instead_of_relying_on_the_secret():
    # Security audit run-4: sessions are found by the hash of their token, so a new HYPERCHAT_AUTH_SECRET ends none;
    # every whole-database restore must revoke the restored sessions before the services start.
    text = (Path(__file__).resolve().parents[3] / "docs" / "backup-recovery.md").read_text(encoding="utf-8")
    assert "(all sessions end)" not in text
    # corruption, VPS. The step ends both kinds of session, so no runbook ends public.sessions by hand.
    assert text.count("-B -m app.backup.sessions --dsn ") == 2 and "UPDATE public.sessions" not in text
    assert "the sessions step" in text  # the failed-migration restore points to it


API_UNITS = "hyperchat[-prod]-api.socket hyperchat[-prod]-api.service"
ASSERTION = "AssertPathExists=/nonexistent/database-restore"
TOOL = "bash <checkout>/deploy/tools/restore-services.sh <dev|prod>"
STARTS = re.compile(r"systemctl (?:start|restart|enable)[^`]*-(?:api|worker|cleanup|stepup)")


def runbooks() -> tuple[str, str, str, str]:
    """docs/backup-recovery.md whole, and its corruption, fallback and server-loss parts."""
    text = (REPO / "docs/backup-recovery.md").read_text(encoding="utf-8")
    corruption, rest = text.split("### Database corruption", 1)[1].split("### Stopping and starting without the script", 1)
    fallback, rest = rest.split("### VPS failure", 1)
    return text, corruption, fallback, rest.split("### Lost storage credentials", 1)[0]


def test_the_restore_runbooks_keep_the_api_and_its_socket_down_until_the_sessions_and_links_are_ended():
    """The API is socket-activated: both of its units stay down until the sessions and OBS links steps have exited 0."""
    for unit in API_UNITS.split():
        for name in ("hyperchat-api", "hyperchat-prod-api"):
            unit_file = REPO / "deploy/systemd" / unit.replace("hyperchat[-prod]-api", name)
            assert "[Install]" in unit_file.read_text(encoding="utf-8")  # both start at boot
    text, corruption, _, vps = runbooks()
    order = (f"{TOOL} stop", f"{TOOL} check && <command>", "**Close the old database", f"{TOOL} restore <directory>/<set>",
             "**Do not switch to it yet:**", "-m app.backup.sessions --dsn", "-m app.backup.obs_links --dsn",
             "-m app.backup.links --dsn", "**Switch to the restored database", "all three steps have exited 0",
             "6. **Start the services", "the emailed links step have exited 0", f"{TOOL} start <that oid>", "HYPERCHAT_MEDIA_CLEANUP_HOLD=true")
    at = [corruption.index(step) for step in order]
    assert at == sorted(at) and corruption.count(f"{TOOL} stop") == corruption.count(f"{TOOL} start") == \
        corruption.count(f"{TOOL} restore") == 1
    assert "Only exit 0 with the last line `LOCKED`" in corruption and "Only exit 0 with `STARTED` counts" in corruption
    # no step names another way to start a unit: the script does it, or prints what is left
    assert not STARTS.search(corruption) and "systemctl mask hyperchat" not in text
    by_hand = corruption[corruption.index("**Two more checks, by hand:**"):corruption.index("2. **Choose a set")]
    assert "/etc/hyperchat*/*.env" in by_hand and "pg_stat_activity" in by_hand
    for needed in ("stops and disables every unit that opens the database", "by a timer or at boot",
                   "It does not hold a unit that is still running", "If `stop` was interrupted, run it again",
                   "a second stop never changes it", "Never take a lock off by hand", "asks for the old database, which is closed"):
        assert needed in corruption, needed
    start = corruption[at[-3]:]
    said = ("this oid is the right one by its own record", "every unit it may start names it", "that the three steps still", "verifier first", "then the API", "its database answers", "that oid and to no other",
            "does it enable", "not on the list of the first stop", "locks and stops everything again", "run `stop`, then `start`",
            "the worker, then cleanup", "`COMPLETE`")
    assert [start.index(x) for x in said] == sorted(start.index(x) for x in said)
    at = [vps.index(step) for step in ("not started before step 9", "**Leave out these commands",
                                       "**Enable, then stop and lock at once,**", "**Proof for a new server:**",
                                       "-m app.backup.sessions --dsn", "-m app.backup.obs_links --dsn", "-m app.backup.links --dsn",
                                       "the emailed links step have exited 0", f"{TOOL} start")]
    assert at == sorted(at)
    # as above; only the list of commands to leave out may name them, and one command that enables, starts nothing (no
    # --now) and stops, locks and disables at once: so the units that may start again are written down
    enable = f"`systemctl enable {API_UNITS} {API_UNITS.replace('-api', '-stepup')} hyperchat[-prod]-worker.service "
    enable = vps[vps.index(enable):vps.index("`", vps.index(enable) + 1) + 1]
    assert enable.endswith(f" && {TOOL} stop`") and "--now" not in enable and at[2] < vps.index(enable) < at[3]
    assert not STARTS.search(vps[:at[1]] + vps[at[2]:].replace(enable, ""))
    # the commands to leave out are the ones deploy/README.md has, and none that starts these units is forgotten
    left_out, readme = vps[at[1]:at[2]], (REPO / "deploy/README.md").read_text(encoding="utf-8")
    named = re.findall(r"`(systemctl (?:enable --now|restart) [^`]+)`", left_out)
    assert len(named) == 6 and all(command in readme for command in named)
    install = readme.split("Production rollback (no step is automatic)", 1)[0] + \
        readme.split("## Production worker", 1)[1].split("### Release switches", 1)[0]
    for command in re.findall(r"systemctl (?:enable --now|start|restart) [^`;&]*", install):
        if re.search(r"hyperchat(?:-prod)?-(?:api|worker|cleanup)", command):
            assert command.strip() in named, command
    assert "without** `--since`" in vps[at[3]:at[4]] and "the time written down" not in vps  # it was never stopped
    failed = text.split("### Failed migration", 1)[1].split("###", 1)[0]
    assert "the API and its socket down and locked as in" in failed
    assert "switched to only after all three steps have exited 0" in failed
    assert "without a database name" in vps and "with the command of" in vps
    restore = vps.split("5. **Restore [APPROVAL]:**", 1)[1].split("6. **Witness:**", 1)[0]
    assert "as above" not in restore and "no old database" in restore  # step 3's later switch does not apply there
    assert "systemctl stop hyperchat[-prod]-api" not in text  # the service alone: its socket starts it again


def test_every_kind_of_link_the_backend_makes_is_ended_by_a_restore_step():
    """A page that a new link opens fails this until its table is in app.backup.links, or the restore ends it elsewhere.
    The table itself is checked in the migrated database (tests/backup/test_restore_links.py)."""
    from app.backup.links import LINKS
    pages = {"reset-password": {"password_reset_tokens", "agency_password_reset_tokens"}, "invite": {"user_invites"},
             "accept-invite": {"agency_owner_invites"}, "apply": {"agency_invitations"},
             "confirm-application": {"signup_confirm_tokens"}, "verify-email": {"user_email_tokens"},
             "obs/player": set(), "api/v1/obs/audio/next": set()}  # app.backup.obs_links
    made = {page for f in (REPO / "backend/app").rglob("*.py")
            for page in re.findall(r"\}/([a-z0-9/-]+)[?#][a-z_]*(?:token|invite|link|code|key|sig)[a-z_]*=\{", f.read_text(encoding="utf-8"))}
    assert made == set(pages) and set().union(*pages.values()) == set(LINKS)


def test_the_check_stands_in_front_of_every_restore_command():
    text, corruption, _, vps = runbooks()
    made = (r"bash <checkout>/deploy/postgres/setup_cluster\.sh", r"pg_restore -")  # only `restore`, which checks first, makes one
    changing = (r"sudo -u postgres \S*python -B -m app\.backup\.(?:sessions|obs_links|links) ", r"sudo -u postgres psql [^`]*RENAME TO")
    found = 0
    for runbook in (corruption, vps):
        for command in re.findall(r"`([^`\n]+)`", runbook):
            assert not any(re.search(c, command) for c in made), command
            if any(re.search(c, command) for c in changing):
                assert command.startswith(f"{TOOL} check && "), command
                found += 1
    assert found == 7  # three steps and the switch; the three steps again after a server loss
    assert (REPO / "deploy/tools/restore-services.sh").is_file()


def test_the_fallback_names_a_command_for_each_of_the_scripts():
    """What its commands do is tried on a stand-in host in tests/test_deploy_restore_services.py."""
    _, _, fallback, _ = runbooks()
    assert "Never restore or start by hand" in fallback and fallback.index("**First try to bring the script:**") < fallback.index("```bash")
    for script, by_hand in (("stop`", "`stop_all; check`"), ("check && <command>`", "`check && <command>`")):
        assert f"| `restore-services.sh <dev\\|prod> {script} | {by_hand} |" in fallback, script
    assert not re.search(r"systemctl (?:start|restart|enable)|--now|^(?:start|restore)\(\)", fallback, re.M)


def test_the_restore_runbooks_prove_which_database_the_sessions_step_used():
    """The oid says which database a step worked on: a rename never changes it, and the last check opens what the API
    will open."""
    text = (REPO / "docs/backup-recovery.md").read_text(encoding="utf-8")
    corruption, vps = text.split("### Database corruption", 1)[1].split("### VPS failure", 1)
    vps = vps.split("### Lost storage credentials", 1)[0]
    assert corruption.index("SELECT oid, datname FROM pg_database") < corruption.index("-m app.backup.sessions --dsn")
    assert "write down its oid as there" in vps
    for runbook in (corruption, vps):
        step = runbook.split("-m app.backup.sessions --dsn", 1)[1].split("**OBS links [APPROVAL]:**", 1)[0]
        for needed in ("must show the oid written down for the restored database", "`HYPERCHAT_DB_NAME`",
                       "`HYPERCHAT_DB_PORT`", "on the database the API will open", "show the same oid",
                       "`--set-before-0063` only if"):
            assert needed in step, needed
        links = runbook.split("**OBS links [APPROVAL]:**", 1)[1].split("**Authority [APPROVAL]:**", 1)[0]
        assert '`"database"` must show the same oid as the sessions step' in links and "refuses as the sessions step" in links
        for needed in ("nothing was changed", "is closed or does not belong to the environment", "from 0063 on"):
            assert needed in step, needed
    start = corruption.split("6. **Start the services [APPROVAL]**", 1)[1]
    assert "with the name and port in `api.env`" in start and "shows the restored database's oid" in start
    damaged = corruption.split("**That is not harmless either:**", 1)[1].split("4. **Witness:**", 1)[0]
    for needed in ("Razorpay's and Stripe's own records", "Didit's", "`unknown_order`", "keep the old database"):
        assert needed in damaged, needed


def test_the_runbook_closes_the_other_databases_and_switches_by_renaming():
    from app.backup.databases import LISTING
    text = (REPO / "docs/backup-recovery.md").read_text(encoding="utf-8")
    which = text.split("### Which databases belong to the environment", 1)[1].split("### Database corruption", 1)[0]
    assert f"```sql\n{LISTING};\n```" in which  # the operator's query is the one the steps use
    for needed in ("Stop and ask the\n  owner", "FROM PUBLIC", "`hyperchat_migrator` included", "no option to leave"):
        assert needed in which, needed
    corruption = text.split("### Database corruption", 1)[1].split("### VPS failure", 1)[0]
    close = "ALTER DATABASE \"<old database>\" CONNECTION LIMIT 0"
    order = (f"{TOOL} stop", "SELECT oid, datname, datconnlimit", close, "usename LIKE 'hyperchat%'",
             "**Two more checks, by hand:**", f"{TOOL} restore <directory>/<set>", "-m app.backup.sessions --dsn",
             "-m app.backup.obs_links --dsn", "RENAME TO \"<old database>_before_restore\"",
             "\"<restored database>\" RENAME TO \"<old database>\"", "**Back again:**", "6. **Start the services")
    at = [corruption.index(step) for step in order]
    assert at == sorted(at) and corruption.count(close) == 1
    assert "put the limit that was written down back" in corruption and "set `HYPERCHAT_DB_NAME`" not in text
    backup = (REPO / "deploy/backup/hyperchat-pgbackup.sh").read_text(encoding="utf-8")
    assert '"$DB" == hyperchat &&' in backup and '"$DB" == hyperchat_dev &&' in backup  # why a rename, no other name


def test_authority_blockers_name_the_reapply_step_and_an_unconfirmed_or_behind_stepup_state():
    # Security audit run-4 NV4-2 (owner decision 2026-11-28): a restore re-applies or rotates authority changes made
    # after the set, and the restored step-up state is confirmed against the newest record.
    assert restore_check.authority_blockers(None, None) == ["authority_reapply_required"]  # before 0025
    assert restore_check.authority_blockers("draft", None) == ["authority_reapply_required", "stepup_state_unconfirmed"]
    assert restore_check.authority_blockers("draft", "active") == ["authority_reapply_required",
                                                                   "stepup_enforcement_behind"]
    assert restore_check.authority_blockers("active", "active") == ["authority_reapply_required"]
    assert restore_check.authority_blockers("draft", "draft") == ["authority_reapply_required"]


def test_a_restored_set_with_auto_activation_on_is_blocked_until_the_operator_turns_it_off():
    # Security audit run-5 (4.1): the 0042 switch may have been turned off after the set; a restore turns it back on.
    assert restore_check.authority_blockers("draft", "draft", True) == ["authority_reapply_required",
                                                                       "auto_activation_on_after_restore"]
    assert restore_check.authority_blockers("draft", "draft", False) == ["authority_reapply_required"]
    assert restore_check.authority_blockers("draft", "draft", None) == ["authority_reapply_required"]  # before 0042


def test_the_reapply_table_covers_every_authority_class_a_restore_undoes():
    # Security audit run-5 (4.1): D11 email recoveries, every user's role/deactivation/link change and the
    # auto-activation switch each need a row, and the off-server record (authority_changed alerts) is named.
    doc = (REPO / "docs/backup-recovery.md").read_text(encoding="utf-8")
    table = doc.split("### After every whole-database restore", 1)[1].split("**Step-up state.**", 1)[0]
    for needle in ("D11 email recoveries", "for **any** user", "`streamer_id`", "auto-activation switch",
                   "auto_activation_on_after_restore", "`authority_changed`", "email_recovered"):
        assert needle in table, needle


def test_every_restore_runbook_runs_the_mandatory_authority_step():
    text = (Path(__file__).resolve().parents[3] / "docs" / "backup-recovery.md").read_text(encoding="utf-8")
    assert "### After every whole-database restore: re-apply authority changes (mandatory)" in text
    assert text.count("**Authority [APPROVAL]:** the mandatory re-apply step") == 2  # corruption, VPS
    assert "the sessions step, the authority step and reconciliation" in text  # the failed-migration restore
    for row in ("OBS-token revocations", "Partner-key revocations", "Invite revocations", "Creator suspensions",
                "Didit account revocations", "Step-up enforcement state",
                "Role, deactivation and linked-account (`streamer_id`) changes, for **any** user, not only admins",
                "D11 email recoveries (the old address and the old Google identities are back)",
                "The auto-activation switch (migration 0042)"):
        assert f"| {row} |" in text, row


def test_the_sign_in_columns_are_migration_0118s():
    import importlib.util
    (path,) = (restore_check.REPO / "database/migrations/versions").glob("0118_*.py")
    module = importlib.util.module_from_spec(spec := importlib.util.spec_from_file_location("_m0118", path))
    spec.loader.exec_module(module)
    assert restore_check.SIGN_IN_TABLES == module.TABLES and restore_check.SIGN_IN_FROM == module.revision
    ours = {f"{role} {table} {column} {privilege}" for (role, privilege, table), columns
            in restore_check.SIGN_IN_COLUMNS.items() for column in columns.split()}
    assert ours == {e for e in module.expected() if " * " not in e}


@requires_db
def test_the_invariants_notice_one_sign_in_column_granted_back_or_lost(env):
    """0118: the protected-objects file holds table privileges; a single column would be invisible in it."""
    from tests.integration import fixture_db
    with fixture_db() as conn:
        version = conn.execute("SELECT version_num FROM public.alembic_version").fetchone()[0]
        kyc_generation = conn.execute("SELECT generation FROM public.kyc_enforcement").fetchone()[0]
        bset = BackupSet(Path("/nonexistent"), "hc_backuptest_x_20260101T000000Z",
                         {"alembic_version": version, "kyc_enforcement": {"generation": kyc_generation}})
        conn.execute("BEGIN")
        try:
            assert restore_check.invariants(conn, bset, version)["runtime_role_privilege_leaks"] == []
            for grant, leak in (
                    ("GRANT SELECT (password_hash) ON public.users TO hyperchat_app",
                     "hyperchat_app SELECT users.password_hash"),
                    ("GRANT UPDATE (password_hash) ON public.users TO hyperchat_worker",
                     "hyperchat_worker UPDATE users.password_hash"),
                    ("GRANT SELECT (token_hash) ON public.user_invites TO hyperchat_readonly",
                     "hyperchat_readonly SELECT user_invites.token_hash"),
                    ("REVOKE SELECT (created_at) ON public.sessions FROM hyperchat_app",
                     "missing: hyperchat_app SELECT sessions.created_at")):
                conn.execute("SAVEPOINT s")
                conn.execute(grant)
                broken = restore_check.invariants(conn, bset, version)
                assert broken["ok"] is False and broken["runtime_role_privilege_leaks"] == [leak]
                conn.execute("ROLLBACK TO SAVEPOINT s")
            conn.execute("GRANT SELECT (password_hash) ON public.users TO hyperchat_app")
            conn.execute("UPDATE public.alembic_version SET version_num = '0117'")  # a set from before 0118
            assert restore_check.invariants(conn, bset, None)["runtime_role_privilege_leaks"] == []
        finally:
            conn.execute("ROLLBACK")


@requires_db
def test_the_invariants_notice_an_audit_record_right_granted_back_or_lost(env):
    """0135: each of these column rights, granted back or lost, is reported."""
    from tests.integration import fixture_db
    with fixture_db() as conn:
        version = conn.execute("SELECT version_num FROM public.alembic_version").fetchone()[0]
        roles = set(restore_check.RUNTIME_ROLES)
        leaks = lambda at=version: restore_check.record_column_leaks(conn, at, roles)  # noqa: E731
        assert leaks() == []
        for change, leak in (
                ("GRANT INSERT (created_at) ON public.application_events TO hyperchat_auth",
                 "hyperchat_auth INSERT application_events.created_at"),
                ("GRANT INSERT (reason) ON public.creator_status_events TO hyperchat_app",
                 "hyperchat_app INSERT creator_status_events.reason"),
                ("GRANT UPDATE (new_name) ON public.streamer_name_changes TO hyperchat_worker",
                 "hyperchat_worker UPDATE streamer_name_changes.new_name"),
                ("GRANT UPDATE (id) ON public.users TO hyperchat_auth", "hyperchat_auth UPDATE users.id"),
                ("REVOKE INSERT (note) ON public.application_events FROM hyperchat_app",
                 "missing: hyperchat_app INSERT application_events.note")):
            with conn.transaction(force_rollback=True):
                conn.execute(change)
                assert leaks() == [leak]
                assert leaks("0121") == []  # a set from before 0135


def test_the_record_columns_are_migration_0135s():
    import importlib.util
    (path,) = (restore_check.REPO / "database/migrations/versions").glob("0135_*.py")
    module = importlib.util.module_from_spec(spec := importlib.util.spec_from_file_location("_m0135", path))
    spec.loader.exec_module(module)
    app = {(r, t): c.replace(",", "") for r, t, c in (
        ("hyperchat_app", "application_events", module.EVENT_COLUMNS),
        ("hyperchat_auth", "application_events", module.EVENT_COLUMNS),
        ("hyperchat_app", "streamer_name_changes", module.RENAME_COLUMNS))}
    assert restore_check.RECORD_COLUMNS == app and restore_check.RECORD_FROM == module.revision


def test_the_protected_objects_reach_the_newest_migration():
    """The rule for every migration PR: set PROTECTED_THROUGH to the new revision and regenerate the file
    (python -m tests.backup.protected_objects_gen "<dsn>"); restore_check otherwise fails on every set at that head."""
    assert restore_check.PROTECTED_THROUGH == restore_check.expected_head()
    assert restore_check.protected_objects()["through"] == restore_check.PROTECTED_THROUGH


@requires_db
def test_an_object_the_file_does_not_know_or_a_newer_set_fails_never_passes_silently(env):
    """Asked in review: an object added after PROTECTED_THROUGH (a new definer, a new table) is never ignored."""
    from tests.integration import fixture_db
    with fixture_db() as conn:
        version = conn.execute("SELECT version_num FROM public.alembic_version").fetchone()[0]
        kyc_generation = conn.execute("SELECT generation FROM public.kyc_enforcement").fetchone()[0]
        bset = BackupSet(Path("/nonexistent"), "hc_backuptest_x_20260101T000000Z",
                         {"alembic_version": version, "kyc_enforcement": {"generation": kyc_generation}})
        conn.execute("BEGIN")
        try:
            clean = restore_check.invariants(conn, bset, version)
            assert clean["ok"] is True and clean["unknown_objects"] == [] and clean["protected_objects_cover_the_set"]
            conn.execute("CREATE FUNCTION public.hc_restorecheck_new() RETURNS int LANGUAGE sql AS 'SELECT 1'")
            conn.execute("CREATE TABLE public.hc_restorecheck_new (id int)")
            unknown = restore_check.invariants(conn, bset, version)
            assert unknown["ok"] is False
            assert unknown["unknown_objects"] == ["function public.hc_restorecheck_new()", "table hc_restorecheck_new"]
            conn.execute("DROP FUNCTION public.hc_restorecheck_new()")
            conn.execute("DROP TABLE public.hc_restorecheck_new")
            conn.execute("UPDATE public.alembic_version SET version_num = '9998'")  # a set newer than the file
            newer = restore_check.invariants(conn, BackupSet(Path("/nonexistent"), "hc_backuptest_x_20260101T000000Z",
                                                             {"alembic_version": "9998", "kyc_enforcement":
                                                              {"generation": kyc_generation}}), None)
            assert newer["ok"] is False and newer["protected_objects_cover_the_set"] is False
        finally:
            conn.execute("ROLLBACK")


@pytest.fixture
def secret_set(env, request):
    """real_set, taken after the database's webhook secret was provisioned (as on DEV and production)."""
    from tests.integration import provision_webhook_secret
    provision_webhook_secret()
    return request.getfixturevalue("real_set")


RUNTIME_29 = ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
              "hyperchat_readonly", "hyperchat_payrecovery", "hyperchat_paymonitor", "hyperchat_alertdelivery", "public")


@requires_db
@needs_bash
def test_29_a_restored_set_keeps_the_webhook_secret_owner_only_and_still_verifies_webhooks(secret_set):
    """Register test 29: a backup set restored into a scratch database still holds the webhook secret rows, owned by
    the owner and readable by no runtime role or readonly; the database signer still verifies a webhook signed with
    that secret (and refuses another). check_isolation's database half is restore_check's invariants, asserted in
    test_a_real_set_restores_at_the_head_with_its_security_invariants."""
    from tests.integration import TEST_WEBHOOK_SECRET
    from tests.payments.fakes import sign
    tmp, pg_bin, base, _ = secret_set
    bset = load(tmp / "backups", base)
    name, port = target()
    user = os.environ.get("PGUSER", "postgres")
    db = f"hc_restore29_{secrets.token_hex(4)}"
    with psycopg.connect(host=PG_HOST, port=port, user=user, dbname="postgres", autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{db}" OWNER hyperchat_owner')
        admin.execute(f'GRANT CONNECT ON DATABASE "{db}" TO hyperchat_app')
    try:
        subprocess.run([str(pg_bin / "pg_restore"), "--exit-on-error", "-h", PG_HOST, "-p", str(port), "-U", user,
                        "-d", db, str(bset.dump)], check=True, capture_output=True)
        with psycopg.connect(host=PG_HOST, port=port, user=user, dbname=db, autocommit=True) as c:
            assert c.execute("SELECT count(*) FROM public.payment_webhook_secrets WHERE account = 'primary' "
                             "AND slot = 'current' AND secret = %s", (TEST_WEBHOOK_SECRET,)).fetchone() == (1,)
            for table in ("payment_webhook_secrets", "stripe_webhook_secrets"):
                assert c.execute("SELECT relowner::regrole::text FROM pg_class WHERE oid = %s::regclass",
                                 (f"public.{table}",)).fetchone() == ("hyperchat_owner",), table
                held = [(r, p) for r in RUNTIME_29 for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
                        if c.execute("SELECT has_table_privilege(%s, %s, %s)", (r, f"public.{table}", p)).fetchone()[0]]
                assert held == [], (table, held)
        body = b'{"event":"payment.captured","payload":{}}'
        with psycopg.connect(host=PG_HOST, port=port, user="hyperchat_app", dbname=db, autocommit=True) as app:
            signer = "SELECT public.razorpay_webhook_signer(%s, %s)"
            assert app.execute(signer, (body, sign(TEST_WEBHOOK_SECRET, body))).fetchone()[0] == ["primary"]
            assert app.execute(signer, (body, sign("another-secret", body))).fetchone()[0] == []
    finally:
        with psycopg.connect(host=PG_HOST, port=port, user=user, dbname="postgres", autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
