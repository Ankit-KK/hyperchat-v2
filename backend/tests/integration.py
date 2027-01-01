"""Helpers for the database-backed integration tests (fixtures are in conftest.py).

Enabled when HYPERCHAT_TEST_AUTH_DB is "<dbname>:<port>" of an Alembic-migrated scratch database.
HYPERCHAT_TEST_PG_HOST selects the server: a Unix-socket directory with peer authentication (the VPS,
default /var/run/postgresql) or a TCP host (CI's PostgreSQL service container). The app and the
helpers connect as hyperchat_app, the DML-only runtime role.

Every synthetic row is recognizable and removed after each test: users/invites @authtest.invalid,
streamers (and their donations) and partners with slugs starting "authtest-", nonces starting
"authtest-", platform soundboard slots with audio_key starting "authtest-". Rows owned by a synthetic
creator (moderators, bans, donor totals, moderation actions, payment health) go with it (ON DELETE CASCADE),
order_lookup rows and transcripts with their donation; webhook events with event ids starting "authtest-";
jobs of synthetic donations (or with dedupe keys starting "authtest-"); terms acceptances go with their
synthetic user. TTS moderation audit rows of synthetic creators keep a NULL streamer (SET NULL) and are
removed by their donation ids. Realtime outbox rows go with their creator (ON DELETE CASCADE).
"""

import hashlib
import logging
import os
import secrets
import uuid
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlparse

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from app.auth.google import GoogleAuthError, GoogleIdentity
from app.auth.passwords import hash_password

TARGET = os.environ.get("HYPERCHAT_TEST_AUTH_DB", "")
PG_HOST = os.environ.get("HYPERCHAT_TEST_PG_HOST", "/var/run/postgresql")
requires_db = pytest.mark.skipif(not TARGET, reason="HYPERCHAT_TEST_AUTH_DB not set")

# A reserved name (RFC 6761 .test), never the real site: checkout success/cancel URLs are built from it, and a
# sandbox payment sent the donor's browser to the production frontend while this was https://hyperchat.space (W3 F-6).
FRONT = "https://hyperchat.test"
ORIGIN = {"origin": FRONT}
TEST_HOSTS = ("localhost", "127.0.0.1", "::1")
TEST_SUFFIXES = (".test", ".invalid", ".example", ".localhost")  # RFC 2606 / 6761


def assert_test_redirect(url: str) -> None:
    """A redirect URL built under test must name a reserved or loopback host, never a real HyperChat (or any) site."""
    host = (urlparse(url).hostname or "").lower()
    assert host in TEST_HOSTS or host.endswith(TEST_SUFFIXES), f"a test redirect points at a real host: {host!r}"
DOMAIN = "@authtest.invalid"
SLUG_PREFIX = "authtest-"
PASSWORD = "Correct-Horse-9"
NEVER_TOUCH = ("hyperchat", "hyperchat_restore_test")


def target() -> tuple[str, str]:
    db, port = TARGET.split(":")
    return db, port


def db(role: str = "hyperchat_app") -> psycopg.Connection:
    name, port = target()
    return psycopg.connect(f"host={PG_HOST} port={port} dbname={name} user={role}", autocommit=True)


def current_database() -> str:
    with db() as conn:
        return conn.execute("SELECT current_database()").fetchone()[0]


def make_user(email: str, password: str | None = PASSWORD, role: str = "streamer", hashed: str | None = None,
              streamer_id: str | None = None, is_active: bool = True, legal: bool = True) -> str:
    """legal=True (the default): the account also holds records of every current creator document (migration 0091),
    so creator routes behave as they did before the gate; legal=False leaves it without any (tests of the gate)."""
    h = hashed if hashed is not None else (hash_password(password) if password else None)
    with fixture_db() as conn:  # fixture setup (an admin cannot be written by the runtime role: migration 0024)
        user_id = conn.execute(
            "INSERT INTO public.users (email, password_hash, role, streamer_id, is_active) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id::text", (email, h, role, streamer_id, is_active)).fetchone()[0]
        if legal and role != "admin":
            _accept_legal(conn, user_id)
    return user_id


LEGAL_TEST_VERSION = "authtest-1"
LEGAL_TEST_COMMIT = "a" * 40


def legal_registry() -> None:
    """Fixture: one test version of each document kind that has none yet, published as the operator command does
    (scratch databases only; registry rows are append-only and stay). Nothing when the schema predates 0091."""
    with fixture_db() as conn:
        if conn.execute("SELECT to_regclass('public.legal_documents') IS NULL").fetchone()[0]:
            return
        for (key,) in conn.execute("SELECT k.document_key FROM public.legal_document_kinds k WHERE NOT EXISTS "
                                   "(SELECT 1 FROM public.legal_documents d WHERE d.document_key = k.document_key)"):
            conn.execute("SELECT public.legal_document_publish(%s, %s, %s, %s, %s, '2026-01-01Z', '2026-01-01Z', "
                         "true, 'authtest')", (key, LEGAL_TEST_VERSION, hashlib.sha256(key.encode()).hexdigest(),
                                               "/" + key.replace("_", "-"), LEGAL_TEST_COMMIT))


def accept_legal(user_id: str, audience: str = "creator") -> None:
    """Fixture: the account's records of every current document of `audience`, written as the owner (test setup; the
    API records through public.legal_record with a live session). Nothing when the schema predates 0091."""
    with fixture_db() as conn:
        _accept_legal(conn, user_id, audience)


def _accept_legal(conn, user_id: str, audience: str = "creator") -> None:
    if conn.execute("SELECT to_regclass('public.legal_acceptances') IS NULL").fetchone()[0]:
        return
    record = """
        INSERT INTO public.legal_acceptances (user_id, document_id, document_key, version, sha256, action, session_id)
        SELECT %s, d.id, d.document_key, d.version, d.sha256, k.action, gen_random_uuid()
        FROM public.legal_document_kinds k
        JOIN LATERAL (SELECT * FROM public.legal_documents d WHERE d.document_key = k.document_key
                      AND d.effective_at <= now() ORDER BY d.effective_at DESC LIMIT 1) d ON true
        WHERE k.audience = %s
        ON CONFLICT (user_id, document_id) DO NOTHING"""
    if conn.execute(record, (user_id, audience)).rowcount == 0:  # a fresh scratch database: publish, then record
        legal_registry()
        conn.execute(record, (user_id, audience))


# Existing creators (migration 0020) are active and on the legacy KYC track with their owner as the baseline owner;
# the runtime roles may not create such rows, so fixtures write them as the migrator, like the legacy import does.
FIXTURE_ROLE = "hyperchat_migrator"


def fixture_db() -> psycopg.Connection:
    conn = db(FIXTURE_ROLE)
    conn.execute("SET ROLE hyperchat_owner")  # as migrations and the legacy import do
    return conn


def wipe_alerts() -> None:
    """Empty system_alerts and a channel that never failed (migrations 0054, 0107: no runtime role writes either)."""
    with fixture_db() as conn:
        conn.execute("DELETE FROM public.system_alerts")
        conn.execute("DELETE FROM public.alert_delivery_state")  # as after the migration: created on first use


def open_transcription() -> None:
    """Transcription is not stopped, and no synthetic donation is too old (migration 0116)."""
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.transcription_restarts (database_identity, blocked_through) "
                     "VALUES (public.transcription_database(), '2000-01-01')")


