"""Short-lived playable URLs for stored media (the objects themselves are not publicly readable).

A request names a sound by its identifier or, until every page sends that, by its stored URL. Nothing here issues more than one sound or one donation per
request. Each method checks permission first, then signs with ObjectStore.presign_get (read-only credential,
PLAY_SECONDS). Signed URLs are never logged or stored.

  public_preview    anonymous viewer: exactly the sounds checkout would sell for this creator now
                    (library.buyable_sounds). Limited per IP, per IP's distinct sounds and per creator.
  creator_preview   signed-in owner / linked account / admin: any sound on their own board (also hidden ones)
  donation_media    signed-in owner / linked account / admin: the media of one of that creator's paid donations
"""

import hashlib

from psycopg.rows import dict_row

from app.core.errors import ApiError
from app.dashboard.validation import parse_uuid
from app.obs.media import choose
from app.payments.rules import upload_key
from app.security.audit import security_event
from app.soundboard.library import buyable_sounds, named_sound
from app.soundboard.models import BoardPlayRequest, PlayRequest
from app.storage.r2 import PLAY_SECONDS, NotPlayable, StorageError, playable_key

# (bucket, limit, window seconds), on the existing rate_limits table
IP_MINUTE = ("media:preview", 30, 60)
IP_DAY = ("media:preview-day", 200, 86400)
IP_DISTINCT = ("media:preview-distinct", 30, 3600)  # different sounds per IP per hour: bulk retrieval
CREATOR = ("media:preview-creator", 600, 600)
CREATOR_BUSY = ("media:preview-creator-busy", 5, 600)  # per IP and creator, once CREATOR is used up
USER = ("media:play-user", 120, 60)
UNAVAILABLE = "Media playback is not available"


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

    async def _limit(self, key: str, rate: tuple[str, int, int], **who) -> None:
        bucket, limit, window = rate
        if not await self.limiter.hit_rate_limit(key, bucket, limit, window):
            security_event("media_access_rejected", reason=bucket, **who)
            raise ApiError(429, "Too many requests. Please try again shortly.", "media_rate_limited")

    def _sign_sound(self, url: str, slug: str) -> str:
        """Only ever a sound: the platform library or this creator's own soundboard MP3, whatever a row stored."""
        store = self._store()
        try:
            key = playable_key(url, store.public_url("").rstrip("/"))
            if not (key.startswith("hypersounds/") or (key.startswith(f"soundboards/{slug}/") and key.endswith(".mp3"))):
                raise NotPlayable("not_a_sound")
            return store.presign_get(url, expires_in=PLAY_SECONDS)
        except NotPlayable:
            raise _not_found() from None
        except StorageError:
            raise ApiError(503, UNAVAILABLE, "media_signing_unavailable") from None

    # ── anonymous viewer ────────────────────────────────────────────────────
    async def public_preview(self, slug: str, sound: PlayRequest, client_ip: str | None) -> dict:
        self._store()
        ip = f"ip:{client_ip}"
        await self._limit(ip, IP_MINUTE, client_ip=client_ip)
        await self._limit(ip, IP_DAY, client_ip=client_ip)
        creator = await self.public.donation_creator(slug)  # as checkout: a creator that cannot be paid sells nothing
        allowed = (await buyable_sounds(creator, self.library, self.public.repo)
                   if creator["hypersound_enabled"] and self.library is not None else {})
        key = named_sound(allowed, self.library.ids, sound_id=sound.sound_id, sound_url=sound.sound_url) if allowed else None
        if key is None:
            security_event("media_access_rejected", reason="sound_not_available",
                           streamer_slug=creator["streamer_slug"], client_ip=client_ip)
            raise _not_found()
        # only an allowed sound counts: the first request for it in the window adds one to the IP's distinct count
        # by object key: the same sound named in two ways is one sound
        digest = hashlib.sha256(key.encode()).hexdigest()[:24]
        if await self.limiter.hit_rate_limit(f"{digest}:{ip}", "media:preview-seen", 1, IP_DISTINCT[2]):
            await self._limit(ip, IP_DISTINCT, client_ip=client_ip)
        creator_id = str(creator["id"])
        if not await self.limiter.hit_rate_limit(f"streamer:{creator_id}", *CREATOR):
            # a few addresses can use the shared budget up: that must not switch previews off for everyone else
            security_event("media_preview_creator_busy", streamer_id=creator_id, client_ip=client_ip)
            await self._limit(f"streamer:{creator_id}:{ip}", CREATOR_BUSY, client_ip=client_ip, streamer_id=creator_id)
        url = self._store().public_url(key)  # the stored form checkout would record, always current and encoded
        return {"url": self._sign_sound(url, creator["streamer_slug"]), "expires_in": PLAY_SECONDS}

    # ── signed-in creator side (the router has already run require_streamer_access) ──
    async def creator_preview(self, access, sound: BoardPlayRequest) -> dict:
        self._store()
        await self._limit(f"user:{access.current.user.id}", USER, user_id=str(access.current.user.id))
        board = await self.soundboard.board(access)  # the same Custom Soundboard gate as reading the board
        url = next((s.audio_url for s in (*board.active, *board.hidden)
                    if (s.id == sound.slot_id if sound.slot_id else s.audio_url == sound.sound_url)), None)
        if not url:
            raise _not_found()
        return {"url": self._sign_sound(url, access.streamer.slug), "expires_in": PLAY_SECONDS}

    async def donation_media(self, access, donation_id: str) -> dict:
        store = self._store()
        await self._limit(f"user:{access.current.user.id}", USER, user_id=str(access.current.user.id))
        donation_id = parse_uuid(donation_id)
        row = await self.repo.donation(access.streamer.id, donation_id) if donation_id else None
        if row is None:
            raise ApiError(404, "Donation not found", "donation_not_found")
        base = store.public_url("").rstrip("/")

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
            return signed(row[column]) if choose(only, base, access.streamer.slug) else None

        def image() -> str | None:
            try:
                upload_key(row["media_url"] or "", base, access.streamer.slug, "media")
            except ApiError:
                return None
            return signed(row["media_url"])

        return {"voice_url": audio("voice_message_url"), "tts_url": audio("tts_audio_url"),
                "hypersound_url": audio("hypersound_url"), "media_url": image(), "expires_in": PLAY_SECONDS}
