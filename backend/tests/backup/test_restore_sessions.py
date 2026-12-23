"""SR-A1-1: after a real restore no session of the backup works, an agency owner's included (app.backup.sessions)."""

import asyncio
import json
import os
import secrets
import subprocess

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.agency.auth import AgencyAuthRepository
from app.backup import sessions
from app.core.config import get_settings
from tests.agency.test_agency_portal_db import AGENCY, PASSWORD, owner, portal  # noqa: F401 (portal: the fixture)
from tests.backup.test_restore_check import _pg_bin, _server_major
from tests.backup.test_restore_databases import only
from tests.integration import DOMAIN, PG_HOST, fixture_db, new_browser, requires_db, signed_in, target
from tests.jobs.test_jobs_db import factory

pytestmark = requires_db
ME = "/api/v1/agency/me"
OLD_STEP = "UPDATE public.sessions SET revoked_at = now() WHERE revoked_at IS NULL"  # the runbook's step until SR-A1-1
UNUSABLE = "UPDATE public.agency_accounts SET password_hash = 'unusable: reset after a restore'"  # the runbook's text


def test_after_a_real_restore_the_step_ends_the_agency_sessions_too(portal, monkeypatch, capsys):  # noqa: F811
    major = _server_major()
    pg_bin = _pg_bin(major)
    if pg_bin is None:
        pytest.skip(f"no PostgreSQL {major} binaries matching the test server")
    b, headers, _ = owner(portal, "ag-restore")
    signed_in(new_browser(portal), "restore-creator" + DOMAIN)
    cookie = portal.app_state.settings.agency_session_cookie_name
    token = b.cookies.get(cookie)
    name, port = target()
    user, copy = os.environ.get("PGUSER", "postgres"), f"hc_restorecheck_{secrets.token_hex(6)}"
    server = ["-h", PG_HOST, "-p", str(port), "-U", user]
    dump = subprocess.run([str(pg_bin / "pg_dump"), *server, "-Fc", name], check=True, capture_output=True).stdout
    assert b.post("/api/v1/agency/auth/logout", headers=headers).status_code == 200  # ended after the backup
    assert b.get(ME, headers=AGENCY).status_code == 401
    dsn = f"host={PG_HOST} port={port} user={user} dbname={copy}"
    args = ["--dsn", dsn, "--confirm-database", copy]
    only(monkeypatch)

    with psycopg.connect(host=PG_HOST, port=port, user=user, dbname="postgres", autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{copy}" OWNER hyperchat_owner')
        try:
            subprocess.run([str(pg_bin / "pg_restore"), "--exit-on-error", "--single-transaction", *server, "-d", copy],
                           input=dump, check=True, capture_output=True)
            monkeypatch.setenv("HYPERCHAT_DB_NAME", copy)
            get_settings.cache_clear()
            from app.main import create_app
            with TestClient(create_app(), base_url="https://testserver") as restored:  # the API on the restored copy
                restored.cookies.set(cookie, token)
                with psycopg.connect(dsn, autocommit=True) as conn:
                    assert conn.execute(OLD_STEP).rowcount >= 1
                assert restored.get(ME, headers=AGENCY).status_code == 200  # the defect: the old step leaves it working
                assert sessions.main([*args, "--check-only"]) == 1  # the restore is not finished
                assert sessions.main(["--dsn", dsn, "--confirm-database", "another"]) == 2
                assert restored.get(ME, headers=AGENCY).status_code == 200  # neither changed anything
                assert sessions.main(args) == 0
                assert restored.get(ME, headers=AGENCY).status_code == 401
                assert sessions.main([*args, "--check-only"]) == 0
            done = json.loads([x for x in capsys.readouterr().out.splitlines() if x.startswith('{"absent"')][-1])
            assert done["still_open"] == {"agency_sessions": 0, "sessions": 0}
            # 453-F3: the old database and its copy are told apart
            with psycopg.connect(host=PG_HOST, port=port, user=user, dbname=name, autocommit=True) as conn:
                old = sessions.identity(conn)
            assert done["database"] == {"name": copy, "oid": done["database"]["oid"], "migration": old["migration"]}
            assert old["name"] == name and old["oid"] != done["database"]["oid"] and old["migration"]
            with psycopg.connect(dsn, autocommit=True) as conn:  # a set from before the agency portal
                conn.execute("DROP TABLE public.agency_sessions CASCADE")
                with pytest.raises(sessions.NotRestored, match="does not apply"):
                    sessions.run(conn, check_only=False, before_0063=True)
                conn.execute("UPDATE public.alembic_version SET version_num = '0062'")
                assert sessions.run(conn, check_only=False, before_0063=True) == {
                    "ended": {"sessions": 0}, "still_open": {"sessions": 0}, "absent": ["agency_sessions"]}
        finally:
            admin.execute(f'DROP DATABASE IF EXISTS "{copy}" WITH (FORCE)')


def test_one_step_ends_creator_and_agency_sessions(portal):  # noqa: F811
    owner(portal, "ag-restore-both")
    signed_in(new_browser(portal), "restore-both" + DOMAIN)
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        before = sessions.run(conn, check_only=True)
        assert before["ended"] == {} and all(before["still_open"][t] >= 1 for t in sessions.TABLES)
        assert sessions.run(conn, check_only=False) == {"ended": before["still_open"], "absent": [],
                                                        "still_open": {"sessions": 0, "agency_sessions": 0}}


def test_a_database_without_the_sessions_table_is_refused_and_an_older_set_says_what_it_lacks(monkeypatch,
                                                                                                    capsys):
    """453-F1: a restore that failed, or another cluster's port: an empty database of the right name proves nothing."""
    _, port = target()
    user, copy = os.environ.get("PGUSER", "postgres"), f"hc_restorecheck_{secrets.token_hex(6)}"
    dsn = f"host={PG_HOST} port={port} user={user} dbname={copy}"
    args = ["--dsn", dsn, "--confirm-database", copy]
    only(monkeypatch)

    def refused(missing: str = "public.sessions", flags: tuple = ((), ("--set-before-0063",))) -> None:
        for extra in (["--check-only"], []):
            for flag in flags:
                assert sessions.main([*args, *extra, *flag]) == 2, (extra, flag)
                out, err = capsys.readouterr()
                assert out == "" and missing in err, (out, err)

    with psycopg.connect(host=PG_HOST, port=port, user=user, dbname="postgres", autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{copy}"')
        try:
            refused()
            with psycopg.connect(dsn, autocommit=True) as conn:
                conn.execute("CREATE TABLE public.agency_sessions (revoked_at timestamptz)")
                conn.execute("INSERT INTO public.agency_sessions VALUES (NULL)")
                refused()  # the other table alone is no HyperChat database either
                assert conn.execute("SELECT revoked_at FROM public.agency_sessions").fetchall() == [(None,)]
                conn.execute("ALTER TABLE public.agency_sessions RENAME TO sessions")
                refused("public.agency_sessions", flags=((),))  # never a pass unless the operator says it is an old set
                assert conn.execute("SELECT revoked_at FROM public.sessions").fetchall() == [(None,)]
                conn.execute("CREATE TABLE public.alembic_version AS SELECT '0062'::text AS version_num")
                oid = conn.execute("SELECT oid::bigint FROM pg_database WHERE datname = %s", (copy,)).fetchone()[0]
            for extra, code, ended, still_open in ((["--check-only"], 1, {}, 1), ([], 0, {"sessions": 1}, 0),
                                                   (["--check-only"], 0, {}, 0)):
                assert sessions.main([*args, *extra, "--set-before-0063"]) == code
                assert json.loads(capsys.readouterr().out) == {
                    "absent": ["agency_sessions"], "ended": ended, "still_open": {"sessions": still_open},
                    "database": {"name": copy, "oid": oid, "migration": "0062"}, "other_databases": []}
            admin.execute(f'ALTER DATABASE "{copy}" RENAME TO "{copy}_now"')  # the switch: another name, the same oid
            copy += "_now"
            with psycopg.connect(host=PG_HOST, port=port, user=user, dbname=copy, autocommit=True) as conn:
                assert sessions.identity(conn) == {"name": copy, "oid": oid, "migration": "0062"}
        finally:
            admin.execute(f'DROP DATABASE IF EXISTS "{copy}" WITH (FORCE)')


def test_the_runbooks_unusable_agency_password_refuses_sign_in_and_still_allows_a_reset(portal):  # noqa: F811
    email = "ag-restore-pw" + DOMAIN
    owner(portal, "ag-restore-pw")

    def sign_in() -> int:
        return new_browser(portal).post("/api/v1/agency/auth/login", json={"email": email, "password": PASSWORD},
                                        headers=AGENCY).status_code
    assert sign_in() == 200
    with fixture_db() as conn:
        assert conn.execute(UNUSABLE + " WHERE email = %s", (email,)).rowcount == 1
    assert sign_in() == 401
    repo = AgencyAuthRepository(factory("hyperchat_auth"))
    assert asyncio.run(repo.issue_reset(email, secrets.token_hex(32), 30)) is True
