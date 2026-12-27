"""deploy/tools/check-alert-delivery.sh (migration 0054 deploy coupling). Every case runs in its own directory with a
fake systemctl / psql and its own fake root, so nothing depends on the runner (no real systemd, unit or server). The
fake root also holds the API's release and the two process trees (RG-1), built with deploy/tools/release-trees.sh."""

import itertools
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_deploy_release_trees import NEW, OLD, TREES, deployed, fake_api_release, group, run, tool_env

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "tools" / "check-alert-delivery.sh"
DROPIN = Path(__file__).resolve().parents[2] / "deploy/systemd/hyperchat-alert-delivery.service.d/payment-alert-bot.conf"
TOKEN_FILE = "etc/hyperchat-alerts/payment-alert-bot.token"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None or os.name == "nt", reason="needs a POSIX bash")
START, EARLIER = "a" * 32, "b" * 32  # systemd's id of the unit's present start and of the one before
STARTED = '{"level": "INFO", "logger": "hyperchat.alerts", "msg": "alert notifier started", "delivery_enabled": true}'
WAITS = ('{"level": "WARNING", "logger": "hyperchat.alerts", '
         '"msg": "alert delivery waits: Discord did not confirm the bot", "reason": "discord_timeout"}')
GOOD_ENV = "HYPERCHAT_DB_USER=hyperchat_alertdelivery\nHYPERCHAT_APP_ENV=production\n"
UNITS = {"dev": "hyperchat-alert-delivery.service", "prod": "hyperchat-prod-alert-delivery.service"}
_case = itertools.count()


def fake(path: Path, body: str) -> str:
    path.write_text("#!/usr/bin/env bash\n" + body + "\n")
    path.chmod(0o755)
    return str(path)


def check(tmp_path, mode, *, installed=True, active=True, head="0054", env_text=GOOD_ENV, env="prod",
          systemctl="fake", trees="ready", owner=True, pgroup=None, unit_text="[Service]\n", token_mode=None,
          journal=((START, STARTED),), start=START, journalctl="fake", wait="0"):
    """One run of the script in a fresh directory. env_text None = no env file; systemctl 'missing' = no such
    command; systemctl 'broken' = it fails for every call. trees: 'ready' = OLD deployed to the API and both process
    trees; 'missing' = the API's release only; 'differs' = the monitor's copy was changed; 'stale' = the API and alert
    delivery run NEW, the monitor still OLD. `pre` always checks release OLD. journal: (start id, line) pairs, answered
    only for the start asked for; a line may come later: (start id, line, reads before it appears)."""
    d = tmp_path / f"case{next(_case)}"
    d.mkdir()
    if systemctl == "fake":
        cat = d / "unit.txt"  # what `systemctl cat` prints: the unit and its drop-ins
        cat.write_text(unit_text)
        cmd = fake(d / "systemctl", f'case "$1" in cat) {f"cat {cat}; exit 0" if installed else "exit 1"};; '
                                    f'is-active) exit {0 if active else 3};; '
                                    f'show) [ "$*" = "show -p InvocationID --value {UNITS[env]}" ] || exit 9; '
                                    f'echo "{start}"; exit 0;; esac; exit 9')
    elif systemctl == "broken":
        cmd = fake(d / "systemctl", "exit 1")
    else:
        cmd = str(d / "no-such-systemctl")
    psql = fake(d / "psql", f'echo "{head}"')
    reads = d / "reads.txt"
    lines = "\n".join(f"""[ "$n" -gt {(*entry, 0)[2]} ] && [ "${{@: -1}}" = "_SYSTEMD_INVOCATION_ID={entry[0]}" ] """
                      f"""&& echo '{entry[1]}'""" for entry in journal)
    log = fake(d / "journalctl", f'echo x >>"{reads}"; n=$(wc -l <"{reads}")\n{lines}\nexit 0')
    if journalctl == "broken":
        log = fake(d / "journalctl", "exit 1")
    elif journalctl == "missing":
        log = str(d / "no-such-journalctl")
    root = d / "root"
    if trees == "missing":  # the API runs OLD; the process trees were never created
        fake_api_release(root, env, OLD)
        (root / TREES[env][0] / "current").symlink_to(f"releases/{OLD}")
    else:
        deployed(root, env, OLD)
    if trees == "differs":
        (root / TREES[env][2] / "releases" / OLD / "backend/app/alert_delivery.py").write_text("# tampered\n")
    if trees == "stale":
        fake_api_release(root, env, NEW)
        assert run(root, "copy", env, NEW)[0] == 0
        for tree in TREES[env][:2]:
            (root / tree / "current").unlink()
            (root / tree / "current").symlink_to(f"releases/{NEW}")
    target = root / ("etc/hyperchat-prod-alerts" if env == "prod" else "etc/hyperchat-alerts")
    target.mkdir(parents=True)
    if env_text is not None:
        (target / "alert-delivery.env").write_text(env_text)
    if token_mode is not None:  # the credential file: never a real token (the script only stats it)
        (root / TOKEN_FILE).write_text("TEST-ONLY-not-a-token\n")
        (root / TOKEN_FILE).chmod(token_mode)
    args = [mode, env, OLD] if mode == "pre" else [mode, env]
    out = subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True,
                         env={**tool_env(root, owner=owner, pgroup=pgroup), "HYPERCHAT_CHECK_SYSTEMCTL": cmd,
                              "HYPERCHAT_CHECK_PSQL": psql, "HYPERCHAT_CHECK_JOURNALCTL": log,
                              "HYPERCHAT_CHECK_WAIT": wait,
                              "HYPERCHAT_CHECK_ROOTGROUP": group()})
    return out.returncode, out.stdout


