"""admin_session_hold (migration 9025): a write that names an administrator holds that administrator's account and session
until its transaction ends, and decides on what is committed now, by the real clock. Two real connections, the API's own
login roles, both orders. What one name alone is refused for: test_audit_record_rights_db.py."""

import hashlib
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from typing import NamedTuple

import psycopg
import pytest

from app.payments import verify
from tests.integration import DOMAIN, acting_admin, db, fixture_db, make_streamer, make_user, requires_db
from tests.stepup.test_actor_guard_db import REFUSED
from tests.stepup.test_audit_record_rights_db import REOPEN, RUNTIME, event, refused
from tests.stepup.test_sec_a_f_db import rejected_application
from tests.stepup.test_stepup_db import CONSUME, guards_off, verifier  # noqa: F401
from tests.stepup.test_stepup_enforcement_db import approved, grant_row, key_hash, mode, signup  # noqa: F401

pytestmark = requires_db
STRICTER = (psycopg.IsolationLevel.REPEATABLE_READ, psycopg.IsolationLevel.SERIALIZABLE)
# how an administrator stops being one who is signed in; each waits for a write that holds them
ENDINGS = {
    "session ended": "UPDATE public.sessions SET revoked_at = now() WHERE user_id = %s",
    "switched off": "UPDATE public.users SET is_active = false WHERE id = %s",
    "role removed": "UPDATE public.users SET role = 'user' WHERE id = %s",
}


class Write(NamedTuple):
    """One write of an API role that names an administrator. `run` raises REFUSED for a refusal, also where the function
    answers with a code; `rows` is everything it may write."""
    role: str
    run: Callable[[psycopg.Connection, str], None]
    rows: Callable[[], tuple]
    lock: tuple | None = None  # the row the function waits for between its first check and its write


def _answer(got: str) -> None:
    if got != "ok":
        assert got == "not_authorized"
        raise REFUSED(got)


def _rows(sql: str, args: tuple) -> Callable[[], tuple]:
    def rows() -> tuple:
        with fixture_db() as conn:
            return conn.execute(sql, args).fetchone()
    return rows


def _application(name: str, role: str, statement: Callable[[str, str], tuple], new=signup) -> Write:
    app = new(name)
    return Write(role, lambda conn, who: conn.execute(*statement(app, who)), _rows(
        "SELECT review_status, reviewed_by, reviewed_at, (SELECT count(*) FROM public.application_events e WHERE "
        "e.signup_id = a.id) FROM public.user_signups a WHERE a.id = %s", (app,)))


def _creator(name: str, role: str, sql: str, answers: bool, waits: bool) -> Write:
    sid = make_streamer("authtest-" + name)

    def run(conn, who):
        got = conn.execute(sql, (sid, who)).fetchone()[0]
        if answers:
            _answer(got)
    return Write(role, run, _rows(
        "SELECT status, (SELECT count(*) FROM public.creator_status_events e WHERE e.streamer_id = s.id), (SELECT count(*) "
        "FROM public.kyc_restrictions r WHERE r.streamer_id = s.id), (SELECT count(*) FROM public.kyc_enforcement_events k "
        "WHERE k.streamer_id = s.id) FROM public.streamers s WHERE s.id = %s", (sid,)),
        ("SELECT 1 FROM public.streamers WHERE id = %s FOR UPDATE", (sid,)) if waits else None)


def _invite(name: str) -> Write:
    app, sid = signup(name), make_streamer("authtest-" + name)
    with fixture_db() as conn:
        conn.execute("UPDATE public.user_signups SET review_status = 'approved', streamer_id = %s WHERE id = %s", (sid, app))
    return Write("hyperchat_lifecycle", lambda conn, who: _answer(conn.execute(
        "SELECT o_result FROM public.onboarding_issue_invite(%s, %s, 7, %s, false)", (app, key_hash(), who)).fetchone()[0]),
        _rows("SELECT invite_id, (SELECT count(*) FROM public.user_invites i WHERE i.signup_id = a.id), (SELECT count(*) "
              "FROM public.application_events e WHERE e.signup_id = a.id) FROM public.user_signups a WHERE a.id = %s", (app,)),
        ("SELECT 1 FROM public.user_signups WHERE id = %s FOR UPDATE", (app,)))


