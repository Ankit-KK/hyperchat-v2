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
FROM_0122 = ("ledger_admin_entries", "ledger_admin_summary", "ledger_settlement_preview")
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
    # 0122 gives its three functions the check; nothing at or after it may take that away (0137 leaves them alone)
    if any(revision.revision == "0122" for revision in chain):
        for name in FROM_0122:
            assert "public.sessions live" in newest[name][1], name
    module = chain[-1].module
    assert not set(FROM_0122) & set(module.OLD_SQL)
    up, down = functions(rendered(chain[-1], "upgrade")), functions(rendered(chain[-1], "downgrade"))
    assert up.pop(module.INVITE_GUARD)[1].count(module.SIGNED_IN.replace("p_actor", "NEW.invited_by")) == 1
    assert set(up) == set(down) == set(module.OLD_SQL) and len(up) == 24
    for name, (head, body) in up.items():
        assert down[name] == newest[name], f"{name}: an earlier migration has a newer text"
        old, new = module.CHECKS.get(name, (module._ACTIVE, module.SIGNED_IN))
        assert head == newest[name][0] and body == newest[name][1].replace(old, new), name
        assert body.count(module.SIGNED_IN) == 1 and body.count("stepup_authorize") == newest[name][1].count(
            "stepup_authorize"), name
    assert "now())" not in module.SIGNED_IN and "live.revoked_at IS NULL" in module.SIGNED_IN


def test_9028_adds_to_the_newest_texts_and_keeps_who_may_ask():
    """0138 takes two of 9027's functions, a guard and a list: each is the newest text plus one block, none removed."""
    cfg = Config(str(DATABASE / "alembic.ini"))
    cfg.set_main_option("script_location", str(DATABASE / "migrations"))
    script = ScriptDirectory.from_config(cfg)
    names = {"agency_invoice_decide", "agency_invoice_payment_void", "agency_invoices_guard", "agency_invoices_payable"}
    newest: dict[str, tuple[str, str]] = {}
    for revision in list(script.iterate_revisions(script.get_revision("9028").down_revision, "base"))[::-1]:
        newest |= functions(rendered(revision, "upgrade"))
    up, down = (functions(rendered(script.get_revision("9028"), way)) for way in ("upgrade", "downgrade"))
    assert set(up) == set(down) == names
    for name, (head, body) in up.items():
        assert down[name] == newest[name], f"{name}: an earlier migration has a newer text"
        old, new = newest[name][1].splitlines(), body.splitlines()
        start = next(i for i, line in enumerate(new) if line != old[i])
        added = len(new) - len(old)
        assert head == newest[name][0] and added > 0 and new[:start] + new[start + added:] == old, name
    signed_in = script.get_revision("9027").module.SIGNED_IN
    for name in ("agency_invoice_decide", "agency_invoice_payment_void"):
        assert up[name][1].count(signed_in) == 1 and "stepup_authorize" in up[name][1], name
