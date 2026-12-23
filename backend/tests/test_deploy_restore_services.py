"""deploy/tools/restore-services.sh: the services stay down and locked during a database restore. Every case runs in its
own directory with stand-ins for systemctl, ss, journalctl and curl that share one small model of a host, so no real
unit, journal or server is touched. The model knows what the script relies on: a drop-in counts once it is loaded, a
loaded assertion refuses a start, a service brings up its socket, `disable` reloads by itself."""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy/tools/restore-services.sh"
UNITS_DIR = ROOT / "deploy/systemd"
NO_DATABASE = {"hyperchat-web", "hyperchat-admin", "hyperchat-agency"}  # Node processes that only call the API
needs_bash = pytest.mark.skipif(shutil.which("bash") is None or os.name == "nt", reason="needs a POSIX bash")

STAND_IN = r'''
import json, sys, time
from pathlib import Path
home = Path(__file__).parent
model = home / "model.json"
m = json.loads(model.read_text())
name, *args = sys.argv[1:]
m["log"].append(" ".join([name, *args]))
units, faults, code = m["units"], m["faults"], 0
LOCK = "AssertPathExists=/nonexistent/database-restore"

def disk(u):
    f = home / "root/etc/systemd/system" / (u + ".d") / "restore-lock.conf"
    return f.read_text() if f.is_file() else ""

def reload():
    for u in units:
        units[u]["loaded"] = disk(u)

def start(u):
    unit = units[u]
    if LOCK in unit["loaded"] or f"start {u}" in faults:
        m["journal"].append([time.time(), f"{u}: Starting requested but asserts failed."])
        return 1
    if u.endswith("-api.service") and u.replace(".service", ".socket") in units and start(u.replace(".service", ".socket")):
        return 1
    if unit["active"] != "active":
        m["journal"].append([time.time(), ("Listening on " if u.endswith(".socket") else "Started ") + u + "."])
    unit["active"] = "active"
    return 0

def out(lines):
    if "short answer" in faults and len(lines) > 1:
        lines = lines[:-1]
    print("\n".join(lines))

if name == "systemctl":
    verb, names = args[0], [a for a in args[1:] if not a.startswith("-") and a not in ("LoadState", "NeedDaemonReload")]
    if f"{verb}" in faults:
        code = 1
    elif verb == "show" and "LoadState" in args:
        print("\n\n".join(units[u]["load"] if u in units else "not-found" for u in names))
    elif verb == "show":
        print("\n\n".join("no" if units[u]["loaded"] == disk(u) else "yes" for u in names))
    elif verb == "cat":
        for u in names:
            print("# /etc/systemd/system/" + u + "\n" + units[u]["text"])
            if units[u]["loaded"]:
                print("# drop-in\n" + (disk(u) or units[u]["loaded"]))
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
        reload()
    else:
        code = 9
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
elif name == "curl":
    api = next(u for u in units if u.endswith("-api.service"))
    if units[api]["active"] != "active":
        code = 7
    else:
        print(json.dumps({"status": "ok", "release": "abc", "database": {"label": "x", "status": m["database"]}}))
model.write_text(json.dumps(m))
sys.exit(code)
'''


def shipped(prefix: str) -> list[str]:
    """The units of deploy/systemd for one environment that can open the database."""
    names = [f.name for f in UNITS_DIR.iterdir() if f.is_file() and f.suffix in (".service", ".socket", ".timer")]
    return sorted(n for n in names if n.startswith(prefix + "-") and n.rsplit(".", 1)[0] not in NO_DATABASE
                  and (prefix == "hyperchat-prod" or not n.startswith("hyperchat-prod-")))


