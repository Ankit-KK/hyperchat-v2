"""Which media links were issued to whom, and what that says about an approval (migration 0144; design
FE-DESIGN-MODERATION-MEDIA-REVIEW-R2-20261223). STEP 1: RECORD ONLY. Nothing here refuses, and no failure here stops a
link or an approval.

What a record proves: at that time the server answered a request made in this account's session with a signed link to
this file of this donation. It does not prove that the link was used, or that anyone watched, listened or understood.

The result of each file at an approval (moderation_actions.media_evidence):
  link_issued              this account got a link to this very file in this session within VALID_MINUTES
  prompt_only              an AI sound without audio at that moment: there was no file to open
  review_required          no such link (never opened, too old, another person or session, or the file changed)
  dashboard_only           approved from a bot: a bot action has no session, so nothing can count for it
  missing                  the storage says that the file does not exist
  temporarily_unavailable  the storage did not say (no answer, an error)
  not_evaluated            the check before the approval did not run or failed
  not_servable             the stored address is not a file of this creator
"""

import asyncio
import hashlib
import logging
from dataclasses import dataclass, field

from app.core.errors import ApiError
from app.obs.media import choose
from app.payments.rules import upload_key
from app.security.audit import security_event
from app.storage.r2 import NotPlayable, ObjectHead, playable_key

VALID_MINUTES = 30
STORAGE_SECONDS = 2.0  # the longest a link or an approval waits for the storage's answer
FILE_COLUMNS = {"voice": "voice_message_url", "picture": "media_url", "hypersound": "hypersound_url",
                "ai_audio": "tts_audio_url"}
_DONATION = ("SELECT id::text AS id, streamer_id::text AS streamer_id, voice_message_url, media_url, hypersound_url, "
             "tts_audio_url, ai_kind FROM public.donations WHERE id = %s AND streamer_id = %s")
_FIND = f"""SELECT id::text AS id FROM public.donation_media_links_issued
    WHERE donation_id = %(donation)s AND kind = %(kind)s AND user_id = %(user)s AND session_id = %(session)s
      AND url_sha256 = %(url)s AND fingerprint = %(fingerprint)s
      AND issued_at >= clock_timestamp() - interval '{VALID_MINUTES} minutes'
    ORDER BY issued_at DESC LIMIT 1"""


@dataclass(frozen=True)
class Seen:
    """What the storage said about one file just now: why it cannot be served, or its fingerprint."""
    url: str
    problem: str | None = None
    fingerprint: str | None = None


@dataclass(frozen=True)
class Look:
    session_id: str
    files: dict[str, Seen] = field(default_factory=dict)


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def fingerprint(key: str, head: ObjectHead) -> str:
    return sha256(f"{key}\n{head.size}\n{head.etag}")


def files(row: dict) -> dict[str, str | None]:
    """{kind: stored URL} of everything a person must open. An AI sound without audio has None. Speech generated from a
    text donation is not listed: it is made from the text the moderator reads."""
    out = {kind: row[FILE_COLUMNS[kind]] for kind in ("voice", "picture", "hypersound") if row[FILE_COLUMNS[kind]]}
    if row["ai_kind"]:
        out["ai_audio"] = row["tts_audio_url"] or None
    return out


def servable(row: dict, column: str, base: str, slug: str) -> bool:
    """Only this creator's (and this donation's) object of that kind, or a library sound."""
    if column != "media_url":
        return bool(choose({"id": row["id"], "streamer_id": row["streamer_id"], column: row[column]}, base, slug))
    try:
        upload_key(row[column] or "", base, slug, "media")
    except ApiError:
        return False
    return True


