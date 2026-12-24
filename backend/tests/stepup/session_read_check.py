"""The first check of an administrator's read (owner 2026-12-23): one set of cases for every read that takes the
administrator's id. Each test file passes `read(conn, administrator) -> result` and runs every entry of CASES. The reads
write nothing and take no lock, so what counts is what is true when the read is computed, not when its transaction, its
statement or its cursor began."""

import threading
import time
from collections.abc import Callable
from functools import partial

import psycopg
import pytest

from tests.integration import acting_admin, db, fixture_db

Read = Callable[[psycopg.Connection, str], str]
# clock_timestamp(): already over for the read, although a transaction that is open now began before it
ENDED = {
    "idle expired": "UPDATE public.sessions SET idle_expires_at = clock_timestamp() WHERE user_id = %s",
    "absolutely expired": "UPDATE public.sessions SET absolute_expires_at = clock_timestamp() WHERE user_id = %s",
    "revoked": "UPDATE public.sessions SET revoked_at = clock_timestamp() WHERE user_id = %s",
    "disabled": "UPDATE public.users SET is_active = false WHERE id = %s",
    "role removed": "UPDATE public.users SET role = 'user' WHERE id = %s",
}
LOCK = 20261223


def _end(why: str, who: str) -> None:
    with fixture_db() as conn:
        assert conn.execute(ENDED[why], (who,)).rowcount == 1


def while_the_transaction_is_open(why: str, read: Read) -> None:
    who, other = acting_admin().user.id, acting_admin().user.id
    with db("hyperchat_app") as conn, conn.transaction():
        assert read(conn, who) == "ok"
        _end(why, who)
        assert read(conn, who) == "not_authorized"
        assert read(conn, other) == "ok"  # nobody else is affected, and their session never serves the first one


class _Held:
    """The connection for one read: declares its cursor, ends the session, then lets the read fetch."""

    def __init__(self, conn: psycopg.Connection, end: Callable[[], None]) -> None:
        self.conn, self.end = conn, end

    def execute(self, sql: str, args: tuple) -> psycopg.ServerCursor:
        self.cursor = self.conn.cursor(name="held")
        self.cursor.execute(sql, args)  # DECLARE: nothing is computed before the first FETCH
        self.end()
        return self.cursor


class _Long:
    """The connection for one read: its statement has begun and waits for LOCK before the read itself is computed (the
    administrator's id, always the first argument, comes from behind the lock)."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self.conn = conn

    def execute(self, sql: str, args: tuple) -> psycopg.Cursor:
        behind = f"(WITH w AS MATERIALIZED (SELECT pg_advisory_xact_lock({LOCK})) SELECT %s::uuid FROM w)"
        return self.conn.execute(sql.replace("%s", behind, 1), args)


def with_an_open_cursor(why: str, read: Read) -> list[str]:
    """What the read answers when the session ended after its cursor was declared, and what it answers next."""
    who = acting_admin().user.id
    with db("hyperchat_app") as conn, conn.transaction():
        held = _Held(conn, partial(_end, why, who))
        answer = read(held, who)
        held.cursor.close()
        return [answer, read(conn, who)]


def in_a_long_statement(why: str, read: Read) -> list[str]:
    """What the read answers when the session ended while its statement was already running, and what it answers next."""
    return _ended_while_waiting(why, lambda conn, who: [read(_Long(conn), who), read(conn, who)])


class _Prepared:
    """The connection for one read, as a prepared statement."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self.conn = conn

    def execute(self, sql: str, args: tuple) -> psycopg.Cursor:
        return self.conn.execute(sql, args, prepare=True)


def with_a_prepared_statement(why: str, read: Read) -> None:
    """Prepared once and run again with the same plan: every run checks again."""
    who = acting_admin().user.id
    with db("hyperchat_app") as conn:
        conn.execute("SET plan_cache_mode = force_generic_plan")
        prepared = _Prepared(conn)
        assert [read(prepared, who), read(prepared, who)] == ["ok", "ok"]
        _end(why, who)
        assert read(prepared, who) == "not_authorized"
        assert conn.execute("SELECT count(*), sum(generic_plans) FROM pg_prepared_statements").fetchone() == (1, 3)


