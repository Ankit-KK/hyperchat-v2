"""Preview, dashboard media and OBS signing end to end on PostgreSQL (real app; R2 replaced by the in-memory store)."""

import asyncio
import secrets

import pytest
from pydantic import SecretStr

from app.audio.silence import silent_mp3
from app.security.media_ids import MediaIds
from app.storage.memory import InMemoryObjectStore
from tests.integration import (ORIGIN, db, make_donation, make_streamer, requires_db, update_streamer)
from tests.obs.test_obs_db import obs_token, played, queued
from tests.soundboard.test_soundboard_api import browser, creator, custom_row, other_creator

pytestmark = requires_db
BASE = "https://media.example.test"
IDS = MediaIds(SecretStr("TEST-ONLY-media-ids"))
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
    ids, state.hypersounds.ids = state.hypersounds.ids, IDS
    yield app
    state.hypersounds.ids = ids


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


# ── anonymous preview: exactly what checkout sells ──────────────────────────
def buyer(app, slug: str, *, hypersounds: bool = True, board: bool = True) -> str:
    sid, _ = creator(app, slug, enabled=board)  # board: the Custom Soundboard is usable
    update_streamer(sid, hypersound_enabled=hypersounds)
    return sid


def on_board(slug: str, name: str, *, order: int, hidden: bool = False) -> None:
    """A platform slot for the library sound `name`; optionally hidden by this creator."""
    with db() as conn:
        platform = conn.execute(
            "INSERT INTO public.platform_soundboard_slots (display_name, audio_key, audio_url, audio_duration_s, "
            "image_key, image_url, image_type, default_order_index) VALUES (%s, %s, %s, 2, %s, %s, 'png', %s) "
            "RETURNING id::text",
            (name, f"hypersounds/{name}.mp3", f"{BASE}/hypersounds/{name}.mp3", f"authtest-thumbs/{name}.png",
             f"{BASE}/hypersound-thumbs/{name}.png", order)).fetchone()[0]
        if hidden:
            conn.execute("INSERT INTO public.streamer_soundboard_slots (streamer_slug, platform_slot_id, source, "
                         "is_visible) VALUES (%s, %s, 'platform', false)", (slug, platform))


def test_a_buyable_sound_gets_one_short_lived_url_and_lists_keep_identifiers(media):
    slug = "authtest-media-prev"
    buyer(media, slug)
    [horn] = library(media, "authtest-prev")
    on_board(slug, "authtest-prev", order=0)
    listed = media.get(f"/api/v1/public/streamers/{slug}/soundboard")
    assert IDS.sound_id("hypersounds/authtest-prev.mp3") in listed.text
    assert horn not in listed.text and SIGNATURE not in listed.text
    r = play(media, slug, horn)
    assert r.status_code == 200, r.text
    assert r.json()["expires_in"] == 120 and SIGNATURE in r.json()["url"] and r.json()["url"] != horn
    assert r.headers["cache-control"] == "no-store"
    no_signature_in_logs(media)


def test_with_a_usable_board_only_what_it_shows_can_be_previewed(media):
    slug = "authtest-media-board"
    buyer(media, slug)
    shown, hidden, off = library(media, "authtest-shown", "authtest-hidden", "authtest-off")
    on_board(slug, "authtest-shown", order=0)
    on_board(slug, "authtest-hidden", order=1, hidden=True)
    own = custom(media, slug, order=5)  # a custom sound is not sold yet, so it is not previewed either
    assert play(media, slug, shown).status_code == 200
    for url in (hidden, off, own, f"{BASE}/hypersounds/Nope.mp3", f"{shown}?x=1", "https://evil.example/a.mp3"):
        assert play(media, slug, url).status_code == 404, url
    assert play(media, "authtest-media-nobody", shown).status_code == 404


def test_without_a_usable_board_the_library_is_previewable_and_hypersounds_off_means_nothing(media):
    slug = "authtest-media-noboard"
    sid = buyer(media, slug, board=False)
    [horn] = library(media, "authtest-lib")
    assert play(media, slug, horn).status_code == 200
    update_streamer(sid, hypersound_enabled=False)
    assert play(media, slug, horn).status_code == 404


