"""deploy/pgpolicy/hyperchat-pgcheck-notify: the Discord text of the DEV PostgreSQL maintenance check (owner 2026-12-09).
Exit 3/4 = "maintenance required" with the pending items, 5 = "OVERDUE", everything else (2, a crash, a signal, a timeout)
= the check itself FAILED; genuine backup failures keep the off-site alert byte for byte (golden test + pinned hashes);
no message text exists outside the notifier's render(); a dry run prints every message and sends nothing."""

import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.pgpolicy.test_pg_update_check import DIR, MINOR, T0, box, configure, run as run_check  # noqa: F401 (box is a fixture)

REPO = DIR.parents[1]
NOTIFY = DIR / "hyperchat-pgcheck-notify"
OFFSITE = REPO / "deploy/backup/hyperchat-offsite-notify"
STAMP = "2026-12-09T12:00:00Z"
pytestmark = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="needs bash (Linux)")

REQUIRED = "[DEV] PostgreSQL maintenance required"
OVERDUE = "[DEV] PostgreSQL maintenance OVERDUE"
FAILED = "[DEV] PostgreSQL maintenance check FAILED (unexpected)"


@pytest.fixture
def nbox(tmp_path):
    tmp_path = tmp_path / "notify"  # apart from the check's own box in the end-to-end test
    tmp_path.mkdir()
    bin_dir, cred = tmp_path / "bin", tmp_path / "cred"
    bin_dir.mkdir()
    cred.mkdir()
    (bin_dir / "curl").write_text('#!/bin/bash\n{ printf "ARGS:"; printf " [%s]" "$@"; echo; } >> "$FAKE_LOG"\n[ "${FAKE_CURL_RC:-0}" = 0 ]\n')
    (bin_dir / "date").write_text(f'#!/bin/bash\necho {STAMP}\n')
    (bin_dir / "hostname").write_text("#!/bin/bash\necho dev-host\n")
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    (cred / "notify.curl").write_text('url = "https://discord.example.invalid/hook"\n')
    (cred / "last-run.txt").write_text("# no details\n")
    (tmp_path / "log").write_text("")
    return tmp_path


def env_of(nbox: Path, **extra):
    return {"PATH": f"{nbox / 'bin'}:/usr/bin:/bin", "FAKE_LOG": str(nbox / "log"), "CREDENTIALS_DIRECTORY": str(nbox / "cred"), **extra}


def send(nbox: Path, status, result="exit-code", unit="hyperchat-dev-pgcheck.service", **extra):
    (nbox / "log").write_text("")
    env = env_of(nbox, MONITOR_UNIT=unit, MONITOR_SERVICE_RESULT=result, MONITOR_EXIT_STATUS=str(status), **extra)
    r = subprocess.run(["bash", str(NOTIFY)], env=env, capture_output=True, text=True, timeout=30)
    return r, (nbox / "log").read_text()


def body_of(log: str) -> str:
    return json.loads(re.search(r"\[--data-binary\] \[(\{.*\})\]", log).group(1))["text"]


