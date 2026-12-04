"""Preview, dashboard media and OBS signing end to end on PostgreSQL (real app; R2 replaced by the in-memory store)."""

import secrets

import pytest

from app.storage.memory import InMemoryObjectStore
from tests.integration import (ORIGIN, db, make_donation, make_streamer, requires_db, update_streamer)
from tests.obs.test_obs_db import obs_token, played, queued
from tests.soundboard.test_soundboard_api import browser, creator, custom_row

pytestmark = requires_db
BASE = "https://media.example.test"
S = "/api/v1/dashboard/streamers"
SIGNATURE = "X-Amz-Signature"


@pytest.fixture
def media(app, strict_scratch_db):
    store = InMemoryObjectStore(public_base=BASE)
    with db() as conn:  # every test shares the test client's address: no counter may leak between tests or runs
        conn.execute("DELETE FROM public.rate_limits WHERE endpoint LIKE 'media:%' OR endpoint LIKE 'test:%'")
    state = app.app_state
    state.playback.store = state.hypersounds.store = state.soundboard.store = state.obs.store = store
    state.obs.public_base = BASE
    app.store = store
    yield app


def library(app, *names: str) -> list[str]:
    for name in names:
        app.store.seed_library(f"hypersounds/{name}.mp3")
    app.app_state.hypersounds._cached = None
    return [app.store.public_url(f"hypersounds/{name}.mp3") for name in names]


def custom(app, slug: str, visible: bool = True, order: int = 0) -> str:
    key = f"soundboards/{slug}/{secrets.token_hex(4)}-0000-0000-0000-000000000000.mp3"
    url = app.store.public_url(key)
    custom_row(slug, audio_key=key, audio_url=url, visible=visible, order=order if visible else None)
    return url


def play(app, slug: str, url: str, headers=ORIGIN):
    return app.post(f"/api/v1/public/streamers/{slug}/sounds/play", json={"sound_url": url}, headers=headers)


def no_signature_in_logs(app):
    assert not any(SIGNATURE in r for r in app.app_state.log_capture.records)


# ── anonymous preview ───────────────────────────────────────────────────────
def test_a_visible_sound_gets_one_short_lived_url_and_the_lists_keep_identifiers(media):
    slug = "authtest-media-prev"
    sid, _ = creator(media, slug)
    url = custom(media, slug)
    listed = media.get(f"/api/v1/public/streamers/{slug}/soundboard")
    assert url in listed.text and SIGNATURE not in listed.text
    r = play(media, slug, url)
    assert r.status_code == 200, r.text
    assert r.json()["expires_in"] == 120 and SIGNATURE in r.json()["url"] and r.json()["url"] != url
    assert r.headers["cache-control"] == "no-store"
    no_signature_in_logs(media)


def test_hidden_foreign_disabled_and_unknown_sounds_are_refused(media):
    slug, other = "authtest-media-hidden", "authtest-media-other"
    sid, _ = creator(media, slug)
    hidden = custom(media, slug, visible=False)
    make_streamer(other)
    theirs = custom(media, other)
    [horn] = library(media, "Air Horn")
    for url in (hidden, theirs, f"{BASE}/hypersounds/Nope.mp3", f"{horn}?x=1", "https://evil.example/a.mp3"):
        assert play(media, slug, url).status_code == 404, url
    update_streamer(sid, hypersound_enabled=True)
    assert play(media, slug, horn).status_code == 200  # a library sound, hypersounds on
    update_streamer(sid, hypersound_enabled=False)
    assert play(media, slug, horn).status_code == 404
    assert play(media, "authtest-media-nobody", horn).status_code == 404


def test_a_platform_sound_the_creator_hid_cannot_be_previewed_even_from_the_library(media):
    slug = "authtest-media-plat"
    sid, _ = creator(media, slug)
    update_streamer(sid, hypersound_enabled=True)
    [horn, bell] = library(media, "Horn", "Bell")
    with db() as conn:
        platform = conn.execute(
            "INSERT INTO public.platform_soundboard_slots (display_name, audio_key, audio_url, audio_duration_s, "
            "image_key, image_url, image_type, default_order_index) VALUES ('Horn', 'authtest-hypersounds/h.mp3', %s, 2, "
            "'authtest-hypersound-thumbs/h.png', %s, 'png', 0) RETURNING id::text",
            (horn, f"{BASE}/hypersound-thumbs/h.png")).fetchone()[0]
    assert play(media, slug, horn).status_code == 200
    with db() as conn:
        conn.execute("DELETE FROM public.streamer_soundboard_slots WHERE streamer_slug = %s", (slug,))
        conn.execute("INSERT INTO public.streamer_soundboard_slots (streamer_slug, platform_slot_id, source, "
                     "is_visible) VALUES (%s, %s, 'platform', false)", (slug, platform))
    assert play(media, slug, horn).status_code == 404
    assert play(media, slug, bell).status_code == 200


