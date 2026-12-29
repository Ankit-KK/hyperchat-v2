"""Hourly, in the worker: the database writes down which clearances of agency transfers have ended (for the audit). A clearance
ends by the clock or by a change itself, never by this row: a late or missing run opens nothing."""

import asyncio
import logging

log = logging.getLogger("hyperchat.agency.clearance_ends")


async def ends_watch(connection_factory, stop: asyncio.Event, every_seconds: float = 3600) -> None:
    while not stop.is_set():
        try:
            async with connection_factory() as conn, conn.cursor() as cur:
                await cur.execute("SELECT public.agency_clearance_ends_note()")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - e.g. the database is down: again next hour, nothing is lost
            log.warning("agency clearance ends not noted", extra={"error": type(exc).__name__})
        try:
            await asyncio.wait_for(stop.wait(), timeout=every_seconds)
        except TimeoutError:
            pass
