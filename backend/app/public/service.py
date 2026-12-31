"""Public read use-cases: slug validation, active-creator lookup, response assembly, metrics cache."""

import asyncio
import base64
import binascii
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from app.core.errors import ApiError
from app.public import pricing, soundboard
from app.storage.r2 import image_url
from app.public.models import (
    AgencyCount,
    Goal,
    PlatformMetrics,
    Pricing,
    PublicCreator,
    PublicCreatorPage,
    PublicStreamer,
    ShowcaseMetrics,
    Soundboard,
    goal_active,
    goal_view,
)
from app.public.repository import PublicRepository
from app.security.audit import security_event

_SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")


def not_found() -> ApiError:
    return ApiError(404, "Streamer not found", "streamer_not_found")


def donations_unavailable() -> ApiError:  # generic on purpose: never says why (KYC, owner change, ...)
    return ApiError(503, "Donations are temporarily unavailable", "donations_unavailable")


def encode_slug_cursor(slug: str) -> str:
    return base64.urlsafe_b64encode(slug.encode()).decode().rstrip("=")


def decode_slug_cursor(cursor: str) -> str:
    """The last slug already shown. Checked by length only: legacy slugs may not match today's slug shape."""
    try:
        if not cursor or len(cursor) > 100:
            raise ValueError
        slug = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        if not 1 <= len(slug) <= 64:
            raise ValueError
        return slug
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise ApiError(400, "Invalid cursor", "bad_cursor") from None


PLATFORM_METRICS_TTL = 300
SHOWCASE_METRICS_TTL = 60
AGENCY_COUNT_TTL = 300


