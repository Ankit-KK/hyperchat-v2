"""A revoked agency session stays revoked (migration 0115, Q-82): no statement, concurrent request or second app instance
brings it back, and signing in again makes a new session. Real app, scratch database, two real transactions."""

import asyncio
import threading
import time

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.agency.auth import AgencyAuthRepository
from tests.agency.test_agency_portal_db import AGENCY, PASSWORD, REFUSED, owner, portal  # noqa: F401 - fixture
from tests.integration import DOMAIN, db, fixture_db, new_browser, requires_db
from tests.jobs.test_jobs_db import factory

pytestmark = requires_db
ME = "/api/v1/agency/me"
LIVE = "UPDATE public.agency_sessions SET last_seen_at = now(), idle_expires_at = absolute_expires_at WHERE id = %s"
REVOKE = "UPDATE public.agency_sessions SET revoked_at = now() WHERE id = %s AND revoked_at IS NULL"


def sessions(local: str) -> list[dict]:
    with fixture_db() as conn:
        rows = conn.execute("SELECT to_jsonb(s) FROM public.agency_sessions s JOIN public.agency_accounts a "
                            "ON a.id = s.account_id WHERE a.email = %s ORDER BY s.created_at", (local + DOMAIN,))
        return [r[0] for r in rows]


def waiting_for_a_lock(pid: int) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with fixture_db() as conn:
            if conn.execute("SELECT cardinality(pg_blocking_pids(%s)) > 0", (pid,)).fetchone()[0]:
                return
        time.sleep(0.02)
    raise AssertionError("the second transaction did not wait for the first")


def overlap(first: str, second: str, sid: str):
    """`first` runs and stays open, `second` starts and waits for its row, then `first` commits: second's row count, or
    the error it got."""
    out = {}
    with db("hyperchat_auth") as a, db("hyperchat_auth") as b:
        def late():
            try:
                out["result"] = b.execute(second, (sid,)).rowcount
            except psycopg.Error as exc:
                out["result"] = exc
        pid = b.execute("SELECT pg_backend_pid()").fetchone()[0]
        a.execute("BEGIN")
        assert a.execute(first, (sid,)).rowcount == 1
        t = threading.Thread(target=late, daemon=True)
        t.start()
        waiting_for_a_lock(pid)
        a.execute("COMMIT")
        t.join(10)
    return out["result"]


@pytest.mark.parametrize("change", [
    "idle_expires_at = absolute_expires_at", "idle_expires_at = now()", "last_seen_at = now()", "revoked_at = NULL",
    "revoked_at = revoked_at + interval '1 day'", "revoked_at = revoked_at", "ip_address = NULL"])
def test_no_change_of_a_revoked_session_is_accepted_from_any_role(portal, change):  # noqa: F811
    b, headers, _ = owner(portal, "ag-rev-any")
    assert b.post("/api/v1/agency/auth/logout", headers=headers).status_code == 200
    before = sessions("ag-rev-any")
    assert before[0]["revoked_at"]
    for connect in (lambda: db("hyperchat_auth"), fixture_db):  # the API's role, and the table's owner
        with connect() as conn, pytest.raises(REFUSED, match="agency session"):
            conn.execute(f"UPDATE public.agency_sessions SET {change} WHERE id = %s", (before[0]["id"],))
    assert sessions("ag-rev-any") == before


def test_a_request_that_waited_for_the_revocation_does_not_bring_the_session_back(portal):  # noqa: F811
    b, _, _ = owner(portal, "ag-rev-race")
    sid = sessions("ag-rev-race")[0]["id"]
    got = overlap(REVOKE, LIVE, sid)  # a statement that forgot its own "not revoked"
    assert isinstance(got, REFUSED), got
    (row,) = sessions("ag-rev-race")
    assert row["revoked_at"] and row["idle_expires_at"] != row["absolute_expires_at"]
    assert b.get(ME, headers=AGENCY).status_code == 401


