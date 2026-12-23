"""migrations/load_once.py: one Alembic command executes each migration file once, and sharing changes nothing. No database."""

import importlib.util
import io
import json
import os
import subprocess
import sys
import types
from collections import Counter
from pathlib import Path

import alembic.op
import pytest
from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory

DATABASE = Path(__file__).resolve().parents[1]
MIGRATIONS = DATABASE / "migrations"
FILES = {p.name for p in (MIGRATIONS / "versions").glob("*.py")} | {"runtime_roles.py"}
# The only files one command may execute more than once: a later migration replaces `op` on its OWN copy and calls
# upgrade() to collect the old SQL, which it re-renders or restores. The number is the most copies one command (the whole
# chain up, or down) takes today: more of them, or a copy of another file, fails until it is added here on purpose.
PRIVATE_COPIES = {
    "0022": 5,  # 0040 (once more through 0045 for 9025) and 0041: the KYC core functions they re-render, and restore
    "0023": 4,  # 0045 (once more through 9025) and 9025: the enforcement functions they change
    "0024": 1,  # 9029: the session guard, whose expiry it compares with the clock
    "0025": 1,  # 9029: three step-up functions, the same
    "0027": 6,  # 0037 and 0038 (each once more through 9025) and 0042: the step-up guard's text
    "0029": 1,  # 0071: the payment integrity functions it extends to Stripe
    "0032": 1,  # 0034's downgrade: the reversal functions as they were
    "0034": 4,  # 0035, and 0071 and 0085 through 0035: the accounting functions
    "0038": 1,  # 9025: the invitation without a passkey, whose administrator must be signed in
    "0040": 3,  # 0045 (once more through 9025): the provider-account functions it changes
    "0041": 1,  # 9027: the payout hold and refresh functions, whose administrator must be signed in
    "0042": 1,  # 0091: the activation block it extends
    "0050": 3,  # 0052: the exchange-rate writer with its finite-rate check
    "0051": 1,  # 0052's downgrade: the unconfirmed-signup guard as it was
    "0062": 2,  # 9026: the agency rejection it gives a passkey; 9027: the approval's administrator must be signed in
    "0063": 1,  # 9027: the owner invitation's two functions, the same
    "0064": 1,  # 9027: the review of a partnership, the same
}
UNSHARED = importlib.util.spec_from_file_location  # Python's own, taken before conftest.py's fixture replaces it
# Python's own report of every module body it executes, whoever loads it and however (it does not know load_once).
COUNT = """
import collections, json, pathlib, sys
ran = collections.Counter()
def hook(event, args):
    if event == "exec" and getattr(args[0], "co_name", "") == "<module>":
        path = pathlib.Path(args[0].co_filename)
        if path.parent.name == "versions" or path.name == "runtime_roles.py":
            ran[path.name] += 1
sys.addaudithook(hook)
from alembic.config import main
main(argv=sys.argv[1:], prog="alembic")
print("RAN " + json.dumps(ran), file=sys.stderr)
"""


def executions(*command: str) -> Counter:
    env = {**os.environ, "HYPERCHAT_MIGRATION_DSN": "postgresql+psycopg://nobody@/none", "PYTHONUTF8": "1"}
    r = subprocess.run([sys.executable, "-c", COUNT, *command, "--sql"], cwd=DATABASE, env=env, text=True,
                       encoding="utf-8", capture_output=True, timeout=240)
    assert r.returncode == 0, r.stderr[-2000:]
    return Counter(json.loads(next(line for line in r.stderr.splitlines() if line.startswith("RAN "))[4:]))


