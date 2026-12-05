"""D9: abandoned donor uploads are deleted after 24 hours unless a donation references them (app.maintenance).
The object store is the in-memory one; donation references come from the scratch database."""

import asyncio
import json
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest

from app.cli import connection_factory
from app.core.config import Settings
from app import maintenance
from app.maintenance import UPLOAD_RETENTION, abandoned_soundboard, abandoned_uploads, run_cleanup
from app.payments.rules import UPLOAD_ATTACH_MAX_AGE_MS
from app.storage.memory import InMemoryObjectStore
from app.storage.r2 import StorageError
from tests.integration import db, fixture_db, make_donation, make_streamer, requires_db

pytestmark = requires_db
NOW = float(int(time.time()))  # the real clock: run_cleanup itself uses "now"
HOUR = 3600
BASE = "https://media.example.test"
SLUG = "authtest-d9"


def key(prefix: str, age_hours: float, ext: str = "webm") -> str:
    ms = int((NOW - age_hours * HOUR) * 1000)
    return f"{prefix}/{SLUG}_{ms}_{secrets.token_hex(16)}.{ext}"


def store_with(objects: dict[str, float], base: str = BASE) -> InMemoryObjectStore:
    store = InMemoryObjectStore(base, clock=lambda: NOW)
    for k, age_hours in objects.items():
        store.seed_object(k, age_seconds=age_hours * HOUR)
    return store


def reference(url: str, column: str = "voice_message_url") -> None:
    with db() as conn:
        sid = conn.execute("SELECT id::text FROM public.streamers WHERE streamer_slug = %s", (SLUG,)).fetchone()
        sid = sid[0] if sid else make_streamer(SLUG)
    donation = make_donation(sid, 100)
    with db() as conn:
        conn.execute(f"UPDATE public.donations SET {column} = %s WHERE id = %s", (url, donation))


def run(store, *, dry_run: bool = False, factory=None) -> dict:
    return asyncio.run(abandoned_uploads(store, factory or connection_factory(Settings()), dry_run=dry_run,
                                         now=datetime.fromtimestamp(NOW, UTC)))


def test_only_old_unreferenced_donor_uploads_are_deleted(env):
    old_voice, old_media = key("voice-messages", 25), key("donation-media", 30, "png")
    new_voice = key("voice-messages", 23)
    ref_voice, ref_media = key("voice-messages", 48), key("donation-media", 72, "gif")
    never = {  # outside the two donor prefixes: never listed, never deleted, whatever their age
        f"soundboards/{SLUG}/{'0' * 8}-0000-4000-8000-{'0' * 12}.mp3": 999,
        f"tts-audio/{'1' * 8}-0000-4000-8000-{'1' * 12}/{'2' * 8}-0000-4000-8000-{'2' * 12}.mp3": 999,
        "system/silence.mp3": 999, "hypersounds/boom.mp3": 999, "branding/logo.png": 999,
    }
    odd = {"voice-messages/not-an-upload.webm": 999, "donation-media/x_1_y.png": 999}  # unknown shape: kept
    store = store_with({old_voice: 25, old_media: 30, new_voice: 23, ref_voice: 48, ref_media: 72, **never, **odd})
    reference(store.public_url(ref_voice))
    reference(store.public_url(ref_media), "media_url")

    dry = run(store, dry_run=True)
    assert dry == {"scanned": 7, "kept_unrecognized": 2, "kept_too_new": 1, "kept_referenced": 2, "eligible": 2,
                   "deleted": 0, "delete_failed": 0, "listing_capped": 0}
    assert store.deleted == []

    done = run(store)
    assert {k: done[k] for k in ("eligible", "deleted", "delete_failed")} == {"eligible": 2, "deleted": 2,
                                                                             "delete_failed": 0}
    assert sorted(store.deleted) == sorted([old_voice, old_media])
    assert set(store.objects) == {new_voice, ref_voice, ref_media, *never, *odd}
    again = run(store)  # idempotent: nothing more to do
    assert (again["eligible"], again["deleted"], again["scanned"]) == (0, 0, 5)


def test_references_are_matched_by_key_whatever_the_host(env):
    exact, other_host, with_query, unrelated = (key("voice-messages", 30) for _ in range(4))
    store = store_with({exact: 30, other_host: 30, with_query: 30, unrelated: 30})
    reference(store.public_url(exact))
    reference("https://pub-legacy.r2.dev/" + other_host)  # a legacy / not-yet-rewritten URL still protects it
    reference(store.public_url(with_query) + "?v=1")
    reference(f"{BASE}/voice-messages/{SLUG}_1700000000000_{'f' * 32}.webm")  # another key: protects nothing else
    counts = run(store)
    assert (counts["kept_referenced"], counts["deleted"]) == (3, 1) and store.deleted == [unrelated]


