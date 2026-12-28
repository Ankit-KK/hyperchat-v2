"""Stored delivery of three transactional emails (migration 0112; docs/onboarding.md, docs/agency-program.md): creator
activated, Partner application received, application decided. One loop in the worker.

Each pass collects new activations and decisions from the event rows their own transactions wrote, then sends what is
due. The database owns every rule: what is still true, the waits, when a repeat is safe and the final states. The
order is fixed: render, claim (the try and the message hash are stored), call the provider, settle. A worker that
stops in between leaves 'sending', which a later pass repeats with the same idempotency key or ends as 'unknown'.

Logs carry the delivery id, the kind, the state and a fixed code: never an address, a text or a provider's words.
"""

import asyncio
import json
import logging
from dataclasses import replace
from datetime import UTC

import psycopg
from psycopg.rows import dict_row

from app.agency.applications import NOTICES, status_token
from app.auth.email import Email, EmailDeliveryError, EmailRecipientNotAllowed, EmailSender, render
from app.security.crypto import hmac_sha256_hex

log = logging.getLogger("hyperchat.email")
BATCH = 10  # emails per pass at most
POLL_SECONDS = 30.0
ATTENTION = ("failed", "expired", "unknown")  # what an administrator is told about
DUE = """
SELECT d.id::text, d.kind, d.subject_id::text, d.status_shown, d.as_of, d.message_hash,
    CASE WHEN d.kind = 'creator_activated'
    THEN (SELECT u.email::text FROM public.streamers s JOIN public.users u ON u.id = s.user_id WHERE s.id = d.subject_id)
    ELSE (SELECT a.contact_email FROM public.agency_applications a WHERE a.id = d.subject_id) END AS address
FROM public.email_deliveries d WHERE d.state = 'waiting' AND d.next_try_at <= now()
ORDER BY d.next_try_at, d.id LIMIT %s
"""
VIEW = """
SELECT d.id::text, d.kind, d.subject_id::text, s.streamer_slug AS slug, d.status_shown, d.state, d.tries, d.reason,
       d.as_of, d.next_try_at, d.finished_at
FROM public.email_deliveries d
LEFT JOIN public.streamers s ON d.kind = 'creator_activated' AND s.id = d.subject_id
WHERE %(state)s::text IS NULL OR d.state = %(state)s
ORDER BY d.created_at DESC, d.id LIMIT %(limit)s OFFSET %(offset)s
"""


async def admin_view(connection_factory, *, state: str | None, limit: int, offset: int) -> dict:
    """GET /api/v1/admin/email-deliveries: ids, the creator's slug, codes and times, newest first. Never an address."""
    async with connection_factory() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SET TRANSACTION READ ONLY")
        await cur.execute("SELECT state, count(*) AS n FROM public.email_deliveries GROUP BY state")
        counts = {r["state"]: r["n"] for r in await cur.fetchall()}
        await cur.execute(VIEW, {"state": state, "limit": limit, "offset": offset})
        rows = await cur.fetchall()
    return {"total": counts.get(state, 0) if state else sum(counts.values()), "limit": limit, "offset": offset,
            "attention": {s: counts.get(s, 0) for s in ATTENTION},
            "deliveries": [{**r, "as_of": r["as_of"].isoformat(),
                            "next_try_at": r["next_try_at"].isoformat() if r["state"] == "waiting" else None,
                            "finished_at": r["finished_at"].isoformat() if r["finished_at"] else None} for r in rows]}