@pytest.mark.parametrize("board", [True, False])
def test_preview_allows_exactly_the_checkout_set(media, board):
    """The same function decides both (library.buyable_sounds): compare it with what /play answers."""
    from app.soundboard.library import buyable_sounds

    slug = f"authtest-media-same{int(board)}"
    buyer(media, slug, board=board)
    urls = library(media, "authtest-a", "authtest-b", "authtest-c")
    on_board(slug, "authtest-a", order=0)
    on_board(slug, "authtest-b", order=1, hidden=True)
    state = media.app_state
    async def checkout_set():
        row = await state.public.donation_creator(slug)
        return set(await buyable_sounds(row, state.hypersounds, state.public.repo))

    sold = media.portal.call(checkout_set)  # on the app's own event loop (its database pool)
    assert {u for u in urls if play(media, slug, u).status_code == 200} == sold & set(urls)
    assert sold & set(urls) == ({urls[0]} if board else set(urls))


def test_a_slot_stored_unencoded_still_previews_and_signs_the_encoded_object(media):
    slug = "authtest-media-spaces"
    buyer(media, slug)
    [encoded] = library(media, "authtest-Jett Revive me")
    literal = f"{BASE}/hypersounds/authtest-Jett Revive me.mp3"
    with db() as conn:
        conn.execute(
            "INSERT INTO public.platform_soundboard_slots (display_name, audio_key, audio_url, audio_duration_s, "
            "image_key, image_url, image_type, default_order_index) VALUES ('J', 'hypersounds/authtest-Jett Revive "
            "me.mp3', %s, 2, 'authtest-thumbs/j.png', %s, 'png', 0)", (literal, f"{BASE}/hypersound-thumbs/j.png"))
    for url in (literal, encoded):
        r = play(media, slug, url)
        assert r.status_code == 200 and "authtest-Jett%20Revive%20me.mp3?" in r.json()["url"], (url, r.text)


def test_only_a_trusted_origin_and_origin_alone_grants_nothing(media):
    slug = "authtest-media-origin"
    buyer(media, slug)
    [horn, off] = library(media, "authtest-origin", "authtest-originoff")
    on_board(slug, "authtest-origin", order=0)
    assert play(media, slug, horn, headers={}).status_code == 403
    assert play(media, slug, horn, headers={"origin": "https://evil.example"}).status_code == 403
    assert play(media, slug, off).status_code == 404  # trusted origin, not on the board


def test_bulk_retrieval_is_limited_by_distinct_sounds(media, monkeypatch):
    from app.soundboard import playback
    monkeypatch.setattr(playback, "IP_DISTINCT", ("test:distinct-" + secrets.token_hex(4), 2, 3600))
    slug = "authtest-media-bulk"
    buyer(media, slug, board=False)
    urls = library(media, "authtest-b1", "authtest-b2", "authtest-b3")
    assert [play(media, slug, u).status_code for u in urls[:2]] == [200, 200]
    assert play(media, slug, urls[0]).status_code == 200  # a repeat is not a new sound
    r = play(media, slug, urls[2])
    assert r.status_code == 429, r.text


def test_requests_are_limited_per_ip(media, monkeypatch):
    from app.soundboard import playback
    monkeypatch.setattr(playback, "IP_MINUTE", ("test:minute-" + secrets.token_hex(4), 2, 60))
    slug = "authtest-media-rate"
    buyer(media, slug, board=False)
    [horn] = library(media, "authtest-rate")
    assert [play(media, slug, horn).status_code for _ in range(3)] == [200, 200, 429]