def moderate(did: str, status: str, role: str = "hyperchat_app") -> None:
    """Fixture: change a donation's moderation_status as `role`, writing the moderation_actions audit row the 0055
    guard now requires of a runtime role (as dashboard.moderate() does, in one transaction). role=None runs as the
    owner (exempt from the guard)."""
    with (fixture_db() if role is None else db(role)) as conn, conn.transaction():
        if role is not None:
            conn.execute(
                "INSERT INTO public.moderation_actions (streamer_id, moderator_name, donation_id, action_type, "
                "action_source, previous_status, new_status, created_at) SELECT d.streamer_id, 'test', d.id, %s, "
                "'dashboard', d.moderation_status, %s, clock_timestamp() FROM public.donations d WHERE d.id = %s",
                ("reject" if status == "rejected" else "approve", status, did))
        conn.execute("UPDATE public.donations SET moderation_status = %s WHERE id = %s", (status, did))


def set_accounting(state: str, mode: str | None = None) -> None:
    """Test fixture (owner, audited like any operator change): walk the PAY-15 accounting state machine (migration
    0034) to `state` (and `mode`) along allowed transitions only. 'off' is reachable only when nothing is applied."""
    def change(conn, new_state, new_mode):
        conn.execute("SELECT public.payment_accounting_set_state(%s, %s, 'test-fixture', %s, NULL)",
                     (new_state, new_mode, f"test fixture: {new_state} / {new_mode}"))

    with fixture_db() as conn:
        current, current_mode = conn.execute("SELECT state, dispute_mode FROM public.payment_accounting_state"
                                             ).fetchone()
        mode = mode or current_mode
        if (current, current_mode) == (state, mode):
            return
        if current == "active":
            change(conn, "frozen", None)
            current = "frozen"
        if mode != current_mode:
            change(conn, None, mode)
        if state == "active" or (state == "frozen" and current == "off"):
            change(conn, "active", None)
            current = "active"
        if state == "frozen" and current == "active":
            change(conn, "frozen", None)
        elif state == "off" and current != "off":
            change(conn, "off", None)


def make_streamer(slug: str, user_id: str | None = None, name: str = "Auth Test") -> str:
    """An active creator as existing creators are after migration 0020 (eligible for donations while its owner is
    unchanged). Use the admin API to create a new (pending, standard-track) creator."""
    assert slug.startswith(SLUG_PREFIX)
    with fixture_db() as conn:
        return conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, user_id, status, kyc_track, "
                            "kyc_baseline_owner_id) VALUES (%s, %s, %s, 'active', 'legacy', %s) RETURNING id::text",
                            (slug, name, user_id, user_id)).fetchone()[0]


def mark_creators(streamer_ids: list[str], value: str) -> None:
    """Mark creators real or test for the public figures (migration 0110), written as the schema owner: the route needs
    a passkey."""
    with fixture_db() as conn:
        admin = conn.execute("INSERT INTO public.users (email, role) VALUES (%s, 'admin') ON CONFLICT (email) DO UPDATE "
                             "SET role = 'admin' RETURNING id", ("classifier-fixture" + DOMAIN,)).fetchone()[0]
        conn.execute("INSERT INTO public.creator_classification_events (streamer_id, previous, classification, "
                     "actor_user_id, grant_id, reason) SELECT c, (SELECT classification FROM "
                     "public.creator_classification_events WHERE streamer_id = c ORDER BY id DESC LIMIT 1), %s, %s, "
                     "gen_random_uuid(), 'fixture' FROM unnest(%s::uuid[]) c", (value, admin, streamer_ids))


def update_streamer(streamer_id: str, **cols) -> None:
    """Fixture setup, written as the schema owner like make_streamer (the runtime role may not activate a creator past
    the KYC rules: migration 0023's streamers_guard_activation)."""
    sets = ", ".join(f"{k} = %({k})s" for k in cols)
    with fixture_db() as conn:
        conn.execute(f"UPDATE public.streamers SET {sets} WHERE id = %(id)s", {**cols, "id": streamer_id})


SLUG_TABLES = ("streamers", "streamer_soundboard_slots", "soundboard_swap_log", "soundboard_tnc_acceptances", "api_keys")


def force_rename_slug(streamer_id: str, new_slug: str) -> None:
    """Fixture: a slug change, which migration 0086 refuses for every role. Asserts the refusal, then renames with the
    guard triggers disabled in one transaction (as a superuser or a bad restore could), so tests can prove that object
    ownership still fails closed if a slug ever changes."""
    with fixture_db() as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="slug never changes"):
            conn.execute("UPDATE public.streamers SET streamer_slug = %s WHERE id = %s", (new_slug, streamer_id))
        with conn.transaction():  # a failure rolls the DISABLEs back too
            for t in SLUG_TABLES:
                conn.execute(f"ALTER TABLE public.{t} DISABLE TRIGGER {t}_slug_immutable")
            conn.execute("UPDATE public.streamers SET streamer_slug = %s WHERE id = %s", (new_slug, streamer_id))
            for t in SLUG_TABLES:
                conn.execute(f"ALTER TABLE public.{t} ENABLE TRIGGER {t}_slug_immutable")


def accept_soundboard_terms(streamer_id: str, user_id: str | None = None, version: str | None = None,
                            revoked: bool = False) -> None:
    """Record a Custom Soundboard terms acceptance (D3) as the owner's dashboard acceptance would; defaults: the
    creator's owner and the current version. Only the CURRENT owner's acceptance counts (D13, migration 0019), so an
    unclaimed creator first gets a new synthetic owner; pass `user_id` to record someone else's acceptance."""
    from app.soundboard import terms
    with fixture_db() as conn:
        if user_id is None:
            owner = conn.execute("SELECT user_id::text FROM public.streamers WHERE id = %s", (streamer_id,)).fetchone()[0]
            if owner is None:
                owner = make_user(f"sbterms-{secrets.token_hex(4)}{DOMAIN}")
                conn.execute("UPDATE public.streamers SET user_id = %s WHERE id = %s", (owner, streamer_id))
            user_id = owner
        conn.execute("INSERT INTO public.soundboard_tnc_acceptances (streamer_slug, streamer_id, user_id, "
                     "terms_version, revoked_at) SELECT streamer_slug, id, %s, %s, CASE WHEN %s THEN now() END "
                     "FROM public.streamers WHERE id = %s", (user_id, version or terms.VERSION, revoked, streamer_id))


def owned_creator(client, slug: str, email: str = "owner" + DOMAIN, **cols) -> tuple[str, dict]:
    """A creator owned by a new user who is then signed in on `client`: (streamer id, CSRF headers)."""
    sid = make_streamer(slug, user_id=make_user(email))
    if cols:
        update_streamer(sid, **cols)
    resp = login(client, email)
    assert resp.status_code == 200, resp.text
    return sid, csrf_headers(resp)


def make_donation(streamer_id: str, amount_inr=100, *, payment: str = "success", moderation: str = "pending",
                  name: str = "Donor", message: str | None = None, at: datetime | None = None,
                  currency: str = "INR", amount=None, visible: bool = True) -> str:
    """Insert a synthetic HISTORICAL donation (order_id "authtest-...") and return its id. Written as the migrator: the
    runtime role's only donation insert is checkout, which the eligibility trigger (migration 0020) guards."""
    with fixture_db() as conn:
        return conn.execute(
            "INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, amount_inr, "
            "payment_status, moderation_status, message, message_visible, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id::text",
            (streamer_id, SLUG_PREFIX + secrets.token_hex(6), name, amount if amount is not None else amount_inr,
             currency, amount_inr, payment, moderation, message, visible, at or datetime.now(UTC))).fetchone()[0]


