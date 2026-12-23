"""Migration 0144, step 1 (record only): which link was issued to whom, and what each approval's audit row says about it.
Nothing is refused in this step, and no failure of the recording stops a link or an approval."""

import asyncio
import logging

import psycopg
import pytest

from app.storage.memory import InMemoryObjectStore
from tests.integration import csrf_headers, db, fixture_db, login, make_donation, new_browser, requires_db
from tests.soundboard.test_soundboard_api import browser, creator

pytestmark = requires_db
BASE = "https://media.example.test"
S = "/api/v1/dashboard/streamers"
SIGNATURE = "X-Amz-Signature"


@pytest.fixture
def media(app, strict_scratch_db):
    store = InMemoryObjectStore(public_base=BASE)
    with db() as conn:
        conn.execute("DELETE FROM public.rate_limits WHERE endpoint LIKE 'media:%'")
    app.app_state.playback.store = app.app_state.playback.review.store = store
    app.store = store
    yield app


def put(app, key: str, data: bytes = b"one") -> str:
    """The object `key` with `data` in the store; its stored URL."""
    app.store.objects.pop(key, None)
    asyncio.run(app.store.put_object(key, data, content_type="application/octet-stream"))
    return app.store.public_url(key)


def upload(app, slug: str, kind: str = "voice", data: bytes = b"one", mark: str = "a") -> str:
    name = {"voice": ("voice-messages", "webm"), "picture": ("donation-media", "gif")}[kind]
    return put(app, f"{name[0]}/{slug}_1800000000000_{mark * 32}.{name[1]}", data)


def donation(sid: str, moderation: str = "pending", **columns) -> str:
    did = make_donation(sid, 100, moderation=moderation)
    set_columns(did, **columns)
    return did


def set_columns(did: str, **columns) -> None:
    with fixture_db() as conn:
        for name, value in columns.items():
            conn.execute(f"UPDATE public.donations SET {name} = %s WHERE id = %s", (value, did))


def open_media(app, slug: str, did: str, headers: dict):
    return app.post(f"{S}/{slug}/donations/{did}/media", headers=headers)


def act(app, slug: str, did: str, headers: dict, action: str = "approve"):
    r = app.post(f"{S}/{slug}/donations/{did}/moderation", json={"action": action}, headers=headers)
    assert r.status_code == 200, r.text  # step 1 never refuses
    return r