def test_age_needs_both_the_listing_and_the_key_to_be_old(env):
    new_in_key = key("voice-messages", 1)    # written recently according to its key ...
    store = store_with({new_in_key: 48})     # ... but listed as old: kept
    old_in_key = key("voice-messages", 48)
    store.seed_object(old_in_key, age_seconds=HOUR)  # old key, recently written: kept
    counts = run(store)
    assert (counts["kept_too_new"], counts["deleted"]) == (2, 0)


@pytest.mark.parametrize("op", ["list"])
def test_a_failed_listing_deletes_nothing(env, op):
    store = store_with({key("voice-messages", 30): 30})
    store.fail_with, store.fail_ops = "r2_InternalError", {op}
    with pytest.raises(StorageError):
        run(store)
    assert store.deleted == []


def test_a_failed_reference_query_deletes_nothing(env):
    store = store_with({key("voice-messages", 30): 30, key("donation-media", 30, "png"): 30})

    @asynccontextmanager
    async def broken():
        raise RuntimeError("database unavailable")
        yield  # pragma: no cover

    with pytest.raises(RuntimeError):
        run(store, factory=broken)
    assert store.deleted == [] and len(store.objects) == 2


@pytest.mark.parametrize("base", ["http://media.example.test", "not-a-url", ""])
def test_an_unusable_public_base_deletes_nothing(env, base):
    store = store_with({key("voice-messages", 30): 30}, base=base)
    with pytest.raises(StorageError, match="public_base_unusable"):
        run(store)
    assert store.deleted == []


def test_a_failed_delete_is_counted_and_the_rest_continue(env):
    store = store_with({key("voice-messages", 30): 30, key("donation-media", 30, "png"): 30})
    store.fail_with, store.fail_ops = "r2_InternalError", {"delete"}
    counts = run(store)
    assert (counts["eligible"], counts["deleted"], counts["delete_failed"]) == (2, 0, 2)
    assert len(store.objects) == 2


def test_the_cleanup_command_reports_counts_only(strict_scratch_db, env, monkeypatch, capsys):
    monkeypatch.setenv("HYPERCHAT_MEDIA_CLEANUP_HOLD", "false")
    orphan, kept = key("voice-messages", 30), key("donation-media", 30, "png")
    store = store_with({orphan: 30, kept: 30})
    reference(store.public_url(kept), "media_url")
    settings = Settings()
    assert asyncio.run(run_cleanup(settings, connection_factory(settings), dry_run=True, store=store)) == 0
    out = capsys.readouterr().out
    assert "abandoned uploads (dry run)" in out and "would delete 1" in out and store.deleted == []
    assert asyncio.run(run_cleanup(settings, connection_factory(settings), dry_run=False, store=store)) == 0
    out = capsys.readouterr().out
    assert "deleted 1" in out and store.deleted == [orphan]
    for secret in (orphan, kept, BASE, SLUG):
        assert secret not in out
    events = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    assert not events or all(SLUG not in json.dumps(e) for e in events)
    store.fail_with, store.fail_ops = "r2_InternalError", {"list"}
    assert asyncio.run(run_cleanup(settings, connection_factory(settings), dry_run=False, store=store)) == 1
    assert "failed before deleting anything (r2_InternalError)" in capsys.readouterr().err


def test_the_cleanup_command_skips_uploads_without_r2(strict_scratch_db, env, capsys):
    settings = Settings()
    assert not settings.r2_configured
    assert asyncio.run(run_cleanup(settings, connection_factory(settings), dry_run=True)) == 0
    assert "abandoned uploads: skipped (R2 not configured)" in capsys.readouterr().out


# ── checkout age guard against the sweep ────────────────────────────────────────

def test_checkout_stops_naming_an_upload_an_hour_before_the_sweep_may_delete_it():
    assert UPLOAD_RETENTION.total_seconds() * 1000 - UPLOAD_ATTACH_MAX_AGE_MS == HOUR * 1000


def test_an_upload_young_enough_for_checkout_is_never_swept_even_while_its_insert_is_open(env):
    young = key("voice-messages", 22.99)  # the oldest age checkout still accepts
    store = store_with({young: 22.99})
    reference("https://media.example.test/elsewhere")  # the creator exists
    with db() as conn:
        sid = conn.execute("SELECT id::text FROM public.streamers WHERE streamer_slug = %s", (SLUG,)).fetchone()[0]
    donation = make_donation(sid, 100, payment="pending")
    with fixture_db() as conn, conn.transaction():  # the insert's transaction is still open during the sweep
        conn.execute("UPDATE public.donations SET voice_message_url = %s WHERE id = %s",
                     (store.public_url(young), donation))
        counts = run(store)
    assert (counts["kept_too_new"], counts["deleted"]) == (1, 0) and young in store.objects