TEST_WEBHOOK_SECRET = "TEST-ONLY-integration-webhook-secret"  # never a real secret: scratch databases only
STRIPE_TEST_EVENT_PREFIX = "evt_authtest"  # synthetic Stripe event ids (Stripe's ids must start evt_; 0058)


def provision_webhook_secret(secret: str = TEST_WEBHOOK_SECRET) -> None:
    """Migration 0053: the database verifies webhooks with ITS secret. Fixture setup as the owner (the provisioning
    CLI's write): the one 'current' secret of the primary account becomes `secret` (replacing, audited by 0052)."""
    with fixture_db() as conn, conn.transaction():
        conn.execute("SELECT set_config('hyperchat.operator', 'authtest-fixture', true)")
        conn.execute("DELETE FROM public.payment_webhook_secrets")
        conn.execute("INSERT INTO public.payment_webhook_secrets (account, slot, secret, environment, created_by) "
                     "VALUES ('primary', 'current', %s, 'test', 'authtest-fixture')", (secret,))


def webhook_complete(factory, donation_id: str, payment_id: str | None = None, *, event: str = "payment.captured",
                     vaani_creators: frozenset = frozenset(), accounting: bool = False, event_id: str | None = None):
    """Complete (or, event="payment.failed", fail) a donation the only way 0053 allows: a webhook signed with the
    provisioned test secret, through PaymentRepository.receive and the receive definer, with the moderation hint the
    API computes. A synthetic donation without checkout provenance gets it first (as the owner: a Razorpay order id,
    the primary account, its order_lookup row). Returns the definer's result plus `auto_approved` (as Applied had)."""
    import asyncio
    import json as _json
    from types import SimpleNamespace

    from app.payments import rules
    from app.payments.repository import PaymentRepository
    from app.payments.service import moderation_hint
    from tests.payments.fakes import sign

    with fixture_db() as conn:
        row = conn.execute("SELECT order_id, provider_order_id, amount, currency::text, payment_account "
                           "FROM public.donations WHERE id = %s", (donation_id,)).fetchone()
        order_id, provider_order, amount, currency, account = row
        if provider_order is None or account is None:
            provider_order = provider_order or "order_TEST" + secrets.token_hex(8)
            conn.execute("UPDATE public.donations SET provider_order_id = %s, payment_account = 'primary' "
                         "WHERE id = %s", (provider_order, donation_id))
            conn.execute("INSERT INTO public.order_lookup (razorpay_order_id, order_id, donation_id) "
                         "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING", (provider_order, order_id, donation_id))
    with fixture_db() as conn:
        present = conn.execute("SELECT count(*) FROM public.payment_webhook_secrets WHERE secret = %s",
                               (TEST_WEBHOOK_SECRET,)).fetchone()[0]
    if not present:
        provision_webhook_secret()
    payment_id = payment_id or "pay_TEST" + secrets.token_hex(6)
    entity = {"id": payment_id, "entity": "payment", "amount": rules.subunits(amount), "currency": currency,
              "status": "captured" if event == "payment.captured" else "failed", "order_id": provider_order}
    body = _json.dumps({"event": event, "payload": {"payment": {"entity": entity}}}).encode()
    repo = PaymentRepository(factory, vaani_creators=vaani_creators, accounting=accounting)

    async def go():
        facts = await repo.moderation_facts(donation_id)
        hint = moderation_hint(facts, vaani_creators) if event == "payment.captured" else {}
        return await repo.receive(body, sign(TEST_WEBHOOK_SECRET, body), event_id or "authtest-" + secrets.token_hex(6),
                                  datetime.now(UTC), hint)
    result = asyncio.run(go())
    return SimpleNamespace(**result, auto_approved=bool(result.get("auto") or result.get("vaani")),
                           payment_status={"completed": "success", "already_paid": "success",
                                           "failed": "failed", "already_failed": "failed"}.get(result["result"]))


def creator_state(streamer_id: str) -> str:
    """Everything a dashboard write could touch for one creator, as comparable text."""
    with db() as conn:
        return conn.execute("""
            SELECT json_build_array(
              (SELECT row_to_json(s) FROM public.streamers s WHERE s.id = %(s)s),
              (SELECT json_agg(d ORDER BY d.id) FROM public.donations d WHERE d.streamer_id = %(s)s),
              (SELECT json_agg(m ORDER BY m.id) FROM public.streamers_moderators m WHERE m.streamer_id = %(s)s),
              (SELECT json_agg(b ORDER BY b.id) FROM public.banned_donors b WHERE b.streamer_id = %(s)s),
              (SELECT json_agg(t ORDER BY t.id) FROM public.streamer_donator_totals t WHERE t.streamer_id = %(s)s),
              (SELECT json_agg(a ORDER BY a.id) FROM public.moderation_actions a WHERE a.streamer_id = %(s)s)
            )::text""", {"s": streamer_id}).fetchone()[0]


SYNTHETIC_DONATIONS = ("(SELECT d.id FROM public.donations d JOIN public.streamers s ON s.id = d.streamer_id "
                       "WHERE s.streamer_slug LIKE %(slug)s)")
EVIDENCE_GUARDS = (("payment_integrity_events", "payment_integrity_events_guard"),
                   ("payment_webhook_events", "payment_webhook_events_guard"),
                   ("payment_recovery_events", "payment_recovery_events_guard"))  # 0053


def drop_synthetic_refund_confirmations(owner, name: str) -> None:
    """0076 (W1): refund confirmations by synthetic admins (append-only, RESTRICT on users) go before the users, with
    the evidence guard lifted only here, as the owner, in one transaction, on a scratch database (as below)."""
    if owner.execute("SELECT to_regclass('public.payment_refund_confirmations') IS NULL").fetchone()[0]:
        return
    mine = "(SELECT id FROM public.users WHERE email::text LIKE %s)"
    if not owner.execute(f"SELECT EXISTS (SELECT 1 FROM public.payment_refund_confirmations WHERE actor_user_id IN "
                         f"{mine})", ("%" + DOMAIN,)).fetchone()[0]:
        return
    if name in NEVER_TOUCH or name == "hyperchat_dev":
        raise RuntimeError(f"synthetic refund confirmations exist in {name}: the evidence guard is only ever lifted "
                           "on a scratch database")
    with owner.transaction():
        owner.execute("ALTER TABLE public.payment_refund_confirmations DISABLE TRIGGER payment_refund_confirmations_guard")
        owner.execute(f"DELETE FROM public.payment_refund_confirmations WHERE actor_user_id IN {mine}", ("%" + DOMAIN,))
        owner.execute("ALTER TABLE public.payment_refund_confirmations ENABLE TRIGGER payment_refund_confirmations_guard")


