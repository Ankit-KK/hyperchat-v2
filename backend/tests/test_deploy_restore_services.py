"""deploy/tools/restore-services.sh: the services stay down and locked during a database restore. Every case runs in its
own directory with stand-ins for systemctl, ss, journalctl and curl that share one small model of a host, so no real
unit, journal or server is touched. The model knows what the script relies on: a drop-in counts once it is loaded, a
loaded assertion refuses the start of a unit at rest, `Restart=always` starts a killed service again, `ExecCondition=` is
asked at every start of a service, a service brings up its socket, `disable` reloads by itself. `sleep` moves the model's
clock on instead of waiting, and `date` and the journal read that clock. The runbook's commands for a host without the
script run against the same host. It is a model: what systemd does is shown on a host."""

import itertools
import json
import marshal
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy/tools/restore-services.sh"
UNITS_DIR = ROOT / "deploy/systemd"
NO_DATABASE = {f"{u}-{app}" for u in ("hyperchat", "hyperchat-prod") for app in ("web", "admin", "agency")}  # Node: API calls only
needs_bash = pytest.mark.skipif(shutil.which("bash") is None or os.name == "nt", reason="needs a POSIX bash")

STAND_IN = r'''
import marshal, os, sys, time
home = os.path.dirname(os.path.abspath(__file__))
model = home + "/model"
with open(model, "rb") as f:
    m = marshal.load(f)  # not json: this starts thousands of times
now = time.time() + int(open(home + "/clock").read())
name, *args = sys.argv[1:]
m["log"].append(" ".join([name, *args]))
units, faults, code = m["units"], m["faults"], 0
LOCK = "AssertPathExists=/nonexistent/database-restore"

def lock_file(u):
    return f"{home}/root/etc/systemd/system/{u}.d/restore-lock.conf"

def disk(u):
    return open(lock_file(u)).read() if os.path.isfile(lock_file(u)) else ""

def reload():
    for u in units:
        units[u]["loaded"] = disk(u)

def conditions(u):  # an empty line in a later file clears the earlier ones
    found = []
    for line in (units[u]["text"] + "\n" + units[u]["loaded"] + "\n" + units[u].get("later", "")).splitlines():
        if line.startswith("ExecCondition="):
            found = [*found, line[14:]] if line[14:] else []
    return found

def success_codes(u):  # what counts as success next to 0
    lines = (units[u]["text"] + "\n" + units[u].get("later", "")).splitlines()
    return " ".join(line[18:] for line in lines if line.startswith("SuccessExitStatus="))

def start(u, restart=False):
    unit = units[u]
    if (LOCK in unit["loaded"] and not restart) or f"start {u}" in faults:
        m["journal"].append([now, f"{u}: Starting requested but asserts failed."])
        return 1
    if u.endswith("-api.service") and u.replace(".service", ".socket") in units and start(u.replace(".service", ".socket"), restart):
        return 1
    if "/bin/false" in conditions(u) and "1" not in success_codes(u).split():
        m["journal"].append([now, f"Starting {u}..."])
        unit["active"] = "inactive"  # skipped, not failed: Restart= does not try again
        return 0
    if unit["active"] != "active":
        m["journal"].append([now, ("Listening on " if u.endswith(".socket") else "Started ") + u + "."])
    unit["active"] = "active"
    return 0

def out(lines):
    if "short answer" in faults and len(lines) > 1:
        lines = lines[:-1]
    print("\n".join(lines))

if name == "systemctl":
    verb = args[0]
    names = [a for a in args[1:] if not a.startswith("-") and a not in ("LoadState", "NeedDaemonReload", "ExecCondition", "SuccessExitStatus")]
    if f"{verb}" in faults:
        code = 1
    elif verb == "show" and "LoadState" in args:
        print("\n\n".join(units[u]["load"] if u in units else "not-found" for u in names))
    elif verb == "show" and "ExecCondition" in args:  # nothing at all for a unit without one
        for c in conditions(names[0]):
            print(f"ExecCondition={{ path={c.lstrip('-')} ; argv[]={c.lstrip('-')} ; ignore_errors={'yes' if c[0] == '-' else 'no'} ; "
                  "start_time=[n/a] ; stop_time=[n/a] ; pid=0 ; code=(null) ; status=0/0 }")
        if "SuccessExitStatus" in args and "no codes" not in faults:  # always a line, also for a unit without any
            print("SuccessExitStatus=" + success_codes(names[0]))
    elif verb == "show":
        print("\n\n".join("no" if units[u]["loaded"] == disk(u) else "yes" for u in names))
    elif verb == "cat":
        for u in names:
            print("# /etc/systemd/system/" + u + "\n" + units[u]["text"])
            if units[u]["loaded"] and not disk(u):
                code = 1
            elif units[u]["loaded"]:
                print("\n# " + lock_file(u) + "\n" + disk(u))
            print(units[u].get("later", ""))
    elif verb == "daemon-reload":
        reload()
    elif verb == "is-active":
        out([units[u]["active"] for u in names])
        code = 0 if all(units[u]["active"] == "active" for u in names) else 3
    elif verb == "is-enabled":
        out([units[u]["enabled"] for u in names])
        code = 0 if all(units[u]["enabled"] in ("enabled", "static") for u in names) else 1
    elif verb == "start":
        code = max(start(u) for u in names)
    elif verb == "stop":
        for u in names:
            if units[u]["active"] != "failed" and f"stop {u}" not in faults:
                units[u]["active"] = "inactive"
    elif verb in ("enable", "disable"):
        for u in names:
            if units[u]["enabled"] != "static":
                units[u]["enabled"] = verb + "d"
        with open(home + "/synced", "a") as f:
            f.write(verb + "\n")  # what a later sync has to cover
        reload()
    else:
        code = 9
elif name == "happens":  # what no command asked for
    for what in args:
        for u in units:
            active = units[u]["active"]
            if what == "kill" and active == "active" and u.endswith(".service"):  # its main process
                units[u]["active"] = "activating" if "\nRestart=always" in units[u]["text"] else "failed"
            elif what == "restart" and active == "activating":  # RestartSec= has passed
                start(u, restart=True)
            elif active == "active" and u.endswith("." + what):  # a request to an open socket, or a running timer is due
                start(u.replace("." + what, ".service"))
elif name == "ss":
    api = next(u for u in units if u.endswith("-api.service"))
    sock = api.replace(".service", ".socket")
    if "-xlH" in args:
        print("u_str LISTEN 0 4096 /run/other.sock 1 * 0")
        if sock in units and units[sock]["active"] == "active":
            print(f"u_str LISTEN 0 4096 /run/{sock.replace('.socket', '.sock')} 2 * 0")
    elif units[api]["active"] == "active":
        print("LISTEN 0 2048 127.0.0.1:8000 0.0.0.0:*")
elif name == "journalctl":
    if "journalctl" in faults:
        code = 1
    elif "short-unix" in args:
        for at, text in [[m["oldest"], "first line"], *m["journal"]]:
            print(f"{at:.6f} host systemd[1]: {text}")
    else:
        since = float(args[args.index("--since") + 1][1:])
        print("\n".join(text for at, text in m["journal"] if at >= since and "-api." in text))
elif name == "sudo":
    names = [u for u in units if units[u]["active"] == "active" and u.endswith(("-api.service", "-stepup.service"))]
    if "psql" in faults:
        code = 2
    elif "pg_stat_activity" in args[-1]:
        print("\n".join(f"hyperchat_{'app' if '-api' in u else 'stepup'} {m['opens']}" for u in names))
    else:
        import re
        oid, limit = m["databases"].get(re.search(r"datname = '(\w+)'", args[-1])[1], [None, 0])
        print(oid if limit not in (0, -2) else "")
elif name == "curl":
    if "slow" in faults:
        open(home + "/asked", "w").close()
        time.sleep(2)
    api = next(u for u in units if u.endswith("-api.service"))
    if units[api]["active"] != "active":
        code = 7
    else:
        import json
        print(json.dumps({"status": "ok", "release": "abc", "database": {"label": "x", "status": m["database"]}}))
with open(model, "wb") as f:
    marshal.dump(m, f)
sys.exit(code)
'''


