"""The sound lists, the creator's board, the upload answers and the creator images name a file by its identifier. The
old address fields hold only the word "stored" or null, for pages opened before the identifiers existed. No database."""

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Literal, get_args

import pytest
from pydantic import SecretStr

from app.core.errors import ApiError
from app.onboarding import images
from app.payments import rules
from app.public import models as public_models
from app.public.service import PublicService
from app.soundboard import models
from app.soundboard.library import HypersoundLibrary, buyable_sounds, named_sound
from app.soundboard.playback import PlaybackService
from app.soundboard.service import SoundboardService
from app.storage.memory import InMemoryObjectStore
from tests.soundboard.test_soundboard_units import client  # noqa: F401 (fixture)

BASE = "https://media.example.test"
SECRET = SecretStr("TEST-ONLY-media-ids")
OWN = "soundboards/creator-a/11111111-1111-1111-1111-111111111111.mp3"


@pytest.fixture
def store():
    store = InMemoryObjectStore(public_base=BASE)
    for key in ("hypersounds/Air Horn.mp3", "hypersounds/drum.mp3", "hypersound-thumbs/drum.gif"):
        store.seed_library(key)
    return store


def as_text(answer) -> str:
    """The whole answer as text."""
    return json.dumps(answer, default=lambda x: x.model_dump(mode="json"))


@pytest.mark.parametrize("model", [public_models.Sound, models.Hypersound, models.Slot])
def test_the_old_field_can_hold_only_the_word_or_null(model):
    field = model.model_fields["audio_url"]
    assert field.is_required()
    allowed = {value for part in (get_args(field.annotation) or [field.annotation])
               for value in (get_args(part) or [part])}
    assert allowed <= {"stored", type(None)} and "stored" in allowed
    assert field.annotation in (Literal["stored"], Literal["stored"] | None)


@pytest.mark.parametrize("secret", [SECRET, None])
def test_the_library_answer_carries_no_address_and_the_library_still_knows_every_key(client, store, secret):  # noqa: F811
    client.app.state.hypersounds = lib = HypersoundLibrary(store, secret)
    for _ in range(2):  # the second answer comes from the cache
        sounds = client.get("/api/v1/public/hypersounds").json()["sounds"]
        assert [s.pop("thumb_url") is not None for s in sounds] == [False, True]
        ids = [lib.ids.sound_id(k) if secret else None for k in ("hypersounds/Air Horn.mp3", "hypersounds/drum.mp3")]
        assert sounds == [{"id": i, "sound_id": i, "display_name": n, "audio_url": "stored"}
                          for i, n in zip(ids, ("Air Horn", "Drum"))]
    assert asyncio.run(lib.by_url()) == {f"{BASE}/hypersounds/Air%20Horn.mp3": "hypersounds/Air Horn.mp3",
                                         f"{BASE}/hypersounds/drum.mp3": "hypersounds/drum.mp3"}


class Repo:
    """What the public board and the creator's board read: one library sound and one own sound."""

    async def active_streamer(self, slug):
        return {"id": "1", "streamer_slug": slug, "soundboard_enabled": True, "hypersound_enabled": True}

    async def soundboard_slots(self, slug):
        row = {"platform_slot_id": None, "is_visible": True, "image_url": None}
        return [], [row | {"id": "s1", "display_name": "Drum", "order_index": 1, "audio_key": "hypersounds/drum.mp3",
                           "audio_url": f"{BASE}/hypersounds/drum.mp3"},
                    row | {"id": "s2", "display_name": "Own", "order_index": 2, "audio_key": OWN,
                           "audio_url": f"{BASE}/{OWN}"}]

    async def terms_state(self, streamer_id):
        return {"enabled": True, "accepted_at": datetime.now(UTC), "revoked_at": None}

    async def board(self, streamer_id, slug):
        empty = dict.fromkeys(("is_locked", "swappable_index", "p_swappable_index", "last_swapped_at", "p_display_name",
                               "p_audio_url", "audio_duration_s", "p_audio_duration_s", "image_url", "p_image_url",
                               "image_type", "p_image_type", "default_order_index", "updated_at"))
        rows = [empty | {"id": "s2", "source": "custom", "is_visible": True, "order_index": 0, "display_name": "Own",
                         "audio_url": f"{BASE}/{OWN}"},
                empty | {"id": "s3", "source": "custom", "is_visible": False, "order_index": None,
                         "display_name": "Empty", "audio_url": None}]
        return rows, {"used": 0, "frees_at": None, "cooldowns": {}}


def test_the_public_board_carries_no_address_and_keeps_what_can_be_bought(store):
    lib = HypersoundLibrary(store, SECRET)
    board, complete = asyncio.run(PublicService(Repo(), store=store).soundboard("creator-a", lib))
    assert complete and [(s.id, s.audio_url, s.buyable) for s in board.sounds] == [
        ("s1", "stored", True), ("s2", "stored", False)]
    assert [s.sound_id for s in board.sounds] == [lib.ids.sound_id("hypersounds/drum.mp3"), lib.ids.sound_id(OWN)]
    text = as_text(board)
    assert not [t for t in ("://", "hypersounds", "drum.mp3", "soundboards", "1111") if t in text], text


def test_the_creators_board_carries_no_address_and_a_slot_still_plays(store):
    board_service = SoundboardService(Repo(), store, None)
    access = SimpleNamespace(streamer=SimpleNamespace(id="1", slug="creator-a"),
                             current=SimpleNamespace(user=SimpleNamespace(id="u")))
    board = asyncio.run(board_service.board(access))
    assert [s.audio_url for s in (*board.active, *board.hidden)] == ["stored", None]
    text = as_text(board)
    assert not [t for t in ("://", "soundboards", "1111") if t in text], text

    class Limiter:
        async def hit_rate_limit(self, *_):
            return True

    playback = PlaybackService(public=None, soundboard=board_service, library=None, store=store, repo=None,
                               limiter=Limiter())

    def play(**kw):
        return asyncio.run(playback.creator_preview(access, models.BoardPlayRequest(**kw)))["url"]

    assert f"/{OWN}?" in play(slot_id="s2")
    assert f"/{OWN}?" in play(sound_url=f"{BASE}/{OWN}")  # an address is still accepted
    for refused in ({"slot_id": "s3"}, {"slot_id": "s9"}, {"sound_url": "stored"}, {"sound_url": f"{BASE}/other.mp3"}):
        with pytest.raises(ApiError) as exc:
            play(**refused)
        assert exc.value.status == 404


def test_the_word_itself_never_names_a_file(store):
    lib = HypersoundLibrary(store, SECRET)
    for board in (True, False):
        creator = {"streamer_slug": "creator-a", "soundboard_enabled": board}
        allowed = asyncio.run(buyable_sounds(creator, lib, Repo()))
        assert allowed and named_sound(allowed, lib.ids, sound_id=None, sound_url="stored") is None
    for kind in ("voice", "media"):
        with pytest.raises(ApiError) as exc:
            rules.upload_key("stored", BASE, "creator-a", kind)
        assert exc.value.status == 400


def test_a_creator_image_variant_is_shown_without_its_key(store):
    key = f"creator-assets/11111111-1111-1111-1111-111111111111/logo/{'a' * 64}.webp"
    record = {"key": key, "url": f"{BASE}/{key}", "width": 256, "height": 256, "bytes": 9}
    shown = images.shown_variant(store, record)
    assert set(shown) == {"url", "width", "height", "bytes"} and "X-Amz-Signature=" in shown["url"]
    assert record["key"] == key  # the stored record is not changed
