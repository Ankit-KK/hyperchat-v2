"""Security audit run-6 NV6-1: deploy/tools/api-socket-install.sh --apply must be able to finish. Its last check
requires the public /health body through nginx resolved to 127.0.0.1, and nginx appends 127.0.0.1 for that connection,
which the API used to take for a local deploy check, so every switch rolled back. Now a request nginx forwarded is never
local (app.core.proxy.forwarded), whatever address nginx appended. The installer's checks run, as root with python3
-I -B, deploy/tools/api_socket_health.py on the bodies the real app gives its two requests:
  * local:  curl --unix-socket, no header  -> the release details;
  * public: through nginx from 127.0.0.1   -> exactly the public body.
The www-data precheck covers the whole group and every www-data process, not four named users.
"""

import json
import re
import subprocess
import sys

from tests.test_deploy_isolation import needs_bash
from tests.test_health_proxy_chain import ROOT, create_app, through_socket  # noqa: F401 (fixture)

CHECKER = ROOT / "deploy/tools/api_socket_health.py"
INSTALL = ROOT / "deploy/tools/api-socket-install.sh"


def as_on_host(body: dict) -> str:
    """The test app has no database ("disabled"); on the host the same body says "ok"."""
    return json.dumps(body).replace('"disabled"', '"ok"')


def passes(kind: str, body: str, *want: str) -> bool:
    return subprocess.run([sys.executable, "-I", "-B", str(CHECKER), kind, body, *want]).returncode == 0


def bodies(create_app):  # noqa: F811
    from app.core.config import get_settings
    with through_socket(create_app) as sock:
        local = sock.get("/health").json()
        via_nginx = {hop: sock.get("/health", headers={"X-Forwarded-For": hop}).json()
                     for hop in ("127.0.0.1", "::1", "203.0.113.9")}  # nginx's hop for a loopback or remote client
    return local, via_nginx, get_settings().release


def test_both_checks_pass_on_what_the_real_app_answers_the_installer(create_app):  # noqa: F811
    local, via_nginx, release = bodies(create_app)
    assert passes("local", as_on_host(local), "test", release)
    for hop, body in via_nginx.items():  # 127.0.0.1 is what step 5 really sends: it used to get the details
        assert passes("public", as_on_host(body)), hop


def test_the_checks_still_refuse_what_they_must(create_app):  # noqa: F811
    local, via_nginx, release = bodies(create_app)
    assert not passes("local", as_on_host(local), "production", release)  # another environment's release
    assert not passes("local", as_on_host(local), "test", "0" * 12)
    assert not passes("public", as_on_host(local))  # a local answer through nginx fails step 5
    assert not passes("public", json.dumps({"status": "ok", "database": {"status": "error"}}))
    assert not passes("public", json.dumps(via_nginx["127.0.0.1"]))  # database "disabled" is not "ok"
    for junk in ("", "<html>502</html>", "[]", '"ok"'):
        assert not passes("public", junk)


def test_the_installer_runs_every_check_isolated_and_refuses_a_release_without_the_fix():
    text = INSTALL.read_text(encoding="utf-8")
    calls = re.findall(r"python3[^\n]*", text)
    assert calls and all(c.startswith("python3 -I -B ") for c in calls), calls  # run-6: never python3 -c as root
    assert 'python3 -I -B "$HERE/tools/api_socket_health.py"' in text
    assert "health_ok local " in text and "health_ok public " in text
    health = (ROOT / "backend/app/routers/health.py").read_text(encoding="utf-8")
    marker = re.search(r'grep -qF "([^"]+)" "\$REL/backend/app/routers/health.py"', text).group(1)
    assert marker in health  # the precheck's marker is really in the fixed release
    assert "for u in hyperchat hyperchat-prod" not in text  # the whole group, not four named users


def www_data_reach(tmp_path, group: str, passwd: str, processes: str) -> str:
    """Run the installer's own www_data_reach function with getent and ps stubbed."""
    body = re.search(r"^www_data_reach\(\) \{.*?^\}$", INSTALL.read_text(encoding="utf-8"), re.S | re.M).group(0)
    stubs = tmp_path / "bin"
    stubs.mkdir(parents=True)
    (stubs / "getent").write_text(f'#!/bin/sh\ncase "$1" in group) echo "{group}" ;; passwd) printf "%s\\n" '
                                  + " ".join(f'"{line}"' for line in passwd.splitlines()) + " ;; esac\n")
    (stubs / "ps").write_text(f'#!/bin/sh\nprintf "%s\\n" {" ".join(processes.split())}\n')
    for f in stubs.iterdir():
        f.chmod(0o755)
    script = f"set -euo pipefail\n{body}\nwww_data_reach\n"
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=10,
                         env={"PATH": f"{stubs}:/usr/bin:/bin"})
    assert out.returncode == 0, out.stderr
    return out.stdout


PASSWD = "root:x:0:0::/root:/bin/bash\nwww-data:x:33:33::/var/www:/usr/sbin/nologin"


@needs_bash
def test_the_www_data_check_covers_the_whole_group_and_every_process(tmp_path):
    assert www_data_reach(tmp_path / "a", "www-data:x:33:", PASSWD, "nginx nginx") == ""
    out = www_data_reach(tmp_path / "b", "www-data:x:33:deploy,www-data", PASSWD + "\nweb:x:1005:33::/h:/bin/sh",
                         "nginx php-fpm8.3")
    assert out.splitlines() == ["user in group www-data: deploy", "user in group www-data: web",
                                "process running as www-data: php-fpm8.3"]

