"""deploy/tools/restore-services.sh: the services stay down and locked during a database restore. Every case runs in its
own directory with stand-ins for systemctl, ss, journalctl and curl that share one small model of a host, so no real
unit, journal or server is touched. The model knows what the script relies on: a drop-in counts once it is loaded, a
loaded assertion refuses the start of a unit at rest, `Restart=always` starts a killed service again, `ExecCondition=` is
asked at every start of a service, a service brings up its socket, `disable` reloads by itself. `sleep` moves the model's
clock on instead of waiting, and `date` and the journal read that clock. The runbook's commands to stop and lock without
the script run against the same host. `systemd-run` runs its command apart from its caller and then the clean-up, whatever
ended it. It is a model: what systemd itself does is tried in tests/e2e/restore_start_service.sh. Which database is the right one is
the rule of restore_databases.py (test_restore_databases_rule.py); here: that `start` asks it and obeys."""

import hashlib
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
NO_DATABASE = {"hyperchat-web", "hyperchat-admin", "hyperchat-agency"}  # Node processes that only call the API
# The tests that kill `start` or `restore` before a command take larger steps in CI only, for its running time: each try is
# several runs of the script. Before a change of either is accepted, run them once with HYPERCHAT_TEST_EVERY_COMMAND=1.
EVERY = os.environ.get("HYPERCHAT_TEST_EVERY_COMMAND") == "1"
needs_bash = pytest.mark.skipif(shutil.which("bash") is None or os.name == "nt", reason="needs a POSIX bash")

# systemd-run: the client waits, and the part that runs the command lives on when the client is killed
SYSTEMD_RUN = r'''
import json, os, subprocess, sys
home = os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
if args[0] != "apart":
    if os.path.exists(home + "/no_systemd"):
        sys.exit("Failed to start transient service unit")
    apart = subprocess.Popen([sys.executable, "-B", __file__, "apart", *args], start_new_session=True)
    sys.exit(apart.wait())
post, command = "", args[1:]
while command[0].startswith("-"):
    if command[0] == "-p":
        key, _, value = command[1].partition("=")
        post = value if key == "ExecStopPost" else post
        command = command[2:]
    else:
        command = command[1:]
env = {**os.environ, "INVOCATION_ID": "f" * 32}
main = subprocess.Popen(command, env=env, start_new_session=True)
with open(home + "/service", "w") as f:
    json.dump({"pid": main.pid, "post": "" if os.path.exists(home + "/no_post") else post}, f)
code = main.wait()
if not os.path.exists(home + "/power_cut"):
    subprocess.run(post.split(), start_new_session=True)
os.remove(home + "/service")
sys.exit(code if code >= 0 else 1)
'''

