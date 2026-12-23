"""Migration 9027 (0137) changes the newest text of each function, and only its question who is asking. No database.
(What the functions refuse: backend/tests/stepup/test_admin_session_functions_db.py.)"""

import io
import re
from pathlib import Path

from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory

DATABASE = Path(__file__).resolve().parents[1]
REVISION = "9027"
FUNCTION = re.compile(r"CREATE (?:OR REPLACE )?FUNCTION public\.(\w+)\((.*?)\$\$(.*?)\$\$", re.S)


def functions(sql: str) -> dict[str, tuple[str, str]]:
    """{name: (head, body)} of the last definition of each function; no name of 9027's is overloaded."""
    return {name: (head, body) for name, head, body in FUNCTION.findall(sql)}


def rendered(revision, way: str) -> str:
    out = io.StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": out})
    with Operations.context(context):
        getattr(revision.module, way)()
    return out.getvalue()


def test_9027_starts_from_the_newest_texts_and_changes_only_who_may_ask():
    cfg = Config(str(DATABASE / "alembic.ini"))
    cfg.set_main_option("script_location", str(DATABASE / "migrations"))
    chain = list(ScriptDirectory.from_config(cfg).iterate_revisions(REVISION, "base"))[::-1]
    assert chain[-1].revision == REVISION
    newest: dict[str, tuple[str, str]] = {}
    for revision in chain[:-1]:
        newest |= functions(rendered(revision, "upgrade"))
    module = chain[-1].module
    up, down = functions(rendered(chain[-1], "upgrade")), functions(rendered(chain[-1], "downgrade"))
    assert set(up) == set(down) == set(module.OLD_SQL) and len(up) == 27
    for name, (head, body) in up.items():
        assert down[name] == newest[name], f"{name}: an earlier migration has a newer text"
        old, new = module.CHECKS.get(name, (module._ACTIVE, module.SIGNED_IN))
        assert head == newest[name][0] and body == newest[name][1].replace(old, new), name
        assert body.count(module.SIGNED_IN) == 1 and body.count("stepup_authorize") == newest[name][1].count(
            "stepup_authorize"), name
    assert "now())" not in module.SIGNED_IN and "live.revoked_at IS NULL" in module.SIGNED_IN
