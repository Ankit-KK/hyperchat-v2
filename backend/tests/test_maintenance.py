"""Cleanup tooling against a scratch database only (it deletes rows it did not create)."""

import asyncio
import json

from app.cli import connection_factory, main
from app.core.config import Settings
from app.maintenance import cleanup
from tests.integration import DOMAIN, fixture_db, make_streamer, make_user, requires_db

pytestmark = requires_db


def _seed() -> dict[str, list[str]]:
    """One expired and one live row per table; returns {table: [expired_marker, live_marker]}."""
    uid = make_user("cleanup" + DOMAIN)
    with fixture_db() as conn:  # historical rows (e.g. invitations accepted long ago): no API role writes those
        def ins(sql, *params):
            return conn.execute(sql, params).fetchone()[0]

        sessions = [
            ins("INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, absolute_expires_at, "
                "revoked_at) VALUES (%s, 'authtest-s1', 'x', now() + interval '1 day', now() + interval '20 days', "
                "now() - interval '8 days') RETURNING token_hash", uid),
            ins("INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, absolute_expires_at) "
                "VALUES (%s, 'authtest-s2', 'x', now() - interval '9 days', now() + interval '20 days') "
                "RETURNING token_hash", uid),
            ins("INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, absolute_expires_at, "
                "revoked_at) VALUES (%s, 'authtest-s3', 'x', now() + interval '1 day', now() + interval '20 days', "
                "now() - interval '1 day') RETURNING token_hash", uid),  # recently revoked: kept (grace period)
            ins("INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, absolute_expires_at) "
                "VALUES (%s, 'authtest-s4', 'x', now() + interval '1 day', now() + interval '20 days') "
                "RETURNING token_hash", uid),
        ]
        resets = [
            ins("INSERT INTO public.password_reset_tokens (user_id, token_hash, expires_at) VALUES "
                "(%s, 'authtest-r1', now() - interval '2 days') RETURNING token_hash", uid),
            ins("INSERT INTO public.password_reset_tokens (user_id, token_hash, expires_at) VALUES "
                "(%s, 'authtest-r2', now() + interval '1 hour') RETURNING token_hash", uid),
        ]
        nonces = [
            ins("INSERT INTO public.request_nonces (nonce, expires_at) VALUES ('authtest-n1', now() - interval '1 second') "
                "RETURNING nonce"),
            ins("INSERT INTO public.request_nonces (nonce, expires_at) VALUES ('authtest-n2', now() + interval '1 hour') "
                "RETURNING nonce"),
        ]
        limits = [
            ins("INSERT INTO public.rate_limits (ip_address, endpoint, window_start) VALUES "
                "('authtest-ip', 'auth:cleanup-old', now() - interval '2 days') RETURNING endpoint"),
            ins("INSERT INTO public.rate_limits (ip_address, endpoint, window_start) VALUES "
                "('authtest-ip', 'auth:cleanup-new', now()) RETURNING endpoint"),
        ]
        invites = [
            ins("INSERT INTO public.user_invites (email, token_hash, expires_at) VALUES "
                "('old-invite' || %s, 'authtest-i1', now() - interval '31 days') RETURNING token_hash", DOMAIN),
            ins("INSERT INTO public.user_invites (email, token_hash, expires_at, revoked_at) VALUES "
                "('revoked-invite' || %s, 'authtest-i2', now() + interval '1 day', now() - interval '31 days') "
                "RETURNING token_hash", DOMAIN),
            ins("INSERT INTO public.user_invites (email, token_hash, expires_at, accepted_at) VALUES "
                "('accepted-invite' || %s, 'authtest-i3', now() - interval '90 days', now() - interval '91 days') "
                "RETURNING token_hash", DOMAIN),  # accepted: kept as an audit record
            ins("INSERT INTO public.user_invites (email, token_hash, expires_at) VALUES "
                "('recent-invite' || %s, 'authtest-i4', now() - interval '1 day') RETURNING token_hash", DOMAIN),
        ]
        # Phase 8: finished jobs older than 30 days go; recent or still active jobs stay. The jobs' dedupe keys
        # start with "authtest-" (removed by the shared cleanup too).
        for key, status, age in (("authtest-j1", "succeeded", 31), ("authtest-j2", "failed", 40),
                                 ("authtest-j3", "succeeded", 1), ("authtest-j4", "queued", 60)):
            conn.execute("INSERT INTO public.jobs (kind, dedupe_key, payload, status, max_attempts, completed_at, "
                         "created_at) VALUES ('donation_audio', %s, '{}'::jsonb, %s, 4, "
                         "CASE WHEN %s <> 'queued' THEN now() - make_interval(days => %s) END, "
                         "now() - make_interval(days => %s))", (key, status, status, age, age))
        # TTS moderation audit: 90 days.
        for marker, age in (("authtest-a1", 91), ("authtest-a2", 89)):
            conn.execute("INSERT INTO public.tts_moderation_audit (supporter_identity_hash, blocked, rule_id, "
                         "moderation_version, normalization_version, created_at) VALUES (%s, true, 'x', 'v', 'v', "
                         "now() - make_interval(days => %s))", (marker, age))
        # Phase 9: finished realtime outbox rows older than 7 days go; recent or still pending rows stay (the rows
        # go with their synthetic creator in the shared cleanup).
        sid = make_streamer("authtest-cleanup-rt")
        for status, age in (("published", 8), ("skipped", 9), ("failed", 1), ("pending", 10)):
            conn.execute("INSERT INTO public.realtime_outbox (streamer_id, channel, event, status, last_error, "
                         "created_at) VALUES (%s, 'settings', 'settings-updated', %s, %s, "
                         "now() - make_interval(days => %s))", (sid, status, f"authtest-o-{status}", age))
        # Phase 11: bot buttons a week after they expired, delivery records after 30 days.
        did = conn.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, amount_inr) "
                           "VALUES (%s, 'authtest-cleanup-bot', 'D', 1, 1) RETURNING id", (sid,)).fetchone()[0]
        for table, short_id, days in (("telegram_callback_mapping", "authtest-cb-old", 8),
                                      ("telegram_callback_mapping", "authtest-cb-new", 1),
                                      ("discord_callback_mapping", "authtest-dcb-old", 8)):
            conn.execute(f"INSERT INTO public.{table} (short_id, donation_id, streamer_id, action_type, expires_at) "
                         "VALUES (%s, %s, %s, 'approve', now() - make_interval(days => %s))", (short_id, did, sid, days))
        for target, days in (("authtest-n-old", 31), ("authtest-n-new", 2)):
            conn.execute("INSERT INTO public.moderator_notifications (donation_id, streamer_id, platform, target_kind, "
                         "target_id, created_at) VALUES (%s, %s, 'telegram', 'dm', %s, now() - make_interval(days => %s))",
                         (did, sid, target, days))
        # Phase 7: Razorpay order -> donation lookups after 30 days (legacy cleanup-order-lookup).
        for order, days in (("order_authtestOld", 31), ("order_authtestNew", 29)):
            conn.execute("INSERT INTO public.order_lookup (razorpay_order_id, order_id, donation_id, created_at) "
                         "VALUES (%s, %s, %s, now() - make_interval(days => %s))", (order, order, did, days))
    # KYC PR3: Didit webhook receipts after 90 days (only the database writes them; the API's role cannot).
    with fixture_db() as conn:
        for event_id, days in (("authtest-kyc-old", 91), ("authtest-kyc-new", 89)):
            conn.execute("INSERT INTO public.kyc_webhook_events (event_id, webhook_type, outcome, received_at) "
                         "VALUES (%s, 'status.updated', 'applied', now() - make_interval(days => %s))", (event_id, days))
    # Migration 0051: verification links a day after they expired; unconfirmed applications 7 days after submission
    # (a confirmed one of any age stays). The owner writes the account link (the runtime roles cannot mint one).
    uid = make_user("cleanup-ev" + DOMAIN)
    with fixture_db() as conn:
        for marker, expired in (("a" * 64, "2 days"), ("b" * 64, "1 hour")):
            conn.execute("INSERT INTO public.user_email_tokens (user_id, token_hash, expires_at, created_at) "
                         "VALUES (%s, %s, now() - %s::interval, now() - %s::interval - interval '1 hour')",
                         (uid, marker, expired, expired))
        signups = {}
        for name, age, confirmed in (("cleanup-signup-old", "8 days", False), ("cleanup-signup-new", "2 days", False),
                                     ("cleanup-signup-done", "30 days", True)):
            signups[name] = conn.execute(
                "INSERT INTO public.user_signups (name, email, mobile_number, created_at, email_confirmed_at) "
                "VALUES ('C', %s, '12345678', now() - %s::interval, CASE WHEN %s THEN now() END) RETURNING id",
                (name + DOMAIN, age, confirmed)).fetchone()[0]
        for marker, expires in (("c" * 64, "- interval '2 days'"), ("d" * 64, "+ interval '30 minutes'")):
            conn.execute(f"INSERT INTO public.signup_confirm_tokens (signup_id, token_hash, expires_at) "
                         f"VALUES (%s, %s, now() {expires})", (signups["cleanup-signup-new"], marker))
    return {"sessions": sessions, "resets": resets, "nonces": nonces, "limits": limits, "invites": invites}


