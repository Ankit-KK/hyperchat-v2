"""L-R1: one register of database roles (migrations/runtime_roles.py).

R1 the register equals deploy/postgres/roles.sql. R2 every migration's "everyone" list is complete at its own revision.
R3 (database) at head, who may execute each SECURITY DEFINER function is exactly security_definer_grants.json.
"""

import ast
import importlib.util
import json
import os
import re
from pathlib import Path

import psycopg
import pytest

DATABASE = Path(__file__).resolve().parents[1]
VERSIONS = sorted((DATABASE / "migrations/versions").glob("*.py"))
ROLE = re.compile(r"\bhyperchat_[a-z_]+\b")


def load(path: Path):
    spec = importlib.util.spec_from_file_location(f"roles_test_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


R = load(DATABASE / "migrations/runtime_roles.py")

# ── R1 ──────────────────────────────────────────────────────────────────────────


def test_the_register_equals_roles_sql():
    text = (DATABASE.parent / "deploy/postgres/roles.sql").read_text(encoding="utf-8")
    rows = re.findall(r"^\s*\('(hyperchat_\w+)',\s*'(LOGIN|NOLOGIN)',\s*'(?:NO)?INHERIT'\)", text, re.M)
    assert dict(rows) == {R.OWNER: "NOLOGIN", R.MIGRATOR: "LOGIN",
                          **{r: "NOLOGIN" if r in R.NOLOGIN else "LOGIN" for r in R.ALL_RUNTIME}}
    assert len(rows) == len(R.ALL_RUNTIME) + 2


# ── R2 ──────────────────────────────────────────────────────────────────────────

# Migrations up to here predate the register (0099 is #358's); later ones, and every 9xxx placeholder, must use it.
LAST_BEFORE_REGISTER = "0099"
# Merged files whose RUNTIME means DEFAULT_DML: the app / worker pair 0007's default privileges give DML.
PAIR_NAMED_RUNTIME = {"0007", "0020", "0024", "0051", "0054", "0091", "0092"}
# Merged lists that really are incomplete: {revision: (missing roles, why that left no gap)}.
INCOMPLETE = {
    "0078": ({"hyperchat_invoice_scan"}, "0078 revokes from 0074's list, made before 0077 added the scanner. The role "
             "never had a grant on 0078's table or functions, and EXECUTE is revoked from PUBLIC too (R3)."),
}


def names(value) -> set[str]:
    return set(ROLE.findall(value if isinstance(value, str) else " ".join(value)))


def problems(module, source: str) -> list[str]:
    revision, found = module.revision, []
    complete = set(R.runtime_at(revision))
    allowed = complete - INCOMPLETE.get(revision, (set(), ""))[0]
    if hasattr(module, "EVERYONE"):
        # the register's everyone() also names the roles added after this revision: revoking from them too is harmless
        later = revision > LAST_BEFORE_REGISTER and names(module.EVERYONE) == set(R.ALL_RUNTIME)
        if names(module.EVERYONE) != allowed and not later:
            found.append(f"EVERYONE differs by {sorted(names(module.EVERYONE) ^ allowed)}")
        if "PUBLIC" not in module.EVERYONE:
            found.append("EVERYONE lacks PUBLIC")
    for attr in ("RUNTIME", "ALL_RUNTIME"):
        if not hasattr(module, attr):
            continue
        got = names(getattr(module, attr))
        if attr == "RUNTIME" and revision in PAIR_NAMED_RUNTIME:
            if got != set(R.DEFAULT_DML):
                found.append("RUNTIME is not the DEFAULT_DML pair")
        # a migration that introduces a role may list the roles before it and add its own separately
        elif revision > LAST_BEFORE_REGISTER and got == set(R.ALL_RUNTIME):
            pass
        elif got not in (allowed, {r for r in complete if R.INTRODUCED[r] < revision}):
            found.append(f"{attr} differs by {sorted(got ^ allowed)}")
    if hasattr(module, "DEFAULT_DML") and names(module.DEFAULT_DML) != set(R.DEFAULT_DML):
        found.append("DEFAULT_DML is not the register's pair")
    if revision > LAST_BEFORE_REGISTER:
        for node in ast.walk(ast.parse(source)):  # no grant names five roles; a list that long is a hard-coded copy
            literal = (node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else
                       " ".join(e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str))
                       if isinstance(node, ast.Tuple | ast.List | ast.Set) else "")
            if len(names(literal) & set(R.ALL_RUNTIME)) >= 5:
                found.append(f"line {node.lineno}: a hard-coded role list (use migrations/runtime_roles.py)")
    return found


@pytest.mark.parametrize("path", VERSIONS, ids=lambda p: p.stem[:4])
def test_every_migration_lists_every_role_of_its_revision(path):
    assert problems(load(path), path.read_text(encoding="utf-8")) == []


