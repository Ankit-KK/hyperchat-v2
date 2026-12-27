"""deploy/tools/release-trees.sh (RG-1): alert delivery and the payment monitor run from their own root-owned copies of
the API's release, switched (and rolled back) together with the API's `current`. Every case runs against a fake root
owned by the test user (the tool's owner and group are overridden); nothing touches a real /opt."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[2] / "deploy" / "tools" / "release-trees.sh"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None or os.name == "nt", reason="needs a POSIX bash")
# environment -> (API tree, alert delivery tree, payment monitor tree), relative to the fake root
TREES = {"dev": ("opt/hyperchat", "opt/hyperchat-alerts", "opt/hyperchat-paymonitor", "opt/hyperchat-rates",
                 "opt/hyperchat-invscan"),
         "prod": ("opt/hyperchat-prod", "opt/hyperchat-prod-alerts", "opt/hyperchat-prod-paymonitor",
                  "opt/hyperchat-prod-rates", "opt/hyperchat-prod-invscan")}
OLD, NEW, PREV = "0123456789ab", "fedcba987654", "aaaabbbbcccc"


def group() -> str:
    import grp  # POSIX only, like every case here
    return grp.getgrgid(os.getgid()).gr_name


def fake_api_release(root: Path, env: str, rid: str) -> Path:
    """The API's release <rid> as deploy/README.md steps 1-3 build it: backend/ with RELEASE, database/, a venv whose
    python is a relative link and whose lib64 links to lib."""
    rel = root / TREES[env][0] / "releases" / rid
    (rel / "backend/app").mkdir(parents=True)
    (rel / "backend/RELEASE").write_text(rid + "\n")
    (rel / "backend/app/alert_delivery.py").write_text(f"# release {rid}\n")
    (rel / "database").mkdir()
    (rel / "database/env.py").write_text("")
    (rel / "venv/bin").mkdir(parents=True)
    (rel / "venv/lib").mkdir()
    (rel / "venv/bin/python3.14").write_text("")
    (rel / "venv/bin/python").symlink_to("python3.14")
    (rel / "venv/lib64").symlink_to("lib")
    for path in [rel, *rel.rglob("*")]:
        if not path.is_symlink():
            path.chmod(0o750 if path.is_dir() else 0o640)
    return rel


def fake_trees(root: Path, env: str) -> None:
    """The two empty process trees, as `install -d -o root -g <user> -m 750` creates them once."""
    for tree in TREES[env][1:]:
        (root / tree / "releases").mkdir(parents=True)
        (root / tree).chmod(0o750)
        (root / tree / "releases").chmod(0o750)


def tool_env(root: Path, *, owner: bool = True, pgroup: str | None = None) -> dict[str, str]:
    env = {**os.environ, "HYPERCHAT_CHECK_PREFIX": str(root), "HYPERCHAT_CHECK_PGROUP": pgroup or group()}
    if owner:  # without it the tool wants root, which no file of the fake root is
        import pwd
        env["HYPERCHAT_CHECK_OWNER"] = pwd.getpwuid(os.getuid()).pw_name
    return env


def run(root: Path, *args: str, **kwargs) -> tuple[int, str]:
    out = subprocess.run(["bash", str(TOOL), *args], capture_output=True, text=True, env=tool_env(root, **kwargs),
                         timeout=60)
    return out.returncode, out.stdout + out.stderr


def currents(root: Path, env: str) -> list[str | None]:
    return [os.readlink(root / t / "current") if (root / t / "current").is_symlink() else None for t in TREES[env]]


def deployed(root: Path, env: str, rid: str = OLD) -> Path:
    """API release <rid> built, copied into both trees and switched: a correct running layout."""
    fake_api_release(root, env, rid)
    if not (root / TREES[env][1]).exists():
        fake_trees(root, env)
    for step in ("copy", "switch"):
        code, out = run(root, step, env, rid)
        assert code == 0, out
    return root


@pytest.mark.parametrize("env", TREES)
def test_copy_makes_root_owned_identical_copies_closed_to_other(tmp_path, env):
    fake_api_release(tmp_path, env, OLD)
    fake_trees(tmp_path, env)
    code, out = run(tmp_path, "copy", env, OLD)
    assert code == 0 and out.count("OK") == len(TREES[env]) - 1, out  # one per process tree
    for tree in TREES[env][1:]:
        copy = tmp_path / tree / "releases" / OLD
        assert (copy / "backend/RELEASE").read_text() == OLD + "\n"
        assert not (copy / "database").exists()  # backend/ and venv/ only: no migrations in the process trees
        assert os.readlink(copy / "venv/bin/python") == "python3.14" and os.readlink(copy / "venv/lib64") == "lib"
        for path in [copy, *copy.rglob("*")]:
            if not path.is_symlink():
                assert path.stat().st_mode & 0o7777 == (0o750 if path.is_dir() else 0o640), path
                assert path.stat().st_gid == os.getgid()
        assert not list((tmp_path / tree / "releases").glob(".copy-*"))  # no temporary left behind
    assert currents(tmp_path, env) == [None] * len(TREES[env])  # copy never switches
    assert run(tmp_path, "copy", env, OLD)[1].count("already identical") == len(TREES[env]) - 1  # idempotent


@pytest.mark.parametrize("env", TREES)
def test_switch_points_all_three_at_one_release(tmp_path, env):
    deployed(tmp_path, env)
    assert currents(tmp_path, env) == [f"releases/{OLD}"] * len(TREES[env])
    code, out = run(tmp_path, "verify", env)
    assert code == 0 and out.startswith("OK"), out
    assert run(tmp_path, "verify", env, OLD)[0] == 0


@pytest.mark.parametrize("env", TREES)
def test_rollback_switches_all_three_back_together(tmp_path, env):
    deployed(tmp_path, env, OLD)
    deployed(tmp_path, env, NEW)
    assert currents(tmp_path, env) == [f"releases/{NEW}"] * len(TREES[env])
    code, out = run(tmp_path, "switch", env, OLD)  # the rollback
    assert code == 0 and out.count("OK") == len(TREES[env]), out
    assert currents(tmp_path, env) == [f"releases/{OLD}"] * len(TREES[env])
    assert run(tmp_path, "verify", env)[0] == 0


@pytest.mark.parametrize("env", TREES)
def test_rollback_to_a_release_the_trees_never_had_needs_a_copy_first(tmp_path, env):
    fake_api_release(tmp_path, env, PREV)  # e.g. the release before RG-1: only the API has it
    deployed(tmp_path, env, NEW)
    code, out = run(tmp_path, "switch", env, PREV)
    assert code == 1 and "nothing switched" in out and f"copy {env} {PREV}" in out, out
    assert currents(tmp_path, env) == [f"releases/{NEW}"] * len(TREES[env])  # not even the API's link moved
    assert run(tmp_path, "copy", env, PREV)[0] == 0
    assert run(tmp_path, "switch", env, PREV)[0] == 0
    assert currents(tmp_path, env) == [f"releases/{PREV}"] * len(TREES[env])


def _alerts_copy_missing(root, env):
    shutil.rmtree(root / TREES[env][1] / "releases" / NEW)


def _monitor_copy_differs(root, env):
    (root / TREES[env][2] / "releases" / NEW / "backend/app/alert_delivery.py").write_text("# tampered\n")


def _alerts_copy_group_writable(root, env):
    (root / TREES[env][1] / "releases" / NEW / "backend/app/alert_delivery.py").chmod(0o660)


def _monitor_copy_open_to_other(root, env):
    (root / TREES[env][2] / "releases" / NEW / "backend/RELEASE").chmod(0o644)


def _alerts_tree_open_to_other(root, env):
    (root / TREES[env][1]).chmod(0o755)


@pytest.mark.parametrize("env", TREES)
@pytest.mark.parametrize("break_it,says", [
    (_alerts_copy_missing, "is not a release of"), (_monitor_copy_differs, "differs from"),
    (_alerts_copy_group_writable, " 660"), (_monitor_copy_open_to_other, " 644"),
    (_alerts_tree_open_to_other, "(want"),
])
def test_switch_refuses_and_changes_nothing_unless_every_tree_is_ready(tmp_path, env, break_it, says):
    deployed(tmp_path, env, OLD)
    fake_api_release(tmp_path, env, NEW)
    assert run(tmp_path, "copy", env, NEW)[0] == 0
    break_it(tmp_path, env)
    code, out = run(tmp_path, "switch", env, NEW)
    assert code == 1 and "nothing switched" in out and says in out, out
    assert currents(tmp_path, env) == [f"releases/{OLD}"] * len(TREES[env])


@pytest.mark.parametrize("env", TREES)
def test_copy_refuses_missing_or_wrongly_moded_trees_and_a_different_existing_copy(tmp_path, env):
    fake_api_release(tmp_path, env, OLD)
    code, out = run(tmp_path, "copy", env, OLD)  # no tree yet: never created on the fly (no mkdir -p)
    assert code == 1 and "missing (create it once: install -d" in out, out
    assert not (tmp_path / TREES[env][1]).exists()
    fake_trees(tmp_path, env)
    (tmp_path / TREES[env][2] / "releases").chmod(0o770)
    code, out = run(tmp_path, "copy", env, OLD)
    assert code == 1 and "770 (want" in out, out
    (tmp_path / TREES[env][2] / "releases").chmod(0o750)
    assert run(tmp_path, "copy", env, NEW)[1].startswith("FAIL  ")  # the API has no release NEW
    assert run(tmp_path, "copy", env, OLD)[0] == 0
    (tmp_path / TREES[env][1] / "releases" / OLD / "backend/app/alert_delivery.py").write_text("# tampered\n")
    code, out = run(tmp_path, "copy", env, OLD)
    assert code == 1 and "exists and differs" in out, out


@pytest.mark.parametrize("env", TREES)
def test_verify_refuses_a_wrong_owner_group_or_mismatched_release(tmp_path, env):
    deployed(tmp_path, env)
    code, out = run(tmp_path, "verify", env, owner=False)  # the tool wants root; the fake files are the test user's
    assert code == 1 and "(want root:" in out, out
    code, out = run(tmp_path, "verify", env, pgroup="rg1-no-such-group")
    assert code == 1 and ":rg1-no-such-group 750)" in out, out
    deployed(tmp_path, env, NEW)
    monitor = tmp_path / TREES[env][2] / "current"
    monitor.unlink()
    monitor.symlink_to(f"releases/{OLD}")  # the monitor left behind on the old release
    code, out = run(tmp_path, "verify", env)
    assert code == 1 and f"is {OLD} but the API runs {NEW}" in out, out
    assert run(tmp_path, "verify", env, NEW)[0] == 0  # pre-switch form: both copies of NEW are present and intact


@pytest.mark.parametrize("args", [[], ["copy", "dev"], ["copy", "dev", "../../etc"], ["switch", "prod", "HEAD"],
                                  ["verify", "staging"], ["deploy", "dev", OLD], ["verify", "dev", "a/b"]])
def test_usage(tmp_path, args):
    assert run(tmp_path, *args)[0] == 2


OPTIONAL = {"dev": "opt/hyperchat-", "prod": "opt/hyperchat-prod-"}


@pytest.mark.parametrize("name", ["stripemon", "ledger", "settle"])
@pytest.mark.parametrize("env", TREES)
def test_an_optional_tree_is_ignored_until_created_then_deployed_with_the_others(tmp_path, env, name):
    """The Stripe monitor (0088, W8), the ledger poster and the settlement sync (0099): not installed, the deploy is
    unchanged (every case above has no such tree); once created, copy, switch and verify hold it to the
    same rules, and a broken one stops the switch."""
    deployed(tmp_path, env, OLD)
    tree = tmp_path / (OPTIONAL[env] + name)
    assert not tree.exists()
    (tree / "releases").mkdir(parents=True)
    tree.chmod(0o750)
    (tree / "releases").chmod(0o750)
    assert run(tmp_path, "verify", env)[0] == 1  # created: now it must hold the running release
    for step in ("copy", "switch"):
        assert run(tmp_path, step, env, OLD)[0] == 0
    assert os.readlink(tree / "current") == f"releases/{OLD}"
    assert run(tmp_path, "verify", env)[0] == 0
    fake_api_release(tmp_path, env, NEW)
    assert run(tmp_path, "copy", env, NEW)[0] == 0
    (tree / "releases" / NEW / "backend/RELEASE").chmod(0o644)  # open to other
    code, out = run(tmp_path, "switch", env, NEW)
    assert code == 1 and "nothing switched" in out, out
    assert currents(tmp_path, env) == [f"releases/{OLD}"] * len(TREES[env])
