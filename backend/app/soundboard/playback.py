"""Short-lived playable URLs for stored media (the objects themselves are not publicly readable).

Stored URLs are identifiers: lists keep returning them, and nothing here issues more than one sound or one donation per
request. Each method checks permission first, then signs with ObjectStore.presign_get (read-only credential,
PLAY_SECONDS). Signed URLs are never logged or stored.

  public_preview    anonymous viewer: a sound on this creator's visible board, or a platform library sound the creator
                    has not hidden while hypersounds are enabled. Limited per IP, per IP's distinct sounds and per
                    creator.
  creator_preview   signed-in owner / linked account / admin: any sound on their own board (also hidden ones)
  donation_media    signed-in owner / linked account / admin: the media of one of that creator's paid donations
"""

import hashlib
from urllib.parse import unquote

from psycopg.rows import dict_row

from app.core.errors import ApiError
from app.dashboard.validation import parse_uuid
from app.obs.media import choose
from app.payments.rules import upload_key
from app.public import soundboard as public_board
from app.security.audit import security_event
from app.storage.r2 import PLAY_SECONDS, NotPlayable, StorageError, playable_key

# (bucket, limit, window seconds), on the existing rate_limits table
IP_MINUTE = ("media:preview", 30, 60)
IP_DAY = ("media:preview-day", 200, 86400)
IP_DISTINCT = ("media:preview-distinct", 30, 3600)  # different sounds per IP per hour: bulk retrieval
CREATOR = ("media:preview-creator", 600, 600)
USER = ("media:play-user", 120, 60)
UNAVAILABLE = "Media playback is not available"


def _library_name(url: str | None) -> str:
    """A library sound's file name, whatever host or encoding the URL was stored with (the base may have changed)."""
    return unquote(url or "").rpartition("hypersounds/")[2].lower()


def _not_found() -> ApiError:
    return ApiError(404, "Sound not found", "sound_not_found")


class PlaybackRepository:
    def __init__(self, connection_factory) -> None:
        self._conn = connection_factory

    async def donation(self, streamer_id: str, donation_id: str) -> dict | None:
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT id::text AS id, streamer_id::text AS streamer_id, hypersound_url, voice_message_url, "
                "tts_audio_url, media_url, message_visible FROM public.donations "
                "WHERE id = %s AND streamer_id = %s AND payment_status = 'success'", (donation_id, streamer_id))
            return await cur.fetchone()


class PlaybackService:
    def __init__(self, *, public, soundboard, library, store, repo, limiter) -> None:
        self.public, self.soundboard, self.library = public, soundboard, library
        self.store, self.repo, self.limiter = store, repo, limiter

    def _store(self):
        if self.store is None or not self.store.can_sign:
            raise ApiError(503, UNAVAILABLE, "media_signing_unavailable")
        return self.store

    async def _limit(self, key: str, rate: tuple[str, int, int]) -> None:
        bucket, limit, window = rate
        if not await self.limiter.hit_rate_limit(key, bucket, limit, window):
            security_event("media_access_rejected", reason=bucket)
            raise ApiError(429, "Too many requests. Please try again shortly.", "media_rate_limited")

    def _sign_sound(self, url: str, slug: str) -> str:
        """Only ever a sound: the platform library or this creator's own soundboard MP3, whatever a row stored."""
        store = self._store()
        try:
            key = playable_key(url, (store.public_url("").rstrip("/"), *store.previous_bases))
            if not (key.startswith("hypersounds/") or (key.startswith(f"soundboards/{slug}/") and key.endswith(".mp3"))):
                raise NotPlayable("not_a_sound")
            return store.presign_get(url, expires_in=PLAY_SECONDS)
        except NotPlayable:
            raise _not_found() from None
        except StorageError:
            raise ApiError(503, UNAVAILABLE, "media_signing_unavailable") from None

    # ── anonymous viewer ────────────────────────────────────────────────────
    async def public_preview(self, slug: str, sound_url: str, client_ip: str | None) -> dict:
        self._store()
        ip = f"ip:{client_ip}"
        await self._limit(ip, IP_MINUTE)
        await self._limit(ip, IP_DAY)
        creator = await self.public.active_creator(slug)
        platform, own = await self.public.repo.soundboard_slots(creator["streamer_slug"])
        board = public_board.merge(platform, own) if creator["soundboard_enabled"] else []
        allowed = {s["audio_url"] for s in board}
        if sound_url not in allowed and creator["hypersound_enabled"] and self.library is not None:
            overrides = {s["platform_slot_id"]: s for s in own if s["platform_slot_id"]}
            # by file name, not by URL: a slot stored under an earlier base must still hide its library sound
            hidden = {_library_name(url) for p in platform if overrides.get(p["id"], {}).get("is_visible") is False
                      for url in (p["audio_url"], overrides[p["id"]]["audio_url"]) if url}
            allowed = {s.audio_url for s in (await self.library.sounds()).sounds
                       if _library_name(s.audio_url) not in hidden}
        if sound_url not in allowed:
            security_event("media_access_rejected", reason="sound_not_available",
                           streamer_slug=creator["streamer_slug"])
            raise _not_found()
        # only an allowed sound counts: the first request for it in the window adds one to the IP's distinct count
        digest = hashlib.sha256(sound_url.encode()).hexdigest()[:24]
        if await self.limiter.hit_rate_limit(f"{ip}:{digest}", "media:preview-seen", 1, IP_DISTINCT[2]):
            await self._limit(ip, IP_DISTINCT)
        await self._limit(f"streamer:{creator['id']}", CREATOR)
        return {"url": self._sign_sound(sound_url, creator["streamer_slug"]), "expires_in": PLAY_SECONDS}

    # ── signed-in creator side (the router has already run require_streamer_access) ──
    async def creator_preview(self, access, sound_url: str) -> dict:
        self._store()
        await self._limit(f"user:{access.current.user.id}", USER)
        board = await self.soundboard.board(access)  # the same Custom Soundboard gate as reading the board
        if sound_url not in {s.audio_url for s in (*board.active, *board.hidden)} or not sound_url:
            raise _not_found()
        return {"url": self._sign_sound(sound_url, access.streamer.slug), "expires_in": PLAY_SECONDS}

    async def donation_media(self, access, donation_id: str) -> dict:
        store = self._store()
        await self._limit(f"user:{access.current.user.id}", USER)
        donation_id = parse_uuid(donation_id)
        row = await self.repo.donation(access.streamer.id, donation_id) if donation_id else None
        if row is None:
            raise ApiError(404, "Donation not found", "donation_not_found")
        base = store.public_url("").rstrip("/")
        previous = store.previous_bases

        def signed(url: str | None) -> str | None:
            if not url:
                return None
            try:
                return store.presign_get(url, expires_in=PLAY_SECONDS)
            except NotPlayable:
                return None
            except StorageError:
                raise ApiError(503, UNAVAILABLE, "media_signing_unavailable") from None

        def audio(column: str) -> str | None:  # only this creator's (and this donation's) object of that kind
            only = {"id": row["id"], "streamer_id": row["streamer_id"], column: row[column]}
            return signed(row[column]) if choose(only, base, access.streamer.slug, previous) else None

        def image() -> str | None:
            for candidate in (base, *previous):
                try:
                    upload_key(row["media_url"] or "", candidate, access.streamer.slug, "media")
                    return signed(row["media_url"])
                except ApiError:
                    continue
            return None

        return {"voice_url": audio("voice_message_url"), "tts_url": audio("tts_audio_url"),
                "hypersound_url": audio("hypersound_url"), "media_url": image(), "expires_in": PLAY_SECONDS}