def test_a_used_up_creator_budget_does_not_switch_previews_off_for_other_addresses(media, monkeypatch):
    from app.routers import public
    from app.soundboard import playback
    run = secrets.token_hex(4)
    monkeypatch.setattr(playback, "CREATOR", ("test:creator-" + run, 2, 600))
    monkeypatch.setattr(playback, "CREATOR_BUSY", ("test:busy-" + run, 1, 600))
    slug = "authtest-media-busy"
    buyer(media, slug, board=False)
    [horn] = library(media, "authtest-busy")

    def from_ip(address):
        monkeypatch.setattr(public, "client_ip", lambda request: address)
        return play(media, slug, horn).status_code

    assert [from_ip("192.0.2.1") for _ in range(4)] == [200, 200, 200, 429]  # budget of 2, then its own 1
    assert [from_ip("192.0.2.2") for _ in range(2)] == [200, 429]
    refused = [r for r in media.app_state.log_capture.records if "test:busy-" + run in r]
    assert refused and all("192.0.2." in r for r in refused)


def test_signing_unavailable_fails_closed(media):
    slug = "authtest-media-closed"
    buyer(media, slug, board=False)
    [horn] = library(media, "authtest-closed")
    media.store.can_sign = False
    r = play(media, slug, horn)
    assert r.status_code == 503 and horn not in r.text, r.text
    media.store.can_sign, media.store.fail_with, media.store.fail_ops = True, "r2_boom", {"sign"}
    assert play(media, slug, horn).status_code == 503


def play_id(app, slug: str, sound_id: str):
    return app.post(f"/api/v1/public/streamers/{slug}/sounds/play", json={"sound_id": sound_id}, headers=ORIGIN)


def test_a_sound_id_previews_exactly_the_sounds_marked_buyable(media):
    slug = "authtest-media-ids"
    buyer(media, slug)
    library(media, "authtest-idshown", "authtest-idhidden", "authtest-idoff")
    on_board(slug, "authtest-idshown", order=0)
    on_board(slug, "authtest-idhidden", order=1, hidden=True)
    own = custom(media, slug, order=5).removeprefix(f"{BASE}/")
    sounds = media.get(f"/api/v1/public/streamers/{slug}/soundboard").json()["sounds"]
    ids = [IDS.sound_id(k) for k in ("hypersounds/authtest-idshown.mp3", "hypersounds/authtest-idhidden.mp3", own)]
    mine = [s for s in sounds if s["sound_id"] in ids]
    assert [s["buyable"] for s in mine] == [True, False]
    assert [play_id(media, slug, s["sound_id"]).status_code for s in mine] == [200, 404]
    shown = play_id(media, slug, IDS.sound_id("hypersounds/authtest-idshown.mp3"))
    assert shown.json()["expires_in"] == 120 and "authtest-idshown.mp3?" in shown.json()["url"]
    for refused in (IDS.sound_id("hypersounds/authtest-idhidden.mp3"), IDS.sound_id("hypersounds/authtest-idoff.mp3"),
                    "0" * 32, "x"):
        assert play_id(media, slug, refused).status_code == 404


def test_one_sound_named_in_two_ways_counts_once(media, monkeypatch):
    from app.soundboard import playback
    monkeypatch.setattr(playback, "IP_DISTINCT", ("test:distinct-" + secrets.token_hex(4), 1, 3600))
    slug = "authtest-media-twoways"
    buyer(media, slug, board=False)
    first, second = library(media, "authtest-w1", "authtest-w2")
    assert play(media, slug, first).status_code == 200
    assert play_id(media, slug, IDS.sound_id("hypersounds/authtest-w1.mp3")).status_code == 200
    assert play(media, slug, second).status_code == 429


@pytest.mark.parametrize("body", [{}, {"sound_id": None}, {"sound_id": ""},
                                  {"sound_id": "a", "sound_url": f"{BASE}/hypersounds/a.mp3"}])
def test_a_preview_names_exactly_one_sound(media, body):
    r = media.post("/api/v1/public/streamers/authtest-media-any/sounds/play", json=body, headers=ORIGIN)
    assert r.status_code == 422


