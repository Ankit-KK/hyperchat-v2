"""Migration 0047: AI sound effects and AI music inside the HyperSound option, through PostgreSQL. Checkout stores the
request in its own columns (never a message), completion auto-approves it, the prompt shows on the creator's dashboard
and in admin (hidden once moderation blocked it) but never in a stream payload, and the database refuses rows the API
would never write. Synthetic rows only (the env fixture's cleanup removes them)."""

import asyncio
import secrets

import psycopg
import pytest

from app.admin.repository import AdminRepository
from app.cli import connection_factory
from app.core.config import Settings
from app.dashboard.repository import DashboardRepository
from app.realtime.payloads import RealtimeRepository, now_playing
from tests.integration import db, fixture_db, make_streamer, requires_db, update_streamer
from tests.payments.test_payments_db import checkout, client, rz_env, webhook  # noqa: F401 (fixtures)

pytestmark = requires_db
SECRET = "a very private ai prompt"


def factory():
    return connection_factory(Settings())


def paid_ai(client, slug: str, kind: str, amount: int) -> str:  # noqa: F811
    out = checkout(client, slug, amount=amount, ai_kind=kind, ai_prompt=SECRET)
    payment = client.fake.captured(out["razorpay_order_id"], amount * 100)
    assert webhook(client, "payment.captured", out, payment.id, amount * 100,
                   event_id="authtest-ai-" + secrets.token_hex(4)).json() == {"status": "completed"}
    with db() as conn:
        return conn.execute("SELECT id::text FROM public.donations WHERE order_id = %s",
                            (out["order_id"],)).fetchone()[0]


@pytest.mark.parametrize("kind, amount, seconds", [("sfx", 60, 5), ("music", 200, 10)])
def test_an_ai_request_is_paid_auto_approved_and_kept_out_of_stream_payloads(client, kind, amount, seconds):  # noqa: F811
    slug = f"authtest-ai-{kind}"
    sid = make_streamer(slug)
    update_streamer(sid, text_approval_required=True, voice_approval_required=True, media_approval_required=True)
    did = paid_ai(client, slug, kind, amount)
    with db() as conn:
        row = conn.execute("SELECT payment_status, moderation_status, message, ai_kind, ai_prompt, ai_seconds "
                           "FROM public.donations WHERE id = %s", (did,)).fetchone()
        jobs = conn.execute("SELECT count(*) FROM public.jobs WHERE kind = 'donation_audio' AND dedupe_key = %s",
                            (did,)).fetchone()[0]
    # always auto-approved, whatever the per-mode switches (they are all on here), and its audio is queued
    assert row == ("success", "auto_approved", None, kind, SECRET, seconds) and jobs == 1
    stream = asyncio.run(RealtimeRepository(factory()).donation(did, sid))  # the realtime and OBS payload source
    assert stream["ai_kind"] == kind and "ai_prompt" not in stream
    assert SECRET not in str(now_playing(stream, "tts", None))


def test_the_dashboard_and_admin_show_the_prompt_and_hide_it_once_moderation_blocked_it(client):  # noqa: F811
    slug = "authtest-ai-dash"
    sid = make_streamer(slug)
    did = paid_ai(client, slug, "sfx", 60)

    def shown():
        [mine] = [d for d in asyncio.run(DashboardRepository(factory()).donations(
            sid, statuses=None, limit=50, after=None)) if d["donation_id"] == did]
        [admin] = [d for d in asyncio.run(AdminRepository(factory()).list_donations(
            streamer_slug=slug, limit=50, after=None)) if d["donation_id"] == did]
        assert mine["has_hypersound"] is False and admin["has_hypersound"] is False  # a stored file only: this is ai_kind
        return (mine["ai_kind"], mine["ai_prompt"], mine["ai_blocked"]), (admin["ai_prompt"], admin["ai_blocked"])
    assert shown() == (("sfx", SECRET, False), (SECRET, False))
    with fixture_db() as conn:  # what the audio job records when the prompt fails moderation
        conn.execute("INSERT INTO public.tts_moderation_audit (donation_id, streamer_id, supporter_identity_hash, "
                     "blocked, source, moderation_version, normalization_version) VALUES (%s, %s, 'h', true, 'sfx', "
                     "'1', '1')", (did, sid))
    assert shown() == (("sfx", None, True), (None, True))  # "blocked by moderation", the prompt hidden
    with db() as conn:  # still paid and approved: the alert played silence
        assert conn.execute("SELECT moderation_status FROM public.donations WHERE id = %s",
                            (did,)).fetchone()[0] == "auto_approved"


