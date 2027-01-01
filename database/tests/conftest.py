"""The tests that ask Alembic for a revision without running a command never reach env.py: they share the executions of
the migration files here (migrations/load_once.py), for one test at a time. A command inside a test still starts its own."""

import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "hyperchat_load_once", Path(__file__).resolve().parents[1] / "migrations" / "load_once.py")
_LOAD_ONCE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_LOAD_ONCE)


@pytest.fixture(scope="module")
def load_once():
    return _LOAD_ONCE


@pytest.fixture(autouse=True)
def shared_migration_files():
    with _LOAD_ONCE.migration_files() as shared:
        yield shared