def issued(did: str) -> list[dict]:
    with db() as conn:
        cur = conn.execute("SELECT id::text, streamer_id::text, kind, url_sha256, fingerprint, user_id::text, "
                           "session_id::text FROM public.donation_media_links_issued WHERE donation_id = %s "
                           "ORDER BY issued_at", (did,))
        cols = [c.name for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def evidence(did: str):
    """The newest audit row's media_evidence."""
    with db() as conn:
        return conn.execute("SELECT media_evidence FROM public.moderation_actions WHERE donation_id = %s "
                            "ORDER BY created_at DESC LIMIT 1", (did,)).fetchone()[0]


def result(did: str, kind: str = "voice") -> str:
    return evidence(did)["files"][kind]["result"]


def age(did: str, interval: str) -> None:
    """The donation's link records, made that much older (fixture, as the owner: no role may change one)."""
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.donation_media_links_issued DISABLE TRIGGER donation_media_links_issued_append_only")
        conn.execute("UPDATE public.donation_media_links_issued SET issued_at = issued_at - %s::interval "
                     "WHERE donation_id = %s", (interval, did))
        conn.execute("ALTER TABLE public.donation_media_links_issued ENABLE TRIGGER donation_media_links_issued_append_only")


# ── the record of an issued link ────────────────────────────────────────────
def test_an_issued_link_is_recorded_without_the_link_or_the_address(media):
    slug = "authtest-rev-rec"
    sid, h = creator(media, slug)
    did = donation(sid, voice_message_url=upload(media, slug))
    assert SIGNATURE in open_media(media, slug, did, h).json()["voice_url"]
    [r] = issued(did)
    with fixture_db() as conn:  # no runtime role but the sign-in one reads sessions (0118)
        user, session = conn.execute("SELECT s.user_id::text, s.id::text FROM public.sessions s JOIN public.streamers c "
                                     "ON c.user_id = s.user_id WHERE c.id = %s", (sid,)).fetchone()
        whole = str(conn.execute("SELECT * FROM public.donation_media_links_issued WHERE donation_id = %s",
                                 (did,)).fetchall())
    assert (r["streamer_id"], r["kind"], r["user_id"], r["session_id"]) == (sid, "voice", user, session)
    assert "voice-messages" not in whole and "http" not in whole and slug not in whole


def test_approving_after_opening_names_the_record_and_the_session(media):
    slug = "authtest-rev-ok"
    sid, h = creator(media, slug)
    did = donation(sid, voice_message_url=upload(media, slug))
    open_media(media, slug, did, h)
    act(media, slug, did, h)
    [r] = issued(did)
    assert evidence(did) == {"session_id": r["session_id"],
                             "files": {"voice": {"result": "link_issued", "link_id": r["id"]}}}


@pytest.mark.parametrize("kind", ["voice", "picture", "hypersound", "ai_audio"])
def test_every_kind_of_file_counts_only_once_it_was_opened(media, kind):
    slug = f"authtest-rev-{kind.replace('_', '')}"
    sid, h = creator(media, slug)
    opened, closed = donation(sid), donation(sid)
    for did in (opened, closed):
        if kind in ("voice", "picture"):
            column = "voice_message_url" if kind == "voice" else "media_url"
            set_columns(did, **{column: upload(media, slug, kind)})
        elif kind == "hypersound":
            media.store.seed_library("hypersounds/authtest-rev.mp3")
            set_columns(did, hypersound_url=media.store.public_url("hypersounds/authtest-rev.mp3"))
        else:
            ai(did)
            set_columns(did, tts_audio_url=put(media, f"tts-audio/{sid}/{did}-{'c' * 32}.mp3"))
    open_media(media, slug, opened, h)
    for did, want in ((opened, "link_issued"), (closed, "review_required")):
        act(media, slug, did, h)
        assert result(did, kind) == want, kind


def ai(did: str) -> None:
    with fixture_db() as conn:
        conn.execute("UPDATE public.donations SET ai_kind = 'sfx', ai_prompt = 'a horn', ai_seconds = 5 WHERE id = %s",
                     (did,))


# ── what does not count ─────────────────────────────────────────────────────
def test_another_persons_another_sessions_and_another_donations_link_do_not_count(media):
    slug = "authtest-rev-who"
    sid, h = creator(media, slug)
    url = upload(media, slug)
    first, second, third = (donation(sid, voice_message_url=url) for _ in range(3))
    admin, admin_headers, _ = browser(media, role="admin")
    assert open_media(admin, slug, first, admin_headers).status_code == 200
    act(media, slug, first, h)
    assert result(first) == "review_required"  # opened by an administrator, approved by the owner

    with fixture_db() as conn:
        email = conn.execute("SELECT u.email::text FROM public.users u JOIN public.streamers c ON c.user_id = u.id "
                             "WHERE c.id = %s", (sid,)).fetchone()[0]
    again = new_browser(media)
    signed = login(again, email)
    assert signed.status_code == 200, signed.text
    assert open_media(again, slug, second, csrf_headers(signed)).status_code == 200
    act(media, slug, second, h)
    assert result(second) == "review_required"  # the same account in another session

    act(media, slug, third, h)
    assert result(third) == "review_required"  # the same file, opened on the other donations only


@pytest.mark.parametrize("ago, want", [("29 minutes 30 seconds", "link_issued"), ("30 minutes 1 second", "review_required")])
def test_a_link_counts_for_thirty_minutes(media, ago, want):
    slug = "authtest-rev-age"
    sid, h = creator(media, slug)
    did = donation(sid, voice_message_url=upload(media, slug))
    open_media(media, slug, did, h)
    age(did, ago)
    act(media, slug, did, h)
    assert result(did) == want


@pytest.mark.parametrize("change", ["address", "content", "same_size_content"])
def test_a_changed_file_invalidates_the_earlier_link(media, change):
    slug = "authtest-rev-chg"
    sid, h = creator(media, slug)
    did = donation(sid, voice_message_url=upload(media, slug, data=b"one"))
    open_media(media, slug, did, h)
    if change == "address":
        set_columns(did, voice_message_url=upload(media, slug, data=b"one", mark="d"))
    else:
        upload(media, slug, data=b"longer" if change == "content" else b"two")  # the same name
    act(media, slug, did, h)
    assert result(did) == "review_required"
    assert open_media(media, slug, did, h).status_code == 200


def test_a_file_changed_between_the_check_and_the_lock_does_not_count(media):
    """The storage is asked before the donation is locked: the address is compared again under the lock."""
    slug = "authtest-rev-race"
    sid, h = creator(media, slug)
    did = donation(sid, voice_message_url=upload(media, slug))
    open_media(media, slug, did, h)
    review = media.app_state.playback.review
    original = review.look

    async def look(*args, **kwargs):
        seen = await original(*args, **kwargs)
        set_columns(did, voice_message_url=media.store.public_url(f"voice-messages/{slug}_1800000000000_{'e' * 32}.webm"))
        return seen
    review.look = look
    try:
        act(media, slug, did, h)
    finally:
        del review.look
    assert result(did) == "review_required"


def test_a_missing_an_unreachable_and_a_foreign_file_are_recorded_apart(media):
    slug = "authtest-rev-gone"
    sid, h = creator(media, slug)
    url = upload(media, slug)
    for want in ("missing", "temporarily_unavailable", "not_servable"):
        did = donation(sid, voice_message_url=url)
        open_media(media, slug, did, h)  # opened while it was there: that does not help
        if want == "missing":
            media.store.objects.clear()
        elif want == "temporarily_unavailable":
            media.store.fail_with, media.store.fail_ops = "r2_down", {"head"}
        else:
            set_columns(did, voice_message_url="https://evil.example/a.webm")
        act(media, slug, did, h)
        assert result(did) == want
        media.store.fail_with = None
        upload(media, slug)


# ── AI sounds, text, several files ──────────────────────────────────────────
def test_an_ai_sound_without_audio_is_prompt_only_and_never_a_link(media):
    slug = "authtest-rev-ai"
    sid, h = creator(media, slug)
    did = donation(sid)
    ai(did)
    open_media(media, slug, did, h)
    act(media, slug, did, h)
    assert issued(did) == [] and evidence(did)["files"] == {"ai_audio": {"result": "prompt_only"}}


def test_a_text_donation_needs_nothing_and_its_speech_is_not_recorded(media):
    slug = "authtest-rev-text"
    sid, h = creator(media, slug)
    did = donation(sid)
    set_columns(did, tts_audio_url=put(media, f"tts-audio/{sid}/{did}-{'c' * 32}.mp3"))
    assert open_media(media, slug, did, h).json()["tts_url"]
    act(media, slug, did, h)
    assert issued(did) == [] and evidence(did) == {}


def test_all_links_at_once_are_no_record_for_any_of_several_files(media):
    slug = "authtest-rev-two"
    sid, h = creator(media, slug)
    did = donation(sid, voice_message_url=upload(media, slug), media_url=upload(media, slug, "picture"))
    body = open_media(media, slug, did, h).json()
    assert body["voice_url"] and body["media_url"]
    act(media, slug, did, h)
    assert issued(did) == []
    assert {k: v["result"] for k, v in evidence(did)["files"].items()} == dict.fromkeys(("voice", "picture"),
                                                                                       "review_required")


# ── bots, automatic approval, the other actions ─────────────────────────────
def test_a_bot_approval_is_marked_dashboard_only_even_after_a_link_was_opened(media):
    from app.dashboard.repository import BotActor
    slug = "authtest-rev-bot"
    sid, h = creator(media, slug)
    with fixture_db() as conn:
        moderator = conn.execute("INSERT INTO public.streamers_moderators (streamer_id, telegram_user_id, mod_name) "
                                 "VALUES (%s, '4242', 'Mod') RETURNING id::text", (sid,)).fetchone()[0]
    voice, prompt, text = donation(sid, voice_message_url=upload(media, slug)), donation(sid), donation(sid)
    ai(prompt)
    open_media(media, slug, voice, h)
    repo = media.app_state.dashboard.repo

    async def approve(did):
        return await repo.moderate(sid, did, "approve", actor_user_id=None, actor_label="Mod", notes=None,
                                   bot=BotActor("telegram", moderator, "4242"))
    for did in (voice, prompt, text):
        media.portal.call(approve, did)
    only = {"result": "dashboard_only"}
    assert evidence(voice) == {"session_id": None, "files": {"voice": only}}
    assert evidence(prompt)["files"] == {"ai_audio": only} and evidence(text) == {}


def test_the_other_actions_and_an_automatic_approval_say_nothing_about_a_review(media):
    slug = "authtest-rev-none"
    sid, h = creator(media, slug)
    for action in ("reject", "hide_message", "ban_donor"):
        did = donation(sid, voice_message_url=upload(media, slug))
        media.store.fail_with = "r2_down"  # they never ask the storage
        act(media, slug, did, h, action)
        media.store.fail_with = None
        assert evidence(did) is None, action
    auto = donation(sid, moderation="auto_approved", voice_message_url=upload(media, slug))
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.moderation_actions WHERE donation_id = %s",
                            (auto,)).fetchone() == (0,)
    assert issued(auto) == []


