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
# A later migration replaces `op` on its own copy of these and calls upgrade() to collect their SQL: each such copy is one
# more execution of that single file. A migration that starts doing this to another file is listed here on purpose.
COLLECTED = {"0022", "0023", "0027", "0029", "0032", "0034", "0040", "0042", "0050", "0051"}
MOST_COPIES = 5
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
    """The guard against the slowdown of 2026-12 (18,000 executions for 121 files). Without load_once every number here
    is far above its limit; a file executed twice for any reason but COLLECTED fails."""
    ran = executions(*command)
    assert set(ran) == FILES
    assert {name[:4] for name, n in ran.items() if n > 1} <= COLLECTED, ran.most_common(12)
    assert max(ran.values()) <= 1 + MOST_COPIES, ran.most_common(12)


def _state(value, seen: set) -> object:
    """What a module holds, down to the modules it loaded itself. repr shows a list, dict, set or text changed in place."""
    if isinstance(value, types.ModuleType) and value is not alembic.op and "versions" in str(getattr(value, "__file__", "")):
        if id(value) in seen:
            return id(value)
        seen.add(id(value))
        return {k: _state(v, seen) for k, v in vars(value).items() if k != "__builtins__"}
    return repr(value)


def test_running_every_migration_changes_no_shared_module(shared_migration_files):
    """Sharing is right only while the migrations treat what they load as constants (or set `op` on their own copy)."""
    cfg = Config(str(DATABASE / "alembic.ini"))
    cfg.set_main_option("script_location", str(MIGRATIONS))
    revisions = list(ScriptDirectory.from_config(cfg).walk_revisions())  # newest first
    shared = shared_migration_files
    assert {path.name for path in shared} == FILES
    before = {path: _state(module, set()) for path, module in shared.items()}
    sql = io.StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": sql})
    with Operations.context(context):
        for revision in reversed(revisions):
            revision.module.upgrade()
        for revision in revisions:
            revision.module.downgrade()
    assert len(sql.getvalue()) > 1_000_000  # it really rendered them all
    for path, module in shared.items():
        assert _state(module, set()) == before[path], f"{path.name} was changed after it was loaded"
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