def _function(sql: str, args: Callable[[str], tuple], answer: str, rows: tuple, lock: tuple) -> Write:
    """A function of 9027, called by hyperchat_app: `answer` when it worked."""
    def run(conn, who):
        got = conn.execute(sql, args(who)).fetchone()[0]
        _answer("ok" if got == answer else got)
    return Write("hyperchat_app", run, _rows(*rows), lock)


def _applied(name: str) -> str:
    with fixture_db() as conn:
        return conn.execute(
            "INSERT INTO public.agency_applications (organization_name, organization_type, country_code, representative_name,"
            " contact_email, description, terms_version, terms_sha256) VALUES ('Held', 'agency', 'IN', 'Rep', %s, 'd', 'v1', "
            "repeat('a', 64)) RETURNING id::text", (name + DOMAIN,)).fetchone()[0]


def _approve_agency(name: str) -> Write:
    app = _applied(name)
    return _function("SELECT o_result FROM public.agency_application_approve(%s, %s)", lambda who: (app, who), "approved", (
        "SELECT review_status, reviewed_by, agency_id, (SELECT count(*) FROM public.agencies) FROM public.agency_applications "
        "WHERE id = %s", (app,)), ("SELECT 1 FROM public.agency_applications WHERE id = %s FOR UPDATE", (app,)))


def _agency(name: str, sql: str, answer: str) -> Write:
    app = _applied(name)
    with db() as conn:
        agency = conn.execute("SELECT o_agency_id::text FROM public.agency_application_approve(%s, %s)",
                              (app, acting_admin().user.id)).fetchone()[0]
    return _function(sql, lambda who: (agency, who), answer, (
        "SELECT status, (SELECT count(*) FROM public.agency_status_events e WHERE e.agency_id = a.id), (SELECT count(*) FROM "
        "public.agency_invoice_thresholds t WHERE t.agency_id = a.id) FROM public.agencies a WHERE a.id = %s", (agency,)),
        ("SELECT 1 FROM public.agencies WHERE id = %s FOR UPDATE", (agency,)))


def _payout_hold(name: str) -> Write:
    with fixture_db() as conn:
        hold = conn.execute("INSERT INTO public.kyc_payout_holds (user_id, reason) VALUES (%s, 'non_pan_kyc') RETURNING "
                            "id::text", (make_user(name + DOMAIN),)).fetchone()[0]
    return _function("SELECT public.kyc_clear_payout_hold(%s, %s, 'x')", lambda who: (hold, who), "cleared", (
        "SELECT cleared_at, cleared_by FROM public.kyc_payout_holds WHERE id = %s", (hold,)),
        ("SELECT 1 FROM public.kyc_payout_holds WHERE id = %s FOR UPDATE", (hold,)))


def _user_invite(name: str) -> Write:
    return Write("hyperchat_auth", lambda conn, who: conn.execute(
        "INSERT INTO public.user_invites (email, role, token_hash, invited_by, expires_at) VALUES (%s, 'streamer', %s, %s, "
        "now() + interval '1 day')", (name + DOMAIN, key_hash(), who)),
        _rows("SELECT count(*) FROM public.user_invites WHERE email = %s", (name + DOMAIN,)))