def _left() -> dict[str, set[str]]:
    with fixture_db() as conn:
        q = lambda sql: {r[0] for r in conn.execute(sql)}  # noqa: E731
        return {
            "sessions": q("SELECT token_hash FROM public.sessions WHERE token_hash LIKE 'authtest-%'"),
            "resets": q("SELECT token_hash FROM public.password_reset_tokens WHERE token_hash LIKE 'authtest-%'"),
            "nonces": q("SELECT nonce FROM public.request_nonces WHERE nonce LIKE 'authtest-%'"),
            "limits": q("SELECT endpoint FROM public.rate_limits WHERE endpoint LIKE 'auth:cleanup-%'"),
            "invites": q("SELECT token_hash FROM public.user_invites WHERE token_hash LIKE 'authtest-%'"),
            "jobs": q("SELECT dedupe_key FROM public.jobs WHERE dedupe_key LIKE 'authtest-j%'"),
            "audit": q("SELECT supporter_identity_hash FROM public.tts_moderation_audit "
                       "WHERE supporter_identity_hash LIKE 'authtest-a%'"),
            "outbox": q("SELECT last_error FROM public.realtime_outbox WHERE last_error LIKE 'authtest-o-%'"),
            "callbacks": q("SELECT short_id FROM public.telegram_callback_mapping WHERE short_id LIKE 'authtest-%' "
                           "UNION ALL SELECT short_id FROM public.discord_callback_mapping WHERE short_id LIKE 'authtest-%'"),
            "notifications": q("SELECT target_id FROM public.moderator_notifications WHERE target_id LIKE 'authtest-%'"),
            "lookups": q("SELECT razorpay_order_id FROM public.order_lookup WHERE razorpay_order_id LIKE 'order_authtest%'"),
            "kyc": q("SELECT event_id FROM public.kyc_webhook_events WHERE event_id LIKE 'authtest-kyc-%'"),
            "email_tokens": q("SELECT left(t.token_hash, 1) FROM public.user_email_tokens t JOIN public.users u "
                              "ON u.id = t.user_id WHERE u.email = 'cleanup-ev" + DOMAIN + "'"),
            "signup_tokens": q("SELECT left(t.token_hash, 1) FROM public.signup_confirm_tokens t "
                               "JOIN public.user_signups a ON a.id = t.signup_id WHERE a.email LIKE 'cleanup-signup-%'"),
            "signups": q("SELECT name || ':' || split_part(email, '@', 1) FROM public.user_signups "
                         "WHERE email LIKE 'cleanup-signup-%'"),
        }