def test_a_donor_upload_named_after_the_scan_is_kept(env, monkeypatch):
    monkeypatch.setattr(maintenance, "RECHECK_CHUNK", 1)
    first, second = sorted((key("voice-messages", 30), key("voice-messages", 31)))
    store = store_with({first: 30, second: 31})
    delete = store.delete_upload

    async def delete_then_name_the_other(k):
        await delete(k)
        reference(store.public_url(second if k == first else first))

    store.delete_upload = delete_then_name_the_other
    counts = run(store)
    assert (counts["eligible"], counts["deleted"], counts["kept_referenced"]) == (1, 1, 1)
    assert len(store.objects) == 1


# ── unreferenced soundboard objects ─────────────────────────────────────────────

def sound(ext: str = "mp3") -> str:
    return f"soundboards/{SLUG}/{uuid.uuid4()}.{ext}"


def custom_slot(store, audio: str, image: str, *, visible: bool = False) -> None:
    with db() as conn:
        if conn.execute("SELECT 1 FROM public.streamers WHERE streamer_slug = %s", (SLUG,)).fetchone() is None:
            make_streamer(SLUG)
        conn.execute("INSERT INTO public.streamer_soundboard_slots (streamer_slug, source, display_name, audio_key, "
                     "audio_url, audio_duration_s, image_key, image_url, image_type, is_visible, order_index) "
                     "VALUES (%s, 'custom', 'S', %s, %s, 1, %s, %s, 'png', %s, %s)",
                     (SLUG, audio, store.public_url(audio), image, store.public_url(image), visible,
                      0 if visible else None))


def platform_slot(audio_url: str) -> None:
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.platform_soundboard_slots (display_name, audio_key, audio_url, "
                     "audio_duration_s, image_key, image_url, image_type, default_order_index) "
                     "VALUES ('P', 'authtest-d9-p', %s, 1, 'authtest-d9-i', 'https://other.example.test/i.png', "
                     "'png', 43)", (audio_url,))


def sweep(store, *, dry_run: bool = False, factory=None) -> dict:
    return asyncio.run(abandoned_soundboard(store, factory or connection_factory(Settings()), dry_run=dry_run,
                                            now=datetime.fromtimestamp(NOW, UTC)))


def test_the_sweep_keeps_everything_referenced_and_deletes_old_orphans(env):
    orphans = {sound(): 25, sound("png"): 90}
    young = {sound(): 23}
    shown, shown_img, hidden, hidden_img = sound(), sound("png"), sound(), sound("png")
    by_platform_url, sold, sold_elsewhere = sound(), sound(), sound()
    logo = sound("png")
    kept = {k: 99 for k in (shown, shown_img, hidden, hidden_img, by_platform_url, sold, sold_elsewhere, logo)}
    untouched = {"soundboards/odd.txt": 99, key("voice-messages", 99): 99, "hypersounds/boom.mp3": 99}
    store = store_with({**orphans, **young, **kept, **untouched})
    custom_slot(store, shown, shown_img, visible=True)
    custom_slot(store, hidden, hidden_img)
    platform_slot(store.public_url(by_platform_url))
    reference(store.public_url(sold), "hypersound_url")                          # a (future) custom-sound purchase
    reference("https://pub-legacy.r2.dev/" + sold_elsewhere, "hypersound_url")   # another host still protects it

    with fixture_db() as conn:  # no API writes this, but a creator image column naming a sound protects it too
        conn.execute("UPDATE public.streamers SET brand_logo_url = %s WHERE streamer_slug = %s",
                     (store.public_url(logo), SLUG))

    dry = sweep(store, dry_run=True)
    assert dry == {"scanned": 12, "kept_unrecognized": 1, "kept_too_new": 1, "kept_referenced": 8, "eligible": 2,
                   "eligible_bytes": 2, "deleted": 0, "delete_failed": 0, "listing_capped": 0,
                   "referenced_missing": 0, "blocked": 0}
    assert store.deleted == []
    done = sweep(store)
    assert (done["deleted"], done["delete_failed"], done["blocked"]) == (2, 0, 0)
    assert sorted(store.deleted) == sorted(orphans)
    assert set(store.objects) == {*young, *kept, *untouched}
    assert sweep(store)["eligible"] == 0


def test_the_sweep_deletes_nothing_when_database_and_bucket_do_not_match(env):
    orphan = sound()
    store = store_with({orphan: 30})
    counts = sweep(store)  # no slot names this bucket: wrong, restored or not yet loaded database
    assert (counts["eligible"], counts["blocked"], counts["deleted"]) == (1, 1, 0)
    audio, image = sound(), sound("png")
    store.seed_object(audio, age_seconds=99 * HOUR)
    custom_slot(store, audio, image)  # the image the slot names is not in the bucket
    counts = sweep(store)
    assert (counts["referenced_missing"], counts["blocked"], counts["deleted"]) == (1, 1, 0)
    assert store.deleted == []


