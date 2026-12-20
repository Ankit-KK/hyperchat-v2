"""deploy/pgpolicy: the DEV PostgreSQL maintenance check (PG-MAINTENANCE-POLICY-20261209), run for real under bash with
fake apt-cache, dpkg-query and needrestart (no apt, no systemd). The check is read-only; these tests pin its decisions:
the first-seen ladder (3 day 0, 4 from limit-2, 5 overdue), the 7 / 2 / 30 day limits, new majors that only log a line,
needrestart's list mode, and that nothing in it can install or restart. The config files are checked for what the
policy needs them to say."""

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
DIR = REPO / "deploy/pgpolicy"
CHECK = DIR / "hyperchat-pg-update-check"
DAY = 86400
T0 = 1_800_000_000
pytestmark = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="needs bash (Linux)")

INSTALLED = {"postgresql-17": "17.12-1.pgdg24.04+1", "postgresql-client-17": "17.12-1.pgdg24.04+1",
             "libpq5": "18.7-1.pgdg24.04+2", "postgresql-common": "257build1.1", "postgresql-client-common": "257build1.1",
             "postgresql-15": "15.20-1.pgdg24.04+1", "postgresql-client-15": "15.20-1.pgdg24.04+1"}
NR_BASE = "NEEDRESTART-VER: 3.6\nNEEDRESTART-KCUR: 7.0.0-1017-oracle\nNEEDRESTART-KEXP: 7.0.0-1017-oracle\nNEEDRESTART-KSTA: 1\n"


def policy(installed: dict, candidate: dict) -> str:
    return "".join(f"{p}:\n  Installed: {v}\n  Candidate: {candidate.get(p, v)}\n  Version table:\n" for p, v in installed.items())


@pytest.fixture
def box(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "apt-cache").write_text('#!/bin/bash\ncase "$*" in *preferences=/dev/null*) cat "$FAKE_UNPINNED";; *) cat "$FAKE_PINNED";; esac\n')
    (bin_dir / "dpkg-query").write_text('#!/bin/bash\nwhile read -r p v; do [ "$p" = "${@: -1}" ] && { printf %s "$v"; exit 0; }; done < "$FAKE_INSTALLED"; exit 1\n')
    (bin_dir / "needrestart").write_text('#!/bin/bash\n[ -n "${FAKE_NR_FAIL:-}" ] && exit 1\ncat "$FAKE_NR"\n[ "$*" = "-b -r l" ] || { echo "UNEXPECTED ARGS: $*" >> "$FAKE_LOG"; exit 9; }\n')
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    (tmp_path / "state").mkdir()
    return tmp_path


def configure(box: Path, installed=None, candidate=None, unpinned=None, nr=""):
    installed = {**INSTALLED, **(installed or {})}
    cand = candidate or {}
    (box / "installed").write_text("".join(f"{p} {v}\n" for p, v in installed.items()))
    (box / "pinned").write_text(policy(installed, cand))
    (box / "unpinned").write_text(policy(installed, {**cand, **(unpinned or {})}))
    (box / "nr").write_text(NR_BASE + nr)
    (box / "log").write_text("")


def run(box: Path, days: float = 0, **env):
    full = {"PATH": f"{box / 'bin'}:/usr/bin:/bin", "STATE_DIRECTORY": str(box / "state"), "HYPERCHAT_PGCHECK_NOW": str(int(T0 + days * DAY)),
            "FAKE_INSTALLED": str(box / "installed"), "FAKE_PINNED": str(box / "pinned"), "FAKE_UNPINNED": str(box / "unpinned"),
            "FAKE_NR": str(box / "nr"), "FAKE_LOG": str(box / "log"), **env}
    r = subprocess.run(["bash", str(CHECK)], env=full, capture_output=True, text=True, timeout=30)
    return r


MINOR = {"candidate": {"postgresql-17": "17.13-1.pgdg24.04+1", "postgresql-client-17": "17.13-1.pgdg24.04+1"}}


def test_nothing_pending_exits_zero_and_tracks_nothing(box):
    configure(box)
    r = run(box)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "0 pending item(s)" in r.stdout and (box / "state/first-seen").read_text() == ""


def test_a_minor_release_climbs_the_ladder_3_then_quiet_then_4_then_5(box):
    configure(box, **MINOR)
    first = run(box, 0)
    assert first.returncode == 3 and "update pending: postgresql-17 installed 17.12-1.pgdg24.04+1 candidate 17.13-1.pgdg24.04+1" in first.stdout
    assert run(box, 0).returncode == 0  # the same day again: already alerted
    assert run(box, 4).returncode == 0
    assert run(box, 5).returncode == 4 and run(box, 7).returncode == 4  # reminders, day 5 to the limit
    assert run(box, 8).returncode == 5  # overdue