WRITES: dict[str, Callable[[str], Write]] = {
    "event": lambda n: _application(n, "hyperchat_app", lambda app, who: event(app, "note", who, "held")),
    "event, sign-in role": lambda n: _application(n, "hyperchat_auth", lambda app, who: event(app, "note", who, "held")),
    "decision": lambda n: _application(n, "hyperchat_app", lambda app, who: (REOPEN, (who, app)), rejected_application),
    # a rename needs its passkey since 9026: test_decision_passkeys_db.py
    "restrict": lambda n: _creator(n, "hyperchat_app", "SELECT public.kyc_restrict_creator(%s, 'admin_hold', 'x', %s)",
                                   answers=False, waits=True),
    "end grace": lambda n: _creator(n, "hyperchat_auth", "SELECT public.kyc_revoke_grace(%s, 'x', %s)",
                                    answers=False, waits=False),
    "suspend": lambda n: _creator(n, "hyperchat_lifecycle", "SELECT public.kyc_change_creator_status(%s, 'suspend', "
                                  "'active', %s, 'x', NULL)", answers=True, waits=True),
    "invite": _invite,
    # 9027's; the others are the same text at the place database/tests/test_admin_session_functions.py checks
    "approve agency": _approve_agency,
    "suspend agency": lambda n: _agency(n, "SELECT public.agency_suspend(%s, %s, 'admin_decision', 'x')", "suspended"),
    "invoice threshold": lambda n: _agency(n, "SELECT o_result FROM public.agency_invoice_threshold_set(%s, %s, 'INR', 100, "
                                           "'x')", "set"),
    "clear payout hold": _payout_hold,
    "invitation": _user_invite,
}
WAITING = ("restrict", "suspend", "invite", "approve agency", "suspend agency", "invoice threshold", "clear payout hold")
ACCOUNT_FIRST = ("restrict", "suspend", "invite")  # 0140: they hold the account before their own row; the others as before


@pytest.fixture(params=WRITES)
def write(request, env) -> Write:
    return WRITES[request.param]("hold-write")


class Later:
    """`work(conn)` on a connection of its own, in a thread; `blocked()` returns once it waits for a lock."""

    def __init__(self, conn: psycopg.Connection, work: Callable) -> None:
        self.pid, self.error = conn.info.backend_pid, None

        def run():
            try:
                work(conn)
            except psycopg.Error as exc:
                self.error = exc
        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def blocked(self) -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with fixture_db() as conn:
                if conn.execute("SELECT cardinality(pg_blocking_pids(%s)) > 0", (self.pid,)).fetchone()[0]:
                    return
            time.sleep(0.02)
        raise AssertionError(f"it did not wait for the first transaction ({self.error!r})")

    def done(self) -> psycopg.Error | None:
        self.thread.join(20)
        assert not self.thread.is_alive()
        return self.error


@contextmanager
def undone(role: str):
    """A transaction that never commits: a kept enforcement event stops every later test's donations (KYC witness)."""
    with db(role) as conn, conn.transaction(force_rollback=True):
        yield conn


def expire(column: str, who: str) -> None:
    with fixture_db() as conn:
        assert conn.execute(f"UPDATE public.sessions SET {column} = clock_timestamp() WHERE user_id = %s", (who,)).rowcount


# ── one transaction ─────────────────────────────────────────────────────────────

def test_a_signed_in_administrator_may_write(write):
    before = write.rows()
    with undone(write.role) as conn:
        write.run(conn, acting_admin().user.id)
    assert write.rows() == before


@pytest.mark.parametrize("column", ["idle_expires_at", "absolute_expires_at"])
def test_a_transaction_opened_before_the_expiry_gets_no_longer(write, column):
    who, before = acting_admin().user.id, write.rows()
    with undone(write.role) as conn:
        opened = conn.execute("SELECT now()").fetchone()[0]
        expire(column, who)
        with fixture_db() as other:  # still in the future for this transaction's now()
            assert other.execute(f"SELECT {column} > %s FROM public.sessions WHERE user_id = %s", (opened, who)).fetchone()[0]
        with pytest.raises(REFUSED), conn.transaction():
            write.run(conn, who)
    assert write.rows() == before


@pytest.mark.parametrize("ending", ENDINGS)
def test_a_change_during_the_open_transaction_counts(write, ending):
    who, before = acting_admin().user.id, write.rows()
    with undone(write.role) as conn:
        conn.execute("SELECT now()")
        with fixture_db() as other:
            other.execute(ENDINGS[ending], (who,))
        with pytest.raises(REFUSED), conn.transaction():
            write.run(conn, who)
    assert write.rows() == before


def test_a_session_ended_by_the_same_transaction_is_no_session(env):
    app, who = signup("hold-own"), acting_admin().user.id
    refused([(ENDINGS["session ended"], (who,)), event(app, "note", who)], "who is signed in")


