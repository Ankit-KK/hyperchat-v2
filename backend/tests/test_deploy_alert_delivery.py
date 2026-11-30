"""deploy/tools/check-alert-delivery.sh (migration 0054 deploy coupling), with fake systemctl / psql: never a server."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "tools" / "check-alert-delivery.sh"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None or os.name == "nt", reason="needs a POSIX bash")


def fake(tmp_path: Path, name: str, body: str) -> str:
    path = tmp_path / name
    path.write_text("#!/usr/bin/env bash\n" + body + "\n")
    path.chmod(0o755)
    return str(path)


def check(tmp_path, mode, *, installed=True, active=True, head="0054", envfile=True, env="prod"):
    systemctl = fake(tmp_path, "systemctl", f'case "$1" in cat) exit {0 if installed else 1};; '
                                            f'is-active) exit {0 if active else 3};; esac; exit 9')
    psql = fake(tmp_path, "psql", f'echo "{head}"')
    root = tmp_path / "root"
    target = root / ("etc/hyperchat-prod-alerts" if env == "prod" else "etc/hyperchat-alerts")
    target.mkdir(parents=True, exist_ok=True)
    if envfile:
        (target / "alert-delivery.env").write_text("HYPERCHAT_DB_USER=hyperchat_alertdelivery\n")
    out = subprocess.run(["bash", str(SCRIPT), mode, env], capture_output=True, text=True,
                         env={**os.environ, "HYPERCHAT_CHECK_SYSTEMCTL": systemctl, "HYPERCHAT_CHECK_PSQL": psql,
                              "HYPERCHAT_CHECK_PREFIX": str(root)})
    return out.returncode, out.stdout


@pytest.mark.parametrize("env", ["dev", "prod"])
def test_pre_refuses_a_0054_upgrade_without_the_delivery_unit_or_its_env(tmp_path, env):
    assert check(tmp_path, "pre", env=env)[0] == 0
    code, out = check(tmp_path, "pre", installed=False, env=env)
    assert code == 1 and "do not apply migration 0054" in out
    code, out = check(tmp_path, "pre", envfile=False, env=env)
    assert code == 1 and "missing" in out


def test_post_fails_at_0054_or_later_unless_delivery_is_active(tmp_path):
    assert check(tmp_path, "post", head="0054", active=True)[0] == 0
    code, out = check(tmp_path, "post", head="0055", active=False)
    assert code == 1 and "no operator alert reaches anyone" in out
    assert check(tmp_path, "post", head="0053", active=False)[0] == 0  # the worker still delivers below 0054
    assert check(tmp_path, "post", head="", active=True)[0] == 1  # an unreadable head fails closed


def test_usage():
    assert subprocess.run(["bash", str(SCRIPT), "deploy", "prod"], capture_output=True).returncode == 2