def shipped(prefix: str) -> list[str]:
    """The units of deploy/systemd for one environment that can open the database."""
    names = [f.name for f in UNITS_DIR.iterdir() if f.is_file() and f.suffix in (".service", ".socket", ".timer")]
    return sorted(n for n in names if n.startswith(prefix + "-") and n.rsplit(".", 1)[0] not in NO_DATABASE
                  and (prefix == "hyperchat-prod" or not n.startswith("hyperchat-prod-")))


OID = 16500  # the restored database


class Host:
    def __init__(self, tmp: Path, env: str = "dev", layout: str = "socket") -> None:
        self.home, self.env, self.u = tmp, env, "hyperchat" if env == "dev" else "hyperchat-prod"
        for target in ("multi-user", "sockets", "timers"):  # where `systemctl enable` puts its links
            (tmp / f"root/etc/systemd/system/{target}.target.wants").mkdir(parents=True)
        (tmp / "stand_in.py").write_text(STAND_IN)
        (tmp / "bin").mkdir()
        for name in ("systemctl", "ss", "journalctl", "curl", "sudo"):
            self._tool(name, f'exec "{sys.executable}" -S -E -B "{tmp / "stand_in.py"}" {name} "$@"')
        for name in ("install", "ln", "mv", "rm"):  # the real ones, only counted
            self._tool(name, f'exec "{shutil.which(name)}" "$@"')
        # a failing disk is told only with -d: not every `sync` reports it for a plain call
        self._tool("sync", f'echo "$*" >> "{tmp / "synced"}"\n[ ! -e "{tmp / "lost_power"}" ] || kill -s KILL 0\n'
                           f'[ ! -e "{tmp / "bad_disk"}" ] || [ "$1" != -d ] || exit 1\n'
                           f'exec "{shutil.which("sync")}" "$@"')
        self._tool("python3", f'exec "{sys.executable}" "$@"')
        clock, date = tmp / "clock", shutil.which("date")
        clock.write_text("0\n")
        self._tool("sleep", f'echo $(( $(<"{clock}") + $1 )) > "{clock}"', counted=False)
        self._tool("date", f'[ "$*" = +%s ] || exec "{date}" "$@"\necho $(( $("{date}" +%s) + $(<"{clock}") ))', counted=False)
        self.record, self.stopped = (tmp / "root/var/lib/hyperchat-restore" / f"{env}.{x}" for x in ("enabled", "stopped"))
        name = "hyperchat_dev" if env == "dev" else "hyperchat"
        for path, user in ((f"{self.u}/api.env", "USER=hyperchat_app"), (f"{self.u}-stepup/stepup.env", "STEPUP_USER=hyperchat_stepup")):
            f = tmp / "root/etc" / path
            f.parent.mkdir()
            f.write_text(f"HYPERCHAT_DB_HOST=/var/run/postgresql\nHYPERCHAT_DB_PORT=5433\nHYPERCHAT_DB_NAME={name}\n"
                         f"HYPERCHAT_DB_{user}\nHYPERCHAT_AUTH_SECRET=never-printed\n")
        units = {}
        for n in shipped(self.u):
            text = (UNITS_DIR / n).read_text(encoding="utf-8")
            units[n] = {"load": "loaded", "text": text, "loaded": "",
                        "enabled": "enabled" if "[Install]" in text else "static",
                        "active": "inactive" if n.endswith(".service") and "[Install]" not in text else "active"}
        if layout == "port":
            del units[f"{self.u}-api.socket"]
            units[f"{self.u}-api.service"]["text"] = (
                "[Service]\nEnvironmentFile=/etc/hyperchat/api.env\nExecStart=/venv/bin/uvicorn app.main:app \\\n    --host 127.0.0.1 --port 8000 --workers 2\nRestart=always\n")
        now = self.now()
        self.model = {"units": units, "faults": [], "log": [], "journal": [[now - 60, f"Started {self.u}-api.service."]],
                      "oldest": now - 3600, "database": "ok", "databases": {name: [OID, -1]}, "opens": OID}

    def now(self) -> float:
        return time.time() + int((self.home / "clock").read_text())

    def _tool(self, name: str, body: str, counted: bool = True) -> None:
        count = (f'n=$(( $(<"{self.home}/count") + 1 )); echo $n > "{self.home}/count"\n'  # `kill_at`: end the whole run here
                 f'[ "$n" != "$(<"{self.home}/kill_at")" ] || kill -s "$(<"{self.home}/kill_with")" 0\n')
        for f in ("count", "kill_at", "kill_with"):
            (self.home / f).write_text("0\n")
        (self.home / "bin" / name).write_text(f"#!{shutil.which('bash')}\n{count if counted else ''}{body}\n", newline="\n")
        (self.home / "bin" / name).chmod(0o755)

    @property
    def model(self) -> dict:
        return marshal.loads((self.home / "model").read_bytes())

    @model.setter
    def model(self, value: dict) -> None:
        (self.home / "model").write_bytes(marshal.dumps(value))

    def set(self, **changes) -> None:
        self.model = {**self.model, **changes}

    def unit(self, name: str, **changes) -> None:
        m = self.model
        m["units"][f"{self.u}-{name}"].update(changes)
        self.model = m

    def lock_file(self, name: str) -> Path:
        return self.home / "root/etc/systemd/system" / f"{self.u}-{name}.d/restore-lock.conf"

    def shell(self, *command: str, kill_at: int = 0, kill_with: str = "KILL", term_at_health: bool = False) -> tuple[int, str]:
        env = {**os.environ, "PATH": f"{self.home / 'bin'}{os.pathsep}{os.environ['PATH']}",
               "HYPERCHAT_RESTORE_PREFIX": str(self.home / "root")}
        (self.home / "count").write_text("0\n")
        (self.home / "kill_at").write_text(f"{kill_at}\n")
        (self.home / "kill_with").write_text(f"{kill_with}\n")
        r = subprocess.Popen([shutil.which("bash"), *command], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             env=env, start_new_session=True)
        if term_at_health:
            while not (self.home / "asked").exists() and r.poll() is None:
                time.sleep(0.05)
            r.send_signal(signal.SIGTERM)
        out = r.communicate(timeout=120)[0]
        assert "never-printed" not in out
        return r.returncode, out

    def run(self, *args: str, **how) -> tuple[int, str]:
        return self.shell(str(SCRIPT), *args, **how)

    def do(self, mode: str, *args, **how) -> tuple[int, str]:
        return self.run(self.env, mode, *map(str, args or ([OID] if mode == "start" else [])), **how)

    def listed(self) -> list[str]:
        return sorted(x.removeprefix("enabled ") for x in self.record.read_text().splitlines())

    def enabled(self) -> list[str]:
        return sorted(n for n, u in self.model["units"].items() if u["enabled"] == "enabled")

    def save(self) -> tuple:
        copy = self.home / f"saved-{time.time_ns()}"
        shutil.copytree(self.home / "root", copy)
        return self.model, copy

    def back(self, saved: tuple) -> None:
        shutil.rmtree(self.home / "root")
        shutil.copytree(saved[1], self.home / "root")
        self.model = saved[0]

    def systemctl(self, *args: str, name: str = "systemctl") -> int:
        return subprocess.run([sys.executable, "-B", str(self.home / "stand_in.py"), name, *args],
                              capture_output=True).returncode

    def happens(self, *args: str) -> None:
        assert self.systemctl(*args, name="happens") == 0

    def crash(self) -> None:
        """Every running service is killed; then the restarts, a request to each open socket and each running timer."""
        self.happens("kill", "restart", "socket", "timer")

    def running(self) -> list[str]:
        return sorted(n for n, u in self.model["units"].items() if n.endswith(".service") and u["active"] != "inactive")

    def log(self) -> list[str]:
        m = self.model
        self.model = {**m, "log": []}
        return m["log"]

    def down(self) -> bool:
        units = self.model["units"].values()
        return all(u["active"] in ("inactive", "failed") and u["enabled"] in ("disabled", "static") for u in units)


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