@pytest.mark.parametrize("level", STRICTER)
def test_a_stricter_isolation_level_is_refused(write, level):
    who, before = acting_admin().user.id, write.rows()
    with db(write.role) as conn:
        conn.isolation_level = level
        with pytest.raises(psycopg.errors.InvalidTransactionState, match="READ COMMITTED"), conn.transaction():
            write.run(conn, who)
    assert write.rows() == before


# ── both orders with a revocation ───────────────────────────────────────────────

@pytest.mark.parametrize("ending", ENDINGS)
@pytest.mark.parametrize("kept", [True, False], ids=["committed", "rolled back"])
def test_a_revocation_that_came_first_decides(write, ending, kept):
    """The write waits for it: refused when it commits, carried out when it is taken back."""
    who, before = acting_admin().user.id, write.rows()
    with fixture_db() as first, db(write.role) as conn:
        first.execute("BEGIN")
        first.execute(ENDINGS[ending], (who,))

        def late(c):
            with c.transaction(force_rollback=True):
                write.run(c, who)
        second = Later(conn, late)
        second.blocked()
        first.execute("COMMIT" if kept else "ROLLBACK")
        error = second.done()
    assert isinstance(error, REFUSED) if kept else error is None, error
    assert write.rows() == before


@pytest.mark.parametrize("ending", ENDINGS)
def test_a_revocation_that_comes_second_waits_for_the_write(write, ending):
    who = acting_admin().user.id
    with fixture_db() as conn:
        with undone(write.role) as first:
            write.run(first, who)
            second = Later(conn, lambda c: c.execute(ENDINGS[ending], (who,)))
            second.blocked()
        assert second.done() is None
        assert conn.execute("SELECT NOT EXISTS (SELECT 1 FROM public.sessions s JOIN public.users u ON u.id = s.user_id "
                            "WHERE u.id = %s AND u.is_active AND u.role = 'admin' AND s.revoked_at IS NULL)",
                            (who,)).fetchone()[0]


def test_a_committed_write_keeps_its_name_when_the_revocation_waited(env):
    app, who = signup("hold-kept"), acting_admin().user.id
    with fixture_db() as conn:
        with db() as first, first.transaction():
            first.execute(*event(app, "note", who, "held"))
            second = Later(conn, lambda c: c.execute(ENDINGS["session ended"], (who,)))
            second.blocked()
        assert second.done() is None
        assert conn.execute("SELECT count(*) FROM public.application_events WHERE signup_id = %s AND actor_user_id = %s",
                            (app, who)).fetchone()[0] == 1
    refused([event(app, "note", who)], "who is signed in")


@pytest.mark.parametrize("change", [*ENDINGS, "idle_expires_at", "absolute_expires_at"])
@pytest.mark.parametrize("name", WAITING)
def test_the_check_is_repeated_after_a_wait_for_the_functions_own_lock(env, name, change):
    write, who = WRITES[name]("hold-wait"), acting_admin().user.id
    before = write.rows()
    with fixture_db() as first, db(write.role) as conn:
        first.execute("BEGIN")
        first.execute(*write.lock)

        def late(c):
            with c.transaction():
                write.run(c, who)
        second = Later(conn, late)
        second.blocked()  # its first check has passed
        if name in ACCOUNT_FIRST and change in ENDINGS and change != "session ended":
            with fixture_db() as other:
                other.execute("SET lock_timeout = '500ms'")
                with pytest.raises(psycopg.errors.LockNotAvailable):
                    other.execute(ENDINGS[change], (who,))
            expire("idle_expires_at", who)  # what can still change is seen
        elif change in ENDINGS:
            with fixture_db() as other:
                other.execute(ENDINGS[change], (who,))
        else:
            expire(change, who)
        first.execute("COMMIT")
        assert isinstance(second.done(), REFUSED)
    assert write.rows() == before


# ── with a passkey ──────────────────────────────────────────────────────────────

