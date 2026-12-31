"""The S0-6 DEV backup monitor detects a backup skipped by a reboot during maintenance with every journal gone.

Owner requirement (2026-12-14): backup freshness must be verified independently of the interlock and of any log. The monitor
is host-only (/usr/local/sbin/hyperchat-dev-backup-monitor on the DEV host, not deployed from this repository). The fixture
is a byte-identical copy of the installed version s06-v2-oracle2, pinned by its sha256 (the hash the coordinator read on the
host, DEV-MONITOR-PINS-20261214), and these tests run ITS OWN evaluate() unchanged. Only the host facts are replaced:
systemctl properties, pgrep, journalctl, the configuration pins, the cluster and clock checks and statvfs; the backup
directory is a temporary one with real, verifiable sets.

Covered: the freshness rule (newest verified set age: WARNING over 26 h, CRITICAL over 50 h), the missed-window rule (a
scheduled 02:00 window with no successful run and no set), the timer-fired-without-a-run rule, and journalctl failing.
Not covered here: the unit wiring around it (the 04:15/16:15 timer, --check/--notify hand-over, Discord delivery,
OnFailure=hyperchat-dev-backup-monitor-failed.service turning an exit 70 into MONITOR_FAILED), the off-site copy age (the
monitor does not judge off-site copies; the off-site alerts are hyperchat-offsite-alert@), and the installed copy itself
(the pin proves this is the same file the coordinator hashed on 2026-12-14; it does not re-read the host).
"""

import calendar
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

FIXTURE = Path(__file__).parent / "fixtures" / "hyperchat-dev-backup-monitor.s06-v2-oracle2"
INSTALLED_SHA = "2e212d685b96f0c83fb65661393d06eff559600be8d7776455a1fcfbd3c04881"  # DEV host, 2026-12-14
DAY = 86400


def test_fixture_is_the_installed_monitor():
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == INSTALLED_SHA


@pytest.fixture
def mon(tmp_path, monkeypatch):
    if not sys.platform.startswith("linux"):
        if os.environ.get("CI"):
            pytest.fail("CI must run the monitor fixture tests (Linux)")
        pytest.skip("the monitor imports fcntl and pwd: Linux only")
    loader = importlib.machinery.SourceFileLoader("hcmon_fixture", str(FIXTURE))
    spec = importlib.util.spec_from_loader("hcmon_fixture", loader)
    m = importlib.util.module_from_spec(spec)
    loader.exec_module(m)
    b = tmp_path / "backups"
    b.mkdir()
    monkeypatch.setattr(m, "B", str(b))
    monkeypatch.setattr(m, "ROOT_UID", os.getuid())  # the sets are owned by the test user, mode 600
    monkeypatch.setattr(m, "config_checks", lambda add: None)
    monkeypatch.setattr(m, "cluster_online", lambda: True)
    monkeypatch.setattr(m, "clock_synced", lambda operator: True)
    monkeypatch.setattr(m, "disk", lambda: (200 << 30, 150 << 30, 10_000_000, 9_000_000))
    return m


def utc(day: str, hms: str) -> int:
    return calendar.timegm(time.strptime(f"{day} {hms}", "%Y-%m-%d %H:%M:%S"))


def make_set(m, t: int) -> str:
    """A complete set exactly as the backup script writes it (dump, sha256, witness, manifest), mode 600."""
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(t))
    base = f"hyperchat_dev_{stamp}"
    d = Path(m.B)
    dump, witness = os.urandom(4096), b"witness\n"
    dsha, wsha = hashlib.sha256(dump).hexdigest(), hashlib.sha256(witness).hexdigest()
    (d / f"{base}.dump").write_bytes(dump)
    (d / f"{base}.dump.sha256").write_text(f"{dsha}  {base}.dump\n")
    (d / f"{base}.witness").write_bytes(witness)
    (d / f"{base}.manifest.json").write_text(json.dumps({
        "format": 1, "database": "hyperchat_dev", "created_at": stamp, "environment": "dev", "cluster": "17/hyperchat_dev",
        "server_version_num": "170006", "dump": {"file": f"{base}.dump", "sha256": dsha},
        "witness": {"file": f"{base}.witness", "sha256": wsha}}))
    for x in (".dump", ".dump.sha256", ".witness", ".manifest.json"):
        os.chmod(d / f"{base}{x}", 0o600)
    return base


def host(m, monkeypatch, *, last_trigger: int, next_elapse: int, journal_rc: int = 0, journal_out: str = ""):
    """systemctl, pgrep and journalctl as the host would answer after the reboot: nothing running, journal as given."""
    def props(unit, *names):
        if unit.endswith(".timer"):
            return {"UnitFileState": "enabled", "ActiveState": "active", "LastTriggerUSec": f"@{last_trigger}",
                    "NextElapseUSecRealtime": f"@{next_elapse}", "TimersCalendar": m.CAL_PREFIX + "next_elapse=x }",
                    "Persistent": "yes", "RandomizedDelayUSec": "10min", "AccuracyUSec": "1min", "Unit": m.U + ".service"}
        return {"ActiveState": "inactive"}

    def run(*a, inp=None, timeout=120):
        if a[0] == "pgrep":
            return 1, "0\n"
        if a[0] == "journalctl":
            return journal_rc, journal_out
        raise AssertionError(f"unexpected command {a}")

    monkeypatch.setattr(m, "props", props)
    monkeypatch.setattr(m, "run", run)


def state(m, judged_until: int, last_eval: int) -> dict:
    return {"version": 1, "created": 0, "judged_until": judged_until, "last_eval": last_eval, "from": 0, "seen": {},
            "events": [], "df": [], "pending_since": None,
            "alert": {"delivered": None, "undelivered_since": None, "monitor_failed_at": None}}