def test_a_hidden_platform_slot_stored_under_another_base_still_hides_the_library_sound(media):
    slug = "authtest-media-oldbase"
    sid, _ = creator(media, slug)
    update_streamer(sid, hypersound_enabled=True)
    [horn] = library(media, "Air Horn")
    with db() as conn:
        platform = conn.execute(
            "INSERT INTO public.platform_soundboard_slots (display_name, audio_key, audio_url, audio_duration_s, "
            "image_key, image_url, image_type, default_order_index) VALUES ('Horn', 'authtest-hypersounds/o.mp3', "
            "'https://pub-old.r2.dev/hypersounds/Air%20Horn.mp3', 2, 'authtest-hypersound-thumbs/o.png', "
            "'https://pub-old.r2.dev/hypersound-thumbs/o.png', 'png', 1) RETURNING id::text").fetchone()[0]
        conn.execute("INSERT INTO public.streamer_soundboard_slots (streamer_slug, platform_slot_id, source, "
                     "is_visible) VALUES (%s, %s, 'platform', false)", (slug, platform))
    assert play(media, slug, horn).status_code == 404


def test_only_a_trusted_origin_and_origin_alone_grants_nothing(media):
    slug = "authtest-media-origin"
    sid, _ = creator(media, slug)
    url = custom(media, slug)
    assert play(media, slug, url, headers={}).status_code == 403
    assert play(media, slug, url, headers={"origin": "https://evil.example"}).status_code == 403
    assert play(media, slug, custom(media, slug, visible=False)).status_code == 404  # trusted origin, no access


def test_bulk_retrieval_is_limited_by_distinct_sounds(media, monkeypatch):
    from app.soundboard import playback
    monkeypatch.setattr(playback, "IP_DISTINCT", ("test:distinct-" + secrets.token_hex(4), 2, 3600))
    slug = "authtest-media-bulk"
    sid, _ = creator(media, slug)
    urls = [custom(media, slug, order=i) for i in range(3)]
    assert [play(media, slug, u).status_code for u in urls[:2]] == [200, 200]
    assert play(media, slug, urls[0]).status_code == 200  # a repeat is not a new sound
    r = play(media, slug, urls[2])
    assert r.status_code == 429, r.text


def test_requests_are_limited_per_ip(media, monkeypatch):
    from app.soundboard import playback
    monkeypatch.setattr(playback, "IP_MINUTE", ("test:minute-" + secrets.token_hex(4), 2, 60))
    slug = "authtest-media-rate"
    sid, _ = creator(media, slug)
    url = custom(media, slug)
    assert [play(media, slug, url).status_code for _ in range(3)] == [200, 200, 429]


def test_signing_unavailable_fails_closed(media):
    slug = "authtest-media-closed"
    sid, _ = creator(media, slug)
    url = custom(media, slug)
    media.store.can_sign = False
    r = play(media, slug, url)
    assert r.status_code == 503 and url not in r.text, r.text
    media.store.can_sign, media.store.fail_with, media.store.fail_ops = True, "r2_boom", {"sign"}
    assert play(media, slug, url).status_code == 503


def test_a_board_row_pointing_at_other_protected_media_is_never_signed(media):
    slug, other = "authtest-media-class", "authtest-media-class2"
    sid, h = creator(media, slug)
    for key in (f"voice-messages/{slug}_1800000000000_{'a' * 32}.webm",
                f"soundboards/{other}/11111111-1111-1111-1111-111111111111.mp3", "system/silence.mp3"):
        url = media.store.public_url(key)
        row = custom_row(slug, audio_key=key, audio_url=url, visible=False)
        with db() as conn:
            conn.execute("UPDATE public.streamer_soundboard_slots SET is_visible = true, order_index = 0 WHERE id = %s",
                         (row,))
        assert play(media, slug, url).status_code == 404, key
        assert media.post(f"{S}/{slug}/soundboard/play", json={"sound_url": url}, headers=h).status_code == 404, key
        with db() as conn:
            conn.execute("DELETE FROM public.streamer_soundboard_slots WHERE id = %s", (row,))


