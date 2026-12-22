"""THROWAWAY (never merged): the databases that main's env.py and the load-once env.py build are the same.

Three fresh databases on the CI PostgreSQL 17 server: two migrated by main's env.py (the second shows which values differ
between ANY two runs: times, random ids), one by the new env.py. Each goes base -> head -> base -> head, and after each
step the schema dump (owners, grants, function bodies, policies), the roles, and every row are compared."""

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

ADMIN = os.environ.get("HYPERCHAT_TEST_VERIFY_ADMIN", "")
pytestmark = pytest.mark.skipif(not ADMIN, reason="HYPERCHAT_TEST_VERIFY_ADMIN not set")
DATABASE = Path(__file__).resolve().parents[1]
STEPS = (("upgrade", "head"), ("downgrade", "base"), ("upgrade", "head"))


def run(*args, **kwargs) -> str:
    r = subprocess.run([str(a) for a in args], capture_output=True, text=True, timeout=1500, **kwargs)
    assert r.returncode == 0, r.stderr[-3000:]
    return r.stdout


def dump(tool: str, *args) -> str:
    where = psycopg.conninfo.conninfo_to_dict(ADMIN)
    out = run(Path(os.environ["HYPERCHAT_TEST_PG_BIN"]) / tool, "-h", where["host"], "-p", where["port"], "-U",
              where["user"], *args)
    return re.sub(r"^\\(un)?restrict .*$", "", out, flags=re.M)  # a random token pg_dump writes on every run


def rows(database: str) -> dict:
    """{table: [row as a dict of column texts]}, sequences included."""
    found = {}
    with psycopg.connect(ADMIN, dbname=database, autocommit=True) as conn:
        for schema, table in conn.execute("SELECT schemaname, tablename FROM pg_tables WHERE schemaname NOT IN "
                                          "('pg_catalog', 'information_schema') ORDER BY 1, 2").fetchall():
            found[f"{schema}.{table}"] = [r[0] for r in conn.execute(sql.SQL("SELECT to_jsonb(t) FROM {}.{} t").format(
                sql.Identifier(schema), sql.Identifier(table)))]
        found["sequences"] = [r[0] for r in conn.execute(
            "SELECT jsonb_build_object('name', schemaname || '.' || sequencename, 'last', last_value) FROM pg_sequences")]
    return found


def values(table: list, column: str) -> Counter:
    return Counter(json.dumps(row.get(column), sort_keys=True) for row in table)


def masked(data: dict, volatile: set) -> str:
    return json.dumps({t: sorted(json.dumps({k: v for k, v in row.items() if (t, k) not in volatile}, sort_keys=True)
                                 for row in table) for t, table in data.items()}, sort_keys=True)


TIME = re.compile(r"(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:\.\d+)?(?:[+-]\d\d(?::?\d\d)?|Z)?)")


def times_that_differ(one: str, two: str) -> list:
    """[(line, n)]: the n-th time literal of a line, where two databases migrated by main's env.py differ. Any other
    difference between those two fails: nothing but such a time is ever left out of the schema comparison."""
    a, b = one.split("\n"), two.split("\n")
    assert len(a) == len(b), "two runs of main differ in more than times"
    found = []
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            left, right = TIME.split(x), TIME.split(y)  # text, time, text, time, ... text
            assert left[::2] == right[::2], f"two runs of main differ in more than times: {x!r} / {y!r}"
            found += [(i, n) for n in range(1, len(left), 2) if left[n] != right[n]]
    return found


def without(text: str, places: list) -> str:
    """The dump with the time literals at exactly these places replaced; every other character as it is."""
    lines = text.split("\n")
    for i, n in places:
        parts = TIME.split(lines[i]) if i < len(lines) else []
        if n < len(parts):
            parts[n] = "<time>"
            lines[i] = "".join(parts)
    return "\n".join(lines)


def literal(text: str, place: tuple) -> str:
    lines = text.split("\n")
    parts = TIME.split(lines[place[0]]) if place[0] < len(lines) else []
    return parts[place[1]] if place[1] < len(parts) else "(none)"