def test_cleanup_dry_run_then_delete_only_expired(strict_scratch_db, env):
    factory = connection_factory(Settings())
    asyncio.run(cleanup(factory, dry_run=False))  # start from a clean slate
    _seed()
    counts = asyncio.run(cleanup(factory, dry_run=True))
    assert counts == {"sessions": 2, "password_reset_tokens": 1, "request_nonces": 1, "rate_limits": 1,
                      "user_invites": 2, "jobs": 2, "tts_moderation_audit": 1, "telegram_callback_mapping": 1,
                      "discord_callback_mapping": 1, "moderator_notifications": 1, "realtime_outbox": 2,
                      "order_lookup": 1, "kyc_webhook_events": 1, "kyc_grace_expiries": 0,
                      "user_email_tokens": 1, "signup_confirm_tokens": 1, "unconfirmed_signups": 1,  # 0051
                      "donation_intents_ip": 0}  # 0076: no intent seeded here (test_attempts_db covers the purge)
    assert len(_left()["sessions"]) == 4  # dry run deleted nothing
    assert asyncio.run(cleanup(factory, dry_run=False)) == counts
    assert _left() == {
        "sessions": {"authtest-s3", "authtest-s4"}, "resets": {"authtest-r2"}, "nonces": {"authtest-n2"},
        "limits": {"auth:cleanup-new"}, "invites": {"authtest-i3", "authtest-i4"},
        "jobs": {"authtest-j3", "authtest-j4"}, "audit": {"authtest-a2"},
        "outbox": {"authtest-o-failed", "authtest-o-pending"},
        "callbacks": {"authtest-cb-new"}, "notifications": {"authtest-n-new"},
        "lookups": {"order_authtestNew"}, "kyc": {"authtest-kyc-new"},
        "email_tokens": {"b"}, "signup_tokens": {"d"},  # 0051: only the link that expired under a day ago stays
        "signups": {"C:cleanup-signup-new", "C:cleanup-signup-done"},  # the 8-day unconfirmed one is purged
    }
    assert set(asyncio.run(cleanup(factory, dry_run=True)).values()) == {0}


def test_the_cleanup_skips_a_session_that_somebody_holds(strict_scratch_db, env):
    """Pair 11 of the lock order (migration 0139): it neither waits for it nor fails; the next run deletes it."""
    factory = connection_factory(Settings())
    asyncio.run(cleanup(factory, dry_run=False))
    _seed()
    with fixture_db() as holder:
        with holder.transaction():
            holder.execute("SELECT 1 FROM public.sessions WHERE token_hash = 'authtest-s2' FOR NO KEY UPDATE")
            assert asyncio.run(cleanup(factory, dry_run=False))["sessions"] == 1
        assert _left()["sessions"] == {"authtest-s2", "authtest-s3", "authtest-s4"}
    assert asyncio.run(cleanup(factory, dry_run=False))["sessions"] == 1


def test_cleanup_command_prints_counts_only(strict_scratch_db, env, capsys):
    _seed()
    assert main(["cleanup", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would delete" in out and "sessions" in out and "authtest" not in out and DOMAIN not in out
    assert main(["cleanup"]) == 0
    out = capsys.readouterr().out
    assert "deleted" in out and "authtest" not in out and DOMAIN not in out
    events = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    audit = [e for e in events if e.get("security_event") == "maintenance_cleanup"]
    assert len(audit) == 1 and audit[0]["logger"] == "hyperchat.security" and audit[0]["count"] >= 1
