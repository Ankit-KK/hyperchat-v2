"""deploy/maint: the host maintenance interlock (MAINTENANCE-INTERLOCKS-ANALYSIS-20261214, owner approval 2026-12-14).

Static checks of the shipped files, then the behaviour suites: deploy/maint/tests/test_lock.sh and test_drain.sh run as
the test user on any Linux (flock, /proc), live_systemd.sh runs under sudo against the real systemd when sudo -n works
(the CI runners), shellcheck runs when installed. On Windows and macOS the behaviour suites are skipped by name; the
static checks always run. Nothing here touches a host: every path is temporary (HYPERCHAT_MAINT_*), and the live test
refuses to run on anything that looks like a HyperChat host.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.backup.helpers import REPO

MAINT = REPO / "deploy/maint"
DROPINS = MAINT / "dropins"
SCRIPTS = ["hyperchat-maint-lock", "hyperchat-maint-jobwrap", "hyperchat-maint-drain", "hyperchat-maint-notify",
           "hyperchat-maint-install-check"]
BASE_UNIT_DIRS = [REPO / "deploy/backup", REPO / "deploy/systemd", REPO / "deploy/pgpolicy"]
LINUX = sys.platform.startswith("linux")

# wait, alert interval, class, must-not-skip: the per-job decisions of the analysis (§4 A) as implemented. The jobs that
# must never be skipped (backups, off-site, security updates) wait "forever" (until the lock is free, alerting every 30 min):
# that is the retry. No drop-in uses a systemd restart: systemd 255 (Ubuntu 24.04, DEV) refused RestartForceExitStatus= on
# the Type=oneshot units (CI run 49206425932).
EXPECTED = {
    "hyperchat-dev-offsite.service": ("forever", "30m", "root", True),
    "hyperchat-offsite.service": ("forever", "30m", "root", True),
    "hyperchat-cleanup.service": ("1h", None, "user", False),
    "hyperchat-prod-cleanup.service": ("1h", None, "user", False),
    "hyperchat-rates.service": ("30m", None, "user", False),
    "hyperchat-prod-rates.service": ("30m", None, "user", False),
    "hyperchat-dev-pgcheck.service": ("1h", None, "root", False),
    "apt-daily-upgrade.service": ("forever", "30m", "root", True),
    "apt-daily.service": ("2h", None, "root", False),
    "certbot.service": ("1h", None, "root", False),
}
NOT_UNDER_THE_LOCK = ["hyperchat-dev-backup-monitor", "pgbackup", "unattended-upgrades", "hyperchat-api", "hyperchat-worker",
                      "hyperchat-ledger-poster", "hyperchat-paymonitor", "hyperchat-invscan"]


def directives(path: Path) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    section = ""
    for line in path.read_text().splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line
        elif "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            out.setdefault(f"{section}{key}", []).append(value)
    return out


def base_unit(name: str) -> Path | None:
    for d in BASE_UNIT_DIRS:
        if (d / name).exists():
            return d / name
    return None


def dropin(name: str) -> Path:
    return DROPINS / f"{name}.d" / "50-hyperchat-maint.conf"


def test_every_decided_job_has_exactly_one_dropin_and_nothing_else_is_wrapped():
    shipped = sorted(p.name[: -len(".d")] for p in DROPINS.iterdir() if p.is_dir())
    assert shipped == sorted(EXPECTED), shipped
    for name in shipped:
        assert dropin(name).exists(), name
        assert [p.name for p in (DROPINS / f"{name}.d").iterdir()] == ["50-hyperchat-maint.conf"], name
    for never in NOT_UNDER_THE_LOCK:
        assert not any(never in s for s in shipped), never  # read-only, continuous (pause-and-drain), or pinned (pgbackup)


def test_pgbackup_takes_the_shared_lock_inside_its_script_because_the_monitor_pins_its_unit():
    """DEV-MONITOR-PINS-20261214: the S0-6 monitor pins the DEV backup unit's drop-in set, its loaded ExecStart (one path,
    the script) and the script's hash. A drop-in would trip it; the script re-runs itself through the wrapper instead
    (SCRIPT_SHA is re-pinned at install). Test runs and hosts without the wrapper are untouched."""
    text = (REPO / "deploy/backup/hyperchat-pgbackup.sh").read_text()
    block = text[text.index("# Host maintenance interlock"):text.index("die() {")]
    assert 'HYPERCHAT_BACKUP_ENV:-prod}" != test' in block and 'HYPERCHAT_MAINT_WRAPPED' in block
    assert '-x "$_wrap"' in block and '/usr/local/sbin/hyperchat-maint-jobwrap' in block
    assert 'dev) _unit=hyperchat-dev-pgbackup.service ;; *) _unit=hyperchat-pgbackup.service' in block
    assert 'exec "$_wrap" --unit "$_unit" --wait forever --alert-every 30m -- "$BASH" "$0" "$@"' in block
    assert text.index(block) < text.index('flock -n 9'), "the interlock wait comes before the script's own backup-vs-backup lock"
    assert "exit 75" in text  # the script's own overlap refusal is unchanged


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_dropin_wraps_the_units_own_execstart_with_the_decided_wait(name):
    d = directives(dropin(name))
    exec_starts = d["[Service]ExecStart"]
    assert exec_starts[0] == "", f"{name}: ExecStart= must be reset before it is replaced"
    assert len(exec_starts) == 2, f"{name}: exactly one wrapped ExecStart"
    wait, alert, cls, retry = EXPECTED[name]
    m = re.fullmatch(r"/usr/local/sbin/hyperchat-maint-jobwrap --unit %n --wait (\S+)(?: --alert-every (\S+))?"
                     r"(?: --class (root|user))?(?: --job-timeout (\d+))? -- (.+)", exec_starts[1])
    assert m, exec_starts[1]
    assert m.group(1) == wait and m.group(2) == alert, name
    assert (wait == "forever") == retry, f"{name}: must-not-skip jobs wait forever"
    wrapped = m.group(5)
    base = base_unit(name)
    if base is not None:
        bd = directives(base)
        assert bd["[Service]ExecStart"] == [wrapped], f"{name}: the drop-in must wrap exactly the unit's own command"
        user = bd.get("[Service]User", ["root"])[0]
        assert (user != "root") == (cls == "user"), f"{name}: runs as {user}"
        if cls == "user":
            assert m.group(3) == "user" and "hyperchat-maint" in d["[Service]SupplementaryGroups"], name
            own = int(bd["[Service]TimeoutStartSec"][0])
            assert int(m.group(4)) == own, f"{name}: --job-timeout re-applies the unit's own TimeoutStartSec ({own})"
            assert int(d["[Service]TimeoutStartSec"][0]) >= seconds(wait) + own, f"{name}: TimeoutStartSec covers wait + job"
        elif "[Service]TimeoutStartSec" in bd:  # root job with its own bound (pgcheck)
            own = int(seconds(bd["[Service]TimeoutStartSec"][0]))
            assert int(m.group(4)) == own and int(d["[Service]TimeoutStartSec"][0]) >= seconds(wait) + own, name
        else:
            assert m.group(4) is None and "[Service]TimeoutStartSec" not in d, f"{name}: oneshot without a bound stays unbounded"
        if bd.get("[Service]ProtectSystem") == ["strict"] and cls == "root" and (alert or retry):
            assert d["[Service]ReadWritePaths"] == ["-/run/hyperchat-maint/alert -/var/lib/hyperchat-maint/notrun"], f"{name}: the wrapper must be able to write alert details and the not-run record; '-' so a missing directory never fails the unit before the wrapper runs"
    else:
        assert name in ("apt-daily-upgrade.service", "apt-daily.service", "certbot.service")
        # as read from the DEV host (DEV-SYSTEMD-FACTS-20261214)
        assert wrapped in ("/usr/lib/apt/apt.systemd.daily install", "/usr/lib/apt/apt.systemd.daily update",
                           "/usr/bin/certbot -q renew --no-random-sleep-on-renew")
        text = dropin(name).read_text()
        assert "hyperchat-maint-install-check" in text
    for key in d:
        assert not key.startswith("[Service]Restart") and key != "[Unit]StartLimitIntervalSec", f"{name}: {key} (systemd 255 refuses restarts on oneshot units)"
    assert "Rollback: delete this file" in dropin(name).read_text()


def seconds(v: str) -> int:
    if v == "forever":
        return 0
    m = re.fullmatch(r"(\d+)(s|m|h|min)?", v)
    assert m, v
    return int(m.group(1)) * {None: 1, "s": 1, "m": 60, "min": 60, "h": 3600}[m.group(2)]


def test_wrapper_exit_code_is_distinct_from_the_backup_scripts_own_skip():
    lib = (MAINT / "hyperchat-maint-common.sh").read_text()
    assert "EX_LOCKWAIT=73" in lib and "EX_BUSY=70" in lib and "EX_REFUSED=71" in lib
    backup = (REPO / "deploy/backup/hyperchat-pgbackup.sh").read_text()
    assert "exit 75" in backup and "73" not in re.findall(r"exit (\d+)", backup)


def test_alert_unit_is_sandboxed_like_the_pgcheck_alert_and_reuses_its_credential():
    alert = directives(MAINT / "hyperchat-maint-alert@.service")
    pgcheck = directives(REPO / "deploy/pgpolicy/hyperchat-dev-pgcheck-alert.service")
    for key in ("DynamicUser", "NoNewPrivileges", "CapabilityBoundingSet", "ProtectSystem", "ProtectHome", "PrivateTmp",
                "PrivateDevices", "RestrictAddressFamilies", "RestrictNamespaces", "LockPersonality",
                "SystemCallArchitectures", "UMask", "TimeoutStartSec", "Type"):
        assert alert[f"[Service]{key}"] == pgcheck[f"[Service]{key}"], key
    assert alert["[Service]ExecStart"] == ["/usr/local/sbin/hyperchat-maint-notify %i"]  # %i: the job's name when no detail file exists
    creds = alert["[Service]LoadCredential"]
    assert "notify.curl:/etc/hyperchat-backup/offsite-notify.curl" in creds  # the same webhook as off-site and pgcheck
    assert "detail.txt:/run/hyperchat-maint/alert/%i" in creds
    assert set(alert["[Service]SetCredential"]) == {"notify.curl:# not configured", "detail.txt:# no details"}
    inaccessible = alert["[Service]InaccessiblePaths"][0].split()
    assert set(pgcheck["[Service]InaccessiblePaths"][0].split()) <= set(inaccessible)
    assert "-/var/lib/hyperchat-maint" in inaccessible


def test_tmpfiles_creates_root_owned_tmpfs_files_with_the_documented_modes():
    lines = [l.split() for l in (MAINT / "tmpfiles.d/hyperchat-maint.conf").read_text().splitlines() if l and not l.startswith("#")]
    assert lines == [
        ["d", "/run/hyperchat-maint", "0755", "root", "root", "-"],
        ["d", "/run/hyperchat-maint/allow", "0755", "root", "root", "-"],
        ["d", "/run/hyperchat-maint/alert", "0755", "root", "root", "-"],
        ["f", "/run/lock/hyperchat-maint.lock", "0600", "root", "root", "-"],
        ["f", "/run/lock/hyperchat-maint-jobs.lock", "0640", "root", "hyperchat-maint", "-"],
        ["d", "/var/lib/hyperchat-maint", "0700", "root", "root", "-"],
        ["d", "/var/lib/hyperchat-maint/notrun", "0755", "root", "root", "-"],
    ]


def test_scripts_are_bash_lf_and_self_describing():
    for name in SCRIPTS + ["hyperchat-maint-common.sh"]:
        raw = (MAINT / name).read_bytes()
        assert b"\r" not in raw, name
        if name.endswith(".sh"):
            assert raw.startswith(b"# shellcheck shell=bash"), name
        else:
            assert raw.startswith(b"#!/usr/bin/env bash\n"), name
            assert b"set -" in raw, name
    for name in SCRIPTS:
        assert "hyperchat-maint-common.sh" in (MAINT / name).read_text() or name in ("hyperchat-maint-notify", "hyperchat-maint-install-check")
    readme = (MAINT / "README.md").read_text()
    for word in ("Install", "Verification", "Rollback", "daemon-reload", "hyperchat-maint-lock", "hyperchat-maint-jobwrap",
                 "hyperchat-maint-drain", "hyperchat-maint-lock allow", "RestartForceExitStatus", "guard windows", "boot-check",
                 "SupplementaryGroups", "stdin", "SCRIPT_SHA", "--accept-shutdown-grace-cancel", "pg_stat_activity",
                 "--wait forever", "systemctl kill", "PENDING", "notrun"):
        assert word in readme, word
    assert "deploy/maint/README.md" in (REPO / "deploy/README.md").read_text()


def test_drain_never_stops_or_signals_a_financial_service():
    drain = (MAINT / "hyperchat-maint-drain").read_text()
    boot = directives(MAINT / "hyperchat-maint-boot-check.service")
    assert boot["[Service]ExecStart"] == ["/usr/local/sbin/hyperchat-maint-drain boot-check"] and boot["[Install]WantedBy"] == ["multi-user.target"]
    stops = re.findall(r'sc stop "([^"]+)"', drain)
    assert stops == ['$t.timer', '$WORKER.service'], stops  # timers; the worker only after its main pid exited (cancels the auto-restart)
    assert re.search(r'sc kill --kill-whom=main --signal=SIGTERM "\$WORKER\.service"', drain)  # the one signal the tool sends
    assert "runner.py:172-174" in drain and "pg_stat_activity" in drain and "--accept-shutdown-grace-cancel" in drain
    code = "\n".join(l for l in drain.splitlines() if not l.lstrip().startswith("#"))
    assert not re.search(r"\b(pkill|killall)\b", code) and "SIGKILL" not in code.replace("no SIGKILL", "") and "--no-block" not in code
    assert code.count("sc kill") == 1


CI = bool(os.environ.get("CI"))


def unavailable(reason: str) -> None:
    """On a developer machine a missing prerequisite skips; on CI it fails, so a green run always means the suite ran."""
    if CI:
        pytest.fail(f"CI must run this: {reason}")
    pytest.skip(reason)


def test_shellcheck_passes_at_warning_level():
    if shutil.which("shellcheck") is None:
        unavailable("shellcheck not installed")
    files = [str(MAINT / n) for n in SCRIPTS + ["hyperchat-maint-common.sh"]]
    files += [str(p) for p in (MAINT / "tests").iterdir() if p.suffix == ".sh" or p.name == "fake-systemctl"]
    r = subprocess.run(["shellcheck", "-x", "-s", "bash", "-S", "warning", *files], capture_output=True, text=True, cwd=MAINT)
    assert r.returncode == 0, r.stdout + r.stderr


def run_suite(script: str, *, sudo: bool = False, timeout: int = 600) -> str:
    cmd = ["bash", str(MAINT / "tests" / script)]
    if sudo:
        cmd = ["sudo", "-n", *cmd]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=REPO)
    print(r.stdout[-6000:], r.stderr[-3000:], sep="\n--- stderr ---\n")
    assert r.returncode == 0, f"{script} exited {r.returncode}"
    assert re.search(rf"{re.escape(script)}: \d+ passed, 0 failed", r.stdout), f"{script}: no clean summary line"
    return r.stdout


@pytest.mark.parametrize("script", ["test_lock.sh", "test_drain.sh"])
def test_behaviour_suite(script):
    """Concurrent starts, timeouts, holder crash and kill, reboot recovery, failed operation, deadlock avoidance, lock
    order, unsafe files, signals, job timeout, notifier (test_lock.sh); pause-and-drain state restore, running pass,
    refusal, worker step, reboot, failed operation, unrestorable unit, interrupted and killed pause, boot-check, unit
    sets (test_drain.sh)."""
    if not LINUX or shutil.which("flock") is None:
        unavailable("Linux with flock only")
    run_suite(script)


def sudo_systemd_available() -> bool:
    if not LINUX:
        return False
    try:
        if subprocess.run(["sudo", "-n", "true"], capture_output=True, timeout=10).returncode != 0:
            return False
        state = subprocess.run(["systemctl", "is-system-running"], capture_output=True, text=True, timeout=10).stdout.strip()
        return state in ("running", "degraded")
    except (OSError, subprocess.TimeoutExpired):
        return False


def test_live_systemd_suite():
    """Real units under the real sandbox directives: wait + alert + exit 73 + auto-restart (RestartMode=direct keeps
    OnFailure= quiet, measured), deadlock avoidance through systemctl start, service-user jobs on the jobs lock and
    locked out of the root lock, tmpfiles modes, systemd-analyze verify of every shipped drop-in."""
    if not sudo_systemd_available():
        unavailable("needs passwordless sudo and a running systemd (the CI runners)")
    out = run_suite("live_systemd.sh", sudo=True)
    assert "MEASURED: the unit's OnFailure= fired on the exit-73 failure" in out
    assert "MEASURED: systemd" in out  # the RestartForceExitStatus= probe result is printed, not asserted (design does not depend on it)
