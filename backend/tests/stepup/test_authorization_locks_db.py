"""0139 (`9029` until its turn) on PostgreSQL: an approval, its passkey and its session stay valid until the protected
action is finished. Expiry by the real clock, both orders of every withdrawal against stepup_consume and against the record
of an action without an approval, no substitute session or passkey, and administrators who change each other.

"Waits" is always seen in pg_blocking_pids, never assumed from a pause."""

import asyncio
import threading
import time
import uuid
from contextlib import contextmanager
from types import SimpleNamespace as NS

import psycopg
import pytest

from app.auth.tokens import sha256_hex
from app.stepup import canonical
from app.stepup.grants import Grant, StepUpRefused
from tests.admin.test_account_history_db import repositories
from tests.integration import DOMAIN, acting_admin, db, fixture_db, make_user, requires_db
from tests.security.test_request_limits_db import accept
from tests.stepup.test_stepup_db import (  # noqa: F401 (verifier: the fixture)
    ACTIVATE,
    CONSUME,
    REFUSED,
    RP,
    admin_session,
    approve,
    enrolled,
    grant,
    guards_off,
    refusal,
    register,
    run,
    verifier,
)

pytestmark = [requires_db, pytest.mark.usefixtures("env")]
STRICTER = (psycopg.IsolationLevel.REPEATABLE_READ, psycopg.IsolationLevel.SERIALIZABLE)
RECORD = "SELECT public.admin_account_record('sessions_ended', %s, %s, %s, NULL, NULL, NULL, NULL, NULL, NULL, 1)"


class Approved:
    """An administrator with one unspent approval, and with a second live session and a second active passkey, which must
    never stand in for the approval's own."""

    def __init__(self, v, name: str) -> None:
        self.email = name + DOMAIN
        self.uid, self.sid, self.auth = enrolled(v, name)
        with fixture_db() as conn:
            self.passkey, self.fingerprint = conn.execute(
                "SELECT id::text, fingerprint FROM public.webauthn_credentials WHERE user_id = %s", (self.uid,)).fetchone()
        self.grant = grant(v, self.uid, self.sid, self.auth)
        assert approve(self.email, register(v, self.uid, self.sid)[1]) == "ok"
        admin_session(self.uid)

    def spend(self, conn) -> str:
        g = self.grant
        return conn.execute(CONSUME, (g["grant_id"], self.uid, self.sid, g["action"], g["target"],
                                      g["params_hash"])).fetchone()[0]

    def unspent(self) -> bool:
        with fixture_db() as conn:
            return conn.execute("SELECT consumed_at IS NULL AND claimed_at IS NULL FROM public.stepup_grants WHERE id = %s",
                                (self.grant["grant_id"],)).fetchone()[0]


@pytest.fixture
def boss(verifier):  # noqa: F811
    return Approved(verifier, "al-boss")


def withdraw(conn, how: str, who) -> None:
    """The real statements that end what an approval rests on; `who` has uid, sid, email and fingerprint."""
    sql, args = {
        "sign out": ("UPDATE public.sessions SET revoked_at = now() WHERE id = %s", (who.sid,)),
        "switch off": ("UPDATE public.users SET is_active = false WHERE id = %s", (who.uid,)),
        "remove the role": ("UPDATE public.users SET role = 'streamer' WHERE id = %s", (who.uid,)),
        "withdraw the passkey": ("SELECT public.stepup_revoke_credential(%s, %s, 'test-operator', 'lost')",
                                 (who.email, who.fingerprint)),
        "recover": ("SELECT public.stepup_recover_admin(%s, 'test-operator', 'lost')", (who.email,)),
    }[how]
    conn.execute(sql, args)


WITHDRAWALS = {"sign out": "session_invalid", "switch off": "not_admin", "remove the role": "not_admin",
               "withdraw the passkey": "credential_revoked", "recover": "credential_revoked"}


