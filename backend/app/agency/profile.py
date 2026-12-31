"""The agency's private profile and contacts (Partner Program 11.14, migration 0119).

An agency owner sees and edits only its own organisation: website, social links, description, one contact (name, email,
optional phone) and a logo. Everything verification relies on stays read-only: the organisation's name (creators agreed
to a named agency; a change stays with an administrator), its country and type. The contact address is a profile field
only: it never changes the sign-in address (agency_accounts.email) or the application's.

The validation rules are the application form's (app.agency.applications: https links, description text). The logo gets
the checks and the re-encoding a creator's profile picture gets (app.onboarding.images.process), is stored as WebP
variants under agency-assets/<agency uuid>/logo/<sha256>.webp in the private media bucket (no public URL; no new bucket
or setting) and is shown as a signed link valid ten minutes (app.storage.r2.agency_logo_link).

The database owns the rules (agency_profile_update, agency_profile_logo_set: owner account, portal access 'full', one
audit row of changed field NAMES, never values); this module validates the request first and shapes the answers.
"""

import asyncio
import logging
from typing import Any

from fastapi import Request
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator

from app.agency.applications import https_link, https_links, no_control, text_lines
from app.agency.auth import AgencyPrincipal, agency_auth
from app.auth.service import AuthError
from app.core.errors import ApiError
from app.onboarding.images import DECODE_SLOTS, SPECS, check_declared, process, too_large
from app.public.signups import EMAIL
from app.routers.uploads import _read_body
from app.security.audit import security_event
from app.storage.r2 import AGENCY_LOGO_SECONDS, ObjectStore, StorageError, agency_logo_link

PHONE = r"^[+(]?[0-9][0-9 ()-]{3,30}[0-9]$"
LOGO_UPLOADS = ("upload:agency-logo", 10, 24 * 3600)  # per agency per day, refused attempts included
LOGO_READS = ("media:agency-logo", 60, 60)  # per agency or administrator: each one reads the store
LOGO_READ_SLOTS = 2  # logos one process reads from the store at a time, both routes together
LOGO_PREFIX = "agency-assets/{agency}/logo/"
LOGO_KEY = LOGO_PREFIX + "{sha}.webp"
_REFUSALS = {
    "not_authorized": (403, "Only the owner of an active agency can change its profile", "not_authorized"),
    "not_full": (403, "This agency's portal access does not allow profile changes", "agency_restricted"),
    "not_found": (404, "Profile not found", "not_found"),
    "bad_request": (400, "The profile change is not valid", "bad_request"),
}


