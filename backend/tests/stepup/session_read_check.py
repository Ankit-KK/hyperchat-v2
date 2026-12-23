"""The first check of an administrator's read (owner 2026-12-23): one set of cases for every read that takes the
administrator's id. Each test file passes `read(conn, administrator) -> result` and runs every entry of CASES. The reads
write nothing and take no lock, so what counts is what is true when the read is called, not when its transaction began."""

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


def while_the_transaction_waits(why: str, read: Read) -> None:
    """The caller waits for a lock in its own transaction first; the session ends meanwhile."""
    who, got = acting_admin().user.id, []
    with fixture_db() as holder, db("hyperchat_app") as conn:
        holder.execute("SELECT pg_advisory_lock(%s)", (LOCK,))

        def go() -> None:
            try:
                with conn.transaction():
                    conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
                    got.append(read(conn, who))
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
    assert got == ["not_authorized"]


def another_isolation_level(level: psycopg.IsolationLevel, read: Read) -> None:
    who = acting_admin().user.id
    with db("hyperchat_app") as conn:
        conn.isolation_level = level
        with pytest.raises(psycopg.errors.InvalidTransactionState), conn.transaction():
            read(conn, who)


CASES = {
    **{f"{why} while the transaction is open": partial(while_the_transaction_is_open, why) for why in ENDED},
    **{f"{why} while the transaction waits": partial(while_the_transaction_waits, why) for why in ENDED},
    "repeatable read": partial(another_isolation_level, psycopg.IsolationLevel.REPEATABLE_READ),
    "serializable": partial(another_isolation_level, psycopg.IsolationLevel.SERIALIZABLE),
}