class EmailDeliverer:
    def __init__(self, connection_factory, sender: EmailSender, *, active: bool, hash_key: str, dashboard_url: str,
                 auth_url: str, public_url: str, poll_seconds: float = POLL_SECONDS) -> None:
        self._conn, self.sender, self.active, self.poll_seconds = connection_factory, sender, active, poll_seconds
        self._hash_key, self.dashboard_url, self.public_url = hash_key, dashboard_url.rstrip("/"), public_url
        self.auth_url = auth_url

    def _message(self, row: dict) -> Email:
        """Only stored facts and the current address: the same row renders the same text on every try, also when a
        release changed the text in between. The claim compares it again (0112)."""
        key = f"email-delivery-{row['id']}"
        if row["kind"] == "creator_activated":  # the host root is the dashboard
            return render("creator-activated", row["address"], f"{self.dashboard_url}/", idempotency_key=key)
        as_of = row["as_of"].astimezone(UTC).strftime("%d %B %Y, %H:%M:%S UTC")
        # without a key nothing can be signed: the website, as before 11.17
        url = (f"{self.auth_url}/partner-application?token="
               f"{status_token(self._hash_key, row['subject_id'], row['as_of'])}") if self._hash_key else self.public_url
        email, earlier = (render("agency-application-status", row["address"], link, idempotency_key=key,
                                 Status=NOTICES[row["status_shown"]], AsOf=as_of) for link in (url, self.public_url))
        # shortcut: the text before 11.17, for an email first tried with it; remove once every environment has run a
        # release with 11.17 for 7 days (no stored email is open longer)
        earlier = replace(
            earlier, text=earlier.text.replace(
                "Check your application (this link works for 30 days, or until our next email about it):", "HyperChat:"),
            html=earlier.html.replace("Check your application", "Visit HyperChat").replace(
                "The link works for 30 days, or until our next email about your application. ", ""))
        return earlier if row["message_hash"] and row["message_hash"] == self._hash(earlier) else email

    def _hash(self, email: Email) -> str | None:
        """None without a key: the first try goes out, and no repeat is ever made (the claim refuses it)."""
        body = json.dumps([email.to, email.subject, email.html, email.text])
        return hmac_sha256_hex(self._hash_key, f"hyperchat:email-delivery:v1:{body}") if self._hash_key else None

    async def _one(self, sql: str, params: tuple = ()) -> tuple:
        async with self._conn() as conn, conn.cursor() as cur:
            await cur.execute(sql, params)
            return await cur.fetchone()

    async def run_once(self, stop: asyncio.Event | None = None) -> list[tuple[str, str]]:
        """One pass; returns (delivery id, what became of it) per row tried."""
        await self._one("SELECT public.email_delivery_collect()")  # also ends what is too old
        if not self.active:  # the disabled sender answers like a sent email, so it is never asked
            return []
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(DUE, (BATCH,))
            due = await cur.fetchall()
        done = []
        for row in due:
            if stop is not None and stop.is_set():
                break
            result = await self._deliver(row)
            done.append((row["id"], result))
            if result == "paused":  # the channel's shared wait: nothing else can go either
                break
        return done

    async def _deliver(self, row: dict) -> str:
        email = self._message(row) if row["address"] else None  # no address: the claim ends it as no longer true
        result, attempt = await self._one("SELECT * FROM public.email_delivery_claim(%s, %s)",
                                          (row["id"], self._hash(email) if email else None))
        reason = message_id = None
        if result == "claimed":
            if email is None:  # an owner appeared between the two reads
                outcome, reason = "refused", "no_address"
            else:
                outcome, reason, message_id = await self._send(email)
            (result,) = await self._one("SELECT public.email_delivery_settle(%s, %s, %s, %s, %s)",
                                        (row["id"], attempt, outcome, reason, message_id))
        if result not in ("not_due", "paused"):
            log.log(logging.WARNING if result in ATTENTION else logging.INFO, "email delivery",
                    extra={"delivery_id": row["id"], "kind": row["kind"], "state": result, "reason": reason})
        return result

    async def _send(self, email: Email) -> tuple[str, str | None, str | None]:
        try:
            return "accepted", None, await self.sender.send(email) or None
        except EmailRecipientNotAllowed:
            return "refused", "recipient_not_allowed", None
        except EmailDeliveryError as exc:
            return exc.outcome, exc.code, None
        except Exception as exc:  # noqa: BLE001 - nobody can say whether it went out
            log.error("email delivery error", extra={"error": type(exc).__name__})
            return "unclear", "send_error", None

    async def run(self, stop: asyncio.Event) -> None:
        log.info("email delivery started", extra={"poll_s": self.poll_seconds, "active": self.active})
        while not stop.is_set():
            try:
                await self.run_once(stop)
            except Exception as exc:  # noqa: BLE001 - e.g. the database is down: try again next pass
                log.warning("email delivery pass failed", extra={
                    "reason": "database_unavailable" if isinstance(exc, psycopg.Error) else "internal_error",
                    "error": type(exc).__name__})
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.poll_seconds)
            except TimeoutError:
                pass
        log.info("email delivery stopped")