def until_waiting(holder, n: int = 1) -> None:
    """Until n connections wait, directly or behind one another, for the transaction `holder` has open."""
    deadline = time.monotonic() + 15
    with fixture_db() as conn:
        while time.monotonic() < deadline:
            waiting = dict(conn.execute("SELECT pid, pg_blocking_pids(pid) FROM pg_stat_activity WHERE datname = "
                                        "current_database() AND cardinality(pg_blocking_pids(pid)) > 0").fetchall())
            behind = {holder.info.backend_pid}
            for _ in waiting:
                behind |= {pid for pid, blockers in waiting.items() if behind & set(blockers)}
            if len(behind) > n:
                return
            time.sleep(0.02)
    raise AssertionError("it never waited")


class Later:
    """`work` on a thread; result() returns or raises what it did."""

    def __init__(self, work) -> None:
        self.got, self.error = None, None

        def go():
            try:
                self.got = work()
            except Exception as exc:  # noqa: BLE001 (raised again by result)
                self.error = exc
        self.thread = threading.Thread(target=go, daemon=True)
        self.thread.start()

    def result(self):
        self.thread.join(30)
        assert not self.thread.is_alive()
        if self.error is not None:
            raise self.error
        return self.got


@contextmanager
def open_transaction(conn):
    """Left open for the caller to end; rolled back otherwise."""
    conn.execute("BEGIN")
    try:
        yield conn
    finally:
        if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
            conn.execute("ROLLBACK")


# ── expiry by the real clock ────────────────────────────────────────────────────────────────────────────────────────

EXPIRING = {"approval": ("stepup_grants", "expires_at", "expired"),
            "idle": ("sessions", "idle_expires_at", "session_invalid"),
            "absolute": ("sessions", "absolute_expires_at", "session_invalid")}


def expires_in(seconds: float, what: str, who: Approved) -> None:
    table, column, _ = EXPIRING[what]
    row = who.grant["grant_id"] if table == "stepup_grants" else who.sid
    with guards_off("stepup_grants") as conn:
        assert conn.execute(f"UPDATE public.{table} SET {column} = clock_timestamp() + make_interval(secs => %s) WHERE id = %s",
                            (seconds, row)).rowcount == 1


@pytest.mark.parametrize("what", EXPIRING)
def test_a_transaction_opened_in_time_does_not_outlive_the_expiry(boss, what):
    expires_in(1.5, what, boss)
    with db("hyperchat_app") as conn, conn.transaction():
        conn.execute("SELECT now()")
        time.sleep(1.7)
        assert boss.spend(conn) == EXPIRING[what][2]
    assert boss.unspent()


@pytest.mark.parametrize("what", EXPIRING)
def test_the_boundary_is_the_expiry_itself(boss, what):
    expires_in(0, what, boss)  # at expires_at it is over
    with db("hyperchat_app") as conn:
        assert boss.spend(conn) == EXPIRING[what][2]
        assert boss.unspent()
        expires_in(5, what, boss)  # just before it is not
        assert boss.spend(conn) == "ok"


@pytest.mark.parametrize("what", EXPIRING)
@pytest.mark.parametrize("held", ["users", "webauthn_credentials", "sessions"])
def test_an_expiry_while_the_consumption_waits_for_a_lock_counts(boss, what, held):
    row = {"users": boss.uid, "webauthn_credentials": boss.passkey, "sessions": boss.sid}[held]
    expires_in(3, what, boss)
    with fixture_db() as holder, db("hyperchat_app") as conn:
        with open_transaction(holder):
            holder.execute(f"SELECT 1 FROM public.{held} WHERE id = %s FOR UPDATE", (row,))
            late = Later(lambda: boss.spend(conn))
            until_waiting(holder)
            time.sleep(3.1)
        assert late.result() == EXPIRING[what][2]
    assert boss.unspent()


# ── both orders of every withdrawal ─────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("how", WITHDRAWALS)
@pytest.mark.parametrize("end", ["COMMIT", "ROLLBACK"])
def test_a_withdrawal_that_came_first_decides(boss, how, end):
    with fixture_db() as first, db("hyperchat_app") as conn:
        with open_transaction(first):
            withdraw(first, how, boss)
            late = Later(lambda: boss.spend(conn))
            until_waiting(first)
            first.execute(end)
        assert late.result() == (WITHDRAWALS[how] if end == "COMMIT" else "ok")
    assert boss.unspent() == (end == "COMMIT")