@needs_bash
@pytest.mark.parametrize("env", ["dev", "prod"])
def test_stop_records_locks_stops_disables_and_check_agrees(tmp_path, env):
    h = Host(tmp_path, env)
    was = h.enabled()
    code, out = h.do("stop")
    assert code == 0 and "LOCKED" in out and "FAIL" not in out, out
    assert h.down() and h.listed() == was and re.fullmatch(r"stopped \d+\n", h.stopped.read_text())
    assert h.record.stat().st_mode & 0o777 == 0o600 and h.record.parent.stat().st_mode & 0o777 == 0o700
    for unit, u in h.model["units"].items():
        assert h.systemctl("start", unit) == 1, unit
        service = ["[Service]", "ExecCondition=/bin/false"] if unit.endswith(".service") else []  # it exists only there
        assert u["loaded"].splitlines() == ["[Unit]", "AssertPathExists=/nonexistent/database-restore", *service], unit
    before, files = h.model, sorted(str(p) for p in (tmp_path / "root").rglob("*"))
    code, out = h.do("check")
    after = h.model
    assert code == 0 and "LOCKED" in out, out
    assert {**before, "log": 0} == {**after, "log": 0} and files == sorted(str(p) for p in (tmp_path / "root").rglob("*"))
    changing = re.compile(r"systemctl (start|stop|restart|enable|disable|mask|daemon-reload|reset-failed)")
    asked = after["log"][len(before["log"]):]
    assert asked and not any(changing.match(x) for x in asked)
    for command in asked:  # everything it ran is printed
        assert "+ " + command in out, command


@needs_bash
@pytest.mark.parametrize("env", ["dev", "prod"])
def test_a_service_killed_under_the_loaded_lock_stays_down(tmp_path, env):
    h = Host(tmp_path, env)
    fresh = h.model["units"]
    restarting = [n for n, u in fresh.items() if "\nRestart=always" in u["text"]]
    assert sorted(restarting) == sorted(f"{h.u}-{n}.service" for n in ("api", "stepup", "worker", "alert-delivery"))
    h.happens("kill")
    waiting = h.model["units"]
    assert all(waiting[n]["active"] == "activating" for n in restarting)
    h.happens("restart")
    assert all(h.model["units"][n]["active"] == "active" for n in restarting)  # without the lock they come back
    assert h.do("stop")[0] == 0
    down = h.model["units"]
    for before in (fresh, waiting):  # running, or already waiting for its restart, when the lock was loaded
        h.set(units={n: {**u, "loaded": down[n]["loaded"]} for n, u in before.items()})
        h.crash()
        assert h.running() == []
        assert h.model["units"][f"{h.u}-cleanup.timer"]["active"] == "active"  # the timers and sockets were not stopped
        code, out = h.do("check")
        assert code == 1 and "\nLOCKED" not in out, out
        h.do("stop")
        assert h.model["units"] == down and h.do("check")[0] == 0


