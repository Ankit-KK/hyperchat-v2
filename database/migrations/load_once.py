"""Execute each migration file once per Alembic command.

Many migrations take text or constants from an earlier one: they execute that file as a module of their own, which
executes the files IT takes from, and so on. Nothing was shared, so one command executed 18,000 files at the 0121 head and
every new migration in a chain multiplied that. env.py runs the migrations inside migration_files(), and every load of a
migration file (Alembic's own and the migrations') then reads one shared execution.

A caller still gets a module of its own. Some migrations replace `op` on the module they loaded and call its upgrade() to
collect its SQL: setting an attribute first turns that caller's module into a real private execution of the file (its
functions then see the caller's `op`), so the shared one, which Alembic runs, is never changed. Changing a loaded list or
dict in place is the one thing this cannot see; no migration does it, and tests/test_load_once.py keeps it so.

In memory only, and gone when the block ends: never kept for the next command or another release's files.
"""

import contextlib
import importlib.util
import pathlib
import types

HERE = pathlib.Path(__file__).resolve().parent
_OWN = ("__name__", "__loader__", "__spec__", "__package__", "__file__", "__cached__")  # what a module's own load sets


class _Module(types.ModuleType):
    """A caller's module: the shared execution's names, until the caller sets one."""

    def __setattr__(self, name: str, value: object) -> None:
        private = vars(self).pop("__private__", None)
        if private is not None:
            for key in [k for k in vars(self) if k not in _OWN]:
                del vars(self)[key]
            private(self)
        super().__setattr__(name, value)


class _Loader:
    def __init__(self, real, path: pathlib.Path, shared: dict) -> None:
        self.real, self.path, self.shared = real, path, shared

    def create_module(self, spec) -> types.ModuleType:
        return _Module(spec.name)

    def exec_module(self, module: types.ModuleType) -> None:
        if self.path not in self.shared:
            self.shared[self.path] = None  # being executed
            first = types.ModuleType(module.__name__)
            vars(first).update({k: v for k, v in vars(module).items() if k in _OWN})
            try:
                self.real.exec_module(first)
            except BaseException:
                del self.shared[self.path]
                raise
            self.shared[self.path] = first
        first = self.shared[self.path]
        if first is None:
            raise ImportError(f"migration files load each other in a circle: {self.path.name}")
        vars(module).update({k: v for k, v in vars(first).items() if k not in _OWN}, __private__=self.real.exec_module)


@contextlib.contextmanager
def migration_files():
    """Share executions of versions/*.py and runtime_roles.py inside the block. Yields {path: shared module}. A block
    inside another one (a test that runs a command) starts empty and shares nothing with the outer one."""
    original, shared = importlib.util.spec_from_file_location, {}

    def spec_from_file_location(name, location=None, *args, **kwargs):
        spec = original(name, location, *args, **kwargs)
        if spec is not None and spec.origin:
            path = pathlib.Path(spec.origin).resolve()
            if path.parent == HERE / "versions" or path == HERE / "runtime_roles.py":
                spec.loader = _Loader(getattr(spec.loader, "real", spec.loader), path, shared)
        return spec

    importlib.util.spec_from_file_location = spec_from_file_location
    try:
        yield shared
    finally:
        importlib.util.spec_from_file_location = original