@pytest.mark.parametrize("env", ["dev", "prod"])
def test_pre_allows_only_an_installed_unit_with_its_env(tmp_path, env):
    code, out = check(tmp_path, "pre", env=env)
    assert code == 0 and out.startswith("OK"), out
    assert check(tmp_path, "pre", env=env, trees="stale")[0] == 0  # before the switch: OLD is in both trees


@pytest.mark.parametrize("env", ["dev", "prod"])
@pytest.mark.parametrize("case, kwargs, says", [
    ("unit not installed", {"installed": False}, "do not apply migration 0054"),
    ("systemctl missing", {"systemctl": "missing"}, "not available"),
    ("systemctl failing", {"systemctl": "broken"}, "do not apply migration 0054"),
    ("env file missing", {"env_text": None}, "missing, unreadable or empty"),
    ("env file empty", {"env_text": ""}, "missing, unreadable or empty"),
    ("env file for another role", {"env_text": "HYPERCHAT_DB_USER=hyperchat_app\n"}, "does not set"),
    # RG-1: the unit runs from its own tree, so a release missing or altered there is a unit that cannot start
    ("release not in the process trees", {"trees": "missing"}, "is not ready in the alert delivery"),
    ("monitor copy differs from the API's", {"trees": "differs"}, "differs from"),
    ("trees not root-owned", {"owner": False}, "(want root:"),
    ("trees in the API's group", {"pgroup": "hyperchat"}, ":hyperchat 750)"),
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
    out = subprocess.run(["bash", str(SCRIPT), "pre", "prod", OLD], capture_output=True, text=True,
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


@pytest.mark.parametrize("env", ["dev", "prod"])
def test_post_passes_when_the_present_start_passed_its_start_check(tmp_path, env):
    code, out = check(tmp_path, "post", env=env)  # without a bot id nothing is checked: the line comes at once
    assert code == 0 and "has passed its start check" in out, out
    assert check(tmp_path, "post", env=env, journal=((START, WAITS), (START, STARTED)))[0] == 0  # after an outage
    # just started: the check waits a little for the line
    assert check(tmp_path, "post", env=env, journal=((START, STARTED, 1),), wait="3")[0] == 0


@pytest.mark.parametrize("env", ["dev", "prod"])
@pytest.mark.parametrize("case, kwargs, says", [
    ("waiting for Discord", {"journal": ((START, WAITS),)}, "no alert is being sent yet"),
    ("only an earlier start passed", {"journal": ((EARLIER, STARTED), (START, WAITS))},
     "no alert is being sent yet"),
    ("nothing in the journal", {"journal": ()}, "does not show that"),
    ("only an earlier start in the journal", {"journal": ((EARLIER, STARTED),)}, "does not show that"),
    ("no start id", {"start": ""}, "could not be identified"),
    ("journal unreadable", {"journalctl": "broken"}, "journal could not be read"),
    ("journalctl missing", {"journalctl": "missing"}, "journal could not be read"),
])
def test_post_refuses_an_active_unit_not_shown_to_have_passed_its_start_check(tmp_path, env, case, kwargs, says):
    code, out = check(tmp_path, "post", env=env, **kwargs)
    assert code == 1 and out.startswith("FAIL") and says in out, (case, out)


@pytest.mark.parametrize("env", ["dev", "prod"])
@pytest.mark.parametrize("trees, says", [("stale", "the releases differ"), ("differs", "differs from"),
                                         ("missing", "is none but the API runs")])
def test_post_refuses_at_0054_unless_all_three_run_the_same_intact_release(tmp_path, env, trees, says):
    code, out = check(tmp_path, "post", env=env, head="0056", trees=trees)
    assert code == 1 and "releases do not match" in out and says in out, out
    assert check(tmp_path, "post", env=env, head="0053", trees=trees)[0] == 0  # below 0054 the worker delivers


def test_usage():
    assert subprocess.run(["bash", str(SCRIPT), "deploy", "prod"], capture_output=True).returncode == 2
    assert subprocess.run(["bash", str(SCRIPT), "pre", "staging"], capture_output=True).returncode == 2
    assert subprocess.run(["bash", str(SCRIPT), "pre", "prod"], capture_output=True).returncode == 2  # no release id


# The DEV payment-alert bot's token as the systemd credential discord-bot-token (drop-in payment-alert-bot.conf; its
# content is checked statically in tests/test_alert_delivery.py, which also runs off Linux).
UNIT_WITH_DROPIN = "[Service]\nUser=hyperchat-alerts\n# /etc/systemd/system/x.d/payment-alert-bot.conf\n"


def with_dropin(extra: str = "") -> str:
    return UNIT_WITH_DROPIN + DROPIN.read_text() + extra


def test_pre_passes_a_root_only_credential_without_an_environment_token(tmp_path):
    example = (DROPIN.parents[2] / "alert-delivery.env.example").read_text()  # names the variable in comments only
    for env_text in (GOOD_ENV, example):
        code, out = check(tmp_path, "pre", env="dev", unit_text=with_dropin(), token_mode=0o600, env_text=env_text)
        assert code == 0 and "OK    discord-bot-token credential: root-only file, no environment token" in out, out
    # without the drop-in nothing changes: production keeps its environment token
    env_token = GOOD_ENV + "HYPERCHAT_DISCORD_BOT_TOKEN=TEST-ONLY\n"
    code, out = check(tmp_path, "pre", env="dev", env_text=env_token)
    assert code == 0 and "credential" not in out, out


@pytest.mark.parametrize("case, kwargs, says", [
    ("credential file missing", {}, "is missing or not a regular file"),
    ("credential file readable by its group", {"token_mode": 0o640}, "(want "),
    ("credential file readable by anyone", {"token_mode": 0o644}, "(want "),
    ("environment token beside it", {"token_mode": 0o600,
                                     "env_text": GOOD_ENV + "HYPERCHAT_DISCORD_BOT_TOKEN=TEST-ONLY\n"}, "beside the"),
    ("empty environment token beside it", {"token_mode": 0o600,
                                           "env_text": GOOD_ENV + "HYPERCHAT_DISCORD_BOT_TOKEN=\n"}, "beside the"),
    ("exported environment token", {"token_mode": 0o600,
                                    "env_text": GOOD_ENV + "export hyperchat_discord_bot_token=x\n"}, "beside the"),
    ("unit Environment= token", {"token_mode": 0o600,
                                 "unit_text": with_dropin("Environment=HYPERCHAT_DISCORD_BOT_TOKEN=TEST-ONLY\n")},
     "in Environment="),
    ("relative credential path", {"token_mode": 0o600,
                                  "unit_text": "[Service]\nLoadCredential=discord-bot-token:payment-alert-bot.token\n"},
     "not an absolute file path"),
])
def test_pre_refuses_a_credential_that_is_not_root_only_or_has_an_environment_token_beside_it(
        tmp_path, case, kwargs, says):
    kwargs.setdefault("unit_text", with_dropin())
    code, out = check(tmp_path, "pre", env="dev", **kwargs)
    assert code == 1 and out.splitlines()[-1].startswith("FAIL") and says in out, (case, out)
    assert "TEST-ONLY-not-a-token" not in out  # the file is stat'ed, never read


def test_pre_refuses_a_credential_symlink(tmp_path):
    code, out = check(tmp_path, "pre", env="dev", unit_text=with_dropin().replace(
        "payment-alert-bot.token", "link.token"), token_mode=0o600)
    assert code == 1 and "is missing or not a regular file" in out  # link.token does not exist yet
    root = next(tmp_path.glob("case*/root"))
    (root / "etc/hyperchat-alerts/link.token").symlink_to("payment-alert-bot.token")
    out = subprocess.run(["bash", str(SCRIPT), "pre", "dev", OLD], capture_output=True, text=True,
                         env={**tool_env(root), "HYPERCHAT_CHECK_ROOTGROUP": group(),
                              "HYPERCHAT_CHECK_SYSTEMCTL": str(root.parent / "systemctl"),
                              "HYPERCHAT_CHECK_PSQL": str(root.parent / "psql")})
    assert out.returncode == 1 and "is missing or not a regular file" in out.stdout, out.stdout