@needs_bash
def test_check_without_a_stop_fails(host):
    code, out = host.do("check")
    assert code == 1 and "no complete stop is recorded" in out and "NOT LOCKED" in out and not host.record.parent.exists()


def lose_lock(h, unit="api.service"):
    h.lock_file(unit).unlink()
    h.systemctl("daemon-reload")


UNIT_ONLY = "[Unit]\nAssertPathExists=/nonexistent/database-restore\n"


def lose_condition(h):
    h.lock_file("worker.service").write_text(UNIT_ONLY)
    h.systemctl("daemon-reload")


BREAKS = {
    "lock gone": (lose_lock, "api.service: lock is not on"),
    "worker's lock gone": (lambda h: lose_lock(h, "worker.service"), "worker.service: lock is not on"),
    "timer's lock gone": (lambda h: lose_lock(h, "cleanup.timer"), "cleanup.timer: lock is not on"),
    "lock file gone": (lambda h: h.lock_file("api.socket").unlink(), "cannot read hyperchat-api.socket"),
    "worker's lock file gone": (lambda h: h.lock_file("worker.service").unlink(), "cannot read the units"),
    "lock file changed": (lambda h: h.lock_file("api.socket").write_text("[Unit]\n"), "daemon-reload"),
    "assertions cleared": (lambda h: h.unit("api.service", later="[Unit]\nAssertPathExists="), "clears the lock"),
    "condition cleared": (lambda h: h.unit("worker.service", later="[Service]\nExecCondition="), "clears the lock"),
    "worker's condition missing": (lose_condition, "worker.service: lock is not on"),
    "worker's condition not loaded": (lambda h: h.unit("worker.service", loaded=UNIT_ONLY), "worker.service: lock is not on"),
    "worker's condition may fail": (lambda h: h.unit("worker.service", later="[Service]\nExecCondition=\nExecCondition=-/bin/false"),
                                    "worker.service: lock is not on"),
    "worker's condition counts as success": (lambda h: h.unit("worker.service", later="[Service]\nSuccessExitStatus=1"),
                                             "worker.service: lock is not on"),
    "worker's condition counts as success too": (lambda h: h.unit("worker.service", later="[Service]\nSuccessExitStatus=143 1 SIGTERM"),
                                                 "worker.service: lock is not on"),
    "success codes not told": (lambda h: h.set(faults=["no codes"]), "worker.service: lock is not on"),
    "worker runs": (lambda h: h.unit("worker.service", active="active"), "hyperchat-worker.service is active"),
    "timer runs": (lambda h: h.unit("cleanup.timer", active="active"), "hyperchat-cleanup.timer is active"),
    "verifier runs": (lambda h: h.unit("stepup.socket", active="active"), "hyperchat-stepup.socket is active"),
    "restarting": (lambda h: h.unit("worker.service", active="activating"), "worker.service is activating"),
    "timer enabled": (lambda h: h.unit("cleanup.timer", enabled="enabled"), "hyperchat-cleanup.timer is enabled"),
    "enabled until reboot": (lambda h: h.unit("worker.service", enabled="enabled-runtime"), "is enabled-runtime"),
    "failed since": (lambda h: h.unit("worker.service", active="failed"), "is failed, and was not at the stop"),
    "API ran in between": (lambda h: h.set(journal=[[h.now() + 5, "Started hyperchat-api.service."]]),
                           "the API was started after the stop"),
    "socket opened in between": (lambda h: h.set(journal=[[h.now() + 5, "Listening on hyperchat-api.socket."]]),
                                 "the API was started after the stop"),
    "journal too short": (lambda h: h.set(oldest=h.now() + 5, journal=[]), "does not reach back"),
    "journal unreadable": (lambda h: h.set(faults=["journalctl"]), "cannot read the API's journal"),
    "no answer at all": (lambda h: h.set(faults=["is-active"]), "did not answer for each"),
    "list gone": (lambda h: h.record.unlink(), "missing or damaged"),
    "stop time gone": (lambda h: h.stopped.unlink(), "no complete stop is recorded"),
}
LATER_FILE = {"assertions cleared", "condition cleared", "worker's condition may fail", "worker's condition counts as success",
              "worker's condition counts as success too"}  # not the script's: a person removes it
ONLY_THE_SCRIPT = {
    "an answer is missing": (lambda h: h.set(faults=["short answer"]), "did not answer for each"),
    "list damaged": (lambda h: h.record.write_text("enabled sshd.service\n"), "missing or damaged"),
}


def small(tmp_path) -> Host:
    """A host with the units that matter for the order only: quicker."""
    h = Host(tmp_path)
    keep = ("api.", "stepup.", "worker.", "cleanup.")
    h.set(units={n: u for n, u in h.model["units"].items() if n.removeprefix("hyperchat-").startswith(keep)})
    return h


@needs_bash
def test_check_fails_on_each_thing_that_no_longer_holds(tmp_path):
    h = small(tmp_path)
    assert h.do("stop")[0] == 0
    stopped = h.save()
    for name, (break_it, says) in {**BREAKS, **ONLY_THE_SCRIPT}.items():
        h.back(stopped)
        break_it(h)
        code, out = h.do("check")
        assert code == (2 if name == "lock file gone" else 1) and says in out and "\nLOCKED" not in out, name + out
        if name.startswith(("lock", "worker", "timer", "verifier", "assert", "condition")):  # `stop` repairs what it can
            code, out = h.do("stop")
            assert (code == 0) == (name not in LATER_FILE), name + out


@needs_bash
@pytest.mark.parametrize("fault, says", [("daemon-reload", "lock is not on"), ("stop hyperchat-worker.service", "is active"),
                                         ("disable", "is enabled")])