class _Larger:
    """The connection for one read inside a query of two rows, behind a cursor: every read(...) takes the next row."""

    def __init__(self, conn: psycopg.Connection, per_row: bool, end: Callable[[], None] | None = None) -> None:
        self.conn, self.per_row, self.end, self.cursor = conn, per_row, end, None

    def execute(self, sql: str, args: tuple) -> psycopg.ServerCursor:
        if self.cursor is None:
            if self.per_row:  # the argument depends on the row, so PostgreSQL computes the read for each
                sql = sql.replace("%s", "(CASE WHEN g.n > 0 THEN %s::uuid END)", 1)
            self.cursor = self.conn.cursor(name="larger")
            self.cursor.execute(f"SELECT (SELECT r.answer FROM ({sql}) AS r(answer)) FROM generate_series(1, 2) AS g(n)",
                                args)
            if self.end:
                self.end()
        return self.cursor


def in_a_larger_query(why: str, read: Read, *, per_row: bool, ended_first: bool, answers: list[str]) -> None:
    """Two rows of one query, the session ending before the first or between them, and the next statement."""
    who = acting_admin().user.id
    with db("hyperchat_app") as conn, conn.transaction():
        larger = _Larger(conn, per_row, partial(_end, why, who) if ended_first else None)
        got = [read(larger, who)]
        if not ended_first:
            _end(why, who)
        got.append(read(larger, who))
        larger.cursor.close()
        assert [*got, read(conn, who)] == [*answers, "not_authorized"]


LARGER = {
    "before a larger query computes it": partial(in_a_larger_query, per_row=False, ended_first=True,
                                                 answers=["not_authorized", "not_authorized"]),
    "between two rows that each compute it": partial(in_a_larger_query, per_row=True, ended_first=False,
                                                     answers=["ok", "not_authorized"]),
    # the documented limit: computed and checked once, for the first row, and that answer is handed out again
    "between two rows that share one answer": partial(in_a_larger_query, per_row=False, ended_first=False,
                                                      answers=["ok", "ok"]),
}
STARTED_BEFORE = {"with an open cursor": with_an_open_cursor, "in a long statement": in_a_long_statement}


def _refused(how: str, why: str, read: Read) -> None:
    assert STARTED_BEFORE[how](why, read) == ["not_authorized"] * 2


def while_the_transaction_waits(why: str, read: Read) -> None:
    """The caller waits for a lock in its own transaction first; the session ends meanwhile."""
    def wait_then_read(conn: psycopg.Connection, who: str) -> list[str]:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
        return [read(conn, who)]
    assert _ended_while_waiting(why, wait_then_read) == ["not_authorized"]


def _ended_while_waiting(why: str, act: Callable[[psycopg.Connection, str], list[str]]) -> list:
    """What `act` returns when it waits for LOCK and the session ends before it gets it."""
    who, got = acting_admin().user.id, []
    with fixture_db() as holder, db("hyperchat_app") as conn:
        holder.execute("SELECT pg_advisory_lock(%s)", (LOCK,))

        def go() -> None:
            try:
                with conn.transaction():
                    got.extend(act(conn, who))
            except psycopg.Error as e:
                got.append(type(e))
        thread = threading.Thread(target=go, daemon=True)
        thread.start()
        deadline = time.monotonic() + 20
        while not holder.execute("SELECT %s = ANY (pg_blocking_pids(%s))",
                                 (holder.info.backend_pid, conn.info.backend_pid)).fetchone()[0]:
            assert time.monotonic() < deadline, "never waited for the lock"
            time.sleep(0.02)
        _end(why, who)
        holder.execute("SELECT pg_advisory_unlock(%s)", (LOCK,))
        thread.join(20)
    return got


def another_isolation_level(level: psycopg.IsolationLevel, read: Read) -> None:
    who = acting_admin().user.id
    with db("hyperchat_app") as conn:
        conn.isolation_level = level
        with pytest.raises(psycopg.errors.InvalidTransactionState), conn.transaction():
            read(conn, who)


CASES = {
    **{f"{why} while the transaction is open": partial(while_the_transaction_is_open, why) for why in ENDED},
    **{f"{why} while the transaction waits": partial(while_the_transaction_waits, why) for why in ENDED},
    **{f"{why} {how}": partial(_refused, how, why) for how in STARTED_BEFORE for why in ENDED},
    **{f"{why} with a prepared statement": partial(with_a_prepared_statement, why) for why in ENDED},
    **{f"{why} {how}": partial(check, why) for how, check in LARGER.items() for why in ENDED},
    "repeatable read": partial(another_isolation_level, psycopg.IsolationLevel.REPEATABLE_READ),
    "serializable": partial(another_isolation_level, psycopg.IsolationLevel.SERIALIZABLE),
}
