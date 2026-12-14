"""Phase 2B, derivation A: a READ-ONLY capture of the I10 catalog of a pristine, migration-built database.

    python database/phase2b/capture_i10.py --admin "<superuser conninfo>" --db <database> --head <revision> \
        --out-dir <dir> [--verify-as hyperchat_readonly]

Writes, for the one head the database is at:
  <dir>/<head>.json      the canonical capture: the same keys as derive_i10.py's per-head entry (names only, no OIDs)
  <dir>/<head>.cat.json  the verifier's own catalog rows (verify.py's CAT_* queries, as Verifier.load() reads them),
                         role OIDs renumbered by name (bootstrap 10 and predefined roles kept), for the pure unit tests
  <dir>/<head>.verify.json  the real verifier's report at this head, run as --verify-as (read-only role)

Every statement runs in a READ ONLY transaction; the session is also default_transaction_read_only. Nothing is
written to the database. The scope names come from verify.py's registry (as in derive_i10.py).
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
from app.payments import verify  # noqa: E402

GRANTEE = "CASE WHEN x.grantee = 0 THEN 'PUBLIC' ELSE pg_catalog.pg_get_userbyid(x.grantee)::text END"
Q_FUNCTIONS = f"""SELECT p.proname::text AS name,
    pg_catalog.pg_get_function_identity_arguments(p.oid)::text AS args,
    pg_catalog.format_type(p.prorettype, NULL)::text AS returns, p.proretset AS retset, l.lanname::text AS lanname,
    p.prokind::text AS prokind, p.provolatile::text AS provolatile, p.proisstrict AS proisstrict,
    p.prosecdef AS prosecdef, p.proleakproof AS proleakproof, p.proparallel::text AS proparallel,
    p.proconfig::text[] AS proconfig, pg_catalog.pg_get_userbyid(p.proowner)::text AS owner,
    pg_catalog.md5(p.prosrc) AS src_md5,
    ARRAY(SELECT ARRAY[{GRANTEE}, x.privilege_type::text, x.is_grantable::text]
          FROM pg_catalog.aclexplode(COALESCE(p.proacl, pg_catalog.acldefault('f', p.proowner))) x
          ORDER BY 1, 2, 3) AS acl
    FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
    JOIN pg_catalog.pg_language l ON l.oid = p.prolang
    WHERE n.nspname = 'public' AND p.proname = ANY(%(names)s) ORDER BY 1, 2"""
Q_RELATIONS = f"""SELECT c.relname::text AS rel, c.relkind::text AS kind,
    pg_catalog.pg_get_userbyid(c.relowner)::text AS owner,
    ARRAY(SELECT ARRAY[{GRANTEE}, x.privilege_type::text, x.is_grantable::text]
          FROM pg_catalog.aclexplode(COALESCE(c.relacl, pg_catalog.acldefault('r', c.relowner))) x
          ORDER BY 1, 2, 3) AS acl,
    ARRAY(SELECT ARRAY[a.attname::text, {GRANTEE}, x.privilege_type::text, x.is_grantable::text]
          FROM pg_catalog.pg_attribute a CROSS JOIN LATERAL pg_catalog.aclexplode(a.attacl) x
          WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped AND a.attacl IS NOT NULL
          ORDER BY 1, 2, 3, 4) AS column_acl
    FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relname = ANY(%(rels)s) ORDER BY 1"""
Q_TRIGGERS = """SELECT c.relname::text AS rel, t.tgname::text AS name, p.proname::text AS fn, fn.nspname::text AS fn_schema,
    pg_catalog.pg_get_function_identity_arguments(p.oid)::text AS fn_args, t.tgtype::int AS tgtype,
    t.tgenabled::text AS enabled, t.tgnargs::int AS tgnargs, encode(t.tgargs, 'hex') AS tgargs,
    t.tgdeferrable AS deferrable, t.tginitdeferred AS initdeferred, t.tgconstraint <> 0 AS is_constraint,
    t.tgqual IS NULL AS no_qual,
    ARRAY(SELECT a.attname::text FROM pg_catalog.pg_attribute a
          WHERE a.attrelid = t.tgrelid AND a.attnum = ANY (t.tgattr::int2[]) ORDER BY a.attnum) AS update_cols
    FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid
    JOIN pg_catalog.pg_namespace fn ON fn.oid = p.pronamespace
    WHERE n.nspname = 'public' AND NOT t.tgisinternal AND c.relname = ANY(%(rels)s) ORDER BY 1, 2"""
Q_SCHEMA = f"""SELECT pg_catalog.pg_get_userbyid(n.nspowner)::text AS owner,
    ARRAY(SELECT ARRAY[{GRANTEE}, x.privilege_type::text, x.is_grantable::text]
          FROM pg_catalog.aclexplode(COALESCE(n.nspacl, pg_catalog.acldefault('n', n.nspowner))) x
          ORDER BY 1, 2, 3) AS acl
    FROM pg_catalog.pg_namespace n WHERE n.nspname = 'public'"""
Q_EDGE = """SELECT m.admin_option, m.inherit_option, m.set_option FROM pg_catalog.pg_auth_members m
    WHERE m.roleid = 'hyperchat_owner'::regrole AND m.member = 'hyperchat_migrator'::regrole"""
Q_DBOWNER = """SELECT pg_catalog.pg_get_userbyid(d.datdba)::text AS owner FROM pg_catalog.pg_database d
    WHERE d.datname = current_database()"""
Q_HEAD = "SELECT version_num FROM public.alembic_version"


def _acl(rows) -> list:
    return [[g, p, gr == "true"] for g, p, gr in rows]


def scope():
    u = verify.all_heads()
    return (sorted(u.functions), sorted(set(u.read_relations) | set(u.rights_relations)), set(u.rights_relations),
            sorted(u.trigger_relations))


def capture(cur) -> dict:
    fn_names, rels, rights, trig_rels = scope()
    functions, overloaded = {}, {}
    for r in cur.execute(Q_FUNCTIONS, {"names": fn_names}).fetchall():
        if r["prokind"] != "f":
            raise SystemExit(f"{r['name']}: prokind {r['prokind']} (only functions are in scope)")
        entry = {k: r[k] for k in ("args", "returns", "retset", "lanname", "provolatile", "proisstrict", "prosecdef",
                                   "proleakproof", "proparallel", "proconfig", "owner", "src_md5")}
        entry["acl"] = _acl(r["acl"])
        if r["name"] in functions:  # an overload is itself a finding: keep both, the comparison fails on it
            overloaded.setdefault(r["name"], [functions[r["name"]]]).append(entry)
        functions[r["name"]] = entry
    for name, entries in overloaded.items():
        functions[name] = {"overloaded": entries}
    relations = {}
    for r in cur.execute(Q_RELATIONS, {"rels": rels}).fetchall():
        entry = {"kind": r["kind"], "owner": r["owner"]}
        if r["rel"] in rights:
            entry["acl"] = _acl(r["acl"])
            entry["column_acl"] = [[c, g, p, gr == "true"] for c, g, p, gr in r["column_acl"]]
        relations[r["rel"]] = entry
    triggers = {}
    for r in cur.execute(Q_TRIGGERS, {"rels": trig_rels}).fetchall():
        if r["fn_schema"] != "public":
            raise SystemExit(f"trigger {r['rel']}.{r['name']} calls {r['fn_schema']}.{r['fn']}")
        triggers[f"{r['rel']}.{r['name']}"] = {k: r[k] for k in (
            "fn", "fn_args", "tgtype", "enabled", "tgnargs", "tgargs", "deferrable", "initdeferred", "is_constraint",
            "no_qual", "update_cols")}
    schema = cur.execute(Q_SCHEMA).fetchone()
    edges = cur.execute(Q_EDGE).fetchall()
    return {"functions": functions, "relations": relations, "triggers": triggers,
            "schema_public": {"owner": schema["owner"], "acl": _acl(schema["acl"])},
            "migrator_edge": dict(edges[0]) if len(edges) == 1 else {"rows": [dict(e) for e in edges]},
            "database_owner": cur.execute(Q_DBOWNER).fetchone()["owner"]}


def verifier_catalog(cur, version_num: int) -> dict:
    """The rows Verifier.load() reads for I10 (same SQL, same parameters), role OIDs renumbered deterministically."""
    u = verify.all_heads()
    q = lambda sql, p=None: [dict(r) for r in cur.execute(sql, p).fetchall()]  # noqa: E731
    names, rels = {"names": sorted(u.functions)}, {"rels": list(u.rights_relations)}
    cat = {
        "roles": q(verify.CAT_ROLES), "members": q(verify.CAT_MEMBERS_16),
        "database_owner": q(verify.CAT_DATABASE)[0]["owner"],
        "relations": q(verify.CAT_RELATIONS, {"rels": list(u.read_relations)}),
        "schema_owner": q(verify.CAT_SCHEMA)[0]["owner"],
        "table_rights": q(verify.CAT_TABLE_RIGHTS_17 if version_num >= 170000 else verify.CAT_TABLE_RIGHTS, rels),
        "column_rights": q(verify.CAT_COLUMN_RIGHTS, rels), "function_rights": q(verify.CAT_FUNCTION_RIGHTS, names),
        "schema_create": q(verify.CAT_SCHEMA_CREATE), "function_acl": q(verify.CAT_FUNCTION_ACL, names),
        "schema_acl": q(verify.CAT_SCHEMA_ACL), "table_acl": q(verify.CAT_TABLE_ACL, rels),
        "column_acl": q(verify.CAT_COLUMN_ACL, rels),
        "triggers": q(verify.CAT_TRIGGERS, {"rels": list(u.trigger_relations)}),
        "rules": q(verify.CAT_RULES, {"rels": list(u.read_relations)}),
        "functions": q(verify.CAT_FUNCTIONS, names),
    }
    renumber, nxt = {}, 16384
    for r in sorted(cat["roles"], key=lambda r: r["name"]):
        if r["oid"] >= 16384:
            renumber[r["oid"]] = nxt
            nxt += 1
    for r in cat["roles"]:
        r["oid"] = renumber.get(r["oid"], r["oid"])
    for m in cat["members"]:
        m["member"], m["role"] = renumber.get(m["member"], m["member"]), renumber.get(m["role"], m["role"])
    for k, rows in cat.items():
        if isinstance(rows, list):
            rows.sort(key=lambda r: json.dumps(r, sort_keys=True, default=str))
    return cat


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def main(argv=None) -> int:
    if argv is None and sys.argv[1:] == ["--list-heads"]:  # the registered heads, one per line (reference_run.sh)
        print("\n".join(verify.EXPECTED_HEADS))
        return 0
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--admin", required=True, help="superuser conninfo (dbname is replaced by --db)")
    ap.add_argument("--db", required=True)
    ap.add_argument("--head", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--verify-as", default="hyperchat_readonly")
    a = ap.parse_args(argv)
    out = pathlib.Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    dsn = make_conninfo(a.admin, dbname=a.db, options="-c default_transaction_read_only=on")
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        conn.read_only = True
        with conn.transaction():
            cur = conn.cursor()
            cur.execute("SET LOCAL search_path = pg_catalog, pg_temp")  # the verifier's session (type rendering)
            head = cur.execute(Q_HEAD).fetchone()["version_num"]
            if head != a.head:
                raise SystemExit(f"database is at {head}, not {a.head}")
            version_num = int(cur.execute("SELECT current_setting('server_version_num') AS v").fetchone()["v"])
            snap = capture(cur)
            cat = verifier_catalog(cur, version_num)
            if cur.execute("SELECT pg_catalog.pg_current_xact_id_if_assigned() IS NOT NULL AS w").fetchone()["w"]:
                raise SystemExit("the capture transaction acquired a transaction id (it wrote)")
    (out / f"{a.head}.json").write_text(canonical(snap) + "\n", encoding="utf-8", newline="\n")
    (out / f"{a.head}.cat.json").write_text(canonical({"server_version_num": version_num, "head": a.head,
                                                       "cat": cat}) + "\n", encoding="utf-8", newline="\n")
    with psycopg.connect(make_conninfo(a.admin, dbname=a.db, user=a.verify_as), autocommit=True) as vc:
        report = verify.verify(vc, max_seconds=600)
    i10 = [f for f in report["findings"] if f["invariant"] == "I10"]
    (out / f"{a.head}.verify.json").write_text(canonical({
        "head": a.head, "status": report["status"], "exit_code": verify.EXIT_CODES[report["status"]],
        "database_head": report["database"]["head"], "i10": i10,
        "other_findings": [f for f in report["findings"] if f["invariant"] != "I10"]}) + "\n",
        encoding="utf-8", newline="\n")
    print(f"{a.head}: captured {len(snap['functions'])} functions, {len(snap['relations'])} relations, "
          f"{len(snap['triggers'])} triggers; verifier status {report['status']}, I10 findings "
          f"{[f['detail'].get('problem') for f in i10]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