def test_a_failed_step_of_stop_is_a_failure_the_other_steps_still_run_and_a_second_stop_completes_it(host, fault, says):
    was = host.enabled()
    # `disable` reloads by itself: without that the lock is on disk only
    host.set(faults=[fault, "disable"] if fault == "daemon-reload" else [fault])
    code, out = host.do("stop")
    assert code == 1 and says in out and "NOT LOCKED" in out, out
    assert host.model["units"]["hyperchat-api.service"]["active"] == "inactive"
    assert host.model["units"]["hyperchat-rates.timer"]["active"] == "inactive"
    host.set(faults=[])
    code, out = host.do("stop")
    assert code == 0 and host.down() and host.listed() == was, out


@needs_bash
@pytest.mark.parametrize("change", ["no answer", "enabled-runtime"])
def test_without_a_complete_list_nothing_is_disabled_and_no_list_is_written(host, change):
    was = host.enabled()
    if change == "no answer":
        host.set(faults=["is-enabled"])
    else:
        host.unit("worker.service", enabled="enabled-runtime")
    before = {n: u["enabled"] for n, u in host.model["units"].items()}
    code, out = host.do("stop")
    assert code == 1 and "no list of the enabled units" in out and not host.record.exists(), out
    units = host.model["units"]
    assert {n: u["enabled"] for n, u in units.items()} == before
    assert all(u["active"] == "inactive" and u["loaded"] for u in units.values())  # locked and stopped all the same
    host.set(faults=[])
    host.unit("worker.service", enabled="enabled")
    assert host.do("stop")[0] == 0 and host.listed() == was


@needs_bash
def test_the_list_of_the_first_stop_is_never_changed_by_another(host):
    host.unit("rates.timer", enabled="disabled")
    was = host.enabled()
    assert host.do("stop")[0] == 0
    first = host.record.read_bytes(), host.record.stat().st_mtime_ns
    assert host.do("stop")[0] == 0
    host.unit("rates.timer", enabled="enabled")  # by hand, in between
    code, out = host.do("stop")
    assert code == 0 and "hyperchat-rates.timer is enabled now, but was not at the first stop" in out, out
    assert (host.record.read_bytes(), host.record.stat().st_mtime_ns) == first and host.listed() == was
    assert host.down()


@needs_bash
def test_a_unit_that_had_failed_at_the_stop_is_accepted_and_no_other(host):
    host.unit("paymonitor.service", active="failed")
    assert host.do("stop")[0] == 0 and "failed hyperchat-paymonitor.service" in host.stopped.read_text()
    assert host.do("check")[0] == 0
    host.unit("invscan.service", active="failed")
    code, out = host.do("check")
    assert code == 1 and "invscan.service is failed" in out and "paymonitor.service is failed" not in out


@needs_bash
def test_a_second_stop_says_that_the_api_ran_after_the_first(host):
    assert host.do("stop")[0] == 0
    host.set(journal=[[host.now(), "Started hyperchat-api.service."]])
    code, out = host.do("stop")
    assert code == 0 and "NOTE  the API was started after the earlier stop" in out, out


@needs_bash
@pytest.mark.parametrize("layout", ["socket", "port"])
def test_start_verifies_each_step_before_the_next_and_the_same_start_finishes_the_restore(tmp_path, layout):
    h = Host(tmp_path, layout=layout)
    api = "hyperchat-api.socket hyperchat-api.service" if layout == "socket" else "hyperchat-api.service"
    was = h.enabled()
    code, out = h.do("stop")
    assert code == 0 and h.lock_file("api.socket").exists() == (layout == "socket"), out
    h.log()
    code, out = h.do("start")
    assert code == 0 and "STARTED" in out and "FAIL" not in out and "COMPLETE" not in out, out
    h.crash()  # what was started has its automatic restart again
    assert h.running() == ["hyperchat-api.service", "hyperchat-stepup.service"]
    log = h.log()
    verifier = "hyperchat-stepup.socket hyperchat-stepup.service"
    curl = next(x for x in log if x.startswith("curl"))
    named, connected = (next(x for x in log if x.startswith("sudo") and w in x) for w in ("datallowconn", "pg_stat_activity"))
    order = [named, "systemctl daemon-reload", f"systemctl start {verifier}", f"systemctl start {api}", curl, connected,
             f"systemctl enable {verifier} {api}"]
    at = [log.index(x) for x in order]
    assert at == sorted(at) and "systemctl daemon-reload" in log[at[2]:at[3]]  # the API's lock goes only after the verifier runs
    up = sorted([*api.split(), *verifier.split()])
    assert sorted(n for n, u in h.model["units"].items() if u["active"] == "active") == up == h.enabled()
    rest = re.findall(r"^  systemctl enable --now (\S+)$", out, re.M)
    assert rest[:2] == ["hyperchat-worker.service", "hyperchat-cleanup.timer"] and sorted(rest + up) == was
    assert out.index("HYPERCHAT_MEDIA_CLEANUP_HOLD=true") < out.index("enable --now hyperchat-cleanup.timer")
    assert not list((tmp_path / "root").rglob("restore-lock.conf"))
    # again: verified, nothing changed, the list kept while units are missing
    before = h.model["units"]
    code, out = h.do("start")
    assert code == 0 and "STARTED" in out and re.findall(r"^  systemctl enable --now (\S+)$", out, re.M) == rest, out
    assert h.model["units"] == before and h.listed() == was
    for unit in rest:
        assert h.systemctl("enable", unit) == h.systemctl("start", unit) == 0
    for _ in range(2):
        code, out = h.do("start")
        assert code == 0 and "COMPLETE" in out and h.enabled() == was and not h.record.exists(), out
    assert h.do("start", OID + 1)[0] == 1  # another database than the running one


@needs_bash
def test_a_restore_given_up_after_a_start_still_has_the_first_list(host):
    was = host.enabled()
    for _ in range(2):
        assert host.do("stop")[0] == 0 and host.listed() == was
        assert host.do("start")[0] == 0


@needs_bash
def test_only_what_the_list_names_is_started_and_enabled(host):
    for unit in ("stepup.socket", "stepup.service"):
        host.unit(unit, active="inactive", enabled="disabled")
    assert host.do("stop")[0] == 0
    code, out = host.do("start")
    assert code == 0 and "stepup" not in "".join(re.findall(r"^\+ systemctl (?:start|enable) .*$", out, re.M)), out
    assert host.model["units"]["hyperchat-stepup.socket"]["active"] == "inactive"