class Host:
    def __init__(self, tmp: Path, env: str = "dev", layout: str = "socket") -> None:
        self.home, self.env, self.u = tmp, env, "hyperchat" if env == "dev" else "hyperchat-prod"
        (tmp / "root/etc/systemd/system").mkdir(parents=True)
        (tmp / "stand_in.py").write_text(STAND_IN)
        (tmp / "bin").mkdir()
        for name in ("systemctl", "ss", "journalctl", "curl"):
            self._tool(name, f'exec "{sys.executable}" -B "{tmp / "stand_in.py"}" {name} "$@"')
        self._tool("python3", f'exec "{sys.executable}" "$@"')
        self.state = tmp / "root/var/lib/hyperchat-restore" / f"{env}.state"
        units = {}
        for n in shipped(self.u):
            text = (UNITS_DIR / n).read_text(encoding="utf-8")
            units[n] = {"load": "loaded", "text": text, "loaded": "",
                        "enabled": "enabled" if "[Install]" in text else "static",
                        "active": "inactive" if n.endswith(".service") and "[Install]" not in text else "active"}
        if layout == "port":
            del units[f"{self.u}-api.socket"]
            units[f"{self.u}-api.service"]["text"] = (
                "[Service]\nExecStart=/venv/bin/uvicorn app.main:app \\\n    --host 127.0.0.1 --port 8000 --workers 2\n")
        now = time.time()
        self.model = {"units": units, "faults": [], "log": [], "journal": [[now - 60, f"Started {self.u}-api.service."]],
                      "oldest": now - 3600, "database": "ok"}

    def _tool(self, name: str, body: str) -> None:
        (self.home / "bin" / name).write_text(f"#!/usr/bin/env bash\n{body}\n", newline="\n")
        (self.home / "bin" / name).chmod(0o755)

    @property
    def model(self) -> dict:
        return json.loads((self.home / "model.json").read_text())

    @model.setter
    def model(self, value: dict) -> None:
        (self.home / "model.json").write_text(json.dumps(value))

    def set(self, **changes) -> None:
        self.model = {**self.model, **changes}

    def unit(self, name: str, **changes) -> None:
        m = self.model
        m["units"][f"{self.u}-{name}"].update(changes)
        self.model = m

    def lock_file(self, name: str) -> Path:
        return self.home / "root/etc/systemd/system" / f"{self.u}-{name}.d/restore-lock.conf"

    def run(self, *args: str) -> tuple[int, str]:
        env = {**os.environ, "PATH": f"{self.home / 'bin'}{os.pathsep}{os.environ['PATH']}",
               "HYPERCHAT_RESTORE_PREFIX": str(self.home / "root")}
        r = subprocess.run([shutil.which("bash"), str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=120)
        return r.returncode, r.stdout + r.stderr

    def do(self, mode: str) -> tuple[int, str]:
        return self.run(self.env, mode)

    def systemctl(self, *args: str) -> int:
        return subprocess.run([sys.executable, "-B", str(self.home / "stand_in.py"), "systemctl", *args],
                              capture_output=True).returncode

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
def test_stop_locks_stops_disables_records_and_check_agrees(tmp_path, env):
    h = Host(tmp_path, env)
    was = sorted(n for n, u in h.model["units"].items() if u["enabled"] == "enabled")
    code, out = h.do("stop")
    assert code == 0 and "LOCKED" in out and "FAIL" not in out, out
    assert h.down() and h.lock_file("api.socket").is_file() and h.lock_file("api.service").is_file()
    lines = h.state.read_text().splitlines()
    assert sorted(x.split()[1] for x in lines if x.startswith("enabled ")) == was
    assert all(re.fullmatch(r"enabled hyperchat[a-z-]+\.(service|socket|timer)|stopped \d+", x) for x in lines), lines
    assert h.state.stat().st_mode & 0o777 == 0o600 and h.state.parent.stat().st_mode & 0o777 == 0o700
    for unit in ("api.service", "api.socket", "worker.service", "stepup.socket"):  # a typed start
        assert h.systemctl("start", f"{h.u}-{unit}") == (1 if "api" in unit else 0)
    h.systemctl("stop", f"{h.u}-worker.service", f"{h.u}-stepup.socket")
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
def test_check_without_a_stop_fails(host):
    code, out = host.do("check")
    assert code == 1 and "no stop is recorded" in out and "NOT LOCKED" in out


def lose_lock_on_disk(h):
    h.lock_file("api.socket").unlink()  # systemd still has it, and asks for a reload


def lose_lock(h):
    h.lock_file("api.service").unlink()
    h.systemctl("daemon-reload")


BREAKS = {
    "lock gone": (lose_lock, "api.service: lock is not on"),
    "lock file gone": (lose_lock_on_disk, "daemon-reload"),
    "worker started": (lambda h: h.systemctl("start", "hyperchat-worker.service"), "hyperchat-worker.service is active"),
    "timer started": (lambda h: h.systemctl("start", "hyperchat-cleanup.timer"), "hyperchat-cleanup.timer is active"),
    "verifier started": (lambda h: h.systemctl("start", "hyperchat-stepup.socket"), "hyperchat-stepup.socket is active"),
    "restarting": (lambda h: h.unit("alert-delivery.service", active="activating"), "alert-delivery.service is activating"),
    "timer enabled": (lambda h: h.unit("rates.timer", enabled="enabled"), "hyperchat-rates.timer is enabled"),
    "enabled until reboot": (lambda h: h.unit("worker.service", enabled="enabled-runtime"), "is enabled-runtime"),
    "failed since": (lambda h: h.unit("worker.service", active="failed"), "is failed, and was not at the stop"),
    "API ran in between": (lambda h: h.set(journal=[[time.time() + 5, "Started hyperchat-api.service."]]),
                           "the API was started after the stop"),
    "socket opened in between": (lambda h: h.set(journal=[[time.time() + 5, "Listening on hyperchat-api.socket."]]),
                                 "the API was started after the stop"),
    "journal too short": (lambda h: h.set(oldest=time.time() + 5, journal=[]), "does not reach back"),
    "journal unreadable": (lambda h: h.set(faults=["journalctl"]), "cannot read the API's journal"),
    "an answer is missing": (lambda h: h.set(faults=["short answer"]), "did not answer for each"),
    "no answer at all": (lambda h: h.set(faults=["is-active"]), "did not answer for each"),
    "state file gone": (lambda h: h.state.unlink(), "no stop is recorded"),
}


@needs_bash
@pytest.mark.parametrize("name", BREAKS)
def test_check_fails_on_each_thing_that_no_longer_holds(host, name):
    break_it, says = BREAKS[name]
    assert host.do("stop")[0] == 0
    break_it(host)
    code, out = host.do("check")
    assert code == 1 and says in out and "NOT LOCKED" in out and "\nLOCKED" not in out, out


@needs_bash
@pytest.mark.parametrize("fault, says", [("daemon-reload", "lock is not on"), ("stop hyperchat-worker.service", "is active"),
                                         ("disable", "is enabled")])
def test_a_failed_step_of_stop_is_a_failure_the_other_steps_still_run_and_a_second_stop_completes_it(host, fault, says):
    was = sorted(n for n, u in host.model["units"].items() if u["enabled"] == "enabled")
    host.set(faults=[fault])
    if fault == "daemon-reload":  # `disable` reloads by itself: without that the lock is on disk only
        host.set(faults=[fault, "disable"])
    code, out = host.do("stop")
    assert code == 1 and says in out and "NOT LOCKED" in out, out
    assert host.model["units"]["hyperchat-api.service"]["active"] == "inactive"
    assert host.model["units"]["hyperchat-rates.timer"]["active"] == "inactive"
    host.set(faults=[])
    code, out = host.do("stop")
    assert code == 0 and host.down(), out
    kept = [x.split()[1] for x in host.state.read_text().splitlines() if x.startswith("enabled ")]
    assert sorted(kept) == was  # what the first stop found, although all is disabled by now


@needs_bash
def test_a_unit_that_had_failed_at_the_stop_is_accepted_and_no_other(host):
    host.unit("paymonitor.service", active="failed")
    assert host.do("stop")[0] == 0 and "failed hyperchat-paymonitor.service" in host.state.read_text()
    assert host.do("check")[0] == 0
    host.unit("invscan.service", active="failed")
    code, out = host.do("check")
    assert code == 1 and "invscan.service is failed" in out and "paymonitor.service is failed" not in out


@needs_bash
def test_a_second_stop_says_that_the_api_ran_after_the_first(host):
    assert host.do("stop")[0] == 0
    host.set(journal=[[time.time(), "Started hyperchat-api.service."]])
    time.sleep(1.1)
    code, out = host.do("stop")
    assert code == 0 and "NOTE  the API was started after the earlier stop" in out, out


@needs_bash
@pytest.mark.parametrize("layout", ["socket", "port"])
def test_start_verifies_the_unlocking_the_start_and_the_database_before_it_enables(tmp_path, layout):
    h = Host(tmp_path, layout=layout)
    api = "hyperchat-api.socket hyperchat-api.service" if layout == "socket" else "hyperchat-api.service"
    code, out = h.do("stop")
    assert code == 0 and h.lock_file("api.socket").exists() == (layout == "socket"), out
    h.log()
    code, out = h.do("start")
    assert code == 0 and "STARTED" in out and "FAIL" not in out, out
    log = h.log()
    verifier = "hyperchat-stepup.socket hyperchat-stepup.service"
    curl = next(x for x in log if x.startswith("curl"))
    order = [f"systemctl start {verifier}", "systemctl daemon-reload", f"systemctl start {api}", curl,
             f"systemctl enable {api} {verifier}"]
    at = [log.index(x) for x in order]
    assert at == sorted(at) and not any(x.startswith("systemctl enable") for x in log[:log.index(curl)])
    units = h.model["units"]
    up = {*api.split(), *verifier.split()}
    assert {n for n, u in units.items() if u["active"] == "active"} == up
    assert {n for n, u in units.items() if u["enabled"] == "enabled"} == up
    rest = re.findall(r"^  systemctl enable --now (\S+)$", out, re.M)
    assert rest[:2] == ["hyperchat-worker.service", "hyperchat-cleanup.timer"] and "hyperchat-rates.timer" in rest
    assert out.index("HYPERCHAT_MEDIA_CLEANUP_HOLD=true") < out.index("enable --now hyperchat-cleanup.timer")
    assert not h.state.exists() and not list((tmp_path / "root").rglob("restore-lock.conf"))


@needs_bash
def test_a_new_server_has_nothing_enabled_and_starts_its_installed_verifier_and_api(host):
    m = host.model
    for unit in m["units"].values():
        unit["active"] = "inactive"
        unit["enabled"] = "disabled" if unit["enabled"] == "enabled" else unit["enabled"]
    host.model = {**m, "journal": []}
    assert host.do("stop")[0] == 0 and "enabled" not in host.state.read_text()
    code, out = host.do("start")
    assert code == 0 and "enable --now" not in out, out
    assert {n for n, u in host.model["units"].items() if u["active"] == "active"} == {
        "hyperchat-api.socket", "hyperchat-api.service", "hyperchat-stepup.socket", "hyperchat-stepup.service"}


@needs_bash
def test_a_verifier_that_was_not_enabled_is_left_alone(host):
    for unit in ("stepup.socket", "stepup.service"):
        host.unit(unit, active="inactive", enabled="disabled")
    assert host.do("stop")[0] == 0 and host.do("start")[0] == 0
    assert host.model["units"]["hyperchat-stepup.socket"]["active"] == "inactive"


@needs_bash
@pytest.mark.parametrize("fault, says", [
    ({"database": "error"}, "the API or its database is not healthy"),
    ({"faults": ["start hyperchat-api.service"]}, "start the API"),
    ({"faults": ["start hyperchat-stepup.socket"]}, "start the verifier"),
    ({"faults": ["enable"]}, "enable the units"),
])
def test_a_failed_start_ends_locked_and_stopped_and_can_be_repeated(host, fault, says):
    assert host.do("stop")[0] == 0
    was = [x for x in host.state.read_text().splitlines() if x.startswith("enabled ")]
    host.set(**fault)
    code, out = host.do("start")
    assert code == 1 and f"START FAILED: {says}" in out and "is locked and stopped again" in out, out
    assert "\nSTARTED" not in out and host.down()
    assert [x for x in host.state.read_text().splitlines() if x.startswith("enabled ")] == was
    assert host.do("check")[0] == 0
    host.set(faults=[], database="ok")
    assert host.do("start")[0] == 0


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
    host.systemctl("start", "hyperchat-worker.service")
    before = host.model
    code, out = host.do("start")
    assert code == 1 and host.model["units"] == before["units"] and host.lock_file("api.service").is_file()


@needs_bash
@pytest.mark.parametrize("args", [(), ("dev",), ("staging", "stop"), ("dev", "status"), ("dev", "stop", "now"), ("stop", "dev")])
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
    assert host.model["units"] == before and not host.state.exists()


@needs_bash
def test_a_unit_that_is_not_installed_is_left_out(host):
    m = host.model
    for name in ("settlement-sync.timer", "settlement-sync.service", "worker.service"):
        del m["units"][f"hyperchat-{name}"]
    host.model = m
    code, out = host.do("stop")
    assert code == 0 and "hyperchat-worker" not in host.state.read_text(), out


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
    assert not re.search(r"\b(wget|nc|ssh|dig|psql|git|apt\S*|pip)\b", text)
    calls = re.findall(r"curl [^\n]*", text)
    assert len(calls) == 2 and all("--noproxy '*'" in c and ("--unix-socket" in c or "http://127.0.0.1:" in c) for c in calls)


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