def dry(nbox: Path, *args):
    r = subprocess.run(["bash", str(NOTIFY), *args], env=env_of(nbox), capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def write_last_run(nbox: Path, status: int, *lines: str):
    (nbox / "cred/last-run.txt").write_text("".join(f"pgcheck: {x}\n" for x in (*lines, f"result: exit {status} ({len(lines)} pending item(s) tracked)")))


ITEMS = ("update pending: postgresql-17 installed 17.12-1.pgdg24.04+1 candidate 17.13-1.pgdg24.04+1 age=0d limit=7d code=3",
         "restart pending (outdated libraries): hyperchat-api.service age=0d limit=7d code=3")


@pytest.mark.parametrize("status,result,title", [
    (3, "exit-code", REQUIRED), (4, "exit-code", REQUIRED), (5, "exit-code", OVERDUE),
    (0, "exit-code", FAILED), (1, "exit-code", FAILED), (2, "exit-code", FAILED), (6, "exit-code", FAILED),
    (30, "exit-code", FAILED), (127, "exit-code", FAILED), (255, "exit-code", FAILED),
    ("KILL", "signal", FAILED), ("SEGV", "core-dump", FAILED), (3, "signal", FAILED), (0, "timeout", FAILED),
    (3, "watchdog", FAILED), ("", "", FAILED)])
def test_every_exit_status_maps_to_the_right_title(nbox, status, result, title):
    write_last_run(nbox, 3 if status in (3, 4) else 5, *ITEMS)
    r, log = send(nbox, status, result)
    assert r.returncode == 0 and "alert sent" in r.stdout, r.stdout + r.stderr
    text = body_of(log)
    assert text.startswith(title + ":" if title != FAILED else title + ": result="), text
    others = {REQUIRED, OVERDUE, FAILED} - {title}
    assert not any(o in text for o in others)


def test_an_unexpected_failure_still_says_result_and_status(nbox):
    r, log = send(nbox, 2)
    text = body_of(log)
    assert text == f"{FAILED}: result=exit-code status=2 ({STAMP}, dev-host). See journalctl -u hyperchat-dev-pgcheck.service"
    r, log = send(nbox, "KILL", "signal")
    assert "result=signal status=KILL" in body_of(log)
    r, log = send(nbox, 0, "timeout")
    assert "result=timeout status=0" in body_of(log)


def test_required_and_overdue_carry_the_pending_items_with_ages_and_limits(nbox):
    write_last_run(nbox, 3, *ITEMS)
    _, log = send(nbox, 3)
    assert body_of(log) == (f"{REQUIRED}: postgresql-17 update 17.12-1.pgdg24.04+1 to 17.13-1.pgdg24.04+1 (age 0d of 7d), "
                            f"hyperchat-api.service restart (age 0d of 7d). Apply in the maintenance window (PG-MAINTENANCE-POLICY). ({STAMP}, dev-host)")
    write_last_run(nbox, 5, "update pending: postgresql-17 installed 17.12-1.pgdg24.04+1 candidate 17.13-1.pgdg24.04+1 age=9d limit=7d code=5",
                   "packaging update pending: postgresql-common installed 257build1.1 candidate 257build1.2 age=3d limit=30d code=0")
    _, log = send(nbox, 5)
    text = body_of(log)
    assert text.startswith(OVERDUE + ": postgresql-17 update 17.12-1.pgdg24.04+1 to 17.13-1.pgdg24.04+1 (age 9d of 7d) OVERDUE, "
                           "postgresql-common packaging update 257build1.1 to 257build1.2 (age 3d of 30d). ")
    assert "OVERDUE" in text and text.count("OVERDUE") == 2  # the title and the one overdue item


def test_items_come_from_the_checks_own_output_end_to_end(box, nbox):
    configure(box, **MINOR, nr="NEEDRESTART-SVC: hyperchat-api.service\n")
    assert run_check(box, 0).returncode == 3
    shutil.copy(box / "state/last-run.txt", nbox / "cred/last-run.txt")
    assert "result: exit 3" in (nbox / "cred/last-run.txt").read_text()
    _, log = send(nbox, 3)
    text = body_of(log)
    assert "postgresql-17 update 17.12-1.pgdg24.04+1 to 17.13-1.pgdg24.04+1 (age 0d of 7d)" in text and "hyperchat-api.service restart (age 0d of 7d)" in text
    assert run_check(box, 5).returncode == 4  # a reminder, same title, ages move
    shutil.copy(box / "state/last-run.txt", nbox / "cred/last-run.txt")
    _, log = send(nbox, 4)
    assert body_of(log).startswith(REQUIRED) and "(age 5d of 7d)" in body_of(log)
    assert run_check(box, 8).returncode == 5
    shutil.copy(box / "state/last-run.txt", nbox / "cred/last-run.txt")
    _, log = send(nbox, 5)
    assert body_of(log).startswith(OVERDUE) and "(age 8d of 7d) OVERDUE" in body_of(log)


def test_the_check_writes_last_run_on_every_path_including_cannot_check(box):
    configure(box)
    assert run_check(box, 0).returncode == 0
    assert (box / "state/last-run.txt").read_text().rstrip().endswith("result: exit 0 (0 pending item(s) tracked)")
    r = run_check(box, 0, FAKE_NR_FAIL="1")
    assert r.returncode == 2 and "CANNOT CHECK" in (box / "state/last-run.txt").read_text()


def test_a_last_run_of_another_status_is_not_trusted(nbox):
    write_last_run(nbox, 3, *ITEMS)  # a stale file from an earlier exit 3
    _, log = send(nbox, 5)
    assert "details unavailable" in body_of(log) and "postgresql-17" not in body_of(log)
    (nbox / "cred/last-run.txt").write_text("# no details\n")
    _, log = send(nbox, 3)
    assert body_of(log) == (f"{REQUIRED}: details unavailable, see journalctl -u hyperchat-dev-pgcheck.service. "
                            f"Apply in the maintenance window (PG-MAINTENANCE-POLICY). ({STAMP}, dev-host)")


def test_only_safe_characters_reach_discord(nbox):
    write_last_run(nbox, 3, 'update pending: evil"name\\$(x);`y` installed 1"2 candidate 3|4 age=0d limit=7d code=3')
    _, log = send(nbox, 3)
    text = body_of(log)
    assert not re.search(r'[";|`\\$<>{}\n]', text), text
    assert re.fullmatch(r"[A-Za-z0-9 ._:@=()/,+\[\]-]+", text)


def test_monitor_variables_of_another_unit_are_ignored(nbox):
    write_last_run(nbox, 3, *ITEMS)
    _, log = send(nbox, 3, unit="hyperchat-dev-pgbackup.service")
    assert body_of(log).startswith(FAILED) and "status=unknown" in body_of(log)


def test_delivery_is_the_offsite_one_credentials_never_in_argv(nbox):
    write_last_run(nbox, 3, *ITEMS)
    r, log = send(nbox, 3)
    assert log.count("ARGS:") == 1 and f"[--config] [{nbox / 'cred' / 'notify.curl'}]" in log
    assert "example.invalid" not in log and "[--proto] [=https]" in log and "[--max-time] [20]" in log
    r, log = send(nbox, 3, FAKE_CURL_RC="22")
    assert r.returncode == 1 and "alert NOT sent" in r.stdout
    (nbox / "cred/notify.curl").write_text("# not configured\n")
    r, log = send(nbox, 3)
    assert r.returncode == 1 and "not configured" in r.stdout and "ARGS:" not in log


def test_dry_run_renders_without_sending(nbox):
    write_last_run(nbox, 3, *ITEMS)
    out = dry(nbox, "--dry-run", "3", "exit-code", str(nbox / "cred/last-run.txt"))
    assert out.startswith(REQUIRED + ": postgresql-17 update")
    allout = dry(nbox, "--dry-run-all", str(nbox / "cred/last-run.txt")).splitlines()
    assert [ln.split("]")[0] for ln in allout] == ["[status=3 result=exit-code", "[status=4 result=exit-code", "[status=5 result=exit-code",
                                                   "[status=2 result=exit-code", "[status=1 result=exit-code", "[status=KILL result=signal",
                                                   "[status=0 result=timeout"]
    assert [REQUIRED in ln for ln in allout] == [True, True, False, False, False, False, False]
    assert [OVERDUE in ln for ln in allout] == [False, False, True, False, False, False, False]
    assert [FAILED in ln for ln in allout] == [False, False, False, True, True, True, True]
    assert "ARGS:" not in (nbox / "log").read_text()  # nothing was sent
    assert dry(nbox, "--dry-run-all").count("hyperchat-api.service restart") == 7 - 4  # the built-in sample renders for 3, 4, 5 only


def test_no_message_text_exists_outside_the_template():
    src = NOTIFY.read_text(encoding="utf-8")
    for title in (REQUIRED, OVERDUE, FAILED):
        assert src.count(title) == 1, title  # defined once, as a variable; render() is the only user
    render_body = re.search(r"(?ms)^render\(\) \{.*?^\}\n", src).group(0)
    outside = src.replace(render_body, "")
    assert "$TITLE_" not in outside  # the titles are used only inside render()
    assert 'text="$(render ' in src and '{\\"text\\": \\"$text\\"}' in src  # the sender posts only what render() returned
    for other in [CHECK for CHECK in DIR.iterdir() if CHECK.is_file() and CHECK != NOTIFY and CHECK.name != "README.md"]:
        body = other.read_text(encoding="utf-8")
        assert "maintenance required" not in body and "OVERDUE" not in body and "FAILED" not in body.replace("CANNOT CHECK", ""), other.name
    check = (DIR / "hyperchat-pg-update-check").read_text(encoding="utf-8")
    assert "curl" not in check and "discord" not in check.lower()


# ── genuine backup failures keep the off-site alert byte for byte ─────────────────────────────────────────────────
PINNED = {  # sha256 at main d08c5ca4: if one of these files changes, the owner's "unchanged" rule is being broken
    "deploy/backup/hyperchat-offsite-notify": "1bf8a200aa309faab8c7b8bb4c909f570f1f2295e998738dd7b12c56cd5f79f5",
    "deploy/backup/hyperchat-offsite-alert@.service": "8a9c2c52b820533cf347e208b82e0466bf5ac48ea8adecb0ab5924fa143dca99",
}


@pytest.mark.parametrize("rel", sorted(PINNED))
def test_the_offsite_notifier_and_its_alert_unit_are_untouched(rel):
    assert hashlib.sha256((REPO / rel).read_bytes()).hexdigest() == PINNED[rel]


@pytest.mark.parametrize("unit,label", [("hyperchat-dev-pgbackup.service", "DEV off-site backup"), ("hyperchat-dev-offsite.service", "DEV off-site backup"),
                                        ("hyperchat-pgbackup.service", "PRODUCTION backup")])
def test_golden_offsite_alert_for_a_backup_unit(nbox, unit, label):
    (nbox / "cred/heartbeat-fail.curl").write_text("# not configured\n")
    (nbox / "log").write_text("")
    env = env_of(nbox, MONITOR_UNIT=unit, MONITOR_SERVICE_RESULT="exit-code", MONITOR_EXIT_STATUS="1")
    r = subprocess.run(["bash", str(OFFSITE), "fail", unit], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout == "alert sent\n"
    log = (nbox / "log").read_text()
    assert body_of(log) == f"[{label}] FAILED: {unit} result=exit-code status=1 ({STAMP}, dev-host). See journalctl -u {unit}"
    assert REQUIRED not in log and OVERDUE not in log and "PostgreSQL maintenance" not in log


def test_units_are_wired_to_the_right_notifiers():
    svc = (DIR / "hyperchat-dev-pgcheck.service").read_text(encoding="utf-8")
    assert "OnFailure=hyperchat-dev-pgcheck-alert.service" in svc and "hyperchat-offsite-alert@" not in svc
    alert = (DIR / "hyperchat-dev-pgcheck-alert.service").read_text(encoding="utf-8")
    off = (REPO / "deploy/backup/hyperchat-offsite-alert@.service").read_text(encoding="utf-8")
    assert "ExecStart=/usr/local/sbin/hyperchat-pgcheck-notify" in alert and "\nOnFailure=" not in alert
    for line in ("LoadCredential=notify.curl:/etc/hyperchat-backup/offsite-notify.curl", "SetCredential=notify.curl:# not configured"):
        assert line in alert.splitlines() and line in off.splitlines()  # the same credential path as the off-site alert
    assert "LoadCredential=last-run.txt:/var/lib/hyperchat-pgcheck/last-run.txt" in alert.splitlines()
    for line in ("DynamicUser=yes", "NoNewPrivileges=yes", "ProtectSystem=strict", "CapabilityBoundingSet=", "PrivateTmp=yes", "RestrictSUIDSGID=yes"):
        assert line in alert.splitlines(), line