def board_with_orphans(count: int = 1) -> tuple:
    audio, image = sound(), sound("png")
    orphans = sorted(sound() for _ in range(count))
    store = store_with({audio: 99, image: 99, **{k: 30 for k in orphans}})
    custom_slot(store, audio, image)
    return store, orphans


def test_a_sound_named_after_the_scan_is_kept(env, monkeypatch):
    monkeypatch.setattr(maintenance, "RECHECK_CHUNK", 1)
    store, (first, second) = board_with_orphans(2)
    delete = store.delete_object

    async def delete_then_sell_the_other(k):
        await delete(k)
        reference(store.public_url(second), "hypersound_url")

    store.delete_object = delete_then_sell_the_other
    counts = sweep(store)
    assert (counts["eligible"], counts["deleted"], counts["kept_referenced"]) == (1, 1, 3)
    assert store.deleted == [first] and second in store.objects


def test_a_failed_recheck_or_delete_keeps_the_object_and_is_counted(env):
    store, _orphans = board_with_orphans()
    real, calls = connection_factory(Settings()), []

    @asynccontextmanager
    async def breaks_on_recheck():
        calls.append(1)
        if len(calls) > 2:  # slot URLs, candidates, then the per-object recheck
            raise RuntimeError("database unavailable")
        async with real() as conn:
            yield conn

    counts = sweep(store, factory=breaks_on_recheck)
    assert (counts["deleted"], counts["delete_failed"]) == (0, 1) and store.deleted == []
    store.fail_with, store.fail_ops = "r2_InternalError", {"delete"}
    assert sweep(store)["delete_failed"] == 1


def test_a_failed_soundboard_listing_deletes_nothing(env):
    store, _orphans = board_with_orphans()
    store.fail_with, store.fail_ops = "r2_InternalError", {"list"}
    with pytest.raises(StorageError):
        sweep(store)
    assert store.deleted == []


def test_the_command_only_reports_sounds_until_this_bucket_is_named(strict_scratch_db, env, monkeypatch, capsys):
    store, (orphan,) = board_with_orphans()
    upload_orphan = key("voice-messages", 30)
    store.seed_object(upload_orphan, age_seconds=30 * HOUR)
    monkeypatch.setenv("HYPERCHAT_R2_BUCKET", "hyperchat-test-media")

    def command(**env_vars) -> str:
        for name, value in env_vars.items():
            monkeypatch.setenv(name, value)
        settings = Settings()
        assert asyncio.run(run_cleanup(settings, connection_factory(settings), dry_run=False, store=store)) == 0
        return capsys.readouterr().out

    out = command(HYPERCHAT_MEDIA_CLEANUP_HOLD="true",
                  HYPERCHAT_SOUNDBOARD_CLEANUP_DELETE_BUCKET="hyperchat-test-media")
    assert "media cleanup: HELD" in out and store.deleted == []  # donor uploads are held too
    out = command(HYPERCHAT_MEDIA_CLEANUP_HOLD="false", HYPERCHAT_SOUNDBOARD_CLEANUP_DELETE_BUCKET="")
    assert "soundboard cleanup (report only, deletion not enabled)" in out and "eligible 1" in out
    assert store.deleted == [upload_orphan]  # donor uploads as before
    command(HYPERCHAT_SOUNDBOARD_CLEANUP_DELETE_BUCKET="hyperchat-other-media")
    assert orphan in store.objects
    out = command(HYPERCHAT_SOUNDBOARD_CLEANUP_DELETE_BUCKET="hyperchat-test-media")
    assert "soundboard cleanup (done)" in out and orphan not in store.objects
    for secret in (orphan, BASE, SLUG):
        assert secret not in out


def test_a_failed_donor_recheck_keeps_the_uploads(env):
    orphan = key("voice-messages", 30)
    store = store_with({orphan: 30})
    real, calls = connection_factory(Settings()), []

    @asynccontextmanager
    async def breaks_on_recheck():
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("database unavailable")
        async with real() as conn:
            yield conn

    counts = run(store, factory=breaks_on_recheck)
    assert (counts["deleted"], counts["delete_failed"]) == (0, 1) and orphan in store.objects


def test_media_cleanup_is_held_unless_explicitly_released(strict_scratch_db, env, monkeypatch, capsys):
    monkeypatch.delenv("HYPERCHAT_MEDIA_CLEANUP_HOLD", raising=False)
    orphan = key("voice-messages", 30)
    store = store_with({orphan: 30})
    settings = Settings()
    assert settings.media_cleanup_hold is True
    assert asyncio.run(run_cleanup(settings, connection_factory(settings), dry_run=False, store=store)) == 0
    assert "media cleanup: HELD" in capsys.readouterr().out and store.deleted == []