# ── the recording never gets in the way ─────────────────────────────────────
@pytest.mark.parametrize("broken", ["storage", "record"])
def test_a_link_is_given_even_when_it_cannot_be_recorded(media, broken):
    slug = "authtest-rev-fail"
    sid, h = creator(media, slug)
    did = donation(sid, voice_message_url=upload(media, slug))
    review = media.app_state.playback.review
    if broken == "storage":
        media.store.fail_with, media.store.fail_ops = "r2_down", {"head"}
    else:
        async def boom(*args):
            raise RuntimeError("no database")
        review._insert = boom
    try:
        assert SIGNATURE in open_media(media, slug, did, h).json()["voice_url"]
    finally:
        review.__dict__.pop("_insert", None)
    assert issued(did) == []
    assert any("media_link_not_recorded" in r for r in media.app_state.log_capture.records)


def test_an_approval_survives_a_failing_check(media, monkeypatch):
    """The check's own SQL fails inside the approval's transaction: only its savepoint is lost."""
    from app.dashboard import media_review
    slug = "authtest-rev-boom"
    sid, h = creator(media, slug)
    did = donation(sid, voice_message_url=upload(media, slug))
    open_media(media, slug, did, h)
    monkeypatch.setattr(media_review, "_FIND", "SELECT 1/0")
    assert act(media, slug, did, h).json()["new_status"] == "approved"
    assert evidence(did) is None
    assert any("media_review_not_evaluated" in r for r in media.app_state.log_capture.records)