@pytest.mark.parametrize("how", WITHDRAWALS)
def test_a_withdrawal_that_comes_second_waits_for_the_whole_action(boss, how):
    with db("hyperchat_app") as conn, fixture_db() as second:
        with open_transaction(conn):
            assert boss.spend(conn) == "ok"
            late = Later(lambda: withdraw(second, how, boss))
            until_waiting(conn)
            conn.execute("SELECT pg_sleep(0.2)")  # the action goes on; the approval's rows are still held
            until_waiting(conn)
            conn.execute("COMMIT")
        late.result()
    assert not boss.unspent()


def test_a_spent_approval_is_never_spent_again_and_a_rolled_back_one_is_still_whole(boss):
    with db("hyperchat_app") as conn, db("hyperchat_auth") as other:
        with open_transaction(conn):
            assert boss.spend(conn) == "ok"
            conn.execute("ROLLBACK")
        assert boss.unspent() and boss.spend(conn) == "ok"
        assert boss.spend(conn) == boss.spend(other) == "consumed"


@pytest.mark.parametrize("level", STRICTER)
def test_a_stricter_isolation_level_is_refused(boss, level):
    by = acting_admin()
    with db("hyperchat_app") as conn:
        conn.isolation_level = level
        with pytest.raises(psycopg.errors.InvalidTransactionState, match="READ COMMITTED"), conn.transaction():
            boss.spend(conn)
        with pytest.raises(psycopg.errors.InvalidTransactionState, match="READ COMMITTED"), conn.transaction():
            conn.execute(RECORD, (by.user.id, by.session.id, by.user.id))
    assert boss.unspent()


# ── the record of an action without an approval ─────────────────────────────────────────────────────────────────────

class Signed:
    """An administrator known by a session only."""
    email = fingerprint = None

    def __init__(self) -> None:
        by = acting_admin()
        self.uid, self.sid, self.subject = by.user.id, by.session.id, make_user(f"al-{uuid.uuid4().hex[:8]}" + DOMAIN)
        admin_session(self.uid)  # no substitute either

    def record(self, conn) -> None:
        conn.execute(RECORD, (self.uid, self.sid, self.subject))

    def recorded(self) -> int:
        with fixture_db() as conn:
            return conn.execute("SELECT count(*) FROM public.admin_account_events WHERE subject_id = %s",
                                (self.subject,)).fetchone()[0]


@pytest.mark.parametrize("column", ["idle_expires_at", "absolute_expires_at"])
def test_the_record_refuses_a_session_that_expired_during_the_transaction(column):
    who = Signed()
    with db("hyperchat_app") as conn, pytest.raises(REFUSED, match="live session"), conn.transaction():
        conn.execute("SELECT now()")
        with fixture_db() as other:
            other.execute(f"UPDATE public.sessions SET {column} = clock_timestamp() WHERE id = %s", (who.sid,))
        who.record(conn)
    assert who.recorded() == 0


@pytest.mark.parametrize("how", ["sign out", "switch off", "remove the role"])
def test_the_record_and_a_withdrawal_in_both_orders(how):
    who = Signed()
    with fixture_db() as first, db("hyperchat_app") as conn:
        with open_transaction(first):
            withdraw(first, how, who)
            late = Later(lambda: who.record(conn))
            until_waiting(first)
            first.execute("COMMIT")
        with pytest.raises(REFUSED, match="live session"):
            late.result()
    assert who.recorded() == 0

    who = Signed()
    with db("hyperchat_app") as conn, fixture_db() as second:
        with open_transaction(conn):
            who.record(conn)
            late = Later(lambda: withdraw(second, how, who))
            until_waiting(conn)
            conn.execute("COMMIT")
        late.result()
    assert who.recorded() == 1


# ── two administrators who change each other ────────────────────────────────────────────────────────────────────────