@needs_bash
def test_nothing_starts_when_no_api_unit_is_on_the_list(host):
    m = host.model
    for unit in m["units"].values():
        unit["active"], unit["enabled"] = "inactive", "disabled" if unit["enabled"] == "enabled" else unit["enabled"]
    host.model = m
    code, out = host.do("stop")
    assert code == 0 and "nothing was enabled" in out and host.listed() == []
    code, out = host.do("start")
    assert code == 1 and "no API unit is on the list" in out and host.down() and host.do("check")[0] == 0


@needs_bash
@pytest.mark.parametrize("fault, says", [
    ({"database": "error"}, "the API or its database is not healthy"),
    ({"faults": ["start hyperchat-api.service"]}, "start the API"),
    ({"faults": ["start hyperchat-stepup.socket"]}, "start the verifier"),
    ({"faults": ["enable"]}, "enable the units"),
    ({"opens": 16400}, "a service is connected to another database"),
])
def test_a_failed_start_ends_locked_and_stopped_and_can_be_repeated(host, fault, says):
    assert host.do("stop")[0] == 0
    was = host.listed()
    host.set(**fault)
    code, out = host.do("start")
    assert code == 1 and f"START FAILED: {says}" in out and "is locked and stopped again" in out, out
    assert "\nSTARTED" not in out and host.down() and host.listed() == was
    assert host.do("check")[0] == 0
    host.set(faults=[], database="ok", opens=OID)
    assert host.do("start")[0] == 0


@needs_bash
def test_a_start_that_is_told_to_end_locks_and_stops_again(host):
    assert host.do("stop")[0] == 0
    host.set(faults=["slow"])
    code, out = host.do("start", term_at_health=True)
    assert code == 1 and "START FAILED: interrupted" in out and "is locked and stopped again" in out, out
    assert host.down() and host.do("check")[0] == 0


def wrong_name(h):
    f = h.home / "root/etc/hyperchat/api.env"
    f.write_text(f.read_text().replace("hyperchat_dev", "hyperchat_other"))


@needs_bash
@pytest.mark.parametrize("change", [
    lambda h: h.set(databases={"hyperchat_dev": [16400, -1]}),  # the switch was not made
    lambda h: h.set(databases={"hyperchat_dev": [OID, 0]}),  # closed
    lambda h: h.set(databases={}), lambda h: h.set(faults=["psql"]), wrong_name,
    lambda h: (h.home / "root/etc/hyperchat-stepup/stepup.env").unlink(),
    lambda h: h.unit("api.service", later="[Service]\nEnvironment=HYPERCHAT_DB_NAME=other"),
    lambda h: h.unit("api.service", later="[Service]\nEnvironmentFile=/etc/other.env"),
], ids=["not switched", "closed", "missing", "no answer", "other name", "no file", "set twice", "two files"])
def test_start_changes_nothing_unless_the_services_will_open_that_database(tmp_path, change):
    h = small(tmp_path)
    assert h.do("stop")[0] == 0
    change(h)
    before = h.model["units"]
    code, out = h.do("start")
    assert code == 1 and "would not open the database 16500" in out and h.model["units"] == before and h.down(), out


@needs_bash
def test_a_failed_reload_while_unlocking_is_not_reported_as_locked(host):
    assert host.do("stop")[0] == 0
    host.set(faults=["daemon-reload"])
    code, out = host.do("start")
    assert code == 1 and "NOT STARTED, AND NOT LOCKED" in out and host.down(), out


@needs_bash
def test_start_refuses_what_is_not_locked_and_changes_nothing(host):
    before = host.model
    code, out = host.do("start")
    assert code == 1 and "NOT STARTED" in out and host.model["units"] == before["units"]
    assert host.do("stop")[0] == 0
    host.unit("worker.service", active="active")
    before = host.model
    code, out = host.do("start")
    assert code == 1 and host.model["units"] == before["units"] and host.lock_file("api.service").is_file()


@needs_bash
@pytest.mark.parametrize("part", range(3))
@pytest.mark.parametrize("mode", ["stop", "start"])
def test_a_run_killed_before_any_of_its_commands_is_completed_by_the_next_stop(tmp_path, mode, part):
    """Killed with everything it runs, before its 1st, 2nd, ... command, until it gets through."""
    h = small(tmp_path)
    fresh, was = h.save(), h.enabled()
    assert h.do("stop")[0] == 0
    down = h.model["units"]
    begin = fresh if mode == "stop" else h.save()
    killed = 0
    for n in itertools.count(part + 1, 3):
        h.back(begin)
        code, out = h.do(mode, kill_at=n)
        if code != -signal.SIGKILL:
            assert code == 0, out
            break
        killed += 1
        if h.model["units"] != down:
            assert h.do("check")[0] in (1, 2), out  # half-way is never taken for locked
            loaded = [n for n, u in h.model["units"].items() if u["loaded"]]
            h.crash()
            assert not set(h.running()) & set(loaded), out
            if mode == "stop" and not loaded:  # nothing was locked or stopped yet
                assert f"{h.u}-worker.service" in h.running()
        code, again = h.do("stop")
        assert code == 0 and h.model["units"] == down and h.listed() == was, out + again
        if n % 5 == 0:
            assert h.do("start")[0] == 0
    assert killed >= 6


@needs_bash
def test_two_runs_at_once_are_refused(host):
    assert host.do("stop")[0] == 0
    with open(host.record.parent / "lock", "w") as f:
        import fcntl
        fcntl.flock(f, fcntl.LOCK_EX)
        for mode in ("stop", "start"):
            code, out = host.do(mode)
            assert code == 2 and "another run is at work" in out
        assert host.do("check")[0] == 0


@needs_bash
@pytest.mark.parametrize("args", [(), ("dev",), ("staging", "stop"), ("dev", "status"), ("dev", "stop", "now"), ("stop", "dev"),
                                  ("dev", "start"), ("dev", "start", "0"), ("dev", "start", "hyperchat"), ("dev", "check", "5")])
def test_an_unknown_environment_or_command_is_refused(host, args):
    code, out = host.run(*args)
    assert code == 2 and "usage" in out and host.log() == []


