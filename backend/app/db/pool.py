"""PostgreSQL connection pools (psycopg 3, async).

The API has one pool per kind of request (gate P-12), so a full dashboard or donor page never takes the connections of
a payment or of OBS. app.security.request_limits notes the kind of each request in KIND and connection() follows it.
Every other process (worker, alert delivery) has the one general pool."""

import asyncio
import logging
from contextlib import asynccontextmanager
from contextvars import ContextVar

import psycopg
from psycopg_pool import AsyncConnectionPool

from app.core.config import Settings

log = logging.getLogger("hyperchat.db")
KIND: ContextVar[str] = ContextVar("hyperchat_db_kind", default="general")


def single_connection_factory(conninfo: str):
    """One short-lived autocommit connection per use, one at a time per factory (for rare calls on a role other than
    the pool's): a second caller waits instead of being refused at the role's connection limit."""
    turn = asyncio.Semaphore(1)

    @asynccontextmanager
    async def connect():
        async with turn, await psycopg.AsyncConnection.connect(conninfo, autocommit=True) as conn:
            yield conn
    return connect


class Database:
    def __init__(self, settings: Settings, *, split: bool = False) -> None:
        """split: the API's separate pools; otherwise one general pool of db_pool_max."""
        self._settings = settings
        self._split = split
        self._pools: dict[str, AsyncConnectionPool] = {}

    @property
    def enabled(self) -> bool:
        return self._settings.db_enabled

    async def open(self) -> None:
        if not self.enabled:
            log.warning("database disabled by configuration")
            return
        s = self._settings
        sizes = ({"general": s.db_pool_general, "payments": s.db_pool_payments, "obs": s.db_pool_obs}
                 if self._split else {"general": s.db_pool_max})
        for kind, size in sizes.items():
            if size:  # payments and obs may be 0: they then use the general pool
                await self._open(kind, s.db_conninfo(), size)
        log.info(
            "database pool opened",
            extra={"db_label": s.db_label, "db_name": s.db_name, "db_port": s.db_port},
        )

    async def _open(self, name: str, conninfo: str, size: int, **kwargs) -> AsyncConnectionPool:
        pool = self._pools[name] = AsyncConnectionPool(
            conninfo=conninfo, min_size=min(self._settings.db_pool_min, size), max_size=size, open=False,
            name=f"hyperchat-{name}", kwargs=kwargs or None)
        # wait=False: the API starts (and /health answers) even if the database is down.
        await pool.open(wait=False)
        return pool

    async def role_pool(self, name: str, role: str, size: int):
        """A connection factory on a small pool of its own as another role (autocommit, as single_connection_factory)."""
        pool = await self._open(name, self._settings.db_conninfo(role=role), size, autocommit=True)
        return lambda: pool.connection(timeout=5.0)

    def connection(self, timeout: float = 5.0):
        """Async context manager yielding a connection of the pool for this request's kind."""
        if not self._pools:
            raise RuntimeError("database is not enabled")
        return (self._pools.get(KIND.get()) or self._pools["general"]).connection(timeout=timeout)

    async def close(self) -> None:
        pools, self._pools = self._pools, {}
        for pool in pools.values():
            await pool.close()

    def stats(self) -> dict[str, dict[str, int]]:
        """Per pool since the start: size, free now, waiting now, requests that waited, their total wait, timeouts."""
        names = {"pool_max": "max", "pool_available": "free", "requests_waiting": "waiting",
                 "requests_queued": "waited", "requests_wait_ms": "wait_ms", "requests_errors": "timeouts"}
        return {kind: {out: stats.get(name, 0) for name, out in names.items()}
                for kind, stats in ((k, p.get_stats()) for k, p in self._pools.items())}

    async def ping(self, timeout: float = 2.0) -> str:
        """Return "ok", "unavailable" or "disabled". Never raises."""
        if not self.enabled or not self._pools:
            return "disabled"
        try:
            async with self.connection(timeout=timeout) as conn:
                await conn.execute("SELECT 1")
            return "ok"
        except Exception as exc:  # noqa: BLE001 - health must not fail on DB errors
            log.warning("database ping failed", extra={"error": type(exc).__name__})
            return "unavailable"
