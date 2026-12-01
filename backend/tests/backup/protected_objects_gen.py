"""Generate backend/app/backup/protected_objects.json (audit T26): what each runtime role may do, per protected object,
as of PROTECTED_THROUGH, and from which revision that holds. Never derived from a database being checked: a disposable
database is migrated from base one revision at a time and the runtime roles' privileges are read after each step.

    python -m tests.backup.protected_objects_gen "host=localhost port=5432 user=postgres"   (from backend/; writes)

Every public function and every public table (per privilege) that existed at any revision up to PROTECTED_THROUGH is
in the file: restore_check fails on an object the file does not know (a new definer that never had its REVOKE included).
"roles" is the set of runtime roles allowed at the last revision the object existed in; "from" the first revision from
which no runtime role outside it held the privilege at any later step (an older set legitimately shows the wider grant:
FU-3, donor totals before 0031). Rule for every migration PR: set PROTECTED_THROUGH to the new revision and rerun this
(test_the_protected_objects_reach_the_newest_migration fails until it is done)."""

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

import psycopg

from app.backup.restore_check import PROTECTED_OBJECTS, PROTECTED_THROUGH, RUNTIME_ROLES, TABLE_PRIVILEGES

REPO = Path(__file__).resolve().parents[3]


def revisions(through: str) -> list[str]:
    names = sorted(p.name[:4] for p in (REPO / "database/migrations/versions").glob("[0-9]*_*.py"))
    return [r for r in names if r <= through]


def snapshot(conn: psycopg.Connection) -> tuple[dict, dict]:
    """(functions, tables): {signature: (public_executable, roles)}, {(table, privilege): roles}."""
    conn.execute("SET search_path = ''")  # regprocedure text is then schema-qualified: public.f(text,text)
    functions = {sig: (public, set(roles or ())) for sig, public, roles in conn.execute("""
        SELECT p.oid::regprocedure::text, has_function_privilege('public', p.oid, 'EXECUTE'),
               array_agg(r.rolname ORDER BY r.rolname) FILTER (WHERE has_function_privilege(r.oid, p.oid, 'EXECUTE'))
        FROM pg_catalog.pg_proc p CROSS JOIN pg_catalog.pg_roles r
        WHERE p.pronamespace = 'public'::regnamespace AND r.rolname = ANY(%s)
          AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')
        GROUP BY p.oid""", (list(RUNTIME_ROLES),))}
    tables = {(t, priv): set(roles or ()) for t, priv, roles in conn.execute("""
        SELECT c.relname, v.priv,
               array_agg(r.rolname ORDER BY r.rolname) FILTER (WHERE has_table_privilege(r.oid, c.oid, v.priv))
        FROM pg_catalog.pg_class c CROSS JOIN pg_catalog.pg_roles r CROSS JOIN unnest(%s::text[]) v(priv)
        WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p') AND r.rolname = ANY(%s)
        GROUP BY c.relname, v.priv""", (list(TABLE_PRIVILEGES), list(RUNTIME_ROLES)))}
    conn.execute("RESET search_path")
    return functions, tables


def _since(history: list[tuple[str, set | None]], allowed: set) -> str:
    """The first revision from which every later step held no role outside `allowed` (None: the object was absent)."""
    since = history[0][0]
    for rev, roles in history:
        if roles is not None and not roles <= allowed:
            since = None
        elif since is None:
            since = rev
    return since


def generate(server: str, through: str = PROTECTED_THROUGH) -> dict:
    params = psycopg.conninfo.conninfo_to_dict(server)
    db = f"hc_protected_gen_{secrets.token_hex(4)}"
    with psycopg.connect(server, dbname="postgres", autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{db}" OWNER hyperchat_owner')
    try:
        host, port = params.get("host", "localhost"), params.get("port", "5432")
        where = f"@/{db}?host={host}&port={port}" if str(host).startswith("/") else f"@{host}:{port}/{db}"
        env = {**os.environ, "HYPERCHAT_MIGRATION_DSN": f"postgresql+psycopg://hyperchat_migrator{where}",
               "PYTHONDONTWRITEBYTECODE": "1"}
        steps = []
        with psycopg.connect(server, dbname=db, autocommit=True) as conn:
            for rev in revisions(through):
                r = subprocess.run([sys.executable, "-m", "alembic", "upgrade", rev], cwd=REPO / "database", env=env,
                                   capture_output=True, text=True)
                assert r.returncode == 0, r.stderr[-2000:]
                steps.append((rev, *snapshot(conn)))
    finally:
        with psycopg.connect(server, dbname="postgres", autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
    out: dict = {"through": through, "functions": {}, "tables": {}}
    # Every object that existed at ANY step (dropped ones too, so an older set has no unknown object): its allowed roles
    # are those of the last step it existed in, its history the steps up to there.
    for sig in sorted({s for _, f, _ in steps for s in f}):
        history = [(rev, f[sig][1] if sig in f else None) for rev, f, _ in steps]
        last = max(i for i, (_, roles) in enumerate(history) if roles is not None)
        public, roles = steps[last][1][sig]
        entry = {"roles": sorted(roles), "from": _since(history[:last + 1], roles)}
        if public:
            entry["public"] = True  # executable by everyone (never revoked): no runtime-role leak is possible
        out["functions"][sig] = entry
    for table, priv in sorted({k for _, _, t in steps for k in t}):
        history = [(rev, t.get((table, priv))) for rev, _, t in steps]
        last = max(i for i, (_, roles) in enumerate(history) if roles is not None)
        roles = history[last][1]
        out["tables"].setdefault(table, {})[priv] = {"roles": sorted(roles), "from": _since(history[:last + 1], roles)}
    return out


def render(spec: dict) -> str:
    return json.dumps(spec, indent=1, sort_keys=True) + "\n"


if __name__ == "__main__":
    PROTECTED_OBJECTS.write_text(render(generate(sys.argv[1])), encoding="utf-8")
    print(f"wrote {PROTECTED_OBJECTS}")