# The scenario: nightly sets on 12-11 and 12-12 at 02:05. On 12-13 the 02:00 timer fired at 02:04 while a maintenance held the
# host lock; the backup waited behind the interlock and the host rebooted before the lock was released, so no set was made.
# Every journal of that boot is gone (volatile journal, or vacuumed).
D0, D1, D2 = "2026-12-11", "2026-12-12", "2026-12-13"


def scenario(m, monkeypatch, *, journal_rc=0, journal_out="", now=None, with_state=True, judged_until=None, last_eval=None):
    sets = [make_set(m, utc(D0, "02:05:10")), make_set(m, utc(D1, "02:05:07"))]
    led = {b: hashlib.sha256((Path(m.B) / f"{b}.manifest.json").read_bytes()).hexdigest() for b in sets}
    host(m, monkeypatch, last_trigger=utc(D2, "02:04:00"), next_elapse=utc("2026-12-14", "02:03:00"),
         journal_rc=journal_rc, journal_out=journal_out)
    t = now or utc(D2, "16:15:00")
    s = state(m, judged_until=judged_until or utc(D2, "02:00:00"), last_eval=last_eval or utc(D1, "16:15:00")) if with_state else None
    return m.evaluate(s, led if with_state else {}, t)


def test_skipped_backup_with_the_journal_gone_is_critical(mon, monkeypatch):
    status, codes, info, s2, added = scenario(mon, monkeypatch)  # journalctl answers, but has nothing for that boot
    assert status == "CRITICAL"
    assert "MISSED_WINDOW" in codes, codes  # the 12-13 window: no run, no set
    assert any("2026-12-13" in d for d in codes["MISSED_WINDOW"])
    assert "FRESHNESS_WARNING" in codes, codes  # newest verified set 38 h old at 16:15
    assert not added


def test_freshness_alone_catches_it_with_no_journal_and_no_window_judgement(mon, monkeypatch):
    """The freshness rule on its own: the monitor's state says every window is already judged and it ran a minute ago, so
    neither the missed-window rule nor the timer rule can fire; the journal is empty. Only the verified sets' ages remain."""
    for now, code, status in ((utc(D2, "16:15:00"), "FRESHNESS_WARNING", "WARNING"),           # newest set 38 h old
                              (utc("2026-12-14", "05:00:00"), "FRESHNESS_CRITICAL", "CRITICAL")):  # 51 h old
        got, codes, *_ = scenario(mon, monkeypatch, now=now, judged_until=utc("2026-12-20", "02:00:00"), last_eval=now - 60)
        assert code in codes and got == status, (now, got, codes)
        assert not any(c in codes for c in ("MISSED_WINDOW", "JOURNAL_MISSING", "RUN_FAILED")), codes


def test_journal_and_monitor_state_both_lost_still_critical(mon, monkeypatch):
    """Fail closed: without its state the monitor has no accepted set at all and reports FRESHNESS_CRITICAL."""
    status, codes, *_ = scenario(mon, monkeypatch, with_state=False)
    assert "FRESHNESS_CRITICAL" in codes and status == "CRITICAL", (status, codes)


def test_journalctl_failing_makes_the_monitor_run_fail_not_pass(mon, monkeypatch):
    """journalctl -u ... exiting non-zero raises; main() turns that into exit 70, and on the host the unit's
    OnFailure=hyperchat-dev-backup-monitor-failed.service sends MONITOR_FAILED (that wiring is not exercised here)."""
    with pytest.raises(RuntimeError, match="journalctl exited 1"):
        scenario(mon, monkeypatch, journal_rc=1)


def test_a_made_backup_is_ok_control(mon, monkeypatch):
    """Control: the same day WITH its backup set and journal run judges the window clean, so the alerts above are caused by
    the missing backup and nothing else in the fixture."""
    m = mon
    t = utc(D2, "02:05:03")
    base = make_set(m, t)
    dsha = json.loads((Path(m.B) / f"{base}.manifest.json").read_text())["dump"]["sha256"]
    inv = "a" * 32
    rows = [
        {"MESSAGE": "Starting", "_SYSTEMD_INVOCATION_ID": inv, "__REALTIME_TIMESTAMP": str((t - 3) * 10**6), "MESSAGE_ID": m.ID_STARTING},
        {"MESSAGE": f"backup ok env=dev db=hyperchat_dev set={base} bytes=4096 toc_entries=10 sha256={dsha} alembic=0097 witness=copied",
         "_SYSTEMD_INVOCATION_ID": inv, "__REALTIME_TIMESTAMP": str((t + 1) * 10**6), "SYSLOG_IDENTIFIER": "hyperchat-pgbackup"},
        {"MESSAGE": "retention verified=3 unverified=0 pruned_sets=0 keep_min=3", "_SYSTEMD_INVOCATION_ID": inv,
         "__REALTIME_TIMESTAMP": str((t + 2) * 10**6), "SYSLOG_IDENTIFIER": "hyperchat-pgbackup"},
        {"MESSAGE": "Finished", "_SYSTEMD_INVOCATION_ID": inv, "__REALTIME_TIMESTAMP": str((t + 3) * 10**6),
         "MESSAGE_ID": m.ID_STARTED, "JOB_RESULT": "done"},
    ]
    status, codes, info, s2, added = scenario(m, monkeypatch, journal_out="\n".join(json.dumps(r) for r in rows))
    assert "MISSED_WINDOW" not in codes and "FRESHNESS_WARNING" not in codes and not any(c.startswith("FRESHNESS") for c in codes), codes
    assert added == [base] and status == "OK", (status, codes)