def test_a_would_be_refusal_is_logged_with_its_reason_and_no_address(media):
    slug = "authtest-rev-log"
    sid, h = creator(media, slug)
    did = donation(sid, voice_message_url=upload(media, slug))
    act(media, slug, did, h)
    lines = [r for r in media.app_state.log_capture.records if "media_review_would_refuse" in r]
    assert len(lines) == 1 and "review_required" in lines[0] and did in lines[0]
    assert "voice-messages" not in lines[0] and logging.getLevelName(logging.INFO) in lines[0]


# ── the table ───────────────────────────────────────────────────────────────
INSERT = ("INSERT INTO public.donation_media_links_issued (donation_id, streamer_id, kind, url_sha256, fingerprint, "
          "user_id, session_id) VALUES (gen_random_uuid(), gen_random_uuid(), %s, repeat('a', 64), repeat('b', 64), "
          "gen_random_uuid(), gen_random_uuid())")


WRITES = ("UPDATE public.donation_media_links_issued SET issued_at = now()",
          "DELETE FROM public.donation_media_links_issued", "TRUNCATE public.donation_media_links_issued")


def test_only_the_api_adds_records_and_nobody_changes_or_deletes_one(app):
    """No foreign keys either: the ids in INSERT name no donation, creator, account or session."""
    with db() as conn:
        conn.execute(INSERT, ("voice",))
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(INSERT, ("reviewed",))
    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_readonly"):
        for sql, params in (*((w, None) for w in WRITES), *(() if role == "hyperchat_app" else ((INSERT, ("voice",)),))):
            with db(role) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SET default_transaction_read_only = off")  # the privilege refuses, not readonly's default
                conn.execute(sql, params)
    for sql in WRITES:  # append-only for the schema owner too
        with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
            conn.execute(sql)