def drop_synthetic_payment_evidence() -> None:
    """Synthetic payment evidence (migration 0029: append-only for every role, RESTRICT on donations) goes before the
    synthetic donations. The evidence guards are lifted ONLY here, as the schema owner, inside one transaction (no
    other session can see them off), and ONLY on a scratch database: never production, the restore source or the
    dev API's database (there, existing synthetic evidence stops the cleanup instead)."""
    synthetic_events = (f"(SELECT id FROM public.payment_webhook_events WHERE event_id LIKE %(slug)s "
                        f"OR event_id LIKE %(stripe)s OR donation_id IN {SYNTHETIC_DONATIONS})")
    params = {"slug": SLUG_PREFIX + "%", "stripe": STRIPE_TEST_EVENT_PREFIX + "%"}
    with fixture_db() as owner:
        name = owner.execute("SELECT current_database()").fetchone()[0]
        drop_synthetic_refund_confirmations(owner, name)
        found = owner.execute(f"SELECT EXISTS {synthetic_events} OR EXISTS (SELECT 1 FROM public.payment_integrity_events "
                              f"WHERE donation_id IN {SYNTHETIC_DONATIONS}) OR EXISTS (SELECT 1 FROM "
                              f"public.payment_recovery_events WHERE donation_id IN {SYNTHETIC_DONATIONS} OR order_id "
                              f"LIKE %(slug)s)", params).fetchone()[0]
        if not found:
            return
        if name in NEVER_TOUCH or name == "hyperchat_dev":
            raise RuntimeError(f"synthetic payment evidence exists in {name}: the evidence guards are only ever lifted "
                               "on a scratch database")
        # Stripe reversals stage A: pending Stripe evidence (append-only, RESTRICT on the webhook events); absent below
        pending = owner.execute("SELECT to_regclass('public.payment_integrity_pending')").fetchone()[0] is not None
        # 0084 (W4 B): owner resolutions of mismatch events (append-only, RESTRICT on the webhook events)
        resolved = owner.execute("SELECT to_regclass('public.payment_evidence_mismatch_resolutions')").fetchone()[0]
        # 0085 (W4 C): Stripe charge snapshots (append-only, RESTRICT on the webhook events and donations)
        snaps = owner.execute("SELECT to_regclass('public.stripe_charge_snapshots')").fetchone()[0]
        # 0157 (Q92-G5): the owner's records (append-only, RESTRICT on donations)
        owner_records = owner.execute("SELECT to_regclass('public.payment_owner_reversal_records')").fetchone()[0]
        # 9159: what two people said about a closed dispute (append-only, RESTRICT on donations)
        cases = owner.execute("SELECT to_regclass('public.provider_case_reports')").fetchone()[0]
        guards = EVIDENCE_GUARDS + ((("payment_integrity_pending", "payment_integrity_pending_guard"),)
                                    if pending else ()) + (((
                                        "payment_evidence_mismatch_resolutions",
                                        "payment_evidence_mismatch_resolutions_guard"),) if resolved else ()) + (
            (("stripe_charge_snapshots", "stripe_charge_snapshots_guard"),) if snaps else ()) + (
            (("payment_owner_reversal_records", "payment_owner_reversal_records_guard"),) if owner_records else ()) + (
            tuple((t, f"{t}_guard") for t in ("provider_case_ends", "provider_case_answers", "provider_case_reports"))
            if cases else ())
        with owner.transaction():
            for table, guard in guards:
                owner.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {guard}")
            if pending:
                owner.execute(f"DELETE FROM public.payment_integrity_pending WHERE webhook_event_id IN "
                              f"{synthetic_events}", params)
            owner.execute(f"DELETE FROM public.payment_recovery_events WHERE donation_id IN {SYNTHETIC_DONATIONS} "
                          "OR order_id LIKE %(slug)s", params)  # 0053's audit (RESTRICT on donations)
            owner.execute(f"DELETE FROM public.payment_integrity_events WHERE webhook_event_id IN {synthetic_events} "
                          f"OR donation_id IN {SYNTHETIC_DONATIONS}", params)
            if resolved:
                owner.execute(f"DELETE FROM public.payment_evidence_mismatch_resolutions WHERE webhook_event_id IN "
                              f"{synthetic_events}", params)
            if cases:
                of = f"(SELECT id FROM public.provider_case_reports WHERE donation_id IN {SYNTHETIC_DONATIONS})"
                owner.execute("DELETE FROM public.provider_case_ends WHERE answer_id IN (SELECT id FROM "
                              f"public.provider_case_answers WHERE report_id IN {of})", params)
                owner.execute(f"DELETE FROM public.provider_case_answers WHERE report_id IN {of}", params)
                owner.execute(f"DELETE FROM public.provider_case_reports WHERE id IN {of}", params)
            if owner_records:
                owner.execute(f"DELETE FROM public.payment_owner_reversal_records WHERE donation_id IN "
                              f"{SYNTHETIC_DONATIONS}", params)
            if snaps:
                owner.execute(f"DELETE FROM public.stripe_charge_snapshots WHERE webhook_event_id IN {synthetic_events} "
                              f"OR donation_id IN {SYNTHETIC_DONATIONS}", params)
            owner.execute(f"DELETE FROM public.payment_webhook_events WHERE id IN {synthetic_events}", params)
            for table, guard in guards:
                owner.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {guard}")