def test_with_a_passkey_another_live_session_is_no_substitute(mode):  # noqa: F811
    app = rejected_application("hold-pk")
    g, spend = approved(mode, "hold-pk-a", "application.reopen", f"application:{app}", {})
    who, session = spend[1:3]
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, absolute_expires_at)"
                     " VALUES (%s, %s, %s, now() + interval '2 hours', now() + interval '2 hours')",
                     (who, key_hash(), key_hash()))
        conn.execute("SET lock_timeout = '1s'")
        conn.execute("UPDATE public.sessions SET idle_expires_at = clock_timestamp() + interval '4 seconds' WHERE id = %s",
                     (session,))
        with db() as api, api.transaction(force_rollback=True):
            assert api.execute(CONSUME, spend).fetchone()[0] == "ok"
            with pytest.raises(psycopg.errors.LockNotAvailable):  # the spending holds the session: nobody ends it in between
                conn.execute("UPDATE public.sessions SET revoked_at = now() WHERE id = %s", (session,))
            conn.execute("SELECT pg_sleep(greatest(0, extract(epoch FROM idle_expires_at - clock_timestamp())) + 0.1) "
                         "FROM public.sessions WHERE id = %s", (session,))  # but it can expire
            with pytest.raises(REFUSED, match="who is signed in"), api.transaction():
                api.execute(REOPEN, (who, app))
    assert grant_row(g["grant_id"]) == (False, None)


@pytest.mark.parametrize("whose", ["the same administrator's", "another administrator's"])
def test_only_an_approval_spent_in_this_transaction_counts(verifier, whose):  # noqa: F811
    """An approval spent at another time says nothing about this write: not its administrator, not its session."""
    app = signup("hold-old")
    g, spend = approved(verifier, "hold-old-a", "application.reopen", f"application:{app}", {})
    who, session = spend[1:3]
    with fixture_db() as conn:  # the approval's session is over; the administrator is signed in with another one
        conn.execute("INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, absolute_expires_at)"
                     " VALUES (%s, %s, %s, now() + interval '2 hours', now() + interval '2 hours')",
                     (who, key_hash(), key_hash()))
        conn.execute("UPDATE public.sessions SET revoked_at = now() WHERE id = %s", (session,))
    writer = who if whose.startswith("the same") else acting_admin().user.id
    with undone("hyperchat_app") as conn:
        number = conn.execute("SELECT pg_current_xact_id()::text").fetchone()[0]
        with guards_off("stepup_grants") as owner:
            assert owner.execute("UPDATE public.stepup_grants SET consumed_at = now() - interval '1 second', "
                                 "consumed_txid = %s::xid8 WHERE id = %s", (number, g["grant_id"])).rowcount == 1
        conn.execute(*event(app, "note", writer))


# ── nobody goes around it ───────────────────────────────────────────────────────

@pytest.mark.parametrize("role", RUNTIME)
def test_no_runtime_role_runs_it_itself(role):
    with db(role) as conn, pytest.raises(REFUSED, match="permission denied"):
        conn.execute("SELECT public.admin_session_hold(%s)", (acting_admin().user.id,))


def test_the_verifiers_fingerprint_is_the_installed_text_and_a_weaker_one_differs():
    """tests/payments/test_verify_head_deltas_units.py shows that the verifier reports a different fingerprint."""
    pin = verify.head_expectations(verify.EXPECTED_HEADS[-1]).pins["admin_session_hold"]
    body = "SELECT prosrc FROM pg_proc WHERE oid = 'public.admin_session_hold(uuid)'::regprocedure"
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        text = conn.execute(body).fetchone()[0]
        assert hashlib.md5(text.encode()).hexdigest() == pin
        for old, new in ((" FOR SHARE", ""), ("clock_timestamp()", "now()"), ("spent.user_id <> p_actor", "false"),
                         ("AND spent.consumed_at = now()", "")):
            assert old in text
            conn.execute("CREATE OR REPLACE FUNCTION public.admin_session_hold(p_actor uuid) RETURNS boolean LANGUAGE "
                         f"plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $${text.replace(old, new)}$$")
            assert hashlib.md5(conn.execute(body).fetchone()[0].encode()).hexdigest() != pin, old