def test_the_apis_own_request_that_waited_finds_no_session(portal):  # noqa: F811
    b, _, _ = owner(portal, "ag-rev-api")
    (before,) = sessions("ag-rev-api")
    answer = {}
    with db("hyperchat_auth") as a:
        a.execute("BEGIN")
        a.execute(REVOKE, (before["id"],))
        pid = a.execute("SELECT pg_backend_pid()").fetchone()[0]
        # touch_seconds=0: a fresh session is written too, so this request waits for the lock (P-12 writes every 5 minutes)
        repo = AgencyAuthRepository(factory("hyperchat_auth"), touch_seconds=0)
        t = threading.Thread(target=lambda: answer.update(got=asyncio.run(repo.resolve(before["token_hash"], 7))),
                             daemon=True)
        t.start()
        deadline = time.monotonic() + 10
        with fixture_db() as conn:
            while not conn.execute("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE %s = ANY "
                                   "(pg_blocking_pids(pid)))", (pid,)).fetchone()[0]:
                assert time.monotonic() < deadline, "the request did not wait for the revocation"
                time.sleep(0.02)
        a.execute("COMMIT")
        t.join(10)
    assert answer == {"got": None}
    (after,) = sessions("ag-rev-api")
    assert after == {**before, "revoked_at": after["revoked_at"]} and after["revoked_at"]


def test_a_revocation_that_waited_for_a_request_still_ends_the_session(portal):  # noqa: F811
    b, _, _ = owner(portal, "ag-rev-late")
    assert overlap(LIVE, REVOKE, sessions("ag-rev-late")[0]["id"]) == 1
    assert sessions("ag-rev-late")[0]["revoked_at"] and b.get(ME, headers=AGENCY).status_code == 401


def test_two_revocations_at_once_both_succeed_and_the_first_time_stays(portal):  # noqa: F811
    owner(portal, "ag-rev-twice")
    sid = sessions("ag-rev-twice")[0]["id"]
    assert overlap(REVOKE, REVOKE, sid) == 0  # the second finds nothing to do; no error
    assert sessions("ag-rev-twice")[0]["revoked_at"]


def test_a_revocation_that_rolled_back_leaves_the_session_working(portal):  # noqa: F811
    b, _, _ = owner(portal, "ag-rev-undo")
    with db("hyperchat_auth") as conn:
        conn.execute("BEGIN")
        conn.execute(REVOKE, (sessions("ag-rev-undo")[0]["id"],))
        conn.execute("ROLLBACK")
    assert b.get(ME, headers=AGENCY).status_code == 200


def test_another_app_instance_refuses_it_at_once_and_a_new_sign_in_is_a_new_session(portal):  # noqa: F811
    from app.main import create_app
    local = "ag-rev-two"
    b, headers, _ = owner(portal, local)
    name = portal.app_state.settings.agency_session_cookie_name
    token = b.cookies.get(name)
    with TestClient(create_app(), base_url="https://testserver") as other:  # a second app object, same process
        other.cookies.set(name, token)
        assert other.get(ME, headers=AGENCY).status_code == 200  # it has seen the session alive
        assert b.post("/api/v1/agency/auth/logout", headers=headers).status_code == 200
        assert other.get(ME, headers=AGENCY).status_code == 401
        again = new_browser(portal)
        r = again.post("/api/v1/agency/auth/login", json={"email": local + DOMAIN, "password": PASSWORD}, headers=AGENCY)
        assert r.status_code == 200, r.text
        old, new = sessions(local)
        assert old["revoked_at"] and not new["revoked_at"]
        assert old["id"] != new["id"] and old["token_hash"] != new["token_hash"]
        assert again.get(ME, headers=AGENCY).status_code == 200 and other.get(ME, headers=AGENCY).status_code == 401


def test_revoked_sessions_can_still_be_removed(portal):  # noqa: F811
    """Retention and an account's removal delete rows: the rule is about updates only."""
    b, headers, _ = owner(portal, "ag-rev-clean")
    b.post("/api/v1/agency/auth/logout", headers=headers)
    with fixture_db() as conn:
        assert conn.execute("DELETE FROM public.agency_sessions WHERE id = %s",
                            (sessions("ag-rev-clean")[0]["id"],)).rowcount == 1
    assert sessions("ag-rev-clean") == []