def cleanup_synthetic_agencies(owner) -> None:
    """Agency applications with a synthetic contact address, their review history and agencies (the runtime roles
    can delete none of them). A no-op below the agency migration."""
    if owner.execute("SELECT to_regclass('public.agency_applications')").fetchone()[0] is None:
        return
    synthetic = "(SELECT id FROM public.agency_applications WHERE contact_email LIKE %s)"
    owner.execute(f"DELETE FROM public.agency_application_events WHERE application_id IN {synthetic}",
                  ("%" + DOMAIN,))
    agencies = [r[0] for r in owner.execute("SELECT agency_id FROM public.agency_applications "
                                            "WHERE contact_email LIKE %s AND agency_id IS NOT NULL", ("%" + DOMAIN,))]
    if owner.execute("SELECT to_regclass('public.agency_termination_requests')").fetchone()[0] is not None:  # 0120
        for trigger in ("agency_termination_requests_guard",):  # append-only for every role: lifted only here, as the owner
            owner.execute(f"ALTER TABLE public.agency_termination_requests DISABLE TRIGGER {trigger}")
        owner.execute("DELETE FROM public.agency_termination_requests WHERE affiliation_id IN (SELECT id FROM "
                      "public.agency_affiliations WHERE agency_id = ANY(%s))", (agencies,))
        owner.execute("DELETE FROM public.agency_termination_requests WHERE creator_user_id IN (SELECT id FROM "
                      "public.users WHERE email::text LIKE %s)", ("%" + DOMAIN,))
        owner.execute("ALTER TABLE public.agency_termination_requests ENABLE TRIGGER agency_termination_requests_guard")
    if owner.execute("SELECT to_regclass('public.agency_profiles')").fetchone()[0] is not None:  # 0119
        owner.execute("ALTER TABLE public.agency_profile_events DISABLE TRIGGER agency_profile_events_append_only")
        owner.execute("DELETE FROM public.agency_profile_events WHERE agency_id = ANY(%s)", (agencies,))
        owner.execute("ALTER TABLE public.agency_profile_events ENABLE TRIGGER agency_profile_events_append_only")
        owner.execute("DELETE FROM public.agency_profiles WHERE agency_id = ANY(%s)", (agencies,))
    if owner.execute("SELECT to_regclass('public.report_versions')").fetchone()[0] is not None:  # 0151
        owner.execute("ALTER TABLE public.report_versions DISABLE TRIGGER report_versions_append_only")
        owner.execute("DELETE FROM public.report_versions WHERE agency_id = ANY(%s)", (agencies,))
        owner.execute("ALTER TABLE public.report_versions ENABLE TRIGGER report_versions_append_only")
    if owner.execute("SELECT to_regclass('public.agency_for_cause_holds')").fetchone()[0] is not None:
        for table, where in (  # 0080: append-only for every role; releases and decisions name holds and events
                ("agency_commission_hold_lift_items", "lift_id IN (SELECT id FROM "
                                                      "public.agency_commission_hold_lifts WHERE agency_id = ANY(%s))"),
                ("agency_commission_releases", "agency_id = ANY(%s)"),  # 0113: names a lift
                ("agency_commission_hold_lifts", "agency_id = ANY(%s)"),
                ("agency_for_cause_decisions", "hold_id IN (SELECT id FROM public.agency_for_cause_holds "
                                               "WHERE agency_id = ANY(%s))"),
                ("agency_for_cause_holds", "agency_id = ANY(%s)")):
            if owner.execute("SELECT to_regclass(%s)", (f"public.{table}",)).fetchone()[0] is None:
                continue
            owner.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {table}_append_only")
            owner.execute(f"DELETE FROM public.{table} WHERE {where}", (agencies,))
            owner.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {table}_append_only")
    if owner.execute("SELECT to_regclass('public.agency_classification_events')").fetchone()[0] is not None:  # 0108
        owner.execute("ALTER TABLE public.agency_classification_events DISABLE TRIGGER "
                      "agency_classification_events_append_only")
        owner.execute("DELETE FROM public.agency_classification_events WHERE agency_id = ANY(%s)", (agencies,))
        owner.execute("ALTER TABLE public.agency_classification_events ENABLE TRIGGER "
                      "agency_classification_events_append_only")
    if owner.execute("SELECT to_regclass('public.agency_invitations')").fetchone()[0] is not None:
        affiliations = "(SELECT id FROM public.agency_affiliations WHERE agency_id = ANY(%s))"
        owner.execute(f"DELETE FROM public.agency_affiliation_events WHERE affiliation_id IN {affiliations}",
                      (agencies,))
        if owner.execute("SELECT to_regclass('public.agency_invoices')").fetchone()[0] is not None:  # 0074
            owner.execute("ALTER TABLE public.agency_invoice_events DISABLE TRIGGER agency_invoice_events_append_only")
            owner.execute("DELETE FROM public.agency_invoice_events WHERE invoice_id IN "
                          "(SELECT id FROM public.agency_invoices WHERE agency_id = ANY(%s))", (agencies,))
            owner.execute("ALTER TABLE public.agency_invoice_events ENABLE TRIGGER agency_invoice_events_append_only")
            if owner.execute("SELECT to_regclass('public.agency_invoice_document_scans')").fetchone()[0] is not None:
                owner.execute("ALTER TABLE public.agency_invoice_document_scans DISABLE TRIGGER "
                              "agency_invoice_document_scans_guard")  # 0077: never removed, by any role
                owner.execute("DELETE FROM public.agency_invoice_document_scans WHERE invoice_id IN "
                              "(SELECT id FROM public.agency_invoices WHERE agency_id = ANY(%s))", (agencies,))
                owner.execute("ALTER TABLE public.agency_invoice_document_scans ENABLE TRIGGER "
                              "agency_invoice_document_scans_guard")
            if owner.execute("SELECT to_regclass('public.agency_invoice_payments')").fetchone()[0] is not None:
                owner.execute("DELETE FROM public.agency_invoice_payment_references WHERE invoice_id IN "
                              "(SELECT id FROM public.agency_invoices WHERE agency_id = ANY(%s))", (agencies,))  # derived
                for table, where in (("agency_invoice_payment_voids", "payment_id IN (SELECT id FROM "
                                      "public.agency_invoice_payments WHERE agency_id = ANY(%s))"),
                                     ("agency_invoice_payments", "agency_id = ANY(%s)")):  # 0106: append-only
                    owner.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {table}_append_only")
                    owner.execute(f"DELETE FROM public.{table} WHERE {where}", (agencies,))
                    owner.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {table}_append_only")
            owner.execute("ALTER TABLE public.agency_invoices DISABLE TRIGGER agency_invoices_guard")
            owner.execute("DELETE FROM public.agency_invoices WHERE agency_id = ANY(%s)", (agencies,))
            owner.execute("ALTER TABLE public.agency_invoices ENABLE TRIGGER agency_invoices_guard")
            for table, where in (("agency_invoice_thresholds", "agency_id = ANY(%s)"),
                                 ("agency_payee_verifications", "agency_id = ANY(%s)"),
                                 ("agency_commission_eligibility", "donation_id IN (SELECT donation_id FROM "
                                  "public.agency_commission_accruals WHERE agency_id = ANY(%s))")):
                owner.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {table}_append_only")
                owner.execute(f"DELETE FROM public.{table} WHERE {where}", (agencies,))
                owner.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {table}_append_only")
        if owner.execute("SELECT to_regclass('public.agency_commission_accruals')").fetchone()[0] is not None:
            owner.execute("ALTER TABLE public.agency_commission_accruals DISABLE TRIGGER "
                          "agency_commission_accruals_append_only")  # append-only for every role (0073)
            owner.execute("DELETE FROM public.agency_commission_accruals WHERE agency_id = ANY(%s)", (agencies,))
            owner.execute("ALTER TABLE public.agency_commission_accruals ENABLE TRIGGER "
                          "agency_commission_accruals_append_only")
        if owner.execute("SELECT to_regclass('public.agency_commission_rate_margins')").fetchone()[0] is not None:
            for table, where in (  # 0081: append-only for every role; margins name rates and approvals
                    ("agency_commission_rate_margins", "affiliation_id IN (SELECT id FROM public.agency_affiliations "
                                                      "WHERE agency_id = ANY(%s))"),
                    ("agency_commission_loss_approvals", "affiliation_id IN (SELECT id FROM "
                                                         "public.agency_affiliations WHERE agency_id = ANY(%s))"),
                    ("agency_margin_cost_inputs", "evidence LIKE 'TEST-ONLY%%' AND %s::uuid[] IS NOT NULL")):
                owner.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {table}_append_only")
                owner.execute(f"DELETE FROM public.{table} WHERE {where}", (agencies,))
                owner.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {table}_append_only")
        if owner.execute("SELECT to_regclass('public.agency_commission_rates')").fetchone()[0] is not None:
            owner.execute("ALTER TABLE public.agency_commission_rates DISABLE TRIGGER agency_commission_rates_immutable")
            owner.execute("DELETE FROM public.agency_commission_rates WHERE agency_id = ANY(%s)", (agencies,))
            owner.execute("ALTER TABLE public.agency_commission_rates ENABLE TRIGGER agency_commission_rates_immutable")
            owner.execute("UPDATE public.agency_commission_policy SET ceiling_bp = 1100")  # 0081: back to OD-P8-1
        owner.execute("DELETE FROM public.agency_affiliations WHERE agency_id = ANY(%s)", (agencies,))
        owner.execute("DELETE FROM public.agency_invitations WHERE agency_id = ANY(%s)", (agencies,))
    if owner.execute("SELECT to_regclass('public.agency_accounts')").fetchone()[0] is not None:
        owner.execute("DELETE FROM public.agency_sessions WHERE account_id IN "
                      "(SELECT id FROM public.agency_accounts WHERE agency_id = ANY(%s))", (agencies,))
        owner.execute("DELETE FROM public.agency_owner_invites WHERE agency_id = ANY(%s)", (agencies,))
        owner.execute("DELETE FROM public.agency_accounts WHERE agency_id = ANY(%s)", (agencies,))
    owner.execute("DELETE FROM public.agency_applications WHERE contact_email LIKE %s", ("%" + DOMAIN,))
    if owner.execute("SELECT to_regclass('public.agency_status_events')").fetchone()[0] is not None:
        owner.execute("DELETE FROM public.agency_status_events WHERE agency_id = ANY(%s)", (agencies,))
    owner.execute("DELETE FROM public.agencies WHERE id = ANY(%s)", (agencies,))