def _insert(sid: str, **cols) -> None:
    base = {"streamer_id": sid, "order_id": "authtest-ai-" + secrets.token_hex(6), "donor_name": "Chk", "amount": 100,
            "currency": "INR", "amount_inr": 100, "payment_status": "pending", "moderation_status": "pending",
            **cols}
    with fixture_db() as conn:
        conn.execute(f"INSERT INTO public.donations ({', '.join(base)}) VALUES ({', '.join(['%s'] * len(base))})",
                     list(base.values()))


@pytest.mark.parametrize("cols", [
    {"ai_kind": "sfx", "ai_prompt": "boom", "ai_seconds": 5, "message": "hello"},           # never a message
    {"ai_kind": "sfx", "ai_prompt": "boom", "ai_seconds": 5,
     "hypersound_url": "https://x.example/hypersounds/a.mp3"},                              # nor a second attachment
    {"ai_kind": "music", "ai_prompt": "beat", "ai_seconds": 10, "media_url": "https://x.example/m.png"},
    {"ai_kind": "sfx", "ai_prompt": "boom", "ai_seconds": 2},                              # 3-10 s
    {"ai_kind": "sfx", "ai_prompt": "boom", "ai_seconds": 11},
    {"ai_kind": "music", "ai_prompt": "beat", "ai_seconds": 4},                            # 5-30 s
    {"ai_kind": "music", "ai_prompt": "beat", "ai_seconds": 31},
    {"ai_kind": "sfx", "ai_seconds": 5},                                                   # all set or all NULL
    {"ai_prompt": "boom"},
    {"ai_kind": "sfx", "ai_prompt": "boom"},
    {"ai_seconds": 5},
    {"ai_kind": "sfx", "ai_prompt": "", "ai_seconds": 5},
    {"ai_kind": "sfx", "ai_prompt": "x" * 501, "ai_seconds": 5},
    {"ai_kind": "speech", "ai_prompt": "boom", "ai_seconds": 5},
])
def test_the_database_refuses_an_ai_row_the_api_would_never_write(client, cols):  # noqa: F811
    sid = make_streamer("authtest-ai-chk")
    with pytest.raises(psycopg.errors.CheckViolation, match="donations_ai_request"):
        _insert(sid, **cols)
    _insert(sid, ai_kind="sfx", ai_prompt="boom", ai_seconds=10, message="")  # '' is no message (as 0046)
    _insert(sid, ai_kind="music", ai_prompt="x" * 500, ai_seconds=30)


@pytest.mark.parametrize("column, value", [("ai_sfx_min_amount_inr", 49), ("ai_music_min_amount_inr", 149),
                                           ("ai_sfx_min_amount_inr", 10_001), ("ai_sfx_seconds", 2),
                                           ("ai_sfx_seconds", 11), ("ai_music_seconds", 4), ("ai_music_seconds", 31)])
def test_the_creators_ai_settings_hold_their_limits_in_the_database(client, column, value):  # noqa: F811
    sid = make_streamer("authtest-ai-set")
    with pytest.raises(psycopg.errors.CheckViolation):
        update_streamer(sid, **{column: value})
    update_streamer(sid, ai_sfx_min_amount_inr=50, ai_music_min_amount_inr=150, ai_sfx_seconds=3, ai_music_seconds=30)