def crossing(a: str, b: str, *works) -> list:
    """Both start while the two account rows are held, so neither is ahead; then they are let go together."""
    with fixture_db() as holder:
        holder.execute("BEGIN")
        holder.execute("SELECT 1 FROM public.users WHERE id = ANY(%s::uuid[]) ORDER BY id FOR UPDATE", ([a, b],))
        started = [Later(work) for work in works]
        until_waiting(holder, len(works))
        holder.execute("COMMIT")
    out = []
    for one in started:
        try:
            out.append(one.result())
        except Exception as exc:  # noqa: BLE001
            out.append(exc)
    return out


def test_two_administrators_who_end_each_others_sessions_queue():
    repo, a, b = repositories()[0], acting_admin(), acting_admin()
    got = crossing(a.user.id, b.user.id, lambda: asyncio.run(repo.revoke_sessions(a, b.user.id)),
                   lambda: asyncio.run(repo.revoke_sessions(b, a.user.id)))
    assert sorted(type(g) is int for g in got) == [False, True], got
    (refused,) = [g for g in got if isinstance(g, Exception)]
    assert isinstance(refused, psycopg.errors.InsufficientPrivilege), got  # their own session had ended: no deadlock
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.sessions WHERE id = ANY(%s::uuid[]) AND revoked_at IS NULL",
                            ([a.session.id, b.session.id],)).fetchone()[0] == 1


def bound(v, who: tuple, action: str, target: str, params: dict) -> Grant:
    uid, sid, auth = who
    g = grant(v, uid, sid, auth, {"action": action, "target": target, "params": params})
    return Grant(g["grant_id"], uid, sid, g["action"], g["target"], g["params_hash"])


@pytest.mark.parametrize("what", ["switch off", "change the address"])
def test_two_administrators_who_change_each_other_with_approvals_queue(verifier, what):  # noqa: F811
    repo = repositories()[0]
    people = [enrolled(verifier, "al-mutual-a"), enrolled(verifier, "al-mutual-b")]

    def change(who, other, n):
        by, target = NS(user=NS(id=who[0]), session=NS(id=who[1])), f"user:{other[0]}"
        if what == "switch off":
            g = bound(verifier, who, "admin.user.change", target, {"is_active": False, "role": "admin", "streamer_id": None})
            return lambda: asyncio.run(repo.update_user(by, other[0], {"is_active": False}, g))[1]
        email = f"al-moved-{n}" + DOMAIN
        g = bound(verifier, who, "admin.user.email", target, {"email": email})
        return lambda: asyncio.run(repo.change_email(by, other[0], email, g))[0]
    got = crossing(people[0][0], people[1][0], change(people[0], people[1], 1), change(people[1], people[0], 2))
    refused = [g for g in got if isinstance(g, Exception)]
    assert len(refused) == 1 and isinstance(refused[0], StepUpRefused), got
    with fixture_db() as conn:  # one change happened, whole; the refused one left its approval and everything else alone
        assert conn.execute("SELECT count(*) FROM public.stepup_grants WHERE user_id = ANY(%s::uuid[]) AND consumed_at IS "
                            "NOT NULL", ([p[0] for p in people],)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM public.users WHERE id = ANY(%s::uuid[]) AND is_active AND email LIKE "
                            "'al-mutual-%%'", ([p[0] for p in people],)).fetchone()[0] == 1


# ── what only the time changes for ──────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("table, column", [("sessions", "idle_expires_at"), ("sessions", "absolute_expires_at"),
                                           ("session_assurance", "expires_at")])
def test_a_confirmed_session_counts_as_confirmed_only_until_its_expiry(boss, verifier, table, column):  # noqa: F811
    options = run(verifier.assertion_options(boss.uid, boss.sid, "session.aal2", "session", {}))
    run(verifier.assertion_verify(boss.uid, boss.sid, options["challenge_id"], boss.auth.assert_(options["public_key"])))
    aal = "SELECT public.stepup_session_aal(%s)"
    with db("hyperchat_app") as conn, conn.transaction():
        assert conn.execute(aal, (boss.sid,)).fetchone()[0] == 2
        with guards_off("session_assurance") as other:
            other.execute(f"UPDATE public.{table} SET {column} = clock_timestamp() WHERE "
                          f"{'id' if table == 'sessions' else 'session_id'} = %s", (boss.sid,))
        assert conn.execute(aal, (boss.sid,)).fetchone()[0] == 1