def example(data: dict, other: dict, table: str, column: str) -> tuple:
    """One value of the column that the first database has and the second does not."""
    left = values(data[table], column) - values(other.get(table, []), column)
    return next(iter(left), "(none)")[:120]


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def test_both_env_files_build_the_same_databases(tmp_path, capsys):
    main_env = DATABASE / "tests" / "proof_env_main.txt"
    states = {}
    for name in ("main-1", "main-2", "load-once"):
        tree = tmp_path / name / "database"
        shutil.copytree(DATABASE, tree, ignore=shutil.ignore_patterns("tests", "__pycache__"))
        if name != "load-once":
            (tree / "migrations" / "load_once.py").unlink()
            shutil.copyfile(main_env, tree / "migrations" / "env.py")
        database = f"hc_load_once_{secrets.token_hex(4)}"
        with psycopg.connect(ADMIN, autocommit=True) as admin:
            admin.execute(sql.SQL("CREATE DATABASE {} OWNER hyperchat_owner").format(sql.Identifier(database)))
        try:
            where = psycopg.conninfo.conninfo_to_dict(ADMIN)
            env = {**os.environ, "HYPERCHAT_MIGRATION_DSN":
                   f"postgresql+psycopg://hyperchat_migrator@{where['host']}:{where['port']}/{database}"}
            for step, (way, target) in enumerate(STEPS):
                started = time.monotonic()
                run(sys.executable, "-m", "alembic", way, target, cwd=tree, env=env)
                states[name, step] = {"seconds": time.monotonic() - started, "rows": rows(database),
                                      "schema": dump("pg_dump", "--schema-only", database),
                                      "roles": dump("pg_dumpall", "--roles-only")}
        finally:
            with psycopg.connect(ADMIN, autocommit=True) as admin:
                admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(database)))
    report = [f"main env.py sha256 {sha(main_env.read_text(encoding='utf-8'))}"]
    for step, (way, target) in enumerate(STEPS):
        one, two, new = (states[name, step] for name in ("main-1", "main-2", "load-once"))
        volatile = {(t, c) for t in one["rows"] for c in {k for row in one["rows"][t] for k in row}
                    if values(one["rows"][t], c) != values(two["rows"].get(t, []), c)}
        places = times_that_differ(one["schema"], two["schema"])
        assert one["roles"] == two["roles"], "the roles differ between two runs of main"
        schema = {n: without(s["schema"], places) for n, s in (("one", one), ("two", two), ("new", new))}
        assert schema["one"] == schema["two"]
        report += [f"== step {step + 1}: {way} {target}",
                   f"schema  main {sha(schema['one'])}  load-once {sha(schema['new'])}  ({len(one['schema'])} characters)",
                   f"roles   main {sha(one['roles'])}  load-once {sha(new['roles'])}",
                   f"rows    main {sha(masked(one['rows'], volatile))}  load-once {sha(masked(new['rows'], volatile))}  "
                   f"({sum(map(len, one['rows'].values()))} rows in {len(one['rows']) - 1} tables)",
                   f"seconds main {one['seconds']:.1f} / {two['seconds']:.1f}  load-once {new['seconds']:.1f}",
                   f"left out of the schema ({len(places)}), main-1 / main-2 / load-once:"]
        report += [f"  {literal(one['schema'], place)} / {literal(two['schema'], place)} / {literal(new['schema'], place)}"
                   f"  in: {schema['one'].split("\n")[place[0]].strip()[:260]}" for place in places]
        report += [f"left out of the rows ({len(volatile)} columns): how many values differ, then one of main-1 / of main-2:"]
        report += [f"  {t}.{c}: {(values(one['rows'][t], c) - values(two['rows'].get(t, []), c)).total()} of "
                   f"{len(one['rows'][t])}, {example(one['rows'], two['rows'], t, c)} / "
                   f"{example(two['rows'], one['rows'], t, c)}"
                   for t, c in sorted(volatile)]
        with capsys.disabled():
            print("\n" + "\n".join(report), flush=True)
        report = []
        assert schema["new"] == schema["one"] and new["roles"] == one["roles"]
        assert masked(new["rows"], volatile) == masked(one["rows"], volatile)
        if target == "head":
            assert "CREATE FUNCTION" in one["schema"] and "GRANT" in one["schema"]
            assert one["rows"]["public.alembic_version"] == new["rows"]["public.alembic_version"] != []