async def evaluate(cur, donation_id: str, row: dict, look: Look | None, *, user_id: str | None, bot: bool) -> dict:
    """media_evidence of an approval, inside its transaction, from the row it has locked. {}: nothing to open."""
    needed = files(row)
    if not needed:
        return {}
    session = look.session_id if look and not bot else None
    out = {}
    for kind, url in needed.items():
        seen = look.files.get(kind) if look else None
        found = None
        if bot:
            result = "dashboard_only"
        elif url is None:
            result = "prompt_only"
        elif seen is None:
            # this file appeared after the storage was asked; or nobody asked it
            result = "review_required" if look else "not_evaluated"
        elif seen.url != url:
            result = "review_required"
        elif seen.problem:
            result = seen.problem
        else:
            await cur.execute(_FIND, {"donation": donation_id, "kind": kind, "user": user_id, "session": session,
                                      "url": sha256(url), "fingerprint": seen.fingerprint})
            found = await cur.fetchone()
            result = "link_issued" if found else "review_required"
        out[kind] = {"result": result} | ({"link_id": found["id"]} if found else {})
        if result not in ("link_issued", "prompt_only"):
            security_event("media_review_would_refuse", level=logging.INFO, reason=result, donation_id=donation_id)
    return {"session_id": session, "files": out}


class MediaReview:
    def __init__(self, connection_factory, store) -> None:
        self._conn, self.store = connection_factory, store

    async def check_files(self, row: dict, slug: str) -> dict[str, Seen]:
        """Each of the donation's files as the storage has it now. Never raises for a storage problem."""
        return {kind: await self._seen(row, kind, url, slug) for kind, url in files(row).items() if url}

    async def _seen(self, row: dict, kind: str, url: str, slug: str) -> Seen:
        if self.store is None:
            return Seen(url, "temporarily_unavailable")
        base = self.store.public_url("").rstrip("/")
        if not servable(row, FILE_COLUMNS[kind], base, slug):
            return Seen(url, "not_servable")
        try:
            head = await asyncio.wait_for(self.store.head_media(url), STORAGE_SECONDS)
        except NotPlayable:
            return Seen(url, "not_servable")
        except Exception:  # noqa: BLE001 - no answer, or an error: never "missing", and never in the way of a link
            return Seen(url, "temporarily_unavailable")
        if head is None:
            return Seen(url, "missing")
        if not head.etag:  # its content cannot be told from another's
            return Seen(url, "temporarily_unavailable")
        return Seen(url, None, fingerprint(playable_key(url, base), head))

    async def look(self, access, donation_id: str) -> Look | None:
        """For an approval, before its transaction locks the donation. None: it could not be checked."""
        try:
            async with self._conn() as conn:
                cur = await conn.execute(_DONATION, (donation_id, access.streamer.id))
                found = await cur.fetchone()
                row = dict(zip((c.name for c in cur.description), found)) if found else None
            return Look(access.current.session.id, await self.check_files(row, access.streamer.slug)) if row else None
        except Exception as exc:  # noqa: BLE001 - step 1 only records: an approval goes on without it
            security_event("media_review_not_evaluated", reason=type(exc).__name__, donation_id=donation_id)
            return None

    async def before_link(self, row: dict, slug: str) -> tuple[str, Seen] | None:
        """The one file a request for this donation's links opens, checked before the link is made. None when nothing
        can be recorded: no file, or several (the answer holds every link, so it says nothing about one of them)."""
        needed = files(row)
        if len(needed) != 1 or None in needed.values():
            return None
        [(kind, url)] = needed.items()
        return kind, await self._seen(row, kind, url, slug)

    async def record(self, access, row: dict, kind: str, seen: Seen) -> None:
        try:
            if seen.problem:
                security_event("media_link_not_recorded", reason=seen.problem, donation_id=row["id"])
                return
            await self._insert(row["id"], row["streamer_id"], kind, sha256(seen.url), seen.fingerprint,
                               access.current.user.id, access.current.session.id)
        except Exception as exc:  # noqa: BLE001 - the link still works; it only never counts
            security_event("media_link_not_recorded", reason=type(exc).__name__, donation_id=row["id"])

    async def _insert(self, *values) -> None:
        async with self._conn() as conn:
            await conn.execute("INSERT INTO public.donation_media_links_issued (donation_id, streamer_id, kind, "
                               "url_sha256, fingerprint, user_id, session_id) VALUES (%s, %s, %s, %s, %s, %s, %s)", values)
