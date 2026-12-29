"""The administrator's session, checked again right before the write (owner 2026-12-23): one set of cases for every
function that writes on a passkey approval and re-checks it this way. Each test file builds an `Op` for its function and
runs every entry of CASES. Two real connections; a wait is seen in pg_blocking_pids, never assumed from a sleep."""

import secrets
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

import psycopg
import pytest

from tests.integration import db, fixture_db
from tests.stepup.test_stepup_db import admin, admin_session


@dataclass
class Op:
    """One approved operation, not carried out yet."""
    grant: str  # the approval's id, unspent
    call: Callable[[psycopg.Connection], str]  # the function itself, called directly; returns its result
    written: Callable[[], int]  # how many rows of the tables it writes exist now (0 before)
    done: str  # its result on success
    again: str  # its result when it is called again after a success
    disabled: str = "not_authorized"  # its result when the administrator lost the role after the approval was consumed
    lock: str | None = None  # a lock it takes itself before the check, as an SQL call

    def __post_init__(self) -> None:
        with fixture_db() as conn:
            self.user, self.session, self.action, self.target, self.digest = conn.execute(
                "SELECT user_id::text, session_id::text, action, target, params_hash FROM public.stepup_grants "
                "WHERE id = %s", (self.grant,)).fetchone()

    def consume(self, conn: psycopg.Connection, **other) -> str:
        """What the route does first, in the same transaction."""
        who = {"user": self.user, "session": self.session, **other}
        return conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)",
                            (self.grant, who["user"], who["session"], self.action, self.target, self.digest)).fetchone()[0]

    def spent(self) -> bool | None:
        with fixture_db() as conn:
            row = conn.execute("SELECT consumed_at IS NOT NULL FROM public.stepup_grants WHERE id = %s",
                               (self.grant,)).fetchone()
        return row and row[0]

    def nothing_happened(self) -> None:
        assert (self.written(), self.spent()) == (0, False)


# clock_timestamp(): already over for the check, although a transaction that is open now began before it
ENDED = {"revoked": "revoked_at = clock_timestamp()", "idle": "idle_expires_at = clock_timestamp()",
         "absolute": "absolute_expires_at = clock_timestamp()"}
EXPIRING = ("idle_expires_at", "absolute_expires_at")
PATIENCE = "SET lock_timeout = '25s'"  # a failure, not a hang
LOST = {"disabled": "is_active = false", "role": "role = 'user'"}


def _end(conn: psycopg.Connection, session: str, ended: str) -> None:
    assert conn.execute(f"UPDATE public.sessions SET {ended} WHERE id = %s", (session,)).rowcount == 1


def _end_elsewhere(session: str, ended: str) -> None:
    with fixture_db() as conn:
        conn.execute(PATIENCE)
        _end(conn, session, ended)


def _ending(conn: psycopg.Connection, session: str, ended: str) -> tuple[threading.Thread, list]:
    """The end of the session on a connection of its own, which has to wait; the list gets the number of rows."""
    conn.execute(PATIENCE)
    return _in_thread(lambda: conn.execute(f"UPDATE public.sessions SET {ended} WHERE id = %s", (session,)).rowcount)


def _is_over(session: str) -> bool:
    with fixture_db() as conn:
        return conn.execute("SELECT revoked_at IS NOT NULL OR least(idle_expires_at, absolute_expires_at) <= clock_timestamp() "
                            "FROM public.sessions WHERE id = %s", (session,)).fetchone()[0]


def _expires_soon(session: str, column: str) -> None:
    """Time is the one end that no lock holds back."""
    _end_elsewhere(session, f"{column} = clock_timestamp() + interval '3 seconds'")


def _until_over(session: str) -> None:
    deadline = time.monotonic() + 20
    while not _is_over(session):
        assert time.monotonic() < deadline, "the session never expired"
        time.sleep(0.05)


def _wait_until_blocked(waiting: psycopg.Connection, by: psycopg.Connection) -> None:
    deadline = time.monotonic() + 20
    with fixture_db() as conn:
        while not conn.execute("SELECT %s = ANY (pg_blocking_pids(%s))",
                               (by.info.backend_pid, waiting.info.backend_pid)).fetchone()[0]:
            assert time.monotonic() < deadline, "never waited for the other connection"
            time.sleep(0.02)


def _in_thread(fn: Callable) -> tuple[threading.Thread, list]:
    got: list = []

    def go() -> None:
        try:
            got.append(fn())
        except psycopg.Error as e:
            got.append(type(e))
    thread = threading.Thread(target=go, daemon=True)
    thread.start()
    return thread, got


def ended_before_consumption(ended: str, op: Op) -> None:
    _end_elsewhere(op.session, ended)
    with db() as conn, conn.transaction():  # committed: the refusals themselves leave nothing
        assert op.consume(conn) == "session_invalid"
        assert op.call(conn) == "step_up_required"
    op.nothing_happened()