def module_of(name: str) -> types.ModuleType:
    (path,) = (MIGRATIONS / "versions").glob(f"{name}_*.py")
    spec = importlib.util.spec_from_file_location(f"_test_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("command", [("upgrade", "base:head"), ("downgrade", "head:base")], ids=lambda c: c[0])
def test_one_command_executes_each_file_once(command):
    """The guard against the slowdown of 2026-12 (18,000 executions for 121 files)."""
    ran = executions(*command)
    assert set(ran) == FILES
    too_often = {name: n for name, n in ran.items() if n > 1 + PRIVATE_COPIES.get(name[:4], 0)}
    assert not too_often, f"executed more often than once plus PRIVATE_COPIES: {too_often}"


def _state(value, seen: set) -> object:
    """What a module holds, down to the modules it loaded itself. repr shows a list, dict, set or text changed in place."""
    if isinstance(value, types.ModuleType) and value is not alembic.op and "versions" in str(getattr(value, "__file__", "")):
        if id(value) in seen:
            return id(value)
        seen.add(id(value))
        return {k: _state(v, seen) for k, v in vars(value).items() if k != "__builtins__"}
    return repr(value)


def revisions_and_sql() -> tuple[list, dict]:
    """Load the chain now, and render each revision's upgrade (in order) and downgrade (in reverse) as offline SQL."""
    cfg = Config(str(DATABASE / "alembic.ini"))
    cfg.set_main_option("script_location", str(MIGRATIONS))
    revisions = list(ScriptDirectory.from_config(cfg).walk_revisions())  # newest first
    sql = {}
    for way, chain in (("upgrade", revisions[::-1]), ("downgrade", revisions)):
        for revision in chain:
            out = io.StringIO()
            context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": out})
            with Operations.context(context):
                getattr(revision.module, way)()
            sql[revision.revision, way] = out.getvalue()
    return revisions, sql


def test_every_revision_renders_the_same_sql_as_without_sharing(monkeypatch):
    """Up and down, byte for byte, against a load in which every caller executes its own copies, as before load_once.
    This one unshared load per run is what every single command used to cost, and it grows with each long chain."""
    revisions, shared = revisions_and_sql()
    monkeypatch.setattr(importlib.util, "spec_from_file_location", UNSHARED)
    _, unshared = revisions_and_sql()
    assert len(shared) == 2 * len(revisions) == 2 * (len(FILES) - 1) and any(shared.values())
    assert [key for key in unshared if shared[key] != unshared[key]] == []


def test_running_every_migration_changes_no_shared_module(shared_migration_files):
    """Sharing is right only while the migrations treat what they load as constants (or set `op` on their own copy)."""
    states = []

    def note(shared: dict) -> None:
        states.append({path: _state(module, set()) for path, module in shared.items()})

    walk = ScriptDirectory.walk_revisions

    def walk_then_note(self, *args, **kwargs):
        found = list(walk(self, *args, **kwargs))
        note(shared_migration_files)  # loaded, and nothing has run yet
        return iter(found)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ScriptDirectory, "walk_revisions", walk_then_note)
        revisions_and_sql()
    note(shared_migration_files)
    before, after = states
    assert {path.name for path in before} == FILES
    assert [path.name for path in before if before[path] != after[path]] == []
    for path, module in shared_migration_files.items():
        assert getattr(module, "op", alembic.op) is alembic.op, path.name  # what Alembic runs still reaches the database


def test_setting_an_attribute_gives_the_caller_its_own_copy(shared_migration_files):
    collecting, plain = module_of("0050"), module_of("0050")
    assert collecting is not plain and collecting.upgrade is plain.upgrade  # both read the one shared execution
    statements: list[str] = []
    collecting.op = types.SimpleNamespace(execute=statements.append)
    collecting.upgrade()
    assert statements and collecting.upgrade.__globals__ is vars(collecting)
    (shared,) = shared_migration_files.values()
    assert plain.op is shared.op is module_of("0050").op is alembic.op and plain.upgrade is shared.upgrade
    assert collecting.revision == plain.revision == "0050" and collecting.__doc__ == plain.__doc__


def test_a_block_inside_another_shares_nothing_and_everything_ends_with_it(load_once):
    outer = module_of("0050")
    installed = importlib.util.spec_from_file_location
    with load_once.migration_files() as inner:
        module = module_of("0050")
        assert module.upgrade is not outer.upgrade and len(inner) == 1
        module.op = "mine"
        assert module.upgrade.__globals__["op"] == "mine" and outer.upgrade.__globals__["op"] is alembic.op
    assert importlib.util.spec_from_file_location is installed
    with load_once.migration_files() as again:
        assert again == {}  # nothing is kept from one block to the next
        assert module_of("0050").upgrade is not module.upgrade


def test_other_files_are_loaded_as_always(shared_migration_files, tmp_path):
    path = tmp_path / "0050_other.py"
    path.write_text("VALUES = []\n", encoding="utf-8")
    spec = importlib.util.spec_from_file_location("other", path)
    first, second = importlib.util.module_from_spec(spec), importlib.util.module_from_spec(spec)
    spec.loader.exec_module(first), spec.loader.exec_module(second)
    assert first.VALUES is not second.VALUES and shared_migration_files == {}
