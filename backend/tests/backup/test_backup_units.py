"""deploy/backup units and templates: each environment backs up its own database with its own tools and directory,
off-site copies are separate, disabled until configured, hardened, and never read the API's environment file."""

import ast
import hashlib
import re

import pytest

from tests.backup.helpers import REPO

BACKUP = REPO / "deploy/backup"


DROPIN_DIR = "hyperchat-dev-pgbackup.service.d"


def unit(name: str) -> dict[str, str]:
    out, section = {}, None
    for line in (BACKUP / name).read_text().splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line
        elif "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            out[f"{section}{key}"] = value
    return out


def test_each_environment_has_its_own_backup_unit_and_time():
    prod, dev = unit("hyperchat-pgbackup.service"), unit("hyperchat-dev-pgbackup.service")
    assert prod["[Service]Environment"] == "HYPERCHAT_BACKUP_ENV=prod"
    assert dev["[Service]Environment"] == "HYPERCHAT_BACKUP_ENV=dev"
    assert prod["[Unit]Requires"] == "postgresql@17-hyperchat.service"
    assert "[Unit]Requires" not in dev and "[Unit]After" not in dev  # in the cluster drop-in (below)
    assert dev["[Unit]AssertPathExistsGlob"] == f"/etc/systemd/system/{DROPIN_DIR}/cluster-*.conf"
    assert prod["[Service]ExecStart"] == dev["[Service]ExecStart"] == "/usr/local/sbin/hyperchat-pgbackup"
    times = {unit(t)["[Timer]OnCalendar"] for t in ("hyperchat-pgbackup.timer", "hyperchat-dev-pgbackup.timer")}
    assert times == {"*-*-* 02:30:00 UTC", "*-*-* 02:00:00 UTC"}  # production's time unchanged; no overlap


@pytest.mark.parametrize("name,directory,other", [
    ("hyperchat-pgbackup.service", "/var/backups/hyperchat", "/var/backups/hyperchat-dev"),
    ("hyperchat-dev-pgbackup.service", "/var/backups/hyperchat-dev", "/var/backups/hyperchat")])
def test_backup_units_are_sandboxed_to_their_own_directory(name, directory, other):
    u = unit(name)  # audit S7: root, but the file system is read-only except this environment's backup directory
    for key, value in {"NoNewPrivileges": "yes", "ProtectSystem": "strict", "PrivateTmp": "yes", "ProtectHome": "yes",
                       "ReadWritePaths": directory, "UMask": "0077"}.items():
        assert u[f"[Service]{key}"] == value, key
    directives = [line for line in (BACKUP / name).read_text().splitlines() if not line.startswith("#")]
    assert sum(line.startswith("ReadWritePaths=") for line in directives) == 1
    assert not any(other in line.split() or line.endswith("=" + other) for line in directives)


@pytest.mark.parametrize("name,env,release", [
    ("hyperchat-offsite.service", "prod", "/opt/hyperchat-backup-tools/current/"),
    ("hyperchat-dev-offsite.service", "dev", "/opt/hyperchat/current/")])
def test_offsite_units_are_per_environment_disabled_until_configured_and_hardened(name, env, release):
    u = unit(name)
    assert u["[Unit]ConditionPathExists"] == f"/etc/hyperchat-backup/offsite-{env}.env"
    exec_start = u["[Service]ExecStart"]
    assert exec_start.startswith(release) and f"--config /etc/hyperchat-backup/offsite-{env}.env --latest" in exec_start
    directives = "\n".join(line for line in (BACKUP / name).read_text().splitlines() if not line.startswith("#"))
    assert "api.env" not in directives  # never the API's credentials
    other = "/opt/hyperchat/" if env == "prod" else "/opt/hyperchat-prod/current/"
    assert other not in directives
    if env == "prod":  # the standalone tools tree: never a production (or DEV) release, never with bytecode writes
        assert "/opt/hyperchat-prod/" not in directives and " -B -m app.backup.offsite " in exec_start
        assert u["[Service]WorkingDirectory"] == "/opt/hyperchat-backup-tools/current"
    for key, value in {"NoNewPrivileges": "yes", "ProtectSystem": "strict", "ProtectHome": "yes", "PrivateTmp": "yes",
                       "CapabilityBoundingSet": "", "AmbientCapabilities": "", "UMask": "0077"}.items():
        assert u[f"[Service]{key}"] == value, key
    assert "EnvironmentFile" not in "".join(u)


def test_offsite_timers_run_after_their_backups():
    # repo placeholders; each server sets its approved time with a schedule.conf drop-in (docs/backup-recovery.md)
    assert unit("hyperchat-offsite.timer")["[Timer]OnCalendar"] == "*-*-* 03:30:00 UTC"
    assert unit("hyperchat-dev-offsite.timer")["[Timer]OnCalendar"] == "*-*-* 03:00:00 UTC"


def test_backup_files_hold_no_credentials_or_endpoints():
    for path in (p for p in BACKUP.rglob("*") if p.is_file()):
        text = path.read_text()
        assert not re.search(r"(?m)^HYPERCHAT_OFFSITE_(ACCESS_KEY_ID|SECRET_ACCESS_KEY|ENDPOINT|BUCKET)=\S", text), path
        assert "r2.cloudflarestorage.com/" not in text and "AKIA" not in text, path