STAND_IN = r'''
import marshal, os, sys, time
home = os.path.dirname(os.path.abspath(__file__))
if sys.argv[1] == "systemctl" and "hyperchat-restore-start-" in sys.argv[-1]:  # the service of `start` itself
    import json, signal
    for _ in range(100):  # systemd has it before the command runs
        if os.path.exists(home + "/service") and os.path.getsize(home + "/service"):
            break
        if sys.argv[2] == "stop" or not os.environ.get("INVOCATION_ID"):
            sys.exit(0)
        time.sleep(0.05)
    service = json.load(open(home + "/service"))
    if sys.argv[2] == "stop":
        try:
            os.killpg(service["pid"], signal.SIGTERM)
        except ProcessLookupError:  # it has just ended; the clean-up is at work
            pass
        while os.path.exists(home + "/service"):
            time.sleep(0.05)
    else:
        print("f" * 32 if "InvocationID" in sys.argv else "ExecStopPost={ path=x ; argv[]=" + service["post"] + " ; }")
    sys.exit(0)
model = home + "/model"
with open(model, "rb") as f:
    m = marshal.load(f)  # not json: this starts thousands of times
now = time.time() + int(open(home + "/clock").read())
name, *args = sys.argv[1:]
m["log"].append(" ".join([name, *args]))
units, faults, code = m["units"], m["faults"], 0
LOCK = "AssertPathExists=/nonexistent/database-restore"

def lock_file(u):
    return f"{home}/root/etc/systemd/system/{u}.d/zz-restore-lock.conf"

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

def settings(u, name):  # all of them, in the order in which systemd reads the files
    lines = (units[u]["text"] + "\n" + units[u]["loaded"] + "\n" + units[u].get("later", "")).splitlines()
    return [line[len(name) + 1:] for line in lines if line.startswith(name + "=")]

def success_codes(u):  # what counts as success next to 0; an empty line clears the earlier ones
    found = []
    for value in settings(u, "SuccessExitStatus"):
        found = [*found, value] if value else []
    return " ".join(found)

def restarts(u):
    return (settings(u, "Restart") or ["no"])[-1]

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
    names = [a for a in args[1:] if not a.startswith("-") and a not in ("LoadState", "NeedDaemonReload", "ExecCondition", "SuccessExitStatus", "Restart")]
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
        if "Restart" in args:
            print("Restart=" + restarts(names[0]))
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
                units[u]["active"] = "activating" if restarts(u) == "always" else "failed"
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
elif name == "bash":  # setup_cluster.sh <version> <cluster> <port> <database>
    if "setup_cluster" in faults:
        code = 1
    elif args[-1] not in m["databases"]:
        m["databases"][args[-1]] = [16500 + 100 * len(m["databases"]), -1]
        m["inside"][m["databases"][args[-1]][0]] = {"tables": [], "rows": [], "sessions": None}
elif name == "pg_lsclusters":
    print("\n".join(m["clusters"]))
elif name == "sudo" and args[2].endswith("/pg_restore"):
    m["restored"] = sys.stdin.read()
    code = 1 if "pg_restore" in faults else 0
    if not code:
        m["inside"].pop(m["databases"][args[args.index("-d") + 1]][0], None)
elif name == "sudo" and "-m" in args:  # a step of the runbook with --check-only
    asked = args[args.index("-m") + 1] if "--check-only" in args else "help"
    code = m["steps"].get(asked, 0) if {"--check-only", "--help"} & set(args) else 9
elif name == "sudo":
    names = [u for u in units if units[u]["active"] == "active" and u.endswith(("-api.service", "-stepup.service"))]
    if "psql" in faults:
        code = 2
    elif "to_regclass" in args[-1]:  # what is in one database: by default one in use
        import json
        oid = m["databases"][args[args.index("-d") + 1]][0]
        tables = ["public." + t for t in ("alembic_version", "sessions", "users", "streamers", "donations", "payment_webhook_events")]
        inside = m["inside"].get(oid, {})
        code = 2 if inside is None else 0
        print("" if inside is None else json.dumps({"oid": oid, "tables": tables, "sessions": oid + 1, "rows": ["users"],
                                                      "version": m["version"], "emails": "<table>\n\n<row>\n  <start_at>%d.000000</start_at>\n</row>\n\n</table>\n"
                                                      % m["emails"].get(oid, 1), **inside}, indent=1))
    elif "system_identifier" not in args[-1]:  # who is connected
        print("\n".join(f"hyperchat_{'app' if '-api' in u else 'stepup'} {m['opens']}" for u in names))
    else:
        import json
        logins = sorted("hyperchat_app" if "-api" in u else "hyperchat_stepup" for u in names)
        print(json.dumps({"server": "7", "databases": [
            {"name": n, "oid": oid, "belongs": True, "closed": limit in (0, -2), "connected": logins if oid == m["opens"] else []}
            for n, (oid, limit) in m["databases"].items()]}))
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


def said(number: int) -> str:
    """alembic_version as PostgreSQL prints it."""
    return f"<table>\n\n<row>\n  <version_num>{number:04}</version_num>\n</row>\n\n</table>\n"


OID = 16500  # the database that the services use
SET_TIME = "2026-12-26 00:00"  # of Host.a_set


class Host:
    def __init__(self, tmp: Path, env: str = "dev", layout: str = "socket") -> None:
        self.home, self.env, self.u = tmp, env, "hyperchat" if env == "dev" else "hyperchat-prod"
        for target in ("multi-user", "sockets", "timers"):  # where `systemctl enable` puts its links
            (tmp / f"root/etc/systemd/system/{target}.target.wants").mkdir(parents=True)
        (tmp / "stand_in.py").write_text(STAND_IN)
        (tmp / "systemd_run.py").write_text(SYSTEMD_RUN)
        (tmp / "bin").mkdir()
        for name in ("systemctl", "ss", "journalctl", "curl", "sudo", "bash", "pg_lsclusters"):
            self._tool(name, f'exec "{sys.executable}" -S -E -B "{tmp / "stand_in.py"}" {name} "$@"')
        self._tool("systemd-run", f'exec "{sys.executable}" -B "{tmp / "systemd_run.py"}" "$@"')
        for name in ("install", "ln", "mv", "rm", "touch"):  # the real ones, only counted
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
        self.record, self.stopped, self.databases = (
            tmp / "root/var/lib/hyperchat-restore" / f"{env}.{x}" for x in ("enabled", "stopped", "databases"))
        self.mark = self.record.with_suffix(".starting")
        self.name = name = "hyperchat_dev" if env == "dev" else "hyperchat"
        paths = {p for n in shipped(self.u) for p in re.findall(r"^EnvironmentFile=(.*)$", (UNITS_DIR / n).read_text(encoding="utf-8"), re.M)}
        for path in paths:
            f = tmp / f"root{path}"
            user = {"api": "USER=hyperchat_app", "stepup": "STEPUP_USER=hyperchat_stepup"}.get(f.stem, "USER=hyperchat_other")
            f.parent.mkdir(exist_ok=True)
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
                      "oldest": now - 3600, "database": "ok", "databases": {name: [OID, -1]}, "opens": OID, "steps": {}, "inside": {}, "emails": {}, "version": said(140),
                      "clusters": ["15 old 5432 down postgres /d /l", "17 hyperchat_dev 5433 online postgres /d /l"]}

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
        return self.home / "root/etc/systemd/system" / f"{self.u}-{name}.d/zz-restore-lock.conf"

    def shell(self, *command: str, kill_at: int = 0, kill_with: str = "KILL", term_at_health: bool = False,
              types: str | None = None) -> tuple[int, str]:
        env = {**os.environ, "PATH": f"{self.home / 'bin'}{os.pathsep}{os.environ['PATH']}",
               "HYPERCHAT_RESTORE_PREFIX": str(self.home / "root")}
        (self.home / "count").write_text("0\n")
        (self.home / "kill_at").write_text(f"{kill_at}\n")
        (self.home / "kill_with").write_text(f"{kill_with}\n")
        terminal = os.openpty() if types is not None else None  # `restore` asks a person
        if terminal:
            os.write(terminal[0], f"{types}\n".encode())
        r = subprocess.Popen([shutil.which("bash"), *command], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             env=env, start_new_session=True, stdin=terminal[1] if terminal else subprocess.DEVNULL)
        if term_at_health:
            while not (self.home / "asked").exists() and r.poll() is None:
                time.sleep(0.05)
            r.send_signal(signal.SIGTERM)
        out = r.communicate(timeout=120)[0]  # also waits for what `systemd-run` left running
        for end in terminal or ():
            os.close(end)
        assert "never-printed" not in out
        return r.returncode, out

    def run(self, *args: str, **how) -> tuple[int, str]:
        return self.shell(str(SCRIPT), *args, **how)

    def do(self, mode: str, *args, **how) -> tuple[int, str]:
        if mode == "restore":
            how = {"types": SET_TIME, **how}
        return self.run(self.env, mode, *map(str, args or ([OID] if mode == "start" else [])), **how)

    def database(self, name: str, oid: int | None = None, limit: int = -1) -> None:
        """This one is there with these settings; without a number it is gone."""
        known = {n: d for n, d in self.model["databases"].items() if n != name}
        self.set(databases={**known, name: [oid, limit]} if oid else known)

    def start_emails(self, oid: int) -> None:
        """The runbook's email_delivery_restart(): another start time than the one from the backup."""
        emails = self.model["emails"]
        self.set(emails={**emails, oid: emails.get(oid, 1) + 1})

    def switch(self, new: str, emails: bool = True) -> int:
        """The runbook's renaming: the closed one away, the new one under the environment's name. The new one's number."""
        d = self.model["databases"]
        if emails:
            self.start_emails(d[new][0])
        self.set(databases={**{n: x for n, x in d.items() if n not in (self.name, new)}, "before": d[self.name], self.name: d[new]},
                 opens=d[new][0])
        return d[new][0]

    def a_set(self, stamp: str = "20261226T000000Z") -> str:
        """A whole backup set; its path as `restore` wants it."""
        base = self.home / f"{self.name}_{stamp}"
        sha = hashlib.sha256(b"PGDMP").hexdigest()
        Path(f"{base}.dump").write_bytes(b"PGDMP")
        Path(f"{base}.dump.sha256").write_text(f"{sha}  {base.name}.dump\n")
        Path(f"{base}.manifest.json").write_text(json.dumps({
            "format": 1, "database": self.name, "created_at": stamp, "environment": self.env,
            "dump": {"file": f"{base.name}.dump", "sha256": sha}}))
        return str(base)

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
        return sorted(n for n, u in self.model["units"].items() if n.endswith(".service") and u["active"] not in ("inactive", "failed"))

    def at_rest(self) -> dict:
        """The units, a failed one as an inactive one: the lock takes `Restart=` away, so a killed service has failed."""
        return {n: {**u, "active": "inactive" if u["active"] == "failed" else u["active"]} for n, u in self.model["units"].items()}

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
    assert h.record.stat().st_mode & 0o777 == h.databases.stat().st_mode & 0o777 == 0o600 and h.record.parent.stat().st_mode & 0o777 == 0o700
    for unit, u in h.model["units"].items():
        assert h.systemctl("start", unit) == 1, unit
        service = ["[Service]", "ExecCondition=/bin/false", "Restart=no", "SuccessExitStatus="] if unit.endswith(".service") else []  # it exists only there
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
        assert h.at_rest() == down and h.do("check")[0] == 0


@needs_bash
@pytest.mark.parametrize("state", ["active", "activating"])
def test_a_service_that_counts_exit_code_1_as_a_success_stays_down_too(host, state):
    worker = host.model["units"]["hyperchat-worker.service"]
    host.unit("worker.service", text=worker["text"] + "SuccessExitStatus=1\n")
    code, out = host.do("stop")  # the lock takes the setting back
    assert code == 0 and "LOCKED" in out, out
    host.unit("worker.service", active=state)
    host.crash()
    assert "hyperchat-worker.service" not in host.running()


@needs_bash
def test_a_later_file_with_that_setting_is_reported_and_a_killed_service_still_stays_down(host):
    host.unit("worker.service", later="[Service]\nSuccessExitStatus=1")
    assert host.do("stop")[0] == 1
    host.unit("worker.service", active="active")
    host.crash()
    assert "hyperchat-worker.service" not in host.running()  # Restart=no: nobody asks the condition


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
    "worker restarts by itself": (lambda h: h.unit("worker.service", later="[Service]\nRestart=always"),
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
              "worker's condition counts as success too", "worker restarts by itself"}  # not the script's: a person removes it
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
    named, connected = (next(x for x in log if x.startswith("sudo") and w in x) for w in ("system_identifier", "SELECT DISTINCT format"))
    order = [named, "systemctl daemon-reload", f"systemctl start {verifier}", f"systemctl start {api}", curl, connected,
             f"systemctl enable {verifier} {api}"]
    at = [log.index(x) for x in order]
    assert at == sorted(at) and "systemctl daemon-reload" in log[at[2]:at[3]]  # the API's lock goes only after the verifier runs
    up = sorted([*api.split(), *verifier.split()])
    assert sorted(n for n, u in h.model["units"].items() if u["active"] == "active") == up == h.enabled()
    rest = re.findall(r"^  systemctl enable --now (\S+)$", out, re.M)
    assert rest[:2] == ["hyperchat-worker.service", "hyperchat-cleanup.timer"] and sorted(rest + up) == was
    assert out.index("HYPERCHAT_MEDIA_CLEANUP_HOLD=true") < out.index("enable --now hyperchat-cleanup.timer")
    assert not list((tmp_path / "root").rglob("zz-restore-lock.conf"))
    # again: verified, nothing changed, the list kept while units are missing
    before = h.model["units"]
    code, out = h.do("start")
    assert code == 0 and "STARTED" in out and re.findall(r"^  systemctl enable --now (\S+)$", out, re.M) == rest, out
    assert h.model["units"] == before and h.listed() == was
    for unit in rest:
        assert h.systemctl("enable", unit) == h.systemctl("start", unit) == 0
    for _ in range(2):
        code, out = h.do("start")
        assert code == 0 and "COMPLETE" in out and h.enabled() == was and not h.record.exists() and not h.databases.exists(), out
    assert h.do("start", OID + 1)[0] == 1  # another database than the running one


def all_up(h, oid: int = OID) -> None:
    """Started, and every unit on the list with it: the record is put away."""
    code, out = h.do("start", oid)
    assert code == 0, out
    for unit in re.findall(r"^  systemctl enable --now (\S+)$", out, re.M):
        assert h.systemctl("enable", unit) == h.systemctl("start", unit) == 0
    code, out = h.do("start", oid)
    assert code == 0 and "COMPLETE" in out and not h.databases.exists(), out


@needs_bash
def test_the_lists_of_tables_outlive_the_next_stops_and_count_after_a_downgrade(tmp_path):
    h = small(tmp_path)
    few = [f"public.{t}" for t in ("alembic_version", "sessions", "users", "streamers", "donations", "payment_webhook_events")]
    last = h.databases.with_name(h.databases.name + ".last")

    def at(number, *more):
        h.set(version=said(number), inside={OID: {"tables": [*few, *more]}})
    at(96, "public.early")
    code, out = h.do("stop")
    assert code == 0 and "no list of tables from an earlier stop" in out, out
    all_up(h)
    for _ in range(2):
        at(140, "public.early", "public.late")
        code, out = h.do("stop")
        assert code == 0 and "no list of tables from an earlier stop" not in out, out
        at(96)
        code, out = h.do("start")
        assert code == 1 and "has lost tables since this was written down: public.early." in out and h.down(), out
        at(96, "public.early")
        code, out = h.do("start")
        assert code == 0 and "NOTE: after a downgrade" not in out, out
        all_up(h)
    # nothing about the earlier stops: it stops all the same, and the start says what it could not compare
    for damage in (lambda: last.write_text("{"), last.unlink):
        damage()
        at(140, "public.early", "public.late")
        code, out = h.do("stop")
        assert code == 0 and "LOCKED" in out and "no list of tables from an earlier stop" in out, out
        at(96)
        code, out = h.do("start")
        assert code == 0 and "NOTE: after a downgrade to 0096" in out, out
        all_up(h)


@needs_bash
def test_a_record_that_was_not_put_away_keeps_its_lists_when_postgresql_does_not_answer(tmp_path):
    h = small(tmp_path)
    assert h.do("stop")[0] == 0
    all_up(h)
    last = h.databases.with_name(h.databases.name + ".last")
    last.rename(h.databases)  # as after an end between the two files
    known = h.databases.read_text()
    h.set(faults=["psql"])
    assert h.do("stop")[0] == 0 and not h.databases.exists() and last.read_text() == known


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


def wrong_name(h, file="hyperchat/api.env"):
    f = h.home / "root/etc" / file
    f.write_text(f.read_text().replace("hyperchat_dev", "hyperchat_other"))


@needs_bash
@pytest.mark.parametrize("change", [
    lambda h: h.set(databases={"hyperchat_dev": [16400, -1]}),  # another one has the name
    lambda h: h.database("new", 16600), lambda h: h.databases.unlink(), lambda h: h.databases.write_text("{}"),
    lambda h: wrong_name(h, "hyperchat-stepup/stepup.env"),
    lambda h: h.set(databases={"hyperchat_dev": [OID, 0]}),  # closed
    lambda h: h.set(inside={OID: {"tables": [f"public.{t}" for t in ("alembic_version", "sessions", "users", "streamers", "payment_webhook_events")]}}),
    lambda h: h.set(databases={}), lambda h: h.set(faults=["psql"]), wrong_name,
    lambda h: (h.home / "root/etc/hyperchat-stepup/stepup.env").unlink(),
    lambda h: h.unit("api.service", later="[Service]\nEnvironment=HYPERCHAT_DB_NAME=other"),
    lambda h: h.unit("api.service", later="[Service]\nEnvironmentFile=/etc/other.env"),
], ids=["another number", "made by hand", "no record", "damaged record", "the verifier's name", "closed", "a table is gone", "missing", "no answer", "other name", "no file", "set twice", "two files"])
def test_start_changes_nothing_unless_the_services_will_open_that_database(tmp_path, change):
    h = small(tmp_path)
    assert h.do("stop")[0] == 0
    change(h)
    before = h.model["units"]
    code, out = h.do("start")
    assert code == 1 and "would not open the database 16500" in out and h.model["units"] == before and h.down(), out


@needs_bash
@pytest.mark.parametrize("file", ["hyperchat-rates/rates.env", "hyperchat-alerts/alert-delivery.env", "hyperchat-ledger/ledger-poster.env"])
def test_start_looks_at_the_settings_of_every_unit_on_the_list(host, file):
    assert host.do("stop")[0] == 0
    wrong_name(host, file)
    before = host.model["units"]
    code, out = host.do("start")
    assert code == 1 and "the settings name hyperchat_dev, hyperchat_other" in out and host.model["units"] == before, out


def ready(h) -> str:
    """Stopped, the old database closed: a restore may begin. The set."""
    assert h.do("stop")[0] == 0
    h.database(h.name, OID, 0)
    return h.a_set()


@needs_bash
@pytest.mark.parametrize("env", ["dev", "prod"])
def test_a_restored_database_is_the_only_one_that_can_be_started(tmp_path, env):
    h = Host(tmp_path, env)
    chosen, down = ready(h), h.model["units"]
    code, out = h.do("restore", chosen, "new")
    assert code == 0 and re.search(r"^RESTORED: 16600$", out, re.M) and h.model["restored"] == "PGDMP" and h.model["units"] == down, out
    new = h.model["databases"]["new"][0]
    assert f'"oid": {new}' in out
    closed = h.model["databases"]

    def refused(oid, why):
        code, out = h.do("start", oid)
        assert code == 1 and why in out and "would not open the database" in out and h.model["units"] == down, out
    refused(new, "the settings name")  # the switch was forgotten
    h.database(h.name, OID)  # the old one opened again, the switch forgotten; whatever is typed
    refused(OID, f"the right database is {new}, not {OID}")
    refused(new, "is still open or in use")
    h.set(databases=closed)
    assert h.switch("new") == new
    refused(OID, f"the right database is {new}, not {OID}")
    h.database("second", 16900)  # restored by hand
    refused(new, "second (16900) is new since the stop")
    refused(16900, f"the right database is {new}")
    h.database("second")
    h.log()
    code, out = h.do("start", new)
    assert code == 0 and "STARTED" in out, out
    log = h.log()
    steps = [i for i, x in enumerate(log) if "--check-only" in x]
    assert [log[i].split("-m app.backup.")[1].split()[0] for i in steps] == ["sessions", "obs_links", "links"]
    assert all(f"dbname={h.name} --confirm-database {h.name} " in log[i] for i in steps)
    assert steps[-1] < log.index("systemctl daemon-reload")
    h.set(steps={"app.backup.sessions": 1})  # visitors have signed in
    code, out = h.do("start", new)
    assert code == 0 and "STARTED" in out and not any("--check-only" in x for x in h.log()), out


@needs_bash
@pytest.mark.parametrize("step", ["sessions", "obs_links", "links"])
@pytest.mark.parametrize("answer", [1, 2])
def test_a_restored_database_with_open_access_is_not_started(host, step, answer):
    assert host.do("restore", ready(host), "new")[0] == 0
    new, before = host.switch("new"), host.model["units"]
    host.set(steps={f"app.backup.{step}": answer})
    code, out = host.do("start", new)
    assert code == 1 and f"run the step app.backup.{step}" in out and host.model["units"] == before, out
    host.set(steps={})
    assert host.do("start", new)[0] == 0


@needs_bash
def test_a_restored_database_is_not_started_before_its_stored_emails_were_started_anew(tmp_path):
    host = small(tmp_path)
    assert host.do("restore", ready(host), "new")[0] == 0
    new, before = host.switch("new", emails=False), host.model["units"]
    for _ in range(2):
        code, out = host.do("start", new)
        assert code == 1 and "were not started anew since the restore" in out and host.model["units"] == before, out
        assert f'sudo -u postgres psql -X -p 5433 -d "{host.name}" -v ON_ERROR_STOP=1 -c "SELECT public.email_delivery_restart()"' in out
    host.start_emails(new)
    all_up(host, new)
    # another stop, no restore: not asked again
    assert host.do("stop")[0] == 0
    code, out = host.do("start", new)
    assert code == 0 and "original, no restore" in out, out


@needs_bash
@pytest.mark.parametrize("change, says", [
    (lambda h: h.unit("worker.service", active="active"), "not stopped and locked"),
    (lambda h: h.database(h.name, OID), "is still open or in use"),
    (lambda h: h.database("new", 16700, 0), "new exists already"),
    (lambda h: h.databases.unlink(), "no record of the databases"),
    (lambda h: h.set(faults=["psql"]), "cannot ask PostgreSQL"),
    (lambda h: Path(h.a_set() + ".dump").write_bytes(b"other"), "dump_checksum_mismatch"),
    (lambda h: Path(h.a_set() + ".manifest.json").unlink(), "incomplete_set"),
], ids=["not locked", "old one open", "name taken", "no record", "no answer", "set changed", "set incomplete"])
def test_a_restore_that_cannot_begin_changes_nothing(host, change, says):
    chosen = ready(host)
    change(host)
    before = host.model, host.databases.exists() and host.databases.read_bytes()
    code, out = host.do("restore", chosen, "new")
    assert code == 1 and says in out and "NOT RESTORED" in out and "nothing was changed" in out, out
    assert host.model["databases"] == before[0]["databases"] and "restored" not in host.model
    assert (host.databases.exists() and host.databases.read_bytes()) == before[1]


@needs_bash
@pytest.mark.parametrize("fault", ["setup_cluster", "pg_restore"])
def test_after_a_failed_restore_no_database_can_be_started_until_another_one_is_complete(host, fault):
    chosen = ready(host)
    host.set(faults=[fault])
    code, out = host.do("restore", chosen, "new")
    assert code == 1 and "NOT RESTORED" in out and "\nRESTORED" not in out, out
    host.set(faults=[])
    left = host.model["databases"].get("new")
    host.database(host.name, OID)
    for oid in (OID, 16600):
        code, out = host.do("start", oid)
        assert code == 1 and "was not finished" in out and host.down(), out
    host.database(host.name, OID, 0)
    if left:
        host.database("new", left[0], 0)
    assert host.do("restore", chosen, "newer")[0] == 0
    assert host.do("start", host.switch("newer"))[0] == 0


@needs_bash
def test_a_restore_killed_before_any_of_its_commands_leaves_no_right_database(tmp_path):
    h = small(tmp_path)
    chosen = ready(h)
    begin, begun = h.save(), 0
    for n in itertools.count(1, 1 if EVERY else 2):
        h.back(begin)
        code, out = h.do("restore", chosen, "new", kill_at=n)
        if code != -signal.SIGKILL:
            assert code == 0, out
            break
        restore = json.loads(h.databases.read_text())["restore"]
        if restore and "set" not in restore:
            begun += 1
            h.database(h.name, OID)
            for oid in (OID, 16600):
                code, out = h.do("start", oid)
                assert code == 1 and h.down(), out
    assert begun >= 3


@needs_bash
def test_a_list_of_databases_that_could_not_be_written_does_not_hold_up_the_stop(host):
    host.set(faults=["psql"])
    code, out = host.do("stop")
    assert code == 0 and host.down() and "is not written down" in out and not host.databases.exists(), out
    host.set(faults=[])
    assert host.do("start")[0] == 1 and host.down()
    host.database("legacy", 16390)
    assert host.do("restore", host.a_set(), "new")[0] == 1
    code, out = host.do("stop")  # it is written now, and marked as late
    assert code == 0 and "NOT KNOWN which database is in use" in out, out
    host.database("legacy")  # even when there is only one again
    code, out = host.do("start")
    assert code == 1 and "was not written down at the first stop" in out and host.down(), out
    host.database(host.name, OID, 0)
    assert host.do("restore", host.a_set(), "new")[0] == 0
    assert host.do("start", host.switch("new"))[0] == 0


def settings(h, file: str, old: str, new: str) -> None:
    f = h.home / "root/etc" / file
    assert old in f.read_text()
    f.write_text(f.read_text().replace(old, new))


PAYMONITOR = "hyperchat-paymonitor/paymonitor.env"


@needs_bash
@pytest.mark.parametrize("change, says", [
    (lambda h: settings(h, PAYMONITOR, "hyperchat_dev", "hyperchat_other"), "the settings name hyperchat_dev, hyperchat_other"),
    (lambda h: settings(h, PAYMONITOR, "HYPERCHAT_DB_NAME=hyperchat_dev\n", ""), "HYPERCHAT_DB_NAME must be there once"),
    (lambda h: settings(h, PAYMONITOR, "PORT=5433", "PORT=5434"), "another PostgreSQL port"),
    (lambda h: settings(h, PAYMONITOR, "HOST=", "NAME=hyperchat_dev\nHYPERCHAT_DB_HOST="), "HYPERCHAT_DB_NAME must be there once"),
], ids=["another name", "no name", "another server", "twice"])
@pytest.mark.parametrize("switched_on", [True, False])
def test_every_installed_service_must_open_the_right_database(host, change, says, switched_on):
    if not switched_on:
        host.unit("paymonitor.timer", enabled="disabled", active="inactive")
    assert host.do("stop")[0] == 0 and ("hyperchat-paymonitor.timer" in host.listed()) == switched_on
    change(host)
    before = host.model["units"]
    code, out = host.do("start")
    assert code == 1 and says in out and host.model["units"] == before, out


@needs_bash
def test_a_service_without_its_settings_file_counts_only_if_it_is_on_the_list(host):
    host.unit("paymonitor.timer", enabled="disabled", active="inactive")
    assert host.do("stop")[0] == 0
    (host.home / "root/etc" / PAYMONITOR).unlink()
    code, out = host.do("start")
    assert code == 0 and "paymonitor.env is missing; it is not on the list" in out, out
    assert host.do("stop")[0] == 0
    (host.home / "root/etc/hyperchat-rates/rates.env").unlink()
    code, out = host.do("start")
    assert code == 1 and "rates.env is missing" in out, out


@needs_bash
@pytest.mark.parametrize("change, why", [
    (lambda h: h.set(opens=16390), "connected to legacy (16390), and its settings name hyperchat_dev"),
    (lambda h: h.unit("api.service", active="inactive"), "the API is inactive"),
    (lambda h: h.set(inside={OID: {"tables": ["public.donations"], "rows": ["donations"]}}), "perhaps damaged, so it is not called empty"),
    (lambda h: h.set(inside={OID: None}), "cannot be read"),
], ids=["connected elsewhere", "API not running", "damaged", "no answer"])
def test_a_stop_that_cannot_tell_which_database_is_in_use_says_so(host, change, why):
    host.database("legacy", 16390)
    change(host)
    before = host.model["units"]
    code, out = host.do("look")
    assert code == 1 and "NOT READY" in out and why in out and host.model["units"] == before and not host.record.parent.exists(), out
    code, out = host.do("stop")
    assert code == 0 and "NOT KNOWN which database is in use" in out and why in out and host.down(), out
    for oid in (OID, 16390):
        code, out = host.do("start", oid)
        assert code == 1 and "NOT KNOWN" in out and host.down(), out


@needs_bash
def test_look_changes_nothing_and_says_what_a_stop_would_find(host):
    before = host.model["units"]
    code, out = host.do("look")
    assert code == 0 and "READY: a stop would know" in out and "FAIL" not in out and "LOCKED" not in out, out
    assert host.model["units"] == before and not host.record.parent.exists()
    host.unit("paymonitor.timer", enabled="disabled", active="inactive")
    settings(host, PAYMONITOR, "hyperchat_dev", "hyperchat_other")
    code, out = host.do("look")
    assert code == 1 and "a service opens hyperchat_other" in out and "is known" in out, out
    settings(host, PAYMONITOR, "hyperchat_other", "hyperchat_dev")
    assert host.do("stop")[0] == 0
    code, out = host.do("look")
    assert code == 1 and "a stop is on record already" in out, out


@needs_bash
@pytest.mark.parametrize("types, says", [("2026-12-27 00:00", "not the time of this set"), ("", "not the time of this set"),
                                         ("20261226T000000Z", "not the time of this set"), (None, "there is no terminal")])
def test_a_person_must_type_the_time_of_the_set(host, types, says):
    chosen = ready(host)
    host.a_set("20261227T000000Z")
    before = host.model["databases"], host.databases.read_bytes()
    code, out = host.do("restore", chosen, "new", types=types)
    assert code == 1 and says in out and "nothing was changed" in out, out
    assert "was made on 2026-12-26 at 00:00 UTC" in out and "NEWER and whole: hyperchat_dev_20261227T000000Z" in out, out
    assert (host.model["databases"], host.databases.read_bytes()) == before


@needs_bash
@pytest.mark.parametrize("files", [("dump",), ("dump", "dump.sha256", "manifest.json")], ids=["the dump alone", "a whole other set"])
def test_a_set_that_was_exchanged_before_the_time_was_typed_is_not_restored(host, files):
    chosen, sha = ready(host), hashlib.sha256(b"PGDMP").hexdigest()
    other = host.home / "other"
    other.mkdir()
    for x in files:
        text = Path(f"{chosen}.{x}").read_text().replace(sha, hashlib.sha256(b"other").hexdigest())
        (other / f"{Path(chosen).name}.{x}").write_text("other" if x == "dump" else text)
    # the script asks for the clusters after its first look at the set and before the question
    host._tool("pg_lsclusters", f'cp "{other}"/* "{host.home}/"\nexec "{sys.executable}" -S -E -B "{host.home / "stand_in.py"}" pg_lsclusters "$@"')
    before = host.model["databases"], host.databases.read_bytes()
    code, out = host.do("restore", chosen, "new")
    assert code == 1 and f"whole, sha256 {sha}" in out and "the set was changed while this waited" in out, out
    assert (host.model["databases"], host.databases.read_bytes()) == before and "restored" not in host.model


@needs_bash
@pytest.mark.parametrize("template", [False, True])
def test_a_new_server_starts_only_with_what_was_restored(host, template):
    m = host.model
    for unit in m["units"].values():
        unit["active"] = "inactive"
    host.model = {**m, "databases": {"empty": [16390, -1]}, "inside": {16390: {"tables": [], "rows": [], "sessions": None}}}
    api = host.home / "root/etc/hyperchat/api.env"
    text = api.read_text()
    if not template:
        api.unlink()
    host.set(clusters=["17 hyperchat_dev 5433 online postgres /d /l"])
    code, out = host.do("stop")
    assert code == 0 and "a new server" in out, out
    code, out = host.do("original", 16390)
    assert code == 1 and "a new server" in out, out
    host.database("empty", 16390, 0)
    code, out = host.do("restore", host.a_set(), "empty")
    assert code == 1 and "It is empty: close it and choose another name, or drop it" in out, out
    code, out = host.do("restore", host.a_set(), host.name)
    assert code == 0, out
    api.write_text(text)
    new = host.model["databases"][host.name][0]
    host.set(opens=new)
    assert host.do("start", 16390)[0] == 1 and host.down()
    host.start_emails(new)
    assert host.do("start", new)[0] == 0


@needs_bash
def test_a_new_server_with_two_clusters_needs_the_settings_file_first(host):
    api = host.home / "root/etc/hyperchat/api.env"
    text = api.read_text()
    api.unlink()
    code, out = host.do("stop")
    assert code == 0 and "put that file in place first" in out and not host.databases.exists(), out
    code, out = host.do("restore", host.a_set(), "new")
    assert code == 1 and "put that file in place first" in out and "nothing was changed" in out, out
    api.write_text(text)
    host.set(databases={})
    assert host.do("stop")[0] == 0 and host.do("restore", host.a_set(), host.name)[0] == 0


@needs_bash
def test_the_way_back_is_closed_once_the_restored_database_was_opened(host):
    assert host.do("restore", ready(host), "new")[0] == 0
    kept = host.save()
    code, out = host.do("give-up")
    assert code == 1 and "new (16600) is still open or in use" in out, out
    host.database("new", 16600, 0)
    code, out = host.do("give-up")
    assert code == 0 and "GIVEN UP" in out and host.down(), out
    host.database(host.name, OID)
    assert host.do("start", 16600)[0] == 1 and host.do("start")[0] == 0
    host.back(kept)
    new = host.switch("new")
    host.set(database="error")  # the start fails, but the API had it open
    assert host.do("start", new)[0] == 1 and host.down()
    host.set(database="ok", databases={host.name: [OID, 0], "new": [new, 0]}, opens=OID)
    code, out = host.do("give-up")
    assert code == 1 and "have opened new (16600) since 20" in out, out
    code, out = host.do("original", OID)
    assert code == 0 and "new (16600) was open since 20" in out and "stored emails were started anew after this choice" in out and host.down(), out
    host.database(host.name, OID)
    code, out = host.do("start")
    assert code == 1 and "were not started anew since this database was chosen" in out and host.down(), out
    host.start_emails(OID)
    host.set(steps={"app.backup.links": 1})
    code, out = host.do("start")
    assert code == 1 and "run the step app.backup.links" in out and host.down(), out
    host.set(steps={})
    assert host.do("start")[0] == 0


@needs_bash
def test_the_way_back_is_closed_as_soon_as_the_verifier_may_open_it(host):
    assert host.do("restore", ready(host), "new")[0] == 0
    new = host.switch("new")
    host.set(faults=["start hyperchat-stepup.socket"])
    assert host.do("start", new)[0] == 1
    host.set(faults=[], databases={host.name: [OID, 0], "new": [new, 0]})
    code, out = host.do("give-up")
    assert code == 1 and "have opened new" in out, out


@needs_bash
@pytest.mark.parametrize("args, change, says", [
    (("give-up",), lambda h: None, "no restore has begun"),
    (("original", OID), lambda h: None, "the database in use is known"),
    (("original", OID), lambda h: h.unit("worker.service", active="active"), "not stopped and locked"),
    (("give-up",), lambda h: h.set(faults=["psql"]), "cannot ask PostgreSQL"),
])
def test_a_refused_way_back_changes_nothing(host, args, change, says):
    assert host.do("stop")[0] == 0
    change(host)
    before = host.model["units"], host.databases.read_bytes()
    code, out = host.do(*args)
    assert code == 1 and says in out and "NOTHING DONE" in out and (host.model["units"], host.databases.read_bytes()) == before, out


@needs_bash
def test_the_three_steps_can_come_from_a_folder_of_their_own(host):
    code_dir = host.home / "root/opt/code"
    (code_dir / "backend/app/backup").mkdir(parents=True)
    (code_dir / "venv/bin").mkdir(parents=True)
    (code_dir / "venv/bin/python").write_text("")
    for path in (host.home / "root", *(host.home / "root/opt").rglob("*"), host.home / "root/opt"):
        path.chmod(0o755)
    assert host.do("look", "--code", str(code_dir))[0] == 0
    assert host.do("stop", "--code", str(code_dir))[0] == 0
    host.database(host.name, OID, 0)
    assert host.do("restore", host.a_set(), "new")[0] == 0
    new = host.switch("new")
    for spoil, repair, why in ((lambda: (code_dir / "backend/app").chmod(0o777), lambda: (code_dir / "backend/app").chmod(0o755), "can change"),
                               (lambda: host.set(steps={"help": 1}), lambda: host.set(steps={}), "postgres cannot start")):
        spoil()
        code, out = host.do("start", new, "--code", str(code_dir))
        assert code == 1 and why in out and host.down(), out
        code, out = host.do("stop", "--code", str(code_dir))  # says so, and locks all the same
        assert code == 0 and why in out and out.splitlines()[-1].startswith("LOCKED"), out
        repair()
    host.log()
    code, out = host.do("start", new, "--code", str(code_dir))
    assert code == 0, out
    steps = [x for x in host.log() if "--check-only" in x]
    assert len(steps) == 3 and all(x.startswith(f"sudo -u postgres {code_dir}/venv/bin/python -B -m app.backup.") for x in steps)


@needs_bash
def test_root_never_looks_in_the_place_of_the_tests(host):
    host._tool("id", "echo 0")
    before = host.model["units"]
    for mode in ("stop", "check", "start"):
        code, out = host.do(mode)
        assert code == 2 and "HYPERCHAT_RESTORE_PREFIX is set" in out and host.model["units"] == before and not host.log(), out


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
def test_a_stop_killed_before_any_of_its_commands_is_completed_by_the_next_one(tmp_path, part):
    """Killed with everything it runs, before its 1st, 2nd, ... command, until it gets through."""
    h = small(tmp_path)
    fresh, was = h.save(), h.enabled()
    assert h.do("stop")[0] == 0
    down = h.model["units"]
    killed = 0
    for n in itertools.count(part + 1, 3):
        h.back(fresh)
        code, out = h.do("stop", kill_at=n)
        if code != -signal.SIGKILL:
            assert code == 0, out
            break
        killed += 1
        if h.model["units"] != down:
            assert h.do("check")[0] in (1, 2), out  # half-way is never taken for locked
            loaded = [n for n, u in h.model["units"].items() if u["loaded"]]
            h.crash()
            assert not set(h.running()) & set(loaded), out
            if not loaded:  # nothing was locked or stopped yet
                assert f"{h.u}-worker.service" in h.running()
        code, again = h.do("stop")
        assert code == 0 and h.at_rest() == down and h.listed() == was, out + again
    assert killed >= 6


@needs_bash
@pytest.mark.parametrize("part", range(6))
def test_a_start_killed_before_any_of_its_commands_ends_started_or_locked(tmp_path, part):
    """The typed command, or the service that it runs in: nobody has to run `stop` afterwards."""
    h = small(tmp_path)
    assert h.do("stop")[0] == 0
    down, begin, ends = h.model["units"], h.save(), set()
    for n in itertools.count(part + 1, 6) if EVERY else itertools.count(3 * part + 1, 18):
        h.back(begin)
        code, out = h.do("start", kill_at=n)
        reached = int((h.home / "count").read_text()) >= n
        assert not h.mark.exists(), f"at {n}: {out}"
        if h.stopped.exists():
            assert h.at_rest() == down and h.do("check")[0] == 0 and code != 0, f"at {n}: {out}"
        else:
            assert h.running() == ["hyperchat-api.service", "hyperchat-stepup.service"], f"at {n}: {out}"
            assert h.do("start")[0] == 0
        ends.add(h.stopped.exists())
        if not reached:
            assert code == 0, out
            break
    assert ends == {True, False}


def left_half_way(h, down, out):
    """A start that ended with its mark: nothing starts, `check` and `start` change nothing and name `stop`, which locks again."""
    loaded = {u for u, x in h.model["units"].items() if x["loaded"]}
    h.crash()
    assert not set(h.running()) & loaded, out
    units = h.model["units"]
    for mode in ("check", "start"):
        code, said = h.do(mode)
        assert code == 1 and "a start ended before it was complete" in said and h.model["units"] == units and h.mark.exists(), said
    code, said = h.do("stop")
    assert code == 0 and "NOTE  a start ended before it was complete" in said and h.at_rest() == down and not h.mark.exists(), said


@needs_bash
@pytest.mark.parametrize("unit", ["stepup", "api", "worker"])
def test_a_start_killed_between_its_lock_files_and_the_reload_still_names_stop(tmp_path, unit):
    """systemd has the lock and the file is gone, so it cannot show the unit. One case for each time `start` unlocks."""
    h = small(tmp_path)
    assert h.do("stop")[0] == 0
    down = h.model["units"]
    (tmp_path / "power_cut").touch()
    h._tool("rm", f'"{shutil.which("rm")}" "$@"\ncase "$*" in *hyperchat-{unit}.service.d*) kill -s KILL 0 ;; esac')
    out = h.do("start")[1]
    assert h.mark.exists() and h.model["units"][f"hyperchat-{unit}.service"]["loaded"] and not h.lock_file(f"{unit}.service").exists(), out
    left_half_way(h, down, out)


@needs_bash
def test_a_start_that_nobody_could_clean_up_after_is_noticed(tmp_path):
    """And what it had not unlocked yet stays down when every service is killed."""
    h = small(tmp_path)
    assert h.do("stop")[0] == 0
    down, begin, left = h.model["units"], h.save(), 0
    (tmp_path / "power_cut").touch()
    for n in itertools.count(1) if EVERY else itertools.count(20, 15):
        h.back(begin)
        out = h.do("start", kill_at=n)[1]
        if h.mark.exists():
            left += 1
            left_half_way(h, down, f"at {n}: {out}")
            continue
        loaded = {u for u, x in h.model["units"].items() if x["loaded"]}
        h.crash()
        assert not set(h.running()) & loaded, f"at {n}: {out}"
        if not h.stopped.exists():
            break
    assert left >= 2


@needs_bash
@pytest.mark.parametrize("fault, says", [("no_systemd", "is locked and stopped"), ("no_post", "only `start` runs this")])
def test_without_the_service_that_cleans_up_nothing_is_unlocked(host, fault, says):
    assert host.do("stop")[0] == 0
    before, record = host.model["units"], host.databases.read_bytes()
    (host.home / fault).touch()
    code, out = host.do("start")
    assert code == 1 and says in out and "NOT STARTED" in out and host.model["units"] == before, out
    assert host.databases.read_bytes() == record and not host.mark.exists()
    code, out = host.do("unlocking", OID, host.stopped.read_text().split()[1])  # typed
    assert code == 2 and "only `start` runs this" in out and host.model["units"] == before, out
    assert host.do("clean-up")[0] == 0 and host.model["units"] == before


@needs_bash
def test_a_repeated_start_on_a_running_system_stops_nothing_when_it_is_killed(tmp_path):
    h = small(tmp_path)
    assert h.do("stop")[0] == h.do("start")[0] == 0
    begin, up = h.save(), h.model["units"]
    for n in itertools.count(1, 1 if EVERY else 4):
        h.back(begin)
        code, out = h.do("start", kill_at=n)
        assert h.model["units"] == up and not h.mark.exists(), out
        if code != -signal.SIGKILL:
            assert code == 0, out
            break
    assert n > 5


@needs_bash
def test_a_database_renamed_between_the_check_and_the_unlocking_is_not_opened(tmp_path):
    h = small(tmp_path)
    assert h.do("stop")[0] == 0
    # `touch` writes the mark: after the first checks of `unlocking`, before the first lock goes
    h._tool("touch", f'cp "{h.home}/swapped" "{h.home}/model"; exec "{shutil.which("touch")}" "$@"')
    before = h.model
    h.database("before", OID)
    h.set(databases={"before": [OID, -1], h.name: [16900, -1]})
    (h.home / "swapped").write_bytes((h.home / "model").read_bytes())
    h.model = before
    code, out = h.do("start")
    assert code == 1 and "would not open the database 16500 any more" in out and h.down(), out
    assert not any(x.startswith("systemctl start") for x in h.log())
    assert h.do("check")[0] == 0


@needs_bash
def test_two_runs_at_once_are_refused(host):
    assert host.do("stop")[0] == 0
    with open(host.record.parent / "lock", "w") as f:
        import fcntl
        fcntl.flock(f, fcntl.LOCK_EX)
        for args in (("stop",), ("start",), ("restore", "/x/set", "new"), ("give-up",), ("original", OID)):
            code, out = host.do(*args)
            assert code == 2 and "another run is at work" in out
        assert host.do("check")[0] == 0


@needs_bash
@pytest.mark.parametrize("args", [(), ("dev",), ("staging", "stop"), ("dev", "status"), ("dev", "stop", "now"), ("stop", "dev"),
                                  ("dev", "start"), ("dev", "start", "0"), ("dev", "start", "hyperchat"), ("dev", "check", "5"),
                                  ("dev", "restore", "/x/set"), ("dev", "restore", "set", "new"), ("dev", "restore", "/x/set", "New-1"),
                                  ("dev", "original"), ("dev", "give-up", "5"), ("dev", "look", "5"), ("dev", "unlocking", "5"),
                                  ("dev", "start", "--code", "/x"), ("dev", "start", "5", "--code"), ("dev", "check", "--code", "/x"),
                                  ("dev", "stop", "--code", "x")])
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
    for a, b in ((prod, ""), ("R=/var", f"R={root}/var"), ("E=/etc", f"E={root}/etc")):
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
    locks = [system / f"{u}.d/zz-restore-lock.conf" for u in h.model["units"]]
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


def test_by_hand_names_the_scripts_units_and_questions():
    text = (ROOT / "docs/backup-recovery.md").read_text(encoding="utf-8")
    block = text.split("### Stopping and starting without the script", 1)[1].split("```bash\n", 1)[1].split("```", 1)[0]
    script = SCRIPT.read_text(encoding="utf-8")
    units = block.split("for n in ", 1)[1].split(";", 1)[0].replace("\\", "").split()
    assert sorted(units) == sorted(set(re.findall(r'"\$U-([a-z-]+\.(?:socket|service|timer))"', script))) and len(units) == 20
    assert "psql" not in block and "systemctl start" not in block  # only the script starts: it knows the right database
    for same in ("AssertPathExists=/nonexistent/database-restore", "ExecCondition=/bin/false", "zz-restore-lock.conf", "SuccessExitStatus=",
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
    assert "sudo -u postgres env PGOPTIONS='-c search_path=pg_catalog' psql " in text
    assert re.findall(r"\bpsql [^\n]*", text) == ['psql -X -q -At -h /var/run/postgresql -p "$DB_PORT" -d "$1" -c "$2"; }']
    asked = re.findall(r'^\s*in_database postgres "([^\n]*)" \|\|$', text, re.M)
    assert len(asked) == 1 and asked[0].startswith("SELECT ") and ";" not in asked[0]
    assert len(re.findall(r"\bin_database\b", text)) == 1 + 3  # defined once, asked three times; the other two: test_restore_databases_rule.py
    assert 'in_database postgres "$(databases sql)"' in text and 'question="$(databases inside)"' in text and 'in_database "$name" "$question"' in text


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
