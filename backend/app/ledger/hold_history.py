"""What a caller does when the history of the evidence hold was not recorded (migration 0145): the database undid the whole
transaction with SQLSTATE NOT_RECORDED, and the owner is alerted from a new one. The caller fails as it would without this,
whether or not the alert could be written; an alert that could not is logged."""

import logging
import time

import psycopg

log = logging.getLogger("hyperchat.ledger.hold_history")
NOT_RECORDED = "HH145"
ALERT = "SELECT public.ledger_fx_hold_alert()"  # no arguments: a fixed alert, at most one an hour


def _not_written(exc: Exception) -> None:
    log.error("hold history alert not written", extra={"reason": getattr(exc, "sqlstate", None) or type(exc).__name__})


def alert(conninfo: str) -> None:
    """For a process whose own connection is closed."""
    for wait in (0, 1, 3):  # its role may have one connection, and the server may still be closing the last one
        time.sleep(wait)
        try:
            with psycopg.connect(conninfo, autocommit=True) as conn:
                conn.execute(ALERT)
            return
        except psycopg.Error as exc:
            failed = exc
    _not_written(failed)


async def alert_from(db) -> None:
    """For a request: `db` is the application's pool, which gives a connection outside the failed transaction."""
    try:
        async with db.connection() as conn, conn.transaction():
            await conn.execute(ALERT)
    except Exception as exc:  # noqa: BLE001 - the request already fails with its own error
        _not_written(exc)