def cleanup_synthetic_rows() -> None:
    with db() as conn:
        conn.execute("DELETE FROM public.user_invites WHERE email::text LIKE %s", ("%" + DOMAIN,))
        with fixture_db() as owner:  # review history is ON DELETE RESTRICT and append-only for the runtime roles
            owner.execute("DELETE FROM public.application_events WHERE signup_id IN "
                          "(SELECT id FROM public.user_signups WHERE email LIKE %s)", ("%" + DOMAIN,))
            if owner.execute("SELECT to_regclass('public.email_deliveries')").fetchone()[0] is not None:  # 0112: no FK
                owner.execute("DELETE FROM public.email_deliveries")  # scratch database: every row is a test's
                owner.execute("UPDATE public.email_delivery_state SET channel_failures = 0, channel_next_try_at = NULL")
            cleanup_synthetic_agencies(owner)
        conn.execute("DELETE FROM public.user_signups WHERE email LIKE %s", ("%" + DOMAIN,))
        conn.execute("DELETE FROM public.tts_moderation_audit WHERE donation_id IN (SELECT d.id FROM public.donations d "
                     "JOIN public.streamers s ON s.id = d.streamer_id WHERE s.streamer_slug LIKE %s) "
                     "OR supporter_identity_hash LIKE %s", (SLUG_PREFIX + "%", SLUG_PREFIX + "%"))
        # Jobs reference donations by id only (no FK): the synthetic donations' jobs go first (the owner: migration
        # 0054 leaves the runtime roles no DELETE on jobs)
        with fixture_db() as owner, owner.transaction():
            if owner.execute("SELECT to_regclass('public.transcription_calls')").fetchone()[0] is not None:  # 0116
                for table in ("transcription_calls", "transcription_requests"):
                    owner.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {table}_append_only")
                    owner.execute(f"DELETE FROM public.{table} WHERE donation_id IN {SYNTHETIC_DONATIONS}",
                                  {"slug": SLUG_PREFIX + "%"})
                    owner.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {table}_append_only")
            owner.execute("DELETE FROM public.jobs WHERE dedupe_key IN (SELECT d.id::text FROM public.donations d "
                          "JOIN public.streamers s ON s.id = d.streamer_id WHERE s.streamer_slug LIKE %s) "
                          "OR dedupe_key LIKE %s", (SLUG_PREFIX + "%", SLUG_PREFIX + "%"))
        drop_synthetic_payment_evidence()  # RESTRICT on donations (0029): evidence before the donations
        # donations.streamer_id is ON DELETE RESTRICT: synthetic donations go first, credited ones included: the
        # owner lifts the 0031 delete guard for this transaction only (the creators and their totals go next)
        with fixture_db() as owner, owner.transaction():
            # 0032: a synthetic donation's reversal state references it (ON DELETE RESTRICT, no runtime DELETE): the
            # owner removes exactly the synthetic donations' rows; their history stays in donation_credit_events
            owner.execute(f"DELETE FROM public.donation_reversals WHERE donation_id IN {SYNTHETIC_DONATIONS}",
                          {"slug": SLUG_PREFIX + "%"})
            owner.execute(f"DELETE FROM public.donation_accounting_evaluations WHERE donation_id IN "
                          f"{SYNTHETIC_DONATIONS}", {"slug": SLUG_PREFIX + "%"})  # 0034 metadata (no FK)
            # the ledger (no FK, append-only for every role): the owner lifts its guard for this transaction only, so
            # no entry outlives its synthetic donation (the L4 check reads the whole table)
            if owner.execute("SELECT to_regclass('public.ledger_entries') IS NOT NULL").fetchone()[0]:
                owner.execute("ALTER TABLE public.ledger_entries DISABLE TRIGGER ledger_entries_append_only")
                owner.execute(f"DELETE FROM public.ledger_entries WHERE donation_id IN {SYNTHETIC_DONATIONS}",
                              {"slug": SLUG_PREFIX + "%"})
                owner.execute("ALTER TABLE public.ledger_entries ENABLE TRIGGER ledger_entries_append_only")
                # 0083: the provisional FX records (append-only; FK RESTRICT on the synthetic rate rows removed below)
                if owner.execute("SELECT to_regclass('public.ledger_fx_provisional') IS NOT NULL").fetchone()[0]:
                    owner.execute("ALTER TABLE public.ledger_fx_provisional "
                                  "DISABLE TRIGGER ledger_fx_provisional_append_only")
                    owner.execute(f"DELETE FROM public.ledger_fx_provisional WHERE donation_id IN "
                                  f"{SYNTHETIC_DONATIONS}", {"slug": SLUG_PREFIX + "%"})
                    owner.execute("ALTER TABLE public.ledger_fx_provisional "
                                  "ENABLE TRIGGER ledger_fx_provisional_append_only")
                # the synthetic creators' rate rows (FK RESTRICT on streamers, append-only like the entries)
                owner.execute("ALTER TABLE public.ledger_creator_rates DISABLE TRIGGER ledger_creator_rates_append_only")
                owner.execute("DELETE FROM public.ledger_creator_rates WHERE streamer_id IN "
                              "(SELECT id FROM public.streamers WHERE streamer_slug LIKE %s)", (SLUG_PREFIX + "%",))
                owner.execute("ALTER TABLE public.ledger_creator_rates ENABLE TRIGGER ledger_creator_rates_append_only")
            if owner.execute("SELECT to_regclass('public.ledger_payout_instructions') IS NOT NULL").fetchone()[0]:  # 0075
                creators = "(SELECT id FROM public.streamers WHERE streamer_slug LIKE %s)"
                # 0090: the synthetic creators' batch lines, then every batch left without a line (and its events
                # and manifest); a batch holds only lines, so nothing a real creator owns goes with it
                if owner.execute("SELECT to_regclass('public.ledger_payout_batches') IS NOT NULL").fetchone()[0]:
                    orphan = ("batch_id IN (SELECT b.id FROM public.ledger_payout_batches b WHERE NOT EXISTS "
                              "(SELECT 1 FROM public.ledger_payout_batch_lines l WHERE l.batch_id = b.id))")
                    for table, where in (("ledger_payout_batch_lines", f"streamer_id IN {creators}"),
                                         ("ledger_payout_export_deliveries", orphan),  # 0097: before their export,
                                         ("ledger_payout_exports", orphan),            # which is before the manifest
                                         ("ledger_payout_manifests", orphan), ("ledger_payout_batch_events", orphan),
                                         ("ledger_payout_batches", orphan.replace("batch_id IN", "id IN"))):
                        if not owner.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{table}",)).fetchone()[0]:
                            continue  # an export table does not exist before 0097
                        owner.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {table}_append_only")
                        owner.execute(f"DELETE FROM public.{table} WHERE {where}",
                                      (SLUG_PREFIX + "%",) if "%s" in where else None)
                        owner.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {table}_append_only")
                of_creators = ("instruction_id IN (SELECT id FROM public.ledger_payout_instructions "
                               f"WHERE streamer_id IN {creators})")
                for table, where in (("ledger_payout_instruction_donations", of_creators),  # 0123
                                     ("ledger_payout_instruction_shares", of_creators),  # 0150
                                     ("ledger_reinstatement_notes", f"streamer_id IN {creators}"),  # before its marks
                                     ("ledger_reinstatement_marks", f"streamer_id IN {creators}"),
                                     ("ledger_payout_instruction_voids", of_creators),
                                     ("ledger_payout_instructions", f"streamer_id IN {creators}"),
                                     ("ledger_creator_reserve_events", f"streamer_id IN {creators}"),  # 0150
                                     ("ledger_adjustments", f"streamer_id IN {creators}")):
                    if not owner.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{table}",)).fetchone()[0]:
                        continue
                    owner.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {table}_append_only")
                    owner.execute(f"DELETE FROM public.{table} WHERE {where}", (SLUG_PREFIX + "%",))
                    owner.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {table}_append_only")
            owner.execute("ALTER TABLE public.donations DISABLE TRIGGER donations_credit_delete_guard")
            owner.execute("DELETE FROM public.donations WHERE streamer_id IN "
                          "(SELECT id FROM public.streamers WHERE streamer_slug LIKE %s)", (SLUG_PREFIX + "%",))
            owner.execute("ALTER TABLE public.donations ENABLE TRIGGER donations_credit_delete_guard")
            # 0076: the synthetic creators' donation intents (FK RESTRICT on streamers; their attempts went above)
            if owner.execute("SELECT to_regclass('public.donation_intents') IS NOT NULL").fetchone()[0]:
                owner.execute("DELETE FROM public.donation_intents WHERE streamer_id IN "
                              "(SELECT id FROM public.streamers WHERE streamer_slug LIKE %s)", (SLUG_PREFIX + "%",))
            # 0050: synthetic rate rows carry ECB dates before 2002 (no real one is that old); append-only for the
            # runtime roles, and referenced only by the synthetic donations deleted above
            owner.execute("DELETE FROM public.exchange_rates WHERE rate_date < '2002-01-01'")
            # 0065: the failed-fetch log and the database's exchange-rate alerts (scratch databases only)
            owner.execute("DO $$ BEGIN IF to_regclass('public.exchange_rate_fetch_failures') IS NOT NULL THEN "
                          "DELETE FROM public.exchange_rate_fetch_failures; END IF; END $$")
            owner.execute("DELETE FROM public.system_alerts WHERE source = 'exchange_rates'")
            # 0084 (W4 B): the reversal alerts and the payout clearances (append-only; scratch databases only)
            owner.execute("DELETE FROM public.system_alerts WHERE source = 'payments_reversals'")
            if owner.execute("SELECT to_regclass('public.payment_payout_clearances') IS NOT NULL").fetchone()[0]:
                owner.execute("ALTER TABLE public.payment_payout_clearances DISABLE TRIGGER "
                              "payment_payout_clearances_guard_truncate")
                owner.execute("TRUNCATE public.payment_payout_clearances")
                owner.execute("ALTER TABLE public.payment_payout_clearances ENABLE TRIGGER "
                              "payment_payout_clearances_guard_truncate")
        with fixture_db() as owner:  # creator audits are RESTRICT / append-only for the runtime roles (0020, 0023)
            synthetic_creators = "(SELECT id FROM public.streamers WHERE streamer_slug LIKE %s)"
            # 0042: automatic activations (RESTRICT on the creator and its status event), and the test operator's
            # switch changes (the switch itself goes back off first: that change is the test operator's too)
            owner.execute("UPDATE public.onboarding_settings SET auto_activation = false, changed_by = %s, "
                          "approval_reference = 'cleanup' WHERE auto_activation AND changed_by LIKE %s",
                          (SLUG_PREFIX + "cleanup", SLUG_PREFIX + "%"))  # never a real operator's switch
            owner.execute("DELETE FROM public.onboarding_settings_events WHERE changed_by LIKE %s", (SLUG_PREFIX + "%",))
            owner.execute(f"DELETE FROM public.onboarding_activations WHERE streamer_id IN {synthetic_creators}",
                          (SLUG_PREFIX + "%",))
            if owner.execute("SELECT to_regclass('public.creator_classification_events')").fetchone()[0] is not None:
                owner.execute("ALTER TABLE public.creator_classification_events DISABLE TRIGGER "  # 0110
                              "creator_classification_events_append_only")
                owner.execute(f"DELETE FROM public.creator_classification_events WHERE streamer_id IN "
                              f"{synthetic_creators}", (SLUG_PREFIX + "%",))
                owner.execute("ALTER TABLE public.creator_classification_events ENABLE TRIGGER "
                              "creator_classification_events_append_only")
            for table in ("kyc_enforcement_events", "kyc_grace_grants", "kyc_restrictions", "creator_status_events",
                          "creator_image_uploads"):  # 0039: image records, RESTRICT, no DELETE for the API
                owner.execute(f"DELETE FROM public.{table} WHERE streamer_id IN {synthetic_creators}",
                              (SLUG_PREFIX + "%",))
            # through the owner: no runtime role deletes a creator (0135)
            owner.execute("DELETE FROM public.streamers WHERE streamer_slug LIKE %s", (SLUG_PREFIX + "%",))
        with fixture_db() as owner:  # 0049: every synthetic creation's creator_created alert (no FK to the creator)
            owner.execute("DELETE FROM public.system_alerts WHERE context->>'kind' = 'creator_created' "
                          "AND context->>'slug' LIKE %s", (SLUG_PREFIX + "%",))
        conn.execute("DELETE FROM public.platform_soundboard_slots WHERE audio_key LIKE %s OR audio_key LIKE %s",
                     (SLUG_PREFIX + "%", "hypersounds/" + SLUG_PREFIX + "%"))
        with fixture_db() as owner:  # KYC history is RESTRICT / append-only for the runtime roles (migration 0022)
            synthetic = "(SELECT id FROM public.users WHERE email::text LIKE %s)"
            owner.execute(f"DELETE FROM public.kyc_events WHERE user_id IN {synthetic}", ("%" + DOMAIN,))
            owner.execute(f"DELETE FROM public.kyc_sessions WHERE user_id IN {synthetic}", ("%" + DOMAIN,))
            for table in ("kyc_payout_holds", "kyc_pan_acknowledgements"):  # 0041: RESTRICT on the user
                owner.execute(f"DELETE FROM public.{table} WHERE user_id IN {synthetic}", ("%" + DOMAIN,))
            owner.execute("DELETE FROM public.kyc_webhook_events WHERE event_id LIKE %s", (SLUG_PREFIX + "%",))
        with fixture_db() as owner:
            # 0121: append-only, no foreign keys; only when a synthetic creator's record exists (as legal_acceptances)
            if owner.execute("SELECT to_regclass('public.obs_link_reveals') IS NOT NULL").fetchone()[0] \
                    and owner.execute("SELECT EXISTS (SELECT 1 FROM public.obs_link_reveals)").fetchone()[0]:
                with owner.transaction():
                    owner.execute("ALTER TABLE public.obs_link_reveals DISABLE TRIGGER obs_link_reveals_append_only")
                    owner.execute("DELETE FROM public.obs_link_reveals")  # a scratch database: synthetic rows only
                    owner.execute("ALTER TABLE public.obs_link_reveals ENABLE TRIGGER obs_link_reveals_append_only")
        with fixture_db() as owner:  # synthetic admins are not deletable by the runtime role (migration 0024)
            owner.execute("DELETE FROM public.stepup_rate_limits WHERE key IN (SELECT 'user:' || id FROM public.users "
                          "WHERE email::text LIKE %s)", ("%" + DOMAIN,))  # the verifier's own counters (0025)
            # 0091: legal records are append-only for every role and RESTRICT on the user, as is the legacy history.
            # Only when a synthetic record exists, and in one transaction: disabling a trigger is a catalog change,
            # and four of them committed one by one cost ~150 ms in every test. The fixture registry rows stay.
            if owner.execute("SELECT to_regclass('public.legal_acceptances') IS NOT NULL").fetchone()[0] \
                    and owner.execute("SELECT EXISTS (SELECT 1 FROM public.legal_acceptances a JOIN public.users u "
                                      "ON u.id = a.user_id WHERE u.email::text LIKE %s)",
                                      ("%" + DOMAIN,)).fetchone()[0]:
                with owner.transaction():
                    owner.execute("SET LOCAL synchronous_commit = off")  # scratch rows
                    owner.execute("ALTER TABLE public.legal_acceptances DISABLE TRIGGER legal_acceptances_append_only")
                    owner.execute("DELETE FROM public.legal_acceptances WHERE user_id IN "
                                  "(SELECT id FROM public.users WHERE email::text LIKE %s)", ("%" + DOMAIN,))
                    owner.execute("ALTER TABLE public.legal_acceptances ENABLE TRIGGER legal_acceptances_append_only")
            owner.execute("DELETE FROM public.terms_acceptances WHERE user_id IN "
                          "(SELECT id FROM public.users WHERE email::text LIKE %s)", ("%" + DOMAIN,))
            # cascades sessions and every step-up row (passkeys, challenges, grants, assurance; 0025)
            owner.execute("DELETE FROM public.users WHERE email::text LIKE %s", ("%" + DOMAIN,))
        conn.execute("DELETE FROM public.partner_api_keys WHERE partner_slug LIKE %s", (SLUG_PREFIX + "%",))
        conn.execute("DELETE FROM public.partner_signups WHERE partner_slug LIKE %s", (SLUG_PREFIX + "%",))
        conn.execute("DELETE FROM public.rate_limits WHERE ip_address LIKE %s", ("partner:" + SLUG_PREFIX + "%",))
        conn.execute("DELETE FROM public.request_nonces WHERE nonce LIKE %s OR nonce LIKE %s",
                     (SLUG_PREFIX + "%", "upload:" + SLUG_PREFIX + "%"))
        conn.execute("DELETE FROM public.rate_limits WHERE endpoint LIKE 'auth:%' OR endpoint LIKE 'admin:%' "
                     "OR endpoint LIKE 'upload:%' OR endpoint LIKE 'soundboard:%' OR endpoint LIKE 'payment:%' "
                     "OR endpoint LIKE 'transcription:%' OR endpoint LIKE 'realtime:%' OR endpoint LIKE 'obs:%' "
                     "OR endpoint LIKE 'bot:%' OR endpoint LIKE 'signup:%' OR endpoint LIKE 'agency%'")