# ── creator preview and donation media ──────────────────────────────────────
def test_a_creator_previews_own_sounds_also_hidden_ones_and_nobody_else_does(media):
    slug = "authtest-media-own"
    sid, h = creator(media, slug)
    hidden = custom(media, slug, visible=False)
    r = media.post(f"{S}/{slug}/soundboard/play", json={"sound_url": hidden}, headers=h)
    assert r.status_code == 200 and SIGNATURE in r.json()["url"], r.text
    assert r.headers["cache-control"] == "no-store"
    assert media.post(f"{S}/{slug}/soundboard/play", json={"sound_url": f"{BASE}/hypersounds/x.mp3"},
                      headers=h).status_code == 404
    assert media.post(f"{S}/{slug}/soundboard/play", json={"sound_url": hidden}, headers=ORIGIN).status_code == 403
    stranger, sh, _ = browser(media)
    assert stranger.post(f"{S}/{slug}/soundboard/play", json={"sound_url": hidden}, headers=sh).status_code == 403
    no_signature_in_logs(media)


def test_donation_media_is_signed_only_for_that_creators_paid_donation(media):
    slug, other = "authtest-media-don", "authtest-media-don2"
    sid, h = creator(media, slug)
    other_sid = make_streamer(other)
    did = make_donation(sid, 100, moderation="approved")
    voice = f"{BASE}/voice-messages/{slug}_1800000000000_{'a' * 32}.webm"
    image = f"{BASE}/donation-media/{slug}_1800000000000_{'b' * 32}.gif"
    foreign = f"{BASE}/donation-media/{other}_1800000000000_{'b' * 32}.gif"
    with db() as conn:
        conn.execute("UPDATE public.donations SET voice_message_url = %s, media_url = %s WHERE id = %s",
                     (voice, image, did))
    r = media.post(f"{S}/{slug}/donations/{did}/media", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert SIGNATURE in body["voice_url"] and SIGNATURE in body["media_url"] and body["tts_url"] is None
    listed = media.get(f"{S}/{slug}/donations")
    assert voice in listed.text and SIGNATURE not in listed.text  # the list never issues
    with db() as conn:
        conn.execute("UPDATE public.donations SET media_url = %s WHERE id = %s", (foreign, did))
    assert media.post(f"{S}/{slug}/donations/{did}/media", headers=h).json()["media_url"] is None
    theirs = make_donation(other_sid, 100)
    assert media.post(f"{S}/{slug}/donations/{theirs}/media", headers=h).status_code == 404
    assert media.post(f"{S}/{slug}/donations/not-a-uuid/media", headers=h).status_code == 404
    unpaid = make_donation(sid, 100, payment="pending")
    assert media.post(f"{S}/{slug}/donations/{unpaid}/media", headers=h).status_code == 404
    stranger, sh, _ = browser(media)
    assert stranger.post(f"{S}/{slug}/donations/{did}/media", headers=sh).status_code == 403
    no_signature_in_logs(media)


# ── OBS ─────────────────────────────────────────────────────────────────────
def claim(app, token):
    return app.post("/api/v1/obs/audio/claim", headers={"x-obs-token": token})


def test_obs_gets_signed_urls_and_a_refused_item_does_not_block_the_queue(media):
    slug = "authtest-media-obs"
    sid = make_streamer(slug)
    token = obs_token(sid)
    bad = queued(sid, minutes_ago=5, url="https://evil.example/x.mp3")
    good = queued(sid, minutes_ago=1)
    r = claim(media, token)
    assert r.status_code == 200 and r.json()["donation_id"] == good, r.text
    assert SIGNATURE in r.json()["audio_url"] and played(bad) is not None
    third = queued(sid, minutes_ago=0.5)
    nxt = media.get("/api/v1/obs/audio/next", params={"token": token}, follow_redirects=False)
    assert nxt.status_code == 302 and SIGNATURE in nxt.headers["location"] and played(third) is not None
    no_signature_in_logs(media)
    with db() as conn:
        assert SIGNATURE not in str(conn.execute("SELECT * FROM public.donations WHERE streamer_id = %s",
                                                 (sid,)).fetchall())
        assert SIGNATURE not in str(conn.execute("SELECT * FROM public.realtime_outbox WHERE streamer_id = %s",
                                                 (sid,)).fetchall())


@pytest.mark.parametrize("broken", ["no_credential", "signer_error"])
def test_obs_signing_failure_is_503_and_consumes_nothing(media, broken):
    slug = "authtest-media-obsfail"
    sid = make_streamer(slug)
    token = obs_token(sid)
    did = queued(sid)
    if broken == "no_credential":
        media.store.can_sign = False
    else:
        media.store.fail_with, media.store.fail_ops = "r2_boom", {"sign"}
    r = claim(media, token)
    assert r.status_code == 503 and SIGNATURE not in r.text, r.text
    assert played(did) is None
    media.store.can_sign, media.store.fail_with = True, None
    assert claim(media, token).json()["donation_id"] == did


def test_the_player_may_load_media_from_the_signed_endpoint(media, monkeypatch):
    settings = media.app_state.settings
    monkeypatch.setattr(settings, "r2_public_base_url", BASE)
    monkeypatch.setattr(settings, "r2_endpoint", "https://acct.r2.cloudflarestorage.com")
    csp = media.get("/obs/player").headers["content-security-policy"]
    assert "media-src https://acct.r2.cloudflarestorage.com/;" in csp and BASE not in csp


def test_public_pictures_are_signed_without_registration_and_stay_the_same_url_for_a_while(media):
    slug = "authtest-media-pics"
    sid, h = creator(media, slug)
    logo = f"{BASE}/creator-assets/{sid}/logo/{'a' * 64}.webp"
    background = "/assets/streamers/x/background.png"  # a legacy path: not our object, untouched
    update_streamer(sid, brand_logo_url=logo, background_url=background)
    media.app_state.public.store = media.store
    first = media.get(f"/api/v1/public/streamers/{slug}").json()
    assert SIGNATURE in first["brand_logo_url"] and "X-Amz-Expires=86400" in first["brand_logo_url"]
    assert first["background_url"] == background
    assert media.get(f"/api/v1/public/streamers/{slug}").json()["brand_logo_url"] == first["brand_logo_url"]
    listed = media.get("/api/v1/public/streamers", params={"q": slug}).json()["creators"][0]
    assert listed["brand_logo_url"] == first["brand_logo_url"]
    with db() as conn:  # the stored value is untouched
        assert conn.execute("SELECT brand_logo_url FROM public.streamers WHERE id = %s", (sid,)).fetchone()[0] == logo
    media.store.can_sign = False
    media.store.signed_images.clear()
    assert media.get(f"/api/v1/public/streamers/{slug}").json()["brand_logo_url"] is None  # never the identifier
    no_signature_in_logs(media)


def test_sound_thumbnails_are_signed_in_every_list_and_audio_never_is(media):
    slug = "authtest-media-thumbs"
    sid, h = creator(media, slug)
    media.app_state.public.store = media.store
    key = f"soundboards/{slug}/22222222-2222-2222-2222-222222222222"
    audio, image = media.store.public_url(f"{key}.mp3"), media.store.public_url(f"{key}.png")
    custom_row(slug, audio_key=f"{key}.mp3", audio_url=audio, image_key=f"{key}.png", image_url=image, visible=True,
               order=0)
    [sound] = [s for s in media.get(f"/api/v1/public/streamers/{slug}/soundboard").json()["sounds"]
               if s["audio_url"] == audio]
    assert SIGNATURE in sound["thumb_url"] and SIGNATURE not in sound["audio_url"]
    [slot] = media.get(f"{S}/{slug}/soundboard").json()["active"]
    assert SIGNATURE in slot["image_url"] and slot["audio_url"] == audio
    media.store.seed_library("hypersounds/Horn.mp3")
    media.store.seed_library("hypersound-thumbs/Horn.gif")
    media.app_state.hypersounds._cached = None
    [item] = media.get("/api/v1/public/hypersounds").json()["sounds"]
    assert SIGNATURE in item["thumb_url"] and SIGNATURE not in item["audio_url"]