@needs_bash
@pytest.mark.parametrize("change", [
    {"text": "[Service]\nExecStart=/venv/bin/uvicorn app.main:app --port 9000\n"},
    {"text": "[Service]\n# --fd 3\nExecStart=/venv/bin/uvicorn app.main:app\n"},
    {"load": "masked"}, {"load": "error"},
])
@pytest.mark.parametrize("mode", ["stop", "check", "start"])
def test_an_unknown_listener_is_refused_before_anything_changes(host, change, mode):
    host.unit("api.service", **change)
    before = host.model["units"]
    code, out = host.do(mode)
    assert code == 2 and "REFUSED" in out and "nothing was changed" in out, out
    assert host.model["units"] == before and not host.record.parent.exists()


@needs_bash
def test_units_that_are_not_installed_or_masked(host):
    m = host.model
    for name in ("settlement-sync.timer", "settlement-sync.service", "worker.service"):
        del m["units"][f"hyperchat-{name}"]
    m["units"]["hyperchat-rates.timer"].update(load="masked", enabled="masked", active="active")  # masked while it ran
    host.model = m
    code, out = host.do("stop")
    assert code == 0 and "hyperchat-worker" not in host.record.read_text() and not host.lock_file("rates.timer").exists(), out
    assert host.model["units"]["hyperchat-rates.timer"]["active"] == "inactive"


# --- the runbook's commands for a host without the script

def by_hand(h: Host, commands: str, **how) -> tuple[int, str]:
    text = (ROOT / "docs/backup-recovery.md").read_text(encoding="utf-8")
    block = text.split("### Stopping and starting without the script", 1)[1].split("```bash\n", 1)[1].split("```", 1)[0]
    prod, dev = "U=hyperchat-prod; S=prod; PORT=8001   # DEV: ", "U=hyperchat; S=dev; PORT=8000"
    assert block.startswith(prod + dev + "\n")
    root = h.home / "root"
    for a, b in ((prod, ""), ("R=/var", f"R={root}/var"), ("E=/etc", f"E={root}/etc"), (" /etc/$U", f" {root}/etc/$U")):
        assert a in block
        block = block.replace(a, b)
    return h.shell("-c", block + commands, **how)


@needs_bash
def test_by_hand_stop_and_check_do_what_the_script_does_and_the_script_agrees(tmp_path):
    h = small(tmp_path)
    fresh, was = h.save(), h.enabled()
    assert h.do("stop")[0] == 0
    down = h.model["units"]
    h.back(fresh)
    code, out = by_hand(h, "check")
    assert code != 0 and "LOCKED" not in out.splitlines()
    for _ in range(2):
        code, out = by_hand(h, "stop_all; check")
        assert code == 0 and out.splitlines()[-1] == "LOCKED" and h.model["units"] == down and h.listed() == was, out
    assert h.do("check")[0] == 0
    stopped = h.save()
    for name, (break_it, _) in BREAKS.items():
        h.back(stopped)
        break_it(h)
        code, out = by_hand(h, "check && echo RESTORE")
        assert code != 0 and "FAIL" in out and "RESTORE" not in out, name + out
    h.back(fresh)
    h.set(faults=["is-enabled"])
    code, out = by_hand(h, "stop_all; check")
    assert code != 0 and "NO LIST" in out and not h.record.exists() and h.enabled() == was, out


@needs_bash
def test_by_hand_the_same_lock_holds_and_a_signal_does_not_end_the_stop_half_way(tmp_path):
    h = small(tmp_path)
    fresh, was = h.save(), h.enabled()
    assert h.do("stop")[0] == 0
    down = h.model["units"]
    h.back(fresh)
    assert by_hand(h, "stop_all; check")[1].splitlines()[-1] == "LOCKED"
    h.set(units={n: {**u, "loaded": down[n]["loaded"]} for n, u in fresh[0]["units"].items()})
    h.crash()
    assert h.running() == [] and by_hand(h, "check")[0] != 0
    pasted = 20  # the block itself asks for each unit once
    for n, sent in zip(itertools.count(pasted + 1, 4), itertools.cycle(["INT", "TERM", "HUP"])):
        h.back(fresh)
        by_hand(h, "stop_all", kill_at=n, kill_with=sent)
        reached = int((h.home / "count").read_text()) >= n
        code, out = by_hand(h, "check")
        assert code == 0 and out.splitlines()[-1] == "LOCKED" and h.model["units"] == down and h.listed() == was, f"{sent} at {n}: {out}"
        if not reached:
            break
    assert n > pasted + 12


@needs_bash
@pytest.mark.parametrize("way", ["script", "by hand"])
def test_other_success_codes_do_no_harm_and_locked_means_on_disk(tmp_path, way):
    h = small(tmp_path)
    h.unit("worker.service", later="[Service]\nSuccessExitStatus=11 143 SIGTERM")
    h.unit("cleanup.timer", active="inactive", enabled="disabled")  # locked as the enabled ones are

    def do(mode):
        code, out = h.do(mode) if way == "script" else by_hand(h, "stop_all; check" if mode == "stop" else mode)
        assert (code == 0) == bool(re.search("^LOCKED", out, re.M)), out
        return code == 0
    synced = tmp_path / "synced"
    system = h.lock_file("api.service").parents[1]
    locks = [system / f"{u}.d/restore-lock.conf" for u in h.model["units"]]
    assert do("stop") and do("check")
    assert "hyperchat-cleanup.timer" not in h.listed() and len(h.listed()) == 5
    told = set(synced.read_text().split("disable\n")[-1].split())  # after the last change
    assert "-d" in told and {str(p) for p in (system, *system.glob("*.wants"), *locks, *(f.parent for f in locks), h.record,
                                              h.record.parent, h.record.parents[1])} <= told
    for fault in ("bad_disk", "lost_power"):  # in a second stop, which writes the lock again: the first one's proof is over
        (tmp_path / fault).touch()
        assert not do("stop"), fault
        (tmp_path / fault).unlink()
        assert not do("check") and h.down(), fault
        assert do("stop") and do("check")


