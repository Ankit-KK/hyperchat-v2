"""G7, PDP v2.0 section 5.6 (decision Q9, "add after soak"): when a creator's public page data changes, the worker asks
the Next.js app to revalidate /{slug}, so the page does not wait out its 60 s fetch cache (frontend/apps/web lib/api.ts).

The worker loop reads which creators changed from the database, so no API path has to remember to call it and the API
is never blocked: a creator changed when its streamers row's updated_at moved (profile, branding, images, pricing,
switches, status: every write to the row; a voice-tier change marks the row too, app.dashboard.repository) or its
soundboard terms acceptance did (the public soundboard switch). It looks back LOOKBACK each pass, so a change committed
by a transaction that started earlier is still seen, and remembers the change time it posted per slug.

The contract the frontend implements (docs/frontend-revalidation.md): POST HYPERCHAT_FRONTEND_REVALIDATE_URL with
`Authorization: Bearer <HYPERCHAT_FRONTEND_REVALIDATE_SECRET>` and {"slug": "<slug>"}; any 2xx is done. A failure is
retried on the next passes, up to MAX_ATTEMPTS per change, then dropped (the 60 s cache still expires). The secret is
never logged; logs carry the slug and the status code only. Redirects are never followed.
"""

import asyncio
import logging
import re
from datetime import datetime, timedelta

import httpx
import psycopg

log = logging.getLogger("hyperchat.revalidate")

LOOKBACK = timedelta(minutes=10)
DEADLINE_SECONDS = 10.0  # one POST in total, however the answer trickles; its body is never read (run-6)
# the slugs the creator page serves (frontend/apps/web/app/(public)/[slug]/creator.ts SLUG); another has no page
PAGE_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
MAX_ATTEMPTS = 5
CHANGED = """
    SELECT s.streamer_slug AS slug, greatest(s.updated_at, max(t.updated_at)) AS changed_at, now() AS now
    FROM public.streamers s
    LEFT JOIN public.soundboard_tnc_acceptances t ON t.streamer_id = s.id AND t.updated_at > now() - %(lookback)s
    WHERE s.updated_at > now() - %(lookback)s OR t.id IS NOT NULL
    GROUP BY s.id, s.streamer_slug, s.updated_at"""


class Revalidator:
    def __init__(self, connection_factory, client: httpx.AsyncClient, *, url: str, secret: str,
                 poll_seconds: float) -> None:
        self._conn, self.client, self.url, self._secret, self.poll_seconds = (connection_factory, client, url, secret,
                                                                              poll_seconds)
        self.posted: dict[str, datetime] = {}  # slug -> the change time last revalidated (or given up on)
        self.failures: dict[tuple[str, datetime], int] = {}

    async def _changed(self) -> tuple[list[tuple[str, datetime]], datetime | None]:
        async with self._conn() as conn, conn.cursor() as cur:
            await cur.execute(CHANGED, {"lookback": LOOKBACK})
            rows = await cur.fetchall()
            if rows:
                return [(r[0], r[1]) for r in rows], rows[0][2]
            await cur.execute("SELECT now()")
            return [], (await cur.fetchone())[0]

    async def _post(self, slug: str) -> int | None:
        """The status code, or None when the frontend could not be reached."""
        async def status() -> int:
            async with self.client.stream("POST", self.url, json={"slug": slug}, follow_redirects=False,
                                          headers={"Authorization": f"Bearer {self._secret}"}) as response:
                return response.status_code
        try:
            return await asyncio.wait_for(status(), DEADLINE_SECONDS)
        except (httpx.HTTPError, asyncio.TimeoutError) as exc:
            log.warning("revalidation not sent", extra={"slug": slug, "reason": type(exc).__name__})
            return None

    async def run_once(self) -> dict[str, str]:
        """One pass: {slug: 'revalidated' | 'retry' | 'dropped'} for every change not posted yet."""
        changed, now = await self._changed()
        out = {}
        for slug, at in sorted(changed, key=lambda c: c[1]):
            if (self.posted.get(slug) is not None and at <= self.posted[slug]) or not PAGE_SLUG.fullmatch(slug):
                continue
            status = await self._post(slug)
            if status is not None and 200 <= status < 300:
                self.posted[slug], out[slug] = at, "revalidated"
                self.failures.pop((slug, at), None)
                continue
            attempts = self.failures[(slug, at)] = self.failures.get((slug, at), 0) + 1
            if attempts >= MAX_ATTEMPTS:  # give up on this change: the page's 60 s cache still expires
                self.posted[slug], out[slug] = at, "dropped"
                self.failures.pop((slug, at), None)
                log.warning("revalidation dropped", extra={"slug": slug, "status": status, "attempts": attempts})
            else:
                out[slug] = "retry"
                log.info("revalidation will retry", extra={"slug": slug, "status": status, "attempts": attempts})
        if now is not None:  # forget what the look-back no longer returns
            horizon = now - LOOKBACK
            self.posted = {s: at for s, at in self.posted.items() if at > horizon}
            self.failures = {k: n for k, n in self.failures.items() if k[1] > horizon}
        return out

    async def run(self, stop: asyncio.Event) -> None:
        log.info("frontend revalidation started", extra={"poll_s": self.poll_seconds})
        while not stop.is_set():
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - e.g. the database is down: try again next pass
                log.warning("frontend revalidation pass failed", extra={
                    "reason": "database_unavailable" if isinstance(exc, psycopg.Error) else "internal_error",
                    "error": type(exc).__name__})
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.poll_seconds)
            except TimeoutError:
                pass
        log.info("frontend revalidation stopped")