class TTLCache:
    """Tiny per-process cache for the aggregate metrics (E7/E8). One loader runs at a time per key."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._values: dict[str, tuple[float, object]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def get(self, key: str, ttl: float, loader: Callable[[], Awaitable[object]]):
        hit = self._values.get(key)
        if hit and hit[0] > self._clock():
            return hit[1]
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            hit = self._values.get(key)
            if hit and hit[0] > self._clock():
                return hit[1]
            value = await loader()
            self._values[key] = (self._clock() + ttl, value)
            return value


class PublicService:
    def __init__(self, repo: PublicRepository, cache: TTLCache | None = None, witness=None,
                 production: bool = False, store=None) -> None:
        self.store = store  # signs the pictures in public answers (the bucket is private)
        self.repo = repo
        self.cache = cache or TTLCache()
        self.witness = witness  # app.kyc.witness.KycWitness (always set by app.main; None only in unit tests)
        self.production = production

    async def _streamer(self, slug: str) -> dict:
        slug = (slug or "").strip().lower()
        if not _SLUG.match(slug):
            raise not_found()
        row = await self.repo.active_streamer(slug)
        if row is None:  # unknown, pending and rejected all look the same (D3)
            raise not_found()
        return row

    async def active_creator(self, slug: str) -> dict:
        """Active creator row (internal; id and settings stay server-side) or the D3 404."""
        return await self._streamer(slug)

    async def donation_creator(self, slug: str) -> dict:
        """An active creator that may accept NEW donations and donor uploads (checkout, upload grants, uploads), else
        the D3 404 (no longer active) or a generic 503. Payment readiness is checked separately, at checkout."""
        s = await self._streamer(slug)
        block = await self.repo.donation_block(s["id"])
        if block in ("not_found", "not_active"):  # changed since the lookup: look exactly like an unknown creator
            raise not_found()
        if block is not None:
            raise donations_unavailable()
        if self.witness is not None:  # KYC PR4: a database behind its restore witness accepts no new donations
            problem = self.witness.problem(*await self.repo.enforcement(self.witness.anchor_generation()))
            if problem is not None:
                security_event("kyc_enforcement_witness_mismatch", level=50, reason=problem,
                               streamer_slug=s["streamer_slug"])
                raise donations_unavailable()
        # cutover gate (docs/operations/legacy-cutover.md step 3a): production takes no donation before KYC is live
        if self.production and await self.repo.enforcement_state() == "draft":
            security_event("production_checkout_before_kyc_active", level=40, streamer_slug=s["streamer_slug"])
            raise donations_unavailable()
        return s

    async def creators(self, limit: int, cursor: str | None, q: str | None) -> PublicCreatorPage:
        """E10 (G5): active creators by slug, keyset-paged; `q` is a case-insensitive prefix of the slug or name."""
        after = None if cursor is None else decode_slug_cursor(cursor)
        q = (q or "").strip().lower() or None
        rows = await self.repo.active_streamers(limit + 1, after, q)
        has_more = len(rows) > limit
        rows = rows[:limit]
        creators = [PublicCreator(**{**r, "brand_logo_url": image_url(self.store, r["brand_logo_url"]),
                                     "background_url": image_url(self.store, r["background_url"])}) for r in rows]
        return PublicCreatorPage(creators=creators, has_more=has_more,
                                 next_cursor=encode_slug_cursor(rows[-1]["slug"]) if has_more else None)

    async def profile(self, slug: str) -> PublicStreamer:
        s = await self._streamer(slug)
        return PublicStreamer(
            slug=s["streamer_slug"], name=s["streamer_name"], brand_color=s["brand_color"],
            brand_logo_url=image_url(self.store, s["brand_logo_url"]),
            background_url=image_url(self.store, s["background_url"]), tts_enabled=s["tts_enabled"],
            media_upload_enabled=s["media_upload_enabled"],
            media_max_file_size_mb=s["media_max_file_size_mb"], soundboard_enabled=s["soundboard_enabled"],
            hypersound_enabled=s["hypersound_enabled"], ai_sfx_enabled=s["ai_sfx_enabled"],
            ai_music_enabled=s["ai_music_enabled"])

    async def pricing(self, slug: str, currency: str | None) -> Pricing:
        try:
            cur = pricing.normalize_currency(currency)
        except pricing.UnsupportedCurrency:
            raise ApiError(400, "Unsupported currency", "unsupported_currency") from None
        s = await self._streamer(slug)
        own, platform = await self.repo.voice_tiers(s["id"])
        rates = (await self.repo.exchange_rates()).to_inr  # migration 0050: the newest stored rates
        return Pricing(currency=cur, **pricing.minimums(s, cur, rates), ai_sfx_seconds=s["ai_sfx_seconds"],
                       ai_music_seconds=s["ai_music_seconds"], tts_enabled=s["tts_enabled"],
                       message_char_tiers=pricing.message_char_tiers(s["message_char_tiers"], cur, rates),
                       voice_duration_tiers=pricing.voice_tiers(own, platform, cur, rates))

    async def soundboard(self, slug: str, library=None) -> tuple[Soundboard, bool]:
        """`library`: the platform HypersoundLibrary. Without it, or when it cannot be read, nothing is buyable (as at
        checkout) and the list still answers. The flag is False when it could not be read: do not cache that answer."""
        s = await self._streamer(slug)
        if not s["soundboard_enabled"]:
            raise ApiError(404, "Soundboard not enabled", "soundboard_disabled")
        platform, own = await self.repo.soundboard_slots(s["streamer_slug"])
        keys, available = soundboard.own_keys(platform, own), {}
        if library is not None and library.store is not None and s["hypersound_enabled"]:
            available = await library.for_board()
        sold = soundboard.sellable(available or {}, platform, own)  # as library.buyable_sounds

        def sound(item: dict) -> dict:
            key = keys.get(item["audio_url"])
            sound_id = library.ids.sound_id(key) if library is not None and key else None
            return {**item, "sound_id": sound_id, "buyable": sound_id is not None and item["audio_url"] in sold,
                    "audio_url": "stored",  # the address stays here
                    "thumb_url": image_url(self.store, item["thumb_url"])}

        return Soundboard(sounds=[sound(item) for item in soundboard.merge(platform, own)]), available is not None

    async def goal(self, slug: str) -> Goal:
        s = await self._streamer(slug)
        progress = await self.repo.goal_progress_inr(s["id"], s["goal_activated_at"]) if goal_active(s) else None
        return Goal(**goal_view(s, progress))

    async def platform_metrics(self) -> PlatformMetrics:
        async def load():
            return PlatformMetrics(**await self.repo.platform_metrics())
        return await self.cache.get("platform", PLATFORM_METRICS_TTL, load)

    async def showcase_metrics(self) -> ShowcaseMetrics:
        async def load():
            row = await self.repo.showcase_metrics()
            return ShowcaseMetrics(streamers_live=row["streamers_live"], alerts_last_24h=row["alerts_last_24h"],
                                   last_sync=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
        return await self.cache.get("showcase", SHOWCASE_METRICS_TTL, load)

    async def agency_count(self) -> AgencyCount:
        async def load():
            return AgencyCount(active_agencies=await self.repo.active_agencies())
        return await self.cache.get("agencies", AGENCY_COUNT_TTL, load)