class Contact(BaseModel):
    """The agency's one contact. Sent whole: it replaces the stored contact."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: StrictStr = Field(min_length=1, max_length=200)
    email: StrictStr = Field(min_length=5, max_length=254, pattern=EMAIL)
    phone: StrictStr | None = Field(None, pattern=PHONE)

    @field_validator("email")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.lower()

    @field_validator("name")
    @classmethod
    def _no_control(cls, value: str) -> str:
        return no_control(value)


class ProfilePatch(BaseModel):
    """Only the fields sent change. Unknown fields (the organisation name, country, type, the logo) are refused."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    website: StrictStr | None = Field(None, max_length=300)
    social_links: list[StrictStr] | None = Field(None, max_length=5)
    description: StrictStr | None = Field(None, min_length=1, max_length=2000)
    contact: Contact | None = None

    @field_validator("website")
    @classmethod
    def _https(cls, value: str | None) -> str | None:
        return https_link(value)

    @field_validator("social_links")
    @classmethod
    def _links(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            raise ValueError("send an empty list to remove every link")
        return https_links(value)

    @field_validator("description")
    @classmethod
    def _text(cls, value: str | None) -> str | None:
        if value is None:
            raise ValueError("a description is required")
        return text_lines(value)

    def database_patch(self) -> dict[str, Any]:
        """The keys of agency_profile_update for exactly the fields that were sent."""
        sent, patch = self.model_fields_set, {}
        if "website" in sent:
            patch["website"] = self.website
        if "social_links" in sent:
            patch["social_links"] = self.social_links
        if "description" in sent:
            patch["description"] = self.description
        if "contact" in sent:
            if self.contact is None:
                raise ValueError("a contact is required")
            patch.update(contact_name=self.contact.name, contact_email=self.contact.email,
                         contact_phone=self.contact.phone)
        return patch


PROFILE_SQL = """
    SELECT g.id::text AS agency_id, g.name, g.country_code, g.status, p.website, p.social_links, p.description,
           p.contact_name, p.contact_email, p.contact_phone, p.logo_variants, p.updated_at
    FROM public.agencies g JOIN public.agency_profiles p ON p.agency_id = g.id WHERE g.id = %s
"""


def refusal(result: str) -> AuthError:
    status, message, code = _REFUSALS.get(result, _REFUSALS["bad_request"])
    return AuthError(status, message, code, code=code)  # the portal reads agency_restricted


def media_store(request: Request) -> ObjectStore | None:
    uploads = getattr(request.app.state, "uploads", None)
    return uploads.store if uploads is not None else None


def profile_view(row: dict, store: ObjectStore | None) -> dict:
    """What the owner (and an administrator) sees. The logo is a signed link valid AGENCY_LOGO_SECONDS, or null."""
    variants = row["logo_variants"] or []
    primary = variants[0] if variants else None
    link = agency_logo_link(store, primary["key"]) if primary else None
    return {
        "organization": {"name": row["name"], "country_code": row["country_code"], "status": row["status"]},
        "website": row["website"], "social_links": list(row["social_links"]), "description": row["description"],
        "contact": {"name": row["contact_name"], "email": row["contact_email"], "phone": row["contact_phone"]},
        "logo": {"url": link, "width": primary["width"], "height": primary["height"],
                 "expires_in": AGENCY_LOGO_SECONDS} if link else None,
        "updated_at": row["updated_at"].isoformat(),
    }


async def read_profile(request: Request, agency_id: str) -> dict | None:
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(PROFILE_SQL, (agency_id,))
        row = await cur.fetchone()
    return profile_view(row, media_store(request)) if row else None


async def read_logo(request: Request, agency_id: str, reader: str) -> bytes | None:
    """The stored WebP of this agency's logo; None without a logo (or an agency). The key comes from the agency's own
    profile row only and must be under its own prefix. `reader` is whom the read is counted against."""
    if not await request.app.state.auth.repo.hit_rate_limit(reader, *LOGO_READS):
        raise ApiError(429, "Too many requests. Please try again shortly.", "logo_rate_limited")
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(PROFILE_SQL, (agency_id,))
        row = await cur.fetchone()
    if not row or not row["logo_variants"]:
        return None
    key, store = row["logo_variants"][0]["key"], media_store(request)
    try:
        if store is None:
            raise StorageError("not_configured")
        if not key.startswith(LOGO_PREFIX.format(agency=agency_id)):
            raise ValueError("not this agency's logo")
        return await _read_in_slot(request, store, key)
    except (StorageError, ValueError) as exc:  # the reason is secret-free and names no key
        security_event("agency_logo_unavailable", level=logging.WARNING, agency_id=agency_id, reason=str(exc))
        raise ApiError(503, "The logo cannot be shown right now. Please try again shortly.",
                       "logo_unavailable") from None


async def _read_in_slot(request: Request, store: ObjectStore, key: str) -> bytes:
    """One storage read in one of the process's LOGO_READ_SLOTS; 503 at once when none is free. The slot belongs to the
    read, not to the request: a cancelled request leaves its thread running, so the slot is free when the read ends
    (done, failed or cancelled at shutdown)."""
    slots = getattr(request.app.state, "agency_logo_reads", None)
    if slots is None:
        slots = request.app.state.agency_logo_reads = asyncio.Semaphore(LOGO_READ_SLOTS)
    if slots.locked():
        raise ApiError(503, "Too many logos are being loaded. Please try again shortly.", "logo_busy")
    await slots.acquire()  # one is free: this does not wait
    read = asyncio.ensure_future(store.get_agency_logo(key, max_bytes=SPECS["profile"].max_bytes))
    read.add_done_callback(lambda _: slots.release())
    return await asyncio.shield(read)


async def update_profile(request: Request, principal: AgencyPrincipal, patch: dict[str, Any]) -> list[str]:
    """The names of the fields that changed (empty when nothing did)."""
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT * FROM public.agency_profile_update(%s, %s)", (principal.account_id, Jsonb(patch)))
        row = await cur.fetchone()
    if row["o_result"] not in ("updated", "unchanged"):
        raise refusal(row["o_result"])
    if row["o_changed"]:
        security_event("agency_profile_updated", level=logging.INFO, agency_id=principal.agency_id,
                       reason=",".join(row["o_changed"]))
    return list(row["o_changed"])


def slots_for(request: Request) -> asyncio.Semaphore:
    """Decode slots, per process (as the creator images'): a decode and its database write are bounded."""
    slots = getattr(request.app.state, "agency_logo_slots", None)
    if slots is None:
        slots = request.app.state.agency_logo_slots = asyncio.Semaphore(DECODE_SLOTS)
    return slots


LOCK_SQL = "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))"
UNLOCK_SQL = "SELECT pg_advisory_unlock(hashtextextended(%s, 0))"
SETTLE_LOCK_SQL = "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))"  # the same lock, for one transaction


def lock_key(agency_id: str) -> str:
    """The advisory lock of one agency's logo: an upload, from its first write to its last delete, holds it (the keys
    are content-addressed, so two uploads can name the same object: one's delete would remove the other's live logo)."""
    return f"hyperchat:agency-logo:{agency_id}:logo"


async def upload_logo(request: Request, principal: AgencyPrincipal) -> list[str]:
    """Validate, re-encode, store and switch the logo. Returns the stored object keys (primary first)."""
    store = media_store(request)
    if store is None:
        raise ApiError(503, "Image uploads are not available", "uploads_not_configured")
    content_type = request.headers.get("content-type")
    limit = check_declared("profile", content_type, request.headers.get("content-length"))
    if not await agency_auth(request).limiter.hit_rate_limit(f"agency:{principal.agency_id}", *LOGO_UPLOADS):
        raise ApiError(429, "Too many logo uploads today. Please try again tomorrow.", "image_rate_limited")
    data = await _read_body(request, limit, too_large("profile"))
    slots = slots_for(request)
    if slots.locked():  # shed instead of queueing: each slot may hold a pooled connection
        raise ApiError(503, "Image processing is busy. Please try again shortly.", "image_busy")
    async with slots:
        processed = await asyncio.to_thread(process, "profile", data, content_type, None)
        variants = [{"key": LOGO_KEY.format(agency=principal.agency_id, sha=v.sha256), "width": v.width,
                     "height": v.height, "bytes": len(v.data)} for v in processed.variants]
        lock = lock_key(principal.agency_id)
        # one connection holds the session lock (autocommit: nothing waits on a transaction) through every write and
        # every delete; a second upload of this agency is refused meanwhile, never queued
        async with request.app.state.db.connection() as conn:
            await conn.set_autocommit(True)
            try:
                if not (await (await conn.execute(LOCK_SQL, (lock,))).fetchone())[0]:
                    raise ApiError(409, "Another logo upload is in progress. Please try again shortly.",
                                   "logo_upload_in_progress")
                try:
                    row = await _store_logo(conn, request.app.state.db, store, principal, processed, variants)
                finally:
                    try:
                        await conn.execute(UNLOCK_SQL, (lock,))
                    except BaseException:
                        await conn.close()  # a lock that cannot be released goes with its connection
                        raise
            finally:
                if not conn.closed:
                    await conn.set_autocommit(False)
    security_event("agency_profile_updated", level=logging.INFO, agency_id=principal.agency_id, reason="logo")
    return [v["key"] for v in variants]


async def _live_keys(conn, agency_id: str) -> set[str]:
    async with conn.cursor() as cur:
        await cur.execute("SELECT logo_variants FROM public.agency_profiles WHERE agency_id = %s", (agency_id,))
        found = await cur.fetchone()
    return {v["key"] for v in (found[0] or [])} if found else set()


async def _store_logo(conn, db, store: ObjectStore, principal: AgencyPrincipal, processed,
                      variants: list[dict]) -> dict:
    """The writes and deletes of one upload, under the agency's logo lock."""
    current = await _live_keys(conn, principal.agency_id)
    created: list[str] = []
    unanswered = False  # the database was asked to switch the logo and has not answered: it may have committed
    try:
        for variant, spec in zip(processed.variants, variants):
            await store.put_object(spec["key"], variant.data, content_type="image/webp",
                                   cache_control="private, max-age=600")
            created.append(spec["key"])
        unanswered = True
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT * FROM public.agency_profile_logo_set(%s, %s)",
                              (principal.account_id, Jsonb(variants)))
            row = await cur.fetchone()
        unanswered = False
        if row["o_result"] != "set":
            raise refusal(row["o_result"])
    except StorageError:
        await _discard(store, [k for k in created if k not in current], principal.agency_id)
        raise ApiError(502, "The logo could not be stored", "logo_store_failed") from None
    except BaseException:
        if unanswered:
            await _discard_unnamed(conn, db, store, current.union(created), principal.agency_id)
        else:
            await _discard(store, [k for k in created if k not in current], principal.agency_id)
        raise
    new_keys = [v["key"] for v in variants]
    await _discard(store, [v["key"] for v in (row["o_previous"] or []) if v["key"] not in new_keys], principal.agency_id)
    return row