@pytest.mark.parametrize("column", ["idle_expires_at", "absolute_expires_at"])
def test_an_expired_session_gets_no_challenge_and_is_not_extended_in_an_older_transaction(boss, column):
    built = canonical.build(rp_id=RP, admin_id=boss.uid, session_id=boss.sid, **ACTIVATE)
    with db("hyperchat_stepup") as conn, db("hyperchat_app") as api, conn.transaction(), api.transaction():
        conn.execute("SELECT now()"), api.execute("SELECT now()")
        with fixture_db() as other:
            other.execute(f"UPDATE public.sessions SET {column} = clock_timestamp() WHERE id = %s", (boss.sid,))
        with pytest.raises(REFUSED, match="live session"), conn.transaction():
            conn.execute("INSERT INTO public.stepup_challenges (user_id, session_id, purpose, action, target, params_hash, "
                         "canonical, challenge, expires_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, to_timestamp(%s))",
                         (boss.uid, boss.sid, built.purpose, built.action, built.target, built.params_hash, built.canonical,
                          built.challenge, built.expires_at))
        with pytest.raises(REFUSED), api.transaction():
            api.execute("UPDATE public.sessions SET idle_expires_at = LEAST(absolute_expires_at, now() + interval '1 hour') "
                        "- interval '1 second' WHERE id = %s", (boss.sid,))


def test_a_session_that_expires_while_its_refresh_waits_is_signed_out_not_an_error():
    uid, digest = make_user("al-touch" + DOMAIN), sha256_hex(uuid.uuid4().hex)
    with fixture_db() as conn:
        sid = conn.execute(
            "INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, last_seen_at, idle_expires_at, "
            "absolute_expires_at) VALUES (%s, %s, repeat('a', 64), now() - interval '1 hour', clock_timestamp() + "
            "interval '3 seconds', now() + interval '1 day') RETURNING id", (uid, digest)).fetchone()[0]
    with fixture_db() as holder:
        with open_transaction(holder):
            holder.execute("SELECT 1 FROM public.sessions WHERE id = %s FOR SHARE", (sid,))  # as an action holds it
            late = Later(lambda: accept("creator", digest, touch=60))
            until_waiting(holder)
            time.sleep(3.1)
        assert late.result() is False


# ── the verifier's own checks (app.stepup.verifier) ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("held, code", [("challenge", (409, "challenge_expired")), ("session", (403, "session_invalid"))])
def test_the_verifier_counts_an_expiry_while_it_waits(boss, verifier, held, code):  # noqa: F811
    options = run(verifier.assertion_options(boss.uid, boss.sid, **ACTIVATE))
    answer = boss.auth.assert_(options["public_key"])
    if held == "challenge":
        with guards_off("stepup_challenges") as conn:
            conn.execute("UPDATE public.stepup_challenges SET expires_at = clock_timestamp() + interval '3 seconds' "
                         "WHERE id = %s", (options["challenge_id"],))
        lock = "SELECT 1 FROM public.stepup_challenges WHERE id = %s FOR UPDATE", (options["challenge_id"],)
    else:
        expires_in(3, "idle", boss)
        lock = "SELECT 1 FROM public.users WHERE id = %s FOR UPDATE", (boss.uid,)
    with fixture_db() as holder:
        with open_transaction(holder):
            holder.execute(*lock)
            late = Later(lambda: refusal(verifier.assertion_verify(boss.uid, boss.sid, options["challenge_id"], answer)))
            until_waiting(holder)
            time.sleep(3.1)
        assert late.result() == code


def test_a_session_ended_while_the_verifier_waits_for_the_account_is_not_used(boss, verifier):  # noqa: F811
    with fixture_db() as first:
        with open_transaction(first):
            first.execute("SELECT 1 FROM public.users WHERE id = %s FOR UPDATE", (boss.uid,))
            withdraw(first, "sign out", boss)
            late = Later(lambda: refusal(verifier.assertion_options(boss.uid, boss.sid, **ACTIVATE)))
            until_waiting(first)
            first.execute("COMMIT")
        assert late.result() == (403, "session_invalid")
