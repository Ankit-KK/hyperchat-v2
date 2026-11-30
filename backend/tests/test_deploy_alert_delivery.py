"""deploy/tools/check-alert-delivery.sh (migration 0054 deploy coupling). Every case runs in its own directory with a
fake systemctl / psql and its own fake root, so nothing depends on the runner (no real systemd, unit or server)."""

import itertools
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "tools" / "check-alert-delivery.sh"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None or os.name == "nt", reason="needs a POSIX bash")
GOOD_ENV = "HYPERCHAT_DB_USER=hyperchat_alertdelivery\nHYPERCHAT_APP_ENV=production\n"
_case = itertools.count()


def fake(path: Path, body: str) -> str:
    path.write_text("#!/usr/bin/env bash\n" + body + "\n")
    path.chmod(0o755)
    return str(path)


def check(tmp_path, mode, *, installed=True, active=True, head="0054", env_text=GOOD_ENV, env="prod",
          systemctl="fake"):
    """One run of the script in a fresh directory. env_text None = no env file; systemctl 'missing' = no such
    command; systemctl 'broken' = it fails for every call."""
    d = tmp_path / f"case{next(_case)}"
    d.mkdir()
    if systemctl == "fake":
        cmd = fake(d / "systemctl", f'case "$1" in cat) {"echo [Service]; exit 0" if installed else "exit 1"};; '
                                    f'is-active) exit {0 if active else 3};; esac; exit 9')
    elif systemctl == "broken":
        cmd = fake(d / "systemctl", "exit 1")
    else:
        cmd = str(d / "no-such-systemctl")
    psql = fake(d / "psql", f'echo "{head}"')
    root = d / "root"
    target = root / ("etc/hyperchat-prod-alerts" if env == "prod" else "etc/hyperchat-alerts")
    target.mkdir(parents=True)
    if env_text is not None:
        (target / "alert-delivery.env").write_text(env_text)
    out = subprocess.run(["bash", str(SCRIPT), mode, env], capture_output=True, text=True,
                         env={**os.environ, "HYPERCHAT_CHECK_SYSTEMCTL": cmd, "HYPERCHAT_CHECK_PSQL": psql,
                              "HYPERCHAT_CHECK_PREFIX": str(root)})
    return out.returncode, out.stdout


@pytest.mark.parametrize("env", ["dev", "prod"])
def test_pre_allows_only_an_installed_unit_with_its_env(tmp_path, env):
    code, out = check(tmp_path, "pre", env=env)
    assert code == 0 and out.startswith("OK")


@pytest.mark.parametrize("env", ["dev", "prod"])
@pytest.mark.parametrize("case, kwargs, says", [
    ("unit not installed", {"installed": False}, "do not apply migration 0054"),
    ("systemctl missing", {"systemctl": "missing"}, "not available"),
    ("systemctl failing", {"systemctl": "broken"}, "do not apply migration 0054"),
    ("env file missing", {"env_text": None}, "missing, unreadable or empty"),
    ("env file empty", {"env_text": ""}, "missing, unreadable or empty"),
    ("env file for another role", {"env_text": "HYPERCHAT_DB_USER=hyperchat_app\n"}, "does not set"),
])
def test_pre_refuses_a_0054_upgrade_whenever_it_cannot_prove_delivery(tmp_path, env, case, kwargs, says):
    code, out = check(tmp_path, "pre", env=env, **kwargs)
    assert (code, out.startswith("FAIL")) == (1, True), (case, out)
    assert says in out, (case, out)


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads any file")
def test_pre_refuses_an_unreadable_env_file(tmp_path):
    d = tmp_path / "unreadable"
    d.mkdir()
    systemctl = fake(d / "systemctl", 'case "$1" in cat) echo [Service];; esac')
    target = d / "root/etc/hyperchat-prod-alerts"
    target.mkdir(parents=True)
    (target / "alert-delivery.env").write_text(GOOD_ENV)
    (target / "alert-delivery.env").chmod(0)
    out = subprocess.run(["bash", str(SCRIPT), "pre", "prod"], capture_output=True, text=True,
                         env={**os.environ, "HYPERCHAT_CHECK_SYSTEMCTL": systemctl,
                              "HYPERCHAT_CHECK_PREFIX": str(d / "root")})
    assert out.returncode == 1 and "unreadable" in out.stdout


def test_post_fails_at_0054_or_later_unless_delivery_is_active(tmp_path):
    assert check(tmp_path, "post", head="0054", active=True)[0] == 0
    code, out = check(tmp_path, "post", head="0055", active=False)
    assert code == 1 and "no operator alert reaches anyone" in out
    assert check(tmp_path, "post", head="0053", active=False)[0] == 0  # the worker still delivers below 0054
    assert check(tmp_path, "post", head="", active=True)[0] == 1  # an unreadable head fails closed
    assert check(tmp_path, "post", head="0054", systemctl="missing")[0] == 1
    assert check(tmp_path, "post", head="0054", systemctl="broken")[0] == 1


def test_usage():
    assert subprocess.run(["bash", str(SCRIPT), "deploy", "prod"], capture_output=True).returncode == 2
    assert subprocess.run(["bash", str(SCRIPT), "pre", "staging"], capture_output=True).returncode == 2