def ended_after_consumption(ended: str, commit: bool, op: Op) -> None:
    """The function's own check. In one transaction: from another connection the end would wait (the next case)."""
    with fixture_db() as conn, conn.transaction():
        assert op.consume(conn) == "ok"
        _end(conn, op.session, ended)
        assert op.call(conn) == "not_authorized"
        if not commit:
            raise psycopg.Rollback  # as every caller does
    if commit:  # a caller that commits anyway: nothing is written, and the approval stays spent
        assert (op.written(), op.spent()) == (0, True)
    else:
        op.nothing_happened()


def an_end_after_the_consumption_waits(ended: str, op: Op) -> None:
    """The consumption holds the session: the operation is the earlier of the two, and the end follows it."""
    with fixture_db() as other, db() as conn:
        conn.execute(PATIENCE)
        with conn.transaction():
            assert op.consume(conn) == "ok"
            ending, got = _ending(other, op.session, ended)
            _wait_until_blocked(other, conn)
            assert op.call(conn) == op.done
            _wait_until_blocked(other, conn)
            assert got == [] and not _is_over(op.session)
        ending.join(30)
    assert got == [1] and _is_over(op.session) and op.written() and op.spent()


def expired_after_consumption(column: str, op: Op) -> None:
    _expires_soon(op.session, column)
    with db() as conn, conn.transaction():
        assert op.consume(conn) == "ok"
        _until_over(op.session)
        assert op.call(conn) == "not_authorized"
        raise psycopg.Rollback
    op.nothing_happened()


def end_comes_first(ended: str, commit: bool, op: Op) -> None:
    """The session is being ended when the approval is to be consumed: that waits, and then reads the outcome."""
    with fixture_db() as other, db() as conn:
        conn.execute(PATIENCE)
        with conn.transaction():
            with other.transaction():
                _end(other, op.session, ended)
                use, got = _in_thread(lambda: (op.consume(conn), op.call(conn)))
                _wait_until_blocked(conn, other)
                if not commit:
                    raise psycopg.Rollback
            use.join(30)
    assert got == [("session_invalid", "step_up_required") if commit else ("ok", op.done)]
    if commit:
        op.nothing_happened()
    else:
        assert op.written() and op.spent()


def operation_comes_first(change: str, op: Op) -> None:
    """The change waits for the operation, which is therefore the earlier of the two, and then goes through."""
    with fixture_db() as other, db() as conn:
        other.execute(PATIENCE)
        with conn.transaction():
            assert op.consume(conn) == "ok"
            assert op.call(conn) == op.done
            ending, got = _in_thread(lambda: other.execute(change, (op.session if "sessions" in change else op.user,)).rowcount)
            _wait_until_blocked(other, conn)
        ending.join(30)
    assert got == [1] and op.written() and op.spent()


def ends_while_the_function_waits_for_its_own_lock(op: Op) -> None:
    """During that wait nobody can end the session, but it can expire: the check comes after the function's other locks."""
    _expires_soon(op.session, "idle_expires_at")
    with fixture_db() as holder, fixture_db() as other, db() as conn:
        conn.execute(PATIENCE)
        with conn.transaction():
            with holder.transaction():
                holder.execute(f"SELECT {op.lock}")
                assert op.consume(conn) == "ok"
                call, got = _in_thread(lambda: op.call(conn))
                _wait_until_blocked(conn, holder)
                assert not _is_over(op.session)  # it ends during the wait, not before it
                ending, ended = _ending(other, op.session, ENDED["revoked"])
                _wait_until_blocked(other, conn)
                _until_over(op.session)
            call.join(30)
            assert (got, ended) == (["not_authorized"], [])
            raise psycopg.Rollback
        ending.join(30)
    assert ended == [1]
    op.nothing_happened()


def lost_the_role_after_consumption(change: str, op: Op) -> None:
    """In one transaction: from another connection the change would wait, because the consumption locks the user row."""
    with fixture_db() as conn, conn.transaction():
        assert op.consume(conn) == "ok"
        conn.execute(f"UPDATE public.users SET {change} WHERE id = %s", (op.user,))
        assert op.call(conn) == op.disabled
        raise psycopg.Rollback
    op.nothing_happened()


def another_identity_or_session(op: Op) -> None:
    user, session = admin("recheck-other-" + secrets.token_hex(4))
    for wrong in ({"user": user}, {"session": session}, {"user": user, "session": session},
                  {"session": admin_session(op.user)},  # a second live session of the same administrator
                  {"user": str(uuid.uuid4())}, {"user": None}, {"session": None}):
        with db() as conn, conn.transaction():
            assert op.consume(conn, **wrong) == "mismatch", wrong
            assert op.call(conn) == "step_up_required", wrong
    op.nothing_happened()