def login(client, email, password=PASSWORD, headers=ORIGIN):
    return client.post("/api/v1/auth/login", json={"email": email, "password": password}, headers=headers)


def csrf_headers(resp) -> dict:
    return {**ORIGIN, "x-csrf-token": resp.json()["csrf_token"]}


def signed_in(client, email: str, **user_kwargs) -> dict:
    """Create a user, sign `client` in, return headers for state-changing requests."""
    make_user(email, **user_kwargs)
    resp = login(client, email)
    assert resp.status_code == 200, resp.text
    return csrf_headers(resp)


def live_session(user_id: str) -> str:
    """A live sign-in of an existing account; its session id."""
    with fixture_db() as conn:
        return conn.execute(
            "INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, absolute_expires_at) "
            "VALUES (%s, %s, %s, now() + interval '1 hour', now() + interval '1 hour') RETURNING id::text",
            (user_id, uuid.uuid4().hex * 2, uuid.uuid4().hex * 2)).fetchone()[0]


def make_admin(email: str, **user_kwargs) -> str:
    """An administrator who is signed in (0137: the database takes the name of no other one); the account's id."""
    user_id = make_user(email, role="admin", **user_kwargs)
    live_session(user_id)
    return user_id


def acting_admin():
    """An administrator with a live session, as a repository call names them (app.admin.account_history). Without a
    password, so it never counts as an administrator who can sign in."""
    from types import SimpleNamespace
    admin = make_user(f"acting-{uuid.uuid4().hex[:12]}" + DOMAIN, role="admin", password=None)
    return SimpleNamespace(user=SimpleNamespace(id=admin), session=SimpleNamespace(id=live_session(admin)))