# ── DEV's cluster drop-ins (Oracle / PostgreSQL 17 relocation) ───────────────────────────────────────────────────────

def test_dev_backup_cluster_dependency_lives_in_exactly_one_of_two_drop_ins():
    drop_ins = sorted(p.name for p in (BACKUP / DROPIN_DIR).glob("cluster-*"))
    assert drop_ins == ["cluster-15-restoretest.conf", "cluster-17-hyperchat_dev.conf"]
    old = unit(f"{DROPIN_DIR}/cluster-15-restoretest.conf")  # the shared VPS: exactly the two lines the unit had
    assert old == {"[Unit]After": "postgresql@15-restoretest.service",
                   "[Unit]Requires": "postgresql@15-restoretest.service"}
    new = unit(f"{DROPIN_DIR}/cluster-17-hyperchat_dev.conf")  # DEV's own host: its cluster and the script's setting
    assert new == {"[Unit]After": "postgresql@17-hyperchat_dev.service",
                   "[Unit]Requires": "postgresql@17-hyperchat_dev.service",
                   "[Service]Environment": "HYPERCHAT_BACKUP_CLUSTER=17/hyperchat_dev"}
    script = (BACKUP / "hyperchat-pgbackup.sh").read_text()  # the drop-in's cluster is one the dev guard accepts
    assert '"$CLUSTER" == 15/restoretest || "$CLUSTER" == 17/hyperchat_dev' in script


def test_the_dev_backup_unit_and_its_cluster_drop_in_are_installed_together():
    """Without its drop-in the reinstalled unit would silently lose its cluster dependency: the unit asserts that a
    cluster drop-in exists, and the documented install step installs the unit and one drop-in in the same command."""
    assert unit("hyperchat-dev-pgbackup.service")["[Unit]AssertPathExistsGlob"].endswith(f"{DROPIN_DIR}/cluster-*.conf")
    doc = (REPO / "docs/backup-recovery.md").read_text()
    steps = [line for line in doc.splitlines()
             if "install " in line and ("hyperchat-dev-pgbackup." in line or "{,dev-}pgbackup" in line)]
    assert steps, "no install step for the DEV backup unit"
    for line in steps:
        assert f"{DROPIN_DIR}/cluster-" in line, line  # unit and drop-in in one step, never the unit alone


# ── DEV's own drop-ins and its backup monitor (S0-6) ─────────────────────────────────────────────────────────────────

def test_dev_drop_ins_only_set_what_the_host_decides():
    assert unit(f"{DROPIN_DIR}/retention.conf") == {"[Service]Environment": "HYPERCHAT_BACKUP_KEEP_DAYS=3650"}
    assert unit("hyperchat-dev-offsite.service.d/alert.conf") == {
        "[Unit]OnFailure": "hyperchat-offsite-alert@%n.service", "[Unit]OnSuccess": "hyperchat-offsite-ok@%n.service"}
    lines = (BACKUP / "hyperchat-dev-offsite.timer.d/schedule.conf").read_text().splitlines()
    assert lines[1:3] == ["OnCalendar=", "OnCalendar=*-*-* 05:30:00 UTC"]  # the empty line first: replace, not add


def test_the_monitor_expects_the_backup_files_of_this_repository():
    """The monitor reports CONFIG_CHANGED when an installed file differs from its pin: a change to one of these files and
    the new pin belong in one commit (and one installation)."""
    pins = {node.targets[0].id: ast.literal_eval(node.value)
            for node in ast.parse((BACKUP / "hyperchat-dev-backup-monitor").read_text(encoding="utf-8")).body
            if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") in
            ("SCRIPT_SHA", "SVC_SHA", "TMR_SHA", "DROPINS")}

    def sha(name):
        return hashlib.sha256((BACKUP / name).read_bytes()).hexdigest()
    assert pins == {"SCRIPT_SHA": sha("hyperchat-pgbackup.sh"), "SVC_SHA": sha("hyperchat-dev-pgbackup.service"),
                    "TMR_SHA": sha("hyperchat-dev-pgbackup.timer"),
                    "DROPINS": {name: sha(f"{DROPIN_DIR}/{name}")
                                for name in ("cluster-17-hyperchat_dev.conf", "retention.conf")}}


def test_the_document_names_the_hash_of_the_monitor_in_this_repository():
    """The same program as on DEV, comments shortened: its hash differs from DEV's, and the document gives both."""
    here = hashlib.sha256((BACKUP / "hyperchat-dev-backup-monitor").read_bytes()).hexdigest()
    assert f"- here: `{here}`" in (REPO / "docs/backup-recovery.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ["notify", "failed", "test"])
def test_the_monitor_units_with_a_network_carry_only_the_example_address(name):
    text = (BACKUP / f"hyperchat-dev-backup-monitor-{name}.service.example").read_text(encoding="utf-8")
    deny = [line for line in text.splitlines() if line.startswith("IPAddressDeny=")]
    assert len(deny) == 1 and deny[0].split()[-1] == "203.0.113.10/32"  # the host's own address is filled in on the host