def another_live_session_is_no_substitute(op: Op) -> None:
    admin_session(op.user)
    ended_after_consumption(ENDED["revoked"], False, op)


def used_once_only(op: Op) -> None:
    with db() as conn:
        with conn.transaction():
            assert op.consume(conn) == "ok"
            assert op.call(conn) == op.done
            assert op.call(conn) == op.again  # in the same transaction
        stored = op.written()
        with conn.transaction():
            assert op.consume(conn) == "consumed"
            assert op.call(conn) == op.again
    assert stored and op.written() == stored and op.spent()


def consumed_in_an_earlier_transaction(op: Op) -> None:
    with db() as conn:
        assert op.consume(conn) == "ok"  # committed alone
        with conn.transaction():
            assert op.consume(conn) == "consumed"
            assert op.call(conn) == "step_up_required"
    assert op.written() == 0


def another_isolation_level(level: psycopg.IsolationLevel, op: Op) -> None:
    with db() as conn:
        conn.isolation_level = level
        for refuses in (op.consume, op.call):  # each by itself: the consumption would hide the function's own refusal
            with pytest.raises(psycopg.errors.InvalidTransactionState), conn.transaction():
                refuses(conn)
    op.nothing_happened()


def deleted_before_consumption(op: Op) -> None:
    with fixture_db() as conn:  # the approval goes with its session
        conn.execute("DELETE FROM public.sessions WHERE id = %s", (op.session,))
    with db() as conn, conn.transaction():
        assert op.consume(conn) == "not_found"
        assert op.call(conn) == "step_up_required"
    assert op.written() == 0


def no_session_row_to_lock(op: Op) -> None:
    """The foreign keys make this impossible today; without them (this transaction only) it is still a refusal."""
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.stepup_grants DROP CONSTRAINT stepup_grants_session_id_fkey, "
                     "DROP CONSTRAINT stepup_grants_challenge_id_fkey")
        assert op.consume(conn) == "ok"
        conn.execute("DELETE FROM public.sessions WHERE id = %s", (op.session,))
        assert op.call(conn) == "not_authorized"
        raise psycopg.Rollback
    op.nothing_happened()


def deleted_at_the_same_time(op: Op) -> None:
    """The consumption holds the session, so its deletion waits; afterwards the approval goes with it, the record stays.
    If both start in the same instant, PostgreSQL can still stop one of the two; that is safe: its whole transaction is
    undone."""
    with fixture_db() as other, db() as conn:
        other.execute(PATIENCE)
        conn.execute(PATIENCE)
        with conn.transaction():
            assert op.consume(conn) == "ok"
            deletion, got = _in_thread(
                lambda: other.execute("DELETE FROM public.sessions WHERE id = %s", (op.session,)).rowcount)
            _wait_until_blocked(other, conn)
            assert op.call(conn) == op.done
        deletion.join(30)
    assert got == [1] and op.written() and op.spent() is None


OWN_LOCK = "ends while the function waits for its own lock"
CASES: dict[str, Callable[[Op], None]] = {
    **{f"{name} before consumption": partial(ended_before_consumption, sql) for name, sql in ENDED.items()},
    **{f"{name} after consumption, {'committed' if commit else 'rolled back'}": partial(ended_after_consumption, sql, commit)
       for name, sql in ENDED.items() for commit in (False, True)},
    **{f"{name} after consumption waits": partial(an_end_after_the_consumption_waits, sql) for name, sql in ENDED.items()},
    **{f"{column} passes after consumption": partial(expired_after_consumption, column) for column in EXPIRING},
    **{f"{name} first, the consumption waits": partial(end_comes_first, sql, True) for name, sql in ENDED.items()},
    "a revocation that is rolled back": partial(end_comes_first, ENDED["revoked"], False),
    "the operation first, a revocation waits": partial(
        operation_comes_first, "UPDATE public.sessions SET revoked_at = now() WHERE id = %s"),
    "the operation first, disabling the administrator waits": partial(
        operation_comes_first, "UPDATE public.users SET is_active = false WHERE id = %s"),
    OWN_LOCK: ends_while_the_function_waits_for_its_own_lock,
    **{f"administrator {name} after consumption": partial(lost_the_role_after_consumption, sql) for name, sql in LOST.items()},
    "another identity or session": another_identity_or_session,
    "another live session is no substitute": another_live_session_is_no_substitute,
    "used once only": used_once_only,
    "consumed in an earlier transaction": consumed_in_an_earlier_transaction,
    "repeatable read": partial(another_isolation_level, psycopg.IsolationLevel.REPEATABLE_READ),
    "serializable": partial(another_isolation_level, psycopg.IsolationLevel.SERIALIZABLE),
    "session deleted before consumption": deleted_before_consumption,
    "no session row to lock": no_session_row_to_lock,
    "session deleted at the same time": deleted_at_the_same_time,
}