def test_applying_the_update_clears_the_item(box):
    configure(box, **MINOR)
    assert run(box, 0).returncode == 3
    configure(box, installed={"postgresql-17": "17.13-1.pgdg24.04+1", "postgresql-client-17": "17.13-1.pgdg24.04+1"})
    r = run(box, 6)
    assert r.returncode == 0 and (box / "state/first-seen").read_text() == ""


def test_a_newer_release_replaces_the_pending_one_and_restarts_its_clock(box):
    configure(box, **MINOR)
    run(box, 0)
    configure(box, candidate={"postgresql-17": "17.14-1.pgdg24.04+1", "postgresql-client-17": "17.14-1.pgdg24.04+1"})
    assert run(box, 6).returncode == 3  # a different candidate is a new first detection


def test_critical_flag_shortens_the_limit_to_two_days(box):
    configure(box, **MINOR)
    (box / "state/critical").write_text("")
    assert run(box, 0).returncode == 3
    assert run(box, 0).returncode == 4  # reminders from day 0
    assert run(box, 2).returncode == 4
    assert run(box, 3).returncode == 5


def test_packaging_only_updates_have_a_thirty_day_limit_with_an_alert(box):
    configure(box, candidate={"postgresql-common": "257build1.2"})
    assert run(box, 0).returncode == 3
    assert run(box, 27).returncode == 0
    assert run(box, 28).returncode == 4
    assert run(box, 30).returncode == 4
    assert run(box, 31).returncode == 5


def test_a_new_major_only_logs_a_line_and_never_alerts(box):
    configure(box, unpinned={"libpq5": "19.0-2.pgdg24.04+1", "postgresql-common": "297.pgdg24.04+1"})
    r = run(box, 0)
    assert r.returncode == 0 and (box / "state/first-seen").read_text() == ""
    assert "new major or packaging origin available, NOT installed: libpq5 19.0-2.pgdg24.04+1 (pinned candidate 18.7-1.pgdg24.04+2)" in r.stdout
    assert "postgresql-common 297.pgdg24.04+1" in r.stdout
    assert run(box, 400).returncode == 0  # no deadline, however old


def test_a_pending_restart_of_postgresql_or_a_hyperchat_unit_counts_and_other_units_do_not(box):
    configure(box, nr="NEEDRESTART-SVC: dbus.service\nNEEDRESTART-SVC: hyperchat-api.service\nNEEDRESTART-SVC: postgresql@17-hyperchat_dev.service\n"
                      "NEEDRESTART-SVC: systemd-logind.service\n")
    r = run(box, 0)
    assert r.returncode == 3
    assert "restart pending (outdated libraries): hyperchat-api.service" in r.stdout
    assert "restart pending (outdated libraries): postgresql@17-hyperchat_dev.service" in r.stdout
    assert "dbus" not in r.stdout and "logind" not in r.stdout
    assert run(box, 8).returncode == 5


@pytest.mark.parametrize("env", [{"FAKE_NR_FAIL": "1"}])
def test_a_failing_needrestart_is_exit_2_not_a_silent_pass(box, env):
    configure(box)
    r = run(box, 0, **env)
    assert r.returncode == 2 and "CANNOT CHECK" in r.stdout


def test_a_missing_candidate_is_exit_2(box):
    configure(box)
    (box / "pinned").write_text(policy(INSTALLED, {"postgresql-17": "(none)"}))
    assert run(box, 0).returncode == 2


def test_needrestart_is_only_ever_called_in_list_mode(box):
    configure(box, **MINOR)
    run(box, 0)
    assert "UNEXPECTED ARGS" not in (box / "log").read_text()
    text = CHECK.read_text(encoding="utf-8")
    assert "needrestart -b -r l" in text and not re.search(r"needrestart[^\n]*-r\s+[aiA]", text)


def test_the_check_has_no_command_that_installs_or_restarts():
    text = re.sub(r"(?m)^\s*#.*$", "", CHECK.read_text(encoding="utf-8"))
    for forbidden in ("apt-get", "apt install", "dpkg -i", "dpkg --install", "systemctl", "pg_ctl", "pg_ctlcluster", "service ",
                      "curl", "wget", "unattended-upgrade", "reboot", "shutdown"):
        assert forbidden not in text, forbidden