def test_a_creator_previews_a_slot_by_its_id_and_never_another_creators(media):
    slug, other = "authtest-media-slot", "authtest-media-slot2"
    _, h = creator(media, slug)
    other_creator(media, other)
    custom(media, slug, visible=False)
    custom(media, other)
    with db() as conn:
        rows = dict(conn.execute("SELECT streamer_slug, id::text FROM public.streamer_soundboard_slots "
                                 "WHERE source = 'custom' AND streamer_slug = ANY(%s)", ([slug, other],)).fetchall())

    def ask(body):
        return media.post(f"{S}/{slug}/soundboard/play", json=body, headers=h)

    r = ask({"slot_id": rows[slug]})
    assert r.status_code == 200 and f"/soundboards/{slug}/" in r.json()["url"], r.text
    assert [ask({"slot_id": x}).status_code for x in (rows[other], "x", "0" * 36)] == [404] * 3
    assert ask({"slot_id": rows[slug], "sound_url": f"{BASE}/hypersounds/a.mp3"}).status_code == 422
    assert ask({}).status_code == 422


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
    assert BASE not in listed.text and SIGNATURE not in listed.text  # neither the stored address nor a signed one
    [row] = listed.json()["donations"]
    assert (row["has_voice"], row["has_media"], row["has_hypersound"]) == (True, True, False)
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


def test_donation_media_signs_the_creators_own_soundboard_audio_and_no_one_elses(media):
    slug, other = "authtest-media-sbd", "authtest-media-sbd2"
    sid, h = creator(media, slug)
    make_streamer(other)
    did = make_donation(sid, 100, moderation="approved", message=None)
    name = "0f8fad5b-d9cb-469f-a165-70867728950e.mp3"
    for owner, signed in ((slug, True), (other, False)):
        with db() as conn:
            conn.execute("UPDATE public.donations SET hypersound_url = %s WHERE id = %s",
                         (f"{BASE}/soundboards/{owner}/{name}", did))
        url = media.post(f"{S}/{slug}/donations/{did}/media", headers=h).json()["hypersound_url"]
        assert (url is not None and SIGNATURE in url) if signed else url is None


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
    assert "media-src 'self' https://acct.r2.cloudflarestorage.com/;" in csp and BASE not in csp


def test_the_silent_file_is_static_and_needs_neither_token_nor_storage(media):
    slug = "authtest-media-silence"
    sid = make_streamer(slug)
    token = obs_token(sid)
    session = media.get("/api/v1/obs/session", headers={"x-obs-token": token}).json()
    assert session["silence_url"] == "/obs/silence.mp3"  # no expiry: a stream may run for days
    media.store.can_sign = False
    r = media.get("/obs/silence.mp3")
    assert r.status_code == 200 and r.headers["content-type"] == "audio/mpeg" and r.content == silent_mp3()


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


def test_sound_thumbnails_are_signed_in_every_list_and_no_list_carries_a_sound_address(media):
    slug = "authtest-media-thumbs"
    sid, h = creator(media, slug)
    media.app_state.public.store = media.store
    key = f"soundboards/{slug}/22222222-2222-2222-2222-222222222222"
    audio, image = media.store.public_url(f"{key}.mp3"), media.store.public_url(f"{key}.png")
    row = custom_row(slug, audio_key=f"{key}.mp3", audio_url=audio, image_key=f"{key}.png", image_url=image,
                     visible=True, order=0)
    [sound] = [s for s in media.get(f"/api/v1/public/streamers/{slug}/soundboard").json()["sounds"] if s["id"] == row]
    assert SIGNATURE in sound["thumb_url"] and sound["audio_url"] == "stored"
    [slot] = media.get(f"{S}/{slug}/soundboard").json()["active"]
    assert SIGNATURE in slot["image_url"] and slot["audio_url"] == "stored"
    media.store.seed_library("hypersounds/Horn.mp3")
    media.store.seed_library("hypersound-thumbs/Horn.gif")
    media.app_state.hypersounds._cached = None
    [item] = media.get("/api/v1/public/hypersounds").json()["sounds"]
    assert SIGNATURE in item["thumb_url"] and item["audio_url"] == "stored"