def test_the_exceptions_are_merged_files_that_still_need_them():
    modules = {m.revision: m for m in map(load, VERSIONS)}
    for revision in PAIR_NAMED_RUNTIME:
        assert names(modules[revision].RUNTIME) == set(R.DEFAULT_DML)
    for revision, (missing, _) in INCOMPLETE.items():
        assert set(R.runtime_at(revision)) - names(modules[revision].EVERYONE) == missing


def full(revision: str, without: str = "") -> str:
    return ", ".join(r for r in R.runtime_at(revision) if r != without)


POSTER = "hyperchat_ledger_poster"


@pytest.mark.parametrize(("revision", "source", "problem"), [
    ("0095", f"EVERYONE = '{full('0095', POSTER)}, PUBLIC'", f"EVERYONE differs by ['{POSTER}']"),
    ("9001", f"EVERYONE = '{full('9001', POSTER)}, PUBLIC'", f"EVERYONE differs by ['{POSTER}']"),
    ("0095", f"EVERYONE = '{full('0095')}'", "EVERYONE lacks PUBLIC"),
    ("0100", "RUNTIME = ('hyperchat_app', 'hyperchat_worker')", "RUNTIME differs by"),
    ("0100", "DEFAULT_DML = ('hyperchat_app', 'hyperchat_auth')", "DEFAULT_DML is not"),
    ("0100", f"EVERYONE = '{full('0100')}, PUBLIC'", "a hard-coded role list"),
    ("9002", f"MINE = {R.ALL_RUNTIME!r}", "a hard-coded role list"),
], ids=["no-poster", "no-poster-9xxx", "no-public", "pair", "wrong-pair", "copied-string", "copied-tuple"])
def test_the_list_check_catches_a_bad_list(revision, source, problem):
    scope = {"revision": revision}
    exec(source, scope)  # noqa: S102 - the literals above
    assert any(problem in p for p in problems(type("M", (), scope), source))


def test_a_new_migration_using_the_register_passes():
    good = type("M", (), {"revision": "0100", "EVERYONE": R.everyone(), "RUNTIME": R.ALL_RUNTIME,
                          "DEFAULT_DML": R.DEFAULT_DML})
    assert problems(good, "GRANT = 'GRANT EXECUTE ON FUNCTION public.f() TO hyperchat_app, hyperchat_worker'") == []


# ── R3 ──────────────────────────────────────────────────────────────────────────

TARGET = os.environ.get("HYPERCHAT_TEST_ROLE_DB", "")
PG_HOST = os.environ.get("HYPERCHAT_TEST_PG_HOST", "/var/run/postgresql")
requires_db = pytest.mark.skipif(not TARGET, reason="HYPERCHAT_TEST_ROLE_DB not set")
STRICT = "search_path=pg_catalog, pg_temp"
WITH_PUBLIC = "search_path=pg_catalog, public, pg_temp"
# PUBLIC is listed as a role of its own: has_function_privilege accepts the name 'public' for it.
DEFINERS = """
SELECT p.oid::regprocedure::text, pg_get_userbyid(p.proowner), coalesce(p.proconfig, '{}'),
       ARRAY(SELECT r FROM unnest(%s::text[]) r WHERE has_function_privilege(r, p.oid, 'EXECUTE') ORDER BY r)
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE p.prosecdef AND n.nspname NOT IN ('pg_catalog', 'information_schema')
"""


@requires_db
def test_definer_functions_grants_owner_and_search_path_at_head():
    """A new grant, or a new function with `public` on its search_path, shows in the JSON file of the same PR."""
    db, port = TARGET.split(":")
    expected = json.loads((DATABASE / "security_definer_grants.json").read_text(encoding="utf-8"))
    with psycopg.connect(f"host={PG_HOST} port={port} dbname={db} user=hyperchat_readonly") as conn:
        rows = conn.execute(DEFINERS, ([*R.ALL_RUNTIME, "public"],)).fetchall()
        creators = conn.execute("SELECT r FROM unnest(%s::text[]) r WHERE has_schema_privilege(r, 'public', 'CREATE')",
                                ([*R.ALL_RUNTIME, "public"],)).fetchall()
    assert rows
    assert {sig: roles for sig, _, _, roles in rows if roles} == expected["execute"]
    assert not [sig for sig, _, _, roles in rows if "public" in roles]  # whatever the file says
    other = {sig: owner for sig, owner, _, _ in rows if owner != R.OWNER}
    assert other == {"admin_closed_history(timestamp with time zone,timestamp with time zone)": "hyperchat_history"}  # Q-87
    # The older path is safe only while nobody but the owner can create objects in `public`.
    assert creators == []
    assert sorted(sig for sig, _, config, _ in rows if WITH_PUBLIC in config) == expected["search_path_with_public"]
    assert [sig for sig, _, config, _ in rows if STRICT not in config and WITH_PUBLIC not in config] == []