def test_service_alerts_through_the_existing_unit_and_has_no_network():
    svc = (DIR / "hyperchat-dev-pgcheck.service").read_text(encoding="utf-8")
    assert "OnFailure=hyperchat-dev-pgcheck-alert.service" in svc and "offsite-alert" not in svc.replace("off-site alert", "")
    assert "ExecStart=/usr/local/sbin/hyperchat-pg-update-check" in svc
    assert "StateDirectory=hyperchat-pgcheck" in svc and "RestrictAddressFamilies=AF_UNIX" in svc
    for line in ("NoNewPrivileges=yes", "ProtectSystem=strict", "PrivateTmp=yes", "ProtectHome=yes"):
        assert line in svc
    assert "Restart=" not in svc and "ExecStartPost" not in svc


def test_timer_runs_daily_after_the_apt_daily_upgrade_window():
    timer = (DIR / "hyperchat-dev-pgcheck.timer").read_text(encoding="utf-8")
    assert "OnCalendar=*-*-* 07:30:00 UTC" in timer and "Persistent=true" in timer
    assert "Unit=hyperchat-dev-pgcheck.service" in timer and "WantedBy=timers.target" in timer


def test_blacklist_and_pin_say_what_the_policy_needs():
    hold = (DIR / "53hyperchat-pg-hold").read_text(encoding="utf-8")
    assert re.findall(r'^\s*"([^"]+)";', hold, re.M) == ["postgresql-.*", "libpq5", "libpq-dev"]
    assert "Allowed-Origins" not in re.sub(r"(?m)^//.*$", "", hold)  # never widened here
    pin = (DIR / "hyperchat-pg-pin").read_text(encoding="utf-8")
    body = re.sub(r"(?m)^#.*$", "", pin).split()
    assert body.count("990") == 2
    assert "Package: libpq5\nPin: version 18.*\nPin-Priority: 990" in pin
    assert "Package: postgresql-common postgresql-client-common\nPin: version 257*\nPin-Priority: 990" in pin


@pytest.mark.skipif(not shutil.which("perl"), reason="needs perl")
def test_needrestart_line_excludes_postgresql_units_and_nothing_else(tmp_path):
    conf = DIR / "hyperchat-postgresql.needrestart.conf"
    script = ("use strict; our %nrconf; $nrconf{override_rc} = { qr(^dbus) => 0 }; do $ARGV[0]; die $@ if $@; "
              "for my $u (@ARGV[1..$#ARGV]) { my $hit = 0; for my $re (keys %{$nrconf{override_rc}}) { $hit = 1 if $u =~ $re } print \"$u=$hit\\n\"; }")
    units = ["postgresql@17-hyperchat_dev.service", "postgresql.service", "hyperchat-api.service", "nginx.service", "postgres-exporter.service"]
    r = subprocess.run(["perl", "-e", script, str(conf), *units], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    got = dict(line.split("=") for line in r.stdout.split())
    assert got == {"postgresql@17-hyperchat_dev.service": "1", "postgresql.service": "1", "hyperchat-api.service": "0",
                   "nginx.service": "0", "postgres-exporter.service": "0"}


FILLER = 3_000_000  # bytes of unrelated output after the answer: more than any pipe buffer


@pytest.mark.parametrize("shell", [["bash"], ["bash", "-o", "pipefail"]])
def test_a_producer_writing_megabytes_cannot_break_the_check_even_under_pipefail(box, shell):
    """03-pin of the install kit exited 141 on the real host: an early-exit consumer (awk exit, grep -q) behind a pipe under
    pipefail kills a producer that writes more than a pipe buffer. The check reads apt-cache and needrestart through
    pipes and here-strings; with 3 MB of filler after the answer it must give the same result, also under pipefail."""
    configure(box, **MINOR, nr="NEEDRESTART-SVC: hyperchat-api.service\n")
    for tool, answer in (("apt-cache", "pinned"), ("needrestart", "nr")):
        (box / "bin" / tool).write_text(f'#!/bin/bash\n{"case \"$*\" in *preferences=/dev/null*) cat \"$FAKE_UNPINNED\";; *) cat \"$FAKE_PINNED\";; esac" if tool == "apt-cache" else "cat \"$FAKE_NR\""}\n'
                                        f'head -c {FILLER} /dev/zero | tr "\0" "x"; echo\n')
    env = {"PATH": f"{box / 'bin'}:/usr/bin:/bin", "STATE_DIRECTORY": str(box / "state"), "HYPERCHAT_PGCHECK_NOW": str(T0),
           "FAKE_INSTALLED": str(box / "installed"), "FAKE_PINNED": str(box / "pinned"), "FAKE_UNPINNED": str(box / "unpinned"),
           "FAKE_NR": str(box / "nr"), "FAKE_LOG": str(box / "log")}
    r = subprocess.run([*shell, str(CHECK)], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 3, r.stdout + r.stderr  # first detection of the pending minor and of the pending restart
    assert "update pending: postgresql-17" in r.stdout and "restart pending (outdated libraries): hyperchat-api.service" in r.stdout
