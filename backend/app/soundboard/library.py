"""Public hypersound library (legacy list-hypersounds): the platform sounds stored in this environment's
bucket under hypersounds/*.mp3, each paired with a thumbnail under hypersound-thumbs/<same stem>.<ext>
(case-insensitive stem; preference gif > jpg > jpeg > png, as legacy). Read-only: listed from R2 and
cached in-process for CACHE_SECONDS; URLs use the configured public base. Nothing here writes or deletes.
"""

import asyncio
import re
import time
from urllib.parse import unquote

from app.core.errors import ApiError
from app.public import soundboard
from app.soundboard.models import Hypersound, Hypersounds
from app.storage.r2 import ObjectStore, StorageError

SOUNDS, THUMBS = "hypersounds/", "hypersound-thumbs/"
THUMB_PRIORITY = {"gif": 0, "jpg": 1, "jpeg": 2, "png": 3}
CACHE_SECONDS = 60
UNAVAILABLE = "Sound library unavailable"


def display_name(stem: str) -> str:
    """'air-horn_2' -> 'Air Horn 2' (legacy seed-platform-soundboard naming)."""
    return re.sub(r"\b\w", lambda m: m.group(0).upper(), re.sub(r"[-_]+", " ", stem.lower())).strip()


def build(sound_keys: list[str], thumb_keys: list[str], public_url) -> list[Hypersound]:
    thumbs: dict[str, tuple[int, str]] = {}
    for key in thumb_keys:
        name = key[len(THUMBS):]
        stem, dot, ext = name.rpartition(".")
        if not dot or ext.lower() not in THUMB_PRIORITY:
            continue
        rank = THUMB_PRIORITY[ext.lower()]
        current = thumbs.get(stem.lower())
        if current is None or rank < current[0]:
            thumbs[stem.lower()] = (rank, key)
    sounds = []
    for key in sorted(sound_keys):
        name = key[len(SOUNDS):]
        if not name.lower().endswith(".mp3") or len(name) <= 4:
            continue
        stem = name[:-4]
        thumb = thumbs.get(stem.lower())
        sounds.append(Hypersound(id=stem, display_name=display_name(stem.rsplit("/", 1)[-1]) or stem,
                                 audio_url=public_url(key), thumb_url=public_url(thumb[1]) if thumb else None))
    return sounds


class HypersoundLibrary:
    def __init__(self, store: ObjectStore | None, clock=time.monotonic) -> None:
        self.store, self._clock = store, clock
        self._cached: tuple[float, Hypersounds] | None = None
        self._lock = asyncio.Lock()

    async def sounds(self) -> Hypersounds:
        if self.store is None:
            raise ApiError(503, UNAVAILABLE, "storage_not_configured")
        if self._cached and self._cached[0] > self._clock():
            return self._cached[1]
        async with self._lock:
            if self._cached and self._cached[0] > self._clock():
                return self._cached[1]
            try:
                sound_keys = await self.store.list_keys(SOUNDS)
                thumb_keys = await self.store.list_keys(THUMBS)
            except StorageError:
                raise ApiError(502, UNAVAILABLE, "library_list_failed") from None  # failures are not cached
            result = Hypersounds(sounds=build(sound_keys, thumb_keys, self.store.public_url))
            self._cached = (self._clock() + CACHE_SECONDS, result)
            return result


async def buyable_sounds(creator: dict, library: "HypersoundLibrary", repo) -> dict[str, str]:
    """{URL a donor may send: object key} for one creator whose HyperSounds are on. Checkout and anonymous previews
    both use this, so what can be heard is exactly what can be bought."""
    sounds = (await library.sounds()).sounds
    base = library.store.public_url("")
    # library objects, and with a usable board the creator's own sounds on it: what app.obs.media will serve
    allowed = {s.audio_url: unquote(s.audio_url.removeprefix(base)) for s in sounds}
    if creator["soundboard_enabled"]:  # usable board (as the public board): only what it shows
        platform, own = await repo.soundboard_slots(creator["streamer_slug"])
        allowed = soundboard.sellable(allowed, platform, own, creator["streamer_slug"])
    return allowed


def recorded_keys(url: str) -> list[str]:
    """The object keys a recorded donation URL can name, whatever public base it was written under: its last path
    segments, as `hypersounds/<name>` or `soundboards/<slug>/<file>`. Candidates only: the caller must find one among
    the keys that are sellable now."""
    tail = url.partition("?")[0].partition("#")[0].split("/")
    return [unquote("/".join(tail[-n:])) for n in (3, 2) if len(tail) > n and tail[-n] in ("hypersounds", "soundboards")]


async def buyable_key(creator: dict, url: str, library: "HypersoundLibrary", repo, *, recorded: bool = False
                      ) -> str | None:
    """The object key behind one sound, or None. A donor's URL is looked up as the lists show it. With recorded=True
    (a later payment attempt: the URL the first attempt stored, under whatever base was current then) it is matched by
    object key instead, so a changed public base cannot refuse a sound that is still for sale. A creator's own sound
    must also exist in this bucket (the library ones are listed from it): a row can name an object never stored here."""
    allowed = await buyable_sounds(creator, library, repo)
    key = (next((k for k in recorded_keys(url) if k in allowed.values()), None) if recorded else allowed.get(url))
    if key is not None and key.startswith("soundboards/"):
        try:
            if await library.store.head_object(key) is None:
                return None
        except StorageError:
            raise ApiError(502, UNAVAILABLE, "library_head_failed") from None
    return key