class CaptureSender:
    def __init__(self) -> None:
        self.sent = []

    async def send(self, email) -> None:
        self.sent.append(email)

    def last_token(self) -> str:
        return parse_qs(urlparse(self.sent[-1].text.split("\n")[3]).query)["token"][0]


class FakeGoogle:
    """Stands in for GoogleOAuth: the id_token checks themselves are unit-tested separately."""

    def __init__(self) -> None:
        self.identity: GoogleIdentity | None = None
        self.seen = []
        self.asked = []  # (redirect_uri, claims) of each authorization URL (Q-126's confirmation)

    def authorization_url(self, state, nonce, verifier, *, redirect_uri=None, claims=None) -> str:
        self.asked.append((redirect_uri, claims))
        return "https://accounts.google.invalid/auth?state=" + state

    async def exchange(self, code, verifier, nonce, *, redirect_uri=None) -> GoogleIdentity:
        self.seen.append((code, verifier, nonce))
        if self.identity is None:
            raise GoogleAuthError("invalid_id_token")
        return self.identity


class LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record) -> None:
        self.records.append(str(record.__dict__))


class Browser:
    """A second browser (own cookie jar) on the SAME TestClient: the async DB pool is bound to the
    started client's event loop, so a separately constructed TestClient cannot be used."""

    def __init__(self, client: TestClient) -> None:
        self._client = client
        self.cookies = httpx.Cookies()

    def request(self, method: str, url: str, **kwargs):
        saved = httpx.Cookies(self._client.cookies)
        self._client.cookies = self.cookies
        try:
            return self._client.request(method, url, **kwargs)
        finally:
            self.cookies = httpx.Cookies(self._client.cookies)
            self._client.cookies = saved

    def get(self, url: str, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs):
        return self.request("POST", url, **kwargs)

    def patch(self, url: str, **kwargs):
        return self.request("PATCH", url, **kwargs)

    def put(self, url: str, **kwargs):
        return self.request("PUT", url, **kwargs)

    def delete(self, url: str, **kwargs):
        return self.request("DELETE", url, **kwargs)


def new_browser(client) -> Browser:
    return Browser(client)


def identifier(shown: str, base: str) -> str:
    """The stored URL behind a signed picture URL of the in-memory store (the bucket is private)."""
    from urllib.parse import urlsplit

    assert "X-Amz-Signature=" in shown, shown
    return f"{base}{urlsplit(shown).path.removeprefix('/bucket')}"
