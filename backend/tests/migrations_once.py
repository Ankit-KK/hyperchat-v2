"""migration_files() of database/migrations/load_once.py, for tests that load a late migration as a module: each file once.

Loaded one by one, a migration executes the files it takes text from, and those theirs, thousands of times: minutes. A test
that replaces `op` on the module it loaded does that inside the block."""

import importlib.util
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "hyperchat_load_once", Path(__file__).resolve().parents[2] / "database/migrations/load_once.py")
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)
migration_files = _MODULE.migration_files