async def _discard_unnamed(conn, db, store: ObjectStore, keys: set[str], agency_id: str) -> None:
    """After an unanswered switch: delete those of `keys` the profile row does not name now. The row counts only under
    the logo lock: a lost connection keeps the lock while its statement can still commit. Without the lock or the row,
    nothing is deleted."""
    settled = False
    try:
        if not conn.closed:  # it still holds the lock
            await _discard(store, sorted(keys - await _live_keys(conn, agency_id)), agency_id)
            settled = True
        else:
            async with db.connection() as fresh:  # the lock and the deletes share its one transaction
                if (await (await fresh.execute(SETTLE_LOCK_SQL, (lock_key(agency_id),))).fetchone())[0]:
                    await _discard(store, sorted(keys - await _live_keys(fresh, agency_id)), agency_id)
                    settled = True
    except Exception:  # noqa: BLE001 - the upload's own error is what the caller reports
        pass
    finally:
        if not settled:
            security_event("agency_logo_cleanup_failed", level=logging.WARNING, agency_id=agency_id, count=len(keys),
                           reason="outcome_unknown")


async def _discard(store: ObjectStore, keys: list[str], agency_id: str) -> None:
    """Best effort: an object that cannot be deleted is logged (a count, never a key) and left."""
    failed = 0
    for key in keys:
        try:
            await store.delete_agency_logo(key)
        except StorageError:
            failed += 1
    if failed:
        security_event("agency_logo_cleanup_failed", level=logging.WARNING, agency_id=agency_id, count=failed)