@needs_bash
def test_by_hand_start_has_the_scripts_order_and_ends_locked_when_anything_fails(tmp_path):
    h = small(tmp_path)
    was = h.enabled()
    assert h.do("stop")[0] == 0
    stopped, down = h.save(), h.model["units"]
    start = f"start {OID} || {{ stop_all; check; }}"
    for change in ({"databases": {"hyperchat_dev": [16400, -1]}}, {"databases": {"hyperchat_dev": [OID, 0]}}):
        h.set(**change)
        code, out = by_hand(h, f"start {OID}")
        assert code != 0 and "another database" in out and h.model["units"] == down, out
        h.back(stopped)
    for change in ({"database": "error"}, {"opens": 16400}, {"faults": ["start hyperchat-api.service"]}, {"faults": ["enable"]},
                   {"faults": ["start hyperchat-stepup.socket"]}):
        h.set(**change)
        code, out = by_hand(h, start)
        assert "STARTED." not in out and out.splitlines()[-1] == "LOCKED" and h.model["units"] == down, out
        h.back(stopped)
    h.log()
    code, out = by_hand(h, start)
    assert code == 0 and "STARTED." in out and h.listed() == was and not h.stopped.exists(), out
    log, verifier = h.log(), "hyperchat-stepup.socket hyperchat-stepup.service"
    api = "hyperchat-api.socket hyperchat-api.service"
    at = [log.index(x) for x in (next(x for x in log if "datallowconn" in x), "systemctl daemon-reload", f"systemctl start {verifier}",
                                 f"systemctl start {api}", next(x for x in log if x.startswith("curl")),
                                 next(x for x in log if "pg_stat_activity" in x), f"systemctl enable {verifier} {api}")]
    assert at == sorted(at) and "systemctl daemon-reload" in log[at[2]:at[3]]
    rest = re.findall(r"^  systemctl enable --now (\S+)$", out, re.M)
    assert rest == ["hyperchat-worker.service", "hyperchat-cleanup.timer"] and sorted(h.enabled() + rest) == was
    assert h.do("start")[0] == 0  # the script takes over


def test_by_hand_names_the_scripts_units_and_questions():
    text = (ROOT / "docs/backup-recovery.md").read_text(encoding="utf-8")
    block = text.split("### Stopping and starting without the script", 1)[1].split("```bash\n", 1)[1].split("```", 1)[0]
    script = SCRIPT.read_text(encoding="utf-8")
    units = block.split("for n in ", 1)[1].split(";", 1)[0].replace("\\", "").split()
    assert sorted(units) == sorted(set(re.findall(r'"\$U-([a-z-]+\.(?:socket|service|timer))"', script))) and len(units) == 20
    for same in ("AssertPathExists=/nonexistent/database-restore", "ExecCondition=/bin/false", "datallowconn AND datconnlimit NOT IN (0, -2)",
                 "SELECT DISTINCT format('%s %s', usename, datid) FROM pg_stat_activity WHERE usename LIKE 'hyperchat%' AND datid IS NOT NULL",
                 "^(Starting|Started|Listening on) ", "^(Assert[A-Za-z]*|ExecCondition)=[[:space:]]*$"):
        assert same in script and same in block, same


def test_the_script_covers_every_shipped_unit_that_opens_the_database():
    text = SCRIPT.read_text(encoding="utf-8")
    listed = set(re.findall(r'"\$U-([a-z-]+\.(?:socket|service|timer))"', text))
    for prefix in ("hyperchat", "hyperchat-prod"):
        mine = {n.removeprefix(prefix + "-") for n in shipped(prefix)}
        assert mine <= listed, f"not in restore-services.sh: {mine - listed}"
    assert listed == {n.removeprefix("hyperchat-") for n in shipped("hyperchat")}
    for name in NO_DATABASE:
        assert "HYPERCHAT_DB" not in (UNITS_DIR / f"{name}.service").read_text(encoding="utf-8")


def test_no_unit_brings_up_another_one_but_its_own_socket():
    """Only a typed command, an enabled unit at boot or a timer starts one of these units: no other unit pulls it in."""
    for f in UNITS_DIR.rglob("*"):
        if not f.is_file():
            continue
        for key, value in re.findall(r"^(Requires|Wants|BindsTo|Upholds|OnFailure|OnSuccess|Also|Unit|Service|Sockets)=(.*)$",
                                     f.read_text(encoding="utf-8"), re.M):
            for target in value.split():
                own = f.name.rsplit(".", 1)[0]
                assert not target.startswith("hyperchat") or target.rsplit(".", 1)[0] == own, f"{f.name}: {key}={value}"


def test_the_script_makes_no_network_call():
    text = "\n".join(x for x in SCRIPT.read_text(encoding="utf-8").splitlines() if not x.lstrip().startswith("#"))
    assert not re.search(r"\b(wget|nc|ssh|dig|git|apt\S*|pip)\b", text)
    calls = re.findall(r"curl [^\n]*", text)
    assert len(calls) == 2 and all("--noproxy '*'" in c and ("--unix-socket" in c or "http://127.0.0.1:" in c) for c in calls)
    # PostgreSQL only over this host's own socket, and only to read
    assert re.findall(r"psql [^\n]*", text) == ['psql -X -q -At -h /var/run/postgresql -p "$DB_PORT" -d postgres -c "$1"; }']
    asked = re.findall(r'^\s*postgres "([^\n]*)" \|\|$', text, re.M)
    assert len(asked) == 2 == len(re.findall(r'\bpostgres "', text)) and all(q.startswith("SELECT ") and ";" not in q for q in asked)


@needs_bash
def test_shell_lint():
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0
    if not shutil.which("shellcheck"):
        pytest.skip("no shellcheck here")
    r = subprocess.run(["shellcheck", "-S", "warning", str(SCRIPT)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


def test_the_health_check_wants_the_database_too():
    checker = ROOT / "deploy/tools/api_socket_health.py"

    def ready(body) -> bool:
        return subprocess.run([sys.executable, "-I", "-B", str(checker), "ready", json.dumps(body)]).returncode == 0
    assert ready({"status": "ok", "release": "abc", "database": {"label": "x", "status": "ok", "pools": {}}})
    for bad in ({"status": "ok"}, {"status": "ok", "database": "ok"}, {"status": "ok", "database": {"status": "error"}},
                {"status": "error", "database": {"status": "ok"}}, [], "ok"):
        assert not ready(bad), bad
