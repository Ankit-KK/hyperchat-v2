"""Owner decision Q-87 (migration 0114) on a real PostgreSQL 17: the one extra role membership, what its role may read,
and that the payment verifier refuses everything beside it. Every change of a role or a right is made by the superuser of
the throwaway server in a transaction that is rolled back, on a fresh copy of the migrated template, so this runs in CI
(which never alters an existing role for good)."""

import importlib.util
import os
import re
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from app.backup import restore_check
from app.payments import verify
from tests.integration import PG_HOST

ROOT = Path(__file__).resolve().parents[3]
HISTORY, OWNER = "hyperchat_history", verify.OWNER
FN = "public.admin_closed_history(timestamptz, timestamptz)"
EDGE = f"role_edge:{OWNER}->{HISTORY}"
REFUSED = psycopg.errors.InsufficientPrivilege


def _migration(name: str = "0114_admin_account_history"):
    spec = importlib.util.spec_from_file_location(f"_m{name[:4]}", ROOT / f"database/migrations/versions/{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MIGRATION = _migration()
RESERVES = _migration("0150_ledger_creator_reserves")  # the function's text since then, and three tables more
CLOSED_COLUMNS = {**MIGRATION.CLOSED_COLUMNS, **RESERVES.HISTORY_COLUMNS}


@pytest.fixture
def sup(verify_db):
    """The superuser in a transaction on a fresh copy of the migrated database; rolled back whatever happens."""
    with psycopg.connect(make_conninfo(os.environ["HYPERCHAT_TEST_VERIFY_ADMIN"], dbname=verify_db)) as conn:
        assert conn.info.server_version >= 170000
        try:
            yield conn
        finally:
            conn.rollback()


def problems(conn, head: str | None = None) -> list[str]:
    """The verifier's own catalog statements and its classifier, on this transaction's catalog; at the head the database
    is migrated to unless another is named (a later migration may replace a pinned body, as 0116 does)."""
    head = head or conn.execute("SELECT version_num FROM public.alembic_version").fetchone()[0]
    union = verify.all_heads()
    names, rels = {"names": sorted(union.functions)}, {"rels": list(union.rights_relations)}
    read = {"rels": list(union.read_relations)}
    with conn.cursor(row_factory=dict_row) as cur:
        def q(sql, params=None):
            return cur.execute(sql, params).fetchall()
        cat = {
            "roles": q(verify.CAT_ROLES), "members": q(verify.CAT_MEMBERS_16),
            "database_owner": q(verify.CAT_DATABASE)[0]["owner"], "relations": q(verify.CAT_RELATIONS, read),
            "schema_owner": q(verify.CAT_SCHEMA)[0]["owner"], "table_rights": q(verify.CAT_TABLE_RIGHTS_17, rels),
            "column_rights": q(verify.CAT_COLUMN_RIGHTS, rels), "function_rights": q(verify.CAT_FUNCTION_RIGHTS, names),
            "schema_create": q(verify.CAT_SCHEMA_CREATE), "function_acl": q(verify.CAT_FUNCTION_ACL, names),
            "schema_acl": q(verify.CAT_SCHEMA_ACL), "table_acl": q(verify.CAT_TABLE_ACL, rels),
            "column_acl": q(verify.CAT_COLUMN_ACL, rels),
            "triggers": q(verify.CAT_TRIGGERS, {"rels": [*union.trigger_relations, *verify.PINNED_TRIGGER_ONLY]}),
            "rules": q(verify.CAT_RULES, read), "functions": q(verify.CAT_FUNCTIONS, names),
            "holdings": q(verify.CAT_HOLDINGS, {"roles": sorted(union.holdings)})}
    return sorted(p for _, _, p, _ in verify.i10_problems(cat, 170000, head=head)[0])


def test_the_migrated_database_is_clean_at_its_own_head_and_the_same_membership_is_refused_before_it(sup):
    assert problems(sup) == []
    before = problems(sup, "0099")
    assert EDGE in before and f"role_edge_missing:{OWNER}->{HISTORY}" not in before
    assert f"role_holding:{HISTORY}:schema:public::USAGE" in before


HOLDS = f"role_holding:{HISTORY}:"
GRANT_EDGE = f"GRANT {HISTORY} TO {OWNER} WITH "


@pytest.mark.parametrize("change, problem", [
    # the membership: absent, or with another option
    (f"REVOKE {HISTORY} FROM {OWNER}", f"role_edge_missing:{OWNER}->{HISTORY}"),
    (GRANT_EDGE + "INHERIT TRUE", EDGE), (GRANT_EDGE + "SET FALSE", EDGE), (GRANT_EDGE + "ADMIN TRUE", EDGE),
    # another member, or the role a member of something
    *((f"GRANT {HISTORY} TO {r} WITH INHERIT FALSE, SET TRUE", f"role_edge:{r}->{HISTORY}")
      for r in (*verify.RUNTIME_ROLES, "hyperchat_migrator", "hyperchat_settle", "hyperchat_ledger")),
    (f"GRANT hyperchat_app TO {HISTORY}", f"role_edge:{HISTORY}->hyperchat_app"),
    (f"GRANT pg_read_all_data TO {HISTORY}", "predefined_role_path:pg_read_all_data"),
    # its attributes
    *((f"ALTER ROLE {HISTORY} {a}", f"role_attribute:{c}") for a, c in (
        ("LOGIN", "rolcanlogin"), ("SUPERUSER", "rolsuper"), ("CREATEROLE", "rolcreaterole"), ("INHERIT", "rolinherit"),
        ("CREATEDB", "rolcreatedb"), ("BYPASSRLS", "rolbypassrls"), ("REPLICATION", "rolreplication"))),
    # a right beyond its columns, on a settlement table and on tables the other checks do not read
    (f"GRANT SELECT ON public.ledger_settlement_batches TO {HISTORY}",
     HOLDS + "relation:public.ledger_settlement_batches::SELECT"),
    (f"GRANT SELECT (reason) ON public.payment_refund_confirmations TO {HISTORY}",
     HOLDS + "column:public.payment_refund_confirmations:reason:SELECT"),
    (f"GRANT SELECT (operator) ON public.stepup_events TO {HISTORY}",
     HOLDS + "column:public.stepup_events:operator:SELECT"),
    (f"GRANT UPDATE (imported_at) ON public.ledger_settlement_batches TO {HISTORY}",
     HOLDS + "column:public.ledger_settlement_batches:imported_at:UPDATE"),
    (f"GRANT INSERT ON public.ledger_settlement_receipts TO {HISTORY}",
     HOLDS + "relation:public.ledger_settlement_receipts::INSERT"),
    (f"GRANT SELECT (email) ON public.users TO {HISTORY}", HOLDS + "column:public.users:email:SELECT"),
    (f"GRANT DELETE ON public.admin_account_events TO {HISTORY}", HOLDS + "relation:public.admin_account_events::DELETE"),
    (f"GRANT CREATE ON SCHEMA public TO {HISTORY}", HOLDS + "schema:public::CREATE"),
    (f"GRANT EXECUTE ON FUNCTION public.ledger_post_donation(uuid) TO {HISTORY}",
     HOLDS + "function:public.ledger_post_donation(p_donation uuid)::EXECUTE"),
    (f"ALTER FUNCTION public.ledger_post_donation(uuid) OWNER TO {HISTORY}",
     HOLDS + "function:public.ledger_post_donation(p_donation uuid)::OWNER"),
    (f"ALTER FUNCTION public.ledger_post_donation(uuid) OWNER TO {HISTORY}", "ownership:ledger_post_donation"),
    (f"ALTER TABLE public.users OWNER TO {HISTORY}", HOLDS + "other:table public.users::o"),
    (f"CREATE SCHEMA zz AUTHORIZATION {HISTORY}", HOLDS + "other:schema zz::o"),
    (f"ALTER DEFAULT PRIVILEGES FOR ROLE {OWNER} IN SCHEMA public GRANT SELECT ON TABLES TO {HISTORY}",
     HOLDS + "other:default acl"),
    (f"GRANT SELECT (imported_at) ON public.ledger_settlement_batches TO {HISTORY} WITH GRANT OPTION",
     f"grant_option:column:public.ledger_settlement_batches:{HISTORY}"),
    (f"REVOKE SELECT (event) ON public.stepup_events FROM {HISTORY}",
     f"role_holding_missing:{HISTORY}:column:public.stepup_events:event:SELECT"),
    # the function: its owner, its header, who may run it
    (f"ALTER FUNCTION {FN} OWNER TO {OWNER}", "ownership:admin_closed_history"),
    (f"ALTER FUNCTION {FN} SET search_path = public", "search_path"), (f"ALTER FUNCTION {FN} RESET ALL", "search_path"),
    (f"ALTER FUNCTION {FN} SECURITY INVOKER", "security"), (f"ALTER FUNCTION {FN} VOLATILE", "function_attr:provolatile"),
    (f"GRANT EXECUTE ON FUNCTION {FN} TO PUBLIC", "public_execute"),
    (f"GRANT EXECUTE ON FUNCTION {FN} TO hyperchat_worker", "function_acl:admin_closed_history("),
    (f"REVOKE EXECUTE ON FUNCTION {FN} FROM hyperchat_app", "function_acl_missing:admin_closed_history("),
    (RESERVES.HISTORY_SQL.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION").replace("'refund_confirmed'", "'x'"),
     "body_drift"),
    # an application role with a direct right on a settlement table
    ("GRANT SELECT ON public.ledger_settlement_sync_requests TO hyperchat_app",
     "table_acl:ledger_settlement_sync_requests:hyperchat_app:SELECT"),
])
def test_the_verifier_refuses_everything_beside_the_approved_exception(sup, change, problem):
    sup.execute(change)
    got = problems(sup)
    assert any(p.startswith(problem) for p in got), got


def test_the_role_reads_exactly_its_columns_and_writes_nothing(sup):
    """As the role itself, over every column of the sixteen tables, and over every relation by the catalog."""
    columns = sup.execute("SELECT c.relname::text, a.attname::text FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
                          "WHERE c.relnamespace = 'public'::regnamespace AND c.relname = ANY(%s) AND a.attnum > 0 "
                          "AND NOT a.attisdropped", (list(CLOSED_COLUMNS),)).fetchall()
    allowed = {(t, c) for t, cols in CLOSED_COLUMNS.items() for c in cols}
    assert allowed < set(columns) and {t: list(c) for t, c in {**verify.HISTORY_COLUMNS, **verify._HISTORY_OWNER_RECORDS}.items()} == CLOSED_COLUMNS
    sup.execute(f"SET LOCAL ROLE {HISTORY}")

    def ok(sql: str) -> bool:
        try:
            with sup.transaction():
                sup.execute(sql)
            return True
        except REFUSED:
            return False
    assert {(t, c) for t, c in columns if ok(f'SELECT "{c}" FROM public.{t} LIMIT 0')} == allowed
    for table, cols in CLOSED_COLUMNS.items():
        assert not any(ok(sql) for sql in (
            f"SELECT * FROM public.{table}", f"INSERT INTO public.{table} DEFAULT VALUES", f"DELETE FROM public.{table}",
            f"UPDATE public.{table} SET {cols[0]} = {cols[0]}", f"TRUNCATE public.{table}")), table
    # read through PUBLIC or otherwise: nothing else in the schema, and no object of its own may be made
    anything = sup.execute(
        "SELECT c.relname::text, a.attname::text FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 "
        "AND NOT a.attisdropped WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'v', 'm', 'p', 'f') "
        "AND has_column_privilege(current_user, c.oid, a.attnum, 'SELECT, INSERT, UPDATE, REFERENCES')").fetchall()
    assert set(anything) == allowed
    assert not ok("CREATE TABLE public.zz (a int)") and not ok("CREATE FUNCTION public.zz() RETURNS int LANGUAGE sql AS 'SELECT 1'")


def test_even_a_changed_body_cannot_read_an_amount(sup):
    """The limit is the owner's rights, not the text: the body replaced by one that returns a settlement's size."""
    body = RESERVES.HISTORY_SQL.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
    changed = re.sub(r"\$\$.*\$\$", "$$ SELECT b.imported_at, b.row_count::text, b.imported_by, b.label, NULL::uuid "
                     "FROM public.ledger_settlement_batches b $$", body, flags=re.S)
    assert changed != body
    sup.execute("SET LOCAL ROLE hyperchat_app")
    sup.execute("SELECT * FROM public.admin_closed_history('2020-01-01', 'infinity')").fetchall()
    sup.execute("RESET ROLE")
    sup.execute(changed)
    sup.execute("SET LOCAL ROLE hyperchat_app")
    with pytest.raises(REFUSED, match="ledger_settlement_batches"):
        sup.execute("SELECT * FROM public.admin_closed_history('2020-01-01', 'infinity')")


def test_the_function_is_hardened(sup):
    assert sup.execute("SELECT pg_get_userbyid(proowner)::text, prosecdef, provolatile::text, proconfig, proacl::text "
                       "FROM pg_proc WHERE oid = %s::regprocedure", (FN,)).fetchone() == (
        HISTORY, True, "s", ["search_path=pg_catalog, pg_temp"], f"{{hyperchat_app=X/{HISTORY}}}")


def test_no_runtime_role_becomes_the_reader_and_the_owner_inherits_nothing(sup, verify_db):
    logins = [r for (r,) in sup.execute("SELECT rolname::text FROM pg_roles WHERE rolname LIKE 'hyperchat\\_%' AND rolcanlogin "
                                        "AND rolname <> 'hyperchat_migrator'")]
    assert len(logins) >= 13
    for role in logins:
        assert sup.execute("SELECT pg_has_role(%s, %s, 'MEMBER'), pg_has_role(%s, %s, 'SET')",
                           (role, HISTORY, role, HISTORY)).fetchone() == (False, False), role
    for role in verify.RUNTIME_ROLES:  # the ones this database lets in, in their own sessions
        with psycopg.connect(f"host={PG_HOST} port={sup.info.port} dbname={verify_db} user={role}") as conn:
            with pytest.raises(REFUSED):
                conn.execute(f"SET ROLE {HISTORY}")
    for role in (OWNER, "hyperchat_migrator"):  # the migrator by two SET ROLE steps, as it reaches everything the owner may do
        assert sup.execute("SELECT pg_has_role(%s, %s, 'USAGE'), pg_has_role(%s, %s, 'SET')",
                           (role, HISTORY, role, HISTORY)).fetchone() == (False, True), role


def test_roles_sql_restores_exactly_the_approved_membership_and_the_old_file_removes_it(sup):
    """roles.sql repeated changes nothing; run after drift it puts the edge and the attributes back. The rollback: the file
    without the exception (every release before 0114) revokes the edge as a stray one, and the verifier is then clean at
    the earlier head but for this database's own 0114 objects."""
    text = (ROOT / "deploy/postgres/roles.sql").read_text(encoding="utf-8")
    edges = lambda: sup.execute(  # noqa: E731
        "SELECT roleid::regrole::text, member::regrole::text, admin_option, inherit_option, set_option FROM pg_auth_members "
        "WHERE roleid::regrole::text LIKE 'hyperchat%' OR member::regrole::text LIKE 'hyperchat%' ORDER BY 1").fetchall()
    designed = [(HISTORY, OWNER, False, False, True), (OWNER, "hyperchat_migrator", False, False, True)]
    assert edges() == designed
    sup.execute(text)
    assert edges() == designed and problems(sup) == []
    for drift in (f"REVOKE {HISTORY} FROM {OWNER}", GRANT_EDGE + "INHERIT TRUE, ADMIN TRUE",
                  f"GRANT {HISTORY} TO hyperchat_app", f"ALTER ROLE {HISTORY} LOGIN CREATEROLE"):
        sup.execute(drift)
        assert problems(sup)
        sup.execute(text)
        assert edges() == designed and problems(sup) == [], drift
    before = text.replace(f"ARRAY['{HISTORY}>{OWNER}']", "'{}'::text[]")
    assert before != text
    sup.execute(before)
    assert edges() == designed[1:]
    assert not [p for p in problems(sup, "0099") if p.startswith("role_edge")]


def test_a_restored_database_must_have_the_function_with_its_reader(sup):
    """restore_check: the one object hyperchat_owner does not own, and only with exactly that owner."""
    count = lambda: restore_check.not_owned(sup)  # noqa: E731
    assert count() == 0
    for wrong in (f"ALTER FUNCTION {FN} OWNER TO {OWNER}", f"ALTER FUNCTION public.ledger_post_donation(uuid) OWNER TO {HISTORY}"):
        with sup.transaction(force_rollback=True):
            sup.execute(wrong)
            assert count() == 1, wrong
