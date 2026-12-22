"""Refuses invalid OBS tokens before they take a database connection (SR-C1-2, gate P-12; docs/obs-audio.md).

Each API process keeps the hashes of every usable OBS link in memory (never a token). A token that is not among them is
refused, after one look for links made since. However many invalid requests come, from however many addresses, they cost
at most one short query a second per process. A usable link is never refused because of what others do.

The list NEVER accepts anything: PostgreSQL checks every request that passes (app.security.pg_stores), so a revoked,
expired or restored link stops at once, whatever the list holds.

A player stops for good after a 401 and tries again after a 429 or 503. So 401 is answered only when a query that
started after the request came did not find the link; everything uncertain is a 429 or 503.

shortcut: each process has its own list and counters, as app.security.request_limits.
"""

import asyncio
import logging
import re
import time

from app.db.pool import KIND
from app.security.buckets import Buckets
from app.security.crypto import sha256_hex

log = logging.getLogger("hyperchat.obs")
# What the player and the overlay page accept, NOT what new_token makes: PostgreSQL knows only a hash, so a stricter
# rule here would refuse links it accepts. Everything in this shape is decided by the list.
TOKEN = re.compile(r"[A-Za-z0-9_-]{16,200}\Z")
MAX_KNOWN = 100_000  # links; about 12 MB (32-byte hashes in a set). A creator normally has one usable link
FAILURES_PER_SECOND, FAILURES_AT_ONCE = 0.1, 20  # wrong tokens per address (IPv6 per /64)
PER_SECOND, AT_ONCE = 10, 300  # requests with one usable link: above all its limits in PostgreSQL together (270 at
#                                once, 4.5/s), so those decide first and a normal source never meets this one
PAUSE_SECONDS, MAX_PAUSE_SECONDS = 1.0, 2.0  # between two queries: 20 times the last one's duration, within these
MAX_WAITING, WAIT_SECONDS, RETRY_SECONDS = 1000, 5.0, 5.0  # the wait is longer than the longest pause

Refusal = tuple[int, str, float | None]  # status, reason code, seconds for Retry-After
INVALID: Refusal = (401, "invalid_token", None)


class ObsGate:
    def __init__(self, store) -> None:
        self.store = store
        self.known: set[bytes] = set()
        self.complete = True  # False: more usable links than MAX_KNOWN, so a missing hash proves nothing
        self.failures = Buckets(FAILURES_PER_SECOND, FAILURES_AT_ONCE)
        self.requests = Buckets(PER_SECOND, AT_ONCE)
        self.waiting = 0
        self._not_before = 0.0
        self._wanted: asyncio.Future | None = None  # the next query, not started yet
        self._task: asyncio.Task | None = None

    async def refusal(self, token: str, address: str) -> Refusal | None:
        """None: PostgreSQL decides. Otherwise the answer; no connection was taken for this request."""
        if refusal := await self._unknown(token, address):
            return refusal
        if wait := self.requests.take(sha256_hex(token)):  # one leaked link must not hold every creator's connections
            return 429, "too_many_for_token", wait
        return None

    async def _unknown(self, token: str, address: str) -> Refusal | None:
        if not token:
            return 401, "missing_token", None
        if not TOKEN.match(token):
            return INVALID
        digest = _digest(token)
        if digest in self.known:
            return None
        if not self.complete:
            self._query()
            return None
        if self.failures.empty(address):
            self._query()  # a link just made passes on its next try
            return 429, "too_many_failures", RETRY_SECONDS
        if self.waiting >= MAX_WAITING:
            return 429, "too_many_waiting", RETRY_SECONDS
        self.waiting += 1
        try:
            answered = await asyncio.wait_for(asyncio.shield(self._query()), WAIT_SECONDS)
        except TimeoutError:
            answered = False
        finally:
            self.waiting -= 1
        if digest in self.known or not self.complete:
            return None
        if not answered:
            return 503, "tokens_unavailable", RETRY_SECONDS
        self.failures.take(address)  # only now is it one: many usable links behind an address may wait together
        return INVALID

    def refused(self, token: str) -> None:
        """PostgreSQL refused a token of the list (revoked or expired since)."""
        self.known.discard(_digest(token))

    def _query(self) -> asyncio.Future:
        """The result (did it answer?) of a query that has not started yet: it sees every link made before now."""
        if self._wanted is None:
            self._wanted = asyncio.get_running_loop().create_future()
            if self._task is None or self._task.done():
                self._task = asyncio.create_task(self._queries())
        return self._wanted

    async def _queries(self) -> None:
        KIND.set("obs")  # this task's own context, whichever request started it
        while self._wanted is not None:
            await asyncio.sleep(max(0.0, self._not_before - time.monotonic()))
            answer, self._wanted, started, answered = self._wanted, None, time.monotonic(), False
            try:
                hashes = await self.store.usable_hashes(MAX_KNOWN + 1)
                complete = len(hashes) <= MAX_KNOWN
                self.known = {bytes.fromhex(h) for h in hashes[:MAX_KNOWN]}
                if self.complete and not complete:
                    log.error("more usable obs links than the gate holds: unknown tokens go to the database again")
                self.complete, answered = complete, True
            except Exception as exc:  # noqa: BLE001 - the old list stays; whoever waits gets a 503
                log.warning("obs links not read", extra={"error": type(exc).__name__})
            finally:
                now = time.monotonic()
                self._not_before = now + min(MAX_PAUSE_SECONDS, max(PAUSE_SECONDS, 20 * (now - started)))
                if not answer.done():
                    answer.set_result(answered)


def _digest(token: str) -> bytes:
    return bytes.fromhex(sha256_hex(token))