@pytest.mark.parametrize("kind, amount", [("sfx", 60), ("music", 200)])
def test_a_banned_names_ai_sound_is_held_until_a_moderator_approves_it(client, kind, amount):  # noqa: F811
    """Owner 2026-11-29 (#203, audit run-5 NV5-7) with 0047: AI sounds are always auto-approved, except for a name this
    creator banned. The donation stays pending, uncredited and with no audio job (nothing is generated or played);
    a moderator's approval then queues its audio."""
    from tests.payments.test_payments_db import _ban, _jobs
    slug = f"authtest-ai-ban-{kind}"
    sid = make_streamer(slug)
    _ban(sid, "RAVI")  # bans compare lower(name): the checkout name is "Ravi"
    out = checkout(client, slug, amount=amount, ai_kind=kind, ai_prompt=SECRET)
    payment = client.fake.captured(out["razorpay_order_id"], amount * 100)
    assert webhook(client, "payment.captured", out, payment.id, amount * 100,
                   event_id="authtest-ai-ban-" + secrets.token_hex(4)).json() == {"status": "completed"}
    with db() as conn:
        did, status, approved = conn.execute("SELECT id::text, moderation_status, approved_at IS NOT NULL FROM "
                                             "public.donations WHERE order_id = %s", (out["order_id"],)).fetchone()
        credited = conn.execute("SELECT count(*) FROM public.streamer_donator_totals WHERE streamer_id = %s",
                                (sid,)).fetchone()[0]
    assert (status, approved, credited) == ("pending", False, 0)
    assert "donation_audio" not in _jobs(out["order_id"])
    step = asyncio.run(DashboardRepository(factory()).moderate(sid, did, "approve", actor_user_id=None,
                                                               actor_label="Dashboard", notes=None))
    assert step is not None and "donation_audio" in _jobs(out["order_id"])


def test_of_two_racing_ai_orders_the_one_made_first_plays_and_the_later_one_waits_for_it(client):  # noqa: F811
    """Security audit run-6 (rejected as security, a real bug): both checkouts pass the pre-check before either is
    paid, then both are paid and both audio jobs are queued. The job backstop counts only the requests made before its
    own: the first request plays (it was silenced before), the later one retries while the first is in flight and
    plays once it is done."""
    from types import SimpleNamespace

    from app.audio.handlers import DonationAudioHandler
    from app.audio.repository import AudioRepository
    from app.jobs.retry import Waiting

    slug = "authtest-ai-race"
    make_streamer(slug)
    first, second = (checkout(client, slug, amount=60, ai_kind="sfx", ai_prompt=SECRET) for _ in range(2))
    for out in (first, second):
        payment = client.fake.captured(out["razorpay_order_id"], 6000)
        assert webhook(client, "payment.captured", out, payment.id, 6000,
                       event_id="authtest-ai-race-" + secrets.token_hex(4)).json() == {"status": "completed"}
    repo = AudioRepository(factory())
    handler = SimpleNamespace(repo=repo)  # _ai_limit reads only self.repo
    with db() as conn:
        ids = [conn.execute("SELECT id::text FROM public.donations WHERE order_id = %s", (o["order_id"],)).fetchone()[0]
               for o in (first, second)]
    rows = [asyncio.run(repo.donation_context(i)) for i in ids]
    assert asyncio.run(DonationAudioHandler._ai_limit(handler, rows[0], "sfx")) is None  # plays, never silenced
    with pytest.raises(Waiting, match="ai_in_flight"):  # the first one's job is still queued
        asyncio.run(DonationAudioHandler._ai_limit(handler, rows[1], "sfx"))
    with fixture_db() as conn:  # the first one's audio job finishes
        conn.execute("UPDATE public.jobs SET status = 'succeeded', completed_at = now() WHERE kind = 'donation_audio' AND dedupe_key = %s",
                     (ids[0],))
    assert asyncio.run(DonationAudioHandler._ai_limit(handler, rows[1], "sfx")) is None
