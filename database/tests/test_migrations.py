"""Alembic round trip on a SCRATCH database (never production or the restore source).

Enabled when HYPERCHAT_TEST_MIGRATION_DSN points at a scratch database, e.g.
  postgresql+psycopg://hyperchat_migrator@/hyperchat_migtest?host=/var/run/postgresql&port=5432
"""

import hashlib
import hmac
import io
import os
import random
import re
import subprocess
import sys
import types
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from etl import kyc_provider_account, kyc_provider_config, razorpay_webhook_secret

DSN = os.environ.get("HYPERCHAT_TEST_MIGRATION_DSN", "")
pytestmark = pytest.mark.skipif(not DSN, reason="HYPERCHAT_TEST_MIGRATION_DSN not set")

DATABASE = Path(__file__).resolve().parents[1]
EXPECTED_TABLES = {
    "alembic_version", "users", "user_identities", "sessions", "password_reset_tokens", "streamers",
    "streamers_moderators", "obs_tokens", "streamer_payment_health", "payout_accounts", "platform_voice_tiers",
    "streamer_voice_tiers", "platform_soundboard_slots", "streamer_soundboard_slots", "soundboard_swap_log",
    "soundboard_tnc_acceptances", "terms_acceptances", "banned_donors", "api_keys", "partner_api_keys",
    "partner_signups", "donations", "order_lookup", "moderation_actions", "telegram_callback_mapping",
    "discord_callback_mapping", "tts_moderation_audit", "streamer_donator_totals", "request_nonces",
    "rate_limits", "system_alerts", "user_signups", "visits", "reviews", "user_queries", "contact_submissions",
    "user_invites", "payment_webhook_events", "jobs", "donation_transcripts", "realtime_outbox", "moderator_notifications",
    "d1_hash_import_ledger", "creator_status_events", "application_events", "kyc_sessions", "kyc_webhook_events",
    "kyc_events", "kyc_provider_config", "kyc_enforcement", "kyc_grace_grants", "kyc_restrictions",
    "kyc_enforcement_events", "webauthn_credentials", "stepup_challenges", "stepup_grants", "stepup_grant_effects",
    "session_assurance",
    "stepup_events", "stepup_rate_limits", "stepup_enforcement", "payment_integrity_events",
    "donation_credit_events", "donation_reversals",
    "payment_accounting_state", "payment_accounting_events", "payment_accounting_runs", "donation_accounting_evaluations",
    "creator_image_uploads",  # 0039
    "kyc_provider_accounts", "kyc_account_pins", "kyc_account_reservations", "kyc_account_events",  # 0040
    "kyc_document_policy", "kyc_payout_holds", "kyc_pan_acknowledgements",  # 0041
    "onboarding_settings", "onboarding_settings_events", "onboarding_activations",  # 0042
    "exchange_rates",  # 0050
    "user_email_tokens", "signup_confirm_tokens",  # 0051
    "payment_webhook_secrets", "payment_security_events",  # 0052
    "payment_recovery_events",  # 0053
    "payment_monitor_runs",  # 0054
    "stripe_webhook_secrets",  # 0058
    "streamer_name_changes",  # 0061 (T19)
    "agencies", "agency_applications", "agency_application_events",  # 0062
    "agency_accounts", "agency_owner_invites", "agency_sessions",  # 0063
    "agency_invitations", "agency_affiliations", "agency_affiliation_events",  # 0064
    "payment_integrity_pending",  # Stripe reversals stage A
    "exchange_rate_fetch_failures",  # 0065
    "ledger_entries", "ledger_creator_rates",  # shared ledger L1
    "agency_commission_rates", "agency_commission_policy",  # 0068
    "agency_status_events",  # 0070
    "agency_commission_accruals",  # 0073
    "agency_invoice_thresholds", "agency_commission_eligibility", "agency_payee_verifications",  # 0074
    "agency_invoices", "agency_invoice_events",  # 0074
    "ledger_payout_rules", "ledger_review_thresholds", "ledger_adjustments", "ledger_payout_instructions",  # 0075
    "ledger_payout_instruction_voids",  # 0075
    "donation_intents", "payment_refund_confirmations",  # 0076 (W1)
    "agency_invoice_document_scans",  # 0077
    "agency_signup_context",  # 0078
    "agency_password_reset_tokens",  # 0079
    "agency_for_cause_holds",  # 0080
    "agency_for_cause_decisions",  # 0080
    "agency_commission_hold_lifts",  # 0080
    "agency_commission_hold_lift_items",  # 0080
    "agency_margin_cost_inputs",  # 0081
    "agency_commission_loss_approvals",  # 0081
    "agency_commission_rate_margins",  # 0081
    "kyc_identity_matching_policy",  # 0082
    "kyc_identity_fingerprints",  # 0082
    "kyc_identity_match_cases",  # 0082
    "kyc_identity_match_resolutions",  # 0082
    "ledger_fx_provisional",  # 0083 (W7)
    "payment_payout_clearances", "payment_reversal_monitor_runs",  # 0084 (W4 B)
    "payment_evidence_mismatch_resolutions",  # 0084 (W4 B)
    "stripe_charge_snapshots",  # 0085 (W4 C)
    "stripe_reconciler_findings", "stripe_reconciler_resolutions", "payment_recovery_policy",  # 0088 (W8)
    "ledger_payout_approval_policy", "ledger_payout_batches", "ledger_payout_batch_lines",  # 0090
    "ledger_payout_batch_events", "ledger_payout_manifests",  # 0090
    "legal_document_kinds", "legal_documents", "legal_acceptances",  # 0091
    "legal_viewer_terms_switch",  # 0092
    "ledger_settlement_batches", "ledger_settlements", "ledger_settlement_states",  # 0094 (settlement records)
    "ledger_settlement_lines", "ledger_settlement_line_states", "ledger_settlement_matches",  # 0094
    "ledger_settlement_receipts", "ledger_settlement_reconciliations", "ledger_settlement_policy",  # 0094
    "ledger_stripe_posting_switch",  # 0096 (M-LB1)
    "ledger_payout_exports", "ledger_payout_export_deliveries",  # 0097
    "ledger_fx_settlements",  # 0098 (A1 settlement FX)
    "ledger_settlement_sync_requests", "ledger_settlement_sync_runs", "ledger_settlement_discrepancies",  # 0099
    "ledger_platform_reserve_limits", "ledger_platform_reserve_movements",  # 0101 (platform reserve)
    "agency_currency_precision", "agency_payout_countries",  # 0103 (international agencies)
    "agency_finance_switches",  # 0105 (G2 eligibility writer)
    "agency_invoice_payments", "agency_invoice_payment_voids",  # 0106 (agency payment records)
    "agency_invoice_payment_references",  # 0106 (derived: one row per reference ever recorded)
    "alert_delivery_state",  # 0107 (ALERT-1)
    "agency_classification_events",  # 0108 (OBS-2)
    "creator_classification_events",  # 0110 (Q-65)
    "email_deliveries", "email_delivery_state",  # 0112 (stored transactional emails)
    "agency_commission_releases",  # 0113 (administrators' commission releases)
    "admin_account_events",  # 0114 (the admin account history)
    "transcription_requests", "transcription_calls", "transcription_restarts",  # 0116
    "stepup_actor_records",  # 0117 (recorded administrator = passkey holder)
    "agency_profiles", "agency_profile_events",  # 0119 (agency profile and contacts)
    "agency_termination_requests",  # 0120 (termination requests)
    "obs_link_reveals", "obs_link_restore_checks",  # 0121 (own OBS links)
    "ledger_fx_share_settlements", "ledger_fx_refund_settlements", "ledger_fx_shares_switch",  # 0122 (final rate for both shares)
    "ledger_held_moves", "ledger_payout_instruction_donations", "ledger_held_funds_switch",  # 0123 (held funds)
    "ledger_creator_reserve_events", "ledger_payout_restore_confirmations", "ledger_payout_instruction_shares",  # 0150
    "ledger_reinstatement_marks", "ledger_reinstatement_notes",
    "ledger_settlement_transfers", "ledger_settlement_transfer_payouts", "ledger_settlement_transfer_retentions",  # 0124
    "ledger_settlement_retention_classes", "ledger_settlement_documents", "ledger_settlement_transfer_deductions",
    "report_settings", "report_versions",  # 0151 (monthly reports)
    "stripe_reconciler_last_seen",  # 0153 (Q92-G6)
    "razorpay_reconciler_runs",  # 0157 (Q92-G4)
    "payment_owner_reversal_records", "payment_full_check_marks",  # 0157 (Q92-G5)
    "ledger_settlement_sync_switches", "ledger_settlement_sync_config_reports",  # 0156 (sync controls)
    "administrator_persons", "provider_case_reports", "provider_case_answers", "provider_case_ends",  # 9159
}


def _cfg() -> Config:
    cfg = Config(str(DATABASE / "alembic.ini"))
    cfg.set_main_option("script_location", str(DATABASE / "migrations"))
    return cfg


def _libpq(dsn: str) -> str:
    return dsn.replace("postgresql+psycopg://", "postgresql://")


def _tables() -> set[str]:
    with psycopg.connect(_libpq(DSN)) as conn:
        return {r[0] for r in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")}


def test_db_name_is_scratch():
    with psycopg.connect(_libpq(DSN)) as conn:
        name = conn.execute("SELECT current_database()").fetchone()[0]
    assert name not in ("hyperchat", "hyperchat_restore_test", "hyperchat_dev"), "tests must use a scratch DB"


def test_round_trip_upgrade_downgrade_upgrade(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    assert _tables() == EXPECTED_TABLES
    command.downgrade(cfg, "base")
    assert _tables() <= {"alembic_version"}
    command.upgrade(cfg, "head")
    assert _tables() == EXPECTED_TABLES


def _actor_user_id() -> tuple | None:
    """(type, NOT NULL, has default, FK on-delete action, FK points at users) of moderation_actions.actor_user_id."""
    with psycopg.connect(_libpq(DSN)) as conn:
        # Catalog lookups only: the migrator has no USAGE on schema public outside SET ROLE.
        return conn.execute("""
            WITH t AS (SELECT oid, relname FROM pg_class WHERE relnamespace = 'public'::regnamespace
                       AND relname IN ('moderation_actions', 'users'))
            SELECT format_type(a.atttypid, a.atttypmod), a.attnotnull, a.atthasdef, c.confdeltype::text,
                   c.confrelid = (SELECT oid FROM t WHERE relname = 'users')
            FROM pg_attribute a
            LEFT JOIN pg_constraint c ON c.conrelid = a.attrelid AND c.contype = 'f' AND c.conkey = ARRAY[a.attnum]
            WHERE a.attrelid = (SELECT oid FROM t WHERE relname = 'moderation_actions')
              AND a.attname = 'actor_user_id' AND NOT a.attisdropped
        """).fetchone()


def test_0009_actor_user_id_round_trip(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    assert _actor_user_id() == ("uuid", False, False, None, None)  # nullable, no default; 0114 drops the foreign key
    command.downgrade(cfg, ScriptDirectory.from_config(cfg).get_revision("0114").down_revision)
    assert _actor_user_id() == ("uuid", False, False, "n", True)  # ON DELETE SET NULL
    command.downgrade(cfg, "0008")
    assert _actor_user_id() is None
    command.upgrade(cfg, "head")
    assert _actor_user_id() == ("uuid", False, False, None, None)


def _owner():
    """Migrator connection acting as the schema owner (as env.py runs migrations)."""
    conn = psycopg.connect(_libpq(DSN), autocommit=True)
    conn.execute("SET ROLE hyperchat_owner")
    return conn


def _payment_columns() -> dict:
    with _owner() as conn:
        rows = conn.execute("""
            SELECT table_name || '.' || column_name, data_type, is_nullable, column_default
            FROM information_schema.columns WHERE table_schema = 'public' AND (
                (table_name = 'streamers' AND column_name = 'razorpay_account')
                OR (table_name = 'donations' AND column_name IN ('payment_account', 'provider_payment_id')))
        """).fetchall()
    return {r[0]: r[1:] for r in rows}


MIGTEST = ("migtest-primary", "migtest-secondary", "migtest-null", "migtest-other")


def test_0010_payments_round_trip_and_account_backfill(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0009")
    assert _payment_columns() == {} and "payment_webhook_events" not in _tables()
    with _owner() as conn:
        conn.execute("DELETE FROM public.streamers WHERE streamer_slug = ANY(%s)", (list(MIGTEST),))
        for slug, key, secret in zip(MIGTEST, ("razorpay-keyid", "razorpay-keyid(test)", None, "razorpay-keyid"),
                                     ("razorpay-keysecret", "razorpay-keysecret(test)", None, "other-secret")):
            conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, razorpay_key_ref, "
                         "razorpay_secret_ref) VALUES (%s, 'Migration Test', %s, %s)", (slug, key, secret))
    try:
        command.upgrade(cfg, "0010")  # 0018 later folds 'secondary' into 'primary' (D6)
        assert _payment_columns() == {
            "streamers.razorpay_account": ("text", "YES", "'primary'::text"),
            "donations.payment_account": ("text", "YES", None),
            "donations.provider_payment_id": ("text", "YES", None),
        }
        with _owner() as conn:
            accounts = dict(conn.execute("SELECT streamer_slug, razorpay_account FROM public.streamers "
                                         "WHERE streamer_slug = ANY(%s)", (list(MIGTEST),)).fetchall())
            assert accounts == {"migtest-primary": "primary", "migtest-secondary": "secondary",
                                "migtest-null": None, "migtest-other": None}
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute("UPDATE public.streamers SET razorpay_account = 'tertiary' WHERE streamer_slug = %s",
                             (MIGTEST[0],))
            event = ("INSERT INTO public.payment_webhook_events (event_id, event_type, account, outcome, received_at) "
                     "VALUES (%s, 'payment.captured', 'primary', %s, now())")
            conn.execute(event, ("migtest-evt", "completed"))
            with pytest.raises(psycopg.errors.UniqueViolation):
                conn.execute(event, ("migtest-evt", "already_paid"))  # same event id twice
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(event, ("migtest-evt-2", "not-an-outcome"))
            unique = conn.execute("SELECT indexdef FROM pg_indexes WHERE indexname = "
                                  "'donations_provider_payment_key'").fetchone()[0]
            assert "UNIQUE" in unique and "WHERE (provider_payment_id IS NOT NULL)" in unique
        command.downgrade(cfg, "0009")
        assert _payment_columns() == {} and "payment_webhook_events" not in _tables()
        with _owner() as conn:  # the legacy name columns are untouched by the round trip
            refs = conn.execute("SELECT streamer_slug, razorpay_key_ref, razorpay_secret_ref FROM public.streamers "
                                "WHERE streamer_slug = ANY(%s) ORDER BY 1", (list(MIGTEST),)).fetchall()
            assert refs == [("migtest-null", None, None), ("migtest-other", "razorpay-keyid", "other-secret"),
                            ("migtest-primary", "razorpay-keyid", "razorpay-keysecret"),
                            ("migtest-secondary", "razorpay-keyid(test)", "razorpay-keysecret(test)")]
    finally:
        command.upgrade(cfg, "head")
        with _owner() as conn:
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = ANY(%s)", (list(MIGTEST),))
    with _owner() as conn:  # new creators get the primary account
        conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) VALUES ('migtest-new', 'New')")
        try:
            assert conn.execute("SELECT razorpay_account FROM public.streamers "
                                "WHERE streamer_slug = 'migtest-new'").fetchone()[0] == "primary"
        finally:
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest-new'")


MIG18 = ("migtest18-secondary", "migtest18-primary", "migtest18-null")


def _accounts18() -> dict:
    with _owner() as conn:
        return dict(conn.execute("SELECT streamer_slug, razorpay_account FROM public.streamers "
                                 "WHERE streamer_slug = ANY(%s)", (list(MIG18),)).fetchall())


HEAD = sorted(p.name[:4] for p in (DATABASE / "migrations" / "versions").glob("[0-9]*_*.py"))[-1]


def _version() -> str:
    with _owner() as conn:
        return conn.execute("SELECT version_num FROM public.alembic_version").fetchone()[0]


def test_0018_retires_secondary(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0017")
    try:
        with _owner() as conn:
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = ANY(%s)", (list(MIG18),))
            for slug, account in zip(MIG18, ("secondary", "primary", None)):
                sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, razorpay_account) "
                                   "VALUES (%s, 'Migration 18', %s) RETURNING id", (slug, account)).fetchone()[0]
            legacy = conn.execute(  # a legacy order of the NULL creator: no account recorded
                "INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, amount_inr, payment_status) "
                "VALUES (%s, 'migtest18-legacy', 'D', 10, 10, 'success') RETURNING id", (sid,)).fetchone()[0]
        command.upgrade(cfg, "0018")
        assert _accounts18() == {"migtest18-secondary": "primary", "migtest18-primary": "primary",
                                 "migtest18-null": None}
        with _owner() as conn:
            assert conn.execute("SELECT payment_account FROM public.donations WHERE id = %s",
                                (legacy,)).fetchone()[0] is None
            for statement in ("UPDATE public.streamers SET razorpay_account = 'secondary' WHERE streamer_slug = %s",
                              "UPDATE public.donations SET payment_account = 'secondary' WHERE order_id = %s"):
                with pytest.raises(psycopg.errors.CheckViolation):
                    conn.execute(statement, ("migtest18-primary" if "streamers" in statement else "migtest18-legacy",))
            conn.execute("UPDATE public.donations SET payment_account = 'primary' WHERE id = %s", (legacy,))
            conn.execute("UPDATE public.donations SET payment_account = NULL WHERE id = %s", (legacy,))
        command.downgrade(cfg, "0017")  # widens again; remaps nothing back
        assert _accounts18()["migtest18-secondary"] == "primary"
        with _owner() as conn:
            conn.execute("UPDATE public.donations SET payment_account = 'secondary' WHERE id = %s", (legacy,))
            conn.execute("UPDATE public.streamers SET razorpay_account = 'secondary' "
                         "WHERE streamer_slug = 'migtest18-secondary'")
        with pytest.raises(Exception, match="created on the secondary Razorpay account"):
            command.upgrade(cfg, "0018")  # an order on 'secondary' needs manual review: nothing changes
        assert _version() == "0017" and _accounts18()["migtest18-secondary"] == "secondary"
        with _owner() as conn:
            assert conn.execute("SELECT payment_account FROM public.donations WHERE id = %s",
                                (legacy,)).fetchone()[0] == "secondary"
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.donations WHERE order_id = 'migtest18-legacy'")
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = ANY(%s)", (list(MIG18),))
        command.upgrade(cfg, "head")


def _tnc_keys() -> set[str]:
    with _owner() as conn:
        return {r[0] for r in conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = "
                                           "'public.soundboard_tnc_acceptances'::regclass AND contype = 'u'")}


def test_0019_owner_specific_soundboard_terms(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0018")
    assert _tnc_keys() == {"UNIQUE (streamer_id, terms_version)"}
    insert = ("INSERT INTO public.soundboard_tnc_acceptances (streamer_slug, streamer_id, user_id, terms_version) "
              "VALUES ('migtest19', %s, %s, 'v1')")
    try:
        with _owner() as conn:
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest19'")
            conn.execute("DELETE FROM public.users WHERE email::text LIKE 'migtest19-%%'")
            a, b = (conn.execute("INSERT INTO public.users (email) VALUES (%s) RETURNING id",
                                 (f"migtest19-{n}@x.invalid",)).fetchone()[0] for n in "ab")
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, user_id) "
                               "VALUES ('migtest19', 'M19', %s) RETURNING id", (a,)).fetchone()[0]
            conn.execute(insert, (sid, a))
        command.upgrade(cfg, "0019")  # existing rows are kept as they are
        assert _tnc_keys() == {"UNIQUE (streamer_id, terms_version, user_id)"}
        with _owner() as conn:
            conn.execute(insert, (sid, b))  # a second owner accepts the same version
            with pytest.raises(psycopg.errors.UniqueViolation):
                conn.execute(insert, (sid, b))  # still once per owner
        with pytest.raises(Exception, match="acceptances by more than one owner"):
            command.downgrade(cfg, "0018")  # never deletes or merges an acceptance
        assert _version() == "0019" and _tnc_keys() == {"UNIQUE (streamer_id, terms_version, user_id)"}
        with _owner() as conn:
            assert conn.execute("SELECT count(*) FROM public.soundboard_tnc_acceptances WHERE streamer_id = %s",
                                (sid,)).fetchone()[0] == 2
            conn.execute("DELETE FROM public.soundboard_tnc_acceptances WHERE streamer_id = %s AND user_id = %s",
                         (sid, b))
        command.downgrade(cfg, "0018")
        assert _version() == "0018" and _tnc_keys() == {"UNIQUE (streamer_id, terms_version)"}
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest19'")  # cascades acceptances
            conn.execute("DELETE FROM public.users WHERE email::text LIKE 'migtest19-%%'")
        command.upgrade(cfg, "head")


MIG20 = "migtest20-%"


def _mig20_rows() -> list[tuple]:
    with _owner() as conn:
        return conn.execute("SELECT streamer_slug, status, user_id, updated_at FROM public.streamers "
                            "WHERE streamer_slug LIKE %s ORDER BY streamer_slug", (MIG20,)).fetchall()


def test_0020_creator_lifecycle_keeps_every_existing_creator(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0019")
    try:
        with _owner() as conn:
            conn.execute("DELETE FROM public.donations WHERE order_id = 'migtest20-d'")
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug LIKE %s", (MIG20,))
            conn.execute("DELETE FROM public.users WHERE email::text LIKE 'migtest20-%%'")
            owner = conn.execute("INSERT INTO public.users (email) VALUES ('migtest20-o@x.invalid') RETURNING id"
                                 ).fetchone()[0]
            owned = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, user_id) "
                                 "VALUES ('migtest20-a', 'A', %s) RETURNING id", (owner,)).fetchone()[0]
            conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) VALUES ('migtest20-b', 'B')")
            conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, status) "
                         "VALUES ('migtest20-p', 'P', 'pending')")
            conn.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, "
                         "amount_inr, payment_status) VALUES (%s, 'migtest20-d', 'D', 5, 'INR', 5, 'success')",
                         (owned,))
        before = _mig20_rows()
        command.upgrade(cfg, "0020")
        assert _mig20_rows() == before  # no status, owner or updated_at changed
        with _owner() as conn:
            assert conn.execute("SELECT streamer_slug, kyc_track, kyc_baseline_owner_id, "
                                "public.creator_donation_block(id) FROM public.streamers "
                                "WHERE streamer_slug LIKE %s ORDER BY streamer_slug", (MIG20,)).fetchall() == [
                ("migtest20-a", "legacy", owner, None),          # existing owned creator: still accepts donations
                ("migtest20-b", "legacy", None, None),           # existing unowned creator: unchanged
                ("migtest20-p", "legacy", None, "not_active")]   # existing pending creator: still not public
            new = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) "
                               "VALUES ('migtest20-n', 'N') RETURNING status, kyc_track").fetchone()
            assert new == ("pending", "standard")
            assert conn.execute("SELECT count(*) FROM public.donations WHERE order_id = 'migtest20-d'"
                                ).fetchone()[0] == 1
            conn.execute("UPDATE public.streamers SET status = 'suspended' WHERE streamer_slug = 'migtest20-b'")
        with pytest.raises(Exception, match="suspended creator"):
            command.downgrade(cfg, "0019")  # never drops a status it cannot represent
        assert _version() == "0020"
        with _owner() as conn:
            conn.execute("UPDATE public.streamers SET status = 'active' WHERE streamer_slug = 'migtest20-b'")
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest20-n'")
        command.downgrade(cfg, "0019")
        assert _version() == "0019"
        with _owner() as conn:
            assert conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) "
                                "VALUES ('migtest20-n', 'N') RETURNING status").fetchone()[0] == "active"
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.donations WHERE order_id = 'migtest20-d'")
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug LIKE %s", (MIG20,))
            conn.execute("DELETE FROM public.users WHERE email::text LIKE 'migtest20-%%'")
        command.upgrade(cfg, "head")


def test_0021_creator_applications_keep_existing_signups(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0020")
    cleanup = "DELETE FROM public.user_signups WHERE email LIKE 'migtest21-%%'"
    try:
        with _owner() as conn:
            conn.execute(cleanup)
            conn.execute("INSERT INTO public.user_signups (name, email, mobile_number) "
                         "VALUES ('Old', 'migtest21-old@x.invalid', '12345678')")
            before = conn.execute("SELECT id, name, email, mobile_number, created_at FROM public.user_signups "
                                  "WHERE email LIKE 'migtest21-%%'").fetchall()
        command.upgrade(cfg, "0021")
        with _owner() as conn:
            assert conn.execute("SELECT id, name, email, mobile_number, created_at FROM public.user_signups "
                                "WHERE email LIKE 'migtest21-%%'").fetchall() == before  # nothing rewritten
            assert conn.execute("SELECT review_status, streamer_id, invite_id FROM public.user_signups "
                                "WHERE email = 'migtest21-old@x.invalid'").fetchone() == ("legacy_unreviewed", None,
                                                                                         None)
            new = conn.execute("INSERT INTO public.user_signups (name, email, mobile_number) VALUES "
                               "('New', 'migtest21-new@x.invalid', '12345678') RETURNING id, review_status").fetchone()
            assert new[1] == "submitted"
            delete_rules = dict(conn.execute(
                "SELECT conrelid::regclass::text, confdeltype FROM pg_constraint WHERE contype = 'f' AND confrelid = "
                "'public.user_signups'::regclass AND conrelid IN ('public.user_invites'::regclass, "
                "'public.application_events'::regclass)").fetchall())
            assert delete_rules == {"user_invites": "r", "application_events": "r"}  # RESTRICT: no silent loss
            with pytest.raises(psycopg.errors.CheckViolation):  # approved needs its creator
                conn.execute("UPDATE public.user_signups SET review_status = 'approved' WHERE id = %s", (new[0],))
            conn.execute("UPDATE public.user_signups SET review_status = 'rejected', rejection_reason = 'x' "
                         "WHERE id = %s", (new[0],))
        with pytest.raises(Exception, match="reviewed application"):
            command.downgrade(cfg, "0020")  # never drops a review decision
        assert _version() == "0021"
        with _owner() as conn:
            conn.execute("DELETE FROM public.user_signups WHERE email = 'migtest21-new@x.invalid'")
        command.downgrade(cfg, "0020")
        assert _version() == "0020"
        with _owner() as conn:
            assert conn.execute("SELECT count(*) FROM public.user_signups WHERE email = 'migtest21-old@x.invalid'"
                                ).fetchone()[0] == 1
    finally:
        with _owner() as conn:
            conn.execute(cleanup)
        command.upgrade(cfg, "head")


WF22 = "6ff16570-fe12-4212-9647-b12b8898cc09"


def test_0022_kyc_core_changes_nothing_existing_and_guards_its_history(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0021")
    try:
        with _owner() as conn:
            conn.execute("DELETE FROM public.users WHERE email::text LIKE 'migtest22-%%'")
            uid = conn.execute("INSERT INTO public.users (email) VALUES ('migtest22-u@x.invalid') RETURNING id"
                               ).fetchone()[0]
            users_before = conn.execute("SELECT count(*), md5(string_agg(to_jsonb(u)::text, ',' ORDER BY id)) "
                                        "FROM public.users u").fetchone()
        command.upgrade(cfg, "0022")
        with _owner() as conn:
            assert conn.execute("SELECT count(*), md5(string_agg(to_jsonb(u)::text, ',' ORDER BY id)) "
                                "FROM public.users u").fetchone() == users_before
            assert conn.execute("SELECT public.user_kyc_approved(%s, 'sandbox')", (uid,)).fetchone()[0] is False
            conn.execute("INSERT INTO public.kyc_provider_config (environment, workflow_id, webhook_secret) "
                         "VALUES ('sandbox', %s, 'whsec_migtest_0123456789')", (WF22,))  # opens the workflow epoch
            since = conn.execute("SELECT workflow_since FROM public.kyc_provider_config").fetchone()[0]
            sid = conn.execute("INSERT INTO public.kyc_sessions (user_id, vendor_data, session_id, workflow_id, "
                               "environment) VALUES (%s, %s, gen_random_uuid(), %s, 'sandbox') "
                               "RETURNING session_id", (uid, str(uid), WF22)).fetchone()[0]
            assert conn.execute("SELECT public.kyc_record_provider_status(%s, 'Approved', now(), '{}'::jsonb, "
                                "'webhook', NULL)", (sid,)).fetchone()[0] == "applied"
            assert conn.execute("SELECT public.user_kyc_approved(%s, 'sandbox'), public.user_kyc_approved(%s, 'live')",
                                (uid, uid)).fetchone() == (True, False)  # a sandbox approval never counts live
            assert conn.execute("SELECT public.kyc_record_provider_status(%s, 'In Progress', now() - interval '1 h', "
                                "NULL, 'webhook', NULL)", (sid,)).fetchone()[0] == "stale"
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute("SELECT public.kyc_record_provider_status(%s, 'Bogus', now(), NULL, 'webhook', NULL)",
                             (sid,))
            # The trust boundary: no runtime role reads the webhook secret or calls the internal writers.
            for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_readonly"):
                assert conn.execute("SELECT has_table_privilege(%s, 'public.kyc_provider_config', 'SELECT')",
                                    (role,)).fetchone()[0] is False, role
            for function, allowed in (("kyc_record_provider_status(uuid, text, timestamptz, jsonb, text, uuid)", False),
                                      ("kyc_hmac_sha256(bytea, bytea)", False),
                                      ("kyc_receive_webhook(text, text, text)", True),
                                      ("kyc_apply_refresh(uuid, text, jsonb, timestamptz, uuid)", True),
                                      ("kyc_create_session(uuid, uuid, uuid, integer, text)", True)):
                assert conn.execute("SELECT has_function_privilege('hyperchat_app', %s, 'EXECUTE')",
                                    ("public." + function,)).fetchone()[0] is allowed, function
                assert conn.execute("SELECT has_function_privilege('hyperchat_worker', %s, 'EXECUTE')",
                                    ("public." + function,)).fetchone()[0] is False, function
            for table, privilege in (("kyc_sessions", "INSERT"), ("kyc_sessions", "UPDATE"), ("kyc_events", "INSERT"),
                                     ("kyc_webhook_events", "INSERT"), ("kyc_webhook_events", "DELETE"),
                                     ("kyc_webhook_events", "UPDATE")):
                assert conn.execute("SELECT has_table_privilege('hyperchat_app', %s, %s)",
                                    ("public." + table, privilege)).fetchone()[0] is False, (table, privilege)
        # The operator's tool stores the webhook secret (read from stdin, never argv).
        monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
        assert kyc_provider_config.main(["--environment", "sandbox", "--workflow-id", WF22, "--secret-stdin"]) == 2
        monkeypatch.setattr("sys.stdin", io.StringIO("  whsec_migtest_0123456789  \n"))
        assert kyc_provider_config.main(["--environment", "sandbox", "--workflow-id", WF22, "--secret-stdin"]) == 0
        with _owner() as conn:
            assert conn.execute("SELECT environment, workflow_id::text, application_id, webhook_secret "
                                "FROM public.kyc_provider_config").fetchall() == [
                ("sandbox", WF22, None, "whsec_migtest_0123456789")]
            # A secret rotation keeps the workflow epoch; a workflow change (even back) starts a new one.
            assert conn.execute("SELECT workflow_since FROM public.kyc_provider_config").fetchone()[0] == since
            assert conn.execute("SELECT public.user_kyc_approved(%s, 'sandbox')", (uid,)).fetchone()[0] is True
            conn.execute("UPDATE public.kyc_provider_config SET workflow_id = gen_random_uuid()")
            conn.execute("UPDATE public.kyc_provider_config SET workflow_id = %s, workflow_since = '2000-01-01'",
                         (WF22,))
            assert conn.execute("SELECT workflow_since FROM public.kyc_provider_config").fetchone()[0] > since
            assert conn.execute("SELECT public.user_kyc_approved(%s, 'sandbox')", (uid,)).fetchone()[0] is False
        with pytest.raises(Exception, match="KYC session"):
            command.downgrade(cfg, "0021")  # never drops verification history
        assert _version() == "0022"
        with _owner() as conn:
            conn.execute("DELETE FROM public.kyc_events WHERE user_id = %s", (uid,))
            conn.execute("DELETE FROM public.kyc_sessions WHERE user_id = %s", (uid,))
        command.downgrade(cfg, "0021")
        assert _version() == "0021"
    finally:
        with _owner() as conn:
            if "kyc_sessions" in _tables():
                conn.execute("DELETE FROM public.kyc_events WHERE user_id IN (SELECT id FROM public.users "
                             "WHERE email::text LIKE 'migtest22-%%')")
                conn.execute("DELETE FROM public.kyc_sessions WHERE user_id IN (SELECT id FROM public.users "
                             "WHERE email::text LIKE 'migtest22-%%')")
            conn.execute("DELETE FROM public.users WHERE email::text LIKE 'migtest22-%%'")
        command.upgrade(cfg, "head")


def _fk_action() -> str:
    with _owner() as conn:
        return conn.execute("SELECT confdeltype FROM pg_constraint "
                            "WHERE conname = 'creator_status_events_streamer_id_fkey'").fetchone()[0]


def _creator_snapshot(conn) -> tuple:
    return conn.execute("""
        SELECT (SELECT md5(string_agg(to_jsonb(s)::text, ',' ORDER BY id)) FROM public.streamers s),
               (SELECT md5(string_agg(to_jsonb(d)::text, ',' ORDER BY id)) FROM public.donations d),
               (SELECT md5(string_agg(to_jsonb(u)::text, ',' ORDER BY id)) FROM public.users u)""").fetchone()


def test_0023_enforcement_starts_inactive_changes_nothing_existing_and_guards_its_history(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0022")
    clean = ("DELETE FROM public.donations WHERE order_id LIKE 'migtest23-%%'",
             "DELETE FROM public.streamers WHERE streamer_slug LIKE 'migtest23-%%'",
             "DELETE FROM public.users WHERE email::text LIKE 'migtest23-%%'")
    try:
        with _owner() as conn:
            for sql in clean:
                conn.execute(sql)
            uid = conn.execute("INSERT INTO public.users (email) VALUES ('migtest23-u@x.invalid') RETURNING id"
                               ).fetchone()[0]
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, user_id, status, kyc_track, "
                               "kyc_baseline_owner_id) VALUES ('migtest23-legacy', 'L', %s, 'active', 'legacy', %s) "
                               "RETURNING id", (uid, uid)).fetchone()[0]
            conn.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, amount_inr) "
                         "VALUES (%s, 'migtest23-o1', 'D', 5, 'INR', 5)", (sid,))
            before = _creator_snapshot(conn)
            assert conn.execute("SELECT public.creator_donation_block(%s)", (sid,)).fetchone()[0] is None
        assert _fk_action() == "c"
        command.upgrade(cfg, "0023")
        with _owner() as conn:
            assert _creator_snapshot(conn) == before  # no creator, donation or user changes
            assert conn.execute("SELECT state, generation FROM public.kyc_enforcement").fetchone() == ("draft", 0)
            assert conn.execute("SELECT public.creator_donation_block(%s)", (sid,)).fetchone()[0] is None  # as PR1
            assert conn.execute("SELECT count(*) FROM public.kyc_enforcement_events").fetchone()[0] == 0
            for function, app_allowed in (("kyc_enforcement_activate(text, text)", False),
                                          ("kyc_enforcement_close(text, text)", False),
                                          ("kyc_grant_grace(uuid, integer, text, text)", False),
                                          ("kyc_acknowledge_restore(text, bigint, text)", False),
                                          ("kyc_donation_decision(uuid, text)", False),
                                          ("kyc_lift_restriction(uuid, uuid, text, text)", False),
                                          ("kyc_owner_decided(uuid, text)", False),
                                          ("kyc_change_creator_status(uuid, text, text, uuid, text, text)", False),
                                          ("kyc_restrict_creator(uuid, text, text, uuid)", True),
                                          ("kyc_revoke_grace(uuid, text, uuid)", True)):
                for role, allowed in (("hyperchat_app", app_allowed), ("hyperchat_worker", False)):
                    assert conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                                        (role, "public." + function)).fetchone()[0] is allowed, (role, function)
            assert conn.execute("SELECT has_function_privilege('hyperchat_lifecycle', "
                                "'public.kyc_change_creator_status(uuid, text, text, uuid, text, text)', 'EXECUTE')"
                                ).fetchone()[0] is True  # the dedicated role, and only it
            assert conn.execute("SELECT count(*) FROM information_schema.role_table_grants "
                                "WHERE grantee = 'hyperchat_lifecycle'").fetchone()[0] == 0  # no table access
            assert conn.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND prosecdef "
                                "AND has_function_privilege('public', oid, 'EXECUTE')").fetchone()[0] == 0
            conn.execute("SELECT public.kyc_restrict_creator(%s, 'admin_hold', NULL, NULL)", (sid,))
        assert _fk_action() == "r"  # deleting a creator no longer erases its status audit
        with pytest.raises(Exception, match="downgrade of 0023 stopped"):
            command.downgrade(cfg, "0022")  # never drops enforcement history
        assert _version() == "0023"
        with _owner() as conn:  # scratch only: remove the history, then the round trip works
            conn.execute("DELETE FROM public.kyc_enforcement_events")
            conn.execute("DELETE FROM public.kyc_restrictions")
            conn.execute("ALTER TABLE public.kyc_enforcement DISABLE TRIGGER kyc_enforcement_guard")
            conn.execute("UPDATE public.kyc_enforcement SET generation = 0")
            conn.execute("ALTER TABLE public.kyc_enforcement ENABLE TRIGGER kyc_enforcement_guard")
        command.downgrade(cfg, "0022")
        assert _version() == "0022" and _fk_action() == "c"
        with _owner() as conn:
            assert conn.execute("SELECT public.creator_donation_block(%s)", (sid,)).fetchone()[0] is None
    finally:
        with _owner() as conn:
            if "kyc_enforcement_events" in _tables():
                conn.execute("DELETE FROM public.kyc_enforcement_events")
                conn.execute("DELETE FROM public.kyc_restrictions")
            for sql in clean:
                conn.execute(sql)
        command.upgrade(cfg, "head")


def _auth_guards() -> set[str]:
    with _owner() as conn:
        return {r[0] for r in conn.execute("SELECT tgname FROM pg_trigger WHERE tgname LIKE 'aaa_auth_guard_%%'")}


def test_0024_admin_auth_boundary_round_trip(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    guards = {"aaa_auth_guard_users", "aaa_auth_guard_sessions", "aaa_auth_guard_user_identities",
              "aaa_auth_guard_password_reset_tokens", "aaa_auth_guard_user_invites"}
    assert _auth_guards() == guards
    with _owner() as conn:
        assert conn.execute("SELECT has_column_privilege('hyperchat_auth', 'public.users', 'email', 'UPDATE'), "
                            "has_table_privilege('hyperchat_auth', 'public.donations', 'SELECT'), "
                            "has_column_privilege('hyperchat_auth', 'public.streamers', 'status', 'UPDATE'), "
                            "has_column_privilege('hyperchat_auth', 'public.streamers', 'user_id', 'UPDATE')"
                            ).fetchone() == (True, False, False, True)
    command.downgrade(cfg, "0023")
    try:
        assert _auth_guards() == set()
        with _owner() as conn:
            assert conn.execute("SELECT has_table_privilege('hyperchat_auth', 'public.users', 'SELECT')"
                                ).fetchone()[0] is False
    finally:
        command.upgrade(cfg, "head")
    assert _auth_guards() == guards


STEPUP_TABLES = {"webauthn_credentials", "stepup_challenges", "stepup_grants", "stepup_grant_effects",
                 "session_assurance", "stepup_events", "stepup_rate_limits", "stepup_enforcement"}


def _stepup_privileges() -> dict:
    """{(role, table): privileges} on the step-up tables, and the enforcement state (None when absent)."""
    with _owner() as conn:
        rows = conn.execute("""
            SELECT r.rolname, c.relname, string_agg(p.priv, ',' ORDER BY p.priv)
            FROM pg_class c CROSS JOIN pg_roles r
            CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE']) AS p(priv)
            WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' AND c.relname = ANY(%s)
              AND r.rolname IN ('hyperchat_app', 'hyperchat_worker', 'hyperchat_auth', 'hyperchat_lifecycle',
                                'hyperchat_readonly', 'hyperchat_stepup')
              AND (has_table_privilege(r.oid, c.oid, p.priv) OR (p.priv IN ('INSERT', 'UPDATE', 'SELECT')
                   AND has_any_column_privilege(r.oid, c.oid, p.priv)))
            GROUP BY 1, 2
        """, (list(STEPUP_TABLES),)).fetchall()
        state = conn.execute("SELECT to_regclass('public.stepup_enforcement') IS NOT NULL").fetchone()[0] and             conn.execute("SELECT state FROM public.stepup_enforcement").fetchone()[0]
    return {(r[0], r[1]): r[2] for r in rows}, state


def test_0025_stepup_core_round_trip(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    privileges, state = _stepup_privileges()
    assert state == "draft"
    assert {role for role, _ in privileges} <= {"hyperchat_stepup", "hyperchat_app", "hyperchat_worker", "hyperchat_auth",
                                               "hyperchat_lifecycle"}
    # The API's roles read the enforcement state and nothing else (0007's default DML grants were revoked).
    assert {k: v for k, v in privileges.items() if k[0] != "hyperchat_stepup"} == {
        (role, "stepup_enforcement"): "SELECT"
        for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle")}
    assert {t: v for (r, t), v in privileges.items() if r == "hyperchat_stepup"} == {
        "webauthn_credentials": "INSERT,SELECT,UPDATE", "stepup_challenges": "INSERT,SELECT,UPDATE",
        "stepup_grants": "INSERT,SELECT", "session_assurance": "INSERT,SELECT,UPDATE", "stepup_events": "INSERT,SELECT",
        "stepup_rate_limits": "DELETE,INSERT,SELECT,UPDATE", "stepup_enforcement": "SELECT"}
    with _owner() as conn:  # only the sign count and last use of a passkey are updatable by the verifier
        assert conn.execute("SELECT has_column_privilege('hyperchat_stepup', 'public.webauthn_credentials', 'status', "
                            "'UPDATE'), has_column_privilege('hyperchat_stepup', 'public.webauthn_credentials', "
                            "'sign_count', 'UPDATE'), has_column_privilege('hyperchat_stepup', 'public.users', "
                            "'password_hash', 'SELECT')").fetchone() == (False, True, False)
    command.downgrade(cfg, "0024")
    try:
        assert not STEPUP_TABLES & _tables()
        with _owner() as conn:
            assert conn.execute("SELECT count(*) FROM pg_proc WHERE proname LIKE 'stepup%%'").fetchone()[0] == 0
            assert conn.execute("SELECT has_schema_privilege('hyperchat_stepup', 'public', 'USAGE'), "
                                "has_any_column_privilege('hyperchat_stepup', 'public.users', 'SELECT')"
                                ).fetchone() == (False, False)
    finally:
        command.upgrade(cfg, "head")
    assert STEPUP_TABLES <= _tables() and _stepup_privileges()[1] == "draft"


def _identity_guard() -> bool:
    with _owner() as conn:
        return conn.execute("SELECT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = "
                            "'aab_auth_guard_admin_identity_link')").fetchone()[0]


def test_0026_admin_identity_link_round_trip(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    assert _identity_guard()
    command.downgrade(cfg, "0025")
    try:
        assert not _identity_guard()
        with _owner() as conn:
            assert conn.execute("SELECT count(*) FROM pg_proc WHERE proname IN ('auth_guard_admin_identity_link', "
                                "'admin_link_google_identity')").fetchone()[0] == 0
    finally:
        command.upgrade(cfg, "head")
    assert _identity_guard()


def _stepup_guards() -> tuple[int, int]:
    """(0027's guard triggers, its functions)."""
    with _owner() as conn:
        return conn.execute("""
            SELECT (SELECT count(*) FROM pg_trigger WHERE tgname LIKE 'aac_stepup_guard_%%'),
                   (SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN (
                        'stepup_canonical_json', 'stepup_params_hash', 'stepup_authorize', 'stepup_effect_or_legacy',
                        'stepup_guard_streamers', 'stepup_guard_streamer_insert', 'stepup_guard_user_signups',
                        'stepup_guard_user_invites', 'stepup_guard_users', 'stepup_guard_partner_keys'))
        """).fetchone()


def _api_role_privileges() -> set:
    """Every table and function privilege the runtime roles hold in public (0027 must grant none). The UNION's column
    is text: relname is `name` (63 bytes), which would truncate a long function signature such as 0050's."""
    with _owner() as conn:
        return set(conn.execute("""
            SELECT r.rolname::text, c.relname::text, p.priv FROM pg_class c CROSS JOIN pg_roles r
            CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE']) AS p(priv)
            WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' AND r.rolname LIKE 'hyperchat\\_%%'
              AND r.rolname NOT IN ('hyperchat_owner', 'hyperchat_migrator') AND has_table_privilege(r.oid, c.oid, p.priv)
            UNION ALL
            SELECT r.rolname, f.oid::regprocedure::text, 'EXECUTE' FROM pg_proc f CROSS JOIN pg_roles r
            WHERE f.pronamespace = 'public'::regnamespace AND r.rolname LIKE 'hyperchat\\_%%'
              AND r.rolname NOT IN ('hyperchat_owner', 'hyperchat_migrator') AND has_function_privilege(r.oid, f.oid, 'EXECUTE')
        """).fetchall())


def test_0027_stepup_enforcement_round_trip(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    assert _stepup_guards() == (6, 10)
    # 0029's downgrade (on the way to 0026) restores the payment evidence grants, and 0031's restores the 0007
    # grants on donor totals and drops the credit audit: not 0027's concern (test_0029 / test_0031 pin those)
    # 0032's (reversal state, its function's EXECUTE for the API role) likewise
    evidence = ("payment_webhook_events", "payment_integrity_events", "streamer_donator_totals", "donation_reversals",
                "donation_accounting_apply(uuid,bigint,text,text[],text[])",
                "donation_credit_events",
                # 0034 (accounting state, its audit, runs, evaluation metadata, the API's state lock)
                "payment_accounting_state", "payment_accounting_events", "payment_accounting_runs",
                "donation_accounting_evaluations", "payment_accounting_lock_state()",
                # 0038 (onboarding invite exception): its function's EXECUTE for hyperchat_lifecycle, which the
                # downgrade below 0038 drops with the function; test_0038 pins that grant
                "onboarding_issue_invite(uuid,text,integer,uuid,boolean)",
                # 0039 (creator image records): hyperchat_app's SELECT, INSERT, UPDATE; test_0039 pins them
                "creator_image_uploads",
                # 0040 (several Didit accounts): its tables' and two functions' grants; test_0040 pins them
                "kyc_account_pins", "kyc_account_events", "kyc_account_reservations",
                "kyc_assign_account(uuid)", "kyc_create_session(uuid,uuid,uuid,integer,text,text)",
                # 0041 (PAN evidence): its tables' and three functions' grants; test_0041 pins them
                "kyc_document_policy", "kyc_payout_holds", "kyc_pan_acknowledgements",
                "kyc_pan_status(uuid,text)", "kyc_payout_hold(uuid)", "kyc_clear_payout_hold(uuid,uuid,text)",
                # 0042 (automatic activation): its tables' grants (app and readonly SELECT), the rule's two
                # functions (hyperchat_app) and the transition (hyperchat_lifecycle); test_0042 pins them
                "onboarding_settings", "onboarding_settings_events", "onboarding_activations",
                "onboarding_activation_block(uuid)", "onboarding_pan_covered(uuid)",
                "onboarding_auto_activate(uuid,text)",
                # 0050 (exchange rates): hyperchat_app's SELECT and its record function; test_0050 pins them
                "exchange_rates", "exchange_rates_record(date,numeric,numeric,numeric,numeric,numeric,numeric,numeric)",
                # 0051 (email verification): its two token tables' grants; test_0051 pins them exactly
                "user_email_tokens", "signup_confirm_tokens",
                # 0052 (payment authenticity, inert): the audit's readonly SELECT and the signer's and parser's
                # EXECUTE for hyperchat_app; test_0052 pins them exactly
                "payment_security_events", "razorpay_webhook_signer(bytea,text)", "razorpay_integrity_parse(bytea)",
                # 0052 (SEC-08): app and worker lose 0007's payout_accounts DML and SELECT; test_0052 pins it
                "payout_accounts",
                # 0053 (enforcement): the recovery audit's readonly SELECT, the receive definer (app) and the recovery
                # definer (hyperchat_payrecovery); test_0053 pins them exactly
                "payment_recovery_events",
                "razorpay_webhook_receive(bytea,text,text,timestamp with time zone,jsonb)",
                "payment_recover_captured(text,jsonb,text,text,text)",
                # 0054 (SEC-03): app and worker lose INSERT / UPDATE / DELETE on the outbox, jobs and alerts and
                # UPDATE / DELETE on moderation_actions; the writers' and the two new roles' EXECUTE; test_0054 pins them
                *TABLES_54, *(f.replace("public.", "").replace(", ", ",") for f in FUNCTIONS_54),
                # 0056 (order_lookup redirect): app loses UPDATE and worker loses all its order_lookup grants;
                # app keeps SELECT/INSERT/DELETE and readonly SELECT; test_0056 pins them
                "order_lookup",
                # 0058 (Stripe): the signer and receive definer EXECUTE for app (0058 self-check, HEAD_DELTAS)
                "stripe_webhook_signer(bytea,text)",
                "stripe_webhook_receive(bytea,text,timestamp with time zone,jsonb)",
                # 0061 (T19 display-name audit): app's SELECT, INSERT and readonly's SELECT; test_0061 pins them
                "streamer_name_changes",
                # 0062 (agency applications): app and readonly SELECT, the two definers' EXECUTE for app;
                # test_agency_runtime_privileges_are_exact pins them
                "agencies", "agency_applications", "agency_application_events",
                "agency_application_approve(uuid,uuid)", "agency_application_reject(uuid,uuid,text)",
                # 0063 (agency accounts): its tables' grants and the owner-invite definers; test_agency_accounts_*
                "agency_accounts", "agency_owner_invites", "agency_sessions",
                "agency_owner_invite_issue(uuid,uuid,text,integer)", "agency_owner_invite_accept(text,text)",
                "agency_owner_invite_withdraw(uuid,uuid)",
                # 0064 (agency invitations): its tables' grants and four functions' EXECUTE for app
                "agency_invitations", "agency_affiliations", "agency_affiliation_events",
                "agency_invitation_create(uuid,text,text,integer)", "agency_invitation_revoke(uuid,uuid)",
                "agency_invitation_redeem(text,uuid,text,text)", "agency_affiliation_resolve(uuid,uuid,text,text)",
                # 0065 (F-1): the rates unit's failure report and the stale check (rates role; the check also app)
                "exchange_rates_report_failure(text)", "exchange_rates_check_stale()",
                # shared ledger L1: readonly's SELECT on the entries and the poster role's EXECUTE on its two
                # writers; test_ledger_* and the migration's self-check pin them exactly
                "ledger_entries", "ledger_creator_rates", "ledger_post_donation(uuid)",
                "ledger_post_pending(integer)",
                # L-FEE-1: the API role's EXECUTE on the admin rate definer (the definer checks the admin)
                "ledger_creator_rate_set(uuid,integer,timestamp with time zone,text,uuid)",
                # 0068 (agency commission rates): app and readonly SELECT, the set definer for app
                "agency_commission_rates", "agency_commission_policy",
                "agency_commission_rate_set(uuid,uuid,integer,bigint,text)",
                # 0070 (agency termination): the terminate and close definers for app
                "agency_affiliation_terminate(uuid,uuid,text,text)", "agency_close(uuid,uuid,text,text)",
                "agency_status_events",
                # Stripe reversals stage A: the pending Stripe evidence (readonly SELECT); test_stripe_a_* pins it
                "payment_integrity_pending",
                # 0073 (commission accrual): readonly SELECT, the poster role's EXECUTE on the two posters; the
                # migration's self-check pins them exactly
                "agency_commission_accruals", "agency_commission_post(uuid)",
                "agency_commission_post_pending(integer)",
                # 0074 (invoicing): app and readonly SELECT on three tables, readonly on the two markers, the four
                # definers for app; the migration's self-check pins them exactly
                "agency_invoice_thresholds", "agency_invoices", "agency_invoice_events",
                "agency_commission_eligibility", "agency_payee_verifications",
                "agency_invoice_threshold_set(uuid,uuid,text,bigint,text)",
                "agency_invoice_submit(uuid,uuid,uuid,text,bigint,text,date,text,text,text,text,bigint,text,text)",
                "agency_invoice_decide(uuid,uuid,text,text)", "agency_invoice_balance(uuid)",
                # 0075 (ledger payout shadow): readonly SELECT on five tables, the ledger role's EXECUTE on the build;
                # the migration's self-check pins them exactly
                "ledger_payout_rules", "ledger_review_thresholds", "ledger_adjustments", "ledger_payout_instructions",
                "ledger_payout_instruction_voids", "ledger_payout_shadow_build(uuid,timestamp with time zone)",
                # 0076 (W1): app SELECT / INSERT on the intents, mark_final for app, the IP purge for app and worker,
                # readonly SELECT on the refund confirmations and their admin definer for app; the migration's
                # self-check pins them exactly
                "donation_intents", "payment_attempt_mark_final(text,jsonb)", "donation_intents_purge_ip(boolean)",
                "payment_refund_confirmations", "payment_refund_confirm(text,text,text)",
                "payment_capture_resolve(text,text,text)",  # 0134
                # 0077 (invoice scan, D2): app and readonly SELECT on the scan records, the scanner role's EXECUTE on
                # its two definers; the migration's self-check pins them exactly
                "agency_invoice_document_scans", "agency_invoice_scan_next()",
                "agency_invoice_scan_result(bigint,text,text,text,jsonb)",
                # 0078 (agency signups, CR-07): app's EXECUTE on four definers; the migration's self-check pins them
                "agency_signup_context_set(uuid,text,text,text)", "agency_signup_context_agency(uuid)",
                "agency_invitation_agency(text,text)", "agency_signup_redeem(uuid,text)",
                # 0079 (agency password reset): auth's EXECUTE on its two definers; the self-check pins them
                "agency_password_reset_issue(text,text,integer)", "agency_password_reset_redeem(text,text)",
                # 0080 (suspension and holds): app and readonly SELECT on the four records, app's EXECUTE on suspend
                # and reinstate, auth's on the access rule; the self-check pins them
                "agency_for_cause_holds", "agency_for_cause_decisions", "agency_commission_hold_lifts",
                "agency_commission_hold_lift_items",
                "agency_suspend(uuid,uuid,text,text)", "agency_reinstate(uuid,uuid,text)", "agency_portal_access(uuid)",
                # 0081 (margins): app and readonly SELECT on the three records, app's EXECUTE on the two admin views
                "agency_margin_cost_inputs", "agency_commission_loss_approvals", "agency_commission_rate_margins",
                "agency_commission_margins(uuid)", "agency_commission_margin_warnings()",
                # 0082 (PAN identity matching): app's EXECUTE on its three definers; the self-check pins them
                "kyc_identity_fingerprint_record(uuid,text,text)", "kyc_identity_match_resolve(uuid,text,text)",
                "kyc_identity_match_cases_list()",
                # 0083 (W7): readonly SELECT on the FX records, the ledger role's EXECUTE on the two Stripe posters;
                # the migration's self-check pins them exactly
                "ledger_fx_provisional", "ledger_post_stripe_donation(uuid)", "ledger_post_stripe_pending(integer)",
                # 0084 (W4 B): readonly SELECT on the clearances; the block rows, gate, clearance, settle-failure and
                # reversal monitor definers for readonly / ledger / app / paymonitor; the migration's self-check and
                # test_payout_blocks_* pin them
                "payment_payout_clearances", "payment_payout_block_rows()", "payment_payout_gate()",
                "payment_payout_clearance_issue(timestamp with time zone,timestamp with time zone,interval)",
                "payment_payout_clearance_check(uuid,text)", "payment_accounting_settle_failed(uuid,text)",
                "payment_reversal_monitor(bigint)", "payment_reversal_monitor_failed(text)",
                "payment_reversal_monitor_runs", "payment_evidence_mismatch_resolutions",
                # 0085 (W4 C): readonly SELECT on the charge snapshots; resolve-both and the parser owner only
                "stripe_charge_snapshots", "payment_accounting_resolve_both(uuid,bigint,bigint)",
                "stripe_charge_parse(bytea)",
                # 0088 (W8): the monitor definers by their new signatures (the old ones come back on the downgrade),
                # the coverage, the reconciler and the Stripe recovery; readonly SELECT on the three new tables
                "payment_monitor_alert(text,text,text)", "payment_monitor_alert(text,text,text,text)",
                "payment_monitor_heartbeat(boolean,integer,integer,text)",
                "payment_monitor_heartbeat(text,boolean,integer,integer,text,timestamp with time zone,"
                "timestamp with time zone)",
                "payment_stripe_coverage()", "payment_reconciler_record(jsonb)", "payment_monitor_expiry_alerts()",
                "payment_recover_captured_stripe(text,jsonb,text,text,text)", "stripe_reconciler_findings",
                "stripe_reconciler_resolutions", "payment_recovery_policy",
                # 0090 (payout batches, shadow): app and readonly SELECT on four tables, readonly on the policy, the
                # ledger role's walker functions and the app's three step-up definers; the self-check pins them
                "ledger_payout_approval_policy", "ledger_payout_batches", "ledger_payout_batch_lines",
                "ledger_payout_batch_events", "ledger_payout_manifests",
                "ledger_payout_walk_prepare(timestamp with time zone)",
                "ledger_payout_walk_candidates(timestamp with time zone)",
                "ledger_payout_batch_close(timestamp with time zone)", "ledger_payout_batch_approve(bigint,text)",
                "ledger_payout_batch_reject(bigint,text)", "ledger_payout_manifest_build(bigint)",
                # 0091 (legal acceptance): app SELECT on the three legal tables and EXECUTE on its three functions;
                # test_0091 pins the round trip
                "legal_document_kinds", "legal_documents", "legal_acceptances", "legal_status(uuid,text)",
                "legal_record(uuid,uuid,text,text,text,text,text)", "legal_activation_block(uuid)",
                # 0092 (L-C): app SELECT on the viewer terms switch; test_0092 pins the round trip
                "legal_viewer_terms_switch",
                # 0093 (admin ledger reads): app's EXECUTE on its three read-only definers; the migration's self-check
                # pins them exactly and test_0093 the round trip
                "ledger_admin_summary(uuid,uuid)", "ledger_admin_fx(uuid,uuid,integer)",
                "ledger_admin_entries(uuid,uuid,text,timestamp with time zone,timestamp with time zone,integer,integer)",
                # 0094 (settlement records): readonly SELECT on the nine tables, app's EXECUTE on the five definers
                # (everything else, the receipt entry included, owner-only); the migration's self-check pins them exactly
                "ledger_settlement_batches", "ledger_settlements", "ledger_settlement_states", "ledger_settlement_lines",
                "ledger_settlement_line_states", "ledger_settlement_matches", "ledger_settlement_receipts",
                "ledger_settlement_reconciliations", "ledger_settlement_policy",
                "ledger_settlement_import(text,text,text,bigint,text,text,jsonb)",
                "ledger_settlement_preview(uuid,text,text,jsonb)", "ledger_settlement_batches_list()",
                "ledger_settlement_receipts_list()", "ledger_settlement_reconciliations_list(text,boolean)",
                # 0096 (M-LB1): the poster's EXECUTE on the gated Stripe walker; the migration's self-check
                # pins it exactly and test_0096 the round trip
                "ledger_post_stripe_pending_gated(integer)",
                # 0097 (payout export): readonly SELECT on both, app SELECT on the deliveries (no body), the app's
                # one step-up export definer; the migration's self-check pins them
                "ledger_payout_exports", "ledger_payout_export_deliveries", "ledger_payout_export_batch(bigint)",
                # 0098 (A1): readonly SELECT on the FX settlement records (its definers are owner-only);
                # the migration's self-check pins it and test_0098 the round trip
                "ledger_fx_settlements",
                # 0099 (A5 settlement sync): readonly SELECT on the three sync records; hyperchat_settle's EXECUTE on
                # its five writers, the worker's on the stale check, app's on the three admin definers; the
                # migration's self-check pins them exactly
                "ledger_settlement_sync_requests", "ledger_settlement_sync_runs", "ledger_settlement_discrepancies",
                "ledger_settlement_sync_start(text,integer,integer,integer)",
                "ledger_settlement_sync_apply(uuid,text,text,text,text,bigint,jsonb)",
                "ledger_settlement_sync_report(uuid,text,text)",
                "ledger_settlement_sync_finish(uuid,boolean,text,timestamp with time zone,integer)",
                "ledger_settlement_sync_check_stale()", "ledger_settlement_sync_request(text)",
                "ledger_settlement_sync_overview()", "ledger_settlement_discrepancies_list(text)",
                # 0101 (platform reserve): readonly SELECT on its two tables (its functions are owner-only); the
                # migration's self-check pins it and test_0101 the round trip
                "ledger_platform_reserve_limits", "ledger_platform_reserve_movements",
                # 0102 (creator fee hardening): the rate history reader (EXECUTE hyperchat_app); test_0102 pins it
                "ledger_admin_creator_rates(uuid,uuid,integer,integer)",
                # 0103 (international agencies): app and readonly SELECT on the currencies, readonly on the countries,
                # the availability reader for app; the migration's self-check pins them exactly
                "agency_currency_precision", "agency_payout_countries", "agency_payout_availability(uuid)",
                # 0104 (G7): the verification and activation definers for app; the self-check pins them exactly
                "agency_verification_record(uuid,uuid,text,jsonb,jsonb,text)", "agency_affiliation_activate(uuid,uuid)",
                # 0105 (G2): readonly SELECT on the switches, the pending walker for the ledger poster only
                "agency_finance_switches",
                "agency_commission_eligibility_post_pending(integer,bigint)",
                # 0106 (payment records): app and readonly SELECT on both records, readonly alone on the derived
                # reference table, app's EXECUTE on record, correct and void, hyperchat_ledger's on the payable
                # predicate; the self-check pins them exactly
                "agency_invoice_payments", "agency_invoice_payment_voids", "agency_invoice_payment_references",
                "agency_invoice_payment_record(uuid,uuid,date,text,text,text,text)",
                "agency_invoice_payment_correct(uuid,uuid,uuid,date,text,text,text,text,text)",
                "agency_invoice_payment_void(uuid,uuid,text)", "agency_invoices_payable(timestamp with time zone)",
                # 0107 (ALERT-1): the delivery role's EXECUTE on the batch pair, app and readonly on the counts;
                # test_0107 pins the round trip
                "system_alert_claim_batch()", "system_alert_batch_delivered(uuid[],text,text)", "alert_delivery_health()",
                "system_alert_delivery_status(timestamp with time zone,jsonb)", "alert_next_attempt_at()",
                "system_alert_channel_wait(double precision)",
                # 0108 (OBS-2): app and readonly SELECT on the history, app's EXECUTE on the one writer
                "agency_classification_events", "agency_classify(uuid,uuid,text,text)",
                # 0110 (Q-65): the same for creators
                "creator_classification_events", "creator_classify(uuid[],uuid,text,text)",
                # 0111 (payable balance read): readonly's EXECUTE on these two; test_0111 pins the round trip
                "ledger_payout_figures(uuid,timestamp with time zone)", "ledger_rule_tds(bigint,integer)",
                # 0112 (stored emails): app and readonly SELECT on both tables, app's EXECUTE on its four functions;
                # test_0112 pins the round trip
                "email_deliveries", "email_delivery_state", "email_delivery_collect()",
                "email_delivery_claim(uuid,text)", "email_delivery_settle(uuid,integer,text,text,text)",
                "email_delivery_request_receipt(text)",
                # 0113 (commission releases): app and readonly SELECT on the record, app's EXECUTE on its two functions
                "agency_commission_releases", "agency_commission_releasable(uuid)",
                "agency_commission_release(uuid,uuid[],bigint,text,text,text)",
                # 0114 (the admin account history): app and readonly SELECT, EXECUTE on the writer and the closed list
                "admin_account_events", "admin_closed_history(timestamp with time zone,timestamp with time zone)",
                "admin_account_record(text,uuid,uuid,uuid,uuid,text[],text,text,boolean,boolean,integer)",
                # 0116: the transcription records and their writers; test_0116 pins the round trip
                "transcription_requests", "transcription_calls", "transcription_restarts",
                "transcription_request(uuid)", "transcription_reserve(uuid,bigint)",
                "transcription_outcome(uuid,bigint,integer,text)", "transcription_save(uuid,bigint,integer,text,text)",
                "transcription_state()",
                # 0117: readonly SELECT on the records; the migration's self-check pins it
                "stepup_actor_records",
                # 0119 (agency profile): app and readonly SELECT on both records, app's EXECUTE on the two definers;
                # the migration's self-check pins them exactly
                "agency_profiles", "agency_profile_events", "agency_profile_update(uuid,jsonb)",
                "agency_profile_logo_set(uuid,jsonb)",
                # 0120 (termination requests): app and readonly SELECT on the records, app's EXECUTE on the four
                # definers; the migration's self-check pins them exactly
                "agency_termination_requests", "agency_termination_request_create_agency(uuid,uuid,text)",
                "agency_termination_request_create_creator(uuid,uuid,text)",
                "agency_termination_request_withdraw(uuid,uuid,uuid)",
                "agency_termination_request_decide(uuid,uuid,text,text)",
                # 0121 (own OBS links): the reveal records, the restore checks and the link's home; test_0121 pins them
                "obs_link_reveals", "obs_link_restore_checks", "obs_link_home()",
                # 0122: readonly SELECT on two, the poster's EXECUTE on the gated walker; its self-check pins them and
                # test_0122 the round trip
                "ledger_fx_share_settlements", "ledger_fx_refund_settlements",
                "ledger_fx_shares_pending_gated(integer)",
                # 0123: likewise, and readonly's EXECUTE on the two functions behind the payout figures
                "ledger_held_moves", "ledger_payout_instruction_donations", "ledger_held_pending_gated(integer)",
                "ledger_payout_exported(uuid,timestamp with time zone)",
                "ledger_payout_donations(uuid,timestamp with time zone)",
                # 0124: readonly SELECT on the new tables, app's EXECUTE on four definers; the self-check pins both
                "ledger_settlement_transfers", "ledger_settlement_transfer_payouts", "ledger_settlement_transfer_retentions",
                "ledger_settlement_retention_classes", "ledger_settlement_documents",
                "ledger_settlement_transfer_deductions", "ledger_settlement_transfer_preview(uuid,jsonb)",
                "ledger_settlement_transfer_record(jsonb)", "ledger_settlement_transfers_list()",
                "ledger_settlement_receipt_record(text,text,text,text,text,bigint,date,text,text,bigint,jsonb)",
                # 0136: how an administrator was established, for the audit log; test_0136 pins the round trip
                "admin_record_proof(text,text)",
                # 0150: readonly SELECT on the five new tables and EXECUTE on the three functions behind the payout figures,
                # app's EXECUTE on ten definers; the self-check pins them
                "ledger_creator_reserve_events", "ledger_payout_restore_confirmations", "ledger_donation_arrived(uuid)",
                "ledger_payout_instruction_shares", "ledger_reinstatement_marks", "ledger_reinstatement_notes",
                "ledger_payout_shares(uuid,timestamp with time zone,bigint,bigint)", "ledger_payout_batch_stopped(bigint)",
                "ledger_creator_reserve_preview(uuid,uuid,bigint)",
                "ledger_creator_reinstatements_list(uuid,uuid,integer,integer)",
                "ledger_creator_reserve_steps(uuid)",
                "ledger_creator_reserve_record(uuid,text,text,bigint,bigint,integer,text,text,text,date,text,text,"
                "timestamp with time zone)",
                "ledger_shadow_adjustment_record(uuid,text,bigint,text,text,text,bigint,bigint,timestamp with time zone,text,"
                "bigint)",
                "ledger_payout_restore_confirm(text,text,bigint,bigint,bigint,bigint,text,text,text)",
                "ledger_creator_reserves_list(uuid,uuid,integer,integer)",
                "ledger_creator_adjustments_list(uuid,uuid,integer,integer)", "ledger_payout_restore_state(uuid)",
                "ledger_creator_reserve_own(uuid)",
                # 0151 (monthly reports): readonly SELECT on the two tables; the ledger role's two timer doors and
                # the app's six definers; the migration's self-check pins them exactly
                "report_settings", "report_versions", "report_generate_month(text,uuid,date)", "report_due(timestamp with time zone)",
                "report_request_range(uuid,text,uuid,date,date)", "report_correct(uuid,text)", "report_admin_list(uuid,text,uuid,integer,integer)", "report_admin_get(uuid,uuid)", "agency_statement_list(uuid,integer,integer)", "agency_statement_get(uuid,uuid)",
                # 0153 (Q92-G6): readonly SELECT on its table, written only by payment_reconciler_record; test_0153
                "stripe_reconciler_last_seen",
                # 0157 (Q92-G4): readonly SELECT on the listing runs, the monitor's two definers; test_0157
                "razorpay_reconciler_runs", "payment_razorpay_coverage()",
                "payment_razorpay_reconciler_record(jsonb,"
                "timestamp with time zone,timestamp with time zone,text)",
                # 0157 (Q92-G5): the owner's records, the view both sources are read through and the restore mark
                "payment_owner_reversal_records", "payment_evidence_rows", "payment_full_check_marks",
                "payment_owner_reversal_record(uuid,jsonb,timestamp with time zone,text,text)",
                # 0154 (creator fee read): EXECUTE hyperchat_app; test_0154 pins it
                "ledger_admin_creator_fee(uuid,uuid)",
                # 0155 (settlement lines read): EXECUTE hyperchat_app; test_0155 pins it
                "ledger_admin_settlement_lines(uuid,text,text,integer,integer)",
                # 0156 (sync controls): readonly SELECT on the switch and configuration records, app's EXECUTE on the
                # switch writer, hyperchat_settle's on the configuration report; the self-check and test_0156 pin them
                "ledger_settlement_sync_switches", "ledger_settlement_sync_config_reports",
                "ledger_settlement_sync_switch_set(text,boolean,text)",
                "ledger_settlement_sync_config_report(text,boolean)",
                # 9159 (a second person): both views readable where payment_integrity_current is, the functions in them
                # too, app's EXECUTE on report, answer and read, the monitor's on its list; the self-check pins them
                "payment_provider_current", "payment_case_current", "provider_case_proofs", "recovery_is_outside(uuid)",
                "recovery_outside_at(uuid)", "provider_case_report(text,text,text,text,text,text,boolean)",
                "provider_case_answer(uuid,text,text,text,text,boolean)", "provider_case_read(uuid,text)",
                "provider_cases_unread(text[],integer)")
    # 0059: app and worker lose DELETE on donations and its downgrade restores it; test_0059 pins it. 0091: app and
    # worker lose INSERT, UPDATE and DELETE on terms_acceptances and its downgrade restores them; test_0091 pins it.
    # Only these privileges are excluded: every other donations and terms_acceptances privilege is still compared.
    moved = {("hyperchat_app", "donations", "DELETE"), ("hyperchat_worker", "donations", "DELETE")} | {
        (role, "terms_acceptances", priv) for role in ("hyperchat_app", "hyperchat_worker")
        for priv in ("INSERT", "UPDATE", "DELETE")} | {  # 0116: transcripts are written by transcription_save only
        (role, "donation_transcripts", priv) for role in ("hyperchat_app", "hyperchat_worker")
        for priv in ("INSERT", "UPDATE", "DELETE")}
    # 0118: the sign-in tables' table rights of app, worker and readonly (app keeps two deletes, compared here) and the
    # import ledger's, which its downgrade restores, and what it gives; test_0118 pins both directions.
    sign_in = ("users", "sessions", "user_identities", "password_reset_tokens", "user_invites", "user_email_tokens")
    moved |= {(role, t, priv) for role in ("hyperchat_app", "hyperchat_worker") for t in sign_in
              for priv in ("SELECT", "INSERT", "UPDATE", "DELETE")
              if not (role == "hyperchat_app" and priv == "DELETE" and t in ("sessions", "user_invites"))}
    moved |= {("hyperchat_app", "d1_hash_import_ledger", priv) for priv in ("SELECT", "INSERT")}
    moved |= {("hyperchat_readonly", t, "SELECT") for t in sign_in}
    # 0135: whole-table writes become column writes (or none), which its downgrade restores; test_0135 pins both sides
    moved |= {("hyperchat_app", "application_events", "INSERT"), ("hyperchat_app", "creator_status_events", "INSERT"),
              ("hyperchat_app", "streamers", "DELETE"), ("hyperchat_worker", "streamers", "DELETE"),
              ("hyperchat_auth", "users", "INSERT"), ("hyperchat_auth", "users", "UPDATE")}
    given = {("hyperchat_auth", "kyc_revoke_grace(uuid,text,uuid)", "EXECUTE"),
             ("hyperchat_auth", "d1_hash_import_ledger", "SELECT"), ("hyperchat_auth", "d1_hash_import_ledger", "INSERT"),
             ("hyperchat_app", "password_reset_tokens_purge(boolean)", "EXECUTE"),
             ("hyperchat_app", "user_email_tokens_purge(boolean)", "EXECUTE")}
    kept = lambda privileges: {p for p in privileges if p[1] not in evidence and p not in moved | given}  # noqa: E731
    with_guards = kept(_api_role_privileges())
    at_head = _api_role_privileges()  # each exclusion names a real head privilege (not a typo that hides nothing)
    assert ("hyperchat_app", "donations", "UPDATE") in at_head and not moved & at_head and given <= at_head
    assert ("hyperchat_lifecycle", "onboarding_issue_invite(uuid,text,integer,uuid,boolean)", "EXECUTE") in at_head
    assert ("hyperchat_app", "creator_image_uploads", "INSERT") in at_head
    assert ("hyperchat_app", "kyc_assign_account(uuid)", "EXECUTE") in at_head
    assert ("hyperchat_app", "kyc_pan_acknowledgements", "INSERT") in at_head
    assert ("hyperchat_app", "kyc_clear_payout_hold(uuid,uuid,text)", "EXECUTE") in at_head
    assert ("hyperchat_app", "onboarding_settings", "SELECT") in at_head
    assert ("hyperchat_readonly", "onboarding_settings_events", "SELECT") in at_head
    assert ("hyperchat_app", "onboarding_activations", "SELECT") in at_head
    assert ("hyperchat_app", "onboarding_activation_block(uuid)", "EXECUTE") in at_head
    assert ("hyperchat_app", "onboarding_pan_covered(uuid)", "EXECUTE") in at_head
    assert ("hyperchat_lifecycle", "onboarding_auto_activate(uuid,text)", "EXECUTE") in at_head
    assert ("hyperchat_app", "exchange_rates", "SELECT") in at_head
    record_sig = "exchange_rates_record(date,numeric,numeric,numeric,numeric,numeric,numeric,numeric)"
    writer = _rates_writer65()  # 0065 (F-1) moved the rate writer to hyperchat_rates
    assert (writer, record_sig, "EXECUTE") in at_head, (_version(), _record_acl_0050())
    assert (("hyperchat_app", record_sig, "EXECUTE") in at_head) is (writer == "hyperchat_app")
    assert ("hyperchat_auth", "user_email_tokens", "INSERT") in at_head
    assert ("hyperchat_app", "signup_confirm_tokens", "INSERT") in at_head
    assert ("hyperchat_readonly", "payment_security_events", "SELECT") in at_head
    assert ("hyperchat_app", "razorpay_webhook_signer(bytea,text)", "EXECUTE") in at_head
    assert ("hyperchat_app", "razorpay_integrity_parse(bytea)", "EXECUTE") in at_head
    assert ("hyperchat_readonly", "payout_accounts", "SELECT") in at_head
    assert ("hyperchat_readonly", "payment_recovery_events", "SELECT") in at_head
    assert ("hyperchat_app", "razorpay_webhook_receive(bytea,text,text,timestamp with time zone,jsonb)",
            "EXECUTE") in at_head
    assert ("hyperchat_payrecovery", "payment_recover_captured(text,jsonb,text,text,text)", "EXECUTE") in at_head
    assert ("hyperchat_app", "stripe_webhook_signer(bytea,text)", "EXECUTE") in at_head
    assert ("hyperchat_app", "stripe_webhook_receive(bytea,text,timestamp with time zone,jsonb)", "EXECUTE") in at_head
    assert ("hyperchat_app", "realtime_emit(uuid,text,uuid,jsonb)", "EXECUTE") in at_head
    assert ("hyperchat_alertdelivery", "system_alert_claim(integer,double precision)", "EXECUTE") in at_head
    for priv in ("SELECT", "INSERT", "DELETE"):  # 0056: order_lookup re-scoped; worker and UPDATE are gone
        assert ("hyperchat_app", "order_lookup", priv) in at_head
    assert ("hyperchat_readonly", "order_lookup", "SELECT") in at_head
    assert ("hyperchat_worker", "order_lookup", "SELECT") not in at_head
    command.downgrade(cfg, "0026")
    try:
        assert _stepup_guards() == (0, 0)
        # 0027 neither granted nor restored anything to any API role
        assert kept(_api_role_privileges()) == with_guards
        assert _stepup_privileges()[1] == "draft"  # the enforcement state is 0025's and survives
    finally:
        command.upgrade(cfg, "head")
    assert _stepup_guards() == (6, 10) and kept(_api_role_privileges()) == with_guards


def _rollback_function() -> tuple[bool, bool]:
    """(stepup_enforcement_draft exists, stepup_enforcement.change_reason exists)."""
    with _owner() as conn:
        return conn.execute("""
            SELECT to_regprocedure('public.stepup_enforcement_draft(text, text)') IS NOT NULL,
                   EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = 'public'
                           AND table_name = 'stepup_enforcement' AND column_name = 'change_reason')
        """).fetchone()


def _activate_function() -> tuple[bool, list]:
    """(stepup_enforcement_activate exists, every role but the owner that holds EXECUTE on it). A catalog sweep over
    every hyperchat role (superusers aside) plus PUBLIC, not a list, so a missed or later role is caught too."""
    with _owner() as conn:
        exists = conn.execute("SELECT to_regprocedure('public.stepup_enforcement_activate(text, text)') IS NOT NULL"
                              ).fetchone()[0]
        if not exists:
            return False, []
        granted = conn.execute("""
            SELECT r FROM unnest(ARRAY(SELECT rolname::text FROM pg_roles WHERE rolname LIKE 'hyperchat%%'
                                       AND NOT rolsuper AND rolname <> 'hyperchat_owner') || ARRAY['public']) AS r
            WHERE has_function_privilege(r, 'public.stepup_enforcement_activate(text, text)', 'EXECUTE')
            ORDER BY 1
        """).fetchall()
        return True, [row[0] for row in granted]


def test_0095_round_trip(monkeypatch):
    """P4: the audited activation function is owner-only and reversible; downgrading to 0094 drops the function and
    nothing else (step-up grants and the enforcement state are 0094's), and it comes back owner-only."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    assert _activate_function() == (True, [])  # no role but the owner (migrator, runtime, PUBLIC) may execute it
    with_function = _stepup_privileges()
    try:
        command.downgrade(cfg, "0094")
        assert _version() == "0094"
        assert _activate_function() == (False, [])
        assert _stepup_privileges() == with_function  # 0095 touches no step-up grant nor the enforcement state
        command.upgrade(cfg, "0095")
        assert _activate_function() == (True, [])
        assert _stepup_privileges() == with_function
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def test_0028_stepup_enforcement_rollback_round_trip(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    assert _rollback_function() == (True, True)
    with_function = _api_role_privileges()
    assert not any("stepup_enforcement_draft" in name for _, name, _ in with_function)  # no API role may call it
    command.downgrade(cfg, "0027")
    try:
        assert _rollback_function() == (False, False)
        assert _stepup_privileges()[1] == "draft"
        with _owner() as conn:  # 0025's guard is back: an owner change still records its event
            conn.execute("UPDATE public.stepup_enforcement SET changed_by = 'migtest-0028'")
            assert conn.execute("SELECT detail FROM public.stepup_events WHERE operator = 'migtest-0028' "
                                "ORDER BY id DESC LIMIT 1").fetchone()[0] == {"from": "draft", "to": "draft"}
    finally:
        command.upgrade(cfg, "head")
    assert _rollback_function() == (True, True) and _api_role_privileges() == with_function


def _evidence_shape() -> tuple:
    """(webhook FK on-delete action, outcome CHECK has the 0029 outcomes, app privileges, worker privileges, guards)."""
    with _owner() as conn:
        fk = conn.execute("SELECT confdeltype::text FROM pg_constraint "
                          "WHERE conname = 'payment_webhook_events_donation_id_fkey'").fetchone()[0]
        check = conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                             "WHERE conname = 'payment_webhook_events_outcome_check'").fetchone()[0]
        privileges = tuple(
            tuple(p for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
                  if conn.execute("SELECT has_table_privilege(%s, 'public.payment_webhook_events', %s)",
                                  (role, p)).fetchone()[0])
            for role in ("hyperchat_app", "hyperchat_worker"))
        guards = {r[0] for r in conn.execute("SELECT tgname FROM pg_trigger WHERE tgname LIKE 'payment_%%_guard%%'")}
    return fk, "integrity_recorded" in check, *privileges, guards


def _webhook_rows(conn) -> list[tuple]:
    return conn.execute("SELECT id, event_id, event_type, account, provider_order_id, provider_payment_id, donation_id, "
                        "outcome, received_at, processed_at FROM public.payment_webhook_events "
                        "WHERE event_id LIKE 'migtest29-%%' ORDER BY event_id").fetchall()


GUARDS_0029 = ("payment_integrity_events_guard", "payment_webhook_events_guard")


def _clean_0029(conn) -> None:
    """Scratch only: lift the evidence guards (owner, one transaction), remove the synthetic evidence and rows."""
    with conn.transaction():
        present = [r[0] for r in conn.execute("SELECT tgname FROM pg_trigger WHERE tgname = ANY(%s)",
                                              (list(GUARDS_0029),))]
        for name in present:
            conn.execute(f"ALTER TABLE public.{name.removesuffix('_guard')} DISABLE TRIGGER {name}")
        if "payment_integrity_events" in _tables():
            conn.execute("DELETE FROM public.payment_integrity_events WHERE webhook_event_id IN (SELECT id FROM "
                         "public.payment_webhook_events WHERE event_id LIKE 'migtest29-%%')")
        conn.execute("DELETE FROM public.payment_webhook_events WHERE event_id LIKE 'migtest29-%%'")
        for name in present:
            conn.execute(f"ALTER TABLE public.{name.removesuffix('_guard')} ENABLE TRIGGER {name}")
        conn.execute("DELETE FROM public.donations WHERE order_id LIKE 'migtest29-%%'")
        conn.execute("DELETE FROM public.streamers WHERE streamer_slug LIKE 'migtest29-%%'")
        conn.execute("DELETE FROM public.users WHERE email::text LIKE 'migtest29-%%'")


def test_0029_payment_integrity_keeps_existing_evidence_and_refuses_to_lose_it(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0028")
    full = ("SELECT", "INSERT", "UPDATE", "DELETE")
    try:
        with _owner() as conn:
            _clean_0029(conn)
            uid = conn.execute("INSERT INTO public.users (email) VALUES ('migtest29-u@x.invalid') RETURNING id"
                               ).fetchone()[0]
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, user_id, status, kyc_track, "
                               "kyc_baseline_owner_id) VALUES ('migtest29-c', 'C', %s, 'active', 'legacy', %s) "
                               "RETURNING id", (uid, uid)).fetchone()[0]
            did = conn.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, "
                               "amount_inr, payment_status) VALUES (%s, 'migtest29-o', 'D', 5, 'INR', 5, 'success') "
                               "RETURNING id", (sid,)).fetchone()[0]
            for event_id, donation_id, outcome in (("migtest29-a-linked", did, "completed"),
                                                   ("migtest29-b-unlinked", None, "unknown_order"),
                                                   ("migtest29-c-ignored", None, "ignored")):
                conn.execute("INSERT INTO public.payment_webhook_events (event_id, event_type, account, donation_id, "
                             "outcome, received_at) VALUES (%s, 'payment.captured', 'primary', %s, %s, now())",
                             (event_id, donation_id, outcome))
            before = _webhook_rows(conn)
        assert _evidence_shape() == ("n", False, full, full, set())

        command.upgrade(cfg, "0029")
        assert _evidence_shape() == ("r", True, ("SELECT", "INSERT"), (), {
            "payment_webhook_events_guard", "payment_webhook_events_guard_truncate",
            "payment_integrity_events_guard", "payment_integrity_events_guard_truncate"})
        with _owner() as conn:
            assert _webhook_rows(conn) == before  # ids, links and timestamps untouched; nothing backfilled
            assert conn.execute("SELECT count(*) FROM public.payment_integrity_events").fetchone()[0] == 0
            for sql, state in (("UPDATE public.payment_webhook_events SET outcome = 'ignored' "
                                "WHERE event_id = 'migtest29-a-linked'", "42501"),
                               ("DELETE FROM public.payment_webhook_events WHERE event_id = 'migtest29-b-unlinked'",
                                "42501"),
                               # refused by PostgreSQL itself (the integrity table references it) before any
                               # trigger; the CASCADE form below reaches the guard
                               ("TRUNCATE public.payment_webhook_events", "0A000"),
                               ("TRUNCATE public.payment_webhook_events CASCADE", "42501"),
                               ("TRUNCATE public.donations CASCADE", "42501"),
                               ("DELETE FROM public.donations WHERE order_id = 'migtest29-o'", "23503")):
                with pytest.raises(psycopg.Error) as exc, conn.transaction(force_rollback=True):
                    conn.execute(sql)
                assert exc.value.sqlstate == state, sql
            with conn.transaction(force_rollback=True):  # an EMPTY evidence table may be truncated (cutover target)
                conn.execute("TRUNCATE public.payment_integrity_events")
            assert _webhook_rows(conn) == before
            conn.execute("INSERT INTO public.payment_webhook_events (event_id, event_type, account, outcome, received_at) "
                         "VALUES ('migtest29-d-new', 'payment.dispute.created', 'primary', 'integrity_unknown_payment', "
                         "now())")
        with pytest.raises(Exception, match="downgrade of 0029 stopped"):
            command.downgrade(cfg, "0028")  # never drops or rewrites evidence
        assert _version() == "0029"

        from etl.rehearsal import Loader  # the cutover / rehearsal load refuses BEFORE changing anything
        tgt = psycopg.connect(_libpq(DSN))
        try:
            with pytest.raises(SystemExit, match="holds append-only evidence"):
                Loader(None, tgt).prepare_target()
            tgt.rollback()
        finally:
            tgt.close()
        with _owner() as conn:
            assert _webhook_rows(conn)[:3] == before
            assert conn.execute("SELECT count(*) FROM public.donations WHERE order_id = 'migtest29-o'").fetchone()[0] == 1
            assert conn.execute("SELECT count(*) FROM public.streamers").fetchone()[0] > 0  # nothing truncated
            _clean_0029(conn)
        command.downgrade(cfg, "0028")  # no 0029 evidence left: the round trip works
        assert _evidence_shape()[:4] == ("n", False, full, full)
    finally:
        with _owner() as conn:
            _clean_0029(conn)
        command.upgrade(cfg, "head")


def test_0011_jobs_round_trip_and_constraints(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0010")
    assert not {"jobs", "donation_transcripts"} & _tables()
    command.upgrade(cfg, "head")
    assert {"jobs", "donation_transcripts"} <= _tables()
    ins = ("INSERT INTO public.jobs (kind, dedupe_key, payload, status, max_attempts, locked_by, locked_until) "
           "VALUES (%s, %s, %s::jsonb, %s, %s, %s, %s)")
    with _owner() as conn:
        try:
            conn.execute(ins, ("donation_audio", "migtest-1", '{"donation_id": "x"}', "queued", 4, None, None))
            with pytest.raises(psycopg.errors.UniqueViolation):  # one ACTIVE job per (kind, dedupe_key)
                conn.execute(ins, ("donation_audio", "migtest-1", "{}", "queued", 4, None, None))
            conn.execute("UPDATE public.jobs SET status = 'succeeded' WHERE dedupe_key = 'migtest-1'")
            conn.execute(ins, ("donation_audio", "migtest-1", "{}", "queued", 4, None, None))  # allowed once finished
            conn.execute(ins, ("voice_transcription", "migtest-1", "{}", "queued", 3, None, None))  # other kind
            for bad in (("other_kind", "migtest-2", "{}", "queued", 4, None, None),
                        ("donation_audio", "migtest-3", "{}", "paused", 4, None, None),
                        ("donation_audio", "migtest-4", "[]", "queued", 4, None, None),
                        ("donation_audio", "migtest-5", "{}", "queued", 0, None, None),
                        ("donation_audio", "migtest-6", "{}", "running", 4, None, None),  # running needs a lease
                        ("donation_audio", "", "{}", "queued", 4, None, None)):
                with pytest.raises(psycopg.errors.CheckViolation):
                    conn.execute(ins, bad)
            indexes = {r[0] for r in conn.execute("SELECT indexname FROM pg_indexes WHERE tablename = 'jobs'")}
            assert {"jobs_active_dedupe_key", "jobs_queued_idx", "jobs_running_lease_idx", "jobs_finished_idx"} <= indexes
            fks = conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = "
                               "'public.donation_transcripts'::regclass AND contype = 'f' ORDER BY 1").fetchall()
            assert [f[0] for f in fks] == ["FOREIGN KEY (donation_id) REFERENCES donations(id) ON DELETE CASCADE",
                                           "FOREIGN KEY (streamer_id) REFERENCES streamers(id) ON DELETE CASCADE"]
        finally:
            conn.execute("DELETE FROM public.jobs WHERE dedupe_key LIKE 'migtest-%'")


def test_0012_realtime_outbox_round_trip_and_constraints(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0011")
    assert "realtime_outbox" not in _tables() and {"jobs", "donation_transcripts"} <= _tables()
    command.upgrade(cfg, "head")
    assert "realtime_outbox" in _tables()
    ins = ("INSERT INTO public.realtime_outbox (streamer_id, channel, event, facts, coalesce_key, status, locked_by, "
           "locked_until) VALUES (%s, %s, %s, %s::jsonb, %s, %s, %s, %s)")
    with _owner() as conn:
        conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest-rt'")
        sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) VALUES ('migtest-rt', 'RT') "
                           "RETURNING id").fetchone()[0]
        try:
            conn.execute(ins, (sid, "goal", "goal-progress", "{}", "k1", "pending", None, None))
            with pytest.raises(psycopg.errors.UniqueViolation):  # one PENDING row per coalesce key
                conn.execute(ins, (sid, "goal", "goal-progress", "{}", "k1", "pending", None, None))
            conn.execute("UPDATE public.realtime_outbox SET status = 'published' WHERE coalesce_key = 'k1'")
            conn.execute(ins, (sid, "goal", "goal-progress", "{}", "k1", "pending", None, None))  # allowed again
            conn.execute(ins, (sid, "dashboard", "new-donation", "{}", None, "pending", None, None))
            conn.execute(ins, (sid, "dashboard", "new-donation", "{}", None, "pending", None, None))  # NULL keys
            for bad in ((sid, "overlay", "new-donation", "{}", None, "pending", None, None),      # unknown channel
                        (sid, "dashboard", "stats-update", "{}", None, "pending", None, None),    # event
                        (sid, "dashboard", "new-donation", "[]", None, "pending", None, None),    # facts object
                        (sid, "dashboard", "new-donation", '{"x": "%s"}' % ("y" * 600), None, "pending", None, None),
                        (sid, "dashboard", "new-donation", "{}", "", "pending", None, None),      # empty key
                        (sid, "dashboard", "new-donation", "{}", None, "sent", None, None),       # status
                        (sid, "dashboard", "new-donation", "{}", None, "publishing", None, None)):  # needs a lease
                with pytest.raises(psycopg.errors.CheckViolation):
                    conn.execute(ins, bad)
            ids = [r[0] for r in conn.execute("SELECT id FROM public.realtime_outbox WHERE streamer_id = %s ORDER BY id",
                                              (sid,))]
            assert ids == sorted(ids) and len(ids) == 4
            indexes = {r[0] for r in conn.execute("SELECT indexname FROM pg_indexes WHERE tablename = 'realtime_outbox'")}
            assert {"realtime_outbox_coalesce", "realtime_outbox_open", "realtime_outbox_due", "realtime_outbox_lease",
                    "realtime_outbox_finished"} <= indexes
            fk = conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = "
                              "'public.realtime_outbox'::regclass AND contype = 'f'").fetchone()[0]
            assert fk == "FOREIGN KEY (streamer_id) REFERENCES streamers(id) ON DELETE CASCADE"
            privileges = conn.execute("SELECT has_table_privilege('hyperchat_app', 'public.realtime_outbox', 'INSERT'), "
                                      "has_table_privilege('hyperchat_app', 'public.realtime_outbox', 'DELETE'), "
                                      "has_sequence_privilege('hyperchat_app', pg_get_serial_sequence("
                                      "'public.realtime_outbox', 'id'), 'USAGE')").fetchone()
            assert privileges == (False, False, False)  # 0054: the runtime roles write only through realtime_emit
        finally:
            conn.execute("DELETE FROM public.streamers WHERE id = %s", (sid,))  # its outbox rows cascade
        assert conn.execute("SELECT count(*) FROM public.realtime_outbox WHERE streamer_id = %s", (sid,)).fetchone()[0] == 0


def test_0013_obs_audio_events_round_trip(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    ins = "INSERT INTO public.realtime_outbox (streamer_id, channel, event) VALUES (%s, %s, %s)"
    with _owner() as conn:
        conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest-obs'")
        sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) VALUES ('migtest-obs', 'O') "
                           "RETURNING id").fetchone()[0]
    try:
        with _owner() as conn:
            conn.execute(ins, (sid, "alerts", "audio-now-playing"))
            conn.execute(ins, (sid, "alerts", "vaani-celebration"))
            conn.execute(ins, (sid, "dashboard", "new-donation"))
            for bad in (("alerts", "stats-update"), ("overlay", "audio-now-playing")):
                with pytest.raises(psycopg.errors.CheckViolation):
                    conn.execute(ins, (sid, *bad))
        command.downgrade(cfg, "0012")
        with _owner() as conn:  # the new events are removed by the downgrade; older rows stay
            events = [r[0] for r in conn.execute("SELECT event FROM public.realtime_outbox WHERE streamer_id = %s",
                                                 (sid,))]
            assert events == ["new-donation"]
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(ins, (sid, "alerts", "audio-now-playing"))
        command.upgrade(cfg, "head")
        with _owner() as conn:
            conn.execute(ins, (sid, "alerts", "audio-now-playing"))
    finally:
        command.upgrade(cfg, "head")
        with _owner() as conn:
            conn.execute("DELETE FROM public.streamers WHERE id = %s", (sid,))


def test_0014_moderation_bots_round_trip(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    assert "moderator_notifications" in _tables()
    with _owner() as conn:
        conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest-bots'")
        sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) VALUES ('migtest-bots', 'B') "
                           "RETURNING id").fetchone()[0]
        did = conn.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, amount_inr) "
                           "VALUES (%s, 'migtest-bots-1', 'D', 1, 1) RETURNING id", (sid,)).fetchone()[0]
    try:
        with _owner() as conn:
            conn.execute("INSERT INTO public.jobs (kind, dedupe_key, max_attempts) VALUES ('moderator_notify', %s, 5)",
                         (str(did),))
            conn.execute("INSERT INTO public.moderation_actions (streamer_id, donation_id, action_type, action_source) "
                         "VALUES (%s, %s, 'approve', 'discord')", (sid, did))
            ins = ("INSERT INTO public.moderator_notifications (donation_id, streamer_id, platform, target_kind, "
                   "target_id, status) VALUES (%s, %s, %s, %s, %s, %s)")
            conn.execute(ins, (did, sid, "telegram", "dm", "123", "pending"))
            with pytest.raises(psycopg.errors.UniqueViolation):  # one delivery per donation x recipient
                conn.execute(ins, (did, sid, "telegram", "dm", "123", "pending"))
            for bad in (("sms", "dm", "1", "pending"), ("telegram", "group", "1", "pending"),
                        ("telegram", "dm", "", "pending"), ("telegram", "dm", "2", "delivered")):
                with pytest.raises(psycopg.errors.CheckViolation):
                    conn.execute(ins, (did, sid, *bad))
            conn.execute("INSERT INTO public.telegram_callback_mapping (short_id, donation_id, streamer_id, action_type, "
                         "recipient_id) VALUES ('ABCDEFGHIJKLMNOP', %s, %s, 'approve', '123')", (did, sid))
            for bad in (("other_kind", "dashboard"), ("donation_audio", "sms")):
                with pytest.raises(psycopg.errors.CheckViolation):
                    if bad[1] == "dashboard":
                        conn.execute("INSERT INTO public.jobs (kind, dedupe_key, max_attempts) VALUES (%s, 'x', 1)",
                                     (bad[0],))
                    else:
                        conn.execute("INSERT INTO public.moderation_actions (streamer_id, donation_id, action_type, "
                                     "action_source) VALUES (%s, %s, 'approve', %s)", (sid, did, bad[1]))
        command.downgrade(cfg, "0013")
        assert "moderator_notifications" not in _tables()
        with _owner() as conn:
            assert conn.execute("SELECT count(*) FROM public.jobs WHERE kind = 'moderator_notify'").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM public.moderation_actions WHERE action_source = 'discord'"
                                ).fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM public.telegram_callback_mapping WHERE donation_id = %s",
                                (did,)).fetchone()[0] == 0  # 16-character ids cannot go back to varchar(8)
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute("INSERT INTO public.jobs (kind, dedupe_key, max_attempts) VALUES ('moderator_notify', 'y', 5)")
        command.upgrade(cfg, "head")
        assert "moderator_notifications" in _tables()
    finally:
        command.upgrade(cfg, "head")
        with _owner() as conn:
            conn.execute("DELETE FROM public.jobs WHERE dedupe_key = %s", (str(did),))
            conn.execute("DELETE FROM public.moderation_actions WHERE streamer_id = %s", (sid,))
            conn.execute("DELETE FROM public.donations WHERE streamer_id = %s", (sid,))
            conn.execute("DELETE FROM public.streamers WHERE id = %s", (sid,))


def test_0015_bot_audit_repeats_round_trip(monkeypatch):
    """0015 drops the UNIQUE bot audit index: a decision repeated after a reversal gets its own row. The round trip
    works WITH such rows present (downgrade deliberately does not rebuild the UNIQUE index)."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0003")  # 0015's downgrade keeps the index dropped: rebuild 0004 for a real 0014 schema
    command.upgrade(cfg, "0014")

    def bot_index():
        with _owner() as conn:
            return conn.execute("SELECT indexdef FROM pg_indexes WHERE indexname = 'moderation_actions_unique_bot'"
                                ).fetchone()

    assert "UNIQUE" in bot_index()[0]
    command.upgrade(cfg, "head")
    assert bot_index() is None
    with _owner() as conn:
        conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest-audit'")
        sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) VALUES ('migtest-audit', 'A') "
                           "RETURNING id").fetchone()[0]
        did = conn.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, amount_inr) "
                           "VALUES (%s, 'migtest-audit-1', 'D', 1, 1) RETURNING id", (sid,)).fetchone()[0]
    try:
        with _owner() as conn:
            for _ in range(2):  # reject, (approve), reject again: same donation, action, source and user
                conn.execute("INSERT INTO public.moderation_actions (streamer_id, donation_id, action_type, "
                             "action_source, moderator_telegram_id) VALUES (%s, %s, 'reject', 'telegram', '1')",
                             (sid, did))
        command.downgrade(cfg, "0014")
        assert bot_index() is None
        command.upgrade(cfg, "head")
        with _owner() as conn:
            assert conn.execute("SELECT count(*) FROM public.moderation_actions WHERE donation_id = %s",
                                (did,)).fetchone()[0] == 2
    finally:
        command.upgrade(cfg, "head")
        with _owner() as conn:
            conn.execute("DELETE FROM public.moderation_actions WHERE streamer_id = %s", (sid,))
            conn.execute("DELETE FROM public.donations WHERE streamer_id = %s", (sid,))
            conn.execute("DELETE FROM public.streamers WHERE id = %s", (sid,))


def test_0016_banned_donor_unban_round_trip(monkeypatch):
    """0016 adds the nullable unban audit columns to banned_donors (existing rows keep NULL); downgrade drops them."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    cols = ("unbanned_at", "unbanned_by_label", "unbanned_by_user_id")

    def present():
        with _owner() as conn:
            return {r[0] for r in conn.execute("SELECT column_name FROM information_schema.columns WHERE "
                                               "table_name = 'banned_donors' AND column_name = ANY(%s)", (list(cols),))}

    assert present() == set(cols)
    with _owner() as conn:
        conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest-unban'")
        sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) VALUES ('migtest-unban', 'U') "
                           "RETURNING id").fetchone()[0]
        uid = conn.execute("INSERT INTO public.users (email) VALUES ('migtest-unban@authtest.invalid') "
                           "RETURNING id").fetchone()[0]
    try:
        with _owner() as conn:
            ban = conn.execute("INSERT INTO public.banned_donors (streamer_id, donor_name, is_active, unbanned_at, "
                               "unbanned_by_label, unbanned_by_user_id) VALUES (%s, 'D', false, now(), 'L', %s) "
                               "RETURNING id", (sid, uid)).fetchone()[0]
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute("INSERT INTO public.banned_donors (streamer_id, donor_name, unbanned_by_label) "
                             "VALUES (%s, 'E', %s)", (sid, "x" * 101))
            conn.execute("DELETE FROM public.users WHERE id = %s", (uid,))
            assert conn.execute("SELECT unbanned_by_user_id, unbanned_by_label FROM public.banned_donors "
                                "WHERE id = %s", (ban,)).fetchone() == (uid, "L")  # 0114 keeps the id
            conn.execute("UPDATE public.banned_donors SET unbanned_by_user_id = NULL WHERE id = %s", (ban,))
        command.downgrade(cfg, "0015")
        assert present() == set()
        with _owner() as conn:  # the ban row itself survives the downgrade
            assert conn.execute("SELECT count(*) FROM public.banned_donors WHERE id = %s", (ban,)).fetchone()[0] == 1
        command.upgrade(cfg, "head")
        assert present() == set(cols)
    finally:
        command.upgrade(cfg, "head")
        with _owner() as conn:
            conn.execute("DELETE FROM public.users WHERE email = 'migtest-unban@authtest.invalid'")
            conn.execute("DELETE FROM public.streamers WHERE id = %s", (sid,))


def test_0017_d1_hash_import_ledger_round_trip_privileges_and_constraints(monkeypatch):
    """The D1 import ledger: append-only for the import's role, nothing for the worker, readable for reporting; one row per
    (run, user); digests and fingerprints are 64 lowercase hex characters; a deleted user takes its rows with it."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0016")
    assert "d1_hash_import_ledger" not in _tables() and "banned_donors" in _tables()
    command.upgrade(cfg, "head")
    assert "d1_hash_import_ledger" in _tables()
    checks = [("hyperchat_auth", "SELECT", True), ("hyperchat_auth", "INSERT", True),  # 0118: from hyperchat_app
              ("hyperchat_auth", "UPDATE", False), ("hyperchat_auth", "DELETE", False),
              ("hyperchat_auth", "TRUNCATE", False), ("hyperchat_app", "SELECT", False),
              ("hyperchat_app", "INSERT", False), ("hyperchat_app", "UPDATE", False), ("hyperchat_app", "DELETE", False),
              ("hyperchat_worker", "SELECT", False), ("hyperchat_worker", "INSERT", False),
              ("hyperchat_readonly", "SELECT", True), ("hyperchat_readonly", "INSERT", False)]
    ins = "INSERT INTO public.d1_hash_import_ledger (run_id, user_id, hash_sha256, source_fingerprint) VALUES (%s, %s, %s, %s)"
    run, digest = "00000000-0000-0000-0000-0000000d1017", "a" * 64
    with _owner() as conn:
        got = conn.execute("SELECT " + ", ".join(f"has_table_privilege('{r}', 'public.d1_hash_import_ledger', '{p}')"
                                                 for r, p, _ in checks)).fetchone()
        assert list(got) == [want for _, _, want in checks]
        conn.execute("DELETE FROM public.users WHERE email = 'migtest-ledger@authtest.invalid'")
        uid = conn.execute("INSERT INTO public.users (email) VALUES ('migtest-ledger@authtest.invalid') "
                           "RETURNING id").fetchone()[0]
        try:
            conn.execute(ins, (run, uid, digest, digest))
            with pytest.raises(psycopg.errors.UniqueViolation):  # one row per run and user
                conn.execute(ins, (run, uid, digest, digest))
            for bad in (("A" * 64, digest), ("a" * 63, digest), (digest, "not-a-fingerprint")):
                with pytest.raises(psycopg.errors.CheckViolation):
                    conn.execute(ins, ("00000000-0000-0000-0000-0000000d1018", uid, *bad))
            # the operator SQL in docs/operations/d1-auth-freeze/ runs against the real schema, as written
            ops = DATABASE.parent / "docs" / "operations" / "d1-auth-freeze"
            conn.execute("UPDATE public.users SET password_hash = %s WHERE id = %s", ("x", uid))
            conn.execute("UPDATE public.d1_hash_import_ledger SET hash_sha256 = encode(sha256('x'::bytea), 'hex') "
                         "WHERE run_id = %s", (run,))
            for name in ("import_status.sql", "rollback_import.sql"):
                conn.execute((ops / name).read_text(encoding="utf-8").replace(":'run_id'", f"'{run}'"))
            assert conn.execute("SELECT password_hash FROM public.users WHERE id = %s", (uid,)).fetchone()[0] is None
        finally:
            conn.execute("DELETE FROM public.users WHERE id = %s", (uid,))  # its ledger rows cascade
        assert conn.execute("SELECT count(*) FROM public.d1_hash_import_ledger WHERE user_id = %s",
                            (uid,)).fetchone()[0] == 0


def test_no_supabase_artifacts():
    with psycopg.connect(_libpq(DSN)) as conn:
        roles = {r[0] for r in conn.execute("SELECT rolname FROM pg_roles WHERE rolname IN "
                                            "('anon', 'authenticated', 'service_role', 'supabase_admin')")}
        schemas = {r[0] for r in conn.execute("SELECT nspname FROM pg_namespace WHERE nspname IN "
                                              "('auth', 'storage', 'realtime', 'extensions', 'net', 'cron')")}
        policies = conn.execute("SELECT count(*) FROM pg_policies").fetchone()[0]
    assert not schemas and policies == 0
    # Roles are cluster-wide; on the dev cluster they exist for the restore source, so only report.
    print(f"supabase roles present in this cluster: {sorted(roles)}")


def test_everything_owned_by_owner_and_public_locked_down():
    with psycopg.connect(_libpq(DSN)) as conn:
        foreign = conn.execute("""
            SELECT count(*) FROM pg_class c
            WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r','v','m','S','i','p')
              AND pg_get_userbyid(c.relowner) <> 'hyperchat_owner'
        """).fetchone()[0]
        public_table_privs = conn.execute("""
            SELECT count(*) FROM pg_class c
            WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r'
              AND has_table_privilege('public', c.oid, 'SELECT')
        """).fetchone()[0]
    assert foreign == 0
    assert public_table_privs == 0


def _history_guard() -> tuple:
    """(trigger present, function present, any API role may execute the function) for migration 0030."""
    with _owner() as conn:
        trigger = conn.execute("SELECT count(*) FROM pg_trigger WHERE tgname = 'donations_protect_history_columns' "
                               "AND tgrelid = 'public.donations'::regclass").fetchone()[0] == 1
        fn = conn.execute("SELECT to_regprocedure('public.donations_protect_history_columns()')").fetchone()[0]
        executable = fn is not None and any(
            conn.execute("SELECT has_function_privilege(%s, 'public.donations_protect_history_columns()', 'EXECUTE')",
                         (role,)).fetchone()[0]
            for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle",
                         "hyperchat_stepup", "hyperchat_readonly"))
    return trigger, fn is not None, executable


def _clean_0030(conn) -> None:
    conn.execute("DELETE FROM public.donations WHERE order_id LIKE 'migtest30-%%'")
    conn.execute("DELETE FROM public.streamers WHERE streamer_slug LIKE 'migtest30-%%'")


def test_0030_donation_history_guard_round_trip_keeps_every_row(monkeypatch):
    """0030 adds only a trigger: imported HyperEmote history and V2 rows are read, never changed; the downgrade
    removes exactly the trigger and its function."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0029")
    try:
        assert _history_guard() == (False, False, False)
        with _owner() as conn:
            _clean_0030(conn)
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, status, kyc_track) "
                               "VALUES ('migtest30-c', 'C', 'active', 'legacy') RETURNING id").fetchone()[0]
            for order_id, emote, source in (("migtest30-imported", True, "migtest30_donations"),
                                            ("migtest30-v2", False, None)):
                conn.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, "
                             "amount_inr, payment_status, is_hyperemote, legacy_source_table) "
                             "VALUES (%s, %s, 'D', 5, 'INR', 5, 'success', %s, %s)", (sid, order_id, emote, source))
            before = conn.execute("SELECT order_id, is_hyperemote, legacy_source_table, updated_at FROM public.donations "
                                  "WHERE order_id LIKE 'migtest30-%%' ORDER BY order_id").fetchall()

        command.upgrade(cfg, "0030")
        assert _history_guard() == (True, True, False)
        with _owner() as conn:  # the owner (migrations, the legacy import) is not an API role: still free
            assert conn.execute("SELECT order_id, is_hyperemote, legacy_source_table, updated_at FROM public.donations "
                                "WHERE order_id LIKE 'migtest30-%%' ORDER BY order_id").fetchall() == before
            conn.execute("UPDATE public.donations SET is_hyperemote = false WHERE order_id = 'migtest30-imported'")
            conn.execute("UPDATE public.donations SET is_hyperemote = true WHERE order_id = 'migtest30-imported'")

        command.downgrade(cfg, "0029")
        assert _history_guard() == (False, False, False)
    finally:
        with _owner() as conn:
            _clean_0030(conn)
        command.upgrade(cfg, "head")
    assert _history_guard() == (True, True, False)


def _credit_shape() -> tuple:
    """(credit columns present, writer + delete guard triggers present, app/worker privileges on totals)."""
    with _owner() as conn:
        cols = conn.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' AND "
                            "table_name = 'donations' AND column_name IN ('creditable_inr', 'credited_inr')"
                            ).fetchone()[0]
        writer = conn.execute("SELECT count(*) FROM pg_trigger WHERE tgname IN ('donations_credit_writer', "
                              "'donations_credit_delete_guard', 'donations_credit_delete_guard_truncate')").fetchone()[0]
        privileges = tuple(
            tuple(p for p in ("SELECT", "INSERT", "UPDATE", "DELETE")
                  if conn.execute("SELECT has_table_privilege(%s, 'public.streamer_donator_totals', %s)",
                                  (role, p)).fetchone()[0])
            for role in ("hyperchat_app", "hyperchat_worker"))
    return cols, writer, *privileges


def _clean_0031(conn) -> None:
    """Scratch only: lift the audit guard (owner, one transaction), remove the synthetic audit, totals and rows."""
    with conn.transaction():
        if "donation_credit_events" in _tables():
            conn.execute("ALTER TABLE public.donation_credit_events DISABLE TRIGGER donation_credit_events_guard")
            conn.execute("DELETE FROM public.donation_credit_events WHERE streamer_id IN "
                         "(SELECT id FROM public.streamers WHERE streamer_slug LIKE 'migtest31-%%')")
            conn.execute("ALTER TABLE public.donation_credit_events ENABLE TRIGGER donation_credit_events_guard")
        guarded = conn.execute("SELECT count(*) FROM pg_trigger WHERE tgname = 'donations_credit_delete_guard'"
                               ).fetchone()[0]
        conn.execute("DELETE FROM public.streamer_donator_totals WHERE streamer_id IN "
                     "(SELECT id FROM public.streamers WHERE streamer_slug LIKE 'migtest31-%%')")
        if guarded:
            conn.execute("ALTER TABLE public.donations DISABLE TRIGGER donations_credit_delete_guard")
        conn.execute("DELETE FROM public.donations WHERE order_id LIKE 'migtest31-%%'")
        if guarded:
            conn.execute("ALTER TABLE public.donations ENABLE TRIGGER donations_credit_delete_guard")
        conn.execute("DELETE FROM public.streamers WHERE streamer_slug LIKE 'migtest31-%%'")


FULL_DML = ("SELECT", "INSERT", "UPDATE", "DELETE")
# (order_id suffix, donor, amount, imported, days ago, paid + approved, expected credit after the 0031 backfill).
# Per bucket: V2 rows first, then imported rows (even older ones), oldest first, each min(amount, what is left).
DONATIONS_0031 = (
    ("full-v2-old", "Fan", 100, False, 9, True, 100), ("full-v2-new", "Fan", 50, False, 1, True, 50),
    ("full-imported", "fan", 80, True, 30, True, 80),                     # same bucket (lower-cased name)
    ("full-pending", "Fan", 70, False, 2, False, None),                   # not approved: untouched, ceiling = amount
    ("short-v2-old", "Short", 100, False, 9, True, 100), ("short-v2-new", "Short", 60, False, 1, True, 20),
    ("short-imported", "Short", 40, True, 30, True, 0),
    ("imp-v2", "Imp", 30, False, 5, True, 30), ("imp-imported", "Imp", 50, True, 40, True, 30),
    ("none-v2", "Nobody", 25, False, 3, True, 0),                         # no totals row at all
)
TOTALS_0031 = (("Fan", 230, 3), ("Short", 120, 2), ("Imp", 60, 2))


def test_0031_capped_backfill_keeps_every_donor_total_and_refuses_to_lose_its_audit(monkeypatch):
    """0031 credits existing donations up to what each donor total really holds (short buckets leave the newest rows
    partly credited, imported rows after V2 rows); no total and no updated_at changes; the downgrade refuses while
    the credit audit has rows."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0030")
    try:
        assert _credit_shape() == (0, 0, FULL_DML, FULL_DML)
        with _owner() as conn:
            _clean_0031(conn)
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, status, kyc_track) "
                               "VALUES ('migtest31-c', 'C', 'active', 'legacy') RETURNING id").fetchone()[0]
            for suffix, donor, amount, imported, days, approved, _ in DONATIONS_0031:
                conn.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, "
                             "amount_inr, payment_status, moderation_status, legacy_source_table, created_at) VALUES "
                             "(%s, %s, %s, %s, 'INR', %s, 'success', %s, %s, now() - make_interval(days => %s))",
                             (sid, "migtest31-" + suffix, donor, amount, amount, "approved" if approved else "pending",
                              "migtest31_donations" if imported else None, days))
            for donor, total, count in TOTALS_0031:
                conn.execute("INSERT INTO public.streamer_donator_totals (streamer_id, donator_name, "
                             "donator_name_lower, total_amount, donation_count) VALUES (%s, %s, lower(%s), %s, %s)",
                             (sid, donor, donor, total, count))
            totals_sql = ("SELECT donator_name, donator_name_lower, total_amount, donation_count, updated_at FROM "
                          "public.streamer_donator_totals WHERE streamer_id = %s ORDER BY donator_name_lower")
            rows_sql = ("SELECT order_id, updated_at FROM public.donations WHERE order_id LIKE 'migtest31-%%' "
                        "ORDER BY order_id")
            totals_before = conn.execute(totals_sql, (sid,)).fetchall()
            rows_before = conn.execute(rows_sql).fetchall()

        command.upgrade(cfg, "0031")
        assert _credit_shape() == (2, 3, ("SELECT",), ("SELECT",))
        with _owner() as conn:
            assert conn.execute(totals_sql, (sid,)).fetchall() == totals_before  # byte-identical donor totals
            assert conn.execute(rows_sql).fetchall() == rows_before              # no donation looks modified
            got = {r[0]: (r[1], r[2]) for r in conn.execute(
                "SELECT order_id, credited_inr, creditable_inr FROM public.donations "
                "WHERE order_id LIKE 'migtest31-%%'").fetchall()}
            for suffix, _, _, _, _, approved, credit in DONATIONS_0031:
                want = (Decimal(credit), Decimal(credit)) if approved else (Decimal(0), None)
                assert got["migtest31-" + suffix] == want, suffix  # exact numeric(12,2) values
                assert all(v is None or isinstance(v, Decimal) for v in got["migtest31-" + suffix]), suffix
            audit = conn.execute("SELECT d.order_id, e.cause, e.delta_inr, e.delta_count, e.total_after FROM "
                                 "public.donation_credit_events e JOIN public.donations d ON d.id = e.donation_id "
                                 "WHERE e.streamer_id = %s", (sid,)).fetchall()
            assert {r[0].removeprefix("migtest31-"): r[2] for r in audit} == {  # one row per credit > 0
                d[0]: d[6] for d in DONATIONS_0031 if d[5] and d[6]}
            assert len(audit) == len({r[0] for r in audit})
            assert {(r[1], r[3], r[4]) for r in audit} == {("backfill", 0, None)}
            for donor, total, _ in TOTALS_0031:  # never credited beyond the total: a later debit cannot fail
                assert conn.execute("SELECT sum(credited_inr) FROM public.donations WHERE streamer_id = %s AND "
                                    "lower(donor_name) = lower(%s)", (sid, donor)).fetchone()[0] <= total
            with pytest.raises(psycopg.Error) as again, conn.transaction(force_rollback=True):
                conn.execute("SELECT * FROM public.donations_credit_backfill()")
            assert again.value.sqlstate == "55000"                               # it runs once
            conn.execute("UPDATE public.donations SET moderation_status = 'rejected' "
                         "WHERE order_id = 'migtest31-short-v2-new'")
            assert conn.execute("SELECT total_amount FROM public.streamer_donator_totals WHERE streamer_id = %s "
                                "AND donator_name_lower = 'short'", (sid,)).fetchone()[0] == 100  # its 20 ceiling only

        with pytest.raises(Exception, match="downgrade of 0031 stopped"):
            command.downgrade(cfg, "0030")
        assert _version() == "0031"
        with _owner() as conn:
            _clean_0031(conn)
        command.downgrade(cfg, "0030")  # no audit left: the round trip works and the 0007 grants are back
        assert _credit_shape() == (0, 0, FULL_DML, FULL_DML)
    finally:
        with _owner() as conn:
            _clean_0031(conn)
        command.upgrade(cfg, "head")
    assert _credit_shape()[:2] == (2, 3)


def _reversal_shape() -> tuple:
    """(reversal table, apply function, roles that may EXECUTE it, app privileges on the table, ledger columns)."""
    with _owner() as conn:
        table = conn.execute("SELECT to_regclass('public.donation_reversals') IS NOT NULL").fetchone()[0]
        fn = "public.donation_accounting_apply(uuid, bigint, text, text[], text[])"
        exists = conn.execute("SELECT to_regprocedure(%s) IS NOT NULL", (fn,)).fetchone()[0]
        callers = tuple(r for r in ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle",
                                    "hyperchat_stepup", "hyperchat_readonly")
                        if exists and conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                                                   (r, fn)).fetchone()[0])
        app = tuple(p for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
                    if table and conn.execute("SELECT has_table_privilege('hyperchat_app', 'public.donation_reversals', "
                                              "%s)", (p,)).fetchone()[0])
        cols = conn.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' AND "
                            "table_name = 'donation_credit_events' AND column_name IN ('reversed_before_paise', "
                            "'reversed_after_paise', 'hold_before', 'hold_after', 'evidence_refs', 'txid')"
                            ).fetchone()[0]
    return table, exists, callers, app, cols


def _clean_0032(conn) -> None:
    """Scratch only (owner, one transaction, guards lifted explicitly): this test's reversal state, history, rows."""
    with conn.transaction():
        if "donation_reversals" in _tables():
            conn.execute("DELETE FROM public.donation_reversals WHERE donation_id IN (SELECT id FROM public.donations "
                         "WHERE order_id LIKE 'migtest32-%%')")
        if "donation_credit_events" in _tables():
            conn.execute("ALTER TABLE public.donation_credit_events DISABLE TRIGGER donation_credit_events_guard")
            conn.execute("DELETE FROM public.donation_credit_events WHERE streamer_id IN "
                         "(SELECT id FROM public.streamers WHERE streamer_slug LIKE 'migtest32-%%')")
            conn.execute("ALTER TABLE public.donation_credit_events ENABLE TRIGGER donation_credit_events_guard")
        conn.execute("DELETE FROM public.streamer_donator_totals WHERE streamer_id IN "
                     "(SELECT id FROM public.streamers WHERE streamer_slug LIKE 'migtest32-%%')")
        guarded = conn.execute("SELECT count(*) FROM pg_trigger WHERE tgname = 'donations_credit_delete_guard'"
                               ).fetchone()[0]
        if guarded:
            conn.execute("ALTER TABLE public.donations DISABLE TRIGGER donations_credit_delete_guard")
        conn.execute("DELETE FROM public.donations WHERE order_id LIKE 'migtest32-%%'")
        if guarded:
            conn.execute("ALTER TABLE public.donations ENABLE TRIGGER donations_credit_delete_guard")
        conn.execute("DELETE FROM public.streamers WHERE streamer_slug LIKE 'migtest32-%%'")


def test_0032_reversal_accounting_keeps_0031_history_changes_no_money_and_refuses_to_lose_state(monkeypatch):
    """0032 adds the reversal state, its function and the ledger columns; 0031's ledger rows stay valid and
    unchanged; with no reversal the writer moves exactly what 0031's did; the downgrade refuses while reversal state
    or accounting history exists, otherwise restores 0031 exactly."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0031")
    try:
        assert _reversal_shape() == (False, False, (), (), 0)
        with _owner() as conn:
            _clean_0032(conn)
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, status, kyc_track) "
                               "VALUES ('migtest32-c', 'C', 'active', 'legacy') RETURNING id").fetchone()[0]
            for order_id, moderation in (("migtest32-a", "approved"), ("migtest32-b", "pending")):
                conn.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, "
                             "amount_inr, payment_status, moderation_status, provider_payment_id, payment_account, "
                             "provider_order_id) VALUES (%s, %s, 'Fan', 100, 'INR', 100, 'success', %s, %s, 'primary', %s)",
                             (sid, order_id, moderation, "pay_MIG" + order_id[-1], "order_MIG" + order_id[-1]))
            history_sql = ("SELECT e.id, e.cause, e.delta_inr, e.total_after, e.created_at FROM public.donation_credit_events e "
                           "WHERE e.streamer_id = %s ORDER BY e.id")
            history = conn.execute(history_sql, (sid,)).fetchall()  # 0031's writer row for the approved donation
            assert [r[1] for r in history] == ["writer"]

        command.upgrade(cfg, "0032")
        assert _reversal_shape() == (True, True, ("hyperchat_app",), ("SELECT",), 6)
        with _owner() as conn:
            assert conn.execute(history_sql, (sid,)).fetchall() == history  # 0031's rows unchanged and still valid
            assert conn.execute("SELECT reversed_before_paise, hold_after, txid FROM public.donation_credit_events "
                                "WHERE streamer_id = %s", (sid,)).fetchall() == [(None, None, None)]
            conn.execute("UPDATE public.donations SET moderation_status = 'approved' WHERE order_id = 'migtest32-b'")
            assert conn.execute("SELECT total_amount, donation_count FROM public.streamer_donator_totals WHERE "
                                "streamer_id = %s", (sid,)).fetchone() == (200, 2)  # no reversal: 0031's amounts
            writer = conn.execute("SELECT reversed_before_paise, reversed_after_paise, txid IS NOT NULL FROM "
                                  "public.donation_credit_events WHERE streamer_id = %s ORDER BY id DESC LIMIT 1",
                                  (sid,)).fetchone()
            assert writer == (0, 0, True)
            did = conn.execute("SELECT id FROM public.donations WHERE order_id = 'migtest32-a'").fetchone()[0]
            assert conn.execute("SELECT public.donation_accounting_apply(%s, NULL, 'H-CONFLICT', '{}', '{}')",
                                (did,)).fetchone()[0] == "hold"

        with pytest.raises(Exception, match="downgrade of 0032 stopped"):
            command.downgrade(cfg, "0031")
        assert _version() == "0032"
        with _owner() as conn:
            _clean_0032(conn)
        command.downgrade(cfg, "0031")  # nothing left: 0031 exactly (no columns, no table, no function)
        assert _reversal_shape() == (False, False, (), (), 0)
        assert _credit_shape() == (2, 3, ("SELECT",), ("SELECT",))  # 0031's writer and guards are back
    finally:
        with _owner() as conn:
            _clean_0032(conn)
        command.upgrade(cfg, "head")
    assert _reversal_shape()[:3] == (True, True, ("hyperchat_app",))


def _snapshot_shape() -> tuple:
    """(column present, CHECK present, app may SELECT / INSERT it, worker may SELECT it, readonly may SELECT it)."""
    with _owner() as conn:
        col = conn.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' AND "
                           "table_name = 'payment_integrity_events' AND column_name = 'payment_amount_refunded_paise'"
                           ).fetchone()[0] == 1
        check = conn.execute("SELECT count(*) FROM pg_constraint WHERE conname = 'payment_integrity_refund_snapshot'"
                             ).fetchone()[0] == 1
        if not col:
            return col, check, None, None, None
        priv = lambda role, p: conn.execute(  # noqa: E731
            "SELECT has_column_privilege(%s, 'public.payment_integrity_events', 'payment_amount_refunded_paise', %s)",
            (role, p)).fetchone()[0]
        return col, check, (priv("hyperchat_app", "SELECT"), priv("hyperchat_app", "INSERT")), \
            priv("hyperchat_worker", "SELECT"), priv("hyperchat_readonly", "SELECT")


def _clean_0033(conn) -> None:
    """Scratch only: lift the 0029 evidence guards (owner, one transaction), remove this test's evidence and rows."""
    with conn.transaction():
        for name in GUARDS_0029:
            conn.execute(f"ALTER TABLE public.{name.removesuffix('_guard')} DISABLE TRIGGER {name}")
        conn.execute("DELETE FROM public.payment_integrity_events WHERE webhook_event_id IN (SELECT id FROM "
                     "public.payment_webhook_events WHERE event_id LIKE 'migtest33-%%')")
        conn.execute("DELETE FROM public.payment_webhook_events WHERE event_id LIKE 'migtest33-%%'")
        for name in GUARDS_0029:
            conn.execute(f"ALTER TABLE public.{name.removesuffix('_guard')} ENABLE TRIGGER {name}")


def _evidence33(conn, event_id: str, ref: str, snapshot=None, with_column: bool = True):
    wid = conn.execute("INSERT INTO public.payment_webhook_events (event_id, event_type, account, outcome, received_at) "
                       "VALUES (%s, 'refund.processed', 'primary', 'integrity_unknown_payment', now()) RETURNING id",
                       (event_id,)).fetchone()[0]
    cols = ", payment_amount_refunded_paise" if with_column else ""
    vals = ", %s" if with_column else ""
    conn.execute("INSERT INTO public.payment_integrity_events (webhook_event_id, match_type, account, kind, event_type, "
                 f"provider_ref, provider_payment_id, status, amount_paise, currency, consistent, received_at{cols}) "
                 "VALUES (%s, 'none', 'primary', 'refund', 'refund.processed', %s, 'pay_MIG33x', 'processed', 100, "
                 f"'INR', true, now(){vals})", (wid, ref, *((snapshot,) if with_column else ())))


def test_0033_refund_snapshot_column_keeps_evidence_append_only_and_refuses_to_lose_snapshots(monkeypatch):
    """0033 adds one nullable, non-negative column: old rows stay NULL, the view and the append-only guard are
    unchanged, table-level grants cover it; the downgrade refuses while any snapshot exists."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0032")
    try:
        assert _snapshot_shape()[:2] == (False, False)
        with _owner() as conn:
            _clean_0033(conn)
            _evidence33(conn, "migtest33-old", "rfnd_MIG33old", with_column=False)  # recorded before 0033
            view_cols = [r[0] for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND "
                "table_name = 'payment_integrity_current' ORDER BY ordinal_position")]

        command.upgrade(cfg, "0033")
        assert _snapshot_shape() == (True, True, (True, True), False, True)
        with _owner() as conn:
            assert conn.execute("SELECT payment_amount_refunded_paise FROM public.payment_integrity_events e JOIN "
                                "public.payment_webhook_events w ON w.id = e.webhook_event_id WHERE w.event_id = "
                                "'migtest33-old'").fetchone()[0] is None  # no backfill
            assert [r[0] for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND "
                "table_name = 'payment_integrity_current' ORDER BY ordinal_position")] == view_cols  # view unchanged
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction(force_rollback=True):
                _evidence33(conn, "migtest33-neg", "rfnd_MIG33neg", snapshot=-1)
            _evidence33(conn, "migtest33-new", "rfnd_MIG33new", snapshot=100)
            for sql in ("UPDATE public.payment_integrity_events SET payment_amount_refunded_paise = 0 "
                        "WHERE provider_ref = 'rfnd_MIG33new'",
                        "DELETE FROM public.payment_integrity_events WHERE provider_ref = 'rfnd_MIG33new'"):
                with pytest.raises(psycopg.Error) as exc, conn.transaction(force_rollback=True):
                    conn.execute(sql)
                assert exc.value.sqlstate == "42501", sql  # still append-only for the owner

        with pytest.raises(Exception, match="downgrade of 0033 stopped"):
            command.downgrade(cfg, "0032")
        assert _version() == "0033"
        with _owner() as conn:
            _clean_0033(conn)  # controlled scratch recovery: no snapshot left
        command.downgrade(cfg, "0032")
        assert _snapshot_shape()[:2] == (False, False)
    finally:
        with _owner() as conn:
            _clean_0033(conn)
        command.upgrade(cfg, "head")
    assert _snapshot_shape()[:2] == (True, True)


ACTIVATION_TABLES = ("payment_accounting_state", "payment_accounting_events", "payment_accounting_runs",
                     "donation_accounting_evaluations")
APPLY_32 = "public.donation_accounting_apply(uuid, bigint, text, text[], text[])"


def _activation_shape() -> tuple:
    """(0034 tables present, run_id column present, H-DISPUTE-MODE allowed on reversals, the apply function's body,
    runtime-role EXECUTE on the 0034 functions)."""
    with _owner() as conn:
        tables = tuple(t for t in ACTIVATION_TABLES
                       if conn.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{t}",)).fetchone()[0])
        run_col = conn.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' AND "
                               "table_name = 'donation_credit_events' AND column_name = 'run_id'").fetchone()[0] == 1
        holds = conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = "
                             "'donation_reversals_hold_check'").fetchone()[0]
        body = conn.execute("SELECT pg_get_functiondef(%s::regprocedure)", (APPLY_32,)).fetchone()[0]
        # one string per (grantee, function): every runtime role, and PUBLIC, that may EXECUTE a 0034 function
        executes = tuple(sorted(row[0] for row in conn.execute("""
            SELECT r.rolname || ':' || f.proname FROM pg_proc f CROSS JOIN pg_roles r
            WHERE f.pronamespace = 'public'::regnamespace AND (f.proname LIKE 'payment\\_accounting\\_%%'
                  OR f.proname IN ('payment_evidence_fp', 'donation_accounting_core'))
              AND r.rolname LIKE 'hyperchat\\_%%' AND r.rolname NOT IN ('hyperchat_owner', 'hyperchat_migrator')
              AND has_function_privilege(r.oid, f.oid, 'EXECUTE')
            UNION ALL
            SELECT 'PUBLIC:' || f.proname FROM pg_proc f
            WHERE f.pronamespace = 'public'::regnamespace AND (f.proname LIKE 'payment\\_accounting\\_%%'
                  OR f.proname IN ('payment_evidence_fp', 'donation_accounting_core'))
              AND has_function_privilege('public', f.oid, 'EXECUTE')""").fetchall()))
    return tables, run_col, "H-DISPUTE-MODE" in holds, body, executes


def _clean_0034(conn) -> None:
    """Scratch only (owner, one transaction, guards lifted explicitly): back to the state 0034 creates."""
    if "payment_accounting_state" not in _tables():
        return
    with conn.transaction():
        conn.execute("DELETE FROM public.donation_accounting_evaluations")  # first: 0035's ack_run key names runs
        for table in ("payment_accounting_events", "payment_accounting_runs"):
            conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {table}_guard")
            conn.execute(f"DELETE FROM public.{table}")
            conn.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {table}_guard")
        conn.execute("ALTER TABLE public.payment_accounting_state DISABLE TRIGGER payment_accounting_state_guard")
        conn.execute("UPDATE public.payment_accounting_state SET state = 'off', dispute_mode = 'hold'")
        conn.execute("ALTER TABLE public.payment_accounting_state ENABLE TRIGGER payment_accounting_state_guard")


def test_0034_accounting_state_starts_off_is_guarded_and_the_downgrade_restores_0032_apply(monkeypatch):
    """0034 adds the switch (off, dispute mode hold), its audit, runs and evaluation metadata; the runtime roles may
    only read them (the API also takes the state lock and calls apply); the downgrade refuses once anything was
    changed or recorded, otherwise restores 0033 exactly, 0032's apply function byte for byte."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    with _owner() as conn:
        _clean_0034(conn)
    command.downgrade(cfg, "0033")
    try:
        before = _activation_shape()
        assert before[:3] == ((), False, False) and before[4] == ()

        command.upgrade(cfg, "0034")
        tables, run_col, dispute_hold, body, executes = _activation_shape()
        assert (tables, run_col, dispute_hold) == (ACTIVATION_TABLES, True, True)
        assert body != before[3] and "payment_accounting_state" in body
        assert executes == ("hyperchat_app:payment_accounting_lock_state",)  # apply is 0032's grant
        with _owner() as conn:
            assert conn.execute("SELECT state, dispute_mode, changed_by FROM public.payment_accounting_state"
                                ).fetchone() == ("off", "hold", "migration 0034")
            assert sorted(conn.execute(  # S6A-D6: the 5 s lock timeout is the function's own setting
                "SELECT proconfig FROM pg_proc WHERE oid = 'public.payment_accounting_set_state(text, text, text, "
                "text, text)'::regprocedure").fetchone()[0]) == ["lock_timeout=5s", "search_path=pg_catalog, public"]
            assert conn.execute("SELECT count(*) FROM public.payment_accounting_events").fetchone()[0] == 0
            for role in ("hyperchat_app", "hyperchat_worker"):
                for table in ACTIVATION_TABLES:
                    assert [p for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE") if conn.execute(
                        "SELECT has_table_privilege(%s, %s, %s)", (role, f"public.{table}", p)).fetchone()[0]
                    ] == ["SELECT"], (role, table)
            for sql, state in (("UPDATE public.payment_accounting_state SET state = 'active'", "42501"),  # no reason
                               ("SELECT public.payment_accounting_set_state('frozen', NULL, 'op', "
                                "'off cannot go to frozen', NULL)", "22023"),
                               ("DELETE FROM public.payment_accounting_state", "42501")):
                with pytest.raises(psycopg.Error) as exc, conn.transaction(force_rollback=True):
                    conn.execute(sql)
                assert exc.value.sqlstate == state, sql
            assert conn.execute("SELECT public.donation_accounting_apply(gen_random_uuid(), 0, NULL, '{}', '{}')"
                                ).fetchone()[0] == "inactive"  # off: nothing is evaluated, not even looked up
            assert conn.execute("SELECT public.payment_accounting_set_state('active', NULL, 'op-migtest', "
                                "'a scratch activation', NULL)").fetchone()[0] == "active"

        with pytest.raises(Exception, match="downgrade of 0034 stopped"):
            command.downgrade(cfg, "0033")
        assert _version() == "0034"
        with _owner() as conn:
            _clean_0034(conn)  # controlled scratch recovery: state off / hold, no audit or metadata
        command.downgrade(cfg, "0033")
        assert _activation_shape() == before  # 0032's apply restored exactly, 0032's hold vocabulary, no run_id
    finally:
        with _owner() as conn:
            _clean_0034(conn)
        command.upgrade(cfg, "head")
    assert _activation_shape()[:3] == (ACTIVATION_TABLES, True, True)


# ── 0035: F-7 (run keys, the owner-function-only acknowledgement) and F-11 (runs bound to their scope) ──
OPERATIONS_0035 = ("payment_accounting_reconcile", "payment_accounting_keep", "payment_accounting_apply_evaluation",
                   "payment_accounting_revert")


def _hardening_shape() -> tuple:
    """(the two run keys, the ack guard trigger, the scope function, md5(prosrc) of the four operations)."""
    with _owner() as conn:
        keys = tuple(r[0] for r in conn.execute(
            "SELECT conname FROM pg_constraint WHERE conname IN ('donation_accounting_evaluations_ack_run', "
            "'donation_credit_events_run_id') ORDER BY conname"))
        guard = conn.execute("SELECT count(*) FROM pg_trigger WHERE tgname = "
                             "'donation_accounting_evaluations_ack_guard'").fetchone()[0] == 1
        scope = conn.execute("SELECT to_regproc('public.payment_accounting_scope_covers') IS NOT NULL").fetchone()[0]
        bodies = tuple(conn.execute("SELECT md5(prosrc) FROM pg_proc WHERE proname = %s", (n,)).fetchone()[0]
                       for n in OPERATIONS_0035)
    return keys, guard, scope, bodies


def test_0035_binds_runs_to_their_scope_guards_the_acknowledgement_and_downgrades_to_0034_exactly(monkeypatch):
    """0035 adds the two run keys and the acknowledgement guard (F-7) and the use-time scope check (F-11); an unscoped
    run can still be opened but not used; the downgrade loses no data and restores 0034's four bodies byte for byte."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    with _owner() as conn:
        _clean_0034(conn)
    command.downgrade(cfg, "0034")
    try:
        before = _hardening_shape()
        assert before[:3] == ((), False, False)
        command.upgrade(cfg, "0035")
        keys, guard, scope, bodies = _hardening_shape()
        assert keys == ("donation_accounting_evaluations_ack_run", "donation_credit_events_run_id") and guard and scope
        assert all(a != b for a, b in zip(bodies, before[3])), "every operation gains the scoped run check"
        with _owner() as conn:
            for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_readonly"):
                assert not conn.execute("SELECT has_function_privilege(%s, 'public.payment_accounting_scope_covers("
                                        "jsonb, timestamp with time zone, text, uuid)', 'EXECUTE')",
                                        (role,)).fetchone()[0], role
            assert conn.execute("SELECT public.payment_accounting_set_state('active', NULL, 'op-migtest', "
                                "'a scratch activation', NULL)").fetchone()[0] == "active"
            unscoped = conn.execute("SELECT public.payment_accounting_open_run('reconcile', 'op-migtest', "
                                    "'a scratch unscoped run', NULL, '{}')").fetchone()[0]  # still allowed: D-10
            listed = conn.execute(
                "SELECT public.payment_accounting_open_run('reconcile', 'op-migtest', 'a scratch scoped run', NULL, "
                "jsonb_build_object('kind', 'donations', 'donations', jsonb_build_array(%s::text), 'expires_at', "
                "to_char(now() AT TIME ZONE 'UTC' + interval '1 hour', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"+00:00\"')))",
                ("00000000-0000-4000-8000-000000000035",)).fetchone()[0]
            reconcile = "SELECT public.payment_accounting_reconcile(%s::uuid, 0, NULL, '{}', '{}', %s)"
            for did, run in (("00000000-0000-4000-8000-000000000035", unscoped),   # unscoped: never usable
                             ("00000000-0000-4000-8000-000000000036", listed)):    # not listed
                with pytest.raises(psycopg.Error) as exc, conn.transaction(force_rollback=True):
                    conn.execute(reconcile, (did, run))
                assert exc.value.sqlstate == "42501" and "(F-11)" in str(exc.value), (did, run)
            with pytest.raises(psycopg.Error) as exc, conn.transaction(force_rollback=True):
                conn.execute(reconcile, ("00000000-0000-4000-8000-000000000035", listed))
            assert exc.value.sqlstate == "22023" and "no donation" in str(exc.value)  # the scope passed; the core ran
            ack = ("INSERT INTO public.donation_accounting_evaluations (donation_id, evidence_fp, evaluated_at, state, "
                   "dispute_mode, outcome, ack_fp, ack_run) VALUES (gen_random_uuid(), 'x', now(), 'active', 'hold', "
                   "'kept', 'x', %s)")
            with pytest.raises(psycopg.Error) as exc, conn.transaction(force_rollback=True):
                conn.execute(ack, (listed,))  # no keep marked the transaction
            assert exc.value.sqlstate == "42501" and "(F-7)" in str(exc.value)
            with pytest.raises(psycopg.Error) as exc, conn.transaction(force_rollback=True):
                conn.execute("SELECT set_config('hyperchat.accounting_ack', '1', true)")
                conn.execute(ack, (987654321,))  # a run that does not exist
            assert exc.value.sqlstate == "23503"
            with conn.transaction(force_rollback=True):  # an evaluation without an acknowledgement is unaffected
                conn.execute("INSERT INTO public.donation_accounting_evaluations (donation_id, evidence_fp, "
                             "evaluated_at, state, dispute_mode, outcome) VALUES (gen_random_uuid(), 'x', now(), "
                             "'active', 'hold', 'evaluation')")
        command.downgrade(cfg, "0034")  # nothing is lost: not refused, even with runs present
        assert _hardening_shape() == before  # 0034's bodies byte for byte
    finally:
        with _owner() as conn:
            _clean_0034(conn)
        command.upgrade(cfg, "head")
    assert _hardening_shape()[:3] == (("donation_accounting_evaluations_ack_run", "donation_credit_events_run_id"),
                                      True, True)


# ── PAY-15 stage 6b: the DEV packet's SQL on a fresh 0001 -> 0029 -> 0035 database ─────────────────────────────────

PACKET_6B = DATABASE.parent / "deploy" / "pay15-6b"
DONATIONS_6B = (  # (suffix, donor, amount, moderation, minutes ago): a full bucket, a short bucket, no credit
    ("full-a", "Fan", 100, "approved", 60), ("full-b", "Fan", 50, "auto_approved", 50),
    ("short-a", "Short", 100, "approved", 40), ("short-b", "Short", 60, "approved", 30),  # oldest credited first
    ("pending", "Fan", 70, "pending", 20), ("rejected", "Fan", 40, "rejected", 10),
)
TOTALS_6B = (("Fan", 150, 2), ("Short", 120, 2))  # Short holds 120 of 160: the newest row is credited 20 of 60


def _packet_sql(name: str) -> list[str]:
    """The packet's SQL file, run as psql -At would (one single-column line per statement, read only)."""
    statements = [s.strip() for s in (PACKET_6B / "sql" / name).read_text().split(";\n") if s.strip()]
    statements = ["\n".join(line for line in s.splitlines() if not line.lstrip().startswith("--")) for s in statements]
    with psycopg.connect(_libpq(DSN), autocommit=True) as conn:
        conn.execute("SET ROLE hyperchat_owner")  # reads every table, as the packet's postgres session does on DEV
        conn.execute("SET default_transaction_read_only = on")
        return [conn.execute(s).fetchone()[0] for s in statements if s.strip()]


def _verify_expected() -> list[str]:
    common = (PACKET_6B / "common.sh").read_text()
    return re.search(r'^VERIFY_EXPECTED="(.*?)"$', common, re.S | re.M).group(1).splitlines()


def _clean_6b(conn) -> None:
    """Scratch only (owner, one transaction, guards lifted explicitly): this test's evidence, audit, totals and rows."""
    with conn.transaction():
        for name in GUARDS_0029:  # the 0029 append-only guards: evidence and webhook rows of this test only
            conn.execute(f"ALTER TABLE public.{name.removesuffix('_guard')} DISABLE TRIGGER {name}")
        conn.execute("DELETE FROM public.payment_integrity_events WHERE webhook_event_id IN (SELECT id FROM "
                     "public.payment_webhook_events WHERE event_id LIKE 'migtest6b-%%')")
        conn.execute("DELETE FROM public.payment_webhook_events WHERE event_id LIKE 'migtest6b-%%'")
        for name in GUARDS_0029:
            conn.execute(f"ALTER TABLE public.{name.removesuffix('_guard')} ENABLE TRIGGER {name}")
        if "donation_credit_events" in _tables():
            conn.execute("ALTER TABLE public.donation_credit_events DISABLE TRIGGER donation_credit_events_guard")
            conn.execute("DELETE FROM public.donation_credit_events WHERE streamer_id IN "
                         "(SELECT id FROM public.streamers WHERE streamer_slug LIKE 'migtest6b-%%')")
            conn.execute("ALTER TABLE public.donation_credit_events ENABLE TRIGGER donation_credit_events_guard")
        conn.execute("DELETE FROM public.streamer_donator_totals WHERE streamer_id IN "
                     "(SELECT id FROM public.streamers WHERE streamer_slug LIKE 'migtest6b-%%')")
        guarded = conn.execute("SELECT count(*) FROM pg_trigger WHERE tgname = 'donations_credit_delete_guard'"
                               ).fetchone()[0]
        if guarded:
            conn.execute("ALTER TABLE public.donations DISABLE TRIGGER donations_credit_delete_guard")
        conn.execute("DELETE FROM public.donations WHERE order_id LIKE 'migtest6b-%%'")
        if guarded:
            conn.execute("ALTER TABLE public.donations ENABLE TRIGGER donations_credit_delete_guard")
        conn.execute("DELETE FROM public.streamers WHERE streamer_slug LIKE 'migtest6b-%%'")


def test_pay15_6b_packet_sql_on_a_fresh_0029_to_0035_upgrade(monkeypatch):
    """The 6b packet's rehearsal, permanent and repeatable (PostgreSQL 15 and 17 jobs): a database built from 0001 to
    0029 with DEV-shaped data, then Alembic exactly to 0035 as the window runs it (a subprocess, its own output).
    Asserted: prestate.sql has its 9 lines and is unchanged by the upgrade and by a no-op; every exact line of
    verify_0035.sql equals the packet's VERIFY_EXPECTED; V11 records the capped backfill; the 0031 backfill NOTICE never
    reaches Alembic's output (psycopg drops notices without a handler, so the packet relies on V11); the downgrade to
    0029 stops at the first migration whose history exists (rollback = the window's backup restore)."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    with _owner() as conn:
        _clean_6b(conn)
    command.downgrade(cfg, "0029")
    try:
        assert _version() == "0029"
        with _owner() as conn:
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, status, kyc_track) "
                               "VALUES ('migtest6b-c', 'C', 'active', 'legacy') RETURNING id").fetchone()[0]
            for suffix, donor, amount, moderation, minutes in DONATIONS_6B:
                conn.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, "
                             "amount_inr, payment_status, moderation_status, created_at) VALUES (%s, %s, %s, %s, 'INR', "
                             "%s, %s, %s, now() - make_interval(mins => %s))",
                             (sid, "migtest6b-" + suffix, donor, amount, amount,
                              "pending" if moderation == "pending" else "success", moderation, minutes))
            for donor, total, count in TOTALS_6B:
                conn.execute("INSERT INTO public.streamer_donator_totals (streamer_id, donator_name, "
                             "donator_name_lower, total_amount, donation_count) VALUES (%s, %s, lower(%s), %s, %s)",
                             (sid, donor, donor, total, count))
            # webhook + evidence rows as DEV has them (2 processed refunds): 0033 adds a column to the evidence table,
            # so the pre-state row hashes must name their columns (gate R on DEV, 2026-11-24, hashed e::text)
            for n in (1, 2):
                _evidence33(conn, f"migtest6b-{n}", f"rfnd_MIG6B{n}", with_column=False)
        before = _packet_sql("prestate.sql")
        assert len(before) == 9 and before[0].startswith("totals ") and before[-1].startswith("jobs "), before
        evidence = [line for line in before if line.startswith(("evidence", "webhook"))]
        assert "evidence refund/processed=2" in evidence and all(not line.endswith(" -") for line in evidence), evidence

        upgrade = subprocess.run([sys.executable, "-B", "-m", "alembic", "upgrade", "0035"], cwd=DATABASE,
                                 env={**os.environ, "HYPERCHAT_MIGRATION_DSN": DSN}, capture_output=True, text=True)
        assert upgrade.returncode == 0, upgrade.stderr[-2000:]
        assert _version() == "0035"
        assert "credit backfill" not in upgrade.stdout + upgrade.stderr  # the NOTICE is not printed: V11 records it
        assert _packet_sql("prestate.sql") == before                       # V2: the totals checksum and every record
        with _owner() as conn:
            conn.execute("ANALYZE public.donations")                         # a no-op for the record
        assert _packet_sql("prestate.sql") == before

        got = _packet_sql("verify_0035.sql")
        assert [line for line in got if not line.startswith("V11 ")] == _verify_expected(), got
        assert [line for line in got if line.startswith("V11 ")] == ["V11 backfill rows 4 credited 270.00"], got

        with pytest.raises(Exception, match=r"downgrade of 003[0-4] stopped"):
            command.downgrade(cfg, "0029")
        assert _version() in ("0031", "0032")  # 0035 / 0034 / 0033 undo cleanly; the credit history stops it
        assert _packet_sql("prestate.sql")[0] == before[0]  # the totals survive the refused downgrade
    finally:
        with _owner() as conn:
            _clean_6b(conn)
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0036: PAY-14 creator pricing limits (runtime roles only; backend/tests/dashboard/test_pricing_settings.py proves
#    the refusals and the boundaries as hyperchat_app) ──
def _pricing_guards() -> set[str]:
    with _owner() as conn:
        return {r[0] for r in conn.execute(
            "SELECT tgname FROM pg_trigger WHERE tgname IN ('streamers_check_pricing', 'streamer_voice_tiers_check') "
            "AND NOT tgisinternal")} | {r[0] for r in conn.execute(
            "SELECT proname FROM pg_proc WHERE pronamespace = 'public'::regnamespace "
            "AND proname IN ('streamers_check_pricing', 'streamer_voice_tiers_check')")}


def test_0036_pricing_limits_round_trip_keep_legacy_rows_and_never_restrict_the_owner(monkeypatch):
    """Legacy rows out of today's range (below the 40 / 150 / 100 floors, above 10,000, 6 tiers, 60-90 s) exist
    before 0036: the upgrade neither rewrites nor refuses them; the owner stays unrestricted; the downgrade removes
    exactly the two triggers and their functions and keeps every row."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0035")
    assert _pricing_guards() == set()
    try:
        with _owner() as conn:
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest36'")
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, min_text_amount_inr, "
                               "min_voice_amount_inr, media_min_amount, message_char_tiers) VALUES ('migtest36', "
                               "'M36', 10, 0, 20000, '[{\"min_amount\": 0, \"max_chars\": 900}]') "
                               "RETURNING id").fetchone()[0]
            conn.execute("INSERT INTO public.streamer_voice_tiers (streamer_id, min_amount_inr, max_duration_seconds) "
                         "VALUES (%s, 0, 60)", (sid,))
            before = conn.execute("SELECT min_text_amount_inr, min_voice_amount_inr, media_min_amount, "
                                  "message_char_tiers, updated_at FROM public.streamers WHERE id = %s",
                                  (sid,)).fetchone()
        command.upgrade(cfg, "0036")
        assert _version() == "0036"
        assert _pricing_guards() == {"streamers_check_pricing", "streamer_voice_tiers_check"}
        with _owner() as conn:  # nothing existing rewritten; the owner (migrations, legacy import) is not limited
            assert conn.execute("SELECT min_text_amount_inr, min_voice_amount_inr, media_min_amount, "
                                "message_char_tiers, updated_at FROM public.streamers WHERE id = %s",
                                (sid,)).fetchone() == before
            for n in range(6):
                conn.execute("INSERT INTO public.streamer_voice_tiers (streamer_id, min_amount_inr, "
                             "max_duration_seconds) VALUES (%s, %s, 90)", (sid, 100 + n))
            conn.execute("UPDATE public.streamers SET min_text_amount_inr = 50000 WHERE id = %s", (sid,))
            assert conn.execute("SELECT bool_or(has_function_privilege(r, 'public.streamers_check_pricing()', "
                                "'EXECUTE') OR has_function_privilege(r, 'public.streamer_voice_tiers_check()', "
                                "'EXECUTE')) FROM unnest(ARRAY['hyperchat_app', 'hyperchat_worker']) r"
                                ).fetchone()[0] is False  # no grant
        command.downgrade(cfg, "0035")  # drops only the guards: never refused, rows kept
        assert _version() == "0035" and _pricing_guards() == set()
        with _owner() as conn:
            assert conn.execute("SELECT count(*) FROM public.streamer_voice_tiers WHERE streamer_id = %s",
                                (sid,)).fetchone()[0] == 7
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest36'")  # cascades tiers
        command.upgrade(cfg, "head")
    assert _version() == HEAD




PAYMENT_DEFINER_FUNCTIONS = ("donation_accounting_apply", "donation_accounting_core", "donations_credit_writer",
                             "payment_accounting_apply_evaluation", "payment_accounting_keep",
                             "payment_accounting_lock_state", "payment_accounting_open_run",
                             "payment_accounting_reconcile", "payment_accounting_revert", "payment_accounting_set_state",
                             "payment_evidence_fp")
NV3_FUNCTIONS = ("stepup_guard_user_signups", "stepup_guard_streamer_insert")


def _functions_0037() -> dict:
    """{name: (md5 of the body, proconfig)} of the NV-3 guards and of the PAY-15-pinned DEFINER functions, and the
    user_signups / streamers triggers."""
    with _owner() as conn:
        rows = conn.execute("SELECT p.proname, md5(p.prosrc), coalesce(p.proconfig, '{}')::text[] FROM pg_proc p "
                            "WHERE p.pronamespace = 'public'::regnamespace AND p.proname = ANY(%s)",
                            (list(PAYMENT_DEFINER_FUNCTIONS + NV3_FUNCTIONS),)).fetchall()
        triggers = conn.execute("SELECT c.relname, t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                                "WHERE NOT t.tgisinternal AND c.relnamespace = 'public'::regnamespace "
                                "AND c.relname IN ('user_signups', 'streamers')").fetchall()
    return {"functions": {n: (h, tuple(c)) for n, h, c in rows}, "triggers": sorted(triggers)}


def _data_0037() -> list:
    """Every user_signups row and every streamer's updated_at, as the owner sees them: 0037 must never change data."""
    with _owner() as conn:
        return [conn.execute("SELECT * FROM public.user_signups ORDER BY id").fetchall(),
                conn.execute("SELECT id, updated_at FROM public.streamers ORDER BY id").fetchall()]


def test_0037_round_trip_changes_only_its_guards_and_triggers_never_data_or_payment_functions(monkeypatch):
    """0037 (SEC-A + NV-3): the upgrade re-creates the two 0027 guards with the applicant's address and adds the two
    SEC-A triggers; it leaves every PAY-15-pinned SECURITY DEFINER payment function exactly as it was (body and
    proconfig); the downgrade to 0036 restores exactly the 0036 catalog of those objects; no row is read or written."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0036")
    try:
        with _owner() as conn:
            conn.execute("DELETE FROM public.user_signups WHERE email = 'migtest37@authtest.invalid'")
            conn.execute("INSERT INTO public.user_signups (name, email, mobile_number) VALUES "
                         "('M37', 'migtest37@authtest.invalid', '+91 90000 00037')")
        at_0036, data = _functions_0037(), _data_0037()
        assert set(at_0036["functions"]) == set(PAYMENT_DEFINER_FUNCTIONS + NV3_FUNCTIONS)
        command.upgrade(cfg, "0037")
        assert _version() == "0037" and _data_0037() == data
        at_0037 = _functions_0037()
        for name in PAYMENT_DEFINER_FUNCTIONS:  # no payment object: the verifier's no_payment_delta holds
            assert at_0037["functions"][name] == at_0036["functions"][name], name
        for name in NV3_FUNCTIONS:
            assert at_0037["functions"][name][0] != at_0036["functions"][name][0], name  # re-created with the email
            assert at_0037["functions"][name][1] == at_0036["functions"][name][1], name
        added = set(at_0037["triggers"]) - set(at_0036["triggers"])
        assert added == {("streamers", "aad_stepup_guard_soundboard"), ("user_signups", "aad_stepup_guard_reopen")}
        assert set(at_0036["triggers"]) <= set(at_0037["triggers"])
        command.downgrade(cfg, "0036")  # restores exactly the 0036 objects, keeps every row
        assert _version() == "0036" and _functions_0037() == at_0036 and _data_0037() == data
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.user_signups WHERE email = 'migtest37@authtest.invalid'")
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def _objects_0038() -> dict:
    """{name: (md5 of the body, proconfig, ACL)} of the invite guard, onboarding_issue_invite and the PAY-15-pinned
    DEFINER functions, and the user_invites triggers."""
    with _owner() as conn:
        rows = conn.execute("SELECT p.proname, md5(p.prosrc), coalesce(p.proconfig, '{}')::text[], "
                            "coalesce(p.proacl, '{}')::text[] FROM pg_proc p "
                            "WHERE p.pronamespace = 'public'::regnamespace AND p.proname = ANY(%s)",
                            (list(PAYMENT_DEFINER_FUNCTIONS + ("stepup_guard_user_invites",
                                                               "onboarding_issue_invite")),)).fetchall()
        triggers = conn.execute("SELECT t.tgname FROM pg_trigger t WHERE NOT t.tgisinternal "
                                "AND t.tgrelid = 'public.user_invites'::regclass ORDER BY 1").fetchall()
    return {"functions": {n: (h, tuple(c), tuple(a)) for n, h, c, a in rows}, "triggers": triggers}


def _data_0038() -> list:
    """Every application, invitation and application event, as the owner sees them: 0038 never changes data."""
    with _owner() as conn:
        return [conn.execute(f"SELECT * FROM public.{t} ORDER BY id").fetchall()
                for t in ("user_signups", "user_invites", "application_events")]


def test_0038_round_trip_changes_only_the_invite_guard_and_its_function_never_data(monkeypatch):
    """0038 (onboarding invite guard exception): the upgrade adds onboarding_issue_invite (EXECUTE for
    hyperchat_lifecycle only) and re-creates 0027's user_invites guard with the one exception; no trigger and no
    PAY-15-pinned function changes; the downgrade restores exactly the 0037 catalog; no row is read or written."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0037")
    try:
        with _owner() as conn:
            conn.execute("DELETE FROM public.user_signups WHERE email = 'migtest38@authtest.invalid'")
            conn.execute("INSERT INTO public.user_signups (name, email, mobile_number) VALUES "
                         "('M38', 'migtest38@authtest.invalid', '+91 90000 00038')")
        at_0037, data = _objects_0038(), _data_0038()
        assert "onboarding_issue_invite" not in at_0037["functions"]
        command.upgrade(cfg, "0038")
        assert _version() == "0038" and _data_0038() == data
        at_0038 = _objects_0038()
        for name in PAYMENT_DEFINER_FUNCTIONS:  # no payment object: the verifier's no_payment_delta holds
            assert at_0038["functions"][name] == at_0037["functions"][name], name
        guard_37 = at_0037["functions"]["stepup_guard_user_invites"]
        guard_38 = at_0038["functions"]["stepup_guard_user_invites"]
        assert guard_38[0] != guard_37[0] and guard_38[1:] == guard_37[1:]  # body only: same config, same ACL
        _, config, acl = at_0038["functions"]["onboarding_issue_invite"]
        assert "search_path=pg_catalog, public, pg_temp" in config
        assert {entry.split("=", 1)[0] for entry in acl} == {"hyperchat_owner", "hyperchat_lifecycle"}, acl
        assert at_0038["triggers"] == at_0037["triggers"]
        command.downgrade(cfg, "0037")  # restores exactly the 0037 objects, keeps every row
        assert _version() == "0037" and _objects_0038() == at_0037 and _data_0038() == data
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.user_signups WHERE email = 'migtest38@authtest.invalid'")
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def _objects_0039() -> dict:
    with _owner() as conn:
        return {
            "table": conn.execute("SELECT to_regclass('public.creator_image_uploads') IS NOT NULL").fetchone()[0],
            "guard": conn.execute("SELECT count(*) FROM pg_proc WHERE proname = 'creator_image_uploads_guard'"
                                  ).fetchone()[0],
            "functions": conn.execute("SELECT p.proname, md5(p.prosrc) FROM pg_proc p WHERE p.proname = ANY(%s) "
                                      "ORDER BY 1", (list(PAYMENT_DEFINER_FUNCTIONS),)).fetchall(),
            "streamers": conn.execute("SELECT id, updated_at, brand_logo_url, background_url FROM public.streamers "
                                      "ORDER BY id").fetchall(),
        }


def _privileges_0039() -> dict:
    with _owner() as conn:
        return {role: [p for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
                       if conn.execute("SELECT has_table_privilege(%s, 'public.creator_image_uploads', %s)",
                                       (role, p)).fetchone()[0]]
                for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle",
                             "hyperchat_stepup", "hyperchat_readonly")}


def test_0039_round_trip_adds_only_the_image_records_and_refuses_to_drop_any(monkeypatch):
    """0039 (creator_image_uploads): the table, its guard and grants (the API: SELECT, INSERT, UPDATE; no DELETE; the
    worker nothing); no streamer row and no PAY-15-pinned function changes; the downgrade refuses while a record
    exists, changing nothing, and on an empty table restores the 0038 catalog."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0038")
    sid = None
    try:
        before = _objects_0039()
        assert (before["table"], before["guard"]) == (False, 0)
        command.upgrade(cfg, "0039")
        after = _objects_0039()
        assert (after["table"], after["guard"]) == (True, 1)
        assert after["functions"] == before["functions"] and after["streamers"] == before["streamers"]
        assert _privileges_0039() == {"hyperchat_app": ["SELECT", "INSERT", "UPDATE"], "hyperchat_worker": [],
                                      "hyperchat_auth": [], "hyperchat_lifecycle": [], "hyperchat_stepup": [],
                                      "hyperchat_readonly": ["SELECT"]}
        with _owner() as conn:
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, razorpay_account) VALUES "
                               "('migtest-0039', 'M39', 'primary') RETURNING id::text").fetchone()[0]
            conn.execute("INSERT INTO public.creator_image_uploads (streamer_id, kind, state, variants) VALUES "
                         "(%s, 'profile', 'ready', %s::jsonb)",
                         (sid, f'[{{"key": "creator-assets/{sid}/logo/{"a" * 64}.webp"}}]'))
        with pytest.raises(Exception, match="downgrade of 0039 stopped"):
            command.downgrade(cfg, "0038")
        assert _version() == "0039" and _objects_0039()["table"]  # nothing was changed
        with _owner() as conn:
            conn.execute("DELETE FROM public.creator_image_uploads WHERE streamer_id = %s", (sid,))
            conn.execute("DELETE FROM public.streamers WHERE id = %s", (sid,))
        sid = None
        command.downgrade(cfg, "0038")
        assert _version() == "0038" and _objects_0039() == before
    finally:
        if sid is not None:
            with _owner() as conn:
                conn.execute("DELETE FROM public.creator_image_uploads WHERE streamer_id = %s", (sid,))
                conn.execute("DELETE FROM public.streamers WHERE id = %s", (sid,))
        command.upgrade(cfg, "head")
    assert _version() == HEAD


WF40 = "a3b2c1d0-4444-4555-8666-777777777777"
FUNCTIONS_0040 = ("kyc_create_session", "kyc_receive_webhook", "kyc_effective")


def _objects_0040() -> dict:
    with _owner() as conn:
        return {
            "tables": sorted(t for t in _tables() if t.startswith("kyc_")),
            "functions": conn.execute("SELECT p.oid::regprocedure::text, md5(p.prosrc), "
                                      "coalesce(p.proacl, '{}')::text[] FROM pg_proc p "
                                      "WHERE p.pronamespace = 'public'::regnamespace AND p.proname LIKE 'kyc\\_%%' "
                                      "ORDER BY 1").fetchall(),
            "columns": conn.execute("SELECT table_name, column_name FROM information_schema.columns WHERE "
                                    "table_schema = 'public' AND table_name LIKE 'kyc\\_%%' ORDER BY 1, 2").fetchall(),
            "payment": conn.execute("SELECT p.proname, md5(p.prosrc) FROM pg_proc p WHERE p.proname = ANY(%s) "
                                    "ORDER BY 1", (list(PAYMENT_DEFINER_FUNCTIONS),)).fetchall(),
        }


def test_0040_round_trip_keeps_the_primary_and_refuses_to_drop_another_account(monkeypatch):
    """0040 (several Didit accounts): the 0022 functions are replaced (the five-argument kyc_create_session stays,
    for the previous release), the new tables are unreadable for every runtime role where they hold secrets, no
    PAY-15 function changes, and the downgrade refuses while an extra account exists, then restores the exact 0039
    catalog."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0039")
    added = False
    try:
        before = _objects_0040()
        command.upgrade(cfg, "0040")
        after = _objects_0040()
        assert after["payment"] == before["payment"]
        assert set(after["tables"]) - set(before["tables"]) == {
            "kyc_provider_accounts", "kyc_account_pins", "kyc_account_reservations", "kyc_account_events"}
        names = {f for f, _, _ in after["functions"]}
        assert {"kyc_create_session(uuid,uuid,uuid,integer,text)",
                "kyc_create_session(uuid,uuid,uuid,integer,text,text)", "kyc_assign_account(uuid)"} <= names
        with _owner() as conn:
            for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_readonly", "hyperchat_auth",
                         "hyperchat_lifecycle", "hyperchat_stepup"):
                for table in ("kyc_provider_accounts", "kyc_provider_config"):
                    assert not conn.execute("SELECT has_table_privilege(%s, %s, 'SELECT')",
                                            (role, "public." + table)).fetchone()[0], (role, table)
            assert conn.execute("SELECT has_function_privilege('hyperchat_app', 'public.kyc_create_session(uuid, uuid, "
                                "uuid, integer, text)', 'EXECUTE')").fetchone()[0]  # the previous release's call
            conn.execute("INSERT INTO public.kyc_provider_config (environment, workflow_id, application_id, "
                         "webhook_secret) VALUES ('sandbox', %s, gen_random_uuid(), 'whsec_migtest_0123456789') "
                         "ON CONFLICT (singleton) DO UPDATE SET environment = EXCLUDED.environment, "
                         "workflow_id = EXCLUDED.workflow_id, application_id = EXCLUDED.application_id", (WF40,))
            added = True
        # The operator's tool: an account is added with its secret from stdin (never argv), then disabled, audited.
        monkeypatch.setattr("sys.stdin", io.StringIO("whsec_migtest_b_0123456789\nwhsec_migtest_p_0123456789\n"))
        assert kyc_provider_account.main(["--operator", "migtest", "add", "--account", "migtest-b", "--application-id",
                                          "5e5e5e5e-0000-4000-8000-000000000040", "--workflow-id", WF40,
                                          "--secret-stdin"]) == 0
        assert kyc_provider_account.main(["--operator", "migtest", "add", "--account", "primary", "--application-id",
                                          "5e5e5e5e-0000-4000-8000-000000000041", "--workflow-id", WF40,
                                          "--secret-stdin"]) == 2  # the primary is not an extra account
        assert kyc_provider_account.main(["--operator", "migtest", "disable", "--account", "migtest-b"]) == 0
        with _owner() as conn:
            assert conn.execute("SELECT webhook_secret, enabled FROM public.kyc_provider_accounts "
                                "WHERE account_id = 'migtest-b'").fetchone() == ("whsec_migtest_b_0123456789", False)
            assert conn.execute("SELECT action, operator, detail::text NOT LIKE '%%whsec%%' FROM "
                                "public.kyc_account_events ORDER BY created_at").fetchall() == [
                ("account_added", "migtest", True), ("account_changed", "migtest", True)]
        with pytest.raises(Exception, match="downgrade of 0040 stopped"):
            command.downgrade(cfg, "0039")
        assert _version() == "0040"
        with _owner() as conn:
            conn.execute("DELETE FROM public.kyc_provider_accounts WHERE account_id = 'migtest-b'")
            conn.execute("DELETE FROM public.kyc_account_events")
            conn.execute("DELETE FROM public.kyc_provider_config")
            added = False
        command.downgrade(cfg, "0039")
        assert _version() == "0039" and _objects_0040() == before
    finally:
        if added:
            with _owner() as conn:
                conn.execute("DELETE FROM public.kyc_provider_accounts WHERE account_id = 'migtest-b'")
                conn.execute("DELETE FROM public.kyc_account_events")
                conn.execute("DELETE FROM public.kyc_provider_config")
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def _objects_0041() -> dict:
    with _owner() as conn:
        return {
            "tables": sorted(t for t in _tables() if t.startswith("kyc_")),
            "functions": conn.execute("SELECT p.oid::regprocedure::text, md5(p.prosrc), "
                                      "coalesce(p.proacl, '{}')::text[] FROM pg_proc p "
                                      "WHERE p.pronamespace = 'public'::regnamespace AND p.proname LIKE 'kyc%' "
                                      "ORDER BY 1").fetchall(),
            "triggers": conn.execute("SELECT tgrelid::regclass::text, tgname FROM pg_trigger WHERE NOT tgisinternal "
                                     "AND tgname LIKE 'kyc_payout%' ORDER BY 1, 2").fetchall(),
            "payment": conn.execute("SELECT p.proname, md5(p.prosrc) FROM pg_proc p WHERE p.proname = ANY(%s) "
                                    "ORDER BY 1", (list(PAYMENT_DEFINER_FUNCTIONS),)).fetchall(),
        }


def test_0041_round_trip_adds_the_pan_evidence_and_refuses_to_drop_an_acknowledgement(monkeypatch):
    """0041 (PAN evidence): the policy is seeded with IND + TAX_CARD_STANDARD, the payout holds and acknowledgements
    are not writable by the worker and holds not by the API, no PAY-15 function changes; the downgrade refuses while
    an acknowledgement exists, then restores the exact 0040 catalog (0022's kyc_check_statuses / kyc_apply_refresh)."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0040")
    uid = None
    try:
        before = _objects_0041()
        command.upgrade(cfg, "0041")
        after = _objects_0041()
        assert after["payment"] == before["payment"]
        assert set(after["tables"]) - set(before["tables"]) == {"kyc_document_policy", "kyc_payout_holds",
                                                                "kyc_pan_acknowledgements"}
        with _owner() as conn:
            assert conn.execute("SELECT issuing_state, document_type, document_subtype FROM public.kyc_document_policy"
                                ).fetchall() == [("IND", None, "TAX_CARD_STANDARD")]
            for table, role, privilege, allowed in (
                    ("kyc_payout_holds", "hyperchat_app", "INSERT", False), ("kyc_payout_holds", "hyperchat_app",
                                                                             "SELECT", True),
                    ("kyc_document_policy", "hyperchat_app", "UPDATE", False),
                    ("kyc_pan_acknowledgements", "hyperchat_app", "INSERT", True),
                    ("kyc_pan_acknowledgements", "hyperchat_app", "DELETE", False),
                    ("kyc_pan_acknowledgements", "hyperchat_worker", "SELECT", False)):
                assert conn.execute("SELECT has_table_privilege(%s, %s, %s)",
                                    (role, "public." + table, privilege)).fetchone()[0] is allowed, (table, role)
            uid = conn.execute("INSERT INTO public.users (email) VALUES ('migtest41@x.invalid') RETURNING id"
                               ).fetchone()[0]
            conn.execute("INSERT INTO public.kyc_pan_acknowledgements (user_id, text_version, text_sha256) VALUES "
                         "(%s, 'v', repeat('a', 64))", (uid,))
        with pytest.raises(Exception, match="downgrade of 0041 stopped"):
            command.downgrade(cfg, "0040")
        assert _version() == "0041"
        with _owner() as conn:
            conn.execute("DELETE FROM public.kyc_pan_acknowledgements WHERE user_id = %s", (uid,))
            conn.execute("DELETE FROM public.users WHERE id = %s", (uid,))
            uid = None
        command.downgrade(cfg, "0040")
        assert _version() == "0040" and _objects_0041() == before
    finally:
        if uid is not None:
            with _owner() as conn:
                conn.execute("DELETE FROM public.kyc_pan_acknowledgements WHERE user_id = %s", (uid,))
                conn.execute("DELETE FROM public.users WHERE id = %s", (uid,))
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def _objects_0042() -> dict:
    with _owner() as conn:
        return {
            "tables": sorted(t for t in _tables() if t.startswith("onboarding_")),
            "functions": conn.execute("SELECT p.oid::regprocedure::text, md5(p.prosrc), "
                                      "coalesce(p.proacl, '{}')::text[], coalesce(p.proconfig, '{}')::text[] "
                                      "FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace "
                                      "AND (p.proname LIKE 'onboarding%%' OR p.proname LIKE 'stepup_guard%%') "
                                      "ORDER BY 1").fetchall(),
            "triggers": conn.execute("SELECT tgrelid::regclass::text, tgname FROM pg_trigger WHERE NOT tgisinternal "
                                     "ORDER BY 1, 2").fetchall(),
            "payment": conn.execute("SELECT p.proname, md5(p.prosrc) FROM pg_proc p WHERE p.proname = ANY(%s) "
                                    "ORDER BY 1", (list(PAYMENT_DEFINER_FUNCTIONS),)).fetchall(),
            "streamers": conn.execute("SELECT id, status, updated_at FROM public.streamers ORDER BY id").fetchall(),
        }


def test_0042_round_trip_adds_automatic_activation_switched_off_and_refuses_to_drop_its_audit(monkeypatch):
    """0042 (automatic activation): the switch starts off; the transition is EXECUTE for hyperchat_lifecycle only,
    the rule for hyperchat_app; no runtime role writes the new tables; only stepup_guard_streamers' body changes and no
    PAY-15 function; the downgrade refuses while the switch is on or any switch change exists, then restores the exact
    0041 catalog (0027's guard) without touching a creator."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0041")
    try:
        before = _objects_0042()
        command.upgrade(cfg, "0042")
        after = _objects_0042()
        assert after["payment"] == before["payment"] and after["streamers"] == before["streamers"]
        assert after["tables"] == ["onboarding_activations", "onboarding_settings", "onboarding_settings_events"]
        assert set(after["triggers"]) - set(before["triggers"]) == {("onboarding_settings", "onboarding_settings_audit")}
        guards_before = {f[0]: f for f in before["functions"] if f[0].startswith("stepup_guard")}
        guards_after = {f[0]: f for f in after["functions"] if f[0].startswith("stepup_guard")}
        changed = {name for name in guards_after if guards_after[name] != guards_before[name]}
        assert changed == {"stepup_guard_streamers()"}
        new_guard, old_guard = guards_after["stepup_guard_streamers()"], guards_before["stepup_guard_streamers()"]
        assert new_guard[1] != old_guard[1] and new_guard[2:] == old_guard[2:]  # body only: same ACL and config
        acl = {f[0]: {e.split("=", 1)[0] for e in f[2]} for f in after["functions"]}
        assert acl["onboarding_auto_activate(uuid,text)"] == {"hyperchat_owner", "hyperchat_lifecycle"}
        assert acl["onboarding_activation_block(uuid)"] == {"hyperchat_owner", "hyperchat_app"}
        assert acl["onboarding_pan_covered(uuid)"] == {"hyperchat_owner", "hyperchat_app"}
        assert acl["onboarding_set_auto_activation(boolean,text,text)"] == {"hyperchat_owner"}
        assert acl["onboarding_settings_audit()"] == {"hyperchat_owner"}
        with _owner() as conn:
            assert conn.execute("SELECT auto_activation, changed_at FROM public.onboarding_settings").fetchall() == [
                (False, None)]
            for table in ("onboarding_settings", "onboarding_settings_events", "onboarding_activations"):
                for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle",
                             "hyperchat_stepup"):
                    for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                        assert not conn.execute("SELECT has_table_privilege(%s, %s, %s)",
                                                (role, "public." + table, privilege)).fetchone()[0], (table, role)
            assert conn.execute("SELECT public.onboarding_set_auto_activation(true, 'migtest42', 'T-42')"
                                ).fetchone()[0] == "on"
        with pytest.raises(Exception, match="downgrade of 0042 stopped"):
            command.downgrade(cfg, "0041")
        assert _version() == "0042"
        with _owner() as conn:
            conn.execute("SELECT public.onboarding_set_auto_activation(false, 'migtest42', 'T-42')")
        with pytest.raises(Exception, match="downgrade of 0042 stopped"):  # its audit is never dropped
            command.downgrade(cfg, "0041")
        with _owner() as conn:
            conn.execute("DELETE FROM public.onboarding_settings_events WHERE changed_by = 'migtest42'")
        command.downgrade(cfg, "0041")
        assert _version() == "0041" and _objects_0042() == before
    finally:
        if _version() == "0042":
            with _owner() as conn:
                conn.execute("UPDATE public.onboarding_settings SET auto_activation = false, changed_by = 'migtest42', "
                             "approval_reference = 'T-42'")
                conn.execute("DELETE FROM public.onboarding_settings_events WHERE changed_by = 'migtest42'")
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0043: pg_temp last in the 11 SECURITY DEFINER payment search paths (security audit 2026-11-26) ──────────────
PG_TEMP_FUNCTIONS = PAYMENT_DEFINER_FUNCTIONS  # the 11 PAY-15 SECURITY DEFINER functions


def _functions_0043() -> dict:
    """{name: (md5 of the body, proconfig, owner, ACL)} of every public function: 0043 may change only 11 proconfigs."""
    with _owner() as conn:
        rows = conn.execute("SELECT p.oid::regprocedure::text, md5(p.prosrc), coalesce(p.proconfig, '{}')::text[], "
                            "p.proowner::regrole::text, coalesce(p.proacl::text, '') FROM pg_proc p "
                            "WHERE p.pronamespace = 'public'::regnamespace").fetchall()
    return {sig: (body, tuple(config), owner, acl) for sig, body, config, owner, acl in rows}


def _data_0043() -> list:
    """The payment rows 0043 must never touch, as the owner sees them."""
    tables = ("donations", "streamer_donator_totals", "donation_credit_events", "donation_reversals",
              "payment_accounting_state")
    with _owner() as conn:
        return [conn.execute(f"SELECT md5(coalesce(string_agg(t::text, '|' ORDER BY t::text), '')) "
                             f"FROM public.{table} t").fetchone()[0] for table in tables]


def test_0043_round_trip_changes_only_the_11_search_paths_never_data(monkeypatch):
    """0043: the upgrade puts pg_temp last in the 11 SECURITY DEFINER payment search paths (lock_timeout on set_state
    kept) and changes no body, owner, ACL or other function; the downgrade restores exactly the 0042 catalog; neither
    reads nor writes a row."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0042")
    try:
        at_0042, data = _functions_0043(), _data_0043()
        by_name = {sig.split("(")[0]: sig for sig in at_0042}
        assert set(PG_TEMP_FUNCTIONS) <= set(by_name)
        command.upgrade(cfg, "0043")
        assert _version() == "0043" and _data_0043() == data
        at_0043 = _functions_0043()
        assert set(at_0043) == set(at_0042)
        changed = {sig for sig in at_0042 if at_0043[sig] != at_0042[sig]}
        assert changed == {by_name[n] for n in PG_TEMP_FUNCTIONS}, changed
        for name in PG_TEMP_FUNCTIONS:
            body, config, owner, acl = at_0043[by_name[name]]
            assert (body, owner, acl) == at_0042[by_name[name]][0:1] + at_0042[by_name[name]][2:], name
            assert config[0] == "search_path=pg_catalog, public, pg_temp", (name, config)
            assert config[1:] == at_0042[by_name[name]][1][1:], name  # lock_timeout on set_state kept
        command.downgrade(cfg, "0042")
        assert _version() == "0042" and _functions_0043() == at_0042 and _data_0043() == data
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def test_every_security_definer_function_puts_pg_temp_last(monkeypatch):
    """Security audit 2026-11-26 (0043): at head, no SECURITY DEFINER function in public lets a caller's TEMP table
    shadow a name: each sets search_path, and pg_temp is its last entry. A catalog query, so it guards future
    migrations as well."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    command.upgrade(_cfg(), "head")
    with _owner() as conn:
        rows = conn.execute("SELECT p.oid::regprocedure::text, (SELECT c FROM unnest(p.proconfig) c "
                            "WHERE c LIKE 'search_path=%%') FROM pg_proc p "
                            "WHERE p.pronamespace = 'public'::regnamespace AND p.prosecdef").fetchall()
    assert rows  # the schema has SECURITY DEFINER functions
    bad = [(fn, sp) for fn, sp in rows if sp is None or sp.replace(" ", "").split(",")[-1] != "pg_temp"]
    assert bad == [], bad


# ── 0044: a new creator starts unclaimed and not soundboard-enabled (security audit run-4) ───────────────────────────
def _as(role: str):
    """A connection that logs in as `role` (the CI cluster trusts local connections), so session_user is that role."""
    return psycopg.connect(_libpq(DSN).replace("hyperchat_migrator@", f"{role}@", 1), autocommit=True)


def _insert_guard_0044() -> tuple[bool, bool]:
    """(the trigger exists, hyperchat_app may EXECUTE its function)."""
    with _owner() as conn:
        trigger = conn.execute("SELECT count(*) FROM pg_trigger WHERE tgrelid = 'public.streamers'::regclass "
                               "AND tgname = 'aad_stepup_guard_streamer_insert_columns'").fetchone()[0] == 1
        fn = conn.execute("SELECT p.oid FROM pg_proc p WHERE p.proname = 'stepup_guard_streamer_insert_columns'"
                          ).fetchone()
        callable_by_app = fn is not None and conn.execute(
            "SELECT has_function_privilege('hyperchat_app', %s::oid, 'EXECUTE')", (fn[0],)).fetchone()[0]
    return trigger, callable_by_app


def test_0044_refuses_a_claimed_or_eligible_new_creator_from_the_api_roles_only(monkeypatch):
    """0044: an API role cannot insert a creator with user_id set or soundboard_enabled true (any enforcement state),
    an operator can; the downgrade removes exactly the trigger and its function."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    with _owner() as conn:
        conn.execute("DELETE FROM public.streamers WHERE streamer_slug LIKE 'migtest44%%'")
        conn.execute("DELETE FROM public.users WHERE email::text = 'migtest44@x.invalid'")
        uid = conn.execute("INSERT INTO public.users (email) VALUES ('migtest44@x.invalid') RETURNING id").fetchone()[0]
    try:
        assert _insert_guard_0044() == (True, False)
        for role in ("hyperchat_app", "hyperchat_worker"):
            for column, value in (("user_id", uid), ("soundboard_enabled", True)):
                with _as(role) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(f"INSERT INTO public.streamers (streamer_slug, streamer_name, {column}) "
                                 "VALUES ('migtest44-x', 'X', %s)", (value,))
        with _owner() as conn:  # the operator and the legacy import (non-API login roles) are unaffected
            conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, user_id, soundboard_enabled) "
                         "VALUES ('migtest44-op', 'Op', %s, true)", (uid,))
        command.downgrade(cfg, "0043")
        assert _version() == "0043" and _insert_guard_0044() == (False, False)
        command.upgrade(cfg, "0044")
        assert _insert_guard_0044() == (True, False)
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug LIKE 'migtest44%%'")
            conn.execute("DELETE FROM public.users WHERE email::text = 'migtest44@x.invalid'")
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0045: suspensions and account revocations in the KYC witness; revoked accounts' webhooks ignored (audit run-4) ──
def _body(name: str) -> str:
    with _owner() as conn:
        return conn.execute("SELECT prosrc FROM pg_proc WHERE proname = %s", (name,)).fetchone()[0]


def test_0045_round_trip_and_its_downgrade_refuses_once_the_audit_holds_its_events(monkeypatch):
    """0045 re-creates three KYC functions with one insertion each; the downgrade restores 0023's and 0040's bodies
    and the narrower action CHECK, and refuses while a 'creator_suspended' or 'account_revoked' event exists."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    try:
        assert "'creator_suspended', s.id" in _body("kyc_change_creator_status")
        assert "kyc_enforcement_log('account_revoked'" in _body("kyc_account_revoke")
        assert "RETURN 'account_revoked'" in _body("kyc_receive_webhook")
        with _owner() as conn:
            event = conn.execute("INSERT INTO public.kyc_enforcement_events (action, detail) "
                                 "VALUES ('account_revoked', 'migtest45') RETURNING id").fetchone()[0]
        try:
            with pytest.raises(Exception, match="0045 downgrade refused"):
                command.downgrade(cfg, "0044")
            assert _version() == "0045"  # the refusal stops at 0045 (later revisions were already downgraded)
        finally:
            with _owner() as conn:
                conn.execute("DELETE FROM public.kyc_enforcement_events WHERE id = %s", (event,))
        command.downgrade(cfg, "0044")
        assert _version() == "0044"
        assert "creator_suspended', s.id" not in _body("kyc_change_creator_status")
        assert "RETURN 'account_revoked'" not in _body("kyc_receive_webhook")
        with _owner() as conn, pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO public.kyc_enforcement_events (action) VALUES ('creator_suspended')")
        command.upgrade(cfg, "0045")
        assert "RETURN 'account_revoked'" in _body("kyc_receive_webhook")
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# (moderation_mode, media_moderation_enabled) -> (text, voice, media approval required) as 0046 backfills: today's rule,
# NULL read as the column default ('auto_approve' / true)
LEGACY_SETTINGS_0046 = {
    "migtest46-manual": (("manual", False), (True, True, True)),
    "migtest46-manual-null": (("manual", None), (True, True, True)),
    "migtest46-auto-off": (("auto_approve", False), (False, False, False)),
    "migtest46-auto-on": (("auto_approve", True), (False, True, True)),
    "migtest46-auto-null": (("auto_approve", None), (False, True, True)),
    "migtest46-null-off": ((None, False), (False, False, False)),
    "migtest46-null-null": ((None, None), (False, True, True)),
}
APPROVAL_COLUMNS_0046 = ("text_approval_required", "voice_approval_required", "media_approval_required")


def _objects_0046() -> dict:
    with _owner() as conn:
        return {
            "columns": conn.execute("SELECT attname FROM pg_attribute WHERE attrelid = 'public.streamers'::regclass "
                                    "AND attnum > 0 AND NOT attisdropped AND attname = ANY(%s) ORDER BY 1",
                                    (list(APPROVAL_COLUMNS_0046),)).fetchall(),
            "check": conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = "
                                  "'public.donations'::regclass AND conname = 'donations_attachment_without_message'"
                                  ).fetchall(),
            "payment": conn.execute("SELECT p.proname, md5(p.prosrc) FROM pg_proc p WHERE p.proname = ANY(%s) "
                                    "ORDER BY 1", (list(PAYMENT_DEFINER_FUNCTIONS),)).fetchall(),
            "triggers": conn.execute("SELECT tgrelid::regclass::text, tgname, tgenabled FROM pg_trigger "
                                     "WHERE NOT tgisinternal ORDER BY 1, 2").fetchall(),
            "streamers": conn.execute("SELECT id, updated_at, moderation_mode, media_moderation_enabled "
                                      "FROM public.streamers ORDER BY id").fetchall(),
        }


def test_0046_round_trip_maps_each_creator_to_per_mode_approval_and_adds_the_message_check(monkeypatch):
    """0046 (per-mode moderation): every existing creator keeps today's behaviour (each legacy combination, NULLs
    included), no creator's updated_at or old setting moves, no trigger or PAY-15 function changes; the donations
    CHECK refuses a new row with a message and an attachment but exempts older rows; the downgrade drops the CHECK and
    the columns."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    down = "0045"  # 0046's down_revision
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, down)
    sids: dict[str, str] = {}
    try:
        with _owner() as conn:
            for slug, ((mode, media), _) in LEGACY_SETTINGS_0046.items():
                sids[slug] = conn.execute(
                    "INSERT INTO public.streamers (streamer_slug, streamer_name, status, moderation_mode, "
                    "media_moderation_enabled) VALUES (%s, 'M46', 'active', %s, %s) RETURNING id::text",
                    (slug, mode, media)).fetchone()[0]
            old = conn.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, "
                               "amount_inr, payment_status, moderation_status, message, voice_message_url) VALUES "
                               "(%s, 'migtest46-old', 'Old', 1, 'INR', 1, 'pending', 'pending', 'old text', "
                               "'https://x.example/v.webm') RETURNING id::text",
                               (sids["migtest46-manual"],)).fetchone()[0]
        before = _objects_0046()
        assert before["columns"] == [] and before["check"] == []
        command.upgrade(cfg, "0046")
        after = _objects_0046()
        assert after["payment"] == before["payment"] and after["triggers"] == before["triggers"]
        assert after["streamers"] == before["streamers"]  # no updated_at, no old setting moved
        assert after["columns"] == [(c,) for c in sorted(APPROVAL_COLUMNS_0046)]
        [(definition,)] = after["check"]
        assert "created_at <" in definition and "message IS NULL" in definition
        with _owner() as conn:
            got = {s: tuple(r) for s, *r in conn.execute(
                f"SELECT streamer_slug, {', '.join(APPROVAL_COLUMNS_0046)} FROM public.streamers "
                "WHERE streamer_slug = ANY(%s)", (list(LEGACY_SETTINGS_0046),)).fetchall()}
            assert got == {slug: required for slug, (_, required) in LEGACY_SETTINGS_0046.items()}
            # the older row keeps both and can still be updated; a new row with both is refused
            conn.execute("UPDATE public.donations SET moderation_status = 'rejected' WHERE id = %s", (old,))
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, "
                             "amount_inr, payment_status, moderation_status, message, hypersound_url) VALUES "
                             "(%s, 'migtest46-new', 'New', 1, 'INR', 1, 'pending', 'pending', 'x', 'https://x/h.mp3')",
                             (sids["migtest46-manual"],))
            for column in APPROVAL_COLUMNS_0046:
                with pytest.raises(psycopg.errors.NotNullViolation):
                    conn.execute(f"UPDATE public.streamers SET {column} = NULL WHERE id = %s",
                                 (sids["migtest46-manual"],))
        command.downgrade(cfg, down)
        assert _version() == down
        gone = _objects_0046()
        assert gone["columns"] == [] and gone["check"] == [] and gone["streamers"] == before["streamers"]
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.donations WHERE order_id LIKE 'migtest46-%%'")
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug LIKE 'migtest46-%%'")
        command.upgrade(cfg, "head")
    assert _version() == HEAD


AI_STREAMER_COLUMNS_0047 = ("ai_music_enabled", "ai_music_min_amount_inr", "ai_music_seconds", "ai_sfx_enabled",
                            "ai_sfx_min_amount_inr", "ai_sfx_seconds", "hypersound_enabled")


def _objects_0047() -> dict:
    with _owner() as conn:
        return {
            "streamer_columns": conn.execute(
                "SELECT attname FROM pg_attribute WHERE attrelid = 'public.streamers'::regclass AND attnum > 0 "
                "AND NOT attisdropped AND attname = ANY(%s) ORDER BY 1", (list(AI_STREAMER_COLUMNS_0047),)).fetchall(),
            "donation_columns": conn.execute(
                "SELECT attname FROM pg_attribute WHERE attrelid = 'public.donations'::regclass AND attnum > 0 "
                "AND NOT attisdropped AND attname LIKE 'ai\\_%%' ORDER BY 1").fetchall(),
            "check": conn.execute("SELECT count(*) FROM pg_constraint WHERE conname = 'donations_ai_request'"
                                  ).fetchone()[0],
            "index": conn.execute("SELECT to_regclass('public.tts_moderation_audit_blocked_donation_idx') IS NOT NULL"
                                  ).fetchone()[0],
            "payment": conn.execute("SELECT p.proname, md5(p.prosrc) FROM pg_proc p WHERE p.proname = ANY(%s) "
                                    "ORDER BY 1", (list(PAYMENT_DEFINER_FUNCTIONS),)).fetchall(),
            "triggers": conn.execute("SELECT tgrelid::regclass::text, tgname, tgenabled FROM pg_trigger "
                                     "WHERE NOT tgisinternal ORDER BY 1, 2").fetchall(),
            "soundboard": conn.execute("SELECT md5(prosrc) FROM pg_proc WHERE proname IN ('stepup_guard_soundboard', "
                                       "'stepup_guard_streamer_insert_columns') ORDER BY proname").fetchall(),
            "streamers": conn.execute("SELECT id, updated_at, soundboard_enabled FROM public.streamers ORDER BY id"
                                      ).fetchall(),
        }


def test_0047_round_trip_adds_the_ai_hypersound_columns_and_refuses_to_drop_a_paid_ai_request(monkeypatch):
    """0047 (AI sound effects and music in the HyperSound option): the streamers settings with their defaults and
    CHECKs, the donations request columns and their CHECK, no trigger, no PAY-15 function and no step-up guard change
    (soundboard_enabled untouched); the downgrade refuses while a donation carries an AI request, then restores 0046."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0046")
    sid = None
    try:
        with _owner() as conn:
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, status) VALUES "
                               "('migtest47', 'M47', 'active') RETURNING id::text").fetchone()[0]
        before = _objects_0047()
        assert before["streamer_columns"] == [] and before["donation_columns"] == [] and before["check"] == 0
        command.upgrade(cfg, "0047")
        after = _objects_0047()
        assert after["payment"] == before["payment"] and after["triggers"] == before["triggers"]
        assert after["soundboard"] == before["soundboard"] and after["streamers"] == before["streamers"]
        assert after["streamer_columns"] == [(c,) for c in AI_STREAMER_COLUMNS_0047]
        assert after["donation_columns"] == [("ai_kind",), ("ai_prompt",), ("ai_seconds",)]
        assert after["check"] == 1 and after["index"] is True
        with _owner() as conn:
            assert conn.execute("SELECT hypersound_enabled, ai_sfx_enabled, ai_music_enabled, ai_sfx_min_amount_inr, "
                                "ai_music_min_amount_inr, ai_sfx_seconds, ai_music_seconds FROM public.streamers "
                                "WHERE id = %s", (sid,)).fetchone() == (True, True, True, None, None, 5, 10)
            conn.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, amount_inr, "
                         "payment_status, moderation_status, ai_kind, ai_prompt, ai_seconds) VALUES (%s, "
                         "'migtest47-ai', 'D', 60, 'INR', 60, 'pending', 'pending', 'sfx', 'rain', 5)", (sid,))
        with pytest.raises(Exception, match="downgrade of 0047 stopped"):
            command.downgrade(cfg, "0046")
        assert _version() == "0047"
        with _owner() as conn:
            conn.execute("DELETE FROM public.donations WHERE order_id = 'migtest47-ai'")
        command.downgrade(cfg, "0046")
        assert _version() == "0046" and _objects_0047() == before
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.donations WHERE order_id = 'migtest47-ai'")
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest47'")


# ── 0048: a revoked Didit account's declines still veto, its approvals are refused (audit run-5) ──
def test_0048_round_trip_swaps_only_the_revoked_account_branch_of_the_webhook(monkeypatch):
    """0048 re-creates kyc_receive_webhook from 0045's text; the downgrade restores 0045's blanket refusal."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    try:
        assert "0048: a revoked account never approves" in _body("kyc_receive_webhook")
        command.downgrade(cfg, "0047")
        assert _version() == "0047"
        hook = _body("kyc_receive_webhook")
        assert "0045: a revoked account's receipts are never recorded" in hook and "0048" not in hook
        command.upgrade(cfg, "0048")
        assert "0048: a revoked account never approves" in _body("kyc_receive_webhook")
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def _objects_0049() -> dict:
    with _owner() as conn:
        return {
            "functions": conn.execute("SELECT p.oid::regprocedure::text, coalesce(p.proacl, '{}')::text[] FROM pg_proc p "
                                      "WHERE p.pronamespace = 'public'::regnamespace AND (p.proname LIKE "
                                      "'streamer_%%order_prefix%%' OR p.proname = 'streamers_order_prefix_guard') "
                                      "ORDER BY 1").fetchall(),
            "trigger": conn.execute("SELECT count(*) FROM pg_trigger WHERE tgname = 'streamers_order_prefix_guard'"
                                    ).fetchone()[0],
            "index": conn.execute("SELECT to_regclass('public.streamers_order_prefix_lower_key') IS NOT NULL"
                                  ).fetchone()[0],
            "payment": conn.execute("SELECT p.proname, md5(p.prosrc) FROM pg_proc p WHERE p.proname = ANY(%s) "
                                    "ORDER BY 1", (list(PAYMENT_DEFINER_FUNCTIONS),)).fetchall(),
        }


def test_0049_round_trip_backfills_every_missing_order_prefix_and_keeps_the_rest(monkeypatch):
    """0049 (order prefixes): the backfill gives every creator without a prefix its assigned one (unique and
    prefix-free, in the admin format) and keeps every existing one, without moving updated_at; the functions are
    owner-only; no PAY-15 function changes; the downgrade drops the trigger, index and functions and keeps the
    prefixes (the payout system's keys)."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0048")
    try:
        with _owner() as conn:
            for slug, prefix in (("migtest49-a", None), ("migtest49-b", None), ("migtest49-c", "mt49keep_rp_"),
                                 ("migtest49-old", "migtest49")):  # a legacy prefix in its own shape
                conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, order_prefix) VALUES "
                             "(%s, 'M49', %s)", (slug, prefix))
            stamps = dict(conn.execute("SELECT streamer_slug, updated_at FROM public.streamers "
                                       "WHERE streamer_slug LIKE 'migtest49%%'").fetchall())
        before = _objects_0049()
        assert before["functions"] == [] and before["trigger"] == 0 and before["index"] is False
        command.upgrade(cfg, "0049")
        after = _objects_0049()
        assert after["payment"] == before["payment"] and after["trigger"] == 1 and after["index"] is True
        assert {name: {e.split("=", 1)[0] for e in acl} for name, acl in after["functions"]} == {
            name: {"hyperchat_owner"} for name in ("streamer_assign_order_prefixes()",
                                                   "streamer_new_order_prefix(text,uuid)",
                                                   "streamer_order_prefix_free(text,uuid)",
                                                   "streamers_order_prefix_guard()")}
        with _owner() as conn:
            got = dict(conn.execute("SELECT streamer_slug, order_prefix FROM public.streamers "
                                    "WHERE streamer_slug LIKE 'migtest49%%'").fetchall())
            # prefix-free: "migtest49a_rp_" and every one-digit variant ("migtest492_rp_" ...) start with the legacy
            # "migtest49", so the first free ones are the two-digit variants (the first 8 letters plus 10, 11)
            assert got == {"migtest49-a": "migtest410_rp_", "migtest49-b": "migtest411_rp_",
                           "migtest49-c": "mt49keep_rp_", "migtest49-old": "migtest49"}
            assert dict(conn.execute("SELECT streamer_slug, updated_at FROM public.streamers "
                                     "WHERE streamer_slug LIKE 'migtest49%%'").fetchall()) == stamps
            assert conn.execute("SELECT count(*) FROM public.streamers WHERE order_prefix IS NULL").fetchone()[0] == 0
        command.downgrade(cfg, "0048")
        gone = _objects_0049()
        assert gone["functions"] == [] and gone["trigger"] == 0 and gone["index"] is False
        with _owner() as conn:  # the prefixes stay
            assert conn.execute("SELECT order_prefix FROM public.streamers WHERE streamer_slug = 'migtest49-a'"
                                ).fetchone()[0] == "migtest410_rp_"
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug LIKE 'migtest49%%'")
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def test_0049_stops_before_any_change_when_two_prefixes_overlap(monkeypatch):
    """0049: two existing prefixes that one order id could both start with (here one starts the other) stop the
    upgrade before any change; once the owner resolves them it applies."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0048")
    try:
        with _owner() as conn:
            for slug, prefix in (("migtest49-ov1", "mt49ov"), ("migtest49-ov2", "mt49ov_rp_")):
                conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, order_prefix) VALUES "
                             "(%s, 'M49', %s)", (slug, prefix))
        with pytest.raises(Exception, match="1 pair"):
            command.upgrade(cfg, "0049")
        assert _version() == "0048" and _objects_0049()["trigger"] == 0
        with _owner() as conn:
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest49-ov2'")
        command.upgrade(cfg, "0049")
        assert _version() == "0049"
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug LIKE 'migtest49%%'")
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def _record_acl_0050() -> list:
    """The record function as the catalog has it (signature text and ACL), for an assertion message."""
    with _owner() as conn:
        return conn.execute("SELECT p.oid::regprocedure::text, p.proacl::text FROM pg_proc p "
                            "WHERE p.proname = 'exchange_rates_record'").fetchall()


def test_0050_round_trip_exchange_rates_their_grants_and_the_donation_snapshot(monkeypatch):
    """0050 (live exchange rates): the table is append-only for the runtime roles (hyperchat_app reads it and writes
    through exchange_rates_record, which refuses a move of 25 % or more; readonly reads); donations gain the snapshot
    columns and their CHECKs, existing rows untouched; no PAY-15 function changes; the downgrade drops it all."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0049")
    sig = "exchange_rates_record(date,numeric,numeric,numeric,numeric,numeric,numeric,numeric)"

    def state():
        with _owner() as conn:
            return {
                "table": conn.execute("SELECT to_regclass('public.exchange_rates') IS NOT NULL").fetchone()[0],
                "columns": [r[0] for r in conn.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND "
                    "table_name = 'donations' AND column_name LIKE 'exchange_rate%%' ORDER BY 1").fetchall()],
                "checks": [r[0] for r in conn.execute(
                    "SELECT conname FROM pg_constraint WHERE conrelid = 'public.donations'::regclass AND "
                    "conname LIKE 'donations_exchange_rate%%' ORDER BY 1").fetchall()],
                "payment": conn.execute("SELECT p.proname, md5(p.prosrc) FROM pg_proc p WHERE p.proname = ANY(%s) "
                                        "ORDER BY 1", (list(PAYMENT_DEFINER_FUNCTIONS),)).fetchall(),
            }
    try:
        with _owner() as conn:
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) VALUES "
                               "('migtest50', 'M50') RETURNING id").fetchone()[0]
            conn.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, "
                         "amount_inr, payment_status, moderation_status) VALUES (%s, 'migtest50-old', 'D', 10, "
                         "'USD', 890, 'pending', 'pending')", (sid,))
        before = state()
        assert before["table"] is False and before["columns"] == [] and before["checks"] == []
        command.upgrade(cfg, "0050")
        after = state()
        assert after["payment"] == before["payment"] and after["table"] is True
        assert after["columns"] == ["exchange_rate_id", "exchange_rate_inr"]
        assert after["checks"] == ["donations_exchange_rate_id_fkey", "donations_exchange_rate_reference",
                                   "donations_exchange_rate_snapshot"]  # the FK to the rate row and the two CHECKs
        privileges = {p for p in _api_role_privileges() if p[1] in ("exchange_rates", sig)}
        assert ("hyperchat_app", sig, "EXECUTE") in privileges, (privileges, _record_acl_0050())
        assert privileges == {("hyperchat_app", "exchange_rates", "SELECT"), ("hyperchat_app", sig, "EXECUTE"),
                              ("hyperchat_readonly", "exchange_rates", "SELECT")}
        with _owner() as conn:
            assert conn.execute("SELECT exchange_rate_inr, exchange_rate_id FROM public.donations WHERE order_id = "
                                "'migtest50-old'").fetchone() == (None, None)  # older rows: no snapshot
        with _as("hyperchat_app") as conn:  # the API / worker role writes only through the function
            args = ("2001-01-02", *map(Decimal, ("93", "102", "122", "25.3", "62", "65", "1.46")))  # numeric args
            rid = conn.execute("SELECT public.exchange_rates_record(%s, %s, %s, %s, %s, %s, %s, %s)", args).fetchone()[0]
            with pytest.raises(psycopg.errors.CheckViolation, match="20 hours"):
                conn.execute("SELECT public.exchange_rates_record(%s, %s, %s, %s, %s, %s, %s, %s)", args)
        with _owner() as conn:  # as if fetched a day ago
            conn.execute("UPDATE public.exchange_rates SET fetched_at = now() - interval '1 day' WHERE id = %s", (rid,))
        with _as("hyperchat_app") as conn:
            with pytest.raises(psycopg.errors.CheckViolation, match="25"):
                conn.execute("SELECT public.exchange_rates_record(%s, %s, %s, %s, %s, %s, %s, %s)",
                             ("2001-01-03", Decimal("93") * Decimal("1.3"), *args[2:]))
        with _owner() as conn:
            conn.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, amount_inr, "
                         "exchange_rate_inr, exchange_rate_id, payment_status, moderation_status) VALUES (%s, "
                         "'migtest50-new', 'D', 10, 'USD', 930, 93, %s, 'pending', 'pending')", (sid, rid))
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():  # amount_inr != round(10 x 93, 2)
                conn.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, "
                             "amount_inr, exchange_rate_inr, payment_status, moderation_status) VALUES (%s, "
                             "'migtest50-bad', 'D', 10, 'USD', 931, 93, 'pending', 'pending')", (sid,))
        command.downgrade(cfg, "0049")
        gone = state()
        assert gone["table"] is False and gone["columns"] == [] and gone["checks"] == []
        with _owner() as conn:  # amount_inr stays
            assert conn.execute("SELECT amount_inr FROM public.donations WHERE order_id = 'migtest50-new'"
                                ).fetchone()[0] == 930
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.donations WHERE order_id LIKE 'migtest50%%'")  # unpaid: no credit
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest50'")
        command.upgrade(cfg, "head")
        with _owner() as conn:
            conn.execute("DELETE FROM public.exchange_rates WHERE rate_date < '2002-01-01'")


# ── 0051: email verification (confirmed applications, verified accounts) ──
def test_0051_round_trip_backfills_confirmed_applications_and_refuses_a_downgrade_that_would_leak_one(monkeypatch):
    """0051 confirms every application that existed (as of its created_at), defaults later direct inserts to
    confirmed, refuses any review of an unconfirmed one, and adds the two token tables; the downgrade refuses while an
    unconfirmed application exists (it would reach the admin queue), then drops everything 0051 added."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0050")
    try:
        with _owner() as conn:
            conn.execute("INSERT INTO public.user_signups (name, email, mobile_number, created_at) VALUES "
                         "('M51', 'migtest51-old@authtest.invalid', '12345678', now() - interval '3 days')")
        command.upgrade(cfg, "0051")
        runtime = {(r, t, p) for r in ("hyperchat_app", "hyperchat_worker")
                   for t in ("user_email_tokens", "signup_confirm_tokens") for p in ("SELECT", "INSERT", "UPDATE", "DELETE")}
        assert {p for p in _api_role_privileges() if p[1] in ("user_email_tokens", "signup_confirm_tokens")} == runtime | {
            ("hyperchat_auth", "user_email_tokens", "SELECT"), ("hyperchat_auth", "user_email_tokens", "INSERT"),
            ("hyperchat_auth", "user_email_tokens", "UPDATE"), ("hyperchat_readonly", "user_email_tokens", "SELECT"),
            ("hyperchat_readonly", "signup_confirm_tokens", "SELECT")}  # the runtime roles' writes are guarded (0051)
        assert not any("auth_guard_user_email_tokens" in name for _, name, _ in _api_role_privileges())
        with _owner() as conn:
            assert conn.execute("SELECT email_confirmed_at = created_at FROM public.user_signups "
                                "WHERE email = 'migtest51-old@authtest.invalid'").fetchone()[0] is True
            conn.execute("INSERT INTO public.user_signups (name, email, mobile_number) VALUES "
                         "('M51', 'migtest51-direct@authtest.invalid', '12345678')")
            assert conn.execute("SELECT email_confirmed_at IS NOT NULL FROM public.user_signups "
                                "WHERE email = 'migtest51-direct@authtest.invalid'").fetchone()[0] is True
        # Security audit run-6: a runtime-role insert is unconfirmed whatever it sends (an older release's form omits
        # the column; nothing it sends can pre-confirm), while the owner keeps the confirmed default above.
        with _as("hyperchat_app") as conn:
            conn.execute("INSERT INTO public.user_signups (name, email, mobile_number) VALUES "
                         "('M51', 'migtest51-oldform@authtest.invalid', '12345678')")
            conn.execute("INSERT INTO public.user_signups (name, email, mobile_number, email_confirmed_at) VALUES "
                         "('M51', 'migtest51-preconfirmed@authtest.invalid', '12345678', now())")
        with _owner() as conn:
            assert conn.execute("SELECT count(*) FROM public.user_signups WHERE email IN ("
                                "'migtest51-oldform@authtest.invalid', 'migtest51-preconfirmed@authtest.invalid') "
                                "AND email_confirmed_at IS NULL").fetchone()[0] == 2
            conn.execute("DELETE FROM public.user_signups WHERE email IN ('migtest51-oldform@authtest.invalid', "
                         "'migtest51-preconfirmed@authtest.invalid')")
        with _owner() as conn:
            conn.execute("INSERT INTO public.user_signups (name, email, mobile_number, email_confirmed_at) VALUES "
                         "('M51', 'migtest51-form@authtest.invalid', '12345678', NULL)")
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute("UPDATE public.user_signups SET review_status = 'rejected', rejection_reason = 'x' "
                             "WHERE email = 'migtest51-form@authtest.invalid'")
            assert {r[0] for r in conn.execute("SELECT to_regclass(t)::text FROM unnest(ARRAY["
                    "'public.user_email_tokens', 'public.signup_confirm_tokens']) t").fetchall()} == {
                "user_email_tokens", "signup_confirm_tokens"}
        with pytest.raises(Exception, match="0051 downgrade refused"):
            command.downgrade(cfg, "0050")
        assert _version() == "0051"
        with _owner() as conn:
            conn.execute("DELETE FROM public.user_signups WHERE email = 'migtest51-form@authtest.invalid'")
        command.downgrade(cfg, "0050")
        with _owner() as conn:
            assert conn.execute("SELECT to_regclass('public.user_email_tokens'), to_regclass("
                                "'public.signup_confirm_tokens')").fetchone() == (None, None)
            assert conn.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' AND "
                                "column_name IN ('email_confirmed_at', 'email_verified_via')").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM pg_proc WHERE proname IN ('user_signups_runtime_unconfirmed', "
                                "'auth_guard_user_email_tokens')").fetchone()[0] == 0
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.user_signups WHERE email LIKE 'migtest51-%'")
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0052: payment authenticity P2 (inert): register tests 13-15, 31-34, 37 (secret part), 46/47 (CHECK parts) ──
RUNTIME_52 = ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
              "hyperchat_readonly")
TABLE_PRIVS_52 = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
SECRET_52, NEXT_52, OTHER_52 = "migtest52_current_0123456789", "migtest52_next_9876543210", "migtest52_wrong_000000000"
SIGNER_52, PARSE_52 = "public.razorpay_webhook_signer(bytea, text)", "public.razorpay_integrity_parse(bytea)"
HMAC_52, AUDIT_52 = "public.kyc_hmac_sha256(bytea, bytea)", "public.payment_webhook_secrets_audit()"
SIGN_52 = "SELECT public.razorpay_webhook_signer(%s, %s)"
BODY_52 = b'{"event":"payment.captured","payload":{"payment":{"entity":{"id":"pay_MIG52"}}}}'


def _head52(monkeypatch) -> None:
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)  # env.py reads it
    command.upgrade(_cfg(), "head")


def _sig52(secret: str, body: bytes = BODY_52) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()  # razorpay.signature_matches' HMAC


def _clear_0052() -> None:
    """Scratch-database cleanup: the secrets (their deletion is audited), then the append-only audit itself (the
    owner lifts its guard for this one transaction; nothing else writes it before 0053)."""
    with _owner() as conn, conn.transaction():
        conn.execute("SELECT set_config('hyperchat.operator', 'migtest52', true)")
        conn.execute("DELETE FROM public.payment_webhook_secrets")
        conn.execute("ALTER TABLE public.payment_security_events DISABLE TRIGGER payment_security_events_guard")
        conn.execute("DELETE FROM public.payment_security_events")
        conn.execute("ALTER TABLE public.payment_security_events ENABLE TRIGGER payment_security_events_guard")


def _provision52(slot: str = "current", secret: str = SECRET_52) -> None:
    with _owner() as conn:
        conn.execute("INSERT INTO public.payment_webhook_secrets (account, slot, secret, environment, created_by) "
                     "VALUES ('primary', %s, %s, 'test', 'migtest52')", (slot, secret))


def _signer52(signature, body: bytes | None = BODY_52):
    with _as("hyperchat_app") as conn:  # the only runtime role that may call it
        return conn.execute(SIGN_52, (body, signature)).fetchone()[0]


def test_0052_objects_are_owned_by_the_owner_and_their_acls_are_exact(monkeypatch):
    """Test 31 (and N7): every new object is the owner's; the secrets reach no runtime role, readonly included,
    despite 0007's default privileges; the audit is readonly SELECT only; the signer and parser are app EXECUTE only;
    kyc_hmac_sha256 and the audit trigger function are owner only. No runtime role may create in public."""
    _head52(monkeypatch)
    with _owner() as conn:
        owners = conn.execute("SELECT relname::text, pg_get_userbyid(relowner)::text FROM pg_class WHERE relname IN "
                              "('payment_webhook_secrets', 'payment_security_events')").fetchall()
        assert dict(owners) == dict.fromkeys(("payment_webhook_secrets", "payment_security_events"), "hyperchat_owner")
        fns = {r[0]: r[1:] for r in conn.execute(
            "SELECT p.oid::regprocedure::text, pg_get_userbyid(p.proowner)::text, p.prosecdef, p.provolatile::text, "
            "p.proconfig FROM pg_proc p WHERE p.oid = ANY (%s::regprocedure[])",
            ([SIGNER_52, PARSE_52, AUDIT_52, HMAC_52],)).fetchall()}
        temp_last = ["search_path=pg_catalog, pg_temp"]
        assert fns == {"razorpay_webhook_signer(bytea,text)": ("hyperchat_owner", True, "s", temp_last),
                       "razorpay_integrity_parse(bytea)": ("hyperchat_owner", False, "i", temp_last),
                       "payment_webhook_secrets_audit()": ("hyperchat_owner", False, "v", temp_last),
                       "kyc_hmac_sha256(bytea,bytea)": ("hyperchat_owner", False, "i", ["search_path=pg_catalog"])}
        for role in (*RUNTIME_52, "public"):
            for priv in TABLE_PRIVS_52:
                assert conn.execute("SELECT has_table_privilege(%s, 'public.payment_webhook_secrets', %s)",
                                    (role, priv)).fetchone()[0] is False, (role, priv)
                assert conn.execute("SELECT has_table_privilege(%s, 'public.payment_security_events', %s)",
                                    (role, priv)).fetchone()[0] is (role == "hyperchat_readonly" and priv == "SELECT")
            for fn in (SIGNER_52, PARSE_52, HMAC_52, AUDIT_52):
                assert conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, fn)).fetchone()[0] is (
                    role == "hyperchat_app" and fn in (SIGNER_52, PARSE_52)), (role, fn)
            assert conn.execute("SELECT has_sequence_privilege(%s, 'public.payment_security_events_id_seq', "
                                "'USAGE, SELECT, UPDATE')", (role,)).fetchone()[0] is False, role
            assert conn.execute("SELECT has_schema_privilege(%s, 'public', 'CREATE')", (role,)).fetchone()[0] is False
    for role in RUNTIME_52:  # real attempts, not only the catalog's answer
        with _as(role) as conn:
            # readonly runs read-only by default (roles.sql): lift that for this session so the INSERT below reaches
            # the ACL (InsufficientPrivilege), never stopping earlier at ReadOnlySqlTransaction
            conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT 1 FROM public.payment_webhook_secrets")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("INSERT INTO public.payment_webhook_secrets (account, slot, secret, environment, "
                             "created_by) VALUES ('primary', 'next', %s, 'test', 'x')", (OTHER_52,))
    with _as("hyperchat_readonly") as conn:
        conn.execute("SELECT count(*) FROM public.payment_security_events")  # the verifier's and reports' read


def test_0052_kyc_hmac_sha256_matches_rfc_4231_and_python_hmac(monkeypatch):
    """Test 33: RFC 4231 cases 1-4, 6 and 7 (keys over 64 bytes included), then random keys and bodies against
    Python's hmac (the signer's comparison input)."""
    cases = [(b"\x0b" * 20, b"Hi There", "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7"),
             (b"Jefe", b"what do ya want for nothing?",
              "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843"),
             (b"\xaa" * 20, b"\xdd" * 50, "773ea91e36800e46854db8ebd09181a72959098b3ef8c122d9635514ced565fe"),
             (bytes(range(1, 26)), b"\xcd" * 50, "82558a389a443c0ea4cc819899f2083a85f0faa3e578f8077a2e3ff46729665b"),
             (b"\xaa" * 131, b"Test Using Larger Than Block-Size Key - Hash Key First",
              "60e431591ee0b67f0d8a26aacbf5b77f8e0bc6213728c5140546040f0ee37f54"),
             (b"\xaa" * 131, b"This is a test using a larger than block-size key and a larger than block-size data. "
              b"The key needs to be hashed before being used by the HMAC algorithm.",
              "9b09ffa71b942fcb27635fbcd5b0e944bfdc63644f0713938a7f51535c3a35e2")]
    rng = random.Random(52)
    for _ in range(300):
        key, body = rng.randbytes(rng.randint(16, 200)), rng.randbytes(rng.randint(0, 4096))
        cases.append((key, body, hmac.new(key, body, hashlib.sha256).hexdigest()))
    assert all(hmac.new(k, m, hashlib.sha256).hexdigest() == want for k, m, want in cases)  # the constants
    _head52(monkeypatch)
    with _owner() as conn:
        got = [conn.execute("SELECT encode(public.kyc_hmac_sha256(%s, %s), 'hex')", (k, m)).fetchone()[0]
               for k, m, _ in cases]
    assert got == [want for _, _, want in cases]


def test_0052_signer_verifies_the_exact_bytes_with_each_active_slot_and_fails_closed(monkeypatch):
    """Tests 13-15 and 34: no secret -> NULL (the caller answers 503); a wrong secret, or any signature that
    razorpay.signature_matches refuses (padded, 63 / 65 characters, non-hex, empty, NULL), -> no account; upper-case
    hex is accepted as in Python. current and next both verify; a retired slot verifies nothing. One changed body
    byte fails."""
    _head52(monkeypatch)
    _clear_0052()
    try:
        assert _signer52(_sig52(SECRET_52)) is None  # nothing configured
        _provision52()
        good = _sig52(SECRET_52)
        assert _signer52(good) == ["primary"] and _signer52(good.upper()) == ["primary"]
        for bad in (" " + good, good + " ", good + "\n", good[:63], good + "0", "g" * 64, "", None, _sig52(OTHER_52)):
            assert _signer52(bad) == [], repr(bad)
        assert _signer52(good, BODY_52[:-1] + b" ") == [] and _signer52(good, None) == []
        _provision52("next", NEXT_52)
        assert _signer52(_sig52(NEXT_52)) == ["primary"] and _signer52(good) == ["primary"]
        with _owner() as conn:
            conn.execute("UPDATE public.payment_webhook_secrets SET retired_at = now() WHERE slot = 'current'")
        assert _signer52(good) == [] and _signer52(_sig52(NEXT_52)) == ["primary"]
        with _owner() as conn:
            conn.execute("UPDATE public.payment_webhook_secrets SET retired_at = now() WHERE slot = 'next'")
        assert _signer52(_sig52(NEXT_52)) is None  # every slot retired: not configured
    finally:
        _clear_0052()


def test_0052_signer_computes_every_slot_whatever_matches(monkeypatch):
    """Test 34 (work): kyc_hmac_sha256 runs once per active secret for a matching, a non-matching and a malformed
    signature alike (counted in the transaction with track_functions = pl, which needs a superuser session)."""
    _head52(monkeypatch)
    _clear_0052()
    try:
        _provision52()
        _provision52("next", NEXT_52)
        try:
            conn = _as(os.environ.get("PGUSER", "postgres"))
        except psycopg.OperationalError:
            pytest.skip("no superuser session on this server")
        with conn, conn.transaction():
            conn.execute("SET LOCAL track_functions = 'pl'")
            for signature in (_sig52(SECRET_52), _sig52(NEXT_52), _sig52(OTHER_52), "not-hex", None):
                before = conn.execute("SELECT coalesce(pg_stat_get_xact_function_calls(%s::regprocedure), 0)",
                                      (HMAC_52,)).fetchone()[0]
                conn.execute(SIGN_52, (BODY_52, signature))
                after = conn.execute("SELECT pg_stat_get_xact_function_calls(%s::regprocedure)",
                                     (HMAC_52,)).fetchone()[0]
                assert after - before == 2, signature
    finally:
        _clear_0052()


def test_0052_signer_ignores_a_callers_temporary_objects(monkeypatch):
    """Test 32: pg_temp is last in the definer's search_path and every object is schema-qualified, so a runtime
    role's temporary payment_webhook_secrets (if it may create one at all) is never read."""
    _head52(monkeypatch)
    _clear_0052()
    try:
        _provision52()
        with _as("hyperchat_app") as conn:
            try:
                conn.execute("CREATE TEMP TABLE payment_webhook_secrets (account text, slot text, secret text, "
                             "retired_at timestamptz)")
            except psycopg.errors.InsufficientPrivilege:
                return  # no TEMP privilege on this database: nothing to shadow with
            conn.execute("INSERT INTO pg_temp.payment_webhook_secrets VALUES ('primary', 'current', %s, NULL)",
                         (OTHER_52,))
            assert conn.execute(SIGN_52, (BODY_52, _sig52(OTHER_52))).fetchone()[0] == []
            assert conn.execute(SIGN_52, (BODY_52, _sig52(SECRET_52))).fetchone()[0] == ["primary"]
    finally:
        _clear_0052()


def test_0052_every_secret_change_is_audited_without_its_value_and_never_made_in_place(monkeypatch):
    """SEC-01 audit (register test 37, the audit part): provisioning, retirement and deletion each write one
    payment_security_events row with an 8-hex fingerprint and never the value; changing a secret, its account or
    its environment in place is refused; the audit is append-only even for the owner."""
    _head52(monkeypatch)
    _clear_0052()
    try:
        _provision52()
        with _owner() as conn:
            for change in ("secret = 'migtest52_replaced_00000000'", "environment = 'live'", "created_by = 'x'",
                           "slot = 'next'"):  # slot current -> next is not a promotion
                with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
                    conn.execute(f"UPDATE public.payment_webhook_secrets SET {change}")
            conn.execute("SELECT set_config('hyperchat.operator', 'migtest52-op', false)")
            conn.execute("UPDATE public.payment_webhook_secrets SET retired_at = now()")
            conn.execute("DELETE FROM public.payment_webhook_secrets")
            rows = conn.execute("SELECT kind, account, slot, secret_sha256_prefix, operator, detail->>'action' "
                                "FROM public.payment_security_events ORDER BY id").fetchall()
            prefix = hashlib.sha256(SECRET_52.encode()).hexdigest()[:8]
            assert rows == [("secret_provisioned", "primary", "current", prefix, "migtest52", "provisioned"),
                            ("secret_retired", "primary", "current", prefix, "migtest52-op", "retired"),
                            ("secret_retired", "primary", "current", prefix, "migtest52-op", "deleted")]
            assert conn.execute("SELECT count(*) FROM public.payment_security_events e "
                                "WHERE strpos(to_jsonb(e)::text, %s) > 0", (SECRET_52,)).fetchone()[0] == 0
            for sql in ("UPDATE public.payment_security_events SET operator = 'x'",
                        "DELETE FROM public.payment_security_events", "TRUNCATE public.payment_security_events"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"), conn.transaction():
                    conn.execute(sql)
    finally:
        _clear_0052()


def test_0052_provisioning_cli_sets_promotes_and_retires_without_ever_printing_the_secret(monkeypatch, tmp_path,
                                                                                         capsys):
    """The owner's tool (design rev2 §6): the secret only from a no-echo prompt or a 0600 file, the database named
    on the command line must be current_database(), an active slot is never overwritten, promotion moves next to
    current; the output and every refusal carry the account, slot and fingerprint only."""
    _head52(monkeypatch)
    _clear_0052()
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    with _owner() as conn:
        name = conn.execute("SELECT current_database()").fetchone()[0]
    cli = razorpay_webhook_secret.main
    base = ["--database", name, "--account", "primary", "--operator", "migtest52-cli"]
    try:
        current, nxt = tmp_path / "current", tmp_path / "next"
        current.write_text(SECRET_52 + "\n")
        nxt.write_text(NEXT_52)
        for f in (current, nxt):
            f.chmod(0o600)
        assert cli(["set", "--database", "hyperchat_wrong", "--account", "primary", "--operator", "m", "--slot",
                    "current", "--environment", "test", "--secret-file", str(current)]) == 2
        assert cli(["set", *base, "--slot", "current", "--environment", "test", "--secret-file", str(current)]) == 0
        assert cli(["set", *base, "--slot", "current", "--environment", "test", "--secret-file", str(nxt)]) == 2
        monkeypatch.setattr(razorpay_webhook_secret.getpass, "getpass", lambda prompt: "short")
        assert cli(["set", *base, "--slot", "next", "--environment", "test"]) == 2  # 16-512 characters
        monkeypatch.setattr(razorpay_webhook_secret.getpass, "getpass", lambda prompt: NEXT_52)
        assert cli(["promote", *base]) == 2  # no next yet
        assert cli(["set", *base, "--slot", "next", "--environment", "test"]) == 0
        assert _signer52(_sig52(NEXT_52)) == ["primary"] and _signer52(_sig52(SECRET_52)) == ["primary"]
        assert cli(["promote", *base]) == 0
        assert _signer52(_sig52(SECRET_52)) == [] and _signer52(_sig52(NEXT_52)) == ["primary"]
        assert cli(["retire", *base, "--slot", "current"]) == 0 and cli(["retire", *base, "--slot", "current"]) == 2
        assert _signer52(_sig52(NEXT_52)) is None
        if os.name == "posix":
            current.chmod(0o644)
            assert cli(["set", *base, "--slot", "next", "--environment", "test", "--secret-file", str(current)]) == 2
        out = capsys.readouterr()
        assert SECRET_52 not in out.out + out.err and NEXT_52 not in out.out + out.err
        assert hashlib.sha256(SECRET_52.encode()).hexdigest()[:8] in out.out
        with _owner() as conn:
            kinds = [r[0] for r in conn.execute("SELECT kind || ':' || (detail->>'action') "
                                                "FROM public.payment_security_events ORDER BY id")]
        assert kinds == ["secret_provisioned:provisioned", "secret_provisioned:provisioned", "secret_retired:deleted",
                         "secret_promoted:promoted", "secret_retired:retired"]
    finally:
        _clear_0052()


def test_0052_status_and_upload_token_checks_refuse_bad_values_for_every_role(monkeypatch):
    """Tests 46 and 47 (the CHECK parts; the freeze guard is 0053's): a malformed status_token_hash (not 64
    lower-case hex) and any upload_token_hash are refused on INSERT and UPDATE, by the runtime roles and the owner
    alike; NULL and a well-formed hash still pass, so checkout's insert is unchanged."""
    _head52(monkeypatch)
    good = hashlib.sha256(b"migtest52").hexdigest()
    try:
        with _owner() as conn:
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) VALUES ('migtest52', "
                               "'M52') RETURNING id").fetchone()[0]
            ins = ("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, amount_inr, "
                   "status_token_hash, upload_token_hash) VALUES (%s, %s, 'D', 5, 'INR', 5, %s, %s)")
            for order, status, upload in (("migtest52-a", "x", None), ("migtest52-b", good.upper(), None),
                                          ("migtest52-c", good + "0", None), ("migtest52-d", None, good)):
                with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                    conn.execute(ins, (sid, order, status, upload))
            conn.execute(ins, (sid, "migtest52-ok", good, None))
            conn.execute(ins, (sid, "migtest52-null", None, None))
        for role in ("hyperchat_app", "hyperchat_worker"):
            with _as(role) as conn:
                for change in ("status_token_hash = 'authtest-h'", "status_token_hash = upper(status_token_hash)",
                               f"upload_token_hash = '{good}'"):
                    # at head 0053's freeze guard (BEFORE ROW) refuses a status-hash change before the CHECK runs
                    with pytest.raises((psycopg.errors.CheckViolation, psycopg.errors.InsufficientPrivilege)):
                        conn.execute(f"UPDATE public.donations SET {change} WHERE order_id = 'migtest52-ok'")
                with pytest.raises(psycopg.errors.InsufficientPrivilege, match="fixed at checkout"):  # 0053 freeze
                    conn.execute("UPDATE public.donations SET status_token_hash = %s WHERE order_id = "
                                 "'migtest52-null'", (good,))
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.donations WHERE order_id LIKE 'migtest52%%'")
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest52'")


def test_0052_exchange_rates_record_refuses_nan_and_infinity(monkeypatch):
    """Run-6 follow-up: NaN, +Infinity and -Infinity are refused with check_violation before anything else is read
    (NaN sorts above every number, so '<= 0' alone let it through on an empty table)."""
    _head52(monkeypatch)
    sql = "SELECT public.exchange_rates_record(%s, %s, %s, %s, %s, %s, %s, %s)"
    rates = list(map(Decimal, ("93", "102", "122", "25.3", "62", "65", "1.46")))
    with _as(_rates_writer65()) as conn:  # 0065 (F-1): the writer is hyperchat_rates from then on
        for bad in ("NaN", "Infinity", "-Infinity"):
            for i in (0, 6):
                args = rates.copy()
                args[i] = Decimal(bad)
                with pytest.raises(psycopg.errors.CheckViolation, match="non-finite"):
                    conn.execute(sql, ("2001-02-01", *args))
    with _owner() as conn:
        assert conn.execute("SELECT count(*) FROM public.exchange_rates WHERE rate_date = '2001-02-01'"
                            ).fetchone()[0] == 0


def test_0052_only_owner_and_migrator_sessions_insert_a_confirmed_application(monkeypatch):
    """0051's trigger as an allow-list: app, worker and any other login (a superuser included) store an unconfirmed
    application whatever they send; the migrator acting as the owner keeps the confirmed default. The other runtime
    roles cannot insert applications at all."""
    _head52(monkeypatch)
    insert = ("INSERT INTO public.user_signups (name, email, mobile_number, email_confirmed_at) "
              "VALUES ('M52', %s, '12345678', now())")
    try:
        for role in ("hyperchat_app", "hyperchat_worker"):
            with _as(role) as conn:
                conn.execute(insert, (f"migtest52-{role}@authtest.invalid",))
        with _owner() as conn:
            conn.execute(insert, ("migtest52-owner@authtest.invalid",))
            for role in ("hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup", "hyperchat_readonly"):
                assert conn.execute("SELECT has_table_privilege(%s, 'public.user_signups', 'INSERT')",
                                    (role,)).fetchone()[0] is False, role
        superuser = None
        try:
            superuser = _as(os.environ.get("PGUSER", "postgres"))
        except psycopg.OperationalError:
            pass
        if superuser is not None:
            with superuser as conn:
                conn.execute(insert, ("migtest52-superuser@authtest.invalid",))
        with _owner() as conn:
            got = dict(conn.execute("SELECT email::text, email_confirmed_at IS NOT NULL FROM public.user_signups "
                                    "WHERE email::text LIKE 'migtest52-%%'").fetchall())
        want = {"migtest52-hyperchat_app@authtest.invalid": False, "migtest52-hyperchat_worker@authtest.invalid": False,
                "migtest52-owner@authtest.invalid": True}
        if superuser is not None:
            want["migtest52-superuser@authtest.invalid"] = False  # 0051's deny-list let this one through
        assert got == want
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.user_signups WHERE email::text LIKE 'migtest52-%%'")


def _state_0052():
    with _owner() as conn:
        return conn.execute("""
            SELECT (SELECT count(*) FROM pg_class WHERE relname IN ('payment_webhook_secrets',
                                                                   'payment_security_events')),
                   (SELECT count(*) FROM pg_proc WHERE proname IN ('razorpay_webhook_signer',
                        'razorpay_integrity_parse', 'payment_webhook_secrets_audit')),
                   (SELECT count(*) FROM pg_constraint WHERE conname IN ('donations_status_token_hash_format',
                        'donations_upload_token_hash_unused')),
                   (SELECT count(*) FROM information_schema.columns WHERE table_name = 'payment_webhook_events'
                        AND column_name IN ('body_sha256', 'signed_account')),
                   (SELECT strpos(prosrc, 'Infinity') > 0 FROM pg_proc WHERE proname = 'exchange_rates_record'),
                   (SELECT strpos(prosrc, 'NOT IN (''hyperchat_owner'', ''hyperchat_migrator'')') > 0
                    FROM pg_proc WHERE proname = 'user_signups_runtime_unconfirmed')
        """).fetchone()


def test_0052_round_trip_refuses_bad_rows_up_and_lost_secrets_down(monkeypatch):
    """The upgrade stops (changing nothing) while a donation breaks a SEC-07 CHECK; the downgrade stops while a secret
    or a security event exists; otherwise it restores 0050's exchange_rates_record and 0051's trigger body and drops
    everything 0052 added."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    _clear_0052()
    try:
        assert _state_0052() == (2, 3, 2, 2, True, True)
        _provision52()
        with pytest.raises(Exception, match="downgrade of 0052 stopped"):
            command.downgrade(cfg, "0051")
        assert _version() == "0052" and _state_0052() == (2, 3, 2, 2, True, True)
        _clear_0052()
        command.downgrade(cfg, "0051")
        assert _state_0052() == (0, 0, 0, 0, False, False)
        with _owner() as conn:
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) VALUES ('migtest52', "
                               "'M52') RETURNING id").fetchone()[0]
            conn.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, "
                         "amount_inr, status_token_hash) VALUES (%s, 'migtest52-old', 'D', 5, 'INR', 5, 'legacy')",
                         (sid,))
        with pytest.raises(Exception, match="0052 stopped: 1 donation"):
            command.upgrade(cfg, "0052")
        assert _version() == "0051" and _state_0052() == (0, 0, 0, 0, False, False)
        with _owner() as conn:  # SEC-08: a well-formed hash, but an amount below one paisa
            conn.execute("UPDATE public.donations SET status_token_hash = NULL, amount = 0.001 "
                         "WHERE order_id = 'migtest52-old'")
        with pytest.raises(Exception, match="0052 stopped: 1 donation.s. with an amount that is not positive"):
            command.upgrade(cfg, "0052")
        assert _version() == "0051" and _state_0052() == (0, 0, 0, 0, False, False)
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.donations WHERE order_id LIKE 'migtest52%%'")
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest52'")
        command.upgrade(cfg, "head")
    assert _version() == HEAD and _state_0052() == (2, 3, 2, 2, True, True)


def test_0052_payout_accounts_are_closed_to_the_runtime_roles_and_open_to_the_owner(monkeypatch):
    """Register test 48 (SEC-08 item 1): app and worker hold no privilege on payout_accounts (catalog and real
    attempts: no read, no insert, no update, no delete, so no DELETE + INSERT replacement of bank details); readonly
    keeps its SELECT; the owner (the cutover ETL's role, test_legacy_cutover_etl_db loads a row) still writes it."""
    _head52(monkeypatch)
    row = {"account_holder_name": "Mig Holder", "bank_name": "Mig Bank", "ifsc_code": "MIGT0000052",
           "account_number_encrypted": "enc:migtest52", "account_number_last4": "0052", "account_type": "savings"}
    try:
        with _owner() as conn:
            for role in ("hyperchat_app", "hyperchat_worker"):
                for priv in TABLE_PRIVS_52:
                    assert conn.execute("SELECT has_table_privilege(%s, 'public.payout_accounts', %s)",
                                        (role, priv)).fetchone()[0] is False, (role, priv)
            assert conn.execute("SELECT has_table_privilege('hyperchat_readonly', 'public.payout_accounts', "
                                "'SELECT')").fetchone()[0] is True
            uid = conn.execute("INSERT INTO public.users (email) VALUES ('migtest52-payout@x.invalid') "
                               "RETURNING id").fetchone()[0]
            cols = ", ".join(row)
            conn.execute(f"INSERT INTO public.payout_accounts (user_id, {cols}) VALUES (%s, "
                         f"{', '.join(['%s'] * len(row))})", (uid, *row.values()))  # the owner / ETL path
        for role in ("hyperchat_app", "hyperchat_worker"):
            with _as(role) as conn:
                for sql, args in (("SELECT 1 FROM public.payout_accounts", ()),
                                  ("UPDATE public.payout_accounts SET upi_id = 'x@y' WHERE user_id = %s", (uid,)),
                                  ("DELETE FROM public.payout_accounts WHERE user_id = %s", (uid,)),
                                  (f"INSERT INTO public.payout_accounts (user_id, {cols}) VALUES (%s, "
                                   f"{', '.join(['%s'] * len(row))})", (uid, *row.values()))):
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        conn.execute(sql, args)
        with _as("hyperchat_readonly") as conn:
            assert conn.execute("SELECT count(*) FROM public.payout_accounts WHERE user_id = %s",
                                (uid,)).fetchone()[0] == 1
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.users WHERE email::text = 'migtest52-payout@x.invalid'")  # cascades


def test_0052_donation_amounts_must_be_positive_whole_subunits(monkeypatch):
    """Register test 49 (SEC-08 item 2): zero, negative and sub-paise amounts are refused for amount and amount_inr,
    on INSERT and UPDATE, for every role (0032's reversal divides by (amount * 100)::bigint); a normal amount with
    up to 2 decimals still inserts, as checkout writes it (rules.checked_amount)."""
    _head52(monkeypatch)
    ins = ("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, amount_inr) "
           "VALUES (%s, %s, 'D', %s, 'INR', %s)")
    try:
        with _owner() as conn:
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) VALUES ('migtest52a', "
                               "'M52') RETURNING id").fetchone()[0]
            for i, (amount, inr) in enumerate(((0, 5), (-1, 5), (Decimal("0.001"), 5), (Decimal("1.005"), 5),
                                               (5, 0), (5, -1), (5, Decimal("0.004")))):  # 0.004 -> 0.00 (12,2)
                with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                    conn.execute(ins, (sid, f"migtest52a-bad{i}", amount, inr))
            conn.execute(ins, (sid, "migtest52a-ok", Decimal("0.01"), Decimal("0.01")))
            conn.execute(ins, (sid, "migtest52a-ok2", Decimal("1234.50"), Decimal("1234.5")))
            # the owner's UPDATE meets the CHECK (a runtime role's is refused earlier by 0032's amount freeze)
            for change in ("amount = 0", "amount = 0.001", "amount_inr = 0", "amount_inr = -5"):
                with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                    conn.execute(f"UPDATE public.donations SET {change} WHERE order_id = 'migtest52a-ok'")
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.donations WHERE order_id LIKE 'migtest52a%%'")
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest52a'")


def _money_52(sid) -> tuple:
    """This test creator's credits, credit audit and donor totals, plus the accounting row counts."""
    with _owner() as conn:
        return conn.execute("""
            SELECT (SELECT array_agg(credited_inr::text ORDER BY order_id) FROM public.donations
                    WHERE streamer_id = %(s)s),
                   (SELECT count(*) || ':' || coalesce(sum(delta_inr), 0) FROM public.donation_credit_events
                    WHERE streamer_id = %(s)s),
                   (SELECT array_agg(total_amount::text || '/' || donation_count ORDER BY donator_name_lower)
                    FROM public.streamer_donator_totals WHERE streamer_id = %(s)s),
                   (SELECT count(*) FROM public.donation_reversals),
                   (SELECT count(*) FROM public.donation_accounting_evaluations),
                   (SELECT count(*) FROM public.payment_accounting_events)
        """, {"s": sid}).fetchone()


def test_0052_clears_every_legacy_upload_token_hash_without_touching_any_money(monkeypatch):
    """Owner 2026-11-30 (retire upload_token_hash): at 0051, paid-and-credited, paid-but-rejected, pending and failed
    donations carry a legacy upload_token_hash (DEV holds 13,532 such rows). The upgrade clears every one, as the
    migrator acting as the owner, through every donations trigger (history guard, credit writer and its freeze),
    and the credits, credit audit, donor totals and accounting rows are identical before and after."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    _clear_0052()
    command.downgrade(cfg, "0051")
    legacy = hashlib.sha256(b"legacy-upload").hexdigest()
    try:
        with _owner() as conn:
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) VALUES ('migtest52u', "
                               "'M52U') RETURNING id").fetchone()[0]
            for order, donor in (("migtest52u-paid", "Paid"), ("migtest52u-rej", "Rejected"),
                                 ("migtest52u-pend", "Pending"), ("migtest52u-fail", "Failed")):
                conn.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, "
                             "amount_inr) VALUES (%s, %s, %s, 50, 'INR', 50)", (sid, order, donor))
            # the credit writer credits the paid, approved one (50) and not the rejected one
            conn.execute("UPDATE public.donations SET payment_status = 'success', moderation_status = 'approved' "
                         "WHERE order_id = 'migtest52u-paid'")
            conn.execute("UPDATE public.donations SET payment_status = 'success', moderation_status = 'rejected' "
                         "WHERE order_id = 'migtest52u-rej'")
            conn.execute("UPDATE public.donations SET payment_status = 'failed' WHERE order_id = 'migtest52u-fail'")
            conn.execute("UPDATE public.donations SET upload_token_hash = %s WHERE streamer_id = %s", (legacy, sid))
            assert conn.execute("SELECT count(*) FROM public.donations WHERE streamer_id = %s AND "
                                "upload_token_hash IS NOT NULL", (sid,)).fetchone()[0] == 4
        before = _money_52(sid)
        assert before[0] == ["0.00", "50.00", "0.00", "0.00"] and before[2] == ["50.00/1"]  # fail, paid, pend, rej
        command.upgrade(cfg, "0052")
        with _owner() as conn:
            assert conn.execute("SELECT count(*) FROM public.donations WHERE upload_token_hash IS NOT NULL"
                                ).fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM public.donations WHERE streamer_id = %s",
                                (sid,)).fetchone()[0] == 4  # cleared, never deleted
        assert _money_52(sid) == before
    finally:
        command.upgrade(cfg, "head")
        _clean_0052u()
    assert _version() == HEAD
    with _owner() as conn:  # nothing left behind (later suites need an otherwise empty scratch database)
        assert conn.execute("SELECT (SELECT count(*) FROM public.donations WHERE order_id LIKE 'migtest52u%%') + "
                            "(SELECT count(*) FROM public.streamers WHERE streamer_slug = 'migtest52u')"
                            ).fetchone()[0] == 0


def _clean_0052u() -> None:
    """Scratch only (as _clean_0031): the owner lifts the append-only credit audit and the credited-donation delete
    guard for one transaction and removes this test's credit events, donor totals, donations and creator. They create
    no order_lookup, reversal or accounting row (no checkout, no evidence)."""
    with _owner() as conn, conn.transaction():
        creator = "(SELECT id FROM public.streamers WHERE streamer_slug = 'migtest52u')"
        conn.execute("ALTER TABLE public.donation_credit_events DISABLE TRIGGER donation_credit_events_guard")
        conn.execute(f"DELETE FROM public.donation_credit_events WHERE streamer_id IN {creator}")
        conn.execute("ALTER TABLE public.donation_credit_events ENABLE TRIGGER donation_credit_events_guard")
        conn.execute(f"DELETE FROM public.streamer_donator_totals WHERE streamer_id IN {creator}")
        for table in ("donation_reversals", "donation_accounting_evaluations", "order_lookup"):
            assert conn.execute(f"SELECT count(*) FROM public.{table} WHERE donation_id IN (SELECT id FROM "
                                f"public.donations WHERE streamer_id IN {creator})").fetchone()[0] == 0, table
        conn.execute("ALTER TABLE public.donations DISABLE TRIGGER donations_credit_delete_guard")
        conn.execute(f"DELETE FROM public.donations WHERE streamer_id IN {creator}")
        conn.execute("ALTER TABLE public.donations ENABLE TRIGGER donations_credit_delete_guard")
        conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest52u'")


# ── 0053: payment authenticity P4 (enforcement): register tests 1-12, 16-18, 24-28, 30, 31, 35, 36, 39, 46, 50 ──
RECEIVE_53 = "public.razorpay_webhook_receive(bytea, text, text, timestamp with time zone, jsonb)"
RECOVER_53 = "public.payment_recover_captured(text, jsonb, text, text, text)"
GUARD_53 = "public.donations_authenticity_guard()"
RECEIVE_CALL_53 = "SELECT public.razorpay_webhook_receive(%s, %s, %s, now(), %s)"
RECOVER_CALL_53 = "SELECT public.payment_recover_captured(%s, %s, %s, %s, %s)"
PAYREC_53 = "hyperchat_payrecovery"
REASON_53 = "migtest53: checked the delivery log; resend failed"
HASH_53 = "c" * 64


def _jsonb(value):
    from psycopg.types.json import Jsonb
    return Jsonb(value)


def _body53(event: str, order: str | None, payment: str | None, amount=10000, currency="INR",
            status="captured") -> bytes:
    import json
    entity = {"id": payment, "entity": "payment", "amount": amount, "currency": currency, "status": status,
              "order_id": order, "email": "payer@example.invalid"}
    return json.dumps({"event": event, "payload": {"payment": {"entity": entity}}, "created_at": 1_800_000_000}).encode()


def _refund53(ref: str, payment: str, order: str, amount=10000, status="processed") -> bytes:
    import json
    return json.dumps({"event": f"refund.{status}", "payload": {
        "refund": {"entity": {"id": ref, "payment_id": payment, "amount": amount, "currency": "INR",
                              "status": status}},
        "payment": {"entity": {"id": payment, "order_id": order, "amount": amount, "currency": "INR",
                               "amount_refunded": amount}}}, "created_at": 1_800_000_000}).encode()


def _receive53(body: bytes, event_id: str | None = None, hint: dict | None = None, secret: str = SECRET_52,
               signature: str | None = None):
    with _as("hyperchat_app") as conn:
        return conn.execute(RECEIVE_CALL_53, (body, signature if signature is not None else _sig52(secret, body),
                                              event_id, _jsonb(hint or {}))).fetchone()[0]


def _creator53(slug: str = "migtest53") -> str:
    with _owner() as conn:
        row = conn.execute("SELECT id FROM public.streamers WHERE streamer_slug = %s", (slug,)).fetchone()
        return row[0] if row else conn.execute(
            # active, legacy track, unowned: eligible for donations (as tests.integration.make_streamer)
            "INSERT INTO public.streamers (streamer_slug, streamer_name, text_approval_required, status, kyc_track) "
            "VALUES (%s, 'M53', false, 'active', 'legacy') RETURNING id", (slug,)).fetchone()[0]


def _pending53(n: str, amount="100.00", amount_inr="100.00", age_minutes: int = 0, slug: str = "migtest53",
               name: str = "Donor53") -> tuple:
    """A V2 checkout donation (pending, with its order_lookup row), written as the owner: (id, order_id, rzp order)."""
    sid = _creator53(slug)
    order, rzp = f"migtest53-{n}", f"order_MIG53{n}"
    with _owner() as conn:
        did = conn.execute(
            "INSERT INTO public.donations (streamer_id, order_id, payment_provider, provider_order_id, payment_account, "
            "donor_name, amount, currency, amount_inr, payment_status, moderation_status, status_token_hash, "
            "created_at) VALUES (%s, %s, 'razorpay', %s, 'primary', %s, %s, 'INR', %s, 'pending', 'pending', %s, "
            "now() - make_interval(mins => %s)) RETURNING id",
            (sid, order, rzp, name, Decimal(amount), Decimal(amount_inr), HASH_53, age_minutes)).fetchone()[0]
        conn.execute("INSERT INTO public.order_lookup (razorpay_order_id, order_id, donation_id) VALUES (%s, %s, %s)",
                     (rzp, order, did))
    return str(did), order, rzp


def _d53(order: str) -> tuple:
    with _owner() as conn:
        return conn.execute("SELECT payment_status, provider_payment_id, moderation_status, credited_inr "
                            "FROM public.donations WHERE order_id = %s", (order,)).fetchone()


def _count53(sql: str, *args) -> int:
    with _owner() as conn:
        return conn.execute(sql, args).fetchone()[0]


def _clean53() -> None:
    """Scratch only: the owner lifts the append-only guards for one transaction and removes everything this block's
    tests wrote (events, evidence, recovery audit, credits, totals, outbox and jobs rows, alerts, donations,
    creators), then the secrets and the security audit (_clear_0052)."""
    creators = "(SELECT id FROM public.streamers WHERE streamer_slug LIKE 'migtest53%%')"
    donations = f"(SELECT id FROM public.donations WHERE streamer_id IN {creators})"
    guards = (("payment_integrity_events", "payment_integrity_events_guard"),
              ("payment_webhook_events", "payment_webhook_events_guard"),
              ("payment_recovery_events", "payment_recovery_events_guard"),
              ("donation_credit_events", "donation_credit_events_guard"),
              ("donations", "donations_credit_delete_guard"))
    with _owner() as conn, conn.transaction():
        for table, guard in guards:
            conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {guard}")
        conn.execute("DELETE FROM public.payment_integrity_events WHERE donation_id IN " + donations +
                     " OR provider_ref LIKE 'rfnd_MIG53%%'")
        conn.execute("DELETE FROM public.payment_webhook_events WHERE donation_id IN " + donations +
                     " OR event_id LIKE 'migtest53%%' OR provider_order_id LIKE 'order_MIG53%%'")
        conn.execute("DELETE FROM public.payment_recovery_events WHERE order_id LIKE 'migtest53%%'")
        conn.execute(f"DELETE FROM public.donation_credit_events WHERE streamer_id IN {creators}")
        conn.execute(f"DELETE FROM public.jobs WHERE dedupe_key IN (SELECT id::text FROM public.donations "
                     f"WHERE streamer_id IN {creators})")
        conn.execute("DELETE FROM public.system_alerts WHERE context->>'order_id' LIKE 'migtest53%%' "
                     "OR context->>'order_id' LIKE 'order_MIG53%%'")  # recovery alerts name ours, receive Razorpay's
        for table in ("donation_reversals", "donation_accounting_evaluations"):
            conn.execute(f"DELETE FROM public.{table} WHERE donation_id IN {donations}")
        conn.execute(f"DELETE FROM public.streamer_donator_totals WHERE streamer_id IN {creators}")
        conn.execute(f"DELETE FROM public.donations WHERE streamer_id IN {creators}")
        conn.execute("DELETE FROM public.streamers WHERE streamer_slug LIKE 'migtest53%%'")
        for table, guard in guards:
            conn.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {guard}")
    _clear_0052()


@pytest.fixture
def head53(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    command.upgrade(_cfg(), "head")
    _clean53()
    _provision52()
    yield
    _clean53()


def _evidence53(rzp: str, payment: str = "pay_MIG53a", amount=10000, currency="INR", captured=1,
                status="captured", order_status="paid") -> dict:
    return {"account": "primary",
            "order": {"id": rzp, "amount": amount, "currency": currency, "status": order_status},
            "payments": {"captured": captured},
            "payment": {"id": payment, "order_id": rzp, "status": status, "captured": status == "captured",
                        "amount": amount, "currency": currency},
            "sha256": {"order": "a" * 64, "payments": "b" * 64, "payment": "d" * 64},
            "request_ids": ["req_MIG53"], "fetched_at": "2026-11-30T10:00:00+00:00"}


def _recover53(order: str, evidence: dict, reason: str = REASON_53, ack: str | None = None):
    with _as(PAYREC_53) as conn:
        return conn.execute(RECOVER_CALL_53, (order, _jsonb(evidence), "migtest53-op", reason, ack)).fetchone()[0]


def test_0053_objects_are_the_owners_and_their_acls_are_exact(head53):
    """Test 31 for 0053 (and 16, 35 at the database): the definers and the guard are the owner's with the pinned
    search path; receive is app EXECUTE only, recovery hyperchat_payrecovery only, the guard nobody's; the recovery
    audit is readonly SELECT only; the evidence tables are SELECT only for app; the recovery role has no membership
    either way, no table right, schema USAGE and no CREATE; the guard is not a definer."""
    with _owner() as conn:
        fns = {r[0]: r[1:] for r in conn.execute(
            "SELECT p.oid::regprocedure::text, pg_get_userbyid(p.proowner)::text, p.prosecdef, p.proconfig "
            "FROM pg_proc p WHERE p.oid = ANY (%s::regprocedure[])", ([RECEIVE_53, RECOVER_53, GUARD_53],)).fetchall()}
        sp = ["search_path=pg_catalog, pg_temp"]
        assert fns == {
            "razorpay_webhook_receive(bytea,text,text,timestamp with time zone,jsonb)": ("hyperchat_owner", True, sp),
            "payment_recover_captured(text,jsonb,text,text,text)": ("hyperchat_owner", True, sp),
            "donations_authenticity_guard()": ("hyperchat_owner", False, sp)}
        assert conn.execute("SELECT count(*) FROM pg_auth_members m JOIN pg_roles a ON a.oid = m.member JOIN pg_roles "
                            "b ON b.oid = m.roleid WHERE %s IN (a.rolname, b.rolname)", (PAYREC_53,)).fetchone()[0] == 0
        attrs = conn.execute("SELECT rolcanlogin, rolinherit, rolsuper, rolcreaterole, rolcreatedb, rolbypassrls, "
                             "rolconnlimit FROM pg_roles WHERE rolname = %s", (PAYREC_53,)).fetchone()
        assert attrs == (True, False, False, False, False, False, 1)
        tables = [r[0] for r in conn.execute("SELECT relname::text FROM pg_class WHERE relnamespace = "
                                             "'public'::regnamespace AND relkind IN ('r', 'v')").fetchall()]
        for role in (*RUNTIME_52, PAYREC_53, "public"):
            for priv in TABLE_PRIVS_52:
                assert conn.execute("SELECT has_table_privilege(%s, 'public.payment_recovery_events', %s)",
                                    (role, priv)).fetchone()[0] is (role == "hyperchat_readonly" and priv == "SELECT")
                for rel in ("payment_webhook_events", "payment_integrity_events"):
                    assert conn.execute("SELECT has_table_privilege(%s, %s, %s)", (role, f"public.{rel}", priv)
                                        ).fetchone()[0] is (priv == "SELECT" and role in ("hyperchat_app",
                                                                                          "hyperchat_readonly")), (
                        role, rel, priv)
            for fn, holder in ((RECEIVE_53, "hyperchat_app"), (RECOVER_53, PAYREC_53), (GUARD_53, None)):
                assert conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, fn)).fetchone()[0] is (
                    role == holder), (role, fn)
            assert conn.execute("SELECT has_schema_privilege(%s, 'public', 'CREATE')", (role,)).fetchone()[0] is False
        assert [t for t in tables if conn.execute("SELECT has_table_privilege(%s, %s, 'SELECT, INSERT, UPDATE, "
                                                  "DELETE')", (PAYREC_53, f"public.{t}")).fetchone()[0]] == []
        assert conn.execute("SELECT has_schema_privilege(%s, 'public', 'USAGE')", (PAYREC_53,)).fetchone()[0]
    with _as(PAYREC_53) as conn:  # test 35: no table DML as the role
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT 1 FROM public.donations")
    with _as("hyperchat_app") as conn:  # test 16: the API role cannot recover
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(RECOVER_CALL_53, ("x", _jsonb({}), "x", REASON_53, None))


def test_0053_a_runtime_role_cannot_forge_a_paid_donation(head53):
    """Tests 1, 2, 9 and N4: as each runtime role, an INSERT as paid (or with a payment id), and an UPDATE to paid
    from pending or failed (or NULL -> payment id), is refused (42501; roles without the table right fail earlier, on
    the ACL); the guard fires before the credit writer, so no credit event or donor total appears."""
    did, order, _ = _pending53("forge")
    _, failed_order, _ = _pending53("forgef")
    with _owner() as conn:
        conn.execute("UPDATE public.donations SET payment_status = 'failed' WHERE order_id = %s", (failed_order,))
    sid = _creator53()
    ins = ("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, amount_inr, "
           "payment_status, provider_payment_id, status_token_hash) VALUES (%s, %s, 'X', 5, 'INR', 5, %s, %s, %s)")
    for role in RUNTIME_52:
        with _as(role) as conn:
            conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE")
            for status, pid in (("success", None), ("pending", "pay_MIG53forge"), ("failed", None)):
                with pytest.raises(psycopg.errors.InsufficientPrivilege) as caught:
                    conn.execute(ins, (sid, f"migtest53-ins-{role}-{status}", status, pid, HASH_53))
                if role in ("hyperchat_app", "hyperchat_worker"):  # they hold INSERT: the guard refused it
                    assert "payment verifier" in str(caught.value), (role, status)
            for target in (order, failed_order):
                for sets in ("payment_status = 'success'", "provider_payment_id = 'pay_MIG53forge'",
                             "payment_status = 'success', provider_payment_id = 'pay_MIG53forge', "
                             "moderation_status = 'approved'"):
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        conn.execute(f"UPDATE public.donations SET {sets} WHERE order_id = %s", (target,))
    assert _d53(order)[:2] == ("pending", None) and _d53(failed_order)[:2] == ("failed", None)
    assert _count53("SELECT count(*) FROM public.donation_credit_events WHERE donation_id = %s", did) == 0
    assert _count53("SELECT count(*) FROM public.streamer_donator_totals WHERE streamer_id = %s", sid) == 0
    with _as("hyperchat_app") as conn:  # pending -> failed stays a runtime transition (non-financial)
        conn.execute("UPDATE public.donations SET payment_status = 'failed' WHERE order_id = %s", (order,))
    assert _d53(order)[0] == "failed"


def test_0053_fake_evidence_cannot_be_inserted(head53):
    """Tests 3 and 4: app (and every runtime role) is refused an INSERT into either evidence table; a forged
    unsigned refund through receive is bad_signature and writes nothing."""
    did, _, rzp = _pending53("ev")
    for role in RUNTIME_52:
        with _as(role) as conn:
            conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("INSERT INTO public.payment_webhook_events (event_id, event_type, account, outcome, "
                             "received_at, body_sha256, signed_account) VALUES ('migtest53-fake', 'payment.captured', "
                             "'primary', 'completed', now(), %s, 'primary')", (b"\x00" * 32,))
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("INSERT INTO public.payment_integrity_events (webhook_event_id, match_type, account, "
                             "kind, event_type, provider_ref, provider_payment_id, status, consistent, received_at) "
                             "VALUES (gen_random_uuid(), 'none', 'primary', 'refund', 'refund.processed', "
                             "'rfnd_MIG53x', 'pay_MIG53x', 'processed', true, now())")
    forged = _refund53("rfnd_MIG53f", "pay_MIG53f", rzp)
    assert _receive53(forged, "migtest53-forged", secret=OTHER_52) == {"result": "bad_signature"}
    assert _count53("SELECT count(*) FROM public.payment_webhook_events WHERE event_id LIKE 'migtest53%%'") == 0
    assert _count53("SELECT count(*) FROM public.payment_integrity_events WHERE provider_ref LIKE 'rfnd_MIG53%%'") == 0


def test_0053_a_signed_capture_completes_once_and_records_its_signed_fingerprint(head53):
    """Tests 11, 12: a correctly signed payment.captured completes the donation (credited by the one writer, auto
    approved per the hint), the event row carries body_sha256 and signed_account; the same body again is duplicate
    (by event id and by body hash), with one credit row. A bad signature and a missing secret write nothing."""
    did, order, rzp = _pending53("ok")
    body = _body53("payment.captured", rzp, "pay_MIG53ok")
    assert _receive53(body, "migtest53-ok", signature="0" * 64) == {"result": "bad_signature"}
    got = _receive53(body, "migtest53-ok", {"auto": True})
    assert (got["result"], got["outcome"], got["donation_id"], got["auto"]) == ("completed", "completed", did, True)
    assert _d53(order) == ("success", "pay_MIG53ok", "auto_approved", Decimal("100.00"))
    with _owner() as conn:
        assert conn.execute("SELECT outcome, body_sha256 = sha256(%s), signed_account, donation_id::text FROM "
                            "public.payment_webhook_events WHERE event_id = 'migtest53-ok'", (body,)).fetchone() == (
            "completed", True, "primary", did)
    assert _receive53(body, "migtest53-ok", {"auto": True}) == {"result": "duplicate"}
    assert _receive53(body, "migtest53-ok-resent", {"auto": True}) == {"result": "duplicate"}  # same signed body
    assert _receive53(body, None) == {"result": "duplicate"}
    assert _count53("SELECT count(*) FROM public.donation_credit_events WHERE donation_id = %s", did) == 1
    _clear_0052()  # no secret configured: 'no_secret' (the route's 503), nothing written
    _, order2, rzp2 = _pending53("nosecret")
    assert _receive53(_body53("payment.captured", rzp2, "pay_MIG53ns"), "migtest53-ns") == {"result": "no_secret"}
    assert _d53(order2)[0] == "pending"
    assert _count53("SELECT count(*) FROM public.payment_webhook_events WHERE event_id = 'migtest53-ns'") == 0


def test_0053_mismatches_unknown_orders_and_payment_reuse_never_complete(head53):
    """Tests 6-10, 26 and the app_check rule: a signed body with another amount, currency or status, an app_check,
    a payment id that already completes another donation, or an unknown order never sets success; mismatches fail a
    pending donation (recorded as the mismatch), an unknown order's capture is flagged for the operator alert; a
    signed payment.failed fails a pending one; a later valid capture of a failed donation completes it."""
    cases = {"amt": ({"amount": 9999}, None, "amount_mismatch"),
             "cur": ({"currency": "USD"}, None, "currency_mismatch"),
             "sts": ({"status": "authorized"}, None, "payment_mismatch"),
             "chk": ({}, {"app_check": "payment_not_found"}, "payment_not_found")}
    for n, (change, hint, outcome) in cases.items():
        _, order, rzp = _pending53(n)
        args = {"amount": 10000, "currency": "INR", "status": "captured", **change}
        got = _receive53(_body53("payment.captured", rzp, f"pay_MIG53{n}", **args), f"migtest53-{n}", hint)
        assert (got["result"], got["outcome"], got["captured_without_donation"]) == ("failed", outcome, True), n
        assert _d53(order)[:2] == ("failed", None), n
    did, order, rzp = _pending53("paid")
    assert _receive53(_body53("payment.captured", rzp, "pay_MIG53dup"), "migtest53-paid")["result"] == "completed"
    _, order2, rzp2 = _pending53("reuse")
    got = _receive53(_body53("payment.captured", rzp2, "pay_MIG53dup"), "migtest53-reuse")
    assert (got["result"], got["outcome"]) == ("failed", "payment_mismatch") and _d53(order2)[0] == "failed"
    got = _receive53(_body53("payment.captured", rzp, "pay_MIG53other"), "migtest53-second")  # G3
    assert (got["result"], got["paid_with"]) == ("already_paid", "pay_MIG53dup")
    got = _receive53(_body53("payment.captured", "order_MIG53none", "pay_MIG53none"), "migtest53-none")
    assert (got["result"], got["captured_without_donation"], got["amount_paise"]) == ("unknown_order", True, 10000)
    _, order3, rzp3 = _pending53("fail")
    assert _receive53(_body53("payment.failed", rzp3, "pay_MIG53f1", status="failed"), "migtest53-f1")["result"] == \
        "failed"
    assert _receive53(_body53("payment.captured", rzp3, "pay_MIG53f2"), "migtest53-f2")["result"] == "completed"
    assert _d53(order3)[:2] == ("success", "pay_MIG53f2")  # test 26: failed -> success through the signed path
    assert _receive53(_body53("payment.failed", rzp3, "pay_MIG53f3", status="failed"), "migtest53-f3")["result"] == \
        "already_paid"


def test_0053_the_ban_hold_wins_over_the_moderation_hint(head53):
    """NV5-7 in SQL: a donation from a banned name is never auto-approved, whatever the API's hint says."""
    did, order, rzp = _pending53("ban", name="Banned53")
    with _owner() as conn:
        conn.execute("INSERT INTO public.banned_donors (streamer_id, donor_name, is_active) "
                     "SELECT streamer_id, 'Banned53', true FROM public.donations WHERE id = %s", (did,))
    got = _receive53(_body53("payment.captured", rzp, "pay_MIG53ban"), "migtest53-ban", {"auto": True, "vaani": True})
    assert (got["result"], got["auto"], got["vaani"]) == ("completed", False, False)
    assert _d53(order)[:3] == ("success", "pay_MIG53ban", "pending")


def test_0053_signed_refund_evidence_is_written_by_the_definer(head53):
    """Test 23 (database half): a signed refund.processed of a paid donation is recorded with its evidence row
    (matched by payment, consistent); of an unknown payment it is integrity_unknown_payment; repeated, duplicate."""
    did, _, rzp = _pending53("rf")
    assert _receive53(_body53("payment.captured", rzp, "pay_MIG53rf"), "migtest53-rfc")["result"] == "completed"
    got = _receive53(_refund53("rfnd_MIG53a", "pay_MIG53rf", rzp, amount=5000), "migtest53-rfa")
    assert (got["result"], got["match_type"], got["donation_id"]) == ("integrity_recorded", "payment", did)
    with _owner() as conn:
        assert conn.execute("SELECT match_type, kind, status, amount_paise, consistent, donation_id::text FROM "
                            "public.payment_integrity_events WHERE provider_ref = 'rfnd_MIG53a'").fetchone() == (
            "payment", "refund", "processed", 5000, True, did)
    assert _receive53(_refund53("rfnd_MIG53a", "pay_MIG53rf", rzp, amount=5000), "migtest53-rfa") == {
        "result": "duplicate"}
    got = _receive53(_refund53("rfnd_MIG53b", "pay_MIG53nobody", "order_MIG53nobody"), "migtest53-rfb")
    assert (got["result"], got["match_type"]) == ("integrity_unknown_payment", "none")


def test_0053_the_status_token_hash_is_fixed_for_the_runtime_roles(head53):
    """Test 46 (database half, SEC-07 mechanism (b)): a runtime INSERT needs a well-formed hash; app and worker
    cannot set, replace or clear it; the owner's ETL "reset all" still clears every hash."""
    _, order, _ = _pending53("tok")
    sid = _creator53()
    ins = ("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, amount_inr, "
           "status_token_hash) VALUES (%s, %s, 'X', 5, 'INR', 5, %s)")
    for role in ("hyperchat_app", "hyperchat_worker"):
        with _as(role) as conn:
            for bad in (None, "C" * 64, "c" * 63):  # the guard (BEFORE ROW) refuses before the 0052 CHECK
                with pytest.raises(psycopg.errors.InsufficientPrivilege, match="status token hash"):
                    conn.execute(ins, (sid, f"migtest53-tok-{role}", bad))
            for value in ("d" * 64, None):
                with pytest.raises(psycopg.errors.InsufficientPrivilege, match="status token hash"):
                    conn.execute("UPDATE public.donations SET status_token_hash = %s WHERE order_id = %s",
                                 (value, order))
    with _owner() as conn:
        assert conn.execute("SELECT status_token_hash FROM public.donations WHERE order_id = %s",
                            (order,)).fetchone()[0] == HASH_53
        conn.execute("UPDATE public.donations SET status_token_hash = NULL WHERE streamer_id = %s", (sid,))
        assert conn.execute("SELECT count(*) FROM public.donations WHERE streamer_id = %s AND status_token_hash IS NOT "
                            "NULL", (sid,)).fetchone()[0] == 0


def test_0053_a_runtime_role_cannot_delete_a_paid_donation_but_unpaid_cleanup_still_works(head53):
    """Test 50 (SEC-08 item 3): app and worker are refused the DELETE of a paid donation (even a rejected one, which
    0031's guard allowed); a pending or failed donation still deletes. Run at 0058, the last head that grants runtime
    DELETE on donations, so 0053's guard (still bound from 0059 on, as defence in depth) is reached; from 0059 no
    runtime role deletes any donation (test_0059_*)."""
    command.downgrade(_cfg(), "0058")
    try:
        _test_0053_paid_delete_at_0058()
    finally:
        command.upgrade(_cfg(), "head")


def _test_0053_paid_delete_at_0058():
    did, order, rzp = _pending53("del")
    assert _receive53(_body53("payment.captured", rzp, "pay_MIG53del"), "migtest53-del")["result"] == "completed"
    with _owner() as conn:
        conn.execute("UPDATE public.donations SET moderation_status = 'rejected' WHERE id = %s", (did,))
    assert _d53(order)[3] == Decimal("0.00")  # rejected: not credited, so 0031's guard alone would let it go
    _, pend, _ = _pending53("delp")
    _, fail, _ = _pending53("delf")
    with _owner() as conn:
        conn.execute("UPDATE public.donations SET payment_status = 'failed' WHERE order_id = %s", (fail,))
    for role in ("hyperchat_app", "hyperchat_worker"):
        with _as(role) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match="paid donation"):
                conn.execute("DELETE FROM public.donations WHERE id = %s", (did,))
    with _owner() as conn:  # 0056: worker holds no order_lookup right and a fresh row is delete-guarded; the lookup
        conn.execute("DELETE FROM public.order_lookup WHERE order_id IN (%s, %s)", (pend, fail))  # rows are incidental
    with _as("hyperchat_worker") as conn:  # what this test proves: a runtime role still deletes an unpaid donation
        assert conn.execute("DELETE FROM public.donations WHERE order_id IN (%s, %s)", (pend, fail)).rowcount == 2
    assert _d53(order)[0] == "success"


def test_0053_recovery_is_single_operator_checked_audited_and_rate_limited(head53):
    """Tests 17, 18, 36, 39: refused (with an audited 'refused' row and nothing else) when too recent, unknown, when
    Razorpay's three answers disagree with the donation, when a signed completion or integrity evidence exists, above
    Rs 5,000 without the enhanced reason and typed amount, and beyond 10 recoveries an hour; recovered once with its
    follow-ups and the payment_recovered alert; a second run is already_paid. No second label exists."""
    _, young, ryoung = _pending53("ry")
    assert _recover53(young, _evidence53(ryoung))["refusal"] == "too_recent"
    assert _recover53("migtest53-nobody", _evidence53("order_MIG53x"))["refusal"] == "not_found"
    did, order, rzp = _pending53("rec", age_minutes=20)
    for evidence, refusal in ((_evidence53(rzp, amount=9999), "amount_mismatch"),
                              (_evidence53(rzp, currency="USD"), "currency_mismatch"),
                              (_evidence53(rzp, captured=2), "captured_count"),
                              (_evidence53(rzp, status="authorized"), "not_captured"),
                              (_evidence53(rzp, order_status="created"), "order_status"),
                              (_evidence53("order_MIG53elsewhere"), "order_mismatch"),
                              ({**_evidence53(rzp), "sha256": {}}, "evidence_incomplete")):
        assert _recover53(order, evidence) == {"result": "refused", "refusal": refusal, "donation_id": did,
                                               "auto": False, "enhanced_review": False}, refusal
    assert _d53(order)[0] == "pending"
    assert _count53("SELECT count(*) FROM public.payment_recovery_events WHERE order_id = %s AND result = 'refused'",
                    order) == 7
    got = _recover53(order, _evidence53(rzp))
    assert (got["result"], got["auto"]) == ("recovered", True)
    assert _d53(order) == ("success", "pay_MIG53a", "auto_approved", Decimal("100.00"))
    assert _recover53(order, _evidence53(rzp))["result"] == "already_paid"
    with _owner() as conn:
        assert conn.execute("SELECT actor FROM public.donation_credit_events WHERE donation_id = %s",
                            (did,)).fetchone()[0] == PAYREC_53
        assert sorted(r[0] for r in conn.execute("SELECT event FROM public.realtime_outbox WHERE subject_id = %s OR "
                                                 "coalesce_key LIKE %s", (did, f"%:{_creator53()}"))) == [
            "goal-progress", "leaderboard-updated", "new-donation"]
        assert sorted(r[0] for r in conn.execute("SELECT kind FROM public.jobs WHERE dedupe_key = %s", (did,))) == [
            "donation_audio", "moderator_notify"]
        alert = conn.execute("SELECT severity, context FROM public.system_alerts WHERE context->>'order_id' = %s",
                             (order,)).fetchone()
        assert alert[0] == "warning" and alert[1]["kind"] == "payment_recovered"
        assert alert[1]["operator"] == "migtest53-op" and alert[1]["enhanced_review"] == "false"
        with pytest.raises(psycopg.Error):  # the audit is append-only (0029's guard), the owner included
            conn.execute("UPDATE public.payment_recovery_events SET reason = 'changed reason' WHERE order_id = %s",
                         (order,))
    # a signed completion or evidence for the order: recovery is never the path
    _, signed, rsigned = _pending53("rsig", age_minutes=20)
    with _owner() as conn:
        conn.execute("INSERT INTO public.payment_webhook_events (event_id, event_type, account, provider_order_id, "
                     "outcome, received_at, body_sha256, signed_account) VALUES ('migtest53-rsig', "
                     "'payment.captured', 'primary', %s, 'completed', now(), %s, 'primary')", (rsigned, b"\x01" * 32))
    assert _recover53(signed, _evidence53(rsigned, "pay_MIG53rs"))["refusal"] == "signed_completion_exists"
    _, ev, rev = _pending53("rev", age_minutes=20)
    # evidence against an unpaid donation is recorded as a mismatch (integrity.consistent), and it blocks recovery
    assert _receive53(_refund53("rfnd_MIG53rev", "pay_MIG53rev", rev), "migtest53-rev")["result"] == \
        "integrity_mismatch"
    assert _recover53(ev, _evidence53(rev, "pay_MIG53rev"))["refusal"] == "evidence_present"
    with _owner() as conn:  # coordinator Q1(b): the operator is told why (a code), since SEC-06 keeps flagging it
        assert conn.execute("SELECT severity, message, context->>'refusal' FROM public.system_alerts WHERE "
                            "context->>'kind' = 'payment_recovery_refused' AND context->>'order_id' = %s", (ev,)
                            ).fetchall() == [("warning", "manual_review_required", "evidence_present")]
    # above Rs 5,000: the enhanced single-operator review (a 100+ character reason and the amount typed out)
    _, big, rbig = _pending53("big", amount="6000.00", amount_inr="6000.00", age_minutes=20)
    evidence = _evidence53(rbig, "pay_MIG53big", amount=600000)
    long_reason = "migtest53 enhanced review: " + "the delivery log shows no attempt and resend failed; " * 2
    for reason, ack in ((REASON_53, "6000.00 INR"), (long_reason, None), (long_reason, "6000 INR")):
        assert _recover53(big, evidence, reason, ack)["refusal"] == "enhanced_review_required"
    got = _recover53(big, evidence, long_reason, "6000.00 INR")
    assert (got["result"], got["enhanced_review"]) == ("recovered", True)
    with _owner() as conn:
        assert conn.execute("SELECT severity FROM public.system_alerts WHERE context->>'order_id' = %s",
                            (big,)).fetchone()[0] == "critical"
        # the hourly cap: 8 more recovered rows make 10 in the last hour
        conn.execute("INSERT INTO public.payment_recovery_events (donation_id, order_id, provider_order_id, "
                     "provider_payment_id, provider_status, order_sha256, payments_sha256, payment_sha256, operator, "
                     "reason, enhanced_review, result) SELECT %s, 'migtest53-cap', %s, 'pay_MIG53a', 'captured', "
                     "%s, %s, %s, 'migtest53-op', %s, false, 'recovered' FROM generate_series(1, 8)",
                     (did, rzp, b"a" * 32, b"b" * 32, b"d" * 32, REASON_53))
    _, capped, rcapped = _pending53("cap", age_minutes=20)
    assert _recover53(capped, _evidence53(rcapped, "pay_MIG53cap"))["refusal"] == "rate_limited"
    assert _d53(capped)[0] == "pending"


def _lock_waiters_53() -> int:
    with _owner() as conn:  # pg_locks is readable by every role
        return conn.execute("SELECT count(*) FROM pg_locks WHERE NOT granted").fetchone()[0]


@pytest.mark.parametrize("first", ["recovery", "receive"])
def test_0053_28_a_receive_racing_a_recovery_completes_the_donation_exactly_once(head53, first):
    """Register test 28, the receive-versus-recovery half (two concurrent receives: test_payments_db
    test_concurrent_duplicate_deliveries_process_once). Whichever of the signed capture and the single-operator
    recovery takes the donation row first completes it; the other waits on that row lock and, once the first commits,
    answers already_paid. One success, one credit row, never two."""
    import threading
    did, order, rzp = _pending53(f"race{first[:3]}", age_minutes=20)
    payment = f"pay_MIG53race{first[:3]}"
    body = _body53("payment.captured", rzp, payment)
    receive_args = (body, _sig52(SECRET_52, body), f"migtest53-race-{first}", _jsonb({"auto": True}))
    recover_args = (order, _jsonb(_evidence53(rzp, payment)), "migtest53-op", REASON_53, None)
    holder = _as(PAYREC_53 if first == "recovery" else "hyperchat_app")
    holder.autocommit = False
    later: dict = {}

    def second():
        try:
            if first == "recovery":
                later["r"] = _receive53(body, f"migtest53-race-{first}", {"auto": True})
            else:
                later["r"] = _recover53(order, _evidence53(rzp, payment))
        except Exception as exc:  # surfaced below
            later["e"] = exc
    try:
        call = (RECOVER_CALL_53, recover_args) if first == "recovery" else (RECEIVE_CALL_53, receive_args)
        got = holder.execute(*call).fetchone()[0]
        assert got["result"] == ("recovered" if first == "recovery" else "completed"), got
        before = _lock_waiters_53()
        t = threading.Thread(target=second)
        t.start()
        for _ in range(200):  # the second call is blocked on the first's donation row lock
            if _lock_waiters_53() > before or not t.is_alive():
                break
            t.join(0.05)
        assert t.is_alive(), later  # it waited: it did not finish before the first committed
        holder.commit()
        t.join(30)
    finally:
        holder.close()
    assert "e" not in later, later.get("e")
    assert later["r"]["result"] == "already_paid", later["r"]
    assert _d53(order)[:2] == ("success", payment)
    assert _count53("SELECT count(*) FROM public.donation_credit_events WHERE donation_id = %s", did) == 1


def _back_to_head_53(cfg) -> None:
    """A refused 0053 downgrade changed nothing of 0053; any later head (0054) went down in its own transaction."""
    assert _version() == "0053"
    command.upgrade(cfg, "head")
    assert _version() == HEAD


def test_0053_round_trip_refuses_to_lose_recoveries_and_needs_an_override_after_completions(head53):
    """Test 30: the downgrade stops while a recovery audit row exists, and while a definer completion exists unless
    hyperchat.downgrade_override = '0053' (recorded as a downgrade_override security event); otherwise it restores
    app's evidence INSERT and removes every 0053 object, and the upgrade applies again."""
    cfg = _cfg()
    _, order, rzp = _pending53("rt")
    assert _receive53(_body53("payment.captured", rzp, "pay_MIG53rt"), "migtest53-rt")["result"] == "completed"
    with pytest.raises(Exception, match="downgrade of 0053 stopped: 1 donation"):
        command.downgrade(cfg, "0052")
    _back_to_head_53(cfg)
    old = os.environ.get("PGOPTIONS")
    os.environ["PGOPTIONS"] = "-c hyperchat.downgrade_override=0053 -c hyperchat.operator=migtest53-owner"
    try:
        command.downgrade(cfg, "0052")
    finally:
        os.environ.pop("PGOPTIONS") if old is None else os.environ.__setitem__("PGOPTIONS", old)
    try:
        assert _version() == "0052"
        with _owner() as conn:
            assert conn.execute("SELECT operator, detail->>'migration' FROM public.payment_security_events WHERE kind = "
                                "'downgrade_override'").fetchall() == [("migtest53-owner", "0053")]
            assert conn.execute("SELECT to_regclass('public.payment_recovery_events'), to_regprocedure(%s), "
                                "to_regprocedure(%s)", (RECEIVE_53, RECOVER_53)).fetchone() == (None, None, None)
            assert conn.execute("SELECT has_table_privilege('hyperchat_app', 'public.payment_webhook_events', "
                                "'INSERT')").fetchone()[0] is True
            assert conn.execute("SELECT has_schema_privilege(%s, 'public', 'USAGE')", (PAYREC_53,)).fetchone()[0] is False
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD
    _, order2, rzp2 = _pending53("rt2", age_minutes=20)
    assert _recover53(order2, _evidence53(rzp2, "pay_MIG53rt2"))["result"] == "recovered"
    with pytest.raises(Exception, match="1 recovery audit row"):
        command.downgrade(cfg, "0052")
    _back_to_head_53(cfg)


def test_0053_guard_lists_exactly_the_verifier_runtime_roles_and_the_migration_mirrors_its_sources():
    """P0 §6: the guard's role list equals verify.RUNTIME_ROLES; the receive definer's integrity events, mismatch
    codes and audio delay, and the recovery follow-ups' attempts, equal their Python sources."""
    sys.path.insert(0, str(DATABASE.parent / "backend"))
    try:
        from app.jobs.queue import KINDS
        from app.payments import integrity, rules, verify
        from app.realtime import outbox
    finally:
        sys.path.pop(0)
    import importlib.util
    (path,) = (DATABASE / "migrations" / "versions").glob("0053_*.py")
    spec = importlib.util.spec_from_file_location("_m0053", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert m.RUNTIME_ROLES == verify.RUNTIME_ROLES
    assert set(m.INTEGRITY_EVENTS) == integrity.INTEGRITY_EVENTS and m.MISMATCHES == rules.MISMATCHES
    assert m.AUDIO_DELAY_SECONDS == rules.AUDIO_DELAY_SECONDS and m.OUTBOX_MAX_ATTEMPTS == outbox.MAX_ATTEMPTS
    assert m.JOB_ATTEMPTS == {k: KINDS[k] for k in m.JOB_ATTEMPTS}
    assert m.RECOVERY_RATE_PER_HOUR == 10 and m.ENHANCED_ABOVE_INR == 5000 and m.RECOVERY_MIN_AGE_MINUTES == 15


def test_0053_receive_ignores_a_callers_temporary_objects(head53):
    """Test 32 for the receive definer: with pg_temp last and every object qualified, a runtime role's temporary
    donations or order_lookup (if it may create one at all) never decides what is completed."""
    _, order, rzp = _pending53("tmp")
    with _as("hyperchat_app") as conn:
        try:
            conn.execute("CREATE TEMP TABLE order_lookup (razorpay_order_id text, order_id text, donation_id uuid)")
            conn.execute("CREATE TEMP TABLE donations (id uuid, provider_order_id text, provider_payment_id text)")
        except psycopg.errors.InsufficientPrivilege:
            return  # no TEMP privilege on this database: nothing to shadow with
        conn.execute("INSERT INTO pg_temp.order_lookup VALUES (%s, 'elsewhere', gen_random_uuid())", (rzp,))
        body = _body53("payment.captured", rzp, "pay_MIG53tmp")
        got = conn.execute(RECEIVE_CALL_53, (body, _sig52(SECRET_52, body), "migtest53-tmp", _jsonb({}))).fetchone()[0]
    assert got["result"] == "completed" and _d53(order)[:2] == ("success", "pay_MIG53tmp")


def test_0053_an_unknown_cross_check_code_stops_the_call(head53):
    """Coordinator Q3: app_check may only be one of the four mismatch codes; anything else is refused outright."""
    _, order, rzp = _pending53("badchk")
    body = _body53("payment.captured", rzp, "pay_MIG53badchk")
    for hint in ({"app_check": "captured"}, {"app_check": "ok"}, {"app_check": 1}):
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            _receive53(body, "migtest53-badchk", hint)
    assert _d53(order)[0] == "pending"
    assert _count53("SELECT count(*) FROM public.payment_webhook_events WHERE event_id = 'migtest53-badchk'") == 0


@pytest.mark.parametrize("column", ["amount", "amount_inr", "exchange_rate_inr"])
def test_0053_amounts_must_be_finite_for_every_role(head53, column):
    """SEC-08 / Strix finding 4: NaN (which sorts above every number and equals itself) and +-Infinity are refused
    for amount, amount_inr and exchange_rate_inr, on INSERT and UPDATE, for the owner and the runtime roles; normal
    values still pass."""
    sid = _creator53()
    did, order, _ = _pending53("fin" + column[:6])
    cols = {"amount": Decimal("5"), "amount_inr": Decimal("5"), "exchange_rate_inr": None}
    with _owner() as conn:
        assert conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s",
                            (f"donations_{column}_finite",)).fetchone()[0] == (
            f"CHECK ((({column} > '-Infinity'::numeric) AND ({column} < 'Infinity'::numeric)))")
    refused = (psycopg.errors.CheckViolation, psycopg.errors.NumericValueOutOfRange)  # typmod refuses infinity
    for role in ("owner", "hyperchat_app", "hyperchat_worker"):
        conn = _owner() if role == "owner" else _as(role)
        with conn:
            for bad in ("NaN", "Infinity", "-Infinity"):
                values = {**cols, column: bad}
                if column in ("amount", "amount_inr"):  # 0056: an INR row credits its own amount (NaN = NaN in numeric),
                    values["amount"] = values["amount_inr"] = bad  # so the finite CHECK is what refuses it
                with pytest.raises(refused):
                    conn.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, "
                                 "amount_inr, exchange_rate_inr, status_token_hash) VALUES (%s, %s, 'X', %s::numeric, "
                                 "'INR', %s::numeric, %s::numeric, %s)",
                                 (sid, f"migtest53-fin-{role}", values["amount"], values["amount_inr"],
                                  values["exchange_rate_inr"], HASH_53))
                # a runtime role's amount UPDATE is also refused earlier by 0032's credit-writer freeze
                with pytest.raises(refused if role == "owner" else (*refused, psycopg.errors.InsufficientPrivilege)):
                    conn.execute(f"UPDATE public.donations SET {column} = %s::numeric WHERE id = %s", (bad, did))
    with _owner() as conn:  # a normal checkout row still passes, and the column is unchanged
        conn.execute(f"UPDATE public.donations SET {column} = %s WHERE id = %s",
                     (Decimal("1.000000") if column == "exchange_rate_inr" else Decimal("100.00"), did))


def test_0053_the_upgrade_refuses_a_nan_amount_changing_nothing(head53):
    """The pre-check counts NaN (0052's CHECKs let it through): the upgrade stops and nothing changes."""
    cfg = _cfg()
    _, order, _ = _pending53("nan")
    command.downgrade(cfg, "0052")
    try:
        with _owner() as conn:
            conn.execute("UPDATE public.donations SET amount_inr = 'NaN' WHERE order_id = %s", (order,))
        with pytest.raises(Exception, match="0053 stopped: 0 donation.s. with a non-finite amount, 1 amount_inr"):
            command.upgrade(cfg, "0053")
        assert _version() == "0052"
    finally:
        with _owner() as conn:
            conn.execute("UPDATE public.donations SET amount_inr = 100 WHERE order_id = %s", (order,))
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# The definers that write public.donations at head 0053, and what each may touch (coordinator Q4: the guard keys on
# current_user, so a definer is trusted by construction; this inventory makes any new one a deliberate change).
DONATION_DEFINERS_53 = {
    "razorpay_webhook_receive": "completion", "payment_recover_captured": "completion",
    "stripe_webhook_receive": "completion",  # 0058: the Stripe receive definer
    "payment_recover_captured_stripe": "completion",  # 0088 (W8): the Stripe recovery
    # existing ones: the credit backfill (credit columns only) and the PAY-15 accounting functions (updated_at only)
    "donations_credit_backfill": "other", "donation_accounting_apply": "other", "donation_accounting_core": "other",
    "payment_accounting_reconcile": "other", "payment_accounting_keep": "other",
    "payment_accounting_apply_evaluation": "other", "payment_accounting_revert": "other",
    "donation_audio_replay": "other",  # 0054: the replay re-arm (audio_played_at, audio_scheduled_at only)
    "payment_attempt_mark_final": "other",  # 0076: attempt_finality of a failed Stripe attempt only
    "payment_accounting_resolve_both": "other",  # 0085 (W4 C): updated_at only (the writer moves the credit)
}


def test_0053_inventory_of_definers_that_write_donations(head53):
    """Every SECURITY DEFINER function in public that INSERTs, UPDATEs or DELETEs public.donations is in the pinned
    inventory; only the named completion definers (COMPLETION_DEFINERS: 0053's, extended by 0058) set payment_status,
    provider_payment_id or status_token_hash; no definer deletes a donation or inserts one."""
    import importlib.util
    (path,) = (DATABASE / "migrations" / "versions").glob("0058_*.py")
    spec = importlib.util.spec_from_file_location("_m0053i", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    with _owner() as conn:
        rows = conn.execute("SELECT proname::text, prosrc FROM pg_proc WHERE pronamespace = 'public'::regnamespace "
                            "AND prosecdef AND prosrc ~* " + r"'(insert\s+into|update|delete\s+from)\s+(public\.)?"
                            r"donations\M'").fetchall()
    found = {name: src for name, src in rows}
    assert set(found) <= set(DONATION_DEFINERS_53), sorted(set(found) - set(DONATION_DEFINERS_53))
    # 0088 (W8) adds the Stripe recovery, a completion definer of its own
    assert {n for n, k in DONATION_DEFINERS_53.items() if k == "completion"} == set(m.COMPLETION_DEFINERS) | {
        "payment_recover_captured_stripe"}
    assert set(m.COMPLETION_DEFINERS) <= set(found)
    sets = re.compile(r"update\s+(?:public\.)?donations\s+(?:\w+\s+)?set\s+(.*?)\s+where", re.I | re.S)
    for name, src in found.items():
        assert not re.search(r"delete\s+from\s+(public\.)?donations\b|insert\s+into\s+(public\.)?donations\b",
                             src, re.I), name
        touched = " ".join(sets.findall(src)).lower()
        for column in ("payment_status", "provider_payment_id", "status_token_hash"):
            assert (column in touched) == (DONATION_DEFINERS_53[name] == "completion" and column != "status_token_hash"), (
                name, column)


# ── 0055: moderation-status audit guard (security audit): a runtime moderation_status change needs its audit row ──
def test_0055_runtime_role_cannot_flip_moderation_status_without_its_audit_row(head53):
    """donations_moderation_audit_guard (0055): a runtime role may change donations.moderation_status only together
    with a matching moderation_actions audit row, so no runtime flip is silent (a silent flip would let the 0031
    credit writer credit the donor with no audit trail). The owner (receive/recovery definers) is exempt."""
    did, order, _ = _pending53("modaudit")  # pending / pending, as the owner
    sid = _creator53()
    for role in ("hyperchat_app", "hyperchat_worker"):
        with _as(role) as conn:
            conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE")
            with pytest.raises(psycopg.errors.InsufficientPrivilege) as caught:
                conn.execute("UPDATE public.donations SET moderation_status = 'approved' WHERE id = %s", (did,))
            assert "audit row" in str(caught.value), role
    assert _d53(order)[2] == "pending"  # unchanged, and nothing credited (the guard sits before the credit writer)
    assert _count53("SELECT count(*) FROM public.donation_credit_events WHERE donation_id = %s", did) == 0
    with _as("hyperchat_app") as conn:  # WITH its audit row in the same transaction (the legitimate moderate() path)
        conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE")
        with conn.transaction():
            conn.execute("INSERT INTO public.moderation_actions (streamer_id, moderator_name, donation_id, "
                         "action_type, action_source, previous_status, new_status, created_at) "
                         "VALUES (%s, 'mod', %s, 'approve', 'dashboard', 'pending', 'approved', clock_timestamp())",
                         (sid, did))
            conn.execute("UPDATE public.donations SET moderation_status = 'approved' WHERE id = %s", (did,))
    assert _d53(order)[2] == "approved"
    with _owner() as conn:  # the owner is exempt (completion sets auto_approved with no audit row)
        conn.execute("UPDATE public.donations SET moderation_status = 'pending' WHERE id = %s", (did,))
    assert _d53(order)[2] == "pending"


# ── 0056: order_lookup redirect (Strix finding 5): the rate guard, the order_lookup lock-down ──
def _rate_row56(days_ago: int, usd="83.000000", fetched_min_ago: int = 0) -> int:
    """An exchange_rates row (owner) dated `days_ago` days before today by the UTC transaction clock, which is what
    0056's guard measures freshness against, fetched `fetched_min_ago` minutes ago (what supersession is measured
    by); returns its id (the test deletes exactly these rows by id). Rows get increasing ids in call order."""
    with _owner() as conn:
        return conn.execute(
            "INSERT INTO public.exchange_rates (fetched_at, rate_date, source, usd, eur, gbp, aed, aud, cad, php) "
            "VALUES (now() - make_interval(mins => %s), (now() AT TIME ZONE 'UTC')::date - %s, 'owner_override', "
            "%s, 90, 105, 22.6, 55, 61, 1.5) RETURNING id",
            (fetched_min_ago, days_ago, Decimal(usd))).fetchone()[0]


def _newest_rate56():
    with _owner() as conn:
        return conn.execute("SELECT max(id) FROM public.exchange_rates").fetchone()[0]


def _clean56(rate_ids=()) -> None:
    """Owner: remove everything the 0056 rate test wrote, in FK order (donations reference exchange_rates): its
    pending, never-credited donations, its creator, then exactly the rate rows it inserted (by id)."""
    with _owner() as conn, conn.transaction():
        conn.execute("DELETE FROM public.donations WHERE streamer_id IN "
                     "(SELECT id FROM public.streamers WHERE streamer_slug = 'migtest56')")
        conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest56'")
        if rate_ids:
            conn.execute("DELETE FROM public.exchange_rates WHERE id = ANY(%s)", (list(rate_ids),))
            # from 0065 each owner_override row is audited; 0065's downgrade refuses while such alerts exist
            conn.execute("DELETE FROM public.system_alerts WHERE source = 'exchange_rates' "
                         "AND context->>'rate_id' = ANY(%s)", ([str(r) for r in rate_ids],))


def _ins56(conn, sid, n, **over):
    """Attempt a pending donation INSERT as the connection's role (the 0056 rate guard fires here). Like the API it
    names no created_at (the column default); a case may pass one to show the guard ignores it."""
    cols = {"streamer_id": sid, "order_id": f"migtest56-{n}", "payment_provider": "razorpay",
            "provider_order_id": f"order_MIG56{n}", "payment_account": "primary", "donor_name": "D56",
            "amount": Decimal("100.00"), "currency": "INR", "amount_inr": Decimal("100.00"),
            "payment_status": "pending", "moderation_status": "pending", "status_token_hash": "c" * 64,
            "exchange_rate_inr": None, "exchange_rate_id": None}
    cols.update(over)
    conn.execute(f"INSERT INTO public.donations ({', '.join(cols)}) "
                 f"VALUES ({', '.join('%(' + k + ')s' for k in cols)})", cols)


def test_0056_rate_fresh_days_matches_the_checkout_constant():
    """The 7-day freshness bound is one shared value: migration 0056's guard SQL and app.public.exchange_rates agree."""
    import importlib.util
    from app.public.exchange_rates import RATE_FRESH_DAYS, RATE_SUPERSEDE_GRACE_MINUTES
    spec = importlib.util.spec_from_file_location(
        "m0056", DATABASE / "migrations" / "versions" / "0056_order_lookup_redirect.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    assert m.RATE_FRESH_DAYS == RATE_FRESH_DAYS == 7
    assert m.RATE_SUPERSEDE_GRACE_MINUTES == RATE_SUPERSEDE_GRACE_MINUTES == 10
    assert (f"n.fetched_at < pg_catalog.now() - interval '{RATE_SUPERSEDE_GRACE_MINUTES} minutes'" in m.GUARD_NEW
            and "WHERE n.id > er.id" in m.GUARD_NEW)  # superseded = a newer row by id, the order checkout reads
    # the guard measures freshness by the UTC transaction clock with the shared value, never by the caller's
    # created_at, and pins a runtime row's created_at to now()
    # the bound ends its line now (the supersede clause follows); the newline keeps it exact, as the ")" did
    assert f"AND er.rate_date >= (pg_catalog.now() AT TIME ZONE 'UTC')::date - {RATE_FRESH_DAYS}\n" in m.GUARD_NEW
    assert "NEW.created_at::date" not in m.GUARD_NEW and "NEW.created_at := pg_catalog.now();" in m.GUARD_NEW


def test_0056_runtime_insert_binds_amount_inr_to_a_fresh_fetched_rate(head53):
    """A runtime role may not forge amount_inr: INR credits its own amount; a non-INR donation needs a fetched
    exchange_rates row whose rate for the currency equals exchange_rate_inr and is at most 7 days old by the
    transaction clock, and is the row checkout uses (the newest, or superseded at most 10 minutes ago). A runtime
    role cannot date its own row either: created_at is forced to now(), so backdating it to match a stale (or
    historically high) rate row changes nothing."""
    newest_before, rate_ids = _newest_rate56(), []
    _clean56()  # nothing left over from an interrupted run
    try:
        sid = _creator53("migtest56")
        # in id order: (rate_date days ago, USD rate, fetched minutes ago)
        for days_ago, rate, fetched in ((30, "120.000000", 90),  # high: a historical, far better rate (the attack)
                                        (0, "83.000000", 60),    # superseded: row 3 replaced it 11 minutes ago
                                        (0, "83.000000", 11),    # graced: row 4 replaced it only 5 minutes ago
                                        (0, "83.000000", 5),     # recent
                                        (7, "83.000000", 0),     # edge: exactly at the 7-day bound
                                        (8, "83.000000", 0),     # stale: one day past it
                                        (0, "83.000000", 0)):    # fresh: the newest, what checkout reads now
            rate_ids.append(_rate_row56(days_ago, usd=rate, fetched_min_ago=fetched))
        high, superseded, graced, recent, edge, stale, fresh = rate_ids
        with _owner() as conn:
            stale_day, high_day = (conn.execute("SELECT rate_date FROM public.exchange_rates WHERE id = %s",
                                                (i,)).fetchone()[0] for i in (stale, high))
        usd = dict(currency="USD", exchange_rate_inr=Decimal("83.000000"), amount_inr=Decimal("8300.00"))
        with _as("hyperchat_app") as conn:
            conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE")
            refused = [
                dict(n="inr-bad", currency="INR", amount=Decimal("100.00"), amount_inr=Decimal("50.00")),  # INR !=
                dict(n="usd-noid", currency="USD", amount_inr=Decimal("8300.00")),                         # no rate id
                dict(n="usd-forged", currency="USD", exchange_rate_inr=Decimal("1000.000000"),             # forged
                     exchange_rate_id=fresh, amount_inr=Decimal("100000.00")),
                dict(usd, n="usd-stale", exchange_rate_id=stale),                                           # stale row
                # a real, fresh-dated row that checkout stopped using more than 10 minutes ago
                dict(usd, n="usd-superseded", exchange_rate_id=superseded),
                # backdating created_at to the stale row's own day does not make that row fresh
                dict(usd, n="usd-backdated", exchange_rate_id=stale, created_at=f"{stale_day} 12:00:00+00"),
                # the attack itself: pair a 30-day-old, higher real rate with a created_at backdated to its day
                dict(n="usd-high", currency="USD", exchange_rate_id=high, exchange_rate_inr=Decimal("120.000000"),
                     amount_inr=Decimal("12000.00"), created_at=f"{high_day} 12:00:00+00"),
            ]
            for over in refused:
                with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction(force_rollback=True):
                    _ins56(conn, sid, **over)
            # the legitimate cases pass: INR 1:1, the newest rate, rows superseded within the 10-minute grace
            # (a fetch landing between checkout's read and its INSERT), a rate exactly at the 7-day bound
            _ins56(conn, sid, n="inr-ok", currency="INR", amount=Decimal("100.00"), amount_inr=Decimal("100.00"))
            _ins56(conn, sid, **dict(usd, n="usd-ok", exchange_rate_id=fresh))
            _ins56(conn, sid, **dict(usd, n="usd-graced", exchange_rate_id=graced))
            _ins56(conn, sid, **dict(usd, n="usd-recent", exchange_rate_id=recent))
            _ins56(conn, sid, **dict(usd, n="usd-edge", exchange_rate_id=edge))
            # a backdated created_at is accepted but replaced by the transaction clock
            _ins56(conn, sid, n="inr-backdated", created_at="2001-06-01 12:00:00+00")
        with _owner() as conn:
            dated_now = dict(conn.execute("SELECT order_id, created_at > now() - interval '5 minutes' "
                                          "FROM public.donations WHERE streamer_id = %s", (sid,)).fetchall())
        assert dated_now == {f"migtest56-{n}": True for n in
                             ("inr-ok", "usd-ok", "usd-graced", "usd-recent", "usd-edge", "inr-backdated")}
    finally:
        _clean56(rate_ids)
    with _owner() as conn:  # the shared scratch database is exactly as it was (later suites need it so)
        assert conn.execute("SELECT (SELECT count(*) FROM public.streamers WHERE streamer_slug = 'migtest56') + "
                            "(SELECT count(*) FROM public.donations WHERE order_id LIKE 'migtest56%%') + "
                            "(SELECT count(*) FROM public.exchange_rates WHERE id = ANY(%s))",
                            (rate_ids,)).fetchone()[0] == 0
    assert _newest_rate56() == newest_before  # exchange_rates' newest row is the one that was newest before


def test_0056_order_lookup_is_locked_down_but_retention_still_works(head53):
    """order_lookup: a runtime role cannot UPDATE (repoint) a row, nor DELETE a fresh one; maintenance's 30-day
    retention delete still works."""
    did, order, rzp = _pending53("olredir")  # a donation and its fresh order_lookup row, as owner
    with _as("hyperchat_app") as conn:
        conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE")
        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction(force_rollback=True):
            conn.execute("UPDATE public.order_lookup SET donation_id = %s WHERE razorpay_order_id = %s", (did, rzp))
        with pytest.raises(psycopg.errors.InsufficientPrivilege) as caught, conn.transaction(force_rollback=True):
            conn.execute("DELETE FROM public.order_lookup WHERE razorpay_order_id = %s", (rzp,))
        assert "30 days" in str(caught.value)
    with _owner() as conn:  # age the row past the retention window
        conn.execute("UPDATE public.order_lookup SET created_at = now() - interval '31 days' "
                     "WHERE razorpay_order_id = %s", (rzp,))
    with _as("hyperchat_app") as conn:  # now the runtime role (maintenance) may delete it
        conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE")
        conn.execute("DELETE FROM public.order_lookup WHERE razorpay_order_id = %s", (rzp,))
    with _owner() as conn:
        assert conn.execute("SELECT count(*) FROM public.order_lookup WHERE razorpay_order_id = %s",
                            (rzp,)).fetchone()[0] == 0


def test_0056_a_repointed_order_lookup_row_has_no_effect_on_recovery(head53):
    """payment_recover_captured resolves the donation by its own order_id and checks the provider order both ways
    (0053), never through order_lookup, so a repointed lookup row cannot redirect a recovery. Pinned here so a later
    change cannot silently reintroduce Strix finding 5 on this path."""
    did_a, order_a, rzp_a = _pending53("rlA", age_minutes=20)
    did_b, order_b, _ = _pending53("rlB", age_minutes=20)
    with _owner() as conn:  # a repoint as one could have happened before 0056: A's real order now points at B
        conn.execute("UPDATE public.order_lookup SET donation_id = %s WHERE razorpay_order_id = %s", (did_b, rzp_a))
    got = _recover53(order_a, _evidence53(rzp_a, "pay_MIG56rl"))
    assert got["result"] == "recovered", got
    assert _d53(order_a)[:2] == ("success", "pay_MIG56rl")  # A, by its own order_id
    assert _d53(order_b)[:2] == ("pending", None)  # B, which the repointed lookup row names, is untouched


# ── 0057: the webhook outcome vocabulary (FU-1) and the second-capture refund alert (F8) ──
RECEIVE_OUTCOMES_57 = {"completed", "failed", "already_paid", "already_failed", "ignored", "no_order", "unknown_order",
                       "account_mismatch", "amount_mismatch", "currency_mismatch", "payment_mismatch",
                       "payment_not_found", "integrity_recorded", "integrity_unknown_payment", "integrity_mismatch",
                       "order_mismatch"}


def _assigned_literals57(src: str, variable: str) -> set:
    """Every string literal a PL/pgSQL body can assign to `variable`: its declared default, a literal right after
    :=, THEN or ELSE in an assignment, and the IN list guarding `THEN v_check` (the mismatch codes it passes through)."""
    out = set(re.findall(rf"\b{variable}\s+text\s*:=\s*'(\w+)'", src))
    for expr in re.findall(rf"\b{variable}\s*:=\s*(.*?);", src, re.S):
        out |= set(re.findall(r"(?:^|\bTHEN|\bELSE)\s*'(\w+)'", expr.strip()))
        for listed in re.findall(r"\bIN\s*\(([^)]*)\)\s*THEN\s+v_check\b", expr):
            out |= set(re.findall(r"'(\w+)'", listed))
    return out


def _refused_by_checks57(conn, table: str, columns: tuple, rows) -> list:
    """The rows (values of `columns`) that the live CHECK constraints of public.<table> on those columns only refuse:
    each such constraint is copied, as pg_get_constraintdef renders it, onto a temporary table of just those columns."""
    defs = [d for (d,) in conn.execute(
        "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c WHERE c.conrelid = %s::regclass AND c.contype = 'c' "
        "AND c.conkey <@ (SELECT array_agg(a.attnum) FROM pg_attribute a WHERE a.attrelid = c.conrelid "
        "AND a.attname = ANY(%s))", (f"public.{table}", list(columns))).fetchall()]
    assert defs, table
    refused = []
    with conn.transaction(force_rollback=True):
        conn.execute(f"CREATE TEMP TABLE t57 ({', '.join(c + ' text' for c in columns)})")
        for d in defs:
            conn.execute(f"ALTER TABLE t57 ADD {d}")
        for row in rows:
            try:
                with conn.transaction():
                    conn.execute(f"INSERT INTO t57 VALUES ({', '.join(['%s'] * len(columns))})", row)
            except psycopg.errors.CheckViolation:
                refused.append(row)
    return refused


def test_0057_every_outcome_the_definers_write_is_accepted_by_its_check(monkeypatch):
    """The class guard FU-1 lacked: every outcome value razorpay_webhook_receive can write (read from its live
    source) is accepted by payment_webhook_events' live CHECK, and every result / refusal payment_recover_captured
    can write by payment_recovery_events' CHECKs. A new outcome added to a definer without widening the CHECK fails
    here instead of rolling back that webhook in production (0056's order_mismatch did)."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    command.upgrade(_cfg(), "head")
    with _owner() as conn:
        src = dict(conn.execute("SELECT proname::text, prosrc FROM pg_proc WHERE oid IN (%s::regprocedure, "
                                "%s::regprocedure)", (RECEIVE_53, RECOVER_53)).fetchall())
        outcomes = _assigned_literals57(src["razorpay_webhook_receive"], "v_outcome") | _assigned_literals57(
            src["razorpay_webhook_receive"], "v_result")
        attempts = conn.execute("SELECT to_regprocedure('public.donation_intent_sibling_paid(uuid)') IS NOT NULL"
                                ).fetchone()[0]  # 0076 (W1): a capture whose sibling attempt is already paid
        assert outcomes == RECEIVE_OUTCOMES_57 | ({"duplicate_intent_capture"} if attempts else set())  # inventory
        assert _refused_by_checks57(conn, "payment_webhook_events", ("outcome",),
                                    [(o,) for o in sorted(outcomes)]) == []
        assert _refused_by_checks57(conn, "payment_webhook_events", ("outcome",), [("not_an_outcome",)]) == [
            ("not_an_outcome",)]  # the copied CHECK is live
        results = _assigned_literals57(src["payment_recover_captured"], "v_result")
        refusals = _assigned_literals57(src["payment_recover_captured"], "v_refusal")
        assert results == {"recovered", "already_paid", "refused"} and {"not_found", "order_mismatch",
                                                                        "rate_limited"} <= refusals
        rows = [(r, None) for r in sorted(results - {"refused"})] + [("refused", c) for c in sorted(refusals)]
        assert _refused_by_checks57(conn, "payment_recovery_events", ("result", "refusal"), rows) == []


def test_0058_every_outcome_the_stripe_definer_writes_is_accepted_by_its_check(monkeypatch):
    """0057's class guard, extended to 0058's stripe_webhook_receive (read from its live source): every v_outcome /
    v_result literal, plus the mismatch codes it copies from v_check, is accepted by payment_webhook_events' live
    outcome CHECK, so no signed Stripe event can roll back its own record. 0058 adds no outcome value."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    command.upgrade(_cfg(), "head")
    with _owner() as conn:
        (src,) = conn.execute("SELECT prosrc FROM pg_proc WHERE oid = 'public.stripe_webhook_receive(bytea, text, "
                              "timestamp with time zone, jsonb)'::regprocedure").fetchone()
        checks = _assigned_literals57(src, "v_check")
        outcomes = (_assigned_literals57(src, "v_outcome") | _assigned_literals57(src, "v_result")
                    | (checks - {"captured", "failed"}))
        stage_a = conn.execute("SELECT to_regprocedure('public.stripe_integrity_parse(bytea)') IS NOT NULL"
                               ).fetchone()[0]  # Stripe reversals stage A: the refund / dispute branch's outcomes
        assert outcomes == {"completed", "failed", "already_paid", "already_failed", "ignored", "no_order",
                            "unknown_order", "account_mismatch", "payment_mismatch", "amount_mismatch",
                            "currency_mismatch"} | ({"integrity_recorded", "integrity_mismatch",
                                                     "integrity_unknown_payment", "integrity_pending"}
                                                    if stage_a else set()) | (  # the inventory: reviewed here
            {"duplicate_intent_capture"} if conn.execute(  # 0076 (W1): a capture whose sibling attempt is paid
                "SELECT to_regprocedure('public.donation_intent_sibling_paid(uuid)') IS NOT NULL").fetchone()[0]
            else set())
        assert _refused_by_checks57(conn, "payment_webhook_events", ("outcome",),
                                    [(o,) for o in sorted(outcomes)]) == []


@pytest.mark.parametrize("evidence", ["secret", "donation", "event"])
def test_0058_downgrade_refuses_while_stripe_evidence_exists(monkeypatch, evidence):
    """0058's downgrade stops, changing nothing, while a Stripe webhook secret, a Stripe donation or a signed Stripe
    webhook event exists (the CHECKs it would restore have no room for them). Head-agnostic: later heads are stepped
    down first; once the evidence is gone the round trip works."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0058")
    assert _version() == "0058"
    did, order, _ = _pending53(f"st58{evidence}")
    with _owner() as conn:
        conn.execute("SELECT set_config('hyperchat.operator', 'migtest58', false)")
        if evidence == "secret":
            conn.execute("INSERT INTO public.stripe_webhook_secrets (account, slot, secret, environment, created_by) "
                         "VALUES ('stripe', 'current', %s, 'test', 'migtest58')", ("wh" + "sec_" + "TESTONLY" * 3,))
        elif evidence == "donation":
            conn.execute("DELETE FROM public.order_lookup WHERE donation_id = %s", (did,))
            conn.execute("UPDATE public.donations SET payment_provider = 'stripe', payment_account = 'stripe', "
                         "provider_order_id = 'cs_test_MIG58' WHERE id = %s", (did,))
        else:
            conn.execute("INSERT INTO public.payment_webhook_events (provider, event_id, event_type, account, outcome, "
                         "received_at, body_sha256, signed_account) VALUES ('stripe', 'evt_MIG58', "
                         "'checkout.session.expired', 'stripe', 'ignored', now(), sha256('mig58'), 'stripe')")
    try:
        with pytest.raises(Exception, match="downgrade of 0058 stopped"):
            command.downgrade(cfg, "0057")
        assert _version() == "0058"  # refused, nothing changed
    finally:
        with _owner() as conn, conn.transaction():
            conn.execute("SELECT set_config('hyperchat.operator', 'migtest58', true)")
            conn.execute("DELETE FROM public.stripe_webhook_secrets")
            conn.execute("ALTER TABLE public.payment_webhook_events DISABLE TRIGGER payment_webhook_events_guard")
            conn.execute("DELETE FROM public.payment_webhook_events WHERE event_id = 'evt_MIG58'")
            conn.execute("ALTER TABLE public.payment_webhook_events ENABLE TRIGGER payment_webhook_events_guard")
            conn.execute("DELETE FROM public.order_lookup WHERE donation_id = %s", (did,))
            conn.execute("DELETE FROM public.donations WHERE id = %s", (did,))
    command.downgrade(cfg, "0057")
    assert _version() == "0057"
    command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0059: no runtime role deletes a donation (the order_lookup cascade bypass of 0056's guard) ──
RUNTIME_59 = ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
              "hyperchat_readonly", "hyperchat_payrecovery", "hyperchat_paymonitor", "hyperchat_alertdelivery",
              "public")


def _donations_rights59() -> tuple:
    """(relacl of donations, {(role, privilege)} of every runtime role and PUBLIC holding DELETE or TRUNCATE)."""
    with _owner() as conn:
        acl = conn.execute("SELECT relacl::text FROM pg_class WHERE oid = 'public.donations'::regclass").fetchone()[0]
        held = {(r, p) for r in RUNTIME_59 for p in ("DELETE", "TRUNCATE") if conn.execute(
            "SELECT has_table_privilege(%s, 'public.donations', %s)", (r, p)).fetchone()[0]}
    return acl, held


def test_0059_no_runtime_role_holds_delete_or_truncate_on_donations_and_the_downgrade_restores_0058(monkeypatch):
    """0059 revokes DELETE (app, worker: 0007) and TRUNCATE (held by none) on donations from every runtime role and
    PUBLIC; its downgrade restores 0058's ACL exactly. Head-agnostic: steps to 0058 and 0059 explicitly."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, "0058")
        acl58, held58 = _donations_rights59()
        assert held58 == {("hyperchat_app", "DELETE"), ("hyperchat_worker", "DELETE")}
        command.upgrade(cfg, "0059")
        acl59, held59 = _donations_rights59()
        assert held59 == set() and acl59 != acl58
        command.downgrade(cfg, "0058")
        assert _donations_rights59() == (acl58, held58)  # the exact previous grants
        command.upgrade(cfg, "0059")
        assert _donations_rights59() == (acl59, held59)
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def _rebind59(role: str, gateway: str, n: str) -> tuple:
    """The bypass: as `role`, delete a pending checkout donation (A), which cascades its order_lookup row away as the
    owner (past 0056's guard); then, as the app, insert a donation (C: another donor) for A's own order or session and
    a fresh order_lookup row binding it to C. Returns (A's id, A's order or session, C's id or None)."""
    did, order, rzp = _pending53(f"rb{n}")
    ref = rzp if gateway == "razorpay" else f"cs_test_MIG59{n}"
    if gateway == "stripe":  # A is a Stripe checkout: its session id is the lookup key (0058)
        with _owner() as conn:
            conn.execute("UPDATE public.donations SET payment_provider = 'stripe', payment_account = 'stripe', "
                         "provider_order_id = %s WHERE id = %s", (ref, did))
            conn.execute("UPDATE public.order_lookup SET razorpay_order_id = %s WHERE donation_id = %s", (ref, did))
    with _as(role) as conn:
        conn.execute("DELETE FROM public.donations WHERE id = %s", (did,))
    account = "primary" if gateway == "razorpay" else "stripe"
    with _as("hyperchat_app") as conn, conn.transaction():
        new = conn.execute(
            "INSERT INTO public.donations (streamer_id, order_id, payment_provider, provider_order_id, payment_account, "
            "donor_name, amount, currency, amount_inr, payment_status, moderation_status, status_token_hash) "
            "VALUES (%s, %s, %s, %s, %s, 'Attacker59', 100.00, 'INR', 100.00, 'pending', 'pending', %s) RETURNING id",
            (_creator53(), f"migtest53-rbC{n}", gateway, ref, account, HASH_53)).fetchone()[0]
        conn.execute("INSERT INTO public.order_lookup (razorpay_order_id, order_id, donation_id) VALUES (%s, %s, %s)",
                     (ref, f"migtest53-rbC{n}", new))
    return did, ref, str(new)


def _lookup59(ref: str):
    with _owner() as conn:
        row = conn.execute("SELECT donation_id::text FROM public.order_lookup WHERE razorpay_order_id = %s",
                           (ref,)).fetchone()
    return row and row[0]


@pytest.mark.parametrize("gateway", ["razorpay", "stripe"])
@pytest.mark.parametrize("role", ["hyperchat_app", "hyperchat_worker"])
def test_0059_a_runtime_role_can_no_longer_delete_a_pending_donation_to_rebind_its_order(head53, role, gateway):
    """Regression (Strix run 12, Low): at 0058 a runtime role deletes a pending donation, the FK cascade removes its
    order_lookup row as the owner, and the order (Razorpay) or Checkout Session (Stripe) is re-bound to another
    donation, which the signed Razorpay capture then completes. From 0059 the DELETE fails with insufficient_privilege
    and the donation and its lookup row survive. Head-agnostic: 0058 and 0059 are stepped to explicitly."""
    cfg, n = _cfg(), f"{role[10]}{gateway[0]}"
    try:
        command.downgrade(cfg, "0058")  # the control: the bypass reproduces before the fix
        did, ref, new = _rebind59(role, gateway, n)
        assert _count53("SELECT count(*) FROM public.donations WHERE id = %s", did) == 0
        assert _lookup59(ref) == new  # re-bound to the attacker's donation
        if gateway == "razorpay":  # and the genuine signed capture completes it
            got = _receive53(_body53("payment.captured", ref, f"pay_MIG59{n}"), f"migtest53-59{n}")
            assert (got["result"], got["donation_id"]) == ("completed", new), got
        _clean53()
        _provision52()
        command.upgrade(cfg, "0059")
        did, order, rzp = _pending53(f"fx{n}")
        ref = rzp
        if gateway == "stripe":
            ref = f"cs_test_MIG59fx{n}"
            with _owner() as conn:
                conn.execute("UPDATE public.donations SET payment_provider = 'stripe', payment_account = 'stripe', "
                             "provider_order_id = %s WHERE id = %s", (ref, did))
                conn.execute("UPDATE public.order_lookup SET razorpay_order_id = %s WHERE donation_id = %s",
                             (ref, did))
        with _as(role) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM public.donations WHERE id = %s", (did,))
        assert _count53("SELECT count(*) FROM public.donations WHERE id = %s", did) == 1
        assert _lookup59(ref) == did  # still bound to its own donation
        with _as("hyperchat_app") as conn, pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute("INSERT INTO public.order_lookup (razorpay_order_id, order_id, donation_id) "
                         "VALUES (%s, %s, %s)", (ref, order, did))  # no second binding for the same order / session
    finally:
        command.upgrade(cfg, "head")


def _claim59(order: str, rzp: str, n: str):
    """As the app: the cleanup-aged lookup row of `rzp` is deleted (allowed past 30 days, 0056), then a new donation
    claims the same provider_order_id and a fresh lookup row points at it. Returns the new donation's id."""
    with _as("hyperchat_app") as conn:
        assert conn.execute("DELETE FROM public.order_lookup WHERE razorpay_order_id = %s", (rzp,)).rowcount == 1
    with _as("hyperchat_app") as conn, conn.transaction():
        new = conn.execute(
            "INSERT INTO public.donations (streamer_id, order_id, payment_provider, provider_order_id, payment_account, "
            "donor_name, amount, currency, amount_inr, payment_status, moderation_status, status_token_hash) "
            "VALUES (%s, %s, 'razorpay', %s, 'primary', 'Attacker59', 100.00, 'INR', 100.00, 'pending', 'pending', "
            "%s) RETURNING id", (_creator53(), f"migtest53-claim{n}", rzp, HASH_53)).fetchone()[0]
        conn.execute("INSERT INTO public.order_lookup (razorpay_order_id, order_id, donation_id) VALUES (%s, %s, %s)",
                     (rzp, f"migtest53-claim{n}", new))
    return str(new)


def _age_lookup59(rzp: str) -> None:
    with _owner() as conn:  # the row the daily cleanup may delete (0056: older than 30 days)
        conn.execute("UPDATE public.order_lookup SET created_at = now() - interval '31 days' "
                     "WHERE razorpay_order_id = %s", (rzp,))


def test_0059_an_old_pending_order_cannot_be_claimed_by_a_new_donation(head53):
    """Coordinator review of 0059: at 0058 a runtime role deletes an old pending order's lookup row (past 30 days, as
    the cleanup may), inserts a donation with the same provider_order_id and a lookup row for it, and the late signed
    capture completes the attacker's donation. From 0059 the claiming INSERT is refused (insufficient_privilege,
    donations_order_claim_guard), the original donation keeps the order, and after a legitimate cleanup the late
    capture still completes the ORIGINAL donation (receive's provider_order_id fallback finds exactly one). An imported
    order is protected too, and the V2 unique index binds the owner. Head-agnostic: 0058 and 0059 explicitly."""
    cfg = _cfg()
    try:
        command.downgrade(cfg, "0058")  # the control: open before the fix
        did, order, rzp = _pending53("clA", age_minutes=31 * 24 * 60)
        _age_lookup59(rzp)
        new = _claim59(order, rzp, "A")
        got = _receive53(_body53("payment.captured", rzp, "pay_MIG59clA"), "migtest53-59clA")
        assert (got["result"], got["donation_id"]) == ("completed", new), got
        assert _d53(order)[0] == "pending"  # the payer's own donation never completes
        _clean53()
        _provision52()
        command.upgrade(cfg, "0059")
        did, order, rzp = _pending53("clB", age_minutes=31 * 24 * 60)
        _age_lookup59(rzp)
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="already belongs to a donation"):
            _claim59(order, rzp, "B")
        assert _count53("SELECT count(*) FROM public.donations WHERE provider_order_id = %s", rzp) == 1
        assert _lookup59(rzp) is None  # the cleanup-style delete went through; nothing re-bound
        got = _receive53(_body53("payment.captured", rzp, "pay_MIG59clB"), "migtest53-59clB")
        assert (got["result"], got["donation_id"]) == ("completed", did), got  # positive control: the late capture
        # an imported order (legacy rows are outside the unique index) cannot be claimed by a runtime role either
        with _owner() as conn:
            conn.execute("INSERT INTO public.donations (streamer_id, order_id, payment_provider, provider_order_id, "
                         "donor_name, amount, currency, amount_inr, payment_status, moderation_status, "
                         "legacy_source_table) VALUES (%s, 'migtest53-clL', 'razorpay', 'order_MIG59legacy', 'Old', "
                         "100.00, 'INR', 100.00, 'failed', 'pending', 'legacy_table')", (_creator53(),))
        with _as("hyperchat_app") as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("INSERT INTO public.donations (streamer_id, order_id, payment_provider, provider_order_id, "
                         "payment_account, donor_name, amount, currency, amount_inr, payment_status, "
                         "moderation_status, status_token_hash) VALUES (%s, 'migtest53-clL2', 'razorpay', "
                         "'order_MIG59legacy', 'primary', 'Attacker59', 100.00, 'INR', 100.00, 'pending', 'pending', "
                         "%s)", (_creator53(), HASH_53))
        with _owner() as conn, pytest.raises(psycopg.errors.UniqueViolation):  # the owner: the V2 index
            conn.execute("INSERT INTO public.donations (streamer_id, order_id, payment_provider, provider_order_id, "
                         "payment_account, donor_name, amount, currency, amount_inr, payment_status, "
                         "moderation_status, status_token_hash) VALUES (%s, 'migtest53-clO', 'razorpay', %s, "
                         "'primary', 'Dup', 100.00, 'INR', 100.00, 'pending', 'pending', %s)",
                         (_creator53(), rzp, HASH_53))
    finally:
        command.upgrade(cfg, "head")


def test_0059_refuses_while_v2_donations_share_an_order_and_its_downgrade_drops_the_guard(monkeypatch):
    """0059's upgrade stops, changing nothing, while two V2 donations share a provider_order_id (the unique index
    would fail); legacy duplicates are allowed. The downgrade removes the guard, its function and the index."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0058")

    def objects():
        with _owner() as conn:
            return conn.execute(
                "SELECT to_regclass('public.donations_provider_order_v2_key') IS NOT NULL, "
                "to_regprocedure('public.donations_order_claim_guard()') IS NOT NULL, "
                "EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'donations_order_claim_guard')").fetchone()
    assert objects() == (False, False, False)
    sid = _creator53()
    rows = (("migtest53-dupL1", "order_MIG59dupL", "t"), ("migtest53-dupL2", "order_MIG59dupL", "t"),
            ("migtest53-dupV1", "order_MIG59dupV", None), ("migtest53-dupV2", "order_MIG59dupV", None))
    try:
        with _owner() as conn:
            for order, rzp, legacy in rows:
                conn.execute("INSERT INTO public.donations (streamer_id, order_id, payment_provider, provider_order_id, "
                             "donor_name, amount, currency, amount_inr, payment_status, moderation_status, "
                             "legacy_source_table) VALUES (%s, %s, 'razorpay', %s, 'D', 100.00, 'INR', 100.00, "
                             "'failed', 'pending', %s)", (sid, order, rzp, legacy))
        with pytest.raises(Exception, match="0059 stopped: 1 provider_order_id"):
            command.upgrade(cfg, "0059")
        assert _version() == "0058" and objects() == (False, False, False)
        with _owner() as conn:
            conn.execute("DELETE FROM public.donations WHERE order_id = 'migtest53-dupV2'")
        command.upgrade(cfg, "0059")  # the legacy duplicate stays: outside the index
        assert objects() == (True, True, True)
    finally:
        command.upgrade(cfg, "head")
        _clean53()
    assert _version() == HEAD


def test_0057_order_mismatch_and_not_a_v2_checkout_are_recorded_and_block_the_downgrade(head53):
    """A redirected capture is recorded as order_mismatch (the receive definer no longer aborts), and a recovery of a
    donation that is not a V2 checkout writes its audited not_a_v2_checkout refusal (it raised check_violation before
    0057). The downgrade then refuses: the earlier CHECKs have no room for that evidence. Once it is gone the round
    trip works: 0056's receive body and both earlier CHECKs come back, and the upgrade restores 0057's."""
    _, order_a, rzp_a = _pending53("dgA")
    did_b, order_b, _ = _pending53("dgB")
    with _owner() as conn:  # the repoint as before 0056 (owner)
        conn.execute("UPDATE public.order_lookup SET donation_id = %s WHERE razorpay_order_id = %s", (did_b, rzp_a))
    got = _receive53(_body53("payment.captured", rzp_a, "pay_MIG57dg"), "migtest53-57dg")
    assert (got["result"], got["outcome"], got["donation_id"], got["alerted"]) == (
        "order_mismatch", "order_mismatch", did_b, True)
    assert _d53(order_a)[0] == _d53(order_b)[0] == "pending"
    did_c, order_c, rzp_c = _pending53("dgC", age_minutes=20)
    with _owner() as conn:  # no payment account: not a V2 checkout
        conn.execute("UPDATE public.donations SET payment_account = NULL WHERE id = %s", (did_c,))
    got = _recover53(order_c, _evidence53(rzp_c, "pay_MIG57dc"))
    assert (got["result"], got["refusal"]) == ("refused", "not_a_v2_checkout"), got
    assert _count53("SELECT count(*) FROM public.payment_recovery_events WHERE order_id = %s AND "
                    "refusal = 'not_a_v2_checkout'", order_c) == 1 and _d53(order_c)[0] == "pending"
    cfg = _cfg()
    command.downgrade(cfg, "0057")  # the later heads first (0058 holds no Stripe row here), so 0057's refusal is tested
    assert _version() == "0057"
    with pytest.raises(Exception, match="downgrade of 0057 stopped"):
        command.downgrade(cfg, "0056")
    assert _version() == "0057"  # refused, nothing changed
    _clean53()

    def state():
        with _owner() as conn:
            return conn.execute(
                "SELECT pg_get_constraintdef(c.oid) LIKE '%%order_mismatch%%', (SELECT pg_get_constraintdef(r.oid) "
                "LIKE '%%a-z0-9_%%' FROM pg_constraint r WHERE r.conname = 'payment_recovery_events_refusal_check'), "
                "(SELECT md5(prosrc) FROM pg_proc WHERE oid = %s::regprocedure) FROM pg_constraint c "
                "WHERE c.conname = 'payment_webhook_events_outcome_check'", (RECEIVE_53,)).fetchone()
    try:
        command.downgrade(cfg, "0056")
        assert state() == (False, False, "e29f554da325dad91f9e1ff54b3e421a")  # 0056's pin (verify.HEAD_DELTAS["0056"])
        command.upgrade(cfg, "0057")  # head-agnostic: a later head may re-create the receive body (0066 does)
        assert state() == (True, True, "65f7731225e6eddd8c432bd9a7d1679b")
    finally:
        command.upgrade(cfg, "head")


# ── 0060 (T37): recovery writes its realtime and job follow-ups through 0054's realtime_emit / job_enqueue ──
PIN_RECOVER_53, PIN_RECOVER_60 = "21843971b091d74b2c8ed0d79f8b3da7", "c0e60ef5751916406bacd8a85ca7af2c"


def _recover_pin60() -> str:
    with _owner() as conn:
        return conn.execute("SELECT md5(prosrc) FROM pg_proc WHERE oid = %s::regprocedure", (RECOVER_53,)).fetchone()[0]


def _recovered60(n: str, slug: str, approval: bool, age_minutes: int = 20) -> tuple:
    """Recover one pending donation of creator `slug` (text approval switch `approval`): (result, follow-ups), the
    follow-ups normalised as the outbox and job rows this recovery wrote (ids and times stripped)."""
    sid = _creator53(slug)
    with _owner() as conn:
        conn.execute("UPDATE public.streamers SET text_approval_required = %s WHERE id = %s", (approval, sid))
    did, order, rzp = _pending53(n, age_minutes=age_minutes, slug=slug)
    got = _recover53(order, _evidence53(rzp, f"pay_MIG60{n}"))
    with _owner() as conn:
        outbox = conn.execute(
            "SELECT channel, event, subject_id = %s, facts, replace(coalesce_key, streamer_id::text, '<sid>'), "
            "max_attempts, status, attempts FROM public.realtime_outbox WHERE streamer_id = %s ORDER BY event",
            (did, sid)).fetchall()
        jobs = conn.execute(
            "SELECT kind, payload = jsonb_build_object('donation_id', %s::text), max_attempts, status, attempts, "
            "round(extract(epoch FROM available_at - created_at)) FROM public.jobs WHERE dedupe_key = %s ORDER BY kind",
            (did, did)).fetchall()
    return got["result"], {"outbox": outbox, "jobs": jobs}


def test_0060_recovery_follow_ups_equal_0053s_and_go_through_the_writers(head53):
    """T37: at 0059 (0053's inline INSERTs) and at 0060 (realtime_emit / job_enqueue) a recovery writes the same
    outbox and job rows, auto-approved and pending moderation alike; at 0060 the live body inserts into neither table
    and calls both writers. Head-agnostic: steps to 0059 and 0060 explicitly, the pins round-trip."""
    cfg = _cfg()
    seen = {}
    try:
        command.downgrade(cfg, "0059")
        assert _recover_pin60() == PIN_RECOVER_53
        seen["0059"] = (_recovered60("oa", "migtest53-t37oa", False), _recovered60("op", "migtest53-t37op", True))
        command.upgrade(cfg, "0060")
        assert _recover_pin60() == PIN_RECOVER_60
        seen["0060"] = (_recovered60("na", "migtest53-t37na", False), _recovered60("np", "migtest53-t37np", True))
        command.downgrade(cfg, "0059")
        assert _recover_pin60() == PIN_RECOVER_53
        command.upgrade(cfg, "0060")
        assert _recover_pin60() == PIN_RECOVER_60
    finally:
        command.upgrade(cfg, "head")
    assert seen["0059"] == seen["0060"]
    (auto_result, auto), (pending_result, pending) = seen["0060"]
    assert auto_result == pending_result == "recovered"
    assert [o[1] for o in auto["outbox"]] == ["goal-progress", "leaderboard-updated", "new-donation"]
    assert [(j[0], j[-1]) for j in auto["jobs"]] == [("donation_audio", 0), ("moderator_notify", 10)]
    assert [o[1] for o in pending["outbox"]] == ["new-donation"]
    assert [(j[0], j[-1]) for j in pending["jobs"]] == [("moderator_notify", 0)]
    if _version() >= "0060":  # a later head may re-render recovery again; it must keep using the writers
        with _owner() as conn:
            src = conn.execute("SELECT prosrc FROM pg_proc WHERE oid = %s::regprocedure", (RECOVER_53,)).fetchone()[0]
        assert not re.search(r"insert\s+into\s+(public\.)?(realtime_outbox|jobs)\b", src, re.I)
        assert "public.realtime_emit(" in src and "public.job_enqueue(" in src


def test_0060_the_recovery_role_writes_no_outbox_job_or_alert_row_directly(head53):
    """T37: hyperchat_payrecovery holds EXECUTE on payment_recover_captured only. A direct INSERT into the outbox,
    the jobs or the alerts, and a direct call of either writer, are refused (the definer calls them as the owner)."""
    did, _, _ = _pending53("t37r")
    sid = _creator53()
    refused = (
        ("INSERT INTO public.realtime_outbox (streamer_id, channel, event, subject_id, max_attempts) "
         "VALUES (%s::uuid, 'dashboard', 'new-donation', %s::uuid, 6)", (sid, did)),
        ("INSERT INTO public.jobs (kind, dedupe_key, payload, max_attempts) VALUES ('moderator_notify', %s, "
         "jsonb_build_object('donation_id', %s::text), 5)", (did, did)),
        ("INSERT INTO public.system_alerts (source, severity, message, context) VALUES ('payments', 'warning', "
         "'payment_recovered', '{\"kind\": \"payment_recovered\"}'::jsonb)", ()),
        ("SELECT public.realtime_emit(%s::uuid, 'new-donation', %s::uuid, '{}'::jsonb)", (sid, did)),
        ("SELECT public.job_enqueue('moderator_notify', %s, jsonb_build_object('donation_id', %s::text), 0)",
         (did, did)),
    )
    for sql, args in refused:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with _as(PAYREC_53) as conn:
                conn.execute(sql, args)
    with _owner() as conn:
        for fn in ("public.realtime_emit(uuid, text, uuid, jsonb)",
                   "public.job_enqueue(text, text, jsonb, double precision)"):
            assert conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (PAYREC_53, fn)).fetchone() == (
                False,), fn
        assert not conn.execute("SELECT count(*) FROM public.realtime_outbox WHERE subject_id = %s", (did,)).fetchone()[0]


def test_0060_the_writers_retention_rules_now_bound_a_late_recovery(head53):
    """The writers' rules apply to recovery as to a late webhook: a donation created 7 or more days ago gets no
    new-donation event (once-per-donation is provable only while the outbox keeps it), one created 30 or more days ago
    no moderator_notify job either. It is still recovered, credited, audited and alerted."""
    if _version() < "0060":
        pytest.skip("the writers' rules reach recovery from 0060")
    day = 24 * 60
    for n, days, events, jobs in (("w6", 6, ["new-donation"], ["moderator_notify"]), ("w8", 8, [], ["moderator_notify"]),
                                  ("w31", 31, [], [])):
        result, rows = _recovered60(n, f"migtest53-t37{n}", True, age_minutes=days * day)
        assert result == "recovered", n
        assert ([o[1] for o in rows["outbox"]], [j[0] for j in rows["jobs"]]) == (events, jobs), n
        assert _d53(f"migtest53-{n}")[0] == "success"
        with _owner() as conn:  # the operator's record says what retention skipped (no OBS alert, no moderator ping)
            (ctx,) = conn.execute("SELECT context FROM public.system_alerts WHERE context->>'kind' = "
                                  "'payment_recovered' AND context->>'order_id' = %s", (f"migtest53-{n}",)).fetchone()
        assert (ctx["new_donation_event"], ctx["moderator_notify"]) == (
            "written" if events else "skipped_retention", "queued" if jobs else "skipped_retention"), n


# ── 0065 (T04 F-1, owner F1-1): the exchange-rate writer under its own role, bounded and audited by the database ──
RATES_65 = "hyperchat_rates"
RECORD_65 = "public.exchange_rates_record(date, numeric, numeric, numeric, numeric, numeric, numeric, numeric)"
RECORD_CALL_65 = "SELECT public.exchange_rates_record(%s, %s, %s, %s, %s, %s, %s, %s)"
BASE_65 = tuple(map(Decimal, ("93", "102", "122", "25.3", "62", "65", "1.46")))  # usd eur gbp aed aud cad php
COLUMNS_65 = "rate_date, source, usd, eur, gbp, aed, aud, cad, php"


def _rates_writer65() -> str:
    """Who may record rates in the database as it is now: hyperchat_rates from 0065, hyperchat_app before."""
    with _owner() as conn:
        return conn.execute("SELECT CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s) AND "
                            "has_function_privilege(%s, %s, 'EXECUTE') THEN %s ELSE 'hyperchat_app' END",
                            (RATES_65, RATES_65, RECORD_65, RATES_65)).fetchone()[0]


def _module65():
    import importlib.util
    (path,) = (DATABASE / "migrations" / "versions").glob("0065_*.py")
    spec = importlib.util.spec_from_file_location("_m0065", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _clean65() -> None:
    """Scratch only: every rate row no donation references, the failed-fetch log and the exchange-rate alerts."""
    with _owner() as conn:
        conn.execute("DELETE FROM public.system_alerts WHERE source = 'exchange_rates'")
        conn.execute("DELETE FROM public.exchange_rates r WHERE NOT EXISTS "
                     "(SELECT 1 FROM public.donations d WHERE d.exchange_rate_id = r.id)")
        if conn.execute("SELECT to_regclass('public.exchange_rate_fetch_failures') IS NOT NULL").fetchone()[0]:
            conn.execute("DELETE FROM public.exchange_rate_fetch_failures")


def _rights65() -> dict:
    with _owner() as conn:
        def fn(role, sig):
            return conn.execute("SELECT to_regprocedure(%s) IS NOT NULL AND has_function_privilege(%s, %s, 'EXECUTE')",
                                (sig, role, sig)).fetchone()[0]
        return {"writer": {r: fn(r, RECORD_65) for r in ("hyperchat_app", "hyperchat_worker", RATES_65, "public")},
                "report": fn(RATES_65, "public.exchange_rates_report_failure(text)"),
                "stale": {r: fn(r, "public.exchange_rates_check_stale()") for r in (RATES_65, "hyperchat_app")},
                "select": conn.execute("SELECT has_table_privilege(%s, 'public.exchange_rates', 'SELECT')",
                                       (RATES_65,)).fetchone()[0]}


def _rec65(day, rates=BASE_65, role: str = RATES_65):
    with _as(role) as conn:
        return conn.execute(RECORD_CALL_65, (day, *rates)).fetchone()[0]


def _override65(day, rates=BASE_65) -> int:
    with _owner() as conn:
        conn.execute("SELECT set_config('hyperchat.operator', 'migtest65-owner', false)")
        return conn.execute(f"INSERT INTO public.exchange_rates ({COLUMNS_65}) VALUES (%s, 'owner_override', "
                            "%s, %s, %s, %s, %s, %s, %s) RETURNING id", (day, *rates)).fetchone()[0]


def _age65(rid: int, interval: str) -> None:
    with _owner() as conn:
        conn.execute(f"UPDATE public.exchange_rates SET fetched_at = fetched_at - interval '{interval}', "
                     f"confirmed_at = confirmed_at - interval '{interval}' WHERE id = %s", (rid,))


ALERT_RECORD_65 = "public.system_alert_record(text, text, text, jsonb)"
ALERT_RECORD_0054_PIN = "a4c636b45ea8d0808c8c5fd1b9ba4035"  # verify.py HEAD_DELTAS["0054"]


def _md5_65(signature: str) -> str:
    with _owner() as conn:
        return conn.execute("SELECT md5(prosrc) FROM pg_proc WHERE oid = %s::regprocedure", (signature,)).fetchone()[0]


def _alerts65() -> list:
    with _owner() as conn:
        return conn.execute("SELECT context->>'kind', message FROM public.system_alerts WHERE source = "
                            "'exchange_rates' ORDER BY created_at").fetchall()


def _versions65() -> int:
    with _owner() as conn:
        return conn.execute("SELECT count(*) FROM public.exchange_rates").fetchone()[0]


def test_0065_the_rate_writer_is_hyperchat_rates_alone_and_the_downgrade_restores_the_previous_head(monkeypatch):
    """F-1 (requirement: a dedicated role; the API and worker lose the writer): from 0065 only hyperchat_rates may
    record rates and report failed fetches; the stale check is also the worker's (hyperchat_app); the role reads the
    rates and nothing else. The downgrade hands the writer back to hyperchat_app with 0052's body. Head-agnostic:
    steps to 0065's own down_revision and to 0065 explicitly."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg, prev = _cfg(), _module65().down_revision
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, prev)
        before = _rights65()
        assert before["writer"] == {"hyperchat_app": True, "hyperchat_worker": False, RATES_65: False, "public": False}
        assert not before["report"] and not any(before["stale"].values()) and not before["select"]
        with _owner() as conn:
            body = conn.execute("SELECT md5(prosrc) FROM pg_proc WHERE oid = %s::regprocedure", (RECORD_65,)).fetchone()
        assert _md5_65(ALERT_RECORD_65) == ALERT_RECORD_0054_PIN  # 0054's runtime alert writer
        command.upgrade(cfg, "0065")
        assert _md5_65(ALERT_RECORD_65) != ALERT_RECORD_0054_PIN  # re-created without the old fetcher kinds
        assert _rights65() == {"writer": {"hyperchat_app": False, "hyperchat_worker": False, RATES_65: True,
                                          "public": False}, "report": True,
                               "stale": {RATES_65: True, "hyperchat_app": True}, "select": True}
        # the downgrade refuses while a protected exchange-rate alert exists, changing nothing
        with _owner() as conn:
            conn.execute("SELECT public.exchange_rates_alert('exchange_rates_refused', 'migtest65', '{}'::jsonb, false)")
        with pytest.raises(Exception, match="0065 downgrade refused"):
            command.downgrade(cfg, prev)
        assert _version() == "0065" and _rights65()["writer"][RATES_65]
        _clean65()
        command.downgrade(cfg, prev)
        assert _rights65() == before
        assert _md5_65(ALERT_RECORD_65) == ALERT_RECORD_0054_PIN  # 0054's exact body again
        with _owner() as conn:
            assert conn.execute("SELECT md5(prosrc) FROM pg_proc WHERE oid = %s::regprocedure",
                                (RECORD_65,)).fetchone() == body  # 0052's body again
        command.upgrade(cfg, "0065")
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def test_0065_the_owners_requirements_reference_bounds_dates_republication_and_protected_alerts(monkeypatch):
    """Owner F1-1 (2026-12-03), at the database:
    req 4  the reference: none on an empty table (refused, no_reference; an audited owner override seeds it); the
           newest version fetched 7+ days ago, else the oldest; an override entered after it takes its place;
    bounds 10 % against the newest version and 15 % against the reference, at the boundary (>= refuses);
    req 1  the same publication date and rates confirm the newest version (no new version, no alert); the same date
           with other rates is refused;
    req 2  future, historical (8 days) and older-than-newest publication dates refused; NaN raises;
    req 5  every refusal writes one protected exchange_rates_refused alert a day per reason, a recorded move of 5 %+
           writes exchange_rates_recorded_move, an override writes exchange_rates_owner_override."""
    from datetime import date, timedelta
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0065")
    _clean65()
    from datetime import UTC, datetime
    today = datetime.now(UTC).date()  # the function's today
    usd = lambda f, base=BASE_65: (base[0] * Decimal(f), *base[1:])  # noqa: E731
    try:
        assert _versions65() == 0
        assert _rec65(today) is None  # req 4: no reference on an empty table
        assert _alerts65() == [("exchange_rates_refused", "no_reference")]
        assert _rec65(today) is None and len(_alerts65()) == 1  # once a day per reason
        with pytest.raises(psycopg.errors.CheckViolation, match="non-finite"):
            _rec65(today, (Decimal("NaN"), *BASE_65[1:]))
        seed = _override65(today - timedelta(days=2))  # the audited first version
        assert _alerts65()[-1] == ("exchange_rates_owner_override", "owner_override")
        with _owner() as conn:
            ctx = conn.execute("SELECT context FROM public.system_alerts WHERE context->>'kind' = "
                               "'exchange_rates_owner_override'").fetchone()[0]
        assert (ctx["rate_id"], ctx["operator"], ctx["previous_id"]) == (str(seed), "migtest65-owner", None)
        # req 1: a weekend republication confirms the version, adds none, raises nothing
        with _owner() as conn:
            confirmed = conn.execute("SELECT confirmed_at FROM public.exchange_rates WHERE id = %s", (seed,)).fetchone()[0]
        assert _rec65(today - timedelta(days=2)) == seed and _versions65() == 1
        with _owner() as conn:
            assert conn.execute("SELECT confirmed_at > %s FROM public.exchange_rates WHERE id = %s",
                                (confirmed, seed)).fetchone()[0]
        n_alerts = len(_alerts65())
        refusals = ((today + timedelta(days=1), BASE_65, "future_date"),
                    (today - timedelta(days=8), BASE_65, "historical_date"),
                    (today - timedelta(days=3), BASE_65, "older_than_newest"),
                    (today - timedelta(days=2), usd("1.01"), "republished_changed"))
        for day, rates, code in refusals:
            assert _rec65(day, rates) is None, code
        assert _alerts65()[n_alerts:] == [("exchange_rates_refused", c) for *_, c in refusals]
        with pytest.raises(psycopg.errors.CheckViolation, match="20 hours"):  # a second version too soon
            _rec65(today - timedelta(days=1), usd("1.01"))
        _age65(seed, "8 days")  # now the 7-day reference
        assert _rec65(today - timedelta(days=1), usd("1.10")) is None  # 10 % against the newest: refused
        second = _rec65(today - timedelta(days=1), usd("1.09"))  # in band; 9 % against the reference: alerted
        assert second > seed and _alerts65()[-2:] == [("exchange_rates_refused", "moved_usd"),
                                                       ("exchange_rates_recorded_move", "recorded_move")]
        _age65(second, "1 day")
        assert _rec65(today, usd("1.1881")) is None  # +9 % again: 18.81 % against the reference
        assert _rec65(today, usd("1.15")) is None  # exactly 15 % against the reference: refused (>=)
        assert _alerts65()[-1] == ("exchange_rates_refused", "anchor_moved_usd")
        third = _rec65(today, usd("1.1499"))  # 14.99 %: recorded (and alerted: 5 %+)
        assert third > second
        # req 4: an owner override entered after the reference becomes the reference (a sanctioned large move)
        _age65(third, "1 day")
        big = _override65(today - timedelta(days=1), usd("1.5"))  # 50 % above the 8-day reference: owner-sanctioned
        _age65(big, "1 day")
        after = _rec65(today, usd("1.05", usd("1.5")))  # 5 % above the override: within both bounds of the override
        assert after > big and _alerts65()[-1] == ("exchange_rates_recorded_move", "recorded_move")
        with _owner() as conn:
            assert conn.execute("SELECT context->>'reference_id' FROM public.system_alerts WHERE context->>'kind' = "
                                "'exchange_rates_recorded_move' ORDER BY created_at DESC LIMIT 1").fetchone()[0] == str(big)
    finally:
        _clean65()
        command.upgrade(cfg, "head")


def test_0065_concurrency_staleness_failures_and_no_runtime_role_can_forge_or_exhaust_the_protected_alerts(monkeypatch):
    """Owner F1-1 requirements 5, 6 and 9 at the database: two concurrent passes record one version (the advisory lock
    serializes them, the second confirms the first); stale rates and three failed fetches since the last confirmed one
    raise protected alerts once a day, and the worker's role may ask for the stale check (it derives the fact itself);
    no runtime role can record, report, write or forge an exchange-rate alert, and spending system_alert_record's
    hourly budget (its exchange_rates_* runtime kinds included) leaves the protected alerts untouched."""
    import threading
    from datetime import date, timedelta
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0065")
    _clean65()
    from datetime import UTC, datetime
    today = datetime.now(UTC).date()  # the function's today
    try:
        seed = _override65(today - timedelta(days=1))
        _age65(seed, "2 days")
        args = (today, *(v * Decimal("1.01") for v in BASE_65))
        first = _as(RATES_65)
        first.autocommit = False
        got: dict = {}
        try:
            rid = first.execute(RECORD_CALL_65, args).fetchone()[0]
            t = threading.Thread(target=lambda: got.update(r=_rec65(args[0], args[1:])))
            t.start()
            t.join(1.0)
            assert t.is_alive()  # waiting on the writer's advisory lock
            first.commit()
            t.join(30)
        finally:
            first.close()
        assert rid > seed and got["r"] == rid and _versions65() == 2  # one version; the second pass confirmed it
        # staleness, derived by the database (the worker's role may ask)
        with _as("hyperchat_app") as conn:
            assert conn.execute("SELECT public.exchange_rates_check_stale()").fetchone()[0] is False
        _age65(rid, "4 days")
        with _as("hyperchat_app") as conn:
            assert conn.execute("SELECT public.exchange_rates_check_stale()").fetchone()[0] is True
            assert conn.execute("SELECT public.exchange_rates_check_stale()").fetchone()[0] is False  # once a day
        # repeated failed fetches: the third since the last confirmed fetch alerts
        with _as(RATES_65) as conn:
            outs = [conn.execute("SELECT public.exchange_rates_report_failure('http_503')").fetchone()[0]
                    for _ in range(3)]
        assert outs == [False, False, True]
        assert [k for k, _ in _alerts65()][-2:] == ["exchange_rates_not_current", "exchange_rates_fetch_failing"]
        # no runtime role records, reports, writes or forges them
        for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_paymonitor", "hyperchat_alertdelivery"):
            for sql in (f"SELECT public.exchange_rates_record('{today}', 1, 1, 1, 1, 1, 1, 1)",
                        "SELECT public.exchange_rates_report_failure('x')",
                        "SELECT public.exchange_rates_alert('exchange_rates_refused', 'x', '{}'::jsonb, false)",
                        "SELECT count(*) FROM public.exchange_rate_fetch_failures"):
                with _as(role) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(sql)
        with _as(RATES_65) as conn:
            for sql in ("SELECT public.exchange_rates_alert('exchange_rates_refused', 'x', '{}'::jsonb, false)",
                        "SELECT public.system_alert_record('job_failed', 'worker', 'x', '{}'::jsonb)",
                        "SELECT count(*) FROM public.system_alerts",
                        "SELECT count(*) FROM public.exchange_rate_fetch_failures",
                        f"INSERT INTO public.exchange_rates ({COLUMNS_65}) VALUES (current_date, 'frankfurter_ecb', "
                        "1, 1, 1, 1, 1, 1, 1)"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(sql)
        with _as("hyperchat_app") as conn:
            for kind in _module65().KINDS:  # not on the runtime writer's allow-list
                with pytest.raises(psycopg.errors.InvalidParameterValue):
                    conn.execute("SELECT public.system_alert_record(%s, 'exchange_rates', 'x', '{}'::jsonb)", (kind,))
            for kind in _module65().OLD_KINDS:  # the old fetcher's kinds are off it too
                with pytest.raises(psycopg.errors.InvalidParameterValue):
                    conn.execute("SELECT public.system_alert_record(%s, 'worker', 'x', '{}'::jsonb)", (kind,))
            for _ in range(70):  # spend the runtime writer's hourly budget for a worker kind
                conn.execute("SELECT public.system_alert_record('job_failed', 'worker', 'spam', '{}'::jsonb)")
        before = len(_alerts65())
        assert _rec65(today + timedelta(days=3)) is None  # a protected refusal is still written
        assert len(_alerts65()) == before + 1 and _alerts65()[-1] == ("exchange_rates_refused", "future_date")
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.system_alerts WHERE (context->>'kind' = 'alerts_rate_limited' OR "
                         "(context->>'kind' = 'job_failed' AND message = 'spam')) AND created_at > now() - interval '1 hour'")
        _clean65()
        command.upgrade(cfg, "head")


# ── 0054: payment authenticity P5, the launch gate (SEC-03, SEC-06): ACLs exact, guards bound, round trip ──
TABLES_54 = ("realtime_outbox", "jobs", "system_alerts", "moderation_actions", "payment_monitor_runs")
FUNCTIONS_54 = {  # function -> its exact EXECUTE holders among the HyperChat roles
    "public.realtime_emit(uuid, text, uuid, jsonb)": {"hyperchat_app", "hyperchat_worker"},
    "public.job_enqueue(text, text, jsonb, double precision)": {"hyperchat_app", "hyperchat_worker"},
    "public.system_alert_record(text, text, text, jsonb)": {"hyperchat_app", "hyperchat_worker"},
    "public.realtime_outbox_purge(boolean)": {"hyperchat_app", "hyperchat_worker"},
    "public.jobs_purge(boolean)": {"hyperchat_app", "hyperchat_worker"},
    "public.donation_audio_replay(uuid, uuid, uuid, text)": {"hyperchat_app", "hyperchat_worker"},
    "public.system_alert_claim(integer, double precision)": {"hyperchat_alertdelivery"},
    "public.system_alert_delivered(uuid, text, text)": {"hyperchat_alertdelivery"},
    "public.payment_monitor_alert(text, text, text)": {"hyperchat_paymonitor"},
    "public.payment_monitor_heartbeat(boolean, integer, integer, text)": {"hyperchat_paymonitor"},
    "public.payment_launch_readiness()": {"hyperchat_app", "hyperchat_readonly"},
    "public.realtime_outbox_state_guard()": set(),
    "public.jobs_state_guard()": set(),
    "public.donations_audio_guard()": set(),
    "public.system_alert_rearm(uuid, text, text)": set(),  # owner only
}
W8_SIGNATURES = {"public.payment_monitor_alert(text, text, text)": "public.payment_monitor_alert(text, text, text, text)",
                 "public.payment_monitor_heartbeat(boolean, integer, integer, text)":
                 "public.payment_monitor_heartbeat(text, boolean, integer, integer, text, timestamp with time zone, "
                 "timestamp with time zone)"}
ROLES_54 = ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
            "hyperchat_readonly", "hyperchat_paymonitor", "hyperchat_alertdelivery", "hyperchat_payrecovery", "public")
PRIVS_54 = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")


def _rights_54() -> dict:
    """{(role, table): {table-level privileges}}, {(role, table): {column privileges beyond them}}, EXECUTE."""
    with _owner() as conn:
        table = {(r, t): {p for p in PRIVS_54 if conn.execute("SELECT has_table_privilege(%s, %s, %s)",
                                                                (r, f"public.{t}", p)).fetchone()[0]}
                 for r in ROLES_54 for t in TABLES_54}
        cols = {(r, t): {(c, p) for c, p in conn.execute(
            "SELECT a.attname::text, p FROM pg_attribute a CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE']) p "
            "WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped "
            "AND has_column_privilege(%s, a.attrelid, a.attnum, p) AND NOT has_table_privilege(%s, a.attrelid, p)",
            (f"public.{t}", r, r)).fetchall()} for r in ROLES_54 for t in (*TABLES_54, "donations")}
        def sig(f):  # 0088 (W8) replaces the two monitor definers: their new signature where it exists
            new = W8_SIGNATURES.get(f)
            return new if new and conn.execute("SELECT to_regprocedure(%s) IS NOT NULL", (new,)).fetchone()[0] else f
        execute = {f: {r for r in ROLES_54 if r != "public" and conn.execute(
            "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (r, sig(f))).fetchone()[0]} for f in FUNCTIONS_54}
        definer = {f: conn.execute("SELECT prosecdef FROM pg_proc WHERE oid = %s::regprocedure", (sig(f),)).fetchone()[0]
                   for f in FUNCTIONS_54}
    return {"table": table, "cols": cols, "execute": execute, "definer": definer}


def test_0054_acls_are_exact_for_every_role(monkeypatch):
    """Every touched table is revoked from every role first (0007's default privileges) and granted exactly: the
    runtime roles SELECT plus UPDATE of the state columns only, never INSERT / DELETE; system_alerts and the monitor's
    runs are written by the definers only; moderation_actions is append-only for the runtime roles; the monitor holds
    a column SELECT on non-PII donations columns and its two definers; the delivery role its two."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    command.upgrade(_cfg(), "head")
    got = _rights_54()
    runtime = ("hyperchat_app", "hyperchat_worker")
    for (role, table), privs in got["table"].items():
        if table == "moderation_actions":
            assert privs == ({"SELECT", "INSERT"} if role in runtime else {"SELECT"} if role == "hyperchat_readonly"
                             else set()), (role, table)
        elif table == "payment_monitor_runs":
            assert privs == ({"SELECT"} if role == "hyperchat_readonly" else set()), (role, table)
        else:
            assert privs == ({"SELECT"} if role in (*runtime, "hyperchat_readonly") else set()), (role, table)
    state = {"realtime_outbox": {"status", "attempts", "available_at", "locked_by", "locked_until", "published_at",
                                 "last_error"},
             "jobs": {"status", "attempts", "available_at", "locked_by", "locked_until", "started_at", "completed_at",
                      "last_error", "result"}}
    monitor = {"id", "provider_order_id", "provider_payment_id", "payment_status", "payment_account",
               "legacy_source_table", "created_at"}
    for (role, table), cols in got["cols"].items():
        want = set()
        if role in runtime and table in state:
            want = {(c, "UPDATE") for c in state[table]}
        if role == "hyperchat_paymonitor" and table == "donations":
            want = {(c, "SELECT") for c in monitor}
        assert cols == want, (role, table)
    assert got["execute"] == FUNCTIONS_54
    assert got["definer"] == {f: not (f.endswith("_guard()") or "system_alert_rearm" in f) for f in FUNCTIONS_54}


def _state_54():
    with _owner() as conn:
        return conn.execute("""
            SELECT to_regclass('public.payment_monitor_runs') IS NOT NULL,
                   to_regprocedure('public.realtime_emit(uuid, text, uuid, jsonb)') IS NOT NULL,
                   (SELECT count(*) FROM pg_trigger WHERE tgname IN ('realtime_outbox_state_guard', 'jobs_state_guard',
                                                                    'donations_audio_guard')),
                   (SELECT count(*) FROM pg_trigger WHERE tgname IN ('realtime_outbox_set_updated_at',
                                                                    'jobs_set_updated_at')),
                   has_table_privilege('hyperchat_app', 'public.jobs', 'INSERT'),
                   has_table_privilege('hyperchat_worker', 'public.realtime_outbox', 'DELETE'),
                   has_table_privilege('hyperchat_app', 'public.system_alerts', 'UPDATE'),
                   has_table_privilege('hyperchat_app', 'public.moderation_actions', 'DELETE')
        """).fetchone()


def test_0054_round_trip_restores_0007s_grants_and_reapplies(monkeypatch):
    """Downgrade to 0053 gives the runtime roles 0007's DML back and drops what 0054 added (the updated_at triggers
    stay); the upgrade puts every piece back, and its own self-check (the readiness function's structural part)
    passes. Run on PostgreSQL 15 and 17 by the CI jobs."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    assert _state_54() == (True, True, 3, 2, False, False, False, False)
    command.downgrade(cfg, "0053")
    try:
        assert _version() == "0053"
        assert _state_54() == (False, False, 0, 2, True, True, True, True)
    finally:
        command.upgrade(cfg, "head")
    assert _state_54() == (True, True, 3, 2, False, False, False, False)
    with _owner() as conn:
        problems = conn.execute("SELECT public.payment_launch_readiness() -> 'problems'").fetchone()[0]
    assert [p for p in problems if not p.startswith("monitor_")] == []


def test_0054_readiness_names_a_restored_runtime_write_right(monkeypatch):
    """The structural part of payment_launch_readiness (which the upgrade's self-check also runs): a write right
    granted back to a runtime role is named, by role and table."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    with _owner() as conn:
        problems = conn.execute("SELECT public.payment_launch_readiness() -> 'problems'").fetchone()[0]
        assert [p for p in problems if not p.startswith("monitor_")] == []
        conn.execute("GRANT DELETE ON public.jobs TO hyperchat_worker")
        try:
            problems = conn.execute("SELECT public.payment_launch_readiness() -> 'problems'").fetchone()[0]
            assert "write:hyperchat_worker:public.jobs" in problems
        finally:
            conn.execute("REVOKE DELETE ON public.jobs FROM hyperchat_worker")


# ── 0061 (T19): the creator display-name audit, append-only for the runtime roles ───────────────────────────────────
def _name_changes_0061() -> dict:
    """Each runtime role's privileges on streamer_name_changes (None: the table does not exist)."""
    with _owner() as conn:
        if not conn.execute("SELECT to_regclass('public.streamer_name_changes') IS NOT NULL").fetchone()[0]:
            return {}
        return {r: [p for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
                    if conn.execute("SELECT has_table_privilege(%s, 'public.streamer_name_changes', %s)",
                                    (r, p)).fetchone()[0]]
                for r in ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle",
                          "hyperchat_stepup", "hyperchat_readonly", "hyperchat_payrecovery", "hyperchat_paymonitor",
                          "hyperchat_alertdelivery")}


def test_0061_name_changes_are_append_only_and_the_downgrade_refuses_while_any_exists(monkeypatch):
    """0061 adds streamer_name_changes only: the API may SELECT and INSERT (never UPDATE, DELETE or TRUNCATE), readonly
    SELECT, every other runtime role nothing; the downgrade refuses while a row exists and otherwise drops it.
    Head-agnostic: steps to 0060 and 0061 explicitly."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    sid = None
    try:
        command.downgrade(cfg, "0060")
        assert _name_changes_0061() == {}
        command.upgrade(cfg, "0061")
        assert _name_changes_0061() == {"hyperchat_app": ["SELECT", "INSERT"], "hyperchat_worker": [],
                                        "hyperchat_auth": [], "hyperchat_lifecycle": [], "hyperchat_stepup": [],
                                        "hyperchat_readonly": ["SELECT"], "hyperchat_payrecovery": [],
                                        "hyperchat_paymonitor": [], "hyperchat_alertdelivery": []}
        with _owner() as conn:
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, razorpay_account) VALUES "
                               "('migtest-0061', 'M99', 'primary') RETURNING id::text").fetchone()[0]
        with _as("hyperchat_app") as conn:
            conn.execute("INSERT INTO public.streamer_name_changes (streamer_id, old_name, new_name, actor_user_id, "
                         "actor_via) VALUES (%s, 'M99', 'M99b', gen_random_uuid(), 'owner')", (sid,))
            for sql in ("UPDATE public.streamer_name_changes SET new_name = 'x'",
                        "DELETE FROM public.streamer_name_changes", "TRUNCATE public.streamer_name_changes"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(sql)
            for bad in (("M99", "M99"), ("M99", ""), ("M99", "x" * 101)):  # CHECKs: a real change, 1-100 characters
                with pytest.raises(psycopg.errors.CheckViolation):
                    conn.execute("INSERT INTO public.streamer_name_changes (streamer_id, old_name, new_name, "
                                 "actor_user_id, actor_via) VALUES (%s, %s, %s, gen_random_uuid(), 'owner')",
                                 (sid, *bad))
        with pytest.raises(Exception, match="downgrade of 0061 stopped"):
            command.downgrade(cfg, "0060")
        assert _version() == "0061"
        with _owner() as conn:
            conn.execute("DELETE FROM public.streamers WHERE id = %s", (sid,))  # the creator's rows cascade
            assert conn.execute("SELECT count(*) FROM public.streamer_name_changes").fetchone()[0] == 0
        sid = None
        command.downgrade(cfg, "0060")
        assert _name_changes_0061() == {}
    finally:
        if sid is not None:
            with _owner() as conn:
                conn.execute("DELETE FROM public.streamers WHERE id = %s", (sid,))
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0062, Partner Program G01: agency applications ──
AGENCY_A, AGENCY_A_DOWN = "0062", "0061"


def _agency_application(conn, email: str) -> str:
    return conn.execute(
        "INSERT INTO public.agency_applications (organization_name, organization_type, country_code, "
        "representative_name, contact_email, description, terms_version, terms_sha256) "
        "VALUES ('Mig Agency', 'agency', 'IN', 'Rep', %s, 'd', 'v1', %s) RETURNING id::text",
        (email, "a" * 64)).fetchone()[0]


def _agency_objects() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relname "
                             "IN ('agencies', 'agency_applications', 'agency_application_events')").fetchone()[0],
                conn.execute("SELECT pg_get_constraintdef(oid) LIKE '%agency.application.approve%' FROM pg_constraint "
                             "WHERE conname = 'stepup_challenges_action_check'").fetchone()[0])


def test_agency_applications_round_trip_and_the_downgrade_refuses_while_an_application_exists(monkeypatch):
    """Head-agnostic: steps to the revision before and to the agency revision explicitly."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, AGENCY_A_DOWN)
        assert _agency_objects() == (0, False)
        command.upgrade(cfg, AGENCY_A)
        assert _agency_objects() == (3, True)
        with _as("hyperchat_app") as conn:
            aid = _agency_application(conn, "mig-agency@authtest.invalid")
        with pytest.raises(Exception, match="downgrade of 0062 stopped"):
            command.downgrade(cfg, AGENCY_A_DOWN)
        assert _version() == AGENCY_A and _agency_objects() == (3, True)  # nothing changed
        with _owner() as conn:
            conn.execute("DELETE FROM public.agency_applications WHERE id = %s", (aid,))
        command.downgrade(cfg, AGENCY_A_DOWN)
        assert _agency_objects() == (0, False)
    finally:
        command.upgrade(cfg, "head")
        with _owner() as conn:
            conn.execute("DELETE FROM public.agency_applications WHERE contact_email LIKE '%@authtest.invalid'")


def test_agency_runtime_privileges_are_exact(monkeypatch, request):
    """At the agency applications revision (head-agnostic): hyperchat_app SELECT on the three tables, INSERT on the
    applicant's columns only, EXECUTE on the two definers; worker, auth, lifecycle, stepup: nothing; readonly: SELECT."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    request.addfinalizer(lambda: command.upgrade(cfg, "head"))
    command.downgrade(cfg, AGENCY_A)
    with _owner() as conn:
        rows = conn.execute("""
            SELECT r.rolname, c.relname, p.priv FROM pg_roles r
            CROSS JOIN (VALUES ('agencies'), ('agency_applications'), ('agency_application_events')) AS c(relname)
            CROSS JOIN (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('DELETE'), ('TRUNCATE')) AS p(priv)
            WHERE r.rolname LIKE 'hyperchat\\_%' AND r.rolname NOT IN ('hyperchat_owner', 'hyperchat_migrator')
              AND has_table_privilege(r.rolname, 'public.' || c.relname, p.priv)
        """).fetchall()
        insert_cols = {r[0] for r in conn.execute(
            "SELECT attname FROM pg_attribute WHERE attrelid = 'public.agency_applications'::regclass AND attnum > 0 "
            "AND has_column_privilege('hyperchat_app', attrelid, attnum, 'INSERT')")}
        execs = {r[0] for r in conn.execute(
            "SELECT r.rolname FROM pg_roles r, pg_proc f WHERE f.proname IN ('agency_application_approve', "
            "'agency_application_reject') AND has_function_privilege(r.rolname, f.oid, 'EXECUTE') "
            "AND r.rolname NOT IN ('hyperchat_owner', 'hyperchat_migrator') AND NOT r.rolsuper")}
    tables = ("agencies", "agency_applications", "agency_application_events")
    assert set(rows) == {(role, t, "SELECT") for role in ("hyperchat_app", "hyperchat_readonly") for t in tables}
    assert insert_cols == {"organization_name", "organization_type", "country_code", "representative_name",
                           "contact_email", "website", "social_links", "description", "terms_version", "terms_sha256"}
    assert execs == {"hyperchat_app"}


# ── 0063, Partner Program G02: agency accounts ──
AGENCY_B = "0063"


def _agency_b_objects() -> int:
    with _owner() as conn:
        return conn.execute("SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relname "
                            "IN ('agency_accounts', 'agency_owner_invites', 'agency_sessions')").fetchone()[0]


def test_agency_accounts_round_trip_and_the_downgrade_refuses_while_an_invitation_exists(monkeypatch):
    """Head-agnostic: steps to the agency applications revision and to the accounts revision explicitly."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, AGENCY_A)
        assert _agency_b_objects() == 0
        command.upgrade(cfg, AGENCY_B)
        assert _agency_b_objects() == 3
        with _owner() as conn:
            agency = conn.execute("INSERT INTO public.agencies (name, country_code) VALUES ('Mig B', 'IN') "
                                  "RETURNING id").fetchone()[0]
            conn.execute("INSERT INTO public.agency_owner_invites (agency_id, email, token_hash, expires_at) "
                         "VALUES (%s, 'mig-b@authtest.invalid', %s, now() + interval '1 day')", (agency, "b" * 64))
        with pytest.raises(Exception, match="downgrade of 0063 stopped"):
            command.downgrade(cfg, AGENCY_A)
        assert _version() == AGENCY_B and _agency_b_objects() == 3
        with _owner() as conn:
            conn.execute("DELETE FROM public.agency_owner_invites WHERE agency_id = %s", (agency,))
            conn.execute("DELETE FROM public.agencies WHERE id = %s", (agency,))
        command.downgrade(cfg, AGENCY_A)
        assert _agency_b_objects() == 0
    finally:
        command.upgrade(cfg, "head")


def test_agency_accounts_privileges_are_exact(monkeypatch):
    """No runtime role but hyperchat_auth writes an agency session, none inserts an account, and no role but
    hyperchat_auth can read a password, invitation token or session token hash."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    command.upgrade(_cfg(), "head")
    tables = ("agency_accounts", "agency_owner_invites", "agency_sessions")
    with _owner() as conn:
        rows = set(conn.execute("""
            SELECT r.rolname, c.relname, p.priv FROM pg_roles r
            CROSS JOIN unnest(%s::text[]) AS c(relname)
            CROSS JOIN (VALUES ('INSERT'), ('UPDATE'), ('DELETE'), ('TRUNCATE')) AS p(priv)
            WHERE r.rolname LIKE 'hyperchat\\_%%' AND r.rolname NOT IN ('hyperchat_owner', 'hyperchat_migrator')
              AND (has_table_privilege(r.rolname, 'public.' || c.relname, p.priv) OR (p.priv IN ('INSERT', 'UPDATE')
                   AND has_any_column_privilege(r.rolname, 'public.' || c.relname, p.priv)))
        """, (list(tables),)).fetchall())
        secrets = set(conn.execute("""
            SELECT r.rolname, c.rel || '.' || c.col FROM pg_roles r
            CROSS JOIN (VALUES ('agency_accounts', 'password_hash'), ('agency_owner_invites', 'token_hash'),
                               ('agency_sessions', 'token_hash'), ('agency_sessions', 'csrf_token_hash')) AS c(rel, col)
            WHERE r.rolname LIKE 'hyperchat\\_%%' AND r.rolname NOT IN ('hyperchat_owner', 'hyperchat_migrator')
              AND has_column_privilege(r.rolname, 'public.' || c.rel, c.col, 'SELECT')
        """).fetchall())
    assert rows == {("hyperchat_auth", "agency_sessions", "INSERT"), ("hyperchat_auth", "agency_sessions", "UPDATE"),
                    ("hyperchat_auth", "agency_accounts", "UPDATE")}
    # auth reads the password and session hashes it signs in with; nobody reads an owner invitation's token hash
    assert secrets == {("hyperchat_auth", c) for c in ("agency_accounts.password_hash", "agency_sessions.token_hash",
                                                        "agency_sessions.csrf_token_hash")}


# ── 0064, Partner Program G03: agency invitations ──
AGENCY_C = "0064"


def _agency_c_objects() -> int:
    with _owner() as conn:
        return conn.execute("SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relname "
                            "IN ('agency_invitations', 'agency_affiliations', 'agency_affiliation_events')").fetchone()[0]


def test_agency_invitations_round_trip_and_the_downgrade_refuses_while_an_invitation_exists(monkeypatch):
    """Head-agnostic: steps to the accounts revision and to the invitations revision explicitly."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, AGENCY_B)
        assert _agency_c_objects() == 0
        command.upgrade(cfg, AGENCY_C)
        assert _agency_c_objects() == 3
        with _owner() as conn:
            agency = conn.execute("INSERT INTO public.agencies (name, country_code) VALUES ('Mig C', 'IN') "
                                  "RETURNING id").fetchone()[0]
            account = conn.execute("INSERT INTO public.agency_accounts (agency_id, email, password_hash) VALUES "
                                   "(%s, 'mig-c@authtest.invalid', %s) RETURNING id", (agency, "h" * 40)).fetchone()[0]
            conn.execute("INSERT INTO public.agency_invitations (agency_id, email, token_hash, created_by, expires_at) "
                         "VALUES (%s, 'mig-c2@authtest.invalid', %s, %s, now() + interval '1 day')",
                         (agency, "d" * 64, account))
        with pytest.raises(Exception, match="downgrade of 0064 stopped"):
            command.downgrade(cfg, AGENCY_B)
        assert _version() == AGENCY_C and _agency_c_objects() == 3
        with _owner() as conn:
            conn.execute("DELETE FROM public.agency_invitations WHERE agency_id = %s", (agency,))
            conn.execute("DELETE FROM public.agency_accounts WHERE agency_id = %s", (agency,))
            conn.execute("DELETE FROM public.agencies WHERE id = %s", (agency,))
        command.downgrade(cfg, AGENCY_B)
        assert _agency_c_objects() == 0
    finally:
        command.upgrade(cfg, "head")


def test_agency_email_fold_and_match(monkeypatch):
    """The email half of the existing-creator check: the fold ignores case, Unicode compatibility forms, dots and
    +tags of the local part."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    command.upgrade(_cfg(), "head")
    with _owner() as conn:
        fold = lambda e: conn.execute("SELECT public.agency_email_fold(%s)", (e,)).fetchone()[0]  # noqa: E731
        assert fold(" A.Sha+agency@Example.COM ") == fold("asha@example.com") == "asha@example.com"
        assert fold("ａsha@example.com") == "asha@example.com"  # fullwidth a (NFKC)
        assert fold("asha@ex.ample.com") == "asha@ex.ample.com"  # the domain keeps its dots


# ── 0066 (Strix, owner go 2026-12-03): a refund or dispute is filed only under the donation holding its order ──
RECEIVE_0057_PIN = "65f7731225e6eddd8c432bd9a7d1679b"  # verify.HEAD_DELTAS["0057"]
LOOKUP_GUARD_66 = "public.order_lookup_insert_guard()"


def _module66():
    import importlib.util
    (path,) = (DATABASE / "migrations" / "versions").glob("0066_*.py")
    spec = importlib.util.spec_from_file_location("_m0066", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _dispute66(ref: str, payment: str, order: str, amount=10000, suffix="created") -> bytes:
    import json
    status = {"created": "open", "under_review": "under_review", "action_required": "open", "won": "won",
              "lost": "lost", "closed": "closed"}[suffix]
    return json.dumps({"event": f"payment.dispute.{suffix}", "payload": {
        "dispute": {"entity": {"id": ref, "entity": "dispute", "payment_id": payment, "amount": amount,
                               "currency": "INR", "amount_deducted": 0, "reason_code": "chargeback_fraud",
                               "respond_by": 1_800_600_000, "status": status, "phase": "chargeback",
                               "created_at": 1_800_000_000}},
        "payment": {"entity": {"id": payment, "order_id": order, "amount": amount, "currency": "INR",
                               "status": "captured"}}}, "created_at": 1_800_000_000}).encode()


def _evidence66(ref: str) -> list:
    with _owner() as conn:
        return conn.execute("SELECT donation_id::text, match_type FROM public.payment_integrity_events "
                            "WHERE provider_ref = %s", (ref,)).fetchall()


def _event66(event_id: str) -> tuple:
    with _owner() as conn:
        return conn.execute("SELECT outcome, donation_id::text FROM public.payment_webhook_events WHERE event_id = %s",
                            (event_id,)).fetchone()


def _paid66(n: str) -> tuple:
    """A paid V2 donation (completed by a signed capture): (id, razorpay order, payment id)."""
    did, _, rzp = _pending53(n)
    payment = f"pay_MIG66{n}"
    assert _receive53(_body53("payment.captured", rzp, payment), f"migtest53-66c{n}")["result"] == "completed"
    return did, rzp, payment


@pytest.mark.parametrize("kind", ("refund", "dispute"))
def test_0066_a_refund_or_dispute_names_the_donations_order_or_files_no_evidence(head53, kind):
    """(a) Matched by payment id: the donation's own order files evidence (integrity_recorded); another signed order
    is an order_mismatch with no payment_integrity_events row. Matched by order through a forged order_lookup row (the
    owner writes it here, as a row from before 0066's guard): a payment no donation holds is an order_mismatch and
    files nothing under that donation; a genuine order match still files its evidence."""
    body = (lambda ref, pay, order: _refund53(ref, pay, order)) if kind == "refund" else _dispute66
    pre = "rfnd" if kind == "refund" else "disp"
    did, rzp, payment = _paid66(f"{kind[0]}m")
    got = _receive53(body(f"{pre}_MIG53{kind[0]}ok", payment, rzp), f"migtest53-66{kind}-ok")
    assert (got["result"], got["match_type"], got["donation_id"]) == ("integrity_recorded", "payment", did)
    assert _evidence66(f"{pre}_MIG53{kind[0]}ok") == [(did, "payment")]
    got = _receive53(body(f"{pre}_MIG53{kind[0]}x", payment, "order_MIG53elsewhere66"), f"migtest53-66{kind}-x")
    assert (got["result"], got["outcome"], got.get("integrity")) == ("order_mismatch", "order_mismatch", False), got
    assert _evidence66(f"{pre}_MIG53{kind[0]}x") == []  # nothing filed under the paid donation
    assert _event66(f"migtest53-66{kind}-x") == ("order_mismatch", did)  # the event records what was attempted
    # a forged lookup (pre-0066) binds an order no donation holds to a pending donation
    victim, _, _ = _pending53(f"{kind[0]}v")
    with _owner() as conn:
        conn.execute("INSERT INTO public.order_lookup (razorpay_order_id, order_id, donation_id) "
                     "VALUES (%s, 'migtest53-forged66', %s)", (f"order_MIG53forged{kind[0]}", victim))
    got = _receive53(body(f"{pre}_MIG53{kind[0]}f", f"pay_MIG53nobody{kind[0]}", f"order_MIG53forged{kind[0]}"),
                     f"migtest53-66{kind}-f")
    assert (got["result"], got.get("integrity")) == ("order_mismatch", False), got
    assert _evidence66(f"{pre}_MIG53{kind[0]}f") == []
    # a genuine order match (the pending donation's own order, a payment not stored yet) still files evidence
    other, _, rzp_o = _pending53(f"{kind[0]}o")
    got = _receive53(body(f"{pre}_MIG53{kind[0]}o", f"pay_MIG53new{kind[0]}", rzp_o), f"migtest53-66{kind}-o")
    assert (got["result"], got["match_type"], got["donation_id"]) == ("integrity_mismatch", "order", other), got
    assert _evidence66(f"{pre}_MIG53{kind[0]}o") == [(other, "order")]


def test_0066_a_runtime_order_lookup_row_must_name_the_donation_holding_its_order(head53):
    """(b) As hyperchat_app (the only runtime role with INSERT): the checkout pair (the donation's own order and
    order_id) is accepted; an order the donation does not hold, another donation's order, or another order_id is
    refused. The owner (ETL, legacy import) is not bound by the guard."""
    sid = _creator53()

    def donation(n):
        with _owner() as conn:  # a pending V2 donation without its lookup row yet
            return str(conn.execute(
                "INSERT INTO public.donations (streamer_id, order_id, payment_provider, provider_order_id, "
                "payment_account, donor_name, amount, currency, amount_inr, payment_status, moderation_status, "
                "status_token_hash) VALUES (%s, %s, 'razorpay', %s, 'primary', 'D66', 100.00, 'INR', 100.00, "
                "'pending', 'pending', %s) RETURNING id", (sid, f"migtest53-g{n}", f"order_MIG53g{n}", HASH_53)
            ).fetchone()[0])
    a, b = donation("a"), donation("b")
    ins = "INSERT INTO public.order_lookup (razorpay_order_id, order_id, donation_id) VALUES (%s, %s, %s)"
    for row in (("order_MIG53free66", "migtest53-ga", a),  # an order no donation holds
                ("order_MIG53gb", "migtest53-ga", a),  # b's order pointed at a
                ("order_MIG53ga", "migtest53-gb", a),  # a's order with b's order_id
                ("order_MIG53ga", "migtest53-ga", b)):  # a's order and order_id, donation b
        with _as("hyperchat_app") as conn, pytest.raises(psycopg.errors.InsufficientPrivilege,
                                                         match="must name the donation that holds its order"):
            conn.execute(ins, row)
    with _as("hyperchat_app") as conn:
        conn.execute(ins, ("order_MIG53ga", "migtest53-ga", a))  # checkout's pair
    with _owner() as conn:
        conn.execute(ins, ("order_MIG53owner66", "migtest53-gb", b))  # the owner is not bound
    assert _count53("SELECT count(*) FROM public.order_lookup WHERE donation_id IN (%s, %s)", a, b) == 2


def test_0066_the_downgrade_refuses_while_its_evidence_exists_and_restores_0057(head53, monkeypatch):
    """The downgrade refuses (nothing changed) while a refund or dispute event carries order_mismatch; once it is
    gone, 0057's receive body comes back (its pin) and the guard is dropped; the upgrade restores both.
    Head-agnostic: steps to 0066 and to its own down_revision."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg, prev = _cfg(), _module66().down_revision

    def state():
        with _owner() as conn:
            return conn.execute("SELECT (SELECT md5(prosrc) FROM pg_proc WHERE oid = %s::regprocedure), "
                                "to_regprocedure(%s) IS NOT NULL, EXISTS (SELECT 1 FROM pg_trigger "
                                "WHERE tgname = 'order_lookup_insert_guard')", (RECEIVE_53, LOOKUP_GUARD_66)).fetchone()
    did, rzp, payment = _paid66("dg")
    got = _receive53(_refund53("rfnd_MIG53dg66", payment, "order_MIG53elsewheredg"), "migtest53-66dg")
    assert got["outcome"] == "order_mismatch"
    try:
        command.downgrade(cfg, "0066")
        with pytest.raises(Exception, match="0066 downgrade refused"):
            command.downgrade(cfg, prev)
        assert _version() == "0066" and state()[1:] == (True, True)
        _clean53()
        command.downgrade(cfg, prev)
        assert state() == (RECEIVE_0057_PIN, False, False)
        command.upgrade(cfg, "0066")
        assert state()[0] != RECEIVE_0057_PIN and state()[1:] == (True, True)
    finally:
        command.upgrade(cfg, "head")
        _provision52()



# ── shared ledger L1 (placeholder number until granted): new objects only, shadow, Razorpay only ──
LEDGER_FILE = next((DATABASE / "migrations" / "versions").glob("[0-9]*_ledger_foundation.py"))
LEDGER_REV = LEDGER_FILE.name[:4]
LEDGER_DOWN = re.search(r'^down_revision = "(\d{4})"', LEDGER_FILE.read_text(encoding="utf-8"), re.M).group(1)


def _ledger_state() -> tuple:
    """(both tables, the two writers, the two OD-L1 rule functions, the ledger triggers (append-only on both tables,
    the rates' no-backdate), ledger's schema USAGE, its EXECUTE on the writer)."""
    with _owner() as conn:
        return conn.execute("""
            SELECT to_regclass('public.ledger_entries') IS NOT NULL
                       AND to_regclass('public.ledger_creator_rates') IS NOT NULL,
                   to_regprocedure('public.ledger_post_donation(uuid)') IS NOT NULL
                       AND to_regprocedure('public.ledger_post_pending(integer)') IS NOT NULL,
                   to_regprocedure('public.ledger_rule_creator(bigint, integer, integer)') IS NOT NULL
                       AND to_regprocedure('public.ledger_rule_tds(bigint, integer)') IS NOT NULL,
                   (SELECT count(*) FROM pg_trigger WHERE tgname LIKE 'ledger%' AND NOT tgisinternal
                       AND tgname NOT LIKE '%\\_payout\\_fence'  -- 0097's L2 fence: counted by _export_state
                       AND tgrelid::regclass::text IN ('ledger_entries', 'ledger_creator_rates')),
                   has_schema_privilege('hyperchat_ledger', 'public', 'USAGE'),
                   to_regprocedure('public.ledger_post_donation(uuid)') IS NOT NULL
                       AND has_function_privilege('hyperchat_ledger', 'public.ledger_post_donation(uuid)', 'EXECUTE')
        """).fetchone()


def test_ledger_round_trip_and_its_self_check(monkeypatch):
    """Downgrade below the ledger drops exactly its objects and USAGE; the upgrade puts them back and its self-check
    passes. PostgreSQL 15 and 17 (both CI jobs)."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    assert _ledger_state() == (True, True, True, 5, True, True) and _fee_rate_action()
    command.downgrade(cfg, LEDGER_DOWN)
    try:
        assert _version() == LEDGER_DOWN
        assert _ledger_state() == (False, False, False, 0, False, False) and not _fee_rate_action()
    finally:
        command.upgrade(cfg, "head")
    assert _ledger_state() == (True, True, True, 5, True, True) and _fee_rate_action()


def _fee_rate_action() -> bool:
    """L-FEE-1: the step-up action CHECK admits creator.fee_rate.set (widened as 0062-0064 did)."""
    with _owner() as conn:
        return conn.execute("SELECT pg_get_constraintdef(oid) LIKE '%creator.fee_rate.set%' FROM pg_constraint "
                            "WHERE conname = 'stepup_challenges_action_check'").fetchone()[0]


def test_ledger_downgrade_refuses_while_an_entry_exists(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    with _owner() as conn:
        conn.execute("INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, "
                     "amount_minor, amount_inr_paise, provider, account, provider_payment_id, source_version, "
                     "rule_digest, fee_bp, tds_bp) VALUES (gen_random_uuid(), gen_random_uuid(), 'gross_recognized', "
                     "'gross', 'INR', 100, 100, 'razorpay', 'primary', 'pay_TESTmigration', 0, md5('t'), 1100, 0)")
    try:
        with pytest.raises(Exception, match="ledger downgrade refused"):
            command.downgrade(cfg, LEDGER_DOWN)
        assert _version() == LEDGER_REV and _ledger_state()[0]
    finally:
        with _owner() as conn, conn.transaction():
            conn.execute("ALTER TABLE public.ledger_entries DISABLE TRIGGER ledger_entries_append_only")
            conn.execute("DELETE FROM public.ledger_entries WHERE provider_payment_id = 'pay_TESTmigration'")
            conn.execute("ALTER TABLE public.ledger_entries ENABLE TRIGGER ledger_entries_append_only")
        command.upgrade(cfg, "head")


def test_ledger_ships_no_rate_and_its_downgrade_refuses_while_a_rate_exists(monkeypatch):
    """The rates table ships EMPTY (L-FEE-1 / L-TDS-1 open: every donation snapshots the 11 % / TDS 0 default); one
    owner-recorded rate row blocks the downgrade like an entry does."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    with _owner() as conn:
        assert conn.execute("SELECT count(*) FROM public.ledger_creator_rates").fetchone()[0] == 0
        sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, status, kyc_track) "
                           "VALUES ('authtest-ledger-mig', 'Ledger migration test', 'active', 'legacy') "
                           "RETURNING id").fetchone()[0]
    with _owner() as conn, conn.transaction():  # as the admin definer would (its marker), test-only
        conn.execute("SELECT set_config('hyperchat.ledger_rate_writer', 'ledger_creator_rate_set', true)")
        conn.execute("INSERT INTO public.ledger_creator_rates (streamer_id, fee_bp, tds_bp, effective_from, "
                     "previous_fee_bp, previous_tds_bp, actor_user_id, actor_email, reason) VALUES (%s, 1000, 0, "
                     "now(), 1100, 0, gen_random_uuid(), 'mig@authtest.invalid', 'test: a rate blocks downgrade')",
                     (sid,))
    try:
        with pytest.raises(Exception, match="ledger downgrade refused"):
            command.downgrade(cfg, LEDGER_DOWN)
        assert _version() == LEDGER_REV
    finally:
        with _owner() as conn, conn.transaction():
            conn.execute("ALTER TABLE public.ledger_creator_rates DISABLE TRIGGER ledger_creator_rates_append_only")
            conn.execute("DELETE FROM public.ledger_creator_rates WHERE streamer_id = %s", (sid,))
            conn.execute("ALTER TABLE public.ledger_creator_rates ENABLE TRIGGER ledger_creator_rates_append_only")
            conn.execute("DELETE FROM public.streamers WHERE id = %s", (sid,))
        command.upgrade(cfg, "head")


def test_ledger_upgrade_stops_when_the_poster_role_has_a_membership(monkeypatch):
    """The self-check: hyperchat_ledger must be a member of nothing (it would inherit nothing, NOINHERIT, but SET ROLE
    would still reach the other role's rights)."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, LEDGER_DOWN)
    admin = psycopg.connect(os.environ["HYPERCHAT_TEST_VERIFY_ADMIN"], autocommit=True)
    try:
        admin.execute("GRANT hyperchat_readonly TO hyperchat_ledger")
        with pytest.raises(Exception, match="hyperchat_ledger has a role membership"):
            command.upgrade(cfg, LEDGER_REV)
        assert _version() == LEDGER_DOWN
    finally:
        admin.execute("REVOKE hyperchat_readonly FROM hyperchat_ledger")
        admin.close()
        command.upgrade(cfg, "head")
    assert _ledger_state() == (True, True, True, 5, True, True)
# ── 0068, Partner Program: agency commission rates (reads the ledger's L-FEE-1 fee store, 0067) ──
AGENCY_D, AGENCY_D_DOWN = "0068", "0067"


def _agency_d_objects() -> tuple:
    with _owner() as conn:
        tables = conn.execute("SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relname "
                              "IN ('agency_commission_rates', 'agency_commission_policy')").fetchone()[0]
        ceiling = (conn.execute("SELECT ceiling_bp FROM public.agency_commission_policy").fetchone() if tables else None)
        return tables, ceiling


def test_agency_commission_rates_round_trip_starts_with_no_ceiling_and_refuses_its_downgrade(monkeypatch):
    """Head-agnostic: steps to the revision before and to the rates revision explicitly. The policy starts with NO
    ceiling (OD-P8 open: every rate refused); the downgrade refuses while a ceiling or any rate exists."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, AGENCY_D_DOWN)
        assert _agency_d_objects() == (0, None)
        command.upgrade(cfg, AGENCY_D)
        assert _agency_d_objects() == (2, (None,))
        with _owner() as conn:
            conn.execute("UPDATE public.agency_commission_policy SET ceiling_bp = 300")
        with pytest.raises(Exception, match="downgrade of 0068 stopped"):
            command.downgrade(cfg, AGENCY_D_DOWN)
        assert _version() == AGENCY_D
        with _owner() as conn:
            conn.execute("UPDATE public.agency_commission_policy SET ceiling_bp = NULL")
        command.downgrade(cfg, AGENCY_D_DOWN)
        assert _agency_d_objects() == (0, None)
    finally:
        command.upgrade(cfg, "head")
        with _owner() as conn:
            conn.execute("UPDATE public.agency_commission_policy SET ceiling_bp = NULL")


def test_agency_commission_rates_self_check_stops_on_a_leaked_privilege(monkeypatch):
    """0068's self-check covers every runtime role, 0065's hyperchat_rates and 0067's hyperchat_ledger included: one
    stray grant stops the migration (checked in a rolled-back transaction)."""
    import importlib.util
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    command.upgrade(_cfg(), "head")
    spec = importlib.util.spec_from_file_location(
        "m0068", DATABASE / "migrations" / "versions" / "0068_agency_commission_rates.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    assert {"hyperchat_rates", "hyperchat_ledger"} <= set(m.RUNTIME)
    with _owner() as conn:
        conn.execute(m.SELF_CHECK_SQL)  # the head as migrated passes
        for grant in ("GRANT INSERT ON public.agency_commission_rates TO hyperchat_rates",
                      "GRANT SELECT ON public.agency_commission_policy TO hyperchat_ledger",
                      f"GRANT EXECUTE ON FUNCTION {m.SET} TO hyperchat_worker"):
            conn.execute("BEGIN")
            try:
                conn.execute(grant)
                with pytest.raises(psycopg.errors.RaiseException, match="0068 stopped"):
                    conn.execute(m.SELF_CHECK_SQL)
            finally:
                conn.execute("ROLLBACK")
        conn.execute(m.SELF_CHECK_SQL)  # nothing was left behind


def test_agency_commission_rates_privileges_are_exact(monkeypatch):
    """No runtime role writes a rate or the policy; app and readonly read them; only app executes the set definer;
    the share and rate-at lookups are owner-only."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    command.upgrade(_cfg(), "head")
    with _owner() as conn:
        rows = set(conn.execute("""
            SELECT r.rolname, c.relname, p.priv FROM pg_roles r
            CROSS JOIN (VALUES ('agency_commission_rates'), ('agency_commission_policy')) AS c(relname)
            CROSS JOIN (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('DELETE'), ('TRUNCATE')) AS p(priv)
            WHERE r.rolname LIKE 'hyperchat\_%%' AND r.rolname NOT IN ('hyperchat_owner', 'hyperchat_migrator')
              AND (has_table_privilege(r.rolname, 'public.' || c.relname, p.priv)
                   OR (p.priv IN ('INSERT', 'UPDATE')
                       AND has_any_column_privilege(r.rolname, 'public.' || c.relname, p.priv)))
        """).fetchall())
        execs = set(conn.execute("""
            SELECT f.proname, r.rolname FROM pg_proc f CROSS JOIN pg_roles r
            WHERE f.proname IN ('agency_commission_rate_set', 'agency_creator_platform_share_bp',
                                'agency_commission_rate_at')
              AND r.rolname LIKE 'hyperchat\_%%' AND r.rolname NOT IN ('hyperchat_owner', 'hyperchat_migrator')
              AND has_function_privilege(r.rolname, f.oid, 'EXECUTE')
        """).fetchall())
    assert rows == {(r, t, "SELECT") for r in ("hyperchat_app", "hyperchat_readonly")
                    for t in ("agency_commission_rates", "agency_commission_policy")}
    assert execs == {("agency_commission_rate_set", "hyperchat_app")}
# ── 0069: the captured-payment monitor alerts a second capture on a paid order (F8, monitor half) ──────────────────

MONITOR_ALERT_69 = "public.payment_monitor_alert(text, text, text)"
MONITOR_ALERT_0054_PIN = "de88116266e0b32279970f8a00118dfe"  # app.payments.verify HEAD_DELTAS["0054"]
MONITOR_ALERT_0069_PIN = "d205213f42a1c7a448805b473a3f8e41"  # app.payments.verify HEAD_DELTAS["0069"]


def _module69():
    import importlib.util
    (path,) = (DATABASE / "migrations" / "versions").glob("0069_*.py")
    spec = importlib.util.spec_from_file_location("_m0069", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _monitor_alert69() -> tuple:
    """(md5(prosrc), the runtime roles that may EXECUTE it, PUBLIC may, SECURITY DEFINER, owner, proconfig)."""
    with _owner() as conn:
        return conn.execute("""
            SELECT md5(p.prosrc),
                   ARRAY(SELECT r.rolname FROM pg_roles r WHERE r.rolname LIKE 'hyperchat\_%%'
                         AND r.rolname NOT IN ('hyperchat_owner', 'hyperchat_migrator')
                         AND has_function_privilege(r.oid, p.oid, 'EXECUTE') ORDER BY 1),
                   EXISTS (SELECT 1 FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
                           WHERE a.grantee = 0),
                   p.prosecdef, p.proowner::regrole::text, p.proconfig
            FROM pg_proc p WHERE p.oid = %s::regprocedure""", (MONITOR_ALERT_69,)).fetchone()


def test_0069_the_monitor_alert_is_payment_aware_and_the_downgrade_restores_0054s_body(monkeypatch):
    """F8 (monitor half): 0069 re-creates payment_monitor_alert with one condition changed (suppressed only for the
    payment that paid a donation); owner, grants (hyperchat_paymonitor only) and search path stay 0054's. The
    downgrade loses no data and restores 0054's exact body. Head-agnostic: steps to 0069's own down_revision and to
    0069 explicitly."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg, prev = _cfg(), _module69().down_revision
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, prev)
        before = _monitor_alert69()
        assert before[0] == MONITOR_ALERT_0054_PIN
        command.upgrade(cfg, "0069")
        after = _monitor_alert69()
        assert after[0] == MONITOR_ALERT_0069_PIN and after[1:] == before[1:]
        assert after[1:] == (["hyperchat_paymonitor"], False, True, "hyperchat_owner", ["search_path=pg_catalog, pg_temp"])
        with _owner() as conn:
            src = conn.execute("SELECT prosrc FROM pg_proc WHERE oid = %s::regprocedure",
                               (MONITOR_ALERT_69,)).fetchone()[0]
        assert "x.provider_payment_id = p_payment_id AND x.payment_status = 'success'" in src
        assert "x.provider_order_id = p_order_id" not in src
        command.downgrade(cfg, prev)
        assert _monitor_alert69() == before
        command.upgrade(cfg, "0069")
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD



# ── Partner Program: termination (migration 0070) ──
AGENCY_E = "0070"


def _terminated_column() -> bool:
    with _owner() as conn:
        return conn.execute("SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' "
                            "AND table_name = 'agency_affiliations' AND column_name = 'terminated_at')").fetchone()[0]


def test_agency_termination_round_trip(monkeypatch):
    """Head-agnostic: steps to the rates revision and to the termination revision explicitly."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, AGENCY_D)
        assert not _terminated_column()
        command.upgrade(cfg, AGENCY_E)
        assert _terminated_column()
    finally:
        command.upgrade(cfg, "head")


# ── 0071: Stripe reversals stage A ──────────────────────────────────────────────────────────────────

STRIPE_A_FUNCTIONS = ("public.donation_accounting_core(uuid, bigint, text, text[], text[], text, bigint)",
                      "public.payment_accounting_revert(uuid, bigint)",
                      "public.stripe_webhook_receive(bytea, text, timestamp with time zone, jsonb)")


def _module71():
    import importlib.util
    (path,) = (DATABASE / "migrations" / "versions").glob("*_stripe_reversal_accounting.py")
    spec = importlib.util.spec_from_file_location("_m_stripe_a", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _stripe_a_state() -> dict:
    with _owner() as conn:
        return {
            "bodies": conn.execute("SELECT array_agg(md5(prosrc) || ' ' || coalesce(proconfig::text, '') "
                                   "ORDER BY oid::regprocedure::text) FROM pg_proc WHERE oid = ANY(%s::regprocedure[])",
                                   (list(STRIPE_A_FUNCTIONS),)).fetchone()[0],
            "view_acl": conn.execute("SELECT relacl::text FROM pg_class WHERE oid = "
                                     "'public.payment_integrity_current'::regclass").fetchone()[0],
            "view_columns": conn.execute("SELECT array_agg(attname ORDER BY attnum) FROM pg_attribute WHERE attrelid = "
                                         "'public.payment_integrity_current'::regclass AND attnum > 0").fetchone()[0],
            "checks": conn.execute("SELECT array_agg(conname || ':' || pg_get_constraintdef(oid) ORDER BY conname) "
                                   "FROM pg_constraint WHERE conrelid = 'public.payment_integrity_events'::regclass"
                                   ).fetchone()[0],
            "outcomes": conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = "
                                     "'payment_webhook_events_outcome_check'").fetchone()[0],
            "pending": conn.execute("SELECT to_regclass('public.payment_integrity_pending') IS NOT NULL").fetchone()[0],
            "parse": conn.execute("SELECT to_regprocedure('public.stripe_integrity_parse(bytea)') IS NOT NULL"
                                  ).fetchone()[0],
        }


def test_stripe_a_round_trip_restores_every_earlier_body_and_the_downgrade_refuses_while_stripe_evidence_exists(
        monkeypatch):
    """Stripe reversals stage A: the step down gives back the exact earlier bodies (with 0043's pg_temp search path),
    0029's view with its exact ACL, 0029's CHECKs and 0057's outcome list; the upgrade adds the parser (EXECUTE
    nobody), the pending table (readonly SELECT only) and the provider-conditional CHECKs; the downgrade refuses while
    any Stripe evidence exists. Head-agnostic: steps to the module's own down_revision and revision."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    module = _module71()
    cfg, prev, rev = _cfg(), module.down_revision, module.revision
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, prev)
        before = _stripe_a_state()
        assert not before["pending"] and not before["parse"] and "provider" not in before["view_columns"]
        assert all("pg_temp" in b for b in before["bodies"])
        command.upgrade(cfg, rev)
        after = _stripe_a_state()
        assert after["pending"] and after["parse"] and after["view_acl"] == before["view_acl"]
        assert after["view_columns"] == before["view_columns"]  # the view's columns never change
        assert after["bodies"] != before["bodies"] and all("pg_temp" in b for b in after["bodies"])
        assert "integrity_pending" in after["outcomes"] and "integrity_pending" not in before["outcomes"]
        with _owner() as conn:
            roles = [r for (r,) in conn.execute(  # every runtime role, so a role added later is covered too
                r"SELECT rolname FROM pg_roles WHERE rolname LIKE 'hyperchat\_%' "
                "AND rolname NOT IN ('hyperchat_owner', 'hyperchat_migrator') ORDER BY 1").fetchall()]
            assert {"hyperchat_app", "hyperchat_ledger", "hyperchat_readonly"} <= set(roles)
            for role in roles:
                assert conn.execute("SELECT has_function_privilege(%s, 'public.stripe_integrity_parse(bytea)', "
                                    "'EXECUTE')", (role,)).fetchone() == (False,), role
                rights = conn.execute("SELECT array_agg(p ORDER BY p) FROM unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', "
                                      "'DELETE', 'TRUNCATE']) p WHERE has_table_privilege(%s, "
                                      "'public.payment_integrity_pending', p)", (role,)).fetchone()[0]
                assert rights == (["SELECT"] if role == "hyperchat_readonly" else None), role
            # Razorpay evidence keeps 0029's rule exactly; a Stripe id on a Razorpay row is refused
            rid = conn.execute(
                "INSERT INTO public.payment_webhook_events (event_id, event_type, account, outcome, received_at, "
                "body_sha256, signed_account) VALUES ('authtest-mig70', 'refund.processed', 'primary', "
                "'integrity_unknown_payment', now(), sha256('mig70r'::bytea), 'primary') RETURNING id").fetchone()[0]
            for ref, payment in (("re_TESTmig", "pay_TESTmig"), ("rfnd_TESTmig", "pi_TESTmig")):
                with pytest.raises(psycopg.errors.CheckViolation):
                    conn.execute("INSERT INTO public.payment_integrity_events (webhook_event_id, match_type, account, "
                                 "kind, event_type, provider_ref, provider_payment_id, status, consistent, "
                                 "received_at) VALUES (%s, 'none', 'primary', 'refund', 'refund.processed', %s, %s, "
                                 "'processed', true, now())", (rid, ref, payment))
            wid = conn.execute(
                "INSERT INTO public.payment_webhook_events (provider, event_id, event_type, account, outcome, "
                "received_at, body_sha256, signed_account) VALUES ('stripe', 'evt_TESTmig70', 'refund.updated', "
                "'stripe', 'integrity_pending', now(), sha256('mig70'::bytea), 'stripe') RETURNING id").fetchone()[0]
            conn.execute("INSERT INTO public.payment_integrity_pending (webhook_event_id, kind, event_type, "
                         "provider_ref, provider_payment_id, provider_status, status, complete, received_at) VALUES "
                         "(%s, 'refund', 'refund.updated', 're_TESTmig70', 'pi_TESTmig70', 'succeeded', 'processed', "
                         "true, now())", (wid,))
            with pytest.raises(psycopg.errors.InsufficientPrivilege):  # append-only for the owner too
                conn.execute("DELETE FROM public.payment_integrity_pending WHERE webhook_event_id = %s", (wid,))
        with pytest.raises(Exception, match="downgrade of stripe reversals A stopped"):
            command.downgrade(cfg, prev)
        assert _version() == rev
        with _owner() as conn, conn.transaction():
            for table in ("payment_integrity_pending", "payment_webhook_events"):
                conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {table}_guard")
            conn.execute("DELETE FROM public.payment_integrity_pending WHERE webhook_event_id = %s", (wid,))
            conn.execute("DELETE FROM public.payment_webhook_events WHERE id IN (%s, %s)", (wid, rid))
            for table in ("payment_integrity_pending", "payment_webhook_events"):
                conn.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {table}_guard")
        command.downgrade(cfg, prev)
        assert _stripe_a_state() == before
        command.upgrade(cfg, rev)
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD



# ── shared ledger L2 (provisional number): the reversal seams, functions only ──
SEAMS_FILE = next((DATABASE / "migrations" / "versions").glob("[0-9]*_ledger_reversal_seams.py"))
SEAMS_REV = SEAMS_FILE.name[:4]
SEAMS_DOWN = re.search(r'^down_revision = "(\d{4})"', SEAMS_FILE.read_text(encoding="utf-8"), re.M).group(1)
SEAMS = ("ledger_reversal_state(uuid)", "ledger_holdback_apply(uuid, bigint)", "ledger_carry_forward(uuid, bigint)",
         "ledger_adjustment_post(uuid, bigint, text)", "ledger_settlement_record(uuid, text)")


def _seams() -> list:
    """Each seam: (exists, any non-owner role or PUBLIC may execute it)."""
    sql = r"""
        SELECT f IS NOT NULL,
               f IS NOT NULL AND (has_function_privilege('public', f, 'EXECUTE') OR EXISTS (
                   SELECT 1 FROM pg_roles r WHERE r.rolname LIKE 'hyperchat\_%%'
                       AND r.rolname NOT IN ('hyperchat_owner', 'hyperchat_migrator')
                       AND has_function_privilege(r.oid, f, 'EXECUTE')))
        FROM (SELECT to_regprocedure(%s) AS f) s
    """
    with _owner() as conn:
        return [tuple(conn.execute(sql, (f"public.{s}",)).fetchone()) for s in SEAMS]


def test_ledger_seams_round_trip_owner_only(monkeypatch):
    """The five seams exist owner-only at head; a downgrade below them drops exactly them and leaves the ledger."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    assert _seams() == [(True, False)] * 5
    command.downgrade(cfg, SEAMS_DOWN)
    try:
        assert _version() == SEAMS_DOWN and _seams() == [(False, False)] * 5
        assert _ledger_state() == (True, True, True, 5, True, True)
    finally:
        command.upgrade(cfg, "head")
    assert _seams() == [(True, False)] * 5
# ── Partner Program: commission accrual (migration 0073) ──
AGENCY_F = "0073"


def _accruals_table() -> bool:
    with _owner() as conn:
        return conn.execute("SELECT to_regclass('public.agency_commission_accruals') IS NOT NULL").fetchone()[0]


def test_agency_commission_accrual_round_trip(monkeypatch):
    """Head-agnostic: steps to the termination revision and back to the accrual revision explicitly."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, "0072")  # the step below the accrual (the ledger L2 seams)
        assert not _accruals_table()
        command.upgrade(cfg, AGENCY_F)
        assert _accruals_table()
    finally:
        command.upgrade(cfg, "head")


# ── Partner Program: invoicing (migration 0074) ──
AGENCY_G = "0074"


def _invoicing_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT to_regclass('public.agency_invoices') IS NOT NULL").fetchone()[0],
                conn.execute("SELECT pg_get_constraintdef(oid) LIKE '%agency.invoice.decide%' FROM pg_constraint "
                             "WHERE conname = 'stepup_challenges_action_check'").fetchone()[0])


def test_agency_invoicing_round_trip_and_the_downgrade_refuses_while_a_threshold_exists(monkeypatch):
    """Head-agnostic: steps to the accrual revision and back to the invoicing revision explicitly."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, AGENCY_F)
        assert _invoicing_state() == (False, False)
        command.upgrade(cfg, AGENCY_G)
        assert _invoicing_state() == (True, True)
        with _owner() as conn:  # one append-only threshold row blocks the downgrade
            admin = conn.execute("INSERT INTO public.users (email) VALUES ('migtest74-a@x.invalid') RETURNING id"
                                 ).fetchone()[0]
            agency = conn.execute("INSERT INTO public.agencies (name, country_code) VALUES "
                                  "('Invoicing migration test', 'IN') RETURNING id").fetchone()[0]
            conn.execute("INSERT INTO public.agency_invoice_thresholds (agency_id, currency, minimum_minor, set_by, "
                         "reason) VALUES (%s, 'INR', 100000, %s, 'migration test')", (agency, admin))
        with pytest.raises(Exception, match="downgrade of 0074 stopped"):
            command.downgrade(cfg, AGENCY_F)
        assert _invoicing_state() == (True, True)
    finally:
        with _owner() as conn, conn.transaction():
            conn.execute("ALTER TABLE public.agency_invoice_thresholds DISABLE TRIGGER "
                         "agency_invoice_thresholds_append_only")
            conn.execute("DELETE FROM public.agency_invoice_thresholds WHERE reason = 'migration test'")
            conn.execute("ALTER TABLE public.agency_invoice_thresholds ENABLE TRIGGER "
                         "agency_invoice_thresholds_append_only")
            conn.execute("DELETE FROM public.agencies WHERE name = 'Invoicing migration test'")
            conn.execute("DELETE FROM public.users WHERE email = 'migtest74-a@x.invalid'")
        command.upgrade(cfg, "head")


# ── Shared ledger W5: payout architecture, shadow only (migration 0075) ──
PAYOUT = "0075"


def _payout_tables() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT to_regclass('public.ledger_payout_instructions') IS NOT NULL").fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_proc WHERE proname = 'ledger_payout_shadow_build'").fetchone()[0])


def test_ledger_payout_round_trip_and_the_downgrade_refuses_while_a_non_seed_rule_exists(monkeypatch):
    """Head-agnostic: steps to the revision before 0075 and back to 0075 explicitly. The seed rows alone never block."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    before = ScriptDirectory.from_config(cfg).get_revision(PAYOUT).down_revision
    try:
        command.downgrade(cfg, before)
        assert _payout_tables() == (False, 0)
        command.upgrade(cfg, PAYOUT)
        assert _payout_tables() == (True, 1)
        with _owner() as conn:  # the 0072 seams are untouched and still refuse
            with pytest.raises(Exception, match="OD-L3 is an open owner decision"):
                conn.execute("SELECT public.ledger_carry_forward(gen_random_uuid(), 1)")
        with _owner() as conn:
            conn.execute("INSERT INTO public.ledger_payout_rules (provider, payable, requires_funds_control, "
                         "holdback_days, reserve_bp, reserve_days, effective_from, reason) VALUES ('razorpay', true, "
                         "false, 7, 0, 0, now(), 'migration test rule')")
        with pytest.raises(Exception, match="downgrade of 0075 stopped"):
            command.downgrade(cfg, before)
        assert _payout_tables() == (True, 1)
    finally:
        with _owner() as conn, conn.transaction():
            conn.execute("ALTER TABLE public.ledger_payout_rules DISABLE TRIGGER ledger_payout_rules_append_only")
            conn.execute("DELETE FROM public.ledger_payout_rules WHERE reason = 'migration test rule'")
            conn.execute("ALTER TABLE public.ledger_payout_rules ENABLE TRIGGER ledger_payout_rules_append_only")
# ── W1: donation intents and payment attempts (migration 0076) ──
ATTEMPTS = "0076"


def _attempts_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT to_regclass('public.donation_intents') IS NOT NULL").fetchone()[0],
                conn.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' AND "
                             "table_name = 'donations' AND column_name IN ('intent_id', 'attempt_finality', "
                             "'card_country')").fetchone()[0],
                conn.execute("SELECT pg_get_constraintdef(oid) LIKE '%duplicate_intent_capture%' FROM pg_constraint "
                             "WHERE conname = 'payment_webhook_events_outcome_check'").fetchone()[0])


def test_attempts_round_trip_and_the_downgrade_refuses_while_an_intent_exists(monkeypatch):
    """Head-agnostic: steps to the payout revision (W5) and back to the attempts revision explicitly; the receive
    definers' bodies come back as 0066 / 0071 left them."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")

    def bodies():
        with _owner() as conn:
            return dict(conn.execute("SELECT proname::text, md5(prosrc) FROM pg_proc WHERE pronamespace = "
                                     "'public'::regnamespace AND proname IN ('razorpay_webhook_receive', "
                                     "'stripe_webhook_receive')").fetchall())
    try:
        command.downgrade(cfg, PAYOUT)
        assert _attempts_state() == (False, 0, False)
        before = bodies()
        command.upgrade(cfg, ATTEMPTS)
        assert _attempts_state() == (True, 3, True) and bodies() != before
        with _owner() as conn:  # one intent blocks the downgrade
            streamer = conn.execute("SELECT id FROM public.streamers LIMIT 1").fetchone()
            if streamer is None:
                streamer = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) VALUES "
                                        "('migtest75', 'Migration test 75') RETURNING id").fetchone()
            conn.execute("INSERT INTO public.donation_intents (streamer_id, status_token_hash, country_source) "
                         "VALUES (%s, repeat('a', 64), 'migtest75')", streamer)
        with pytest.raises(Exception, match="downgrade of 0076 stopped"):
            command.downgrade(cfg, PAYOUT)
        with _owner() as conn:
            conn.execute("DELETE FROM public.donation_intents WHERE country_source = 'migtest75'")
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest75'")
        command.downgrade(cfg, PAYOUT)
        assert _attempts_state() == (False, 0, False) and bodies() == before
    finally:
        with _owner() as conn:
            if conn.execute("SELECT to_regclass('public.donation_intents') IS NOT NULL").fetchone()[0]:
                conn.execute("DELETE FROM public.donation_intents WHERE country_source = 'migtest75'")
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest75'")
        command.upgrade(cfg, "head")


# ── Partner Program: invoice scan (migration 0077, owner decision D2) ──
AGENCY_SCAN = "0077"


def _scan_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT to_regclass('public.agency_invoice_document_scans') IS NOT NULL").fetchone()[0],
                conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                             "WHERE conname = 'agency_invoices_document_state_check'").fetchone()[0],
                conn.execute("SELECT md5(prosrc) FROM pg_proc WHERE oid = 'public.agency_invoices_guard()'::regprocedure"
                             ).fetchone()[0],
                conn.execute("SELECT has_schema_privilege('hyperchat_invoice_scan', 'public', 'USAGE')").fetchone()[0])


def test_agency_invoice_scan_round_trip_restores_its_base_exactly(monkeypatch):
    """Head-agnostic: down to its base revision and back. The downgrade restores the base document CHECK, its guard
    body and the role's schema access exactly; the upgrade adds 'rejected' and changes the guard."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(AGENCY_SCAN).down_revision
    try:
        command.downgrade(cfg, base)
        before = _scan_state()
        assert before[0] is False and "rejected" not in before[1] and before[3] is False
        command.upgrade(cfg, AGENCY_SCAN)
        after = _scan_state()
        assert after[0] is True and "'rejected'" in after[1] and after[2] != before[2] and after[3] is True
        command.downgrade(cfg, base)
        assert _scan_state() == before
    finally:
        command.upgrade(cfg, "head")


# ── Partner Program: agency invitations wired into signups (migration 0078, CR-07, OD-P1/P2/P6) ──
AGENCY_SIGNUPS = "0078"


def _signups_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT to_regclass('public.agency_signup_context') IS NOT NULL").fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_trigger WHERE tgname = "
                             "'agency_affiliation_refused_rejects_application'").fetchone()[0],
                conn.execute("SELECT has_function_privilege('hyperchat_app', "
                             "'public.agency_invitation_redeem(text, uuid, text, text)', 'EXECUTE')").fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_proc WHERE proname IN ('agency_signup_context_set', "
                             "'agency_signup_context_agency', 'agency_invitation_agency', 'agency_signup_redeem', "
                             "'agency_affiliation_refused_rejects_application', 'signup_confirm_tokens_agency_named')")
                .fetchone()[0],
                conn.execute("SELECT count(*) FROM information_schema.columns WHERE table_name = 'signup_confirm_tokens' "
                             "AND column_name = 'agency_invite_hash'").fetchone()[0])


def test_agency_signups_round_trip_and_the_downgrade_refuses_while_a_context_exists(monkeypatch):
    """Head-agnostic: down to its base and back. The downgrade restores app's EXECUTE on the redemption and drops
    everything 0078 adds; it refuses, changing nothing, while an agency-linked application is recorded."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(AGENCY_SIGNUPS).down_revision
    try:
        command.downgrade(cfg, base)
        before = _signups_state()
        assert before == (False, 0, True, 0, 0)
        command.upgrade(cfg, AGENCY_SIGNUPS)
        assert _signups_state() == (True, 1, False, 6, 1)
        with _owner() as conn:
            sid = conn.execute("INSERT INTO public.user_signups (name, email, mobile_number) VALUES "
                               "('M', 'migtest78@example.invalid', '+91 90000 78787') RETURNING id").fetchone()[0]
            conn.execute("INSERT INTO public.agency_signup_context VALUES (%s, %s, 'v1', %s)", (sid, "a" * 64, "b" * 64))
        try:
            with pytest.raises(Exception, match="0078 downgrade refused"):
                command.downgrade(cfg, base)
            assert _signups_state() == (True, 1, False, 6, 1)
        finally:
            with _owner() as conn:
                conn.execute("DELETE FROM public.user_signups WHERE id = %s", (sid,))  # the context goes with it
        command.downgrade(cfg, base)
        assert _signups_state() == before
    finally:
        command.upgrade(cfg, "head")


# ── Partner Program: agency owner password reset (migration 0079) ──
AGENCY_RESET = "0079"


def _reset_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT to_regclass('public.agency_password_reset_tokens') IS NOT NULL").fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_proc WHERE proname IN ('agency_password_reset_issue', "
                             "'agency_password_reset_redeem')").fetchone()[0])


def test_agency_password_reset_round_trip_and_the_downgrade_refuses_while_a_link_exists(monkeypatch):
    """Head-agnostic: down to its base and back; the downgrade refuses, changing nothing, while a reset link exists."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(AGENCY_RESET).down_revision
    try:
        command.downgrade(cfg, base)
        assert _reset_state() == (False, 0)
        command.upgrade(cfg, AGENCY_RESET)
        assert _reset_state() == (True, 2)
        with _owner() as conn:
            gid = conn.execute("INSERT INTO public.agencies (name, country_code) VALUES ('Migtest Reset Agency', 'IN') RETURNING id"
                               ).fetchone()[0]
            acct = conn.execute("INSERT INTO public.agency_accounts (agency_id, email, password_hash) VALUES "
                                "(%s, 'migtest79@example.invalid', %s) RETURNING id", (gid, "x" * 40)).fetchone()[0]
            conn.execute("INSERT INTO public.agency_password_reset_tokens (account_id, token_hash, expires_at) "
                         "VALUES (%s, %s, now() + interval '1 hour')", (acct, "c" * 64))
        try:
            with pytest.raises(Exception, match="0079 downgrade refused"):
                command.downgrade(cfg, base)
            assert _reset_state() == (True, 2)
        finally:
            with _owner() as conn:
                conn.execute("DELETE FROM public.agency_accounts WHERE id = %s", (acct,))  # the link goes with it
                conn.execute("DELETE FROM public.agencies WHERE id = %s", (gid,))
        command.downgrade(cfg, base)
        assert _reset_state() == (False, 0)
    finally:
        command.upgrade(cfg, "head")


# ── Partner Program: agency suspension, reinstatement and holds (migration 0080) ──
AGENCY_HOLDS = "0080"
_REDRAWN = ("agency_close", "agency_affiliation_terminate", "agency_session_agency_open", "agency_invoice_balance",
            "agency_invoice_submit",
            "agency_invoice_decide", "agency_invoice_threshold_set", "agency_password_reset_issue",
            "agency_password_reset_redeem")


def _holds_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT count(*) FROM pg_class WHERE relname IN ('agency_for_cause_holds', "
                             "'agency_for_cause_decisions', 'agency_commission_hold_lifts', "
                             "'agency_commission_hold_lift_items')").fetchone()[0],
                conn.execute("SELECT string_agg(proname || ':' || md5(prosrc), ',' ORDER BY proname) FROM pg_proc "
                             "WHERE pronamespace = 'public'::regnamespace AND proname = ANY(%s)",
                             (list(_REDRAWN),)).fetchone()[0],
                conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                             "WHERE conname = 'agency_status_events_action_check'").fetchone()[0])


def test_agency_holds_round_trip_restores_every_redrawn_function_and_refuses_while_records_exist(monkeypatch):
    """Head-agnostic: down to its base and back. The downgrade restores the nine redrawn functions byte for byte and
    the status CHECK; it refuses, changing nothing, while a suspension event exists. The upgrade backfills a hold for a
    for-cause closure recorded before it (Q2.4)."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(AGENCY_HOLDS).down_revision
    try:
        command.downgrade(cfg, base)
        before = _holds_state()
        assert before[0] == 0 and "suspended" not in before[2]
        with _owner() as conn:  # a for-cause closure recorded before 0080
            gid = conn.execute("INSERT INTO public.agencies (name, country_code, status) VALUES "
                               "('Migtest Holds Agency', 'IN', 'closed') RETURNING id").fetchone()[0]
            uid = conn.execute("INSERT INTO public.users (email, role) VALUES ('migtest80@example.invalid', 'admin') "
                               "RETURNING id").fetchone()[0]
            conn.execute("INSERT INTO public.agency_status_events (agency_id, action, cause, previous_status, "
                         "actor_user_id, note, affiliations_terminated, invitations_revoked, sessions_revoked) VALUES "
                         "(%s, 'closed', 'for_cause', 'active', %s, 'before 0080', 0, 0, 0)", (gid, uid))
        command.upgrade(cfg, AGENCY_HOLDS)
        after = _holds_state()
        assert after[0] == 4 and after[1] != before[1] and "'suspended'" in after[2]
        with _owner() as conn:
            assert conn.execute("SELECT opened_by, affiliation_id IS NULL FROM public.agency_for_cause_holds "
                                "WHERE agency_id = %s", (gid,)).fetchall() == [("backfill", True)]
            conn.execute("INSERT INTO public.agency_status_events (agency_id, action, cause, previous_status, "
                         "actor_user_id, note, affiliations_terminated, invitations_revoked, sessions_revoked) VALUES "
                         "(%s, 'suspended', 'admin_decision', 'active', %s, 'migration test', 0, 0, 0)", (gid, uid))
        try:
            with pytest.raises(Exception, match="downgrade of 0080 stopped"):
                command.downgrade(cfg, base)
            assert _holds_state() == after
        finally:
            with _owner() as conn:
                conn.execute("ALTER TABLE public.agency_for_cause_holds DISABLE TRIGGER agency_for_cause_holds_append_only")
                conn.execute("DELETE FROM public.agency_for_cause_holds WHERE agency_id = %s", (gid,))
                conn.execute("ALTER TABLE public.agency_for_cause_holds ENABLE TRIGGER agency_for_cause_holds_append_only")
                conn.execute("DELETE FROM public.agency_status_events WHERE agency_id = %s AND action <> 'closed'",
                             (gid,))
        command.downgrade(cfg, base)
        assert _holds_state() == before
        with _owner() as conn:
            conn.execute("DELETE FROM public.agency_status_events WHERE agency_id = %s", (gid,))
            conn.execute("DELETE FROM public.agencies WHERE id = %s", (gid,))
            conn.execute("DELETE FROM public.users WHERE id = %s", (uid,))
    finally:
        command.upgrade(cfg, "head")


# ── Partner Program: agency margins (migration 0081) ──
AGENCY_MARGINS = "0081"


def _margins_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT count(*) FROM pg_class WHERE relname IN ('agency_margin_cost_inputs', "
                             "'agency_commission_loss_approvals', 'agency_commission_rate_margins')").fetchone()[0],
                conn.execute("SELECT md5(prosrc) FROM pg_proc WHERE oid = "
                             "'public.agency_commission_rate_set(uuid, uuid, integer, bigint, text)'::regprocedure"
                             ).fetchone()[0],
                conn.execute("SELECT ceiling_bp, changed_at, change_note FROM public.agency_commission_policy"
                             ).fetchone(),
                conn.execute("SELECT count(*) FROM pg_constraint WHERE conname = 'agency_commission_policy_hard_ceiling'"
                             ).fetchone()[0])


def test_agency_margins_round_trip_restores_the_policy_row_and_the_rate_setter(monkeypatch):
    """Head-agnostic: down to its base and back. The downgrade restores 0068's untouched policy row and its rate
    setter byte for byte; it refuses, changing nothing, while a cost input exists; the upgrade refuses a configured
    ceiling it did not set."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(AGENCY_MARGINS).down_revision
    try:
        command.downgrade(cfg, base)
        before = _margins_state()
        assert before[0] == 0 and before[2][0] is None and before[3] == 0
        command.upgrade(cfg, AGENCY_MARGINS)
        after = _margins_state()
        assert after[0] == 3 and after[1] != before[1] and after[2][0] == 1100 and after[3] == 1
        with _owner() as conn:
            conn.execute("INSERT INTO public.agency_margin_cost_inputs (provider, currency, component, cost_bp, "
                         "evidence) VALUES ('razorpay', 'INR', 'fx', 0, 'TEST-ONLY migration')")
        try:
            with pytest.raises(Exception, match="downgrade of 0081 stopped"):
                command.downgrade(cfg, base)
            assert _margins_state()[0] == 3
        finally:
            with _owner() as conn:
                conn.execute("ALTER TABLE public.agency_margin_cost_inputs DISABLE TRIGGER "
                             "agency_margin_cost_inputs_append_only")
                conn.execute("DELETE FROM public.agency_margin_cost_inputs WHERE evidence = 'TEST-ONLY migration'")
                conn.execute("ALTER TABLE public.agency_margin_cost_inputs ENABLE TRIGGER "
                             "agency_margin_cost_inputs_append_only")
        command.downgrade(cfg, base)
        assert _margins_state() == before
        with _owner() as conn:  # a ceiling 0081 did not set: the upgrade stops and changes nothing
            conn.execute("UPDATE public.agency_commission_policy SET ceiling_bp = 900")
        try:
            with pytest.raises(Exception, match="0081 stopped"):
                command.upgrade(cfg, AGENCY_MARGINS)
        finally:
            with _owner() as conn:
                conn.execute("UPDATE public.agency_commission_policy SET ceiling_bp = NULL")
    finally:
        command.upgrade(cfg, "head")


# ── PAN identity matching, prepared and disabled (migration 0082, OD-P9) ──
IDENTITY_MATCHING = "0082"


def _identity_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT count(*) FROM pg_class WHERE relname IN ('kyc_identity_matching_policy', "
                             "'kyc_identity_fingerprints', 'kyc_identity_match_cases', "
                             "'kyc_identity_match_resolutions')").fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_proc WHERE proname IN ('kyc_identity_fingerprint_record', "
                             "'kyc_identity_match_resolve', 'kyc_identity_match_cases_list', "
                             "'agency_identity_verdict', 'kyc_identity_match_cases_open')").fetchone()[0],
                conn.execute("SELECT pg_get_constraintdef(oid) LIKE '%kyc.identity_match.resolve%' FROM pg_constraint "
                             "WHERE conname = 'stepup_challenges_action_check'").fetchone()[0])


def test_identity_matching_round_trip_ships_disabled_and_refuses_a_configured_policy(monkeypatch):
    """Head-agnostic: down to its base and back. It ships disabled with no key id and no reviewer; the downgrade
    refuses, changing nothing, once the owner configured the policy."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(IDENTITY_MATCHING).down_revision
    try:
        command.downgrade(cfg, base)
        before = _identity_state()
        assert before == (0, 0, False)
        command.upgrade(cfg, IDENTITY_MATCHING)
        assert _identity_state() == (4, 5, True)
        with _owner() as conn:
            assert conn.execute("SELECT enabled, key_id, reviewer_user_id FROM public.kyc_identity_matching_policy"
                                ).fetchall() == [(False, None, None)]
            conn.execute("UPDATE public.kyc_identity_matching_policy SET key_id = 'test-only'")
        try:
            with pytest.raises(Exception, match="downgrade of 0082 stopped"):
                command.downgrade(cfg, base)
            assert _identity_state() == (4, 5, True)
        finally:
            with _owner() as conn:
                conn.execute("UPDATE public.kyc_identity_matching_policy SET key_id = NULL")
        command.downgrade(cfg, base)
        assert _identity_state() == before
    finally:
        command.upgrade(cfg, "head")


# ── W7: Stripe ledger shadow postings (migration 0083) ──
STRIPE_LEDGER = "0083"


def _stripe_ledger_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT to_regclass('public.ledger_fx_provisional') IS NOT NULL").fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_proc WHERE proname IN ('ledger_post_stripe_donation', "
                             "'ledger_post_stripe_pending', 'ledger_fx_unsettled')"
                             ).fetchone()[0],
                conn.execute("SELECT pg_get_constraintdef(oid) LIKE '%stripe%' FROM pg_constraint "
                             "WHERE conname = 'ledger_entries_provider_check'").fetchone()[0])


def test_stripe_ledger_round_trip_and_the_downgrade_refuses_while_a_stripe_entry_exists(monkeypatch):
    """Head-agnostic: steps to the revision before 0083 and back to 0083 explicitly; the 0067 CHECKs come back."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    before = ScriptDirectory.from_config(cfg).get_revision(STRIPE_LEDGER).down_revision
    insert = ("INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, "
              "amount_minor, amount_inr_paise, provider, account, provider_payment_id, source_version, rule_digest, "
              "fee_bp, tds_bp) VALUES (gen_random_uuid(), gen_random_uuid(), 'gross_recognized', 'gross', 'USD', 1, "
              "89, 'stripe', 'stripe', 'pi_TESTmigration83', 0, repeat('a', 32), 1100, 0)")

    def drop_entry():
        with _owner() as conn, conn.transaction():
            conn.execute("ALTER TABLE public.ledger_entries DISABLE TRIGGER ledger_entries_append_only")
            conn.execute("DELETE FROM public.ledger_entries WHERE provider_payment_id = 'pi_TESTmigration83'")
            conn.execute("ALTER TABLE public.ledger_entries ENABLE TRIGGER ledger_entries_append_only")
    try:
        command.downgrade(cfg, before)
        assert _stripe_ledger_state() == (False, 0, False)
        with _owner() as conn, pytest.raises(Exception, match="ledger_entries_(provider|account)_check"):
            conn.execute(insert)  # 0067's Razorpay-only CHECKs are back (either may fire first)
        command.upgrade(cfg, STRIPE_LEDGER)
        assert _stripe_ledger_state() == (True, 3, True)
        with _owner() as conn:
            conn.execute(insert)
        with pytest.raises(Exception, match="downgrade of 0083 refused"):
            command.downgrade(cfg, before)
        assert _stripe_ledger_state() == (True, 3, True)
        drop_entry()
    finally:
        if _stripe_ledger_state()[0]:
            drop_entry()


# ── W4 B: reversal alerts, payout blocks and the payout clearance (migration 0084) ──
REVERSALS_B = "0084"


def _reversals_b_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT to_regclass('public.payment_payout_clearances') IS NOT NULL").fetchone()[0],
                conn.execute("SELECT to_regclass('public.payment_payout_blocks') IS NOT NULL").fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN "
                             "('payment_payout_block_rows', 'payment_payout_gate', 'payment_payout_clearance_issue', "
                             "'payment_payout_clearance_check', 'payment_accounting_settle_failed', "
                             "'payment_reversal_monitor', 'payment_reversal_monitor_failed', "
                             "'payout_blocks_in_force')").fetchone()[0],
                conn.execute("SELECT to_regclass('public.system_alerts_kind_key_idx') IS NOT NULL").fetchone()[0])


def test_reversals_b_round_trip_and_the_downgrade_refuses_while_a_reversal_alert_exists(monkeypatch):
    """Head-agnostic: down to its base revision and back to 0084 explicitly."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(REVERSALS_B).down_revision
    try:
        command.downgrade(cfg, base)
        assert _reversals_b_state() == (False, False, 0, False)
        command.upgrade(cfg, REVERSALS_B)
        assert _reversals_b_state() == (True, True, 8, True)
        with _owner() as conn:
            conn.execute("INSERT INTO public.system_alerts (source, severity, message, context) VALUES "
                         "('payments_reversals', 'error', 'migtest84', "
                         "'{\"kind\": \"payment_refund_failed\", \"key\": \"migtest84\"}')")
        with pytest.raises(Exception, match="downgrade of 0084 stopped"):
            command.downgrade(cfg, base)
        with _owner() as conn:
            conn.execute("DELETE FROM public.system_alerts WHERE message = 'migtest84'")
        command.downgrade(cfg, base)
        assert _reversals_b_state() == (False, False, 0, False)
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.system_alerts WHERE message = 'migtest84'")
        command.upgrade(cfg, "head")


REVERSALS_C = "0085"


def _reversals_c_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT to_regprocedure('public.payment_accounting_resolve_both(uuid, bigint, bigint)') "
                             "IS NOT NULL").fetchone()[0],
                conn.execute("SELECT pg_get_constraintdef(oid) LIKE '%H-BOTH%' FROM pg_constraint "
                             "WHERE conname = 'donation_reversals_hold_check'").fetchone()[0],
                conn.execute("SELECT pg_get_constraintdef(oid) LIKE '%resolve-both%' FROM pg_constraint "
                             "WHERE conname = 'payment_accounting_runs_command_check'").fetchone()[0],
                conn.execute("SELECT to_regclass('public.stripe_charge_snapshots') IS NOT NULL").fetchone()[0],
                conn.execute("SELECT prosrc LIKE '%H-BOTH%' FROM pg_proc "
                             "WHERE oid = 'public.donation_accounting_core(uuid, bigint, text, text[], text[], text, "
                             "bigint)'::regprocedure").fetchone()[0])


def test_reversals_c_round_trip_and_the_downgrade_refuses_while_a_resolve_both_run_exists(monkeypatch):
    """Head-agnostic: down to its base revision and back to 0085 explicitly; the core returns to 0071's body."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(REVERSALS_C).down_revision
    try:
        command.downgrade(cfg, base)
        assert _reversals_c_state() == (False, False, False, False, False)
        command.upgrade(cfg, REVERSALS_C)
        assert _reversals_c_state() == (True, True, True, True, True)
        with _owner() as conn:
            conn.execute("INSERT INTO public.payment_accounting_runs (command, operator, reason, scope, db_user) "
                         "VALUES ('resolve-both', 'migtest85', 'a migration test run', '{}', session_user)")
        with pytest.raises(Exception, match="downgrade of 0085 stopped"):
            command.downgrade(cfg, base)
    finally:
        with _owner() as conn, conn.transaction():  # the runs are append-only: lifted here only, as the owner
            conn.execute("ALTER TABLE public.payment_accounting_runs DISABLE TRIGGER payment_accounting_runs_guard")
            conn.execute("DELETE FROM public.payment_accounting_runs WHERE operator = 'migtest85'")
            conn.execute("ALTER TABLE public.payment_accounting_runs ENABLE TRIGGER payment_accounting_runs_guard")
        command.upgrade(cfg, "head")
# ── E8: a creator's slug never changes (migration 0086) ──
SLUG_GUARD = "0086"
SLUG_TABLES = ("streamers", "streamer_soundboard_slots", "soundboard_swap_log", "soundboard_tnc_acceptances", "api_keys")


def _slug_triggers() -> set:
    with _owner() as conn:
        return {r[0] for r in conn.execute(
            "SELECT c.relname::text FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "WHERE t.tgname = c.relname || '_slug_immutable' AND t.tgfoid = "
            "to_regprocedure('public.streamer_slug_immutable()')").fetchall()}


def test_slug_guard_refuses_every_slug_change_and_round_trips(monkeypatch):
    """Head-agnostic: the slug of a creator and of every slug-keyed row is frozen for the owner and the runtime roles;
    an unchanged slug in the SET list and other columns still update; steps to the revision before 0086 and back."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    before = ScriptDirectory.from_config(cfg).get_revision(SLUG_GUARD).down_revision
    try:
        assert _slug_triggers() == set(SLUG_TABLES)
        with _owner() as conn:
            assert conn.execute("SELECT count(*) FROM pg_roles r WHERE r.rolname LIKE 'hyperchat_%' AND "
                                "has_function_privilege(r.oid, 'public.streamer_slug_immutable()', 'EXECUTE') "
                                "AND r.rolname <> 'hyperchat_owner'").fetchone()[0] == 0
            assert not conn.execute("SELECT has_function_privilege('public', 'public.streamer_slug_immutable()', "
                                    "'EXECUTE')").fetchone()[0]
            ids = [conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) VALUES (%s, %s) "
                                "RETURNING id", (s, s)).fetchone()[0] for s in ("migtest86a", "migtest86b")]
            conn.execute("INSERT INTO public.api_keys (streamer_slug, key_type, key_hash, key_prefix) "
                         "VALUES ('migtest86a', 'donation', 'migtest86-hash', 'mt86')")
            conn.execute("INSERT INTO public.soundboard_swap_log (streamer_slug, slot_index) VALUES ('migtest86a', 1)")
            for sql in ("UPDATE public.streamers SET streamer_slug = 'migtest86c' WHERE streamer_slug = 'migtest86a'",
                        "UPDATE public.api_keys SET streamer_slug = 'migtest86b' WHERE key_hash = 'migtest86-hash'",
                        "UPDATE public.soundboard_swap_log SET streamer_slug = 'migtest86b' "
                        "WHERE streamer_slug = 'migtest86a'"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege, match="slug never changes"):
                    conn.execute(sql)
            conn.execute("UPDATE public.streamers SET streamer_slug = streamer_slug, streamer_name = 'renamed 86' "
                         "WHERE id = %s", (ids[0],))  # unchanged slug in the SET list: allowed
            conn.execute("UPDATE public.api_keys SET revoked = true WHERE key_hash = 'migtest86-hash'")
            assert conn.execute("SELECT count(*) FROM public.api_keys WHERE streamer_slug = 'migtest86a'"
                                ).fetchone()[0] == 1
        with _as("hyperchat_app") as conn:  # the API role: refused by this guard or an earlier one, never applied
            with pytest.raises(psycopg.Error):
                conn.execute("UPDATE public.api_keys SET streamer_slug = 'migtest86b' "
                             "WHERE key_hash = 'migtest86-hash'")
        command.downgrade(cfg, before)
        assert _slug_triggers() == set()
        command.upgrade(cfg, SLUG_GUARD)
        assert _slug_triggers() == set(SLUG_TABLES)
    finally:
        command.upgrade(cfg, "head")
        with _owner() as conn:
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug LIKE 'migtest86%'")  # children cascade


POSTER_87 = "hyperchat_ledger_poster"
WALKERS_87 = ("public.ledger_post_pending(integer)", "public.agency_commission_post_pending(integer)")
WRITERS_87 = ("public.ledger_post_donation(uuid)", "public.agency_commission_post(uuid)",
              "public.ledger_payout_shadow_build(uuid, timestamp with time zone)")


def _rights87() -> dict:
    with _owner() as conn:
        def can(fn):
            return conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (POSTER_87, fn)).fetchone()[0]
        return {"walkers": [can(f) for f in WALKERS_87], "writers": [can(f) for f in WRITERS_87],
                "usage": conn.execute("SELECT has_schema_privilege(%s, 'public', 'USAGE')", (POSTER_87,)).fetchone()[0],
                "ledger": [conn.execute("SELECT has_function_privilege('hyperchat_ledger', %s, 'EXECUTE')",
                                        (f,)).fetchone()[0] for f in WALKERS_87]}


def test_0087_the_poster_role_gets_the_two_walkers_only_and_the_downgrade_revokes_them(monkeypatch):
    """Ledger poster (coordinator option C): from 0087 hyperchat_ledger_poster may call the two pending walkers and
    nothing else; hyperchat_ledger keeps its grants. Head-agnostic: steps to 0087's down_revision and back."""
    import importlib.util
    (path,) = (DATABASE / "migrations" / "versions").glob("0087_*.py")
    spec = importlib.util.spec_from_file_location("_m0087", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    try:
        assert _rights87() == {"walkers": [True, True], "writers": [False, False, False], "usage": True,
                               "ledger": [True, True]}
        command.downgrade(cfg, module.down_revision)
        assert _rights87() == {"walkers": [False, False], "writers": [False, False, False], "usage": False,
                               "ledger": [True, True]}
        command.upgrade(cfg, "0087")
        assert _rights87()["walkers"] == [True, True]
    finally:
        command.upgrade(cfg, "head")


# ── W8: the Stripe monitor, recovery and reconciler (migration 0088) ──
W8 = "0088"


def _w8_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT to_regprocedure('public.payment_monitor_alert(text, text, text, text)') "
                             "IS NOT NULL").fetchone()[0],
                conn.execute("SELECT to_regprocedure('public.payment_monitor_alert(text, text, text)') "
                             "IS NOT NULL").fetchone()[0],
                conn.execute("SELECT to_regclass('public.stripe_reconciler_findings') IS NOT NULL").fetchone()[0],
                conn.execute("SELECT count(*) FROM information_schema.columns WHERE table_name = "
                             "'payment_monitor_runs' AND column_name IN ('provider', 'watermark')").fetchone()[0],
                conn.execute("SELECT has_function_privilege('hyperchat_paymonitor', "
                             "'public.payment_monitor_heartbeat(boolean, integer, integer, text)', 'EXECUTE')"
                             if not conn.execute("SELECT to_regprocedure('public.payment_monitor_heartbeat(boolean, "
                                                 "integer, integer, text)') IS NULL").fetchone()[0]
                             else "SELECT NULL").fetchone()[0])


def test_w8_round_trip_restores_the_old_monitor_definers_and_refuses_while_a_stripe_run_exists(monkeypatch):
    """Head-agnostic: down to its base and back to 0088; the 3-arg alert and 4-arg heartbeat return with their grant."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(W8).down_revision
    try:
        command.downgrade(cfg, base)
        assert _w8_state() == (False, True, False, 0, True)
        command.upgrade(cfg, W8)
        assert _w8_state() == (True, False, True, 2, None)
        with _owner() as conn:
            conn.execute("SELECT public.payment_monitor_heartbeat('stripe', false, 0, 0, 'stripe_network', NULL, NULL)")
        with pytest.raises(Exception, match="downgrade of 0088 stopped"):
            command.downgrade(cfg, base)
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.payment_monitor_runs WHERE provider = 'stripe'")
            conn.execute("DELETE FROM public.system_alerts WHERE source = 'payments_monitor' "
                         "AND context ->> 'provider' = 'stripe'")
        command.upgrade(cfg, "head")


# ── B5: the API reads the refund queue (migration 0089) ──
REFUND_READ = "0089"
_REFUND_RELS = ("public.payment_refund_queue", "public.payment_refund_confirmations")
_TABLE_PRIVS = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")


def _refund_app_privileges() -> set:
    with _owner() as conn:
        return {(rel, p) for rel in _REFUND_RELS for p in _TABLE_PRIVS
                if conn.execute("SELECT has_table_privilege('hyperchat_app', %s, %s)", (rel, p)).fetchone()[0]}


def test_refund_queue_read_grants_select_only_and_its_downgrade_revokes_it(monkeypatch):
    """Head-agnostic: at 0089 the app holds SELECT on the queue view and nothing on the confirmations; at its base it
    holds nothing on either (0076's design). The migration's own self-check pins every other role."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(REFUND_READ).down_revision
    try:
        command.downgrade(cfg, base)
        assert _refund_app_privileges() == set()
        command.upgrade(cfg, REFUND_READ)
        assert _refund_app_privileges() == {("public.payment_refund_queue", "SELECT")}
    finally:
        command.upgrade(cfg, "head")


# ── Payout path PR-A: shadow payout batches (migration 0090) ──
BATCHES = "0090"


def _batches_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT to_regclass('public.ledger_payout_batches') IS NOT NULL").fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_trigger WHERE tgname = 'ledger_payout_rules_config_guard'"
                             ).fetchone()[0],
                conn.execute("SELECT pg_get_constraintdef(oid) LIKE '%payout.batch.approve%' FROM pg_constraint "
                             "WHERE conname = 'stepup_challenges_action_check'").fetchone()[0])


def test_payout_batches_round_trip_and_the_downgrade_refuses_while_a_policy_exists(monkeypatch):
    """Head-agnostic: steps to the revision before 0090 and back explicitly. The 0075 seeds stay as they were."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    before = ScriptDirectory.from_config(cfg).get_revision(BATCHES).down_revision
    try:
        command.downgrade(cfg, before)
        assert _batches_state() == (False, 0, False)
        command.upgrade(cfg, BATCHES)
        assert _batches_state() == (True, 1, True)
        with _owner() as conn, pytest.raises(Exception, match="at or after now"):  # no backdating, the owner too
            conn.execute("INSERT INTO public.ledger_payout_rules (provider, payable, requires_funds_control, "
                         "holdback_days, reserve_bp, reserve_days, effective_from, reason) VALUES ('razorpay', true, "
                         "false, 0, 0, 0, now() - interval '1 second', 'migration test rule')")
        with _owner() as conn:  # one append-only policy row blocks the downgrade
            conn.execute("INSERT INTO public.ledger_payout_approval_policy (approver_user_id, effective_from, "
                         "reason) VALUES (gen_random_uuid(), now(), 'migration test policy')")
        with pytest.raises(Exception, match="downgrade of 0090 stopped"):
            command.downgrade(cfg, before)
        assert _batches_state() == (True, 1, True)
    finally:
        with _owner() as conn, conn.transaction():
            conn.execute("ALTER TABLE public.ledger_payout_approval_policy DISABLE TRIGGER "
                         "ledger_payout_approval_policy_append_only")
            conn.execute("DELETE FROM public.ledger_payout_approval_policy WHERE reason = 'migration test policy'")
            conn.execute("ALTER TABLE public.ledger_payout_approval_policy ENABLE TRIGGER "
                         "ledger_payout_approval_policy_append_only")
        command.upgrade(cfg, "head")


# ── 0091, legal acceptance L-A  ──
def _legal_0091() -> tuple:
    """(the legal tables, the trigger exists, terms_acceptances' FK delete rule, app privileges on terms_acceptances,
    onboarding_activation_block's body)."""
    with _owner() as conn:
        tables = sorted(r[0] for r in conn.execute(
            "SELECT relname::text FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relname LIKE 'legal_%' "
            "AND relkind = 'r'"))
        trigger = conn.execute("SELECT count(*) FROM pg_trigger WHERE tgrelid = 'public.streamers'::regclass "
                               "AND tgname = 'streamers_legal_activation'").fetchone()[0] == 1
        rule = conn.execute("SELECT confdeltype FROM pg_constraint WHERE conname = 'terms_acceptances_user_id_fkey'"
                            ).fetchone()[0]
        privileges = sorted(p for p in ("SELECT", "INSERT", "UPDATE", "DELETE") if conn.execute(
            "SELECT has_table_privilege('hyperchat_app', 'public.terms_acceptances', %s)", (p,)).fetchone()[0])
        body = conn.execute("SELECT prosrc FROM pg_proc WHERE oid = "
                            "'public.onboarding_activation_block(uuid)'::regprocedure").fetchone()[0]
    return tables, trigger, rule, privileges, body


def test_0091_round_trip_and_the_downgrade_refuses_while_a_document_or_record_exists(monkeypatch):
    """0091 adds the registry, the records and the activation trigger, makes terms_acceptances read-only for the runtime
    roles with a RESTRICT user key, and adds one clause to onboarding_activation_block. Nothing is seeded but the four
    kinds. The downgrade refuses while a document exists and otherwise restores 0090 exactly. Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, "0090")
        before = _legal_0091()
        assert before[:4] == ([], False, "c", ["DELETE", "INSERT", "SELECT", "UPDATE"])
        command.upgrade(cfg, "0091")
        after = _legal_0091()
        assert after[:4] == (["legal_acceptances", "legal_document_kinds", "legal_documents"], True, "r", ["SELECT"])
        assert after[4] != before[4] and after[4].replace(
            "                WHEN public.legal_activation_block(s.id) IS NOT NULL "
            "THEN public.legal_activation_block(s.id)\n", "") == before[4]
        with _owner() as conn:
            assert conn.execute("SELECT count(*) FROM public.legal_document_kinds").fetchone()[0] == 4
            assert conn.execute("SELECT (SELECT count(*) FROM public.legal_documents) + "
                                "(SELECT count(*) FROM public.legal_acceptances)").fetchone()[0] == 0
            conn.execute("SELECT public.legal_document_publish('creator_terms', 'migtest', repeat('a', 64), "
                         "'/terms-and-conditions', repeat('b', 40), now(), now(), true, 'migtest')")
        with pytest.raises(Exception, match="downgrade of 0091 stopped"):
            command.downgrade(cfg, "0090")
        assert _version() == "0091"
        with _owner() as conn:
            conn.execute("ALTER TABLE public.legal_documents DISABLE TRIGGER legal_documents_append_only")
            conn.execute("DELETE FROM public.legal_documents WHERE recorded_by = 'migtest'")
            conn.execute("ALTER TABLE public.legal_documents ENABLE TRIGGER legal_documents_append_only")
        command.downgrade(cfg, "0090")
        assert _legal_0091() == before
    finally:
        with _owner() as conn:
            if conn.execute("SELECT to_regclass('public.legal_documents') IS NOT NULL").fetchone()[0]:
                conn.execute("ALTER TABLE public.legal_documents DISABLE TRIGGER legal_documents_append_only")
                conn.execute("DELETE FROM public.legal_documents WHERE recorded_by = 'migtest'")
                conn.execute("ALTER TABLE public.legal_documents ENABLE TRIGGER legal_documents_append_only")
        command.upgrade(cfg, "head")
    assert _version() == HEAD



# ── 0092, legal acceptance L-C: the Viewer Interaction Terms at checkout ──
def _viewer_0092() -> tuple:
    with _owner() as conn:
        columns = sorted(r[0] for r in conn.execute(
            "SELECT attname::text FROM pg_attribute WHERE attrelid = 'public.donation_intents'::regclass "
            "AND attname LIKE 'viewer_terms%%' AND NOT attisdropped"))
        trigger = conn.execute("SELECT count(*) FROM pg_trigger WHERE tgrelid = 'public.donation_intents'::regclass "
                               "AND tgname = 'donation_intents_viewer_terms_guard'").fetchone()[0]
        table = conn.execute("SELECT to_regclass('public.legal_viewer_terms_switch') IS NOT NULL").fetchone()[0]
    return columns, trigger, table


def test_0092_round_trip_and_the_downgrade_refuses_while_a_switch_change_exists(monkeypatch):
    """0092 adds four donation_intents columns, their trigger and the operator switch; nothing is backfilled. The
    downgrade refuses while a switch change (or an intent's record) exists and otherwise restores 0091. Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, "0091")
        assert _viewer_0092() == ([], 0, False)
        command.upgrade(cfg, "0092")
        assert _viewer_0092() == (["viewer_terms_accepted_at", "viewer_terms_document_id", "viewer_terms_sha256",
                                   "viewer_terms_version"], 1, True)
        with _owner() as conn:
            assert conn.execute("SELECT count(*) FROM public.donation_intents WHERE viewer_terms_document_id "
                                "IS NOT NULL").fetchone()[0] == 0
            conn.execute("SELECT public.legal_document_publish('viewer_terms', 'migtest', repeat('a', 64), "
                         "'/viewer-terms', repeat('b', 40), now(), now(), true, 'migtest')")
            conn.execute("SELECT public.legal_set_viewer_terms_required(false, 'migtest', 'migtest')")
        with pytest.raises(Exception, match="downgrade of 0092 stopped"):
            command.downgrade(cfg, "0091")
        assert _version() == "0092"
        with _owner() as conn:
            for table in ("legal_viewer_terms_switch", "legal_documents"):
                conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {table}_append_only")
            conn.execute("DELETE FROM public.legal_viewer_terms_switch WHERE changed_by = 'migtest'")
            conn.execute("DELETE FROM public.legal_documents WHERE recorded_by = 'migtest'")
            for table in ("legal_viewer_terms_switch", "legal_documents"):
                conn.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {table}_append_only")
        command.downgrade(cfg, "0091")
        assert _viewer_0092() == ([], 0, False)
    finally:
        with _owner() as conn:
            if conn.execute("SELECT to_regclass('public.legal_viewer_terms_switch') IS NOT NULL").fetchone()[0]:
                conn.execute("ALTER TABLE public.legal_viewer_terms_switch DISABLE TRIGGER "
                             "legal_viewer_terms_switch_append_only")
                conn.execute("DELETE FROM public.legal_viewer_terms_switch WHERE changed_by = 'migtest'")
                conn.execute("ALTER TABLE public.legal_viewer_terms_switch ENABLE TRIGGER "
                             "legal_viewer_terms_switch_append_only")
            if conn.execute("SELECT to_regclass('public.legal_documents') IS NOT NULL").fetchone()[0]:
                conn.execute("ALTER TABLE public.legal_documents DISABLE TRIGGER legal_documents_append_only")
                conn.execute("DELETE FROM public.legal_documents WHERE recorded_by = 'migtest'")
                conn.execute("ALTER TABLE public.legal_documents ENABLE TRIGGER legal_documents_append_only")
        command.upgrade(cfg, "head")
    assert _version() == HEAD



# ── 0093, admin ledger reads: three read-only definers ──
def _ledger_reads_count() -> int:
    with _owner() as conn:
        return conn.execute("SELECT count(*) FROM pg_proc WHERE proname IN ('ledger_admin_summary', "
                            "'ledger_admin_entries', 'ledger_admin_fx')").fetchone()[0]


def test_0093_round_trip(monkeypatch):
    """0093 adds the three readers and nothing else; the downgrade drops them and restores 0092. Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, "0092")
        assert _ledger_reads_count() == 0
        command.upgrade(cfg, "0093")
        assert _ledger_reads_count() == 3
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD
# ── ledger item 5: settlement records (migration 0094) ──
SETTLEMENT = "0094"
SETTLEMENT_FUNCTIONS = ("ledger_settlement_row_ok", "ledger_settlement_validate", "ledger_settlement_diff",
                        "ledger_settlement_ready", "ledger_settlement_classify", "ledger_settlement_rematch",
                        "ledger_settlement_reconcile", "ledger_settlement_status", "ledger_settlement_import",
                        "ledger_settlement_preview", "ledger_settlement_batches_list",
                        "ledger_settlement_receipt_record", "ledger_settlement_receipts_list",
                        "ledger_settlement_reconciliations_list")


def _settlement_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT to_regclass('public.ledger_settlement_batches') IS NOT NULL").fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_proc WHERE proname = ANY(%s)",
                             (list(SETTLEMENT_FUNCTIONS),)).fetchone()[0],
                conn.execute("SELECT pg_get_constraintdef(oid) LIKE '%ledger.settlement.import%' AND "
                             "pg_get_constraintdef(oid) NOT LIKE '%ledger.settlement.receipt%' FROM pg_constraint "
                             "WHERE conname = 'stepup_challenges_action_check'").fetchone()[0])


def test_0094_round_trip(monkeypatch):
    """Head-agnostic: down to the revision before 0094 and back to 0094 explicitly. The step-up action CHECK follows the
    objects, and rolling back a deployed record store is a restore, so the downgrade refuses while a batch or a receipt
    exists (each on its own)."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    before = ScriptDirectory.from_config(cfg).get_revision(SETTLEMENT).down_revision
    batch = ("INSERT INTO public.ledger_settlement_batches (provider, label, sha256, size_bytes, format_version, "
             "amount_unit, row_count, imported_by, grant_id) VALUES ('razorpay', 'migtest.csv', repeat('a', 64), 10, "
             "'razorpay-recon-1', 'minor', 1, gen_random_uuid(), gen_random_uuid())")
    receipt = ("INSERT INTO public.ledger_settlement_receipts (provider, stage, currency, amount_minor, received_on, "
               "source, reference) VALUES ('razorpay', 'bank_credit', 'INR', 1, current_date, 'owner_entry', 'MIGTEST')")

    def drop(table: str, column: str, value: str) -> None:
        with _owner() as conn, conn.transaction():
            conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {table}_append_only")
            conn.execute(f"DELETE FROM public.{table} WHERE {column} = %s", (value,))
            conn.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {table}_append_only")

    def clean() -> None:
        if _settlement_state()[0]:
            drop("ledger_settlement_receipts", "reference", "MIGTEST")
            drop("ledger_settlement_batches", "label", "migtest.csv")
    try:
        command.downgrade(cfg, before)
        assert _settlement_state() == (False, 0, False)
        command.upgrade(cfg, SETTLEMENT)
        assert _settlement_state() == (True, len(SETTLEMENT_FUNCTIONS), True)
        for sql, table, column, value in ((batch, "ledger_settlement_batches", "label", "migtest.csv"),
                                          (receipt, "ledger_settlement_receipts", "reference", "MIGTEST")):
            with _owner() as conn:
                conn.execute(sql)
            with pytest.raises(Exception, match="downgrade of 0094 refused"):
                command.downgrade(cfg, before)
            assert _settlement_state() == (True, len(SETTLEMENT_FUNCTIONS), True)
            drop(table, column, value)
    finally:
        clean()
        command.upgrade(cfg, "head")


# ── 0096, M-LB1: the Stripe poster behind the owner's switch, default off ──
def _switch_0096() -> tuple:
    with _owner() as conn:
        table = conn.execute("SELECT to_regclass('public.ledger_stripe_posting_switch') IS NOT NULL").fetchone()[0]
        rows = conn.execute("SELECT count(*) FROM public.ledger_stripe_posting_switch").fetchone()[0] if table else None
        gated = conn.execute("SELECT to_regprocedure('public.ledger_post_stripe_pending_gated(integer)') IS NOT NULL "
                             "AND has_function_privilege('hyperchat_ledger_poster', "
                             "'public.ledger_post_stripe_pending_gated(integer)', 'EXECUTE')").fetchone()[0]
        disabled = conn.execute("SELECT public.ledger_post_stripe_pending_gated(1)").fetchone()[0] if gated else None
    return table, rows, bool(gated), disabled


def _clear_0096(conn) -> None:
    conn.execute("ALTER TABLE public.ledger_stripe_posting_switch DISABLE TRIGGER ledger_stripe_posting_switch_append_only")
    conn.execute("DELETE FROM public.ledger_stripe_posting_switch WHERE operator = 'migtest'")
    conn.execute("ALTER TABLE public.ledger_stripe_posting_switch ENABLE TRIGGER ledger_stripe_posting_switch_append_only")


def test_0096_round_trip_inserts_no_switch_row_and_the_downgrade_refuses_while_a_switch_change_exists(monkeypatch):
    """0096 adds the switch table (no row: OFF), its writer and the gated walker granted to the poster; the downgrade
    refuses while a switch change exists and otherwise restores the previous head. Head-agnostic."""
    import importlib.util
    (path,) = (DATABASE / "migrations" / "versions").glob("0096_*.py")
    spec = importlib.util.spec_from_file_location("_m0096", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, module.down_revision)
        assert _switch_0096() == (False, None, False, None)
        command.upgrade(cfg, "0096")
        assert _switch_0096() == (True, 0, True, {"disabled": 0})  # deploy alone: no row, so OFF
        with _owner() as conn:
            conn.execute("SELECT public.ledger_set_stripe_posting(false, 'migtest', 'migtest', 'migtest switch row')")
        with pytest.raises(Exception, match="downgrade of 0096 stopped"):
            command.downgrade(cfg, module.down_revision)
        assert _version() == "0096"
        with _owner() as conn:
            _clear_0096(conn)
        command.downgrade(cfg, module.down_revision)
        assert _switch_0096() == (False, None, False, None)
    finally:
        with _owner() as conn:
            if conn.execute("SELECT to_regclass('public.ledger_stripe_posting_switch') IS NOT NULL").fetchone()[0]:
                _clear_0096(conn)
        command.upgrade(cfg, "head")
    assert _version() == HEAD
# ── Payout path PR-B: export (migration 0097) ──
PAYOUT_EXPORT = "0097"


def _export_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT to_regclass('public.ledger_payout_exports') IS NOT NULL").fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace "
                             "AND proname = 'ledger_payout_batch_problem'").fetchone()[0],
                conn.execute("SELECT pg_get_constraintdef(oid) LIKE '%payout.batch.export%' FROM pg_constraint "
                             "WHERE conname = 'stepup_challenges_action_check'").fetchone()[0],
                conn.execute("SELECT pg_get_constraintdef(oid) LIKE '%exported%' FROM pg_constraint "
                             "WHERE conname = 'ledger_payout_batch_events_event_check'").fetchone()[0],
                # L2 fence triggers and LB-0090's construction-time exclusion reasons
                conn.execute("SELECT count(*) FROM pg_trigger WHERE tgname LIKE '%\\_payout\\_fence'").fetchone()[0],
                conn.execute("SELECT pg_get_constraintdef(oid) LIKE '%payout_block%' FROM pg_constraint "
                             "WHERE conname = 'ledger_payout_batch_lines_excluded_reason_check'").fetchone()[0],
                # the action CHECK keeps every earlier head's actions both ways (0094's settlement import)
                conn.execute("SELECT pg_get_constraintdef(oid) LIKE '%ledger.settlement.import%' FROM pg_constraint "
                             "WHERE conname = 'stepup_challenges_action_check'").fetchone()[0])


def test_payout_export_round_trip_and_the_downgrade_refuses_while_an_export_exists(monkeypatch):
    """Head-agnostic: steps to the revision before 0097 and back explicitly. Exactly one overload of the batch check
    exists on both sides, and a recorded export blocks the downgrade (a rollback of a deployed ledger is a restore)."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    before = ScriptDirectory.from_config(cfg).get_revision(PAYOUT_EXPORT).down_revision
    try:
        command.downgrade(cfg, before)
        assert _export_state() == (False, 1, False, False, 0, False, True)
        command.upgrade(cfg, PAYOUT_EXPORT)
        assert _export_state() == (True, 1, True, True, 17, True, True)
        with _owner() as conn:  # a minimal batch, shadow manifest and export (the checksum chain is a foreign key)
            conn.execute("INSERT INTO public.ledger_payout_batches (as_of, line_count, total_inr_paise, "
                         "excluded_count, line_digest) VALUES ('2000-01-01T00:00:00Z', 0, 0, 0, repeat('a', 64))")
            conn.execute("INSERT INTO public.ledger_payout_manifests (batch_id, format_version, body, sha256, "
                         "row_count, total_inr_paise, actor_user_id, grant_id) SELECT b.id, 'shadow-1', 'x', "
                         "encode(sha256(convert_to('x', 'UTF8')), 'hex'), 0, 0, gen_random_uuid(), gen_random_uuid() "
                         "FROM public.ledger_payout_batches b WHERE b.as_of = '2000-01-01T00:00:00Z'")
            conn.execute("INSERT INTO public.ledger_payout_exports (batch_id, format_version, body, sha256, "
                         "manifest_sha256, row_count, total_inr_paise, actor_user_id, grant_id) SELECT b.id, "
                         "'export-1', '# HYPERCHAT PAYOUT EXPORT - NOT EXECUTED - test', encode(sha256(convert_to("
                         "'# HYPERCHAT PAYOUT EXPORT - NOT EXECUTED - test', 'UTF8')), 'hex'), m.sha256, 0, 0, "
                         "gen_random_uuid(), gen_random_uuid() FROM public.ledger_payout_batches b "
                         "JOIN public.ledger_payout_manifests m ON m.batch_id = b.id "
                         "WHERE b.as_of = '2000-01-01T00:00:00Z'")
        with pytest.raises(Exception, match="downgrade of 0097 stopped"):
            command.downgrade(cfg, before)
        assert _export_state() == (True, 1, True, True, 17, True, True)
    finally:
        with _owner() as conn, conn.transaction():
            for table in ("ledger_payout_exports", "ledger_payout_manifests", "ledger_payout_batches"):
                conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {table}_append_only")
            conn.execute("DELETE FROM public.ledger_payout_exports WHERE batch_id IN (SELECT id FROM "
                         "public.ledger_payout_batches WHERE as_of = '2000-01-01T00:00:00Z')")
            conn.execute("DELETE FROM public.ledger_payout_manifests WHERE batch_id IN (SELECT id FROM "
                         "public.ledger_payout_batches WHERE as_of = '2000-01-01T00:00:00Z')")
            conn.execute("DELETE FROM public.ledger_payout_batches WHERE as_of = '2000-01-01T00:00:00Z'")
            for table in ("ledger_payout_exports", "ledger_payout_manifests", "ledger_payout_batches"):
                conn.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {table}_append_only")
        command.upgrade(cfg, "head")


# ── 0098, A1: settlement FX records at the actual evidenced rate ──
def _fx_0098() -> tuple:
    with _owner() as conn:
        table = conn.execute("SELECT to_regclass('public.ledger_fx_settlements') IS NOT NULL").fetchone()[0]
        fns = conn.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace "
                           "AND proname IN ('ledger_fx_settle', 'ledger_fx_settle_pending')").fetchone()[0]
        unsettled = conn.execute("SELECT md5(prosrc) FROM pg_proc WHERE oid = "
                                 "'public.ledger_fx_unsettled(uuid, timestamptz)'::regprocedure").fetchone()[0]
    return table, fns, unsettled


_FX_ROWS_0098 = ("ledger_fx_settlements", "ledger_settlement_matches", "ledger_settlement_lines",
                 "ledger_settlements", "ledger_settlement_batches")


def _clear_fx_0098() -> None:
    with _owner() as conn, conn.transaction():
        for table in _FX_ROWS_0098:
            if conn.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{table}",)).fetchone()[0]:
                conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER USER")
                conn.execute(f"DELETE FROM public.{table} WHERE "
                             + ("evidence_ref = 'MIGTEST0098'" if table == "ledger_fx_settlements" else
                                "line_id IN (SELECT id FROM public.ledger_settlement_lines WHERE line_ref = 'MIGTEST0098')"
                                if table == "ledger_settlement_matches" else
                                "line_ref = 'MIGTEST0098'" if table == "ledger_settlement_lines" else
                                "provider_ref = 'MIGTEST0098'" if table == "ledger_settlements" else
                                "label = 'migtest0098.csv'"))
                conn.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER USER")


def test_0098_round_trip_restores_0083s_unsettled_reader_and_the_downgrade_refuses_while_a_record_exists(monkeypatch):
    """0098 adds the FX record table and its two owner-only definers and re-renders ledger_fx_unsettled (same
    signature); the downgrade refuses while a record exists and otherwise restores the previous reader exactly.
    Head-agnostic."""
    import importlib.util
    (path,) = (DATABASE / "migrations" / "versions").glob("0098_*.py")
    spec = importlib.util.spec_from_file_location("_m0098", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, module.down_revision)
        before = _fx_0098()
        assert before[:2] == (False, 0)
        command.upgrade(cfg, "0098")
        after = _fx_0098()
        assert after[:2] == (True, 2) and after[2] != before[2]
        with _owner() as conn, conn.transaction():  # one raw evidence chain and record (the checks hold; no ledger)
            batch = conn.execute(
                "INSERT INTO public.ledger_settlement_batches (provider, label, sha256, size_bytes, format_version, "
                "amount_unit, row_count, imported_by, grant_id) VALUES ('razorpay', 'migtest0098.csv', repeat('b', 64), "
                "10, 'razorpay-recon-1', 'minor', 1, gen_random_uuid(), gen_random_uuid()) RETURNING id").fetchone()[0]
            setl = conn.execute("INSERT INTO public.ledger_settlements (provider, provider_ref, first_batch_id) "
                                "VALUES ('razorpay', 'MIGTEST0098', %s) RETURNING id", (batch,)).fetchone()[0]
            line = conn.execute(
                "INSERT INTO public.ledger_settlement_lines (settlement_id, batch_id, line_ref, kind, provider_payment_id, "
                "currency, gross_minor, fee_minor, tax_minor, net_minor) VALUES (%s, %s, 'MIGTEST0098', 'payment', "
                "'pay_MIGTEST0098', 'INR', 1000, 0, 0, 1000) RETURNING id", (setl, batch)).fetchone()[0]
            match = conn.execute("INSERT INTO public.ledger_settlement_matches (line_id, class) VALUES (%s, 'unmatched') "
                                 "RETURNING id", (line,)).fetchone()[0]
            conn.execute(
                "INSERT INTO public.ledger_fx_settlements (donation_id, streamer_id, provider, currency, amount_minor, "
                "provisional_inr_paise, provisional_rate, settled_inr_paise, actual_rate, difference_paise, "
                "gross_entry_id, evidence_kind, evidence_line_id, evidence_match_id, evidence_ref) VALUES "
                "(gen_random_uuid(), gen_random_uuid(), 'razorpay', 'USD', 10, 900, 90, 1000, 100, 100, -98, "
                "'razorpay_settlement_line', %s, %s, 'MIGTEST0098')", (line, match))
        with pytest.raises(Exception, match="downgrade of 0098 refused"):
            command.downgrade(cfg, module.down_revision)
        assert _version() == "0098" and _fx_0098() == after
        _clear_fx_0098()
        command.downgrade(cfg, module.down_revision)
        assert _fx_0098() == before
    finally:
        _clear_fx_0098()
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0100: the admin summary's payout-block reasons and the FX readers' settled marker ──
def _ledger_readers() -> dict:
    """{name: (md5(prosrc), everything else the catalog holds about it)} of 0093's three readers."""
    with _owner() as conn:
        return {r[0]: r[1:] for r in conn.execute(
            "SELECT proname, md5(prosrc), pg_get_userbyid(proowner), proacl::text, proconfig, prosecdef, provolatile, "
            "pg_get_function_identity_arguments(oid), pg_get_function_result(oid) FROM pg_proc WHERE proname IN "
            "('ledger_admin_summary', 'ledger_admin_entries', 'ledger_admin_fx') "
            "AND pronamespace = 'public'::regnamespace")}


def test_0100_round_trip_replaces_two_reader_bodies_and_restores_0093s(monkeypatch):
    """0100 changes the body of two readers and nothing else about them; the downgrade restores both. Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, "0099")
        before = _ledger_readers()
        command.upgrade(cfg, "0100")
        after = _ledger_readers()
        assert {n for n in before if before[n][0] != after[n][0]} == {"ledger_admin_summary", "ledger_admin_fx"}
        assert {n: v[1:] for n, v in after.items()} == {n: v[1:] for n, v in before.items()}
        command.downgrade(cfg, "0099")
        assert _ledger_readers() == before
        command.downgrade(cfg, "0093")
        assert _ledger_readers() == before  # the bodies 0093 itself created
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0101: platform reserve records ──
_RESERVE = ("ledger_platform_reserve_movements", "ledger_platform_reserve_limits")


def _reserve_objects() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT count(*) FROM pg_class WHERE relname = ANY(%s)", (list(_RESERVE),)).fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_proc WHERE proname LIKE 'ledger\\_platform\\_reserve%'"
                             ).fetchone()[0])


def _clear_reserve() -> None:
    with _owner() as conn, conn.transaction():
        for t in _RESERVE:
            if conn.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{t}",)).fetchone()[0]:
                conn.execute(f"ALTER TABLE public.{t} DISABLE TRIGGER USER")
                conn.execute(f"DELETE FROM public.{t}")
                conn.execute(f"ALTER TABLE public.{t} ENABLE TRIGGER USER")


def test_0101_round_trip_and_the_downgrade_refuses_while_a_reserve_row_exists(monkeypatch):
    """0101 adds two tables and three owner-only functions; the downgrade refuses while a limits or a movement row
    exists (a limits row alone is enough) and otherwise removes everything. Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, "0100")
        assert _reserve_objects() == (0, 0)
        command.upgrade(cfg, "0101")
        assert _reserve_objects() == (2, 3)
        with _owner() as conn:
            conn.execute("SELECT public.ledger_platform_reserve_limits_set(0, 10, 10, NULL, 'migration test 0101')")
        with pytest.raises(Exception, match="downgrade of 0101 refused"):
            command.downgrade(cfg, "0100")
        with _owner() as conn:
            assert conn.execute("SELECT o_result FROM public.ledger_platform_reserve_record('fund', 5, "
                                "'migration test 0101', 'e', repeat('a', 64), 'MIGTEST0101')").fetchone()[0] == "recorded"
        with pytest.raises(Exception, match="downgrade of 0101 refused"):
            command.downgrade(cfg, "0100")
        assert _version() == "0101" and _reserve_objects() == (2, 3)
        _clear_reserve()
        command.downgrade(cfg, "0100")
        assert _reserve_objects() == (0, 0)
    finally:
        _clear_reserve()
# ── Partner Program 11.14: the agency profile and contacts (migration 0119) ──
AGENCY_PROFILE = "0119"


def _profile_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT count(*) FROM pg_class WHERE relname IN ('agency_profiles', "
                             "'agency_profile_events')").fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_trigger WHERE tgname = 'agency_profile_seed'").fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN "
                             "('agency_profile_update', 'agency_profile_logo_set', 'agency_profile_seed')"
                             ).fetchone()[0])


def _approved_agency(conn, name: str, email: str) -> str:
    gid = conn.execute("INSERT INTO public.agencies (name, country_code) VALUES (%s, 'IN') RETURNING id",
                       (name,)).fetchone()[0]
    application = _agency_application(conn, email)
    conn.execute("UPDATE public.agency_applications SET review_status = 'approved', reviewed_at = now(), "
                 "agency_id = %s WHERE id = %s", (gid, application))
    return gid


def test_agency_profile_round_trip_seeds_agencies_and_refuses_while_a_change_is_recorded(monkeypatch):
    """Head-agnostic: down to its base and back. The upgrade backfills a profile for an agency approved before it, a
    later approval seeds one through the trigger, and the downgrade refuses, changing nothing, while a change is
    recorded."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(AGENCY_PROFILE).down_revision
    try:
        command.downgrade(cfg, base)
        assert _profile_state() == (0, 0, 0)
        with _owner() as conn:
            old = _approved_agency(conn, "Migtest Profile Old", "migtest0119-old@example.invalid")
        command.upgrade(cfg, AGENCY_PROFILE)
        assert _profile_state() == (2, 1, 3)
        with _owner() as conn:
            assert conn.execute("SELECT contact_name, contact_email, description FROM public.agency_profiles "
                                "WHERE agency_id = %s", (old,)).fetchone() == ("Rep", "migtest0119-old@example.invalid",
                                                                              "d")  # backfilled
            new = _approved_agency(conn, "Migtest Profile New", "migtest0119-new@example.invalid")
            assert conn.execute("SELECT count(*) FROM public.agency_profiles WHERE agency_id = %s",
                                (new,)).fetchone()[0] == 1  # seeded by the trigger at approval
            acct = conn.execute("INSERT INTO public.agency_accounts (agency_id, email, password_hash) VALUES "
                                "(%s, 'migtest0119@example.invalid', %s) RETURNING id", (new, "x" * 40)).fetchone()[0]
            conn.execute("INSERT INTO public.agency_profile_events (agency_id, actor_account_id, fields) "
                         "VALUES (%s, %s, ARRAY['website'])", (new, acct))
        try:
            with pytest.raises(Exception, match="downgrade of 0119 stopped"):
                command.downgrade(cfg, base)
            assert _profile_state() == (2, 1, 3)
        finally:
            with _owner() as conn:
                conn.execute("ALTER TABLE public.agency_profile_events DISABLE TRIGGER agency_profile_events_append_only")
                conn.execute("DELETE FROM public.agency_profile_events WHERE agency_id = %s", (new,))
                conn.execute("ALTER TABLE public.agency_profile_events ENABLE TRIGGER agency_profile_events_append_only")
        command.downgrade(cfg, base)
        assert _profile_state() == (0, 0, 0)
        with _owner() as conn:
            conn.execute("DELETE FROM public.agency_accounts WHERE id = %s", (acct,))
            conn.execute("DELETE FROM public.agency_applications WHERE agency_id = ANY(%s)", ([old, new],))
            conn.execute("DELETE FROM public.agencies WHERE id = ANY(%s)", ([old, new],))
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0102: the creator fee needs its grant in the database; the rate history reader ──
def _fee_functions() -> dict:
    with _owner() as conn:
        return {r[0]: r[1:] for r in conn.execute(
            "SELECT proname, md5(prosrc), pg_get_userbyid(proowner), proacl::text, proconfig, prosecdef, provolatile, "
            "pg_get_function_identity_arguments(oid), pg_get_function_result(oid) FROM pg_proc WHERE proname IN "
            "('ledger_creator_rate_set', 'ledger_admin_creator_rates') AND pronamespace = 'public'::regnamespace")}


def test_0102_round_trip_changes_one_body_adds_one_reader_and_restores_0067s(monkeypatch):
    """0102 changes the body of ledger_creator_rate_set and nothing else about it, and adds the history reader with the
    same owner and settings; the downgrade restores 0067's body exactly. A rate stored without a grant and one that
    starts after more than 366 days (0102's limit for new changes) survive both ways unchanged. (Entries and figures: backend/tests/payments/test_ledger_creator_fee_db.py.) Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    sid = None
    rows = "SELECT to_jsonb(r) FROM public.ledger_creator_rates r WHERE r.streamer_id = %s"
    try:
        command.downgrade(cfg, "0101")
        before = _fee_functions()
        assert set(before) == {"ledger_creator_rate_set"}
        with _owner() as conn:
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, status, kyc_track) VALUES "
                               "('authtest-fee-0102', 'Fee 0102 test', 'active', 'legacy') RETURNING id").fetchone()[0]
            with conn.transaction():
                conn.execute("SELECT set_config('hyperchat.ledger_rate_writer', 'ledger_creator_rate_set', true)")
                conn.execute("INSERT INTO public.ledger_creator_rates (streamer_id, fee_bp, tds_bp, effective_from, "
                             "previous_fee_bp, previous_tds_bp, actor_user_id, actor_email, reason) VALUES (%s, 1000, "
                             "0, now(), 1100, 0, gen_random_uuid(), 'mig@authtest.invalid', 'test: no grant recorded'), "
                             "(%s, 900, 0, now() + interval '800 days', 1000, 0, gen_random_uuid(), "
                             "'mig@authtest.invalid', 'test: far beyond the later limit')", (sid, sid))
            stored = conn.execute(rows, (sid,)).fetchall()
        assert len(stored) == 2
        command.upgrade(cfg, "0102")
        after = _fee_functions()
        old, new = before["ledger_creator_rate_set"], after["ledger_creator_rate_set"]
        assert old[0] != new[0] and old[1:] == new[1:]
        reader = after["ledger_admin_creator_rates"]
        assert reader[1:6] == (*new[1:5], "s")  # owner, ACL, settings, definer; STABLE
        with _owner() as conn:
            assert conn.execute(rows, (sid,)).fetchall() == stored
        command.downgrade(cfg, "0101")
        assert _fee_functions() == before
        with _owner() as conn:
            assert conn.execute(rows, (sid,)).fetchall() == stored
    finally:
        try:
            with _owner() as conn, conn.transaction():
                conn.execute("ALTER TABLE public.ledger_creator_rates DISABLE TRIGGER ledger_creator_rates_append_only")
                conn.execute("DELETE FROM public.ledger_creator_rates WHERE streamer_id = %s", (sid,))
                conn.execute("ALTER TABLE public.ledger_creator_rates ENABLE TRIGGER ledger_creator_rates_append_only")
                conn.execute("DELETE FROM public.streamers WHERE id = %s", (sid,))
        finally:  # a failed clean-up must not leave later tests on 0101
            command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── Partner Program: international agency support (migration 0103) ──
AGENCY_COUNTRIES = "0103"


def _countries_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT to_regclass('public.agency_payout_countries') IS NOT NULL").fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_trigger WHERE tgname LIKE '%currency_known'").fetchone()[0])


def test_agency_countries_round_trip_and_the_downgrade_refuses_while_a_country_exists(monkeypatch):
    """Head-agnostic: down to its base revision and back. A country row blocks the downgrade; the seed never does."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(AGENCY_COUNTRIES).down_revision
    try:
        command.downgrade(cfg, base)
        assert _countries_state() == (False, 0)
        command.upgrade(cfg, AGENCY_COUNTRIES)
        assert _countries_state() == (True, 2)
        with _owner() as conn:
            conn.execute("INSERT INTO public.agency_payout_countries (country_code, payouts_enabled, currencies, "
                         "evidence, reason, recorded_by) VALUES ('ZZ', false, '{}', '{\"t\": 1}', "
                         "'migration test', 'test')")
        with pytest.raises(Exception, match="downgrade of 0103 stopped"):
            command.downgrade(cfg, base)
        assert _countries_state() == (True, 2)
    finally:
        with _owner() as conn, conn.transaction():
            conn.execute("ALTER TABLE public.agency_payout_countries DISABLE TRIGGER "
                         "agency_payout_countries_append_only")
            conn.execute("DELETE FROM public.agency_payout_countries WHERE reason = 'migration test'")
            conn.execute("ALTER TABLE public.agency_payout_countries ENABLE TRIGGER agency_payout_countries_append_only")
        command.upgrade(cfg, "head")


# ── Partner Program G7: agency verification and affiliation activation (migration 0104) ──
AGENCY_VERIFICATION = "0104"


def _verification_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT count(*) FROM information_schema.columns WHERE table_name = "
                             "'agency_payee_verifications' AND column_name IN ('action', 'account_last4')").fetchone()[0],
                conn.execute("SELECT to_regprocedure('public.agency_affiliation_activate(uuid,uuid)') IS NOT NULL"
                             ).fetchone()[0],
                conn.execute("SELECT pg_get_functiondef('public.agency_invoice_decide(uuid,uuid,text,text)'::regprocedure)"
                             " LIKE '%agency_verified(%'").fetchone()[0])


def test_agency_verification_round_trip_and_the_downgrade_refuses_while_an_event_exists(monkeypatch):
    """Head-agnostic: down to its base and back; the base's decide is restored. A verification event blocks it."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(AGENCY_VERIFICATION).down_revision
    try:
        command.downgrade(cfg, base)
        assert _verification_state() == (0, False, False)
        command.upgrade(cfg, AGENCY_VERIFICATION)
        assert _verification_state() == (2, True, True)
        with _owner() as conn:
            agency = conn.execute("INSERT INTO public.agencies (name, country_code) VALUES ('Mig V', 'IN') "
                                  "RETURNING id").fetchone()[0]
            user = conn.execute("INSERT INTO public.users (email) VALUES ('migtest90-u@x.invalid') RETURNING id"
                                ).fetchone()[0]
            conn.execute("INSERT INTO public.agency_payee_verifications (agency_id, evidence, verified_by, action, "
                         "reason) VALUES (%s, '{\"t\": 1}', %s, 'revoked', 'migration test')", (agency, user))
        with pytest.raises(Exception, match="downgrade of 0104 stopped"):
            command.downgrade(cfg, base)
        assert _verification_state() == (2, True, True)
    finally:
        with _owner() as conn, conn.transaction():
            conn.execute("ALTER TABLE public.agency_payee_verifications DISABLE TRIGGER USER")
            conn.execute("DELETE FROM public.agency_payee_verifications WHERE reason = 'migration test'")
            conn.execute("ALTER TABLE public.agency_payee_verifications ENABLE TRIGGER USER")
            conn.execute("DELETE FROM public.agencies WHERE name = 'Mig V'")
            conn.execute("DELETE FROM public.users WHERE email = 'migtest90-u@x.invalid'")
        command.upgrade(cfg, "head")


# ── Partner Program G2: the funds-control eligibility writer (migration 0105) ──
AGENCY_ELIGIBILITY = "0105"


def _eligibility_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT to_regclass('public.agency_finance_switches') IS NOT NULL").fetchone()[0],
                conn.execute("SELECT to_regprocedure('public.agency_commission_eligibility_post(uuid)') IS NOT NULL"
                             ).fetchone()[0])


def test_agency_eligibility_round_trip_and_the_downgrade_refuses_while_a_switch_exists(monkeypatch):
    """Head-agnostic: down to its base and back. A switch record blocks the downgrade."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(AGENCY_ELIGIBILITY).down_revision
    try:
        command.downgrade(cfg, base)
        assert _eligibility_state() == (False, False)
        command.upgrade(cfg, AGENCY_ELIGIBILITY)
        assert _eligibility_state() == (True, True)
        with _owner() as conn:
            conn.execute("INSERT INTO public.agency_finance_switches (switch, enabled, evidence, reason) "
                         "VALUES ('eligibility', false, '{\"t\": 1}', 'migration test')")
        with pytest.raises(Exception, match="downgrade of 0105 stopped"):
            command.downgrade(cfg, base)
        assert _eligibility_state() == (True, True)
    finally:
        with _owner() as conn, conn.transaction():
            conn.execute("ALTER TABLE public.agency_finance_switches DISABLE TRIGGER agency_finance_switches_append_only")
            conn.execute("DELETE FROM public.agency_finance_switches WHERE reason = 'migration test'")
            conn.execute("ALTER TABLE public.agency_finance_switches ENABLE TRIGGER agency_finance_switches_append_only")
        command.upgrade(cfg, "head")


# ── Partner Program item 12: agency payment records (migration 0106) ──
AGENCY_PAYMENTS = "0106"


def _payments_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT to_regclass('public.agency_invoice_payments') IS NOT NULL").fetchone()[0],
                conn.execute("SELECT pg_get_constraintdef(oid) LIKE '%paid%' FROM pg_constraint "
                             "WHERE conname = 'agency_invoices_state_check'").fetchone()[0],
                conn.execute("SELECT count(*) FROM information_schema.routines WHERE routine_name = "
                             "'agency_invoice_balance' AND specific_schema = 'public'").fetchone()[0])


def test_agency_payments_round_trip_restores_its_base(monkeypatch):
    """Head-agnostic: down to its base (no 'paid', the 0080 balance) and back."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(AGENCY_PAYMENTS).down_revision
    try:
        command.downgrade(cfg, base)
        assert _payments_state() == (False, False, 1)
        command.upgrade(cfg, AGENCY_PAYMENTS)
        assert _payments_state() == (True, True, 1)
    finally:
        command.upgrade(cfg, "head")


# ── 0107, ALERT-1: alert delivery reliability ──
_ALERT_FNS_0107 = ("system_alert_claim", "system_alert_delivered", "system_alert_rearm", "payment_launch_readiness")


def _alert_functions_0107() -> dict:
    with psycopg.connect(_libpq(DSN)) as conn:
        return dict(conn.execute("SELECT proname, pg_get_functiondef(oid) || coalesce(proacl::text, '') FROM pg_proc WHERE "
                                 "pronamespace = 'public'::regnamespace AND proname = ANY(%s)", (list(_ALERT_FNS_0107),)))


def test_0107_never_resends_a_given_up_alert_and_its_downgrade_keeps_every_alert(monkeypatch):
    """The upgrade ends only what 0054 had given up (Q-57: not sent again); what still waited is claimable. The
    downgrade restores the four functions exactly, keeps every alert, gives what waits a fresh 0054 budget and never
    sends what had ended. Head-agnostic."""
    (path,) = (DATABASE / "migrations" / "versions").glob("0107_*.py")
    before_rev = re.search(r'^down_revision = "(\w+)"', path.read_text(encoding="utf-8"), re.M).group(1)
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()

    def alert(code: str, attempts: int, delivered: bool = False) -> None:
        with _owner() as conn:
            conn.execute("INSERT INTO public.system_alerts (source, severity, message, context, notified_at) VALUES "
                         "('migtest0107', 'critical', %s, jsonb_build_object('kind', 'job_failed', 'delivery_attempts', "
                         "%s::int), CASE WHEN %s THEN now() END)", (code, attempts, delivered))

    def alerts() -> dict:
        with _owner() as conn:
            return {r[0]: r[1:] for r in conn.execute(
                "SELECT message, context ->> 'delivery_state', (context ->> 'delivery_attempts')::int, "
                "notified_at IS NULL FROM public.system_alerts WHERE source = 'migtest0107'")}

    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, before_rev)
        before = _alert_functions_0107()
        alert("given_up", 5)
        alert("waiting", 3)
        alert("sent", 5, delivered=True)
        with _owner() as conn:  # abandoned by 0054's own function: five failed tries, and one refused (a 4xx)
            for code, outcomes in (("tried_five", ["retryable"] * 5), ("refused_once", ["permanent"])):
                alert(code, 0)
                (aid,) = conn.execute("SELECT id FROM public.system_alerts WHERE source = 'migtest0107' AND message = %s",
                                      (code,)).fetchone()
                assert [conn.execute("SELECT public.system_alert_delivered(%s, %s, 'discord_not_found')",
                                     (aid, o)).fetchone()[0] for o in outcomes][-1] == "given_up"
        command.upgrade(cfg, "0107")
        with _owner() as conn:  # 12-15 review: each abandoned critical alert is in the banner's count, by the one rule
            health = conn.execute("SELECT public.alert_delivery_health()").fetchone()[0]
            unsendable = "public.system_alert_delivery_status(notified_at, context) = 'manual_resolution_required'"
            ours = conn.execute(f"SELECT count(*) FROM public.system_alerts WHERE source = 'migtest0107' AND {unsendable} "
                                "AND severity = 'critical'").fetchone()[0]
            everyone = conn.execute(f"SELECT count(*) FROM public.system_alerts WHERE notified_at IS NULL AND {unsendable} "
                                    "AND severity = 'critical'").fetchone()[0]
        assert ours == 3 and health["critical_unsendable"] == everyone >= 3
        for code in ("tried_five", "refused_once"):
            assert alerts()[code] == ("given_up_before_upgrade", 5, True), code
        assert {k: v for k, v in alerts().items() if k in ("given_up", "waiting", "sent")} == {
            "given_up": ("given_up_before_upgrade", 5, True), "waiting": (None, 3, True), "sent": (None, 5, False)}
        assert all(v != before[k] for k, v in _alert_functions_0107().items())
        with _owner() as conn:  # no row from the migration: the fresh-start data load refuses a target with rows
            assert conn.execute("SELECT count(*) FROM public.alert_delivery_state").fetchone()[0] == 0
        with _owner() as conn:  # what 0054 gave up comes back as an open item, never hidden
            assert conn.execute("SELECT public.system_alert_delivery_status(notified_at, context) FROM "
                                "public.system_alerts WHERE source = 'migtest0107' AND message = 'given_up'"
                                ).fetchone()[0] == "manual_resolution_required"
        alert("many_tries", 40)  # 0107 has no budget per alert
        command.downgrade(cfg, before_rev)
        assert {k: v for k, v in alerts().items() if k not in ("tried_five", "refused_once")} == {
            "given_up": ("given_up_before_upgrade", 5, True), "waiting": (None, 0, True),
            "sent": (None, 5, False), "many_tries": (None, 0, True)}
        with _owner() as conn:  # the count the fresh budget replaced is kept
            assert conn.execute("SELECT context -> 'delivery_history' -> 0 ->> 'delivery_attempts' FROM "
                                "public.system_alerts WHERE source = 'migtest0107' AND message = 'many_tries'"
                                ).fetchone()[0] == "40"
        assert _alert_functions_0107() == before
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.system_alerts WHERE source = 'migtest0107'")
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def test_0108_classifies_no_agency_by_itself_and_its_downgrade_refuses_while_a_classification_exists(monkeypatch):
    """No default and no backfill: an agency from before stays unclassified. The downgrade refuses, changing nothing,
    while an event exists; without one it leaves 0107's schema. Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision("0108").down_revision

    def state() -> tuple:
        with _owner() as conn:
            return (conn.execute("SELECT to_regclass('public.agency_classification_events')::text, "
                                 "to_regproc('public.agency_classify')::text, (SELECT count(*) FROM "
                                 "information_schema.columns WHERE table_name = 'agencies' AND column_name = "
                                 "'classification')").fetchone(),
                    "agency.classify" in conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname "
                                                      "= 'stepup_challenges_action_check'").fetchone()[0])
    gid = uid = None
    try:
        command.downgrade(cfg, base)
        assert state() == ((None, None, 0), False)
        with _owner() as conn:
            gid = conn.execute("INSERT INTO public.agencies (name, country_code) VALUES ('Migtest 0108', 'IN') "
                               "RETURNING id").fetchone()[0]
            uid = conn.execute("INSERT INTO public.users (email, role) VALUES ('migtest108@example.invalid', 'admin') "
                               "RETURNING id").fetchone()[0]
        command.upgrade(cfg, "0108")
        there = state()
        assert there == (("agency_classification_events", "agency_classify", 1), True)
        with _owner() as conn:
            assert conn.execute("SELECT classification FROM public.agencies WHERE id = %s", (gid,)).fetchone()[0] is None
            assert conn.execute("SELECT public.agency_classify(%s, %s, 'test', 'migration test')",
                                (gid, uid)).fetchone()[0] == "step_up_required"  # draft, and no passkey: refused
            conn.execute("INSERT INTO public.agency_classification_events (agency_id, classification, actor_user_id, "
                         "grant_id, reason) VALUES (%s, 'test', %s, gen_random_uuid(), 'migration test')", (gid, uid))
        with pytest.raises(Exception, match="downgrade of 0108 stopped"):
            command.downgrade(cfg, base)
        assert state() == there
    finally:
        command.upgrade(cfg, "0108")
        with _owner() as conn:
            conn.execute("ALTER TABLE public.agency_classification_events DISABLE TRIGGER "
                         "agency_classification_events_append_only")
            conn.execute("DELETE FROM public.agency_classification_events WHERE agency_id = %s", (gid,))
            conn.execute("ALTER TABLE public.agency_classification_events ENABLE TRIGGER "
                         "agency_classification_events_append_only")
            conn.execute("DELETE FROM public.agencies WHERE id = %s", (gid,))
            conn.execute("DELETE FROM public.users WHERE id = %s", (uid,))
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── GP-07: the creator's preferred gateway (migration 0109) ──
GP07 = "0109"


def _preference_column() -> bool:
    with _owner() as conn:
        return conn.execute("SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' "
                            "AND table_name = 'streamers' AND column_name = 'preferred_gateway')").fetchone()[0]


def test_gp07_round_trip_checks_the_value_and_refuses_a_downgrade_that_would_drop_a_preference(monkeypatch):
    """Head-agnostic: down to its base and back. Only razorpay / stripe / NULL fit; a stored preference blocks the
    downgrade (it would vanish silently)."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(GP07).down_revision
    try:
        command.downgrade(cfg, base)
        assert not _preference_column()
        command.upgrade(cfg, GP07)
        assert _preference_column()
        with _owner() as conn:
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) "
                               "VALUES ('migtest-gp07', 'GP07') RETURNING id").fetchone()[0]
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute("UPDATE public.streamers SET preferred_gateway = 'paypal' WHERE id = %s", (sid,))
        with _owner() as conn:
            conn.execute("UPDATE public.streamers SET preferred_gateway = 'stripe' WHERE id = %s", (sid,))
        with pytest.raises(Exception, match="downgrade of 0109 stopped"):
            command.downgrade(cfg, base)
        assert _preference_column()
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest-gp07'")
        command.upgrade(cfg, "head")
def test_0110_classifies_no_creator_by_itself_and_its_downgrade_refuses_while_a_classification_exists(monkeypatch):
    """No default and no backfill: a creator from before has no row. The downgrade refuses, changing nothing, while an
    event exists; without one it leaves the previous schema. Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision("0110").down_revision

    def state() -> tuple:
        with _owner() as conn:
            return (conn.execute("SELECT to_regclass('public.creator_classification_events')::text, "
                                 "to_regproc('public.creator_classify')::text").fetchone(),
                    "creator.classify" in conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE "
                                                       "conname = 'stepup_challenges_action_check'").fetchone()[0])
    sid = uid = None
    try:
        command.downgrade(cfg, base)
        assert state() == ((None, None), False)
        with _owner() as conn:
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) VALUES ('migtest0110', "
                               "'Migtest 0110') RETURNING id").fetchone()[0]
            uid = conn.execute("INSERT INTO public.users (email, role) VALUES ('migtest110@example.invalid', 'admin') "
                               "RETURNING id").fetchone()[0]
        command.upgrade(cfg, "0110")
        there = state()
        assert there == (("creator_classification_events", "creator_classify"), True)
        with _owner() as conn:
            assert conn.execute("SELECT count(*) FROM public.creator_classification_events").fetchone()[0] == 0
            assert conn.execute("SELECT public.creator_classify(ARRAY[%s::uuid], %s, 'test', 'migration test')",
                                (sid, uid)).fetchone()[0] == "step_up_required"  # draft, and no passkey: refused
            conn.execute("INSERT INTO public.creator_classification_events (streamer_id, classification, actor_user_id, "
                         "grant_id, reason) VALUES (%s, 'test', %s, gen_random_uuid(), 'migration test')", (sid, uid))
        with pytest.raises(Exception, match="downgrade of 0110 stopped"):
            command.downgrade(cfg, base)
        assert state() == there
    finally:
        command.upgrade(cfg, "0110")
        with _owner() as conn:
            conn.execute("ALTER TABLE public.creator_classification_events DISABLE TRIGGER "
                         "creator_classification_events_append_only")
            conn.execute("DELETE FROM public.creator_classification_events WHERE streamer_id = %s", (sid,))
            conn.execute("ALTER TABLE public.creator_classification_events ENABLE TRIGGER "
                         "creator_classification_events_append_only")
            conn.execute("DELETE FROM public.streamers WHERE id = %s", (sid,))
            conn.execute("DELETE FROM public.users WHERE id = %s", (uid,))
        command.upgrade(cfg, "head")


# ── 0111: the read-only role may run the payable-balance calculation ──
def _all_rights() -> tuple[set, set, list]:
    """Every runtime role's EXECUTE on every function and its rights on every table in public, and every function's
    body and settings: the whole database, so nothing 0111 was not meant to change can hide."""
    with _owner() as conn:
        execute = set(conn.execute(
            "SELECT r.rolname, p.oid::regprocedure::text FROM pg_proc p CROSS JOIN (SELECT rolname FROM pg_roles WHERE "
            "rolname LIKE 'hyperchat\\_%' UNION ALL SELECT 'public') r WHERE p.pronamespace = 'public'::regnamespace "
            "AND has_function_privilege(r.rolname, p.oid, 'EXECUTE')").fetchall())
        tables = set(conn.execute(
            "SELECT r.rolname, c.oid::regclass::text, v.priv FROM pg_class c CROSS JOIN (SELECT rolname FROM pg_roles "
            "WHERE rolname LIKE 'hyperchat\\_%' UNION ALL SELECT 'public') r CROSS JOIN unnest(ARRAY['SELECT', "
            "'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE']) v(priv) WHERE c.relnamespace = 'public'::regnamespace "
            "AND c.relkind IN ('r', 'p', 'v', 'm') AND has_table_privilege(r.rolname, c.oid, v.priv)").fetchall())
        bodies = conn.execute("SELECT p.oid::regprocedure::text, md5(p.prosrc), p.prosecdef, p.provolatile, p.proconfig "
                              "FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace ORDER BY 1").fetchall()
    return execute, tables, bodies


def test_0111_gives_the_read_only_role_two_functions_and_nobody_anything_else(monkeypatch):
    """Compared over every role, function and table: exactly two EXECUTE rights appear, and the downgrade removes
    exactly them. (What the role can and cannot do with them: backend/tests/payments/test_ledger_payable_read_db.py.)"""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    before_0111 = ScriptDirectory.from_config(cfg).get_revision("0111").down_revision
    try:
        command.downgrade(cfg, before_0111)
        execute, tables, bodies = _all_rights()
        assert execute and tables and bodies
        command.upgrade(cfg, "0111")
        new = _all_rights()
        assert new[0] - execute == {("hyperchat_readonly", "ledger_payout_figures(uuid,timestamp with time zone)"),
                                    ("hyperchat_readonly", "ledger_rule_tds(bigint,integer)")}
        assert execute <= new[0] and new[1:] == (tables, bodies)
        command.downgrade(cfg, before_0111)
        assert _all_rights() == (execute, tables, bodies)
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def test_0112_stores_its_own_start_and_its_downgrade_refuses_while_a_delivery_exists(monkeypatch):
    """The start is the migration's time, so nothing from before is ever collected. The downgrade refuses, changing
    nothing, while a delivery exists; without one it leaves no object behind. Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision("0112").down_revision

    def objects() -> int:
        with _owner() as conn:
            return conn.execute("SELECT (SELECT count(*) FROM pg_class WHERE relname LIKE 'email\\_deliver%' AND relkind = 'r') "
                                "+ (SELECT count(*) FROM pg_proc WHERE proname LIKE 'email\\_delivery\\_%')").fetchone()[0]
    try:
        command.downgrade(cfg, base)
        assert objects() == 0
        with _owner() as conn:
            before = conn.execute("SELECT clock_timestamp()").fetchone()[0]
        command.upgrade(cfg, "0112")
        assert objects() == 10  # two tables, eight functions
        with _owner() as conn:
            assert conn.execute("SELECT count(*), bool_and(start_at >= %s) FROM public.email_delivery_state",
                                (before,)).fetchone() == (1, True)
            conn.execute("INSERT INTO public.email_deliveries (kind, subject_id, status_shown, as_of) VALUES "
                         "('application_received', gen_random_uuid(), 'submitted', now())")
        with pytest.raises(Exception, match="downgrade of 0112 stopped"):
            command.downgrade(cfg, base)
        assert objects() == 10 and _version() == "0112"
    finally:
        command.upgrade(cfg, "0112")
        with _owner() as conn:
            conn.execute("DELETE FROM public.email_deliveries")
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def test_0113_round_trip_and_its_downgrade_refuses_while_a_release_exists(monkeypatch):
    """Down and back leaves no object and takes the step-up action away and back; the downgrade refuses, changing
    nothing, while a release is recorded. Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision("0113").down_revision

    def state() -> tuple:
        with _owner() as conn:
            return conn.execute(
                "SELECT to_regclass('public.agency_commission_releases') IS NOT NULL, (SELECT count(*) FROM pg_proc "
                "WHERE proname IN ('agency_commission_releasable', 'agency_commission_release')), "
                "(SELECT pg_get_constraintdef(oid) LIKE '%%agency.commission.release%%' FROM pg_constraint "
                "WHERE conname = 'stepup_challenges_action_check')").fetchone()
    agency = None
    try:
        command.downgrade(cfg, base)
        assert state() == (False, 0, False)
        command.upgrade(cfg, "0113")
        assert state() == (True, 2, True)
        with _owner() as conn:
            agency = conn.execute("INSERT INTO public.agencies (name, country_code) VALUES ('Migtest Release', 'IN') "
                                  "RETURNING id").fetchone()[0]
            lift = conn.execute("INSERT INTO public.agency_commission_hold_lifts (agency_id, basis, currency, "
                                "accrual_count, net_minor, note) VALUES (%s, 'active_at_checkout', 'INR', 1, 1, 'm') "
                                "RETURNING id", (agency,)).fetchone()[0]
            conn.execute("INSERT INTO public.agency_commission_releases (lift_id, agency_id, actor_user_id, grant_id, "
                         "digest) VALUES (%s, %s, gen_random_uuid(), gen_random_uuid(), repeat('a', 64))", (lift, agency))
            with pytest.raises(Exception, match="append-only"), conn.transaction():
                conn.execute("UPDATE public.agency_commission_releases SET actor_user_id = gen_random_uuid()")
        with pytest.raises(Exception, match="downgrade of 0113 stopped"):
            command.downgrade(cfg, base)
        assert state() == (True, 2, True) and _version() == "0113"
    finally:
        command.upgrade(cfg, "0113")
        if agency:
            with _owner() as conn:
                for table in ("agency_commission_releases", "agency_commission_hold_lifts"):
                    conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {table}_append_only")
                    conn.execute(f"DELETE FROM public.{table} WHERE agency_id = %s", (agency,))
                    conn.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {table}_append_only")
                conn.execute("DELETE FROM public.agencies WHERE id = %s", (agency,))
        command.upgrade(cfg, "head")
    assert _version() == HEAD


@pytest.mark.parametrize("missing", ["REVOKE hyperchat_history FROM hyperchat_owner",
                                     "GRANT hyperchat_history TO hyperchat_owner WITH SET FALSE"])
def test_0114_stops_and_changes_nothing_without_its_membership(monkeypatch, missing):
    """roles.sql runs before the upgrade (Q-87): without the membership it grants, the whole upgrade is rolled back. It
    fails while the reader holds CREATE on the schema (Q-89), which the rollback takes away with every other right."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision("0114").down_revision
    command.downgrade(cfg, base)
    with psycopg.connect(os.environ["HYPERCHAT_TEST_VERIFY_ADMIN"], autocommit=True) as admin:
        try:
            admin.execute(missing)
            with pytest.raises(Exception, match="permission denied to set role"):
                command.upgrade(cfg, "0114")
            assert _version() == base and "admin_account_events" not in _tables()
            with _owner() as conn:
                assert conn.execute("SELECT has_schema_privilege('hyperchat_history', 'public', 'CREATE'), count(*) FROM "
                                    "pg_shdepend WHERE refobjid = 'hyperchat_history'::regrole AND dbid = (SELECT oid FROM "
                                    "pg_database WHERE datname = current_database())").fetchone() == (False, 0)
        finally:
            admin.execute("GRANT hyperchat_history TO hyperchat_owner WITH ADMIN FALSE, INHERIT FALSE, SET TRUE")
            command.upgrade(cfg, "head")


def test_0114_round_trip_keeps_who_and_its_downgrade_refuses_while_a_change_is_recorded(monkeypatch):
    """Down and back leaves no object and restores the nine foreign keys; a deleted account stays named; the downgrade
    refuses, changing nothing, while a change is recorded or a history names a deleted account. Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    script = ScriptDirectory.from_config(cfg).get_revision("0114")
    base, kept = script.down_revision, script.module.KEPT_ACTORS

    def state() -> tuple:
        with _owner() as conn:
            keys = conn.execute("SELECT count(*) FROM pg_constraint WHERE contype = 'f' AND confdeltype = 'n' "
                                "AND confrelid = 'public.users'::regclass AND conname = ANY(%s)",
                                ([f"{t}_{c}_fkey" for t, c in kept],)).fetchone()[0]
            return (conn.execute("SELECT to_regclass('public.admin_account_events') IS NOT NULL, (SELECT count(*) FROM "
                                 "pg_proc WHERE proname IN ('admin_account_record', 'admin_closed_history', 'admin_google_link_record'))").fetchone()
                    + (keys,))
    def reader() -> tuple:  # what hyperchat_history (Q-87) owns and is granted in this database
        with _owner() as conn:
            return conn.execute(
                "SELECT count(*) FILTER (WHERE deptype = 'o'), count(*) FILTER (WHERE deptype = 'a'), "
                "has_schema_privilege('hyperchat_history', 'public', 'CREATE') FROM pg_shdepend WHERE refobjid = "
                "'hyperchat_history'::regrole AND dbid IN (0, (SELECT oid FROM pg_database WHERE datname = "
                "current_database()))").fetchone()
    uid = sid = None
    newest = ScriptDirectory.from_config(cfg).get_revision("0156").module  # the function's last text
    grants = 1 + sum(map(len, newest.CLOSED_COLUMNS.values()))  # USAGE on the schema, and each column
    try:
        assert len(kept) == 9 and state() == (True, 3, 0) and reader() == (1, grants, False)
        command.downgrade(cfg, base)
        assert state() == (False, 0, 9) and reader() == (0, 0, False)  # the role can then be dropped
        with _owner() as conn:  # an administrator's Google link from before 0114
            linked = conn.execute("INSERT INTO public.stepup_events (event, user_id, operator, detail, at) VALUES "
                                  "('identity_linked', gen_random_uuid(), 'migtest-who', '{\"google_email\": \"g@x.invalid\"}', "
                                  "'2026-01-02Z') RETURNING user_id, at").fetchone()
        command.upgrade(cfg, "0114")
        with _owner() as conn:
            copied = conn.execute("SELECT proof, actor_user_id, subject_id, created_at FROM public.admin_account_events "
                                  "WHERE action = 'google_account_linked' AND subject_id = %s", linked[:1]).fetchall()
            assert copied == [("operator", None, *linked)]
        command.downgrade(cfg, base)  # a copied row alone does not stop it
        command.upgrade(cfg, "0114")
        with _owner() as conn:
            assert conn.execute("SELECT actor_user_id FROM public.admin_account_events WHERE action = 'recording_started'"
                                ).fetchall() == [(None,)]
            uid = conn.execute("INSERT INTO public.users (email) VALUES ('migtest-who@authtest.invalid') "
                               "RETURNING id").fetchone()[0]
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) VALUES ('migtest-who', 'W') "
                               "RETURNING id").fetchone()[0]
            conn.execute("INSERT INTO public.creator_status_events (streamer_id, action, from_status, to_status, "
                         "actor_user_id, reason) VALUES (%s, 'suspend', 'active', 'suspended', %s, 'm')", (sid, uid))
            conn.execute("INSERT INTO public.user_invites (email, role, streamer_id, token_hash, invited_by, expires_at) "
                         "VALUES ('migtest-who-invited@authtest.invalid', 'streamer', %s, repeat('e', 64), %s, "
                         "now() + interval '1 day')", (sid, uid))
            conn.execute("INSERT INTO public.banned_donors (streamer_id, donor_name, is_active, unbanned_at, "
                         "unbanned_by_user_id) VALUES (%s, 'D', false, now(), %s)", (sid, uid))
            conn.execute("DELETE FROM public.users WHERE id = %s", (uid,))
            for table, column in (("creator_status_events", "actor_user_id"), ("user_invites", "invited_by"),
                                  ("banned_donors", "unbanned_by_user_id")):
                assert conn.execute(f"SELECT {column} FROM public.{table} WHERE streamer_id = %s",
                                    (sid,)).fetchone()[0] == uid, table
        for table in ("creator_status_events", "user_invites", "banned_donors"):  # any one of them stops the downgrade
            with pytest.raises(Exception, match="downgrade of 0114 stopped"):
                command.downgrade(cfg, base)
            with _owner() as conn:
                conn.execute(f"DELETE FROM public.{table} WHERE streamer_id = %s", (sid,))
        with _owner() as conn:
            conn.execute("DELETE FROM public.streamers WHERE id = %s", (sid,))
            conn.execute("INSERT INTO public.admin_account_events (action, actor_user_id, proof, subject_type, subject_id) "
                         "VALUES ('sessions_ended', %s, 'session', 'account', %s)", (uid, uid))
            for change in ("UPDATE public.admin_account_events SET actor_user_id = gen_random_uuid()",
                           "DELETE FROM public.admin_account_events", "TRUNCATE public.admin_account_events"):
                with pytest.raises(Exception, match="append-only"), conn.transaction():  # the table's owner too
                    conn.execute(change)
            for bad in (("account_renamed", "account", None), ("sessions_ended", "account", ["role"]),
                        ("account_changed", "account", ["email"]), ("account_changed", "account", None),
                        ("google_account_linked", "account", None)):  # the operator's, never an account's
                with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                    conn.execute("INSERT INTO public.admin_account_events (action, subject_type, changed_fields, "
                                 "actor_user_id, proof, subject_id) VALUES (%s, %s, %s, %s, 'session', %s)",
                                 (*bad, uid, uid))
        with pytest.raises(Exception, match="downgrade of 0114 stopped"):
            command.downgrade(cfg, base)
        assert state() == (True, 3, 0) and _version() == "0114"
    finally:
        command.upgrade(cfg, "0114")
        with _owner() as conn:
            for table in ("creator_status_events", "user_invites", "banned_donors"):
                conn.execute(f"DELETE FROM public.{table} WHERE streamer_id = (SELECT id FROM public.streamers "
                             "WHERE streamer_slug = 'migtest-who')")
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest-who'")
            conn.execute("DELETE FROM public.users WHERE email = 'migtest-who@authtest.invalid'")
            conn.execute("ALTER TABLE public.admin_account_events DISABLE TRIGGER admin_account_events_append_only")
            conn.execute("DELETE FROM public.admin_account_events WHERE action <> 'recording_started'")
            conn.execute("ALTER TABLE public.stepup_events DISABLE TRIGGER aaa_stepup_guard_events")
            conn.execute("DELETE FROM public.stepup_events WHERE operator = 'migtest-who'")
            conn.execute("ALTER TABLE public.stepup_events ENABLE TRIGGER aaa_stepup_guard_events")
            conn.execute("ALTER TABLE public.admin_account_events ENABLE TRIGGER admin_account_events_append_only")
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def test_0115_round_trip_changes_only_the_session_guard_and_keeps_the_rows(monkeypatch):
    """A revoked agency session takes no update from 0115 on; down and back restores 0063's body exactly and loses no
    row, revoked or not. Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision("0115").down_revision
    slide = "UPDATE public.agency_sessions SET idle_expires_at = now() + interval '2 days' WHERE token_hash = %s"
    live, revoked = "a" * 64, "b" * 64

    def guard() -> tuple:
        with _owner() as conn:
            return conn.execute("SELECT md5(prosrc), prosecdef, proowner::regrole::text, proacl::text FROM pg_proc "
                                "WHERE oid = 'public.agency_sessions_guard()'::regprocedure").fetchone()

    def slides() -> bool:
        with _owner() as conn:
            assert conn.execute(slide, (live,)).rowcount == 1  # a live session always may
            try:
                with conn.transaction():
                    return conn.execute(slide, (revoked,)).rowcount == 1
            except psycopg.errors.InsufficientPrivilege:
                return False
    agency = None
    try:
        with _owner() as conn:
            agency = conn.execute("INSERT INTO public.agencies (name, country_code) VALUES ('Migtest Sessions', 'IN') "
                                  "RETURNING id").fetchone()[0]
            account = conn.execute("INSERT INTO public.agency_accounts (agency_id, email, password_hash) VALUES "
                                   "(%s, 'migtest0115@example.invalid', repeat('h', 40)) RETURNING id",
                                   (agency,)).fetchone()[0]
            for token, at in ((live, None), (revoked, "now")):
                conn.execute("INSERT INTO public.agency_sessions (id, account_id, token_hash, csrf_token_hash, "
                             "idle_expires_at, absolute_expires_at, revoked_at) VALUES (gen_random_uuid(), %s, %s, "
                             "repeat('c', 64), now() + interval '1 day', now() + interval '9 days', %s::timestamptz)",
                             (account, token, at))
        new = guard()
        assert not slides()
        command.downgrade(cfg, base)
        old = guard()
        assert slides() and old[0] != new[0] and old[1:] == new[1:]
        command.upgrade(cfg, "0115")
        assert guard() == new and not slides()
        with _owner() as conn:
            assert conn.execute("SELECT count(*) FILTER (WHERE revoked_at IS NULL), count(*) FROM "
                                "public.agency_sessions WHERE account_id = %s", (account,)).fetchone() == (1, 2)
    finally:
        command.upgrade(cfg, "0115")
        if agency:
            with _owner() as conn:
                conn.execute("DELETE FROM public.agency_accounts WHERE agency_id = %s", (agency,))  # and its sessions
                conn.execute("DELETE FROM public.agencies WHERE id = %s", (agency,))
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def test_0116_starts_stopped_ends_old_jobs_and_its_downgrade_refuses_while_records_exist(monkeypatch):
    """Active voice_transcription jobs end as failed and the migration records nothing itself. The downgrade refuses,
    changing nothing, while a request or call exists; without one it leaves the previous schema, 0054's two functions
    included, and a later upgrade starts stopped again. Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision("0116").down_revision
    tables = ("transcription_calls", "transcription_requests", "transcription_restarts")

    def schema() -> tuple:
        with _owner() as conn:
            return conn.execute("""
                SELECT (SELECT array_agg(proname || md5(prosrc) ORDER BY proname) FROM pg_proc
                        WHERE pronamespace = 'public'::regnamespace
                          AND (proname LIKE 'transcription%' OR proname IN ('job_enqueue', 'jobs_state_guard'))),
                       (SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'jobs_kind_check'),
                       (SELECT count(*) FROM information_schema.columns
                        WHERE table_name = 'jobs' AND column_name = 'claim_no'),
                       (SELECT array_agg(a::text ORDER BY a::text) FROM pg_class, unnest(relacl) a
                        WHERE oid = 'public.donation_transcripts'::regclass),
                       to_regclass('public.transcription_calls')::text""").fetchone()

    def state() -> dict:
        with _owner() as conn:
            return conn.execute("SELECT public.transcription_state()").fetchone()[0]

    def empty() -> None:
        with _owner() as conn:
            for table in tables:
                conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {table}_append_only")
                conn.execute(f"DELETE FROM public.{table}")
                conn.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {table}_append_only")

    at_head = schema()
    try:
        empty()
        command.downgrade(cfg, base)
        before = schema()
        assert before[2] == 0 and before[4] is None and "'transcription'" not in before[1]
        with _owner() as conn:
            conn.execute("INSERT INTO public.jobs (kind, dedupe_key, max_attempts) VALUES "
                         "('voice_transcription', 'migtest0116-queued', 3)")
            conn.execute("INSERT INTO public.jobs (kind, dedupe_key, max_attempts, status, locked_by, locked_until) VALUES "
                         "('voice_transcription', 'migtest0116-running', 3, 'running', 'w', now() + interval '1 minute')")
        command.upgrade(cfg, "0116")
        there = schema()
        assert there == at_head
        assert state() == {"stopped": True, "restarted_at": None, "blocked_through": None, "donations_after": 0,
                           "requests": 0, "calls": 0}
        with _owner() as conn:
            assert conn.execute("SELECT DISTINCT status, last_error, claim_no FROM public.jobs WHERE dedupe_key LIKE "
                                "'migtest0116-%'").fetchall() == [("failed", "superseded", 0)]
            conn.execute("SELECT public.transcription_restart()")
            job = conn.execute("INSERT INTO public.transcription_requests (donation_id, request_no, job_id) VALUES "
                               "(gen_random_uuid(), 1, gen_random_uuid()) RETURNING job_id").fetchone()[0]
            conn.execute("INSERT INTO public.transcription_calls (donation_id, call_no, job_id, claim_no) "
                         "VALUES (gen_random_uuid(), 1, %s, 1)", (job,))
        assert state()["stopped"] is False
        with pytest.raises(Exception, match="downgrade of 0116 stopped"):
            command.downgrade(cfg, base)
        assert schema() == there and _version() == "0116" and state()["calls"] == state()["requests"] == 1
        empty()
        command.downgrade(cfg, base)  # without records
        assert schema() == before
        command.upgrade(cfg, "0116")
        assert state()["stopped"] is True
    finally:
        command.upgrade(cfg, "0116")
        empty()
        with _owner() as conn:
            conn.execute("DELETE FROM public.jobs WHERE dedupe_key LIKE 'migtest0116-%'")
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0117: the recorded administrator is the passkey holder ──
def _actor_guard() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT to_regclass('public.stepup_actor_records') IS NOT NULL").fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_trigger WHERE tgname = 'stepup_actor_guard'").fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_proc WHERE proname = 'stepup_actor_guard'").fetchone()[0])


def test_0117_round_trip_and_the_downgrade_refuses_while_a_proven_name_is_recorded(monkeypatch):
    """Down and back keeps every row; rows from before the upgrade get no record (never guessed); a proven record stops
    the downgrade and an unproven one does not. Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision("0117").down_revision
    event = ("INSERT INTO public.application_events (signup_id, action, actor_user_id) VALUES (%s, 'note', %s) "
             "RETURNING id::text")
    ids = ()
    try:
        command.downgrade(cfg, base)
        assert _actor_guard() == (False, 0, 0)
        with _owner() as conn:
            uid = conn.execute("INSERT INTO public.users (email, role) VALUES ('migtest0117@example.invalid', 'admin') "
                               "RETURNING id::text").fetchone()[0]
            app = conn.execute("INSERT INTO public.user_signups (name, email, mobile_number) VALUES ('M', "
                               "'migtest0117@example.invalid', '+91 90000 00009') RETURNING id::text").fetchone()[0]
            ids = (uid, app)
            old = conn.execute(event, (app, uid)).fetchone()[0]
        command.upgrade(cfg, "0117")
        assert _actor_guard() == (True, 15, 1)
        with _owner() as conn:
            new = conn.execute(event, (app, uid)).fetchone()[0]
            assert conn.execute("SELECT source_id, grant_id FROM public.stepup_actor_records WHERE source_id IN (%s, %s)",
                                (old, new)).fetchall() == [(new, None)]
            conn.execute("INSERT INTO public.stepup_actor_records (source_table, source_id, actor_user_id, grant_id) "
                         "VALUES ('migtest0117', 'x', %s, gen_random_uuid())", (uid,))
        with pytest.raises(Exception, match="downgrade of 0117 refused"):
            command.downgrade(cfg, base)
        assert _version() == "0117" and _actor_guard() == (True, 15, 1)
        with _owner() as conn, conn.transaction():
            conn.execute("ALTER TABLE public.stepup_actor_records DISABLE TRIGGER USER")
            conn.execute("DELETE FROM public.stepup_actor_records WHERE source_table = 'migtest0117'")
            conn.execute("ALTER TABLE public.stepup_actor_records ENABLE TRIGGER USER")
        command.downgrade(cfg, base)
        assert _actor_guard() == (False, 0, 0)
        with _owner() as conn:
            assert conn.execute("SELECT count(*) FROM public.application_events WHERE signup_id = %s",
                                (app,)).fetchone()[0] == 2
    finally:
        command.upgrade(cfg, "head")
        if ids:
            with _owner() as conn:
                conn.execute("DELETE FROM public.application_events WHERE signup_id = %s", (ids[1],))
                conn.execute("DELETE FROM public.user_signups WHERE id = %s", (ids[1],))
                conn.execute("DELETE FROM public.users WHERE id = %s", (ids[0],))
    assert _version() == HEAD


# ── 0118: creator sign-in data only through hyperchat_auth ──
ACL_118 = ("user_signups", "application_events", "obs_tokens", "d1_hash_import_ledger")  # what it also grants
SIGN_IN_118 = ("users", "sessions", "user_identities", "password_reset_tokens", "user_invites", "user_email_tokens")


def _sign_in_acl() -> tuple:
    """The whole ACL of the sign-in tables and of what 0118 also grants (table and column entries, as stored)."""
    with _owner() as conn:
        tables = conn.execute("""
            SELECT c.relname::text, a.grantee::regrole::text, a.privilege_type, a.is_grantable
            FROM pg_class c, aclexplode(c.relacl) a WHERE c.relnamespace = 'public'::regnamespace
              AND c.relname = ANY(%s) ORDER BY 1, 2, 3""",
                              ([*SIGN_IN_118, *ACL_118],)).fetchall()
        columns = conn.execute("""
            SELECT c.relname::text, t.attname::text, a.grantee::regrole::text, a.privilege_type
            FROM pg_class c JOIN pg_attribute t ON t.attrelid = c.oid AND NOT t.attisdropped, aclexplode(t.attacl) a
            WHERE c.relnamespace = 'public'::regnamespace AND c.relname = ANY(%s) ORDER BY 1, 2, 3, 4""",
                               ([*SIGN_IN_118, *ACL_118],)).fetchall()
        rest = conn.execute("SELECT has_function_privilege('hyperchat_auth', 'public.kyc_revoke_grace(uuid,text,uuid)', "
                            "'EXECUTE'), (SELECT count(*) FROM pg_trigger WHERE tgname = 'aab_streamers_owner_guard'), "
                            "(SELECT count(*) FROM pg_proc WHERE proname IN ('streamers_owner_guard', "
                            "'password_reset_tokens_purge', 'user_email_tokens_purge'))").fetchone()
    return tables, columns, rest


def test_0118_round_trip_restores_every_grant_exactly(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "0118")
    base = ScriptDirectory.from_config(cfg).get_revision("0118").down_revision
    try:
        command.downgrade(cfg, base)
        before = _sign_in_acl()
        assert before[2] == (False, 0, 0)
        full = {(t, r, p) for t, r, p, _ in before[0]}
        for t in SIGN_IN_118:  # migration 0007's grants, whole tables
            assert {(t, r, p) for r in ("hyperchat_app", "hyperchat_worker")
                    for p in ("SELECT", "INSERT", "UPDATE", "DELETE")} | {(t, "hyperchat_readonly", "SELECT")} <= full
        command.upgrade(cfg, "0118")
        after = _sign_in_acl()
        assert after[2] == (True, 1, 3) and after != before
        assert not {(t, r, p) for t, r, p, _ in after[0] if t in SIGN_IN_118 and p != "DELETE"
                    and r in ("hyperchat_app", "hyperchat_worker", "hyperchat_readonly")}
        command.downgrade(cfg, base)
        assert _sign_in_acl() == before  # no column grant is left behind
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def _operator_sql(conn, path: str, **values):
    """One of the operator's own files under docs/operations, run as written."""
    sql = (DATABASE.parent / "docs" / "operations" / path).read_text(encoding="utf-8")
    for name, value in values.items():
        sql = sql.replace(f":'{name}'", f"'{value}'")
    return conn.execute(sql)


def test_0118_release_and_rollback_leave_every_administrator_identical(monkeypatch):
    """docs/operations/sign-in-release-0118: upgrade, use as hyperchat_auth, undo the password import, downgrade,
    upgrade again. An administrator with an imported password, one promoted after the import and one never imported
    stay identical in every column of account, identities and sessions. When the import's rollback or the downgrade
    fails halfway, nothing at all changes."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision("0118").down_revision
    before_sql, compare_sql = (f"sign-in-release-0118/admins_{n}.sql" for n in ("before", "compare"))
    rollback, run = "d1-auth-freeze/rollback_import.sql", "00000000-0000-0000-0000-000000000118"
    everyone = ("SELECT sha256(convert_to(string_agg(to_jsonb(u)::text, '|' ORDER BY u.id), 'UTF8')) AS digest "
                "FROM public.users u WHERE u.email::text LIKE 'migtest0118%'")
    ledger = ("INSERT INTO public.d1_hash_import_ledger (run_id, user_id, hash_sha256, source_fingerprint) "
              "SELECT %s, id, encode(sha256(convert_to(password_hash, 'UTF8')), 'hex'), repeat('0', 64) "
              "FROM public.users WHERE id = %s")
    session = ("INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, absolute_expires_at) "
               "VALUES (%s, %s, 'x', now() + interval '1 hour', now() + interval '1 hour')")

    def remember_everyone() -> None:  # compared inside the database: no digest ever reaches the test's output
        watch.execute("DROP TABLE IF EXISTS pg_temp.everyone")
        watch.execute("CREATE TEMPORARY TABLE everyone AS " + everyone)

    def everyone_unchanged() -> bool:
        return watch.execute(f"SELECT ({everyone}) = (SELECT digest FROM pg_temp.everyone)").fetchone()[0]

    def unchanged(watch, administrators: int) -> None:
        found, differences = _operator_sql(watch, compare_sql).fetchone()
        assert found >= administrators and differences == 0

    watch = psycopg.connect(_libpq(DSN), autocommit=True)  # the operator's open session
    try:
        command.downgrade(cfg, base)
        rights = _sign_in_acl()
        with _owner() as conn:
            ids = {name: conn.execute("INSERT INTO public.users (email, role) VALUES (%s, %s) RETURNING id::text",
                                      (f"migtest0118-{name}@example.invalid", role)).fetchone()[0]
                   for name, role in (("imported", "admin"), ("never", "admin"), ("later", "streamer"),
                                      ("first", "streamer"), ("second", "streamer"))}
            for name in ("imported", "never", "later"):
                conn.execute("INSERT INTO public.user_identities (user_id, provider, provider_subject) "
                             "VALUES (%s, 'google', %s)", (ids[name], "migtest0118-" + name))
                conn.execute(session, (ids[name], "migtest0118-" + name))
            for name in ("imported", "never"):
                conn.execute("UPDATE public.users SET password_hash = %s WHERE id = %s",
                             ("synthetic-" + name, ids[name]))
            conn.execute(ledger, (run, ids["imported"]))

        _operator_sql(watch, before_sql)
        command.upgrade(cfg, "0118")
        unchanged(watch, 2)
        live = _sign_in_acl()

        with _as("hyperchat_auth") as conn:  # normal use: the password import, a sign-in, a reset link
            for name in ("later", "first", "second"):
                assert conn.execute("UPDATE public.users SET password_hash = %s WHERE id = %s",
                                    ("synthetic-" + name, ids[name])).rowcount == 1
                conn.execute(ledger, (run, ids[name]))
            conn.execute(session, (ids["second"], "migtest0118-new"))
            conn.execute("INSERT INTO public.password_reset_tokens (user_id, token_hash, expires_at) VALUES "
                         "(%s, 'migtest0118-new', now() + interval '1 hour')", (ids["second"],))
        with _as("hyperchat_app") as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT password_hash FROM public.users")
        with _owner() as conn:
            conn.execute("UPDATE public.users SET role = 'admin' WHERE id = %s", (ids["later"],))

        # the import's rollback fails after it changed its rows: nothing changed
        _operator_sql(watch, before_sql)
        remember_everyone()
        with _owner() as conn:
            conn.execute("CREATE FUNCTION public.migtest0118_stop() RETURNS trigger LANGUAGE plpgsql AS "
                         "$$ BEGIN RAISE EXCEPTION 'migtest0118 stops here'; END $$")
            conn.execute("CREATE TRIGGER migtest0118 AFTER UPDATE ON public.users "
                         "FOR EACH STATEMENT EXECUTE FUNCTION public.migtest0118_stop()")
        with _as("hyperchat_auth") as conn, pytest.raises(psycopg.Error, match="migtest0118 stops here"):
            _operator_sql(conn, rollback, run_id=run)
        assert everyone_unchanged()
        unchanged(watch, 3)
        with _owner() as conn:
            conn.execute("DROP TRIGGER migtest0118 ON public.users")
        with _as("hyperchat_auth") as conn:  # and now it runs: the two creators only
            _operator_sql(conn, rollback, run_id=run)
        with _owner() as conn:
            assert {r[0] for r in conn.execute("SELECT id::text FROM public.users WHERE email::text LIKE 'migtest0118%' "
                                               "AND password_hash IS NOT NULL")} == {
                ids["imported"], ids["never"], ids["later"]}
        unchanged(watch, 3)

        # the downgrade fails halfway (something depends on the guard's function): nothing changed
        remember_everyone()
        with _owner() as conn:
            conn.execute("CREATE TABLE public.migtest0118 (user_id uuid)")
            conn.execute("CREATE TRIGGER migtest0118 BEFORE UPDATE ON public.migtest0118 FOR EACH ROW "
                         "EXECUTE FUNCTION public.streamers_owner_guard()")
        with pytest.raises(Exception, match="other objects depend on it"):
            command.downgrade(cfg, base)
        assert _version() == "0118" and _sign_in_acl() == live and everyone_unchanged()
        unchanged(watch, 3)
        with _owner() as conn:
            conn.execute("DROP TABLE public.migtest0118")

        command.downgrade(cfg, base)  # the rollback: 0117's rights exactly, and no row changed
        assert _version() == base and _sign_in_acl() == rights and everyone_unchanged()
        unchanged(watch, 3)
        with _as("hyperchat_app") as conn:  # the previous release's rights work; open sessions and links are still there
            assert conn.execute("SELECT count(*) FROM public.sessions s JOIN public.password_reset_tokens t "
                                "USING (user_id) WHERE s.token_hash = %s AND s.revoked_at IS NULL "
                                "AND t.used_at IS NULL", ("migtest0118-new",)).fetchone()[0] == 1
        command.upgrade(cfg, "0118")
        assert _sign_in_acl() == live
        unchanged(watch, 3)
        watch.execute("UPDATE public.users SET is_active = false WHERE id = %s", (ids["never"],))
        assert _operator_sql(watch, compare_sql).fetchone()[1] == 1  # the comparison does notice a change
    finally:
        watch.close()
        with _owner() as conn:
            conn.execute("DROP TABLE IF EXISTS public.migtest0118")
            conn.execute("DROP TRIGGER IF EXISTS migtest0118 ON public.users")
            conn.execute("DROP FUNCTION IF EXISTS public.migtest0118_stop()")
            conn.execute("DELETE FROM public.users WHERE email::text LIKE 'migtest0118%'")  # the rest cascades
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def test_0118_refuses_to_finish_with_another_right_on_the_sign_in_tables(monkeypatch):
    """Its self-check: a right granted by hand to another runtime role stops the upgrade and changes nothing."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision("0118").down_revision
    try:
        command.downgrade(cfg, base)
        with _owner() as conn:
            conn.execute("GRANT SELECT (password_hash) ON public.users TO hyperchat_lifecycle")
        with pytest.raises(Exception, match="hyperchat_lifecycle users password_hash SELECT"):
            command.upgrade(cfg, "0118")
        assert _version() == base
    finally:
        with _owner() as conn:
            conn.execute("REVOKE SELECT (password_hash) ON public.users FROM hyperchat_lifecycle")
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── Partner Program 11.16: termination requests (migration 0120) ──
AGENCY_REQUESTS = "0120"
REFUSE_ACTION = "agency.termination_request.refuse"


def _requests_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT count(*) FROM pg_class WHERE relname = 'agency_termination_requests'"
                             ).fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_trigger WHERE tgname IN ('agency_termination_request_close_on_end', "
                             "'agency_termination_requests_guard', 'agency_termination_requests_guard_truncate')"
                             ).fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname LIKE "
                             "'agency\\_termination\\_request\\_%'").fetchone()[0],
                conn.execute("SELECT pg_get_constraintdef(oid) LIKE %s FROM pg_constraint WHERE conname = "
                             "'stepup_challenges_action_check'", (f"%{REFUSE_ACTION}%",)).fetchone()[0])


def test_agency_termination_requests_round_trip_and_the_downgrade_refuses_while_a_request_exists(monkeypatch):
    """Head-agnostic: down to its base and back; the downgrade refuses, changing nothing, while a request exists."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(AGENCY_REQUESTS).down_revision
    try:
        command.downgrade(cfg, base)
        assert _requests_state() == (0, 0, 0, False)
        command.upgrade(cfg, AGENCY_REQUESTS)
        assert _requests_state() == (1, 3, 6, True)
        with _owner() as conn:
            gid = conn.execute("INSERT INTO public.agencies (name, country_code) VALUES ('Migtest Requests Agency', 'IN') "
                               "RETURNING id").fetchone()[0]
            acct = conn.execute("INSERT INTO public.agency_accounts (agency_id, email, password_hash) VALUES "
                                "(%s, 'migtest0120@example.invalid', %s) RETURNING id", (gid, "x" * 40)).fetchone()[0]
            signup = conn.execute("INSERT INTO public.user_signups (name, email, mobile_number) VALUES "
                                  "('Migtest Requests', 'migtest0120-creator@x.invalid', '12345678') RETURNING id"
                                  ).fetchone()[0]
            invitation = conn.execute(
                "INSERT INTO public.agency_invitations (agency_id, email, token_hash, created_by, expires_at, "
                "redeemed_at, signup_id) VALUES (%s, 'migtest0120-creator@x.invalid', %s, %s, now() + interval '1 day', "
                "now(), %s) RETURNING id", (gid, "b" * 64, acct, signup)).fetchone()[0]
            aff = conn.execute(
                "INSERT INTO public.agency_affiliations (agency_id, invitation_id, signup_id, state, match_result, "
                "agreement_version, agreement_sha256) VALUES (%s, %s, %s, 'pending_identity', 'none', 'v1', %s) "
                "RETURNING id", (gid, invitation, signup, "a" * 64)).fetchone()[0]
            request = conn.execute("INSERT INTO public.agency_termination_requests (affiliation_id, side, "
                                   "agency_account_id) VALUES (%s, 'agency', %s) RETURNING id", (aff, acct)).fetchone()[0]
            with pytest.raises(Exception, match="agency_termination_requests_one_open_per_side"):  # one open per partnership and side
                conn.execute("INSERT INTO public.agency_termination_requests (affiliation_id, side, agency_account_id) "
                             "VALUES (%s, 'agency', %s)", (aff, acct))
        try:
            with pytest.raises(Exception, match="downgrade of 0120 stopped"):
                command.downgrade(cfg, base)
            assert _requests_state() == (1, 3, 6, True)
        finally:
            with _owner() as conn:
                conn.execute("ALTER TABLE public.agency_termination_requests DISABLE TRIGGER agency_termination_requests_guard")
                conn.execute("DELETE FROM public.agency_termination_requests WHERE id = %s", (request,))
                conn.execute("ALTER TABLE public.agency_termination_requests ENABLE TRIGGER agency_termination_requests_guard")
        command.downgrade(cfg, base)
        assert _requests_state() == (0, 0, 0, False)
        with _owner() as conn:
            conn.execute("DELETE FROM public.agency_affiliations WHERE id = %s", (aff,))
            conn.execute("DELETE FROM public.agency_invitations WHERE id = %s", (invitation,))
            conn.execute("DELETE FROM public.user_signups WHERE id = %s", (signup,))
            conn.execute("DELETE FROM public.agency_accounts WHERE id = %s", (acct,))
            conn.execute("DELETE FROM public.agencies WHERE id = %s", (gid,))
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 13.8: a creator's own OBS links shown again (migration 0121) ──
OBS_LINKS = "0121"


def _obs_link_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' AND "
                             "table_name = 'obs_tokens' AND column_name IN ('token_sealed', 'token_key_id', 'home')"
                             ).fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_class WHERE relname IN ('obs_link_reveals', "
                             "'obs_link_restore_checks')").fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_trigger WHERE tgname IN ('obs_tokens_seal', "
                             "'streamers_obs_links_owner_change')").fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN "
                             "('obs_link_home', 'obs_tokens_seal', 'streamers_obs_links_owner_change', "
                             "'obs_link_reveals_append_only')").fetchone()[0])


def test_obs_links_round_trip_keeps_existing_links_and_refuses_while_a_reveal_is_recorded(monkeypatch):
    """Head-agnostic. A link made before the upgrade keeps working (this database's home) and has no sealed value; the
    downgrade refuses, changing nothing, while a reveal is recorded, and otherwise keeps every link."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(OBS_LINKS).down_revision
    try:
        command.downgrade(cfg, base)
        assert _obs_link_state() == (0, 0, 0, 0)
        with _owner() as conn:
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) VALUES ('migtest-0121', "
                               "'Migtest 0121') RETURNING id").fetchone()[0]
            conn.execute("INSERT INTO public.obs_tokens (streamer_id, token_hash) VALUES (%s, 'migtest-0121')", (sid,))
        command.upgrade(cfg, OBS_LINKS)
        assert _obs_link_state() == (3, 2, 2, 4)
        with _owner() as conn:
            assert conn.execute("SELECT home = public.obs_link_home(), token_sealed, token_key_id, is_active FROM "
                                "public.obs_tokens WHERE token_hash = 'migtest-0121'").fetchone() == (True, None, None,
                                                                                                     True)
            # Q-126 R3: the database the upgrade runs in is verified from the start; a restored copy is not
            assert conn.execute("SELECT home = public.obs_link_home(), revoked, still_usable FROM "
                                "public.obs_link_restore_checks").fetchall() == [(True, 0, 0)]
            conn.execute("INSERT INTO public.obs_link_reveals (token_id, streamer_id, user_id) VALUES "
                         "(gen_random_uuid(), %s, gen_random_uuid())", (sid,))
        try:
            with pytest.raises(Exception, match="downgrade of 0121 stopped"):
                command.downgrade(cfg, base)
            assert _obs_link_state() == (3, 2, 2, 4)
        finally:
            with _owner() as conn:
                conn.execute("ALTER TABLE public.obs_link_reveals DISABLE TRIGGER obs_link_reveals_append_only")
                conn.execute("DELETE FROM public.obs_link_reveals WHERE streamer_id = %s", (sid,))
                conn.execute("ALTER TABLE public.obs_link_reveals ENABLE TRIGGER obs_link_reveals_append_only")
        command.downgrade(cfg, base)
        assert _obs_link_state() == (0, 0, 0, 0)
        with _owner() as conn:
            assert conn.execute("SELECT is_active FROM public.obs_tokens WHERE token_hash = 'migtest-0121'"
                                ).fetchone() == (True,)
            conn.execute("DELETE FROM public.streamers WHERE id = %s", (sid,))
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0154: the creator fee read ──
def test_0154_round_trip_adds_only_the_fee_reader_and_leaves_0102s_functions_and_the_rates(monkeypatch):
    """0154 adds ledger_admin_creator_fee with 0102's reader's owner, ACL, settings and definer, STABLE, and touches
    neither 0102 function nor any rate row; the downgrade drops only the reader. (The figures:
    backend/tests/payments/test_ledger_creator_fee_read_db.py.) Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision("0154").down_revision
    sid = None
    names = "('ledger_creator_rate_set', 'ledger_admin_creator_rates', 'ledger_admin_creator_fee')"
    query = ("SELECT proname, md5(prosrc), pg_get_userbyid(proowner), proacl::text, proconfig, prosecdef, provolatile, "
             f"pg_get_function_identity_arguments(oid) FROM pg_proc WHERE proname IN {names} "
             "AND pronamespace = 'public'::regnamespace")
    rows = "SELECT to_jsonb(r) FROM public.ledger_creator_rates r WHERE r.streamer_id = %s"

    def functions() -> dict:
        with _owner() as conn:
            return {r[0]: r[1:] for r in conn.execute(query)}
    try:
        command.downgrade(cfg, base)
        before = functions()
        assert set(before) == {"ledger_creator_rate_set", "ledger_admin_creator_rates"}
        with _owner() as conn:
            sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, status, kyc_track) VALUES "
                               "('authtest-fee-0154', 'Fee 0154 test', 'active', 'legacy') RETURNING id").fetchone()[0]
            with conn.transaction():
                conn.execute("SELECT set_config('hyperchat.ledger_rate_writer', 'ledger_creator_rate_set', true)")
                conn.execute("INSERT INTO public.ledger_creator_rates (streamer_id, fee_bp, tds_bp, effective_from, "
                             "previous_fee_bp, previous_tds_bp, actor_user_id, actor_email, reason) VALUES (%s, 1000, "
                             "0, now() + interval '1 day', 1100, 0, gen_random_uuid(), 'mig@authtest.invalid', "
                             "'test: a scheduled fee')", (sid,))
            stored = conn.execute(rows, (sid,)).fetchall()
        command.upgrade(cfg, "0154")
        after = functions()
        assert {k: v for k, v in after.items() if k in before} == before
        reader = after["ledger_admin_creator_fee"]
        assert reader[1:5] == before["ledger_admin_creator_rates"][1:5] and reader[5] == "s"  # owner, ACL, settings
        assert reader[6] == "p_actor uuid, p_streamer uuid"
        with _owner() as conn:
            assert conn.execute(rows, (sid,)).fetchall() == stored
        command.downgrade(cfg, base)
        assert functions() == before
        with _owner() as conn:
            assert conn.execute(rows, (sid,)).fetchall() == stored
    finally:
        try:
            with _owner() as conn, conn.transaction():
                conn.execute("ALTER TABLE public.ledger_creator_rates DISABLE TRIGGER ledger_creator_rates_append_only")
                conn.execute("DELETE FROM public.ledger_creator_rates WHERE streamer_id = %s", (sid,))
                conn.execute("ALTER TABLE public.ledger_creator_rates ENABLE TRIGGER ledger_creator_rates_append_only")
                conn.execute("DELETE FROM public.streamers WHERE id = %s", (sid,))
        finally:  # a failed clean-up must not leave later tests below head
            command.upgrade(cfg, "head")
    assert _version() == HEAD
# ── 0122: the final exchange rate for both shares ──
_REPLACED_0122 = ("ledger_post_donation", "ledger_post_stripe_donation", "ledger_reversal_state",
                  "ledger_settlement_receipt_record",
                  "agency_commission_post", "agency_commission_margins", "payout_blocks_in_force", "ledger_payout_figures",
                  "ledger_payout_shadow_build", "ledger_payout_batch_close", "ledger_admin_summary", "ledger_admin_entries",
                  "ledger_fx_settle", "ledger_fx_unsettled", "ledger_fx_settle_pending", "ledger_settlement_ready",
                  "ledger_settlement_rematch", "ledger_settlement_preview", "ledger_settlement_sync_apply")


def _final_shares_0122() -> tuple:
    """({replaced function: (body, everything else about it)}, the entry CHECKs, the new functions and tables)."""
    with _owner() as conn:
        functions = {r[0]: r[1:] for r in conn.execute(
            "SELECT proname, md5(prosrc), pg_get_userbyid(proowner), proacl::text, proconfig, prosecdef, provolatile, "
            "pg_get_function_identity_arguments(oid), pg_get_function_result(oid) FROM pg_proc WHERE proname = ANY(%s) "
            "AND pronamespace = 'public'::regnamespace", (list(_REPLACED_0122),))}
        checks = dict(conn.execute("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid IN "
                                   "('public.ledger_entries'::regclass, 'public.agency_commission_accruals'::regclass) "
                                   "AND contype = 'c'").fetchall())
        added = conn.execute("SELECT count(*) FROM pg_proc WHERE proname LIKE 'ledger\\_fx\\_shares\\_%' OR proname IN "
                             "('ledger_fx_refund_settle', 'ledger_fx_account_holds', 'ledger_fx_evidence_state', "
                             "'ledger_set_fx_shares', 'ledger_settlement_confirmed', 'ledger_fx_settlement_usable', "
                             "'ledger_fx_line_usable', 'ledger_fx_rate_state', 'admin_session_present', "
                             "'ledger_settlement_receipt_verified')").fetchone()[0]
        tables = conn.execute("SELECT count(*) FROM pg_class WHERE relkind = 'r' AND relname IN "
                              "('ledger_fx_share_settlements', 'ledger_fx_refund_settlements', 'ledger_fx_shares_switch')").fetchone()[0]
        fences = conn.execute("SELECT count(*) FROM pg_trigger WHERE tgname LIKE '%_payout_fence'").fetchone()[0]
    return functions, checks, (added, fences), tables


def test_0122_round_trip_restores_every_body_and_check_and_refuses_while_a_final_share_exists(monkeypatch):
    """0122 changes nineteen bodies and one accrual CHECK (never their signature, owner, ACL or settings) and the entry CHECKs; its downgrade
    restores them exactly, and refuses while a record exists. Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    base = ScriptDirectory.from_config(cfg).get_revision("0122").down_revision
    command.upgrade(cfg, "head")
    record = ("INSERT INTO public.ledger_fx_share_settlements (donation_id, streamer_id, settlement_id, "
              "final_gross_inr_paise, reversed_minor, gross_change_paise, creator_change_paise, tds_change_paise, "
              "platform_change_paise, commission_change_paise) VALUES (gen_random_uuid(), gen_random_uuid(), -122, 1, 0, "
              "0, 0, 0, 0, 0)")
    try:
        command.downgrade(cfg, base)
        before = _final_shares_0122()
        assert set(before[0]) == set(_REPLACED_0122) and before[2][0] == before[3] == 0
        command.upgrade(cfg, "0122")
        after = _final_shares_0122()
        assert after[2:] == ((13, before[2][1] + 10), 3)
        assert {n: v[1:] for n, v in after[0].items()} == {n: v[1:] for n, v in before[0].items()}
        assert all(after[0][n][0] != before[0][n][0] for n in _REPLACED_0122)
        assert set(after[1]) - set(before[1]) == {"ledger_entries_fx_final_share"}
        with _owner() as conn, conn.transaction():  # one raw record (its settlement is not under test)
            conn.execute("ALTER TABLE public.ledger_fx_share_settlements DROP CONSTRAINT "
                         "ledger_fx_share_settlements_settlement_id_fkey")
            conn.execute(record)
        with pytest.raises(Exception, match="downgrade of 0122 refused"):
            command.downgrade(cfg, base)
        assert _version() == "0122"
        with _owner() as conn, conn.transaction():
            conn.execute("ALTER TABLE public.ledger_fx_share_settlements DISABLE TRIGGER USER")
            conn.execute("DELETE FROM public.ledger_fx_share_settlements WHERE settlement_id = -122")
        command.downgrade(cfg, base)  # drops the altered table; the upgrade below creates it anew
        assert _final_shares_0122() == before
        command.upgrade(cfg, "0122")  # compared here: a later migration may change one of these bodies again
        assert _final_shares_0122() == after
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def test_0122_re_evaluates_the_matches_stored_before_it_and_the_downgrade_restores_them(monkeypatch):
    """A file nobody confirmed was `exact` by 0094's rule: for a foreign donation the upgrade itself appends `pending` and the
    downgrade `exact`; the line of a rupee donation through Razorpay keeps its one match throughout."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    base = ScriptDirectory.from_config(cfg).get_revision("0122").down_revision
    command.upgrade(cfg, "head")

    def classes(to: str, step) -> list[list[str]]:
        step(cfg, to)
        with _owner() as conn:
            return [[r[0] for r in conn.execute("SELECT m.class FROM public.ledger_settlement_matches m JOIN "
                                                "public.ledger_settlement_lines l ON l.id = m.line_id "
                                                "WHERE l.line_ref = %s ORDER BY m.id", (ref,))]
                    for ref in ("MIGTEST0122INR", "MIGTEST0122USD")]
    try:
        command.downgrade(cfg, base)
        with _owner() as conn, conn.transaction():
            batch = conn.execute(
                "INSERT INTO public.ledger_settlement_batches (provider, label, sha256, size_bytes, format_version, "
                "amount_unit, row_count, imported_by, grant_id) VALUES ('razorpay', 'migtest0122.csv', repeat('c', 64), "
                "10, 'razorpay-recon-1', 'minor', 1, gen_random_uuid(), gen_random_uuid()) RETURNING id").fetchone()[0]
            setl = conn.execute("INSERT INTO public.ledger_settlements (provider, provider_ref, first_batch_id) "
                                "VALUES ('razorpay', 'MIGTEST0122', %s) RETURNING id", (batch,)).fetchone()[0]
            for currency in ("INR", "USD"):
                conn.execute("INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, "
                             "amount_minor, amount_inr_paise, provider, account, provider_payment_id, source_version, "
                             "rule_digest, fee_bp, tds_bp) VALUES (gen_random_uuid(), gen_random_uuid(), "
                             "'gross_recognized', 'gross', %s, 100, 100, 'razorpay', 'primary', %s, 0, "
                             "md5('t'), 1100, 0)", (currency, "pay_MIGTEST0122" + currency))
                line = conn.execute(
                    "INSERT INTO public.ledger_settlement_lines (settlement_id, batch_id, line_ref, kind, "
                    "provider_payment_id, currency, gross_minor, fee_minor, tax_minor, net_minor) VALUES (%s, %s, %s, "
                    "'payment', %s, 'INR', 100, 0, 0, 100) RETURNING id",
                    (setl, batch, "MIGTEST0122" + currency, "pay_MIGTEST0122" + currency)).fetchone()[0]
                conn.execute("INSERT INTO public.ledger_settlement_line_states (line_id, batch_id, settled) "
                             "VALUES (%s, %s, true)", (line, batch))
            assert conn.execute("SELECT public.ledger_settlement_rematch(NULL, NULL)").fetchone()[0] == 2
        assert classes("0122", command.upgrade) == [["exact"], ["exact", "pending"]]
        assert classes(base, command.downgrade) == [["exact"], ["exact", "pending", "exact"]]
    finally:
        with _owner() as conn, conn.transaction():
            for table, where in (
                    ("ledger_settlement_matches", "line_id IN (SELECT id FROM public.ledger_settlement_lines WHERE "
                                                  "line_ref LIKE 'MIGTEST0122%')"),
                    ("ledger_settlement_line_states", "line_id IN (SELECT id FROM public.ledger_settlement_lines WHERE "
                                                      "line_ref LIKE 'MIGTEST0122%')"),
                    ("ledger_settlement_lines", "line_ref LIKE 'MIGTEST0122%'"),
                    ("ledger_settlements", "provider_ref = 'MIGTEST0122'"),
                    ("ledger_settlement_batches", "label = 'migtest0122.csv'"),
                    ("ledger_entries", "provider_payment_id LIKE 'pay_MIGTEST0122%'")):
                conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER USER")
                conn.execute(f"DELETE FROM public.{table} WHERE {where}")
                conn.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER USER")
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0155: settlement fee and tax evidence, the settlement lines read, discrepancy currencies ──
def _verifier_pin(head: str, function: str) -> str:
    """The body md5 the payment verifier expects of a function that migration `head` replaces."""
    sys.path.insert(0, str(DATABASE.parent / "backend"))
    try:
        from app.payments import verify
    finally:
        sys.path.pop(0)
    return verify.HEAD_DELTAS[head]["pins"][function]


def test_0155_round_trip_adds_nullable_evidence_never_backfills_and_restores_every_body(monkeypatch):
    """0155 adds four nullable columns, re-renders row_ok, import and sync_apply, re-creates the discrepancy list with
    the same ACL and adds the admin reader. A line and a discrepancy stored before it keep every value and read NULL
    (no backfill); the downgrade restores the four bodies exactly and drops only what it added. (The behaviour:
    backend/tests/payments/test_ledger_settlement_evidence_db.py.) Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    names = ("('ledger_settlement_row_ok', 'ledger_settlement_import', 'ledger_settlement_sync_apply', "
             "'ledger_settlement_discrepancies_list', 'ledger_admin_settlement_lines')")
    query = ("SELECT proname, md5(prosrc), pg_get_userbyid(proowner), proacl::text, proconfig, prosecdef, provolatile "
             f"FROM pg_proc WHERE proname IN {names} AND pronamespace = 'public'::regnamespace")
    columns = ("SELECT table_name || '.' || column_name FROM information_schema.columns WHERE table_schema = 'public' "
               "AND column_name IN ('fee_reported', 'tax_reported', 'reported_currency', 'computed_currency')")
    line = "SELECT to_jsonb(l) FROM public.ledger_settlement_lines l WHERE l.line_ref = 'MIGTEST0155'"
    flaw = "SELECT to_jsonb(d) FROM public.ledger_settlement_discrepancies d WHERE d.settlement_ref = 'MIGTEST0155'"

    def functions() -> dict:
        with _owner() as conn:
            return {r[0]: r[1:] for r in conn.execute(query)}
    try:
        command.downgrade(cfg, "0154")
        before = functions()
        assert set(before) == {"ledger_settlement_row_ok", "ledger_settlement_import", "ledger_settlement_sync_apply",
                               "ledger_settlement_discrepancies_list"}
        with _owner() as conn, conn.transaction():
            assert conn.execute(columns).fetchall() == []
            # one raw file batch: 0124's owner guard, which this test is not about, is off for this row
            conn.execute("ALTER TABLE public.ledger_settlement_batches DISABLE TRIGGER "
                         "ledger_settlement_batches_owner_guard")
            batch = conn.execute(
                "INSERT INTO public.ledger_settlement_batches (provider, label, sha256, size_bytes, format_version, "
                "amount_unit, row_count, imported_by, grant_id) VALUES ('razorpay', 'migtest0155.csv', repeat('d', 64), "
                "10, 'razorpay-recon-1', 'minor', 1, gen_random_uuid(), gen_random_uuid()) RETURNING id").fetchone()[0]
            conn.execute("ALTER TABLE public.ledger_settlement_batches ENABLE TRIGGER "
                         "ledger_settlement_batches_owner_guard")
            setl = conn.execute("INSERT INTO public.ledger_settlements (provider, provider_ref, first_batch_id) "
                                "VALUES ('razorpay', 'MIGTEST0155', %s) RETURNING id", (batch,)).fetchone()[0]
            conn.execute("INSERT INTO public.ledger_settlement_lines (settlement_id, batch_id, line_ref, kind, "
                         "provider_payment_id, currency, gross_minor, fee_minor, tax_minor, net_minor) VALUES (%s, %s, "
                         "'MIGTEST0155', 'payment', 'pay_MIGTEST0155', 'INR', 1000, 0, 0, 1000)", (setl, batch))
            conn.execute("INSERT INTO public.ledger_settlement_discrepancies (provider, settlement_ref, code, "
                         "reported_minor, computed_minor) VALUES ('razorpay', 'MIGTEST0155', 'total_mismatch', 10, 11)")
            stored = (conn.execute(line).fetchone()[0], conn.execute(flaw).fetchone()[0])
        command.upgrade(cfg, "0155")
        after = functions()
        assert set(after) == set(before) | {"ledger_admin_settlement_lines"}
        assert all(after[k][0] != before[k][0] and after[k][1:] == before[k][1:] for k in before)  # body only
        for name in ("ledger_settlement_sync_apply", "ledger_settlement_import"):
            assert after[name][0] == _verifier_pin("0155", name)
        assert before["ledger_settlement_import"][0] == _verifier_pin("0124", "ledger_settlement_import")
        reader = after["ledger_admin_settlement_lines"]
        assert reader[1:5] == (before["ledger_settlement_discrepancies_list"][1:4] + (True,)) and reader[5] == "s"
        with _owner() as conn:
            assert sorted(r[0] for r in conn.execute(columns)) == [
                "ledger_settlement_discrepancies.computed_currency", "ledger_settlement_discrepancies.reported_currency",
                "ledger_settlement_lines.fee_reported", "ledger_settlement_lines.tax_reported"]
            now_line, now_flaw = conn.execute(line).fetchone()[0], conn.execute(flaw).fetchone()[0]
        assert now_line == {**stored[0], "fee_reported": None, "tax_reported": None}  # no backfill, nothing rewritten
        assert now_flaw == {**stored[1], "reported_currency": None, "computed_currency": None}
        command.downgrade(cfg, "0154")
        assert functions() == before
        with _owner() as conn:
            assert conn.execute(columns).fetchall() == []
            assert (conn.execute(line).fetchone()[0], conn.execute(flaw).fetchone()[0]) == stored
    finally:
        try:
            with _owner() as conn, conn.transaction():
                for t in ("ledger_settlement_discrepancies", "ledger_settlement_lines", "ledger_settlements",
                          "ledger_settlement_batches"):
                    conn.execute(f"ALTER TABLE public.{t} DISABLE TRIGGER {t}_append_only")
                conn.execute("DELETE FROM public.ledger_settlement_discrepancies WHERE settlement_ref = 'MIGTEST0155'")
                conn.execute("DELETE FROM public.ledger_settlement_lines WHERE line_ref = 'MIGTEST0155'")
                conn.execute("DELETE FROM public.ledger_settlements WHERE provider_ref = 'MIGTEST0155'")
                conn.execute("DELETE FROM public.ledger_settlement_batches WHERE label = 'migtest0155.csv'")
                for t in ("ledger_settlement_discrepancies", "ledger_settlement_lines", "ledger_settlements",
                          "ledger_settlement_batches"):
                    conn.execute(f"ALTER TABLE public.{t} ENABLE TRIGGER {t}_append_only")
        finally:  # a failed clean-up must not leave later tests on 0154
            command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0123: held funds of rejected donations ──
_REPLACED_0123 = ("agency_commission_block_reason", "agency_commission_margins", "agency_commission_post",
                  "ledger_admin_entries", "ledger_fx_account_holds", "ledger_fx_shares_settle",
                  "ledger_payout_batch_problem", "ledger_payout_figures", "ledger_payout_shadow_build")


def _held_funds_0123() -> tuple:
    """({replaced function: (body, everything else about it)}, the entry CHECKs, (new functions, tables, columns, fences))."""
    with _owner() as conn:
        functions = {r[0]: r[1:] for r in conn.execute(
            "SELECT proname, md5(prosrc), pg_get_userbyid(proowner), proacl::text, proconfig, prosecdef, provolatile, "
            "pg_get_function_identity_arguments(oid), pg_get_function_result(oid) FROM pg_proc WHERE proname = ANY(%s) "
            "AND pronamespace = 'public'::regnamespace", (list(_REPLACED_0123),))}
        checks = dict(conn.execute("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = "
                                   "'public.ledger_entries'::regclass AND contype = 'c'").fetchall())
        added = conn.execute(
            "SELECT (SELECT count(*) FROM pg_proc WHERE proname IN ('ledger_payout_exported', 'ledger_payout_donations', "
            "'ledger_held_sync', 'ledger_set_held_funds', 'ledger_held_pending_gated', 'payout_safeguards_missing', "
            "'agency_payment_safeguards_missing', 'payout_safeguard_guard', 'agency_payment_safeguard_guard')), "
            "(SELECT count(*) FROM pg_class WHERE relkind = 'r' AND relname IN ('ledger_held_moves', "
            "'ledger_payout_instruction_donations', 'ledger_held_funds_switch')), "
            "(SELECT count(*) FROM information_schema.columns WHERE table_name = 'ledger_payout_instructions' "
            "AND column_name = 'donations_recorded'), "
            "(SELECT count(*) FROM pg_trigger WHERE tgname LIKE '%_payout_fence'), "
            "(SELECT count(*) FROM pg_trigger WHERE tgname LIKE '%_safeguard')").fetchone()
    return functions, checks, added


def test_0123_round_trip_restores_every_body_and_check_and_refuses_while_held_funds_exist(monkeypatch):
    """0123 changes nine bodies (never their signature, owner, ACL or settings) and the entry CHECKs; its downgrade
    restores them exactly, and refuses while a record exists. Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    base = ScriptDirectory.from_config(cfg).get_revision("0123").down_revision
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, base)
        before = _held_funds_0123()
        assert set(before[0]) == set(_REPLACED_0123) and before[2][:3] == (0, 0, 0)
        command.upgrade(cfg, "0123")
        after = _held_funds_0123()
        assert before[2][4] == 0 and after[2] == (9, 3, 1, before[2][3] + 3, 7)
        assert {n: v[1:] for n, v in after[0].items()} == {n: v[1:] for n, v in before[0].items()}
        assert all(after[0][n][0] != before[0][n][0] for n in _REPLACED_0123)
        assert set(after[1]) - set(before[1]) == {"ledger_entries_held_move"}
        with _owner() as conn:
            conn.execute("INSERT INTO public.ledger_held_moves (donation_id, streamer_id, moderation_status, held_minor, "
                         "held_inr_paise) VALUES (gen_random_uuid(), gen_random_uuid(), 'rejected', 1, 1)")
        with pytest.raises(Exception, match="downgrade of 0123 refused"):
            command.downgrade(cfg, base)
        assert _version() == "0123"
        with _owner() as conn, conn.transaction():
            conn.execute("ALTER TABLE public.ledger_held_moves DISABLE TRIGGER USER")
            conn.execute("DELETE FROM public.ledger_held_moves")
        command.downgrade(cfg, base)
        assert _held_funds_0123() == before
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


@pytest.mark.parametrize("what", ["clearance", "switch"])
def test_0123_stops_while_a_clearance_is_valid_or_the_agency_payment_switch_is_on(monkeypatch, what):
    """The upgrade refuses and leaves 0122 as it was; an expired clearance, and a switch recorded as off, let it through."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    base = ScriptDirectory.from_config(cfg).get_revision("0123").down_revision
    clearance = ("INSERT INTO public.payment_payout_clearances (id, issued_at, valid_until, period_from, period_to, providers, "
                 "items, row_count, sha256, database, issued_by) VALUES (gen_random_uuid(), now() - interval '2 hours', "
                 "now() + %s::interval, now() - interval '4 hours', now() - interval '3 hours', '{razorpay}', '[]', 0, "
                 "repeat('a', 64), 'x', 'migration test')")
    switch = ("INSERT INTO public.agency_finance_switches (switch, enabled, evidence, reason) "
              "VALUES ('payments', %s, '{\"t\": 1}', 'migration test')")

    def forget() -> None:
        with _owner() as conn, conn.transaction():
            for table, column in (("payment_payout_clearances", "issued_by"), ("agency_finance_switches", "reason")):
                conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER USER")
                conn.execute(f"DELETE FROM public.{table} WHERE {column} = 'migration test'")
                conn.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER USER")
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, base)
        before = _held_funds_0123()
        with _owner() as conn:
            conn.execute(clearance, ("1 hour",)) if what == "clearance" else conn.execute(switch, (True,))
        with pytest.raises(Exception, match="0123 stopped: " + (
                "a payout clearance is still valid" if what == "clearance" else "the agency payment switch is on")):
            command.upgrade(cfg, "0123")
        assert _version() == base and _held_funds_0123() == before
        if what == "clearance":
            forget()
        with _owner() as conn:
            conn.execute(clearance, ("-1 hour",)) if what == "clearance" else conn.execute(switch, (False,))
        command.upgrade(cfg, "0123")
        assert _version() == "0123"
    finally:
        forget()
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0124: settlement evidence is the recorded owner's ──
def _owner_records_0124() -> tuple:
    """(the settlement functions with everything about them, the receipts' columns and CHECKs, the owner guards, the
    documents table exists, the step-up action list names the receipt)."""
    with _owner() as conn:
        functions = {r[0]: r[1:] for r in conn.execute(
            "SELECT oid::regprocedure::text, md5(prosrc), pg_get_userbyid(proowner), proacl::text, proconfig, prosecdef, "
            "provolatile, pg_get_function_result(oid) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND "
            "proname LIKE 'ledger\\_settlement\\_%'")}
        columns = [r[0] for r in conn.execute(
            "SELECT attname FROM pg_attribute WHERE attrelid = 'public.ledger_settlement_receipts'::regclass AND "
            "attnum > 0 AND NOT attisdropped ORDER BY attnum")]
        checks = dict(conn.execute("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = "
                                   "'public.ledger_settlement_receipts'::regclass").fetchall())
        guards = conn.execute("SELECT count(*) FROM pg_trigger WHERE tgname LIKE 'ledger\\_settlement\\_%\\_owner\\_guard'"
                              ).fetchone()[0]
        documents = conn.execute("SELECT to_regclass('public.ledger_settlement_documents') IS NOT NULL").fetchone()[0]
        action = conn.execute("SELECT pg_get_constraintdef(oid) LIKE '%ledger.settlement.receipt%' FROM pg_constraint "
                              "WHERE conname = 'stepup_challenges_action_check'").fetchone()[0]
    return functions, columns, checks, guards, documents, action


def test_0124_round_trip_keeps_old_receipts_and_refuses_while_an_owners_receipt_exists(monkeypatch):
    """The downgrade restores 0094's functions, columns and CHECKs exactly. A receipt entered before 0124 (without a
    reference or a passkey) survives the upgrade unchanged; a receipt recorded under it blocks the downgrade. A file
    imported under it does not: 0094's columns hold all of it."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    base = ScriptDirectory.from_config(cfg).get_revision("0124").down_revision
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, base)
        before = _owner_records_0124()
        assert before[3:] == (0, False, False)
        with _owner() as conn:
            conn.execute("INSERT INTO public.ledger_settlement_receipts (provider, stage, currency, amount_minor, "
                         "received_on, source, note) VALUES ('razorpay', 'bank_credit', 'INR', 1, current_date, "
                         "'owner_entry', 'MIGTEST0124')")
        command.upgrade(cfg, "0124")
        after = _owner_records_0124()
        control = {k: v for k, v in before[2].items() if "hyperchat_control" in v}  # 0094's CHECKs, word for word
        assert any("stripe" in v for v in control.values()) and control.items() <= after[2].items()
        assert after[3:] == (8, True, True) and set(after[1]) - set(before[1]) == {"actor_user_id", "grant_id"}
        with _owner() as conn:
            assert conn.execute("SELECT source, reference, actor_user_id, grant_id FROM public.ledger_settlement_receipts "
                                "WHERE note = 'MIGTEST0124'").fetchall() == [("owner_entry", None, None, None)]
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match="passkey of the recorded owner"):
                conn.execute("INSERT INTO public.ledger_settlement_receipts (provider, stage, currency, amount_minor, "
                             "received_on, source) VALUES ('razorpay', 'bank_credit', 'INR', 1, current_date, "
                             "'owner_entry')")
        with _owner() as conn, conn.transaction():  # one raw owner's receipt (its grant is not under test)
            conn.execute("ALTER TABLE public.ledger_settlement_receipts DISABLE TRIGGER USER")
            conn.execute("INSERT INTO public.ledger_settlement_receipts (provider, stage, reference, currency, "
                         "amount_minor, received_on, source, note, actor_user_id, grant_id) VALUES ('razorpay', "
                         "'bank_credit', 'MIG0124', 'INR', 1, current_date, 'owner_passkey', 'MIGTEST0124', "
                         "gen_random_uuid(), gen_random_uuid())")
            conn.execute("ALTER TABLE public.ledger_settlement_receipts ENABLE TRIGGER USER")
        with pytest.raises(Exception, match="downgrade of 0124 refused"):
            command.downgrade(cfg, base)
        assert _version() == "0124"
        with _owner() as conn, conn.transaction():
            conn.execute("ALTER TABLE public.ledger_settlement_receipts DISABLE TRIGGER USER")
            conn.execute("DELETE FROM public.ledger_settlement_receipts WHERE source = 'owner_passkey'")
            conn.execute("ALTER TABLE public.ledger_settlement_receipts ENABLE TRIGGER USER")
            conn.execute("ALTER TABLE public.ledger_settlement_batches DISABLE TRIGGER USER")
            conn.execute("INSERT INTO public.ledger_settlement_batches (provider, label, sha256, size_bytes, "
                         "format_version, amount_unit, row_count, imported_by, grant_id) VALUES ('razorpay', "
                         "'migtest0124.csv', repeat('9', 64), 1, 'razorpay-recon-1', 'minor', 1, gen_random_uuid(), "
                         "gen_random_uuid())")
            conn.execute("ALTER TABLE public.ledger_settlement_batches ENABLE TRIGGER USER")
            batch = conn.execute("SELECT to_jsonb(b) FROM public.ledger_settlement_batches b "
                                 "WHERE label = 'migtest0124.csv'").fetchone()
        command.downgrade(cfg, base)
        assert _owner_records_0124() == before
        with _owner() as conn:
            assert conn.execute("SELECT to_jsonb(b) FROM public.ledger_settlement_batches b "
                                "WHERE label = 'migtest0124.csv'").fetchone() == batch
        command.upgrade(cfg, "0124")  # compared here: a later migration changes some of these bodies again
        assert _owner_records_0124() == after
    finally:
        with _owner() as conn, conn.transaction():
            conn.execute("ALTER TABLE public.ledger_settlement_receipts DISABLE TRIGGER USER")
            conn.execute("DELETE FROM public.ledger_settlement_receipts WHERE note = 'MIGTEST0124'")
            conn.execute("ALTER TABLE public.ledger_settlement_receipts ENABLE TRIGGER USER")
            conn.execute("ALTER TABLE public.ledger_settlement_batches DISABLE TRIGGER USER")
            conn.execute("DELETE FROM public.ledger_settlement_batches WHERE label = 'migtest0124.csv'")
            conn.execute("ALTER TABLE public.ledger_settlement_batches ENABLE TRIGGER USER")
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── The payee verification's passkey covers exactly what is recorded (migration 0133) ──
PAYEE_BINDING = "0133"


def _binding_function(signature: str) -> tuple:
    with _owner() as conn:
        return conn.execute("SELECT p.prosrc, p.proowner::regrole::text, p.proacl::text, p.proconfig, p.prosecdef, "
                            "p.provolatile, pg_get_function_result(p.oid) FROM pg_proc p WHERE p.oid = %s::regprocedure",
                            (signature,)).fetchone()


def _verification_function() -> tuple:
    return _binding_function("public.agency_verification_record(uuid,uuid,text,jsonb,jsonb,text)")


def _agency_payment_list() -> tuple:
    return _binding_function("public.agency_payment_safeguards_missing()")


def test_0133_changes_two_bodies_and_nothing_else_and_its_downgrade_restores_both(monkeypatch):
    """Same owner, rights, settings and result; both approvals are refused without a grant; the round trip gives the
    same text again. (What it refuses: backend/tests/agency/test_payee_approval_binding_db.py.) Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(PAYEE_BINDING).down_revision
    try:
        command.downgrade(cfg, base)
        before, before_list = _verification_function(), _agency_payment_list()
        assert "step_up_required" not in before[0] and "agency_verified" not in before_list[0]
        command.upgrade(cfg, PAYEE_BINDING)
        after, after_list = _verification_function(), _agency_payment_list()
        assert after[1:] == before[1:] and after[0].count("step_up_required") == 2
        assert after_list[1:] == before_list[1:]
        assert hashlib.md5(after[0].encode()).hexdigest() in after_list[0]  # the list knows this text of the function
        assert "agency_payee_changed" in after[0] and "agency_payee_changed" not in before[0]
        assert "PERFORM public.stepup_authorize" not in after[0]  # its answer is never discarded
        level = after[0].index("current_setting('transaction_isolation') <> 'read committed'")
        assert level < after[0].index("public.users") and "transaction_isolation" not in before[0]
        command.downgrade(cfg, base)
        assert (_verification_function(), _agency_payment_list()) == (before, before_list)
    finally:
        command.upgrade(cfg, "head")


# ── 0135: audit records only as the API's own transaction made them ──
RECORDS_0135 = "0135"
EVENT_COLUMNS_0135 = {"signup_id", "action", "actor_user_id", "note", "streamer_id", "invite_id"}
KEPT_0135 = (("user_signups", "reviewed_by"), ("agency_applications", "reviewed_by"), ("agencies", "created_by"),
             ("agency_affiliations", "decided_by"))


def _whole_schema() -> dict[str, set]:
    """Everything in public that a migration can change, but rows: every runtime role's effective rights on every table,
    column, sequence and function; the stored grants; and the text of functions, triggers, constraints, indexes and
    columns."""
    roles = ("(SELECT oid, rolname::text AS r FROM pg_roles WHERE rolname LIKE 'hyperchat\\_%' "
             "AND rolname NOT IN ('hyperchat_owner', 'hyperchat_migrator'))")
    ours = "c.relnamespace = 'public'::regnamespace"
    queries = {
        "tables": f"SELECT r.r, c.relname::text, p FROM pg_class c, {roles} r, unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', "
                  "'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER', 'MAINTAIN']) p "
                  f"WHERE {ours} AND c.relkind IN ('r', 'p', 'v', 'm') AND has_table_privilege(r.oid, c.oid, p)",
        "columns": f"SELECT r.r, c.relname::text, a.attname::text, p FROM pg_class c JOIN pg_attribute a "
                   "ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped, "
                   f"{roles} r, unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'REFERENCES']) p "
                   f"WHERE {ours} AND c.relkind IN ('r', 'p') AND has_column_privilege(r.oid, c.oid, a.attnum, p)",
        "sequences": f"SELECT r.r, c.relname::text, p FROM pg_class c, {roles} r, unnest(ARRAY['USAGE', 'SELECT', "
                     f"'UPDATE']) p WHERE {ours} AND c.relkind = 'S' AND has_sequence_privilege(r.oid, c.oid, p)",
        "execute": f"SELECT r.r, f.oid::regprocedure::text FROM pg_proc f, {roles} r WHERE f.pronamespace = "
                   "'public'::regnamespace AND has_function_privilege(r.oid, f.oid, 'EXECUTE')",
        "grants": f"SELECT c.relname::text, '', x.grantee::regrole::text, x.privilege_type FROM pg_class c, "
                  f"aclexplode(c.relacl) x WHERE {ours} AND c.relkind IN ('r', 'p') UNION ALL "
                  "SELECT c.relname::text, a.attname::text, x.grantee::regrole::text, x.privilege_type FROM pg_class c "
                  f"JOIN pg_attribute a ON a.attrelid = c.oid AND NOT a.attisdropped, aclexplode(a.attacl) x WHERE {ours}",
        "functions": "SELECT f.oid::regprocedure::text, md5(pg_get_functiondef(f.oid)), f.proowner::regrole::text, "
                     "f.proacl::text FROM pg_proc f WHERE f.pronamespace = 'public'::regnamespace AND f.prokind = 'f'",
        "triggers": f"SELECT c.relname::text, t.tgname::text, pg_get_triggerdef(t.oid), t.tgenabled::text FROM pg_trigger t "
                    f"JOIN pg_class c ON c.oid = t.tgrelid WHERE {ours} AND NOT t.tgisinternal",
        "constraints": f"SELECT c.relname::text, k.conname::text, pg_get_constraintdef(k.oid) FROM pg_constraint k "
                       f"JOIN pg_class c ON c.oid = k.conrelid WHERE {ours}",
        "indexes": "SELECT indexname::text, indexdef FROM pg_indexes WHERE schemaname = 'public'",
        "shape": f"SELECT c.relname::text, a.attname::text, format_type(a.atttypid, a.atttypmod), a.attnotnull, "
                 "pg_get_expr(d.adbin, d.adrelid) FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 "
                 "AND NOT a.attisdropped LEFT JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum "
                 f"WHERE {ours} AND c.relkind IN ('r', 'p')",
    }
    with _owner() as conn:
        return {name: set(conn.execute(sql).fetchall()) for name, sql in queries.items()}


def test_0135_changes_exactly_the_listed_rights_and_its_downgrade_restores_everything(monkeypatch):
    """The whole schema before, after, after the downgrade and after a second upgrade: first and third are equal, second
    and fourth too, and the second differs from the first only as listed. (What the rules refuse:
    backend/tests/stepup/test_audit_record_rights_db.py.)"""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(RECORDS_0135).down_revision
    try:
        command.downgrade(cfg, base)
        before = _whole_schema()
        command.upgrade(cfg, RECORDS_0135)
        after = _whole_schema()
        lost = {k: before[k] - after[k] for k in before}
        new = {k: after[k] - before[k] for k in before}
        app, auth, worker = "hyperchat_app", "hyperchat_auth", "hyperchat_worker"
        assert lost["tables"] == {
            (app, "application_events", "INSERT"), (auth, "application_events", "INSERT"),
            (app, "creator_status_events", "INSERT"), (app, "streamer_name_changes", "INSERT"),
            (app, "streamers", "DELETE"), (worker, "streamers", "DELETE"),
            (auth, "users", "INSERT"), (auth, "users", "UPDATE")}
        assert new["tables"] == set() == new["execute"] == lost["execute"] == new["sequences"] == lost["sequences"]
        status = {c for t, c, *_ in before["shape"] if t == "creator_status_events"}
        assert lost["columns"] == (
            {(r, "application_events", c, "INSERT") for r in (app, auth) for c in ("id", "created_at")}
            | {(app, "streamer_name_changes", c, "INSERT") for c in ("id", "created_at")}
            | {(app, "creator_status_events", c, "INSERT") for c in status}
            | {(auth, "users", "id", p) for p in ("INSERT", "UPDATE")})
        assert new["columns"] == {("hyperchat_readonly", "stepup_actor_records", "xact", "SELECT")}
        assert {(t, c) for t, c, r, _ in new["grants"]} == {
            *(("application_events", c) for c in EVENT_COLUMNS_0135),
            *(("streamer_name_changes", c) for c in ("streamer_id", "old_name", "new_name", "actor_user_id", "actor_via")),
            *(("users", c) for t, c, *_ in before["shape"] if t == "users" and c != "id")}
        assert {r for _, _, r, _ in new["grants"]} == {app, auth}
        bodies = {"stepup_actor_guard()", "stepup_guard_user_signups()", "kyc_revoke_grace(uuid,text,uuid)",
                  "kyc_restrict_creator(uuid,text,text,uuid)",
                  "kyc_change_creator_status(uuid,text,text,uuid,text,text)",
                  "onboarding_issue_invite(uuid,text,integer,uuid,boolean)"}
        added = {"application_events_guard()", "streamer_name_changes_guard()", "stepup_grant_spend_guard()",
                 "stepup_grant_proves(text,text,text,jsonb)", "admin_session_hold(uuid)"}
        assert {f[0] for f in lost["functions"]} == bodies and {f[0] for f in new["functions"]} == bodies | added
        assert {f[0::2] for f in new["functions"]} >= {f[0::2] for f in lost["functions"]}  # same owners
        assert {f[0::3] for f in new["functions"]} >= {f[0::3] for f in lost["functions"]}  # and same rights
        assert lost["triggers"] == set() and {t[:2] for t in new["triggers"]} == {
            ("application_events", "application_events_guard"), ("streamer_name_changes", "streamer_name_changes_guard"),
            ("streamer_name_changes", "stepup_actor_guard"), ("stepup_grants", "stepup_grant_spend_guard")}
        assert new["constraints"] == set()
        assert {c[:2] for c in lost["constraints"]} == {(t, f"{t}_{c}_fkey") for t, c in KEPT_0135}
        assert lost["indexes"] == set() and {i[0] for i in new["indexes"]} == {"stepup_actor_records_xact_idx"}
        assert lost["shape"] == set() and {s[:3] for s in new["shape"]} == {("stepup_actor_records", "xact", "xid8")}
        command.downgrade(cfg, base)
        restored = _whole_schema()
        assert {k: restored[k] ^ before[k] for k in before if restored[k] != before[k]} == {}
        command.upgrade(cfg, RECORDS_0135)
        again = _whole_schema()
        assert {k: again[k] ^ after[k] for k in after if again[k] != after[k]} == {}
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def test_0135_keeps_every_row_and_its_downgrade_refuses_while_a_deleted_account_is_named(monkeypatch):
    """Rows from before, also one the new rules would refuse and an emptied reviewer, are the same in both directions.
    Each of the four columns alone stops the downgrade while it names a deleted account, and then nothing changed."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(RECORDS_0135).down_revision
    ids: dict = {}
    mark = "migtest0135"

    def rows() -> list:
        with _owner() as conn:
            return [conn.execute(f"SELECT to_jsonb(t) FROM public.{table} t WHERE t.id = ANY(%s::uuid[]) ORDER BY t.id",
                                 (list(ids.values()),)).fetchall()
                    for table in ("application_events", *(t for t, _ in KEPT_0135), "users")]

    def one(conn, sql, *args) -> str:
        return conn.execute(sql + " RETURNING id::text", args).fetchone()[0]

    try:
        command.downgrade(cfg, base)
        with _owner() as conn:
            ids["admin"] = one(conn, "INSERT INTO public.users (email, role) VALUES (%s, 'admin')", mark + "@example.invalid")
            for name in ("reviewed", "emptied"):
                ids[name] = one(conn, "INSERT INTO public.user_signups (name, email, mobile_number, review_status, "
                                      "rejection_reason, reviewed_by, reviewed_at) VALUES ('M', %s, '+91 90000 00009', "
                                      "'rejected', 'x', %s, '2026-01-01Z')", f"{mark}-{name}@example.invalid",
                                ids["admin"] if name == "reviewed" else None)
            ids["event"] = one(conn, "INSERT INTO public.application_events (signup_id, action, created_at) VALUES "
                                     "(%s, 'approve', '2020-01-01Z')", ids["reviewed"])  # neither true nor named
            ids["partner"] = one(conn, "INSERT INTO public.agency_applications (organization_name, organization_type, "
                                       "country_code, representative_name, contact_email, description, terms_version, "
                                       "terms_sha256) VALUES ('M', 'agency', 'IN', 'M', %s, 'd', 'v1', repeat('a', 64))",
                                 mark + "-p@example.invalid")
            ids["agency"] = one(conn, "INSERT INTO public.agencies (name, country_code, created_by) VALUES "
                                      "('Migtest 0135', 'IN', %s)", ids["admin"])
            account = one(conn, "INSERT INTO public.agency_accounts (agency_id, email, password_hash) VALUES (%s, %s, "
                                "repeat('h', 40))", ids["agency"], mark + "-o@example.invalid")
            invitation = one(conn, "INSERT INTO public.agency_invitations (agency_id, email, token_hash, created_by, "
                                   "expires_at) VALUES (%s, %s, repeat('9', 64), %s, now() + interval '1 day')",
                             ids["agency"], f"{mark}-emptied@example.invalid", account)
            ids["affiliation"] = one(conn, "INSERT INTO public.agency_affiliations (agency_id, invitation_id, signup_id, "
                                           "state, match_result, agreement_version, agreement_sha256) VALUES (%s, %s, %s, "
                                           "'pending_identity', 'none', 'v1', repeat('a', 64))",
                                     ids["agency"], invitation, ids["emptied"])
        old = rows()
        command.upgrade(cfg, RECORDS_0135)
        assert rows() == old
        live = _whole_schema()
        for (table, column), row in zip(KEPT_0135, ("reviewed", "partner", "agency", "affiliation"), strict=True):
            with _owner() as conn:
                was = conn.execute(f"SELECT {column} FROM public.{table} WHERE id = %s", (ids[row],)).fetchone()[0]
                conn.execute(f"UPDATE public.{table} SET {column} = gen_random_uuid() WHERE id = %s", (ids[row],))
            kept = rows()
            with pytest.raises(Exception, match="downgrade of 0135 stopped: a record names a deleted account"):
                command.downgrade(cfg, base)
            assert _version() == RECORDS_0135 and rows() == kept and _whole_schema() == live, table
            with _owner() as conn:
                conn.execute(f"UPDATE public.{table} SET {column} = %s WHERE id = %s", (was, ids[row]))
        assert rows() == old
        command.downgrade(cfg, base)
        assert rows() == old
    finally:
        command.upgrade(cfg, "head")
        with _owner() as conn:
            conn.execute("DELETE FROM public.agency_affiliations WHERE id = %s", (ids.get("affiliation"),))
            conn.execute("DELETE FROM public.agency_invitations WHERE agency_id = %s", (ids.get("agency"),))
            conn.execute("DELETE FROM public.agency_accounts WHERE agency_id = %s", (ids.get("agency"),))
            conn.execute("DELETE FROM public.agencies WHERE id = %s", (ids.get("agency"),))
            conn.execute("DELETE FROM public.agency_applications WHERE id = %s", (ids.get("partner"),))
            conn.execute("DELETE FROM public.application_events WHERE id = %s", (ids.get("event"),))
            conn.execute("DELETE FROM public.user_signups WHERE email LIKE %s", (mark + "%",))
            conn.execute("DELETE FROM public.users WHERE id = %s", (ids.get("admin"),))
    assert _version() == HEAD


# ── 0136: a passkey for rejections and administrators' renames ──
def test_0136_changes_exactly_the_listed_objects_and_its_downgrade_restores_everything(monkeypatch):
    """As 0135's test; and the downgrade refuses, changing nothing, while a challenge for one of its actions exists.
    (What the rules refuse: backend/tests/stepup/test_decision_passkeys_db.py.)"""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision("0136").down_revision
    user = None
    try:
        command.downgrade(cfg, base)
        before = _whole_schema()
        command.upgrade(cfg, "0136")
        after = _whole_schema()
        lost = {k: before[k] - after[k] for k in before}
        new = {k: after[k] - before[k] for k in before}
        for kind in ("tables", "columns", "sequences", "grants", "indexes", "shape"):
            assert lost[kind] == new[kind] == set(), kind
        assert lost["execute"] == set() and new["execute"] == {("hyperchat_app", "admin_record_proof(text,text)")}
        bodies = {"agency_application_reject(uuid,uuid,text)", "streamer_name_changes_guard()",
                  "stepup_grant_proves(text,text,text,jsonb)"}
        added = {"stepup_guard_application_reject()", "streamer_rename_recorded()", "admin_record_proof(text,text)"}
        assert {f[0] for f in lost["functions"]} == bodies and {f[0] for f in new["functions"]} == bodies | added
        assert {(f[0], *f[2:]) for f in new["functions"]} >= {(f[0], *f[2:]) for f in lost["functions"]}
        assert lost["triggers"] == set() and {t[:2] for t in new["triggers"]} == {
            ("user_signups", "zz_stepup_guard_application_reject"), ("streamers", "streamer_rename_recorded")}
        assert {c[:2] for c in lost["constraints"] | new["constraints"]} - {("streamers", "streamer_rename_recorded")} == {
            ("stepup_challenges", "stepup_challenges_action_check")}
        with _owner() as conn:
            user = conn.execute("INSERT INTO public.users (email, role) VALUES ('migtest0136@example.invalid', 'admin') "
                                "RETURNING id::text").fetchone()[0]
            session = conn.execute("INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, "
                                   "absolute_expires_at) VALUES (%s, repeat('9', 64), 'x', now() + interval '1 day', "
                                   "now() + interval '1 day') RETURNING id::text", (user,)).fetchone()[0]
            conn.execute("ALTER TABLE public.stepup_challenges DISABLE TRIGGER USER")
            conn.execute("INSERT INTO public.stepup_challenges (user_id, session_id, purpose, action, target, params_hash, "
                         "canonical, challenge, expires_at) VALUES (%s, %s, 'action', 'creator.rename', 'creator:x', "
                         "repeat('a', 64), 'c', decode(repeat('ab', 32), 'hex'), now() + interval '1 minute')",
                         (user, session))
            conn.execute("ALTER TABLE public.stepup_challenges ENABLE TRIGGER USER")
        with pytest.raises(Exception, match="passkey challenges for its actions exist"):
            command.downgrade(cfg, base)
        assert _version() == "0136" and _whole_schema() == after
        with _owner() as conn:
            conn.execute("ALTER TABLE public.stepup_challenges DISABLE TRIGGER USER")
            conn.execute("DELETE FROM public.stepup_challenges WHERE user_id = %s", (user,))
            conn.execute("ALTER TABLE public.stepup_challenges ENABLE TRIGGER USER")
        command.downgrade(cfg, base)
        assert _whole_schema() == before
        command.upgrade(cfg, "0136")
        assert _whole_schema() == after
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.users WHERE id = %s", (user,))
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0139: six functions pinned as they are, before 0140 changes them ──
def _verifier_view_0139(revision: str) -> None:
    """The payment verifier's expectation of the six at this revision, compared with the catalogue itself."""
    sys.path.insert(0, str(DATABASE.parent / "backend"))
    try:
        from app.payments import verify
    finally:
        sys.path.pop(0)
    want, six = verify.head_expectations(revision), sorted(verify.HEAD_DELTAS["0139"]["adopted"])
    with _owner() as conn:
        got = {r[0]: (*r[1:5], sorted(r[5])) for r in conn.execute("""
            SELECT p.proname::text, md5(p.prosrc), p.proowner::regrole::text, p.prosecdef, p.proconfig,
                   ARRAY(SELECT CASE x.grantee WHEN 0 THEN 'PUBLIC' ELSE x.grantee::regrole::text END
                         FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) x
                         WHERE x.grantee <> p.proowner AND x.privilege_type = 'EXECUTE')
            FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND p.proname = ANY(%s)""", (six,)).fetchall()}
    assert len(six) == 6 and got == {n: (
        want.pins[n], "hyperchat_owner", n in want.definers, list(want.functions[n]["proconfig"]),
        sorted(want.fn_acls.get(n, ()))) for n in six}


def test_0139_changes_nothing_in_the_database_and_each_state_is_what_the_verifier_expects(monkeypatch):
    """Texts, owners, settings, stored grants and every runtime right of the whole schema are equal before and after
    0139, up and down. Then 0140 up and down: back at 0139, its fingerprints hold again."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision("0139").down_revision
    try:
        command.downgrade(cfg, base)
        before = _whole_schema()
        command.upgrade(cfg, "0139")
        assert _version() == "0139" and _whole_schema() == before
        _verifier_view_0139("0139")
        command.downgrade(cfg, base)
        assert _version() == base and _whole_schema() == before
        command.upgrade(cfg, "0140")
        _verifier_view_0139("0140")
        corrected = _whole_schema()
        assert corrected != before
        command.downgrade(cfg, "0139")
        assert _version() == "0139" and _whole_schema() == before
        _verifier_view_0139("0139")
        command.upgrade(cfg, "0140")
        assert _whole_schema() == corrected
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0140: an approval stays valid until the action is finished ──
CHANGED_0140 = {"stepup_consume(uuid,uuid,uuid,text,text,text)", "stepup_session_aal(uuid)", "stepup_guard_challenges()",
                "admin_account_record(text,uuid,uuid,uuid,uuid,text[],text,text,boolean,boolean,integer)",
                "stepup_approve_credential(text,text,text,text)", "auth_guard_sessions()",
                "kyc_restrict_creator(uuid,text,text,uuid)", "kyc_change_creator_status(uuid,text,text,uuid,text,text)",
                "onboarding_issue_invite(uuid,text,integer,uuid,boolean)"}


def test_0140_changes_exactly_the_listed_function_texts_and_no_right(monkeypatch):
    """Owner, grants, every runtime right and everything else are the same; the downgrade restores the texts.
    (What the texts do: backend/tests/stepup/test_authorization_locks_db.py.)"""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision("0140").down_revision
    try:
        command.downgrade(cfg, base)
        before = _whole_schema()
        command.upgrade(cfg, "0140")
        after = _whole_schema()
        assert {k for k in before if before[k] != after[k]} == {"functions"}
        lost, new = before["functions"] - after["functions"], after["functions"] - before["functions"]
        assert {f[0] for f in lost} == {f[0] for f in new} == CHANGED_0140 and len(new) == len(CHANGED_0140)
        assert {(f[0], *f[2:]) for f in lost} == {(f[0], *f[2:]) for f in new}
        command.downgrade(cfg, base)
        assert _whole_schema() == before
        command.upgrade(cfg, "0140")
        assert _whole_schema() == after
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


ACCOUNT_FIRST_0140 = {  # who calls it, and the call with (creator, administrator, application)
    "suspend": ("hyperchat_lifecycle",
                "SELECT public.kyc_change_creator_status(%(creator)s, 'suspend', 'active', %(who)s, 'x', NULL)"),
    "restrict": ("hyperchat_app", "SELECT public.kyc_restrict_creator(%(creator)s, 'admin_hold', 'x', %(who)s)::text"),
    "invite": ("hyperchat_lifecycle", "SELECT o_result FROM public.onboarding_issue_invite(%(application)s, "
               "repeat('8', 64), 7, %(who)s, false)"),
}


@pytest.fixture(scope="module")
def before_0140(load_once):
    """The database as it is before 0140."""
    with pytest.MonkeyPatch.context() as env:
        env.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
        cfg = _cfg()
        command.upgrade(cfg, "head")
        with load_once.migration_files():  # this fixture runs before conftest's sharing, which is per test
            target = ScriptDirectory.from_config(cfg).get_revision("0140").down_revision
        command.downgrade(cfg, target)
        try:
            yield
        finally:
            command.upgrade(cfg, "head")


@pytest.mark.parametrize("first", ["transfer", "function"])
@pytest.mark.parametrize("what", ACCOUNT_FIRST_0140)
def test_before_0140_the_owner_transfer_and_these_three_do_not_cross(before_0140, what, first):
    """Both sides take the creator before the account, and 0140 turns both. The transfer's statements are
    those of the API of that time. Nothing here is committed except the rows of the test."""
    import threading
    role, call = ACCOUNT_FIRST_0140[what]
    with _owner() as conn:
        who, new = (conn.execute("INSERT INTO public.users (email, role) VALUES (%s, %s) RETURNING id",
                                 (f"migtest0140-{n}@example.invalid", n)).fetchone()[0] for n in ("admin", "user"))
        conn.execute("INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, "
                     "absolute_expires_at) VALUES (%s, repeat('8', 64), 'x', now() + interval '1 hour', "
                     "now() + interval '1 hour')", (who,))
        creator = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, status, user_id) VALUES "
                               "('migtest-0140', 'Migtest', 'active', %s) RETURNING id",
                               (None if what == "invite" else who,)).fetchone()[0]
        application = None
        if what == "invite":
            application = conn.execute(
                "INSERT INTO public.user_signups (name, email, mobile_number) VALUES ('M', "
                "'migtest0140-app@example.invalid', '+91 90000 00009') RETURNING id").fetchone()[0]
            conn.execute("UPDATE public.user_signups SET review_status = 'approved', streamer_id = %s WHERE id = %s",
                         (creator, application))
    names = {"creator": creator, "who": who, "application": application}
    done: dict = {}

    def transfer(conn):
        conn.execute("SELECT 1 FROM public.streamers WHERE id = %s FOR NO KEY UPDATE", (creator,))
        conn.execute("SELECT 1 FROM public.users WHERE id = ANY(%s) ORDER BY id FOR UPDATE", ([who, new],))
        conn.execute("UPDATE public.sessions SET revoked_at = now() WHERE user_id = %s", (who,))
        return "ok"

    def run(name):
        try:
            with _as("hyperchat_auth" if name == "transfer" else role) as conn, conn.transaction(force_rollback=True):
                done[name] = transfer(conn) if name == "transfer" else conn.execute(call, names).fetchone()[0]
        except Exception as exc:  # surfaced below
            done[name] = exc
    threads = [threading.Thread(target=run, args=(n,))
               for n in (("transfer", "function") if first == "transfer" else ("function", "transfer"))]
    try:
        with _owner() as holder, _owner() as other:
            with holder.transaction():
                holder.execute("SELECT 1 FROM public.streamers WHERE id = %s FOR UPDATE", (creator,))
                before = _lock_waiters_53()
                for n, t in enumerate(threads, 1):
                    t.start()
                    for _ in range(200):
                        if _lock_waiters_53() >= before + n or not t.is_alive():
                            break
                        t.join(0.05)
                    assert t.is_alive(), done
                with other.transaction():  # both wait for the creator, and neither holds the account
                    other.execute("SELECT 1 FROM public.users WHERE id = %s FOR UPDATE NOWAIT", (who,))
        for t in threads:
            t.join(30)
        assert not any(isinstance(d, Exception) for d in done.values()) and set(done) == {"transfer", "function"}, done
        assert what == "restrict" or done["function"] == "ok", done
    finally:
        with _owner() as conn:
            conn.execute("DELETE FROM public.user_signups WHERE id = %s", (application,))
            conn.execute("DELETE FROM public.streamers WHERE id = %s", (creator,))
            conn.execute("DELETE FROM public.users WHERE id = ANY(%s)", ([who, new],))


# ── 0137: an administrator who is signed in ──
CALLED_0137 = {  # the API's role alone may run them; 0122 has the other three of the owner's decision
    "agency_application_approve(uuid,uuid)", "agency_application_reject(uuid,uuid,text)",
    "agency_owner_invite_issue(uuid,uuid,text,integer)", "agency_owner_invite_withdraw(uuid,uuid)",
    "agency_affiliation_resolve(uuid,uuid,text,text)", "agency_affiliation_activate(uuid,uuid)",
    "agency_affiliation_terminate(uuid,uuid,text,text)", "agency_termination_request_decide(uuid,uuid,text,text)",
    "agency_classify(uuid,uuid,text,text)", "agency_close(uuid,uuid,text,text)", "agency_suspend(uuid,uuid,text,text)",
    "agency_reinstate(uuid,uuid,text)", "agency_verification_record(uuid,uuid,text,jsonb,jsonb,text)",
    "agency_commission_rate_set(uuid,uuid,integer,bigint,text)",
    "agency_invoice_threshold_set(uuid,uuid,text,bigint,text)", "agency_invoice_decide(uuid,uuid,text,text)",
    "agency_invoice_payment_record(uuid,uuid,date,text,text,text,text)",
    "agency_invoice_payment_correct(uuid,uuid,uuid,date,text,text,text,text,text)",
    "agency_invoice_payment_void(uuid,uuid,text)",
    "ledger_creator_rate_set(uuid,integer,timestamp with time zone,text,uuid)",
    "ledger_admin_creator_rates(uuid,uuid,integer,integer)", "ledger_admin_fx(uuid,uuid,integer)",
    "creator_classify(uuid[],uuid,text,text)",
    "kyc_clear_payout_hold(uuid,uuid,text)", "kyc_apply_refresh(uuid,text,jsonb,timestamp with time zone,uuid)",
}
LIST_0137 = "agency_payment_safeguards_missing()"  # test_admin_session_functions.py compares its text
WRITE_0137 = "agency_invoice_payment_write(uuid,uuid,uuid,text,date,text,text,text,text)"  # what two of them call; no runtime role may
WRAPPERS_0137 = {f for f in CALLED_0137 if f.startswith(("agency_invoice_payment_record(", "agency_invoice_payment_correct("))}


def _execute_0137() -> dict[str, tuple]:
    """From the catalogue: who may run each function (every role but its owner's side, and PUBLIC), its owner, whether
    it runs as its owner with a fixed search path, and the stored grants themselves."""
    with _owner() as conn:
        return {r[0]: r[1:] for r in conn.execute("""
            SELECT f.oid::regprocedure::text,
                   (SELECT array_agg(r.rolname::text ORDER BY r.rolname) FROM pg_roles r
                     WHERE r.rolname LIKE 'hyperchat\\_%%' AND r.rolname NOT IN ('hyperchat_owner', 'hyperchat_migrator')
                       AND has_function_privilege(r.oid, f.oid, 'EXECUTE')),
                   f.proacl IS NULL OR EXISTS (SELECT 1 FROM aclexplode(f.proacl) x WHERE x.grantee = 0),
                   f.proowner::regrole::text, f.prosecdef, f.proconfig, f.proacl::text
              FROM pg_proc f WHERE f.pronamespace = 'public'::regnamespace AND f.oid::regprocedure::text = ANY(%s)""",
            ([*CALLED_0137, WRITE_0137],))}


def test_0137_changes_exactly_25_function_texts_one_trigger_and_no_right(monkeypatch):
    """The real rights of the 25 functions and of the writer behind two of them, before, after and after the downgrade:
    the same. Besides, the list that knows one of their texts, and one trigger and its function, which nobody may run. The downgrade restores everything.
    (What the check refuses: backend/tests/stepup/test_admin_session_functions_db.py.)"""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision("0137").down_revision
    try:
        command.downgrade(cfg, base)
        before, rights = _whole_schema(), _execute_0137()
        assert len(CALLED_0137) == 25 and set(rights) == CALLED_0137 | {WRITE_0137}
        for name, (roles, public, owner, definer, config, _) in rights.items():
            assert roles == (None if name == WRITE_0137 else ["hyperchat_app"]), name
            assert (public, owner, definer) == (False, "hyperchat_owner", True), name
            assert any(c.startswith("search_path=") for c in config), name
        command.upgrade(cfg, "0137")
        after = _whole_schema()
        assert _execute_0137() == rights
        assert {k for k in before if before[k] != after[k]} == {"functions", "triggers"}
        assert before["triggers"] < after["triggers"]
        assert [t[:2] for t in after["triggers"] - before["triggers"]] == [("user_invites", "user_invites_administrator")]
        lost, new = before["functions"] - after["functions"], after["functions"] - before["functions"]
        (guard,) = [f for f in new if f[0] == "user_invites_administrator()"]
        assert guard[2:] == ("hyperchat_owner", "{hyperchat_owner=X/hyperchat_owner}")
        new.remove(guard)
        assert {f[0] for f in lost} == {f[0] for f in new} == (CALLED_0137 - WRAPPERS_0137) | {WRITE_0137, LIST_0137}
        assert len(new) == 25 and {(f[0], *f[2:]) for f in lost} == {(f[0], *f[2:]) for f in new}  # owner, grants
        command.downgrade(cfg, base)
        assert _whole_schema() == before and _execute_0137() == rights
        command.upgrade(cfg, "0137")
        assert _whole_schema() == after and _execute_0137() == rights
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0138: an agency invoice that had a payment keeps its amount ──
def test_0138_changes_exactly_five_function_texts_and_its_downgrade_restores_them(monkeypatch):
    """(What they refuse: backend/tests/agency/test_agency_payment_safeguards_db.py.)"""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision("0138").down_revision
    try:
        command.downgrade(cfg, base)
        before = _whole_schema()
        command.upgrade(cfg, "0138")
        after = _whole_schema()
        assert {k for k in before if before[k] != after[k]} == {"functions"}
        lost, new = before["functions"] - after["functions"], after["functions"] - before["functions"]
        assert {(f[0], *f[2:]) for f in lost} == {(f[0], *f[2:]) for f in new}  # same signatures, owners and grants
        assert {f[0] for f in new} == {
            "agency_invoice_decide(uuid,uuid,text,text)", "agency_invoice_payment_void(uuid,uuid,text)",
            "agency_invoices_guard()", "agency_invoices_payable(timestamp with time zone)",
            "agency_payment_safeguards_missing()"}
        command.downgrade(cfg, base)
        assert _whole_schema() == before
        command.upgrade(cfg, "0138")
        assert _whole_schema() == after
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def test_0138_keeps_every_record_and_balance_and_stops_at_an_invoice_already_freed(monkeypatch):
    """Its own statements, down and up again, on an approved invoice whose payment was voided; then the same with an
    invoice that was invalidated after its payment. One transaction, rolled back: nothing stays."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    module, statements = ScriptDirectory.from_config(cfg).get_revision("0138").module, []
    monkeypatch.setattr(module, "op", types.SimpleNamespace(execute=statements.append))
    module.downgrade()
    module.upgrade()
    with _owner() as conn, conn.transaction(force_rollback=True):
        boss = conn.execute("INSERT INTO public.users (email, role) VALUES ('migtest0138@example.invalid', 'admin') "
                            "RETURNING id").fetchone()[0]
        agency = conn.execute("INSERT INTO public.agencies (name, country_code) VALUES ('Mig 0138', 'IN') RETURNING id"
                              ).fetchone()[0]
        account = conn.execute("INSERT INTO public.agency_accounts (agency_id, email, password_hash) VALUES "
                               "(%s, 'migtest0138@example.invalid', %s) RETURNING id", (agency, "h" * 40)).fetchone()[0]

        def invoice(number: str, state: str) -> None:
            """With one payment. A new row may have any state: the guard watches changes."""
            i = conn.execute(
                "INSERT INTO public.agency_invoices (agency_id, submitted_by, currency, amount_minor, invoice_number, "
                "invoice_date, legal_name, billing_address, document_id, document_sha256, document_size, state, "
                "decision_reason, idempotency_key, request_hash) VALUES (%s, %s, 'INR', 3000, %s, current_date, 'x', "
                "'x', gen_random_uuid(), %s, 1, %s, 'x', %s, %s) RETURNING id",
                (agency, account, number, number[-1] * 64, state, number, "a" * 64)).fetchone()[0]
            pay = ("INSERT INTO public.agency_invoice_payments (invoice_id, agency_id, currency, amount_minor, paid_on, "
                   "method, reference, recorded_by) VALUES (%s, %s, 'INR', 3000, current_date, 'wire', %s, %s) "
                   "RETURNING id", (i, agency, number, boss))
            # 0123 refuses every agency payment. Only its trigger is off, and only for this made-up row.
            table, block = "public.agency_invoice_payments", "agency_invoice_payments_safeguard"
            with pytest.raises(psycopg.Error, match="agency payments are closed") as refused, conn.transaction():
                conn.execute(*pay)
            assert refused.value.sqlstate == "HC123"
            conn.execute(f"ALTER TABLE {table} DISABLE TRIGGER {block}")
            p = conn.execute(*pay).fetchone()[0]
            conn.execute(f"ALTER TABLE {table} ENABLE TRIGGER {block}")
            assert conn.execute("SELECT tgenabled = 'O' FROM pg_trigger WHERE tgrelid = %s::regclass AND tgname = %s",
                                (table, block)).fetchone() == (True,)
            conn.execute("INSERT INTO public.agency_invoice_payment_voids (payment_id, reason, voided_by) "
                         "VALUES (%s, 'x', %s)", (p, boss))

        def records() -> list:
            return [conn.execute(f"SELECT to_jsonb(t) FROM {t} t ORDER BY to_jsonb(t)::text").fetchall() for t in (
                "public.agency_invoices", "public.agency_invoice_payments", "public.agency_invoice_payment_voids",
                "public.agency_invoice_payment_references", "public.agency_invoice_events")] + [
                conn.execute("SELECT to_jsonb(b) FROM public.agency_invoice_balance(%s) b", (agency,)).fetchall()]

        invoice("mig-0138-a", "approved")
        before = records()
        assert before[-1][0][0]["reserved_minor"] == 3000
        for statement in statements:
            conn.execute(statement)
        assert records() == before
        invoice("mig-0138-b", "invalidated")
        with pytest.raises(psycopg.errors.RaiseException, match="0138 stopped: 1 invalidated"), conn.transaction():
            conn.execute(statements[len(module.OLD_SQL)])


# ── 0134: passkeys for refund confirmations and captured-payment resolutions ──
def _refund_capture_0134() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT oid::regprocedure::text, md5(prosrc), pg_get_userbyid(proowner), proacl::text, proconfig, "
                             "prosecdef FROM pg_proc WHERE proname IN ('payment_refund_confirm', 'payment_capture_resolve', "
                             "'system_alert_record') ORDER BY 1").fetchall(),
                conn.execute("SELECT md5(pg_get_viewdef(oid)), pg_get_userbyid(relowner), relacl::text FROM pg_class WHERE "
                             "oid = 'public.payment_refund_queue'::regclass").fetchone(),
                conn.execute("SELECT count(*) FROM information_schema.columns WHERE table_name = "
                             "'payment_refund_confirmations' AND column_name = 'grant_id'").fetchone()[0],
                conn.execute("SELECT pg_get_constraintdef(oid) LIKE '%payment.refund.confirm%payment.capture.resolve%' FROM "
                             "pg_constraint WHERE conname = 'stepup_challenges_action_check'").fetchone()[0])


def test_0134_round_trip_restores_both_writers_and_refuses_while_an_approved_record_exists(monkeypatch):
    """Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    base = ScriptDirectory.from_config(cfg).get_revision("0134").down_revision
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, base)
        before = _refund_capture_0134()
        assert [f[0] for f in before[0]] == ["payment_refund_confirm(text,text,text,uuid)",
                                             "system_alert_record(text,text,text,jsonb)"] and before[2:] == (0, False)
        command.upgrade(cfg, "0134")
        after = _refund_capture_0134()
        assert [f[0] for f in after[0]] == ["payment_capture_resolve(text,text,text)", "payment_refund_confirm(text,text,text)",
                                            "system_alert_record(text,text,text,jsonb)"] and after[2:] == (1, True)
        assert after[1][1:] == before[1][1:]  # the view keeps its owner and grants
        with _owner() as conn:
            alert = conn.execute(
                "INSERT INTO public.system_alerts (source, severity, message, context) VALUES ('payments', 'info', 'duplicate', "
                "'{\"kind\": \"captured_without_donation_resolved\", \"payment_id\": \"pay_MIG0134\", \"grant_id\": \"x\"}') "
                "RETURNING id").fetchone()[0]
        try:
            with pytest.raises(Exception, match="downgrade of 0134 stopped"):
                command.downgrade(cfg, base)
            assert _refund_capture_0134() == after
        finally:
            with _owner() as conn:
                conn.execute("DELETE FROM public.system_alerts WHERE id = %s", (alert,))
        command.downgrade(cfg, base)
        assert _refund_capture_0134() == before
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0150: creator reserves, adjustments with a passkey, the confirmation after a restore ──
def _reserves_0150() -> tuple:
    """(the replaced functions with everything about them, the columns and CHECKs of the adjustments and the payouts, every
    trigger the migration adds, the reasons a line is left out for, what the history reader holds, the new tables, functions,
    indexes and actions)."""
    with _owner() as conn:
        functions = {r[0]: r[1:] for r in conn.execute(
            "SELECT oid::regprocedure::text, md5(prosrc), pg_get_userbyid(proowner), proacl::text, proconfig, prosecdef, "
            "provolatile, pg_get_function_result(oid) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname IN "
            "('ledger_payout_figures', 'ledger_payout_batch_problem', 'ledger_payout_batch_close', 'ledger_adjustments_guard', "
            "'ledger_payout_walk_prepare', 'ledger_payout_shadow_build', 'ledger_payout_exported', "
            "'ledger_payout_batch_payment_block', 'ledger_payout_batch_reject', 'payout_blocks_in_force', "
            "'ledger_shadow_adjustment_record', 'admin_closed_history')")}
        both = "IN ('public.ledger_adjustments'::regclass, 'public.ledger_payout_instructions'::regclass)"
        columns = [r[0] for r in conn.execute("SELECT attrelid::regclass || '.' || attname FROM pg_attribute WHERE attrelid " +
                                              both + " AND attnum > 0 "
                                              "AND NOT attisdropped ORDER BY attrelid::regclass::text, attnum")]
        checks = dict(conn.execute("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid " + both +
                                   " AND contype <> 'n'").fetchall())
        triggers = conn.execute("SELECT count(*) FROM pg_trigger WHERE (tgname LIKE '%\\_unconfirmed' AND "
                                "tgrelid <> 'public.user_signups'::regclass) OR tgname IN "  # that one is 0051's
                                "('payment_recovery_events_payout_fence', 'ledger_creator_reserve_events_payout_fence', "
                                "'ledger_payout_instruction_shares_payout_fence')"
                                ).fetchone()[0]
        reasons = conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = "
                               "'ledger_payout_batch_lines_excluded_reason_check'").fetchone()[0]
        history = conn.execute("SELECT count(*) FROM information_schema.column_privileges WHERE grantee = 'hyperchat_history' "
                               "AND table_name IN ('ledger_adjustments', 'ledger_creator_reserve_events', "
                               "'ledger_payout_restore_confirmations')").fetchone()[0]
        create = conn.execute("SELECT has_schema_privilege('hyperchat_history', 'public', 'CREATE')").fetchone()[0]
        new = conn.execute(
            "SELECT (SELECT count(*) FROM pg_class WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace AND relname IN "
            "('ledger_creator_reserve_events', 'ledger_payout_restore_confirmations', 'ledger_payout_instruction_shares', "
            "'ledger_reinstatement_marks', 'ledger_reinstatement_notes')), (SELECT count(*) FROM pg_proc WHERE "
            "pronamespace = 'public'::regnamespace AND proname IN ('ledger_creator_reserve_record', "
            "'ledger_payout_restore_confirm', 'ledger_creator_reserves_list', 'ledger_creator_adjustments_list', "
            "'ledger_payout_restore_state', 'ledger_creator_reserve_own', 'ledger_donation_arrived', "
            "'ledger_creator_reserve_steps', 'ledger_owner_records_state', 'ledger_payout_restore_confirmed', "
            "'ledger_payout_restore_guard', 'ledger_creator_exported_batches', 'ledger_creator_reinstatements_list', "
            "'ledger_creator_reserve_preview', 'ledger_payout_batch_stopped', 'ledger_payout_shares', 'ledger_creator_facts', "
            "'ledger_standing_rejections', 'ledger_not_counting', 'ledger_creator_debts', 'ledger_reinstatements_due', "
            "'ledger_reinstatements_missing', 'ledger_reinstatement_unmarked', 'ledger_reinstatement_record', "
            "'ledger_debt_problem', 'ledger_write_offs_open', 'ledger_payout_open', 'ledger_payout_stop', 'ledger_creator_money', "
            "'payout_blocks_of')), (SELECT count(*) FROM pg_class WHERE relname IN "
            "('payment_webhook_events_completed_idx', 'payment_recovery_events_recovered_idx', "
            "'ledger_adjustments_evidence_idx', 'ledger_adjustments_undoes_idx', 'ledger_entries_streamer_idx', "
            "'ledger_adjustments_resolves_idx')), (SELECT pg_get_constraintdef(oid) LIKE '%ledger.creator.reserve%' FROM "
            "pg_constraint WHERE conname = 'stepup_challenges_action_check')").fetchone()
    return functions, columns, checks, triggers, reasons, history, create, new


# one raw row per reason to refuse the downgrade; the owner guard is not under test
ROWS_0150 = {
    "ledger_creator_reserve_events": "(entry_no, streamer_id, kind, step, rate_bp, reason, creator_text, release_condition, "
                                     "review_on, evidence_ref, evidence_sha256, actor_user_id, grant_id) SELECT 1, s.id, 'rate', "
                                     "'imposed', 100, 'migtest 0150 reason', 'migtest 0150 text', 'migtest 0150 condition', "
                                     "'2099-01-01', 'x', repeat('a', 64), gen_random_uuid(), gen_random_uuid()",
    "ledger_payout_restore_confirmations": "(database_identity, fingerprint_sha256, reserve_steps, adjustments, exports, "
                                           "exported_voids, reason, evidence_ref, evidence_sha256, actor_user_id, grant_id) "
                                           "SELECT 'x', repeat('a', 64), 0, 0, 0, 0, 'migtest 0150 reason', 'x', repeat('a', 64), "
                                           "gen_random_uuid(), gen_random_uuid()",
    "ledger_adjustments": "(entry_no, streamer_id, kind, amount_inr_paise, reason, evidence_ref, evidence_sha256, actor_user_id, "
                          "actor_email, grant_id) SELECT 1, s.id, 'adjustment', 1, 'migtest 0150 reason', 'x', repeat('a', 64), "
                          "gen_random_uuid(), 'x@x.invalid', gen_random_uuid()"}


# what the calculation writes; each blocks the downgrade too. The payout under the share is one from before 0150: alone it does not
_PAYOUT_0150 = ("INSERT INTO public.ledger_payout_instructions (streamer_id, as_of, outcome, {0}) SELECT s.id, now(), {1} "
                "FROM public.streamers s WHERE s.streamer_slug = 'migtest-0150'")
CALCULATED_0150 = {
    "what a payout settled": (_PAYOUT_0150.format("block_reason", "'blocked', 'evaluation_failed'"),
                              "INSERT INTO public.ledger_payout_instruction_shares SELECT p.id, 'donation', 'x', 0, 0, 0, 0, 0, 0 "
                              "FROM public.ledger_payout_instructions p JOIN public.streamers s ON s.id = p.streamer_id "
                              "WHERE s.streamer_slug = 'migtest-0150'"),
    "a mark": ("INSERT INTO public.ledger_reinstatement_marks (streamer_id, mark_no, event_kind, event_id, occurred_at, held_back) "
               "SELECT s.id, 1, 'booking', 'migtest 0150', now(), '{}' FROM public.streamers s "
               "WHERE s.streamer_slug = 'migtest-0150'",),
    "a new reason to stop": (_PAYOUT_0150.format("block_reason", "'blocked', 'records_differ'"),),
    "a payout calculated with it": (_PAYOUT_0150.format("block_reason, calculated_at", "'blocked', 'evaluation_failed', now()"),)}
_BATCH_0150 = "SELECT b.id FROM public.ledger_payout_batches b WHERE b.line_digest = repeat('c', 64)"
FORGET_0150 = [f"DELETE FROM public.{t} WHERE {w}" for t, w in (
    ("ledger_payout_instruction_shares", "item_id = 'x'"), ("ledger_reinstatement_marks", "event_id = 'migtest 0150'"),
    ("ledger_payout_instruction_voids", "reason = 'migtest 0150 void'"),
    ("ledger_payout_batch_events", f"batch_id IN ({_BATCH_0150})"), ("ledger_payout_batch_lines", f"batch_id IN ({_BATCH_0150})"),
    ("ledger_payout_batches", "line_digest = repeat('c', 64)"),
    ("ledger_payout_instructions", "streamer_id = (SELECT s.id FROM public.streamers s WHERE s.streamer_slug = 'migtest-0150')"))]


# a payout from before 0150, its void, and its export
OLD_PAYOUT_0150 = _PAYOUT_0150.format(
    "amount_inr_paise, eligible_net_inr_paise, reserved_inr_paise, held_inr_paise, adjustments_inr_paise, "
    "instructed_before_inr_paise, balance_inr_paise", "'instructed', 1, 1, 0, 0, 0, 0, 1")
_OF_0150 = ("FROM public.ledger_payout_instructions p JOIN public.streamers s ON s.id = p.streamer_id "
            "WHERE s.streamer_slug = 'migtest-0150'")
VOID_0150 = ("INSERT INTO public.ledger_payout_instruction_voids (instruction_id, reason) "
             f"SELECT p.id, 'migtest 0150 void' {_OF_0150}")
EXPORT_0150 = (
    "INSERT INTO public.ledger_payout_batches (as_of, line_count, total_inr_paise, excluded_count, line_digest) "
    "VALUES ('2001-01-01Z', 1, 1, 0, repeat('c', 64))",
    "INSERT INTO public.ledger_payout_batch_lines (instruction_id, batch_id, streamer_id, amount_inr_paise, payout_account_id, "
    f"account_fingerprint) SELECT p.id, ({_BATCH_0150}), s.id, 1, gen_random_uuid(), repeat('d', 64) {_OF_0150}",
    "INSERT INTO public.ledger_payout_batch_events (batch_id, event, actor_user_id, grant_id) SELECT b.id, 'exported', "
    "gen_random_uuid(), gen_random_uuid() FROM public.ledger_payout_batches b WHERE b.line_digest = repeat('c', 64)")

CALCULATED_0150["a line left out because of a reserve"] = (
    CALCULATED_0150["what a payout settled"][0], EXPORT_0150[0],
    "INSERT INTO public.ledger_payout_batch_lines (instruction_id, batch_id, streamer_id, amount_inr_paise, excluded_reason) "
    f"SELECT p.id, ({_BATCH_0150}), s.id, 1, 'reserve_changed' {_OF_0150}")


def _raw_0150(*statements: str, before_commit=None) -> None:
    with _owner() as conn, conn.transaction():
        tables = [t for t in (*ROWS_0150, *(sql.split("public.")[1].split()[0] for sql in FORGET_0150)) if conn.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{t}",)).fetchone()[0]]
        for t in tables:
            conn.execute(f"ALTER TABLE public.{t} DISABLE TRIGGER USER")
        for sql in statements:
            conn.execute(sql)
        for t in tables:
            conn.execute(f"ALTER TABLE public.{t} ENABLE TRIGGER USER")
        if before_commit:
            before_commit()


@pytest.mark.parametrize("way", ["upgrade", "downgrade"])
def test_0150_waits_for_a_payout_or_a_record_that_is_being_written_and_then_refuses(monkeypatch, way):
    """The row is written but not committed when the migration starts. It waits, sees the row, refuses and changes nothing."""
    import threading
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    base = ScriptDirectory.from_config(cfg).get_revision("0150").down_revision
    start, target, row, refusal = {
        "upgrade": (base, "0150", OLD_PAYOUT_0150, r"0150 refused: .* 1 not voided .* 0 exported"),
        "downgrade": ("0150", base, CALCULATED_0150["a mark"][0], "downgrade of 0150 refused")}[way]
    failed = []

    def migrate():
        try:
            getattr(command, way)(cfg, target)
        except Exception as exc:  # compared below
            failed.append(str(exc))
    second = threading.Thread(target=migrate)

    def wait_for_it():
        before = _lock_waiters_53()
        second.start()
        for _ in range(200):
            if _lock_waiters_53() > before or not second.is_alive():
                break
            second.join(0.05)
        assert second.is_alive(), failed
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, start)  # a later migration may have replaced the same functions
        with _owner() as conn:
            conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) VALUES ('migtest-0150', 'New')")
        state = _reserves_0150()
        _raw_0150(row, before_commit=wait_for_it)
        second.join(60)
        assert len(failed) == 1 and re.search(refusal, failed[0]), failed
        assert _version() == start and _reserves_0150() == state
    finally:
        if second.ident:
            second.join(60)
        _raw_0150(*FORGET_0150[0 if _version() >= "0150" else 2:])
        with _owner() as conn:
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest-0150'")
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def test_0150_stops_when_the_history_reader_still_holds_create(monkeypatch):
    """Both directions ask this last (test_verify_head_deltas_units)."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    check = ScriptDirectory.from_config(cfg).get_revision("0150").module.CREATE_GONE_SQL
    with _owner() as conn:
        conn.execute(check)
        with conn.transaction(force_rollback=True):
            conn.execute("GRANT CREATE ON SCHEMA public TO hyperchat_history")
            with pytest.raises(psycopg.errors.RaiseException, match="hyperchat_history still holds CREATE"):
                with conn.transaction():
                    conn.execute(check)
        conn.execute(check)


# owner, 2026-12-26: what the history reader may read of 0150's records, for good
APPROVED_READS_0150 = {("ledger_creator_reserve_events", c) for c in ("actor_user_id", "recorded_at", "streamer_id")} | {
    ("ledger_adjustments", c) for c in ("actor_user_id", "recorded_at", "streamer_id")} | {
    ("ledger_payout_restore_confirmations", c) for c in ("actor_user_id", "confirmed_at")}


def _history_rights_0150() -> tuple:
    """What hyperchat_history can really do, by whatever way: ({(table, column)} it reads, every right on a whole table, every
    right to write a column, its grant options, CREATE on the schema for it and for PUBLIC, the roles it is a member of, and
    everything about its function except the body)."""
    with _owner() as conn:
        role, tables = "'hyperchat_history'", "c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p', 'v', 'm', 'f')"
        columns = (f"FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped, "
                   f"unnest(%s::text[]) p WHERE {tables} AND has_column_privilege({role}, c.oid, a.attnum, p)")
        return (set(conn.execute(f"SELECT c.relname::text, a.attname::text {columns}", (["SELECT"],)).fetchall()),
                conn.execute(f"SELECT c.relname, p FROM pg_class c, unnest(%s::text[]) p WHERE {tables} "
                             f"AND has_table_privilege({role}, c.oid, p)", (
                                 ["SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN"],)
                             ).fetchall(),
                conn.execute(f"SELECT c.relname, a.attname, p {columns}", (["INSERT", "UPDATE", "REFERENCES"],)).fetchall(),
                conn.execute(f"SELECT c.relname, a.attname {columns}", (["SELECT WITH GRANT OPTION"],)).fetchall(),
                conn.execute(f"SELECT has_schema_privilege({role}, 'public', 'CREATE'), "
                             "has_schema_privilege('public', 'public', 'CREATE')").fetchone(),
                conn.execute(f"SELECT roleid::regrole::text FROM pg_auth_members WHERE member = {role}::regrole").fetchall(),
                conn.execute("SELECT oid::regprocedure::text, pg_get_userbyid(proowner), prosecdef, proconfig, proacl::text, "
                             f"provolatile FROM pg_proc WHERE proowner = {role}::regrole").fetchall())


def test_0150_gives_the_history_reader_exactly_the_approved_columns(monkeypatch):
    """Effective rights, not only the grants: eight columns more than before, no table, nothing to write, no CREATE, also not
    by PUBLIC or a membership. The function keeps its owner, SECURITY DEFINER, its search path and who may call it."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    base = ScriptDirectory.from_config(cfg).get_revision("0150").down_revision
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, base)
        before = _history_rights_0150()
        command.upgrade(cfg, "0150")
        after = _history_rights_0150()
        assert after[0] - before[0] == APPROVED_READS_0150 and before[0] <= after[0]
        assert {(t, c) for t, c in after[0] if t in {t for t, _ in APPROVED_READS_0150}} == APPROVED_READS_0150
        assert before[1:] == after[1:] == ([], [], [], (False, False), [], after[6])
        (name, owner, definer, config, acl, _), = after[6]
        assert (name.split("(")[0], owner, definer) == ("admin_closed_history", "hyperchat_history", True)
        assert config == ["search_path=pg_catalog, pg_temp"] and "hyperchat_app=X/hyperchat_history" in acl and "{=X" not in acl
        command.downgrade(cfg, base)
        assert _history_rights_0150() == before
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


@pytest.mark.parametrize("fails", ["not at all", "after the grant", "in the function", "before the revoke"])
@pytest.mark.parametrize("way", ["upgrade", "downgrade"])
def test_0150_lends_create_to_nobody_else_and_an_error_leaves_nothing(monkeypatch, way, fails):
    """While the migration holds the right: only hyperchat_history has it, no runtime role can act as that role, and another
    session does not see it. An error in between undoes the whole migration."""
    from alembic import op
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    base = ScriptDirectory.from_config(cfg).get_revision("0150").down_revision
    start, target = (base, "0150") if way == "upgrade" else ("0150", base)
    holders = "SELECT rolname::text FROM pg_roles WHERE has_schema_privilege(oid, 'public', 'CREATE')"
    grant, revoke = (f"{x} hyperchat_history" for x in ("GRANT CREATE ON SCHEMA public TO", "REVOKE CREATE ON SCHEMA public FROM"))
    real, seen = op.execute, []
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, start)  # a later migration may have replaced the same functions
        state, rights = _reserves_0150(), _history_rights_0150()
        with _owner() as other:
            usual = {r for r, in other.execute(holders)}
            assert usual.isdisjoint({*RUNTIME_52, "hyperchat_history", "public"})

            def execute(sql, *args, **kw):
                if (sql == revoke and fails == "before the revoke") or (
                        seen and "CREATE FUNCTION public.admin_closed_history" in str(sql) and fails == "in the function"):
                    real("SELECT 1 / 0")
                real(sql, *args, **kw)
                if sql == grant:
                    ask = op.get_bind().exec_driver_sql
                    seen.append({r for r, in ask(holders)})
                    assert {r for r, in ask("SELECT rolname::text FROM pg_roles WHERE NOT rolsuper AND "
                                            "pg_has_role(oid, 'hyperchat_history', 'MEMBER')")} <= {
                        "hyperchat_history", "hyperchat_owner", "hyperchat_migrator"}  # who runs migrations
                    assert {r for r, in other.execute(holders)} == usual  # not committed: nobody else sees it
                    if fails == "after the grant":
                        real("SELECT 1 / 0")
            monkeypatch.setattr(op, "execute", execute)
            if fails == "not at all":
                getattr(command, way)(cfg, target)
            else:
                with pytest.raises(Exception, match="division by zero"):
                    getattr(command, way)(cfg, target)
            monkeypatch.setattr(op, "execute", real)
            assert seen == [usual | {"hyperchat_history"}]
            assert {r for r, in other.execute(holders)} == usual
        if fails != "not at all":
            assert (_version(), _reserves_0150(), _history_rights_0150()) == (start, state, rights)
    finally:
        monkeypatch.setattr(op, "execute", real)
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def test_0150_round_trip_keeps_old_adjustments_and_refuses_while_a_record_of_its_own_exists(monkeypatch):
    """The downgrade restores the earlier functions, columns, CHECKs and rights exactly. An adjustment recorded before 0150
    (without a passkey and a number) survives both ways unchanged; a reserve step, a confirmation, an adjustment with a
    passkey and everything the calculation stores each block the downgrade. The upgrade refuses while an earlier payout counts."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    base = ScriptDirectory.from_config(cfg).get_revision("0150").down_revision
    command.upgrade(cfg, "head")
    newest = _reserves_0150()  # a later migration may have replaced the same functions
    old = "SELECT to_jsonb(j) FROM public.ledger_adjustments j WHERE reason = 'migtest 0150 before'"
    try:
        command.downgrade(cfg, base)
        before = _reserves_0150()
        assert (before[3], before[5:]) == (0, (0, False, (0, 0, 0, False)))
        with _owner() as conn:
            conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name) VALUES ('migtest-0150', 'New')")
        _raw_0150("INSERT INTO public.ledger_adjustments (streamer_id, kind, amount_inr_paise, reason, evidence_ref, "
                  "evidence_sha256, actor_user_id, actor_email) SELECT s.id, 'adjustment', 1, 'migtest 0150 before', 'x', "
                  "repeat('b', 64), gen_random_uuid(), 'x@x.invalid' FROM public.streamers s "
                  "WHERE s.streamer_slug = 'migtest-0150'")
        with _owner() as conn:
            row, = conn.execute(old).fetchone()
        for rows, found in (((), "1 not voided .* 0 exported"), (EXPORT_0150, "0 not voided .* 1 exported"),
                            ((*EXPORT_0150, VOID_0150), "0 not voided .* 1 exported")):  # an exported one counts for good
            _raw_0150(OLD_PAYOUT_0150, *rows)
            with _owner() as conn:  # nothing says which donations it included
                assert conn.execute(f"SELECT p.donations_recorded {_OF_0150}").fetchall() == [(False,)]
            with pytest.raises(Exception, match=f"0150 refused: .* {found}"):
                command.upgrade(cfg, "0150")
            assert _version() == base and _reserves_0150() == before
            _raw_0150(*FORGET_0150[2:])
        _raw_0150(OLD_PAYOUT_0150, VOID_0150)
        command.upgrade(cfg, "0150")  # one that was voided does not count
        _raw_0150(*FORGET_0150)
        after = _reserves_0150()
        assert after[3] == 13 and after[5] > 0 and after[6:] == (False, (5, 30, 6, True))
        with _owner() as conn:  # the one function that switches just-in-time compilation off, for itself and what it calls
            assert conn.execute("SELECT oid::regprocedure::text, proconfig, prosecdef FROM pg_proc WHERE EXISTS (SELECT 1 FROM "
                                "unnest(proconfig) c WHERE c LIKE 'jit%')").fetchall() == [
                ("payout_blocks_of(uuid[],timestamp with time zone)", ["search_path=pg_catalog, pg_temp", "jit=off"], True)]
        assert set(after[1]) - set(before[1]) == {*(f"ledger_adjustments.{c}" for c in (
            "currency", "follows_id", "grant_id", "entry_no", "previous_sha256", "undoes_id", "covers", "held_back", "seen_mark",
            "entered_at", "resolves_id", "left_inr_paise")),
            *(f"ledger_payout_instructions.{c}" for c in ("reserve_left_inr_paise", "calculated_at"))}
        stops = "ledger_payout_instructions_block_reason_check"  # longer by the new reasons
        kinds = {"ledger_adjustments_kind_check", "ledger_adjustments_sign"}  # and by the kind that moves no money
        assert {k: v for k, v in before[2].items() if k not in {stops, *kinds}}.items() <= after[2].items()
        assert all("write_off_left" in after[2][k] and "write_off_left" not in before[2][k] for k in kinds)
        assert "records_differ" in after[2][stops] and "records_differ" not in before[2][stops]
        assert "reserve_changed" in after[4] and "reserve_changed" not in before[4]
        with _owner() as conn:
            assert conn.execute(old).fetchone()[0] == {**row, "currency": "INR", **dict.fromkeys(
                ("follows_id", "grant_id", "entry_no", "previous_sha256", "undoes_id", "covers", "held_back", "seen_mark",
                 "entered_at", "resolves_id", "left_inr_paise"))}
        for table, values in ROWS_0150.items():
            insert = f"INSERT INTO public.{table} {values} FROM public.streamers s WHERE s.streamer_slug = 'migtest-0150'"
            with _owner() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="passkey of the recorded owner"):
                conn.execute(insert)
            _raw_0150(insert)
            with pytest.raises(Exception, match="downgrade of 0150 refused"):
                command.downgrade(cfg, base)
            assert _version() == "0150" and _reserves_0150() == after
            _raw_0150(f"DELETE FROM public.{table} WHERE reason = 'migtest 0150 reason'")
        for name, rows in CALCULATED_0150.items():
            _raw_0150(*rows)
            with pytest.raises(Exception, match="downgrade of 0150 refused"):
                command.downgrade(cfg, base)
            assert _version() == "0150" and _reserves_0150() == after, name
            _raw_0150(*FORGET_0150)
        _raw_0150(CALCULATED_0150["what a payout settled"][0])
        command.downgrade(cfg, base)  # a payout row from before it stays
        assert _reserves_0150() == before
        with _owner() as conn:
            assert conn.execute(old).fetchone()[0] == row
    finally:
        _raw_0150(*(f"DELETE FROM public.{t} WHERE reason LIKE 'migtest 0150 %'" for t in ROWS_0150
                    if t == "ledger_adjustments" or _version() >= "0150"),
                  *FORGET_0150[0 if _version() >= "0150" else 2:])
        with _owner() as conn:
            conn.execute("DELETE FROM public.streamers WHERE streamer_slug = 'migtest-0150'")
        command.upgrade(cfg, "head")
    assert _version() == HEAD and _reserves_0150() == newest


# ── the count before an upgrade to 0123 or later ──
COUNT_0123 = (DATABASE / "tests" / "count_before_0123.sql").read_text(encoding="utf-8")
# {table: (the lines that then say STOP, a row)}. Foreign keys and triggers are off: only the counting is under test.
COUNTED_0123 = {
    "ledger_payout_instructions": ({1, 2}, "(streamer_id, as_of, outcome, amount_inr_paise, eligible_net_inr_paise, "
        "reserved_inr_paise, held_inr_paise, adjustments_inr_paise, instructed_before_inr_paise, balance_inr_paise) VALUES "
        "(gen_random_uuid(), now(), 'instructed', 1, 1, 0, 0, 0, 0, 1)"),
    "ledger_payout_approval_policy": ({3, 4}, "(approver_user_id, effective_from, reason) VALUES (gen_random_uuid(), "
        "now() + interval '1 day', 'migtest: a payout approval policy')"),
    "ledger_payout_manifests": ({5}, "(batch_id, format_version, body, sha256, row_count, total_inr_paise, actor_user_id, "
        "grant_id) VALUES (1, 'x', 'x', encode(sha256('x'), 'hex'), 0, 0, gen_random_uuid(), gen_random_uuid())"),
    "ledger_payout_exports": ({6}, "(batch_id, format_version, body, sha256, manifest_sha256, row_count, total_inr_paise, "
        "actor_user_id, grant_id) SELECT 1, 'export-1', b, encode(sha256(convert_to(b, 'UTF8')), 'hex'), repeat('a', 64), 0, 0, "
        "gen_random_uuid(), gen_random_uuid() FROM (VALUES ('# HYPERCHAT PAYOUT EXPORT - NOT EXECUTED - test')) v(b)"),
    "ledger_payout_export_deliveries": ({7}, "(batch_id, delivery_no, sha256, actor_user_id, grant_id) VALUES (1, 1, "
        "repeat('a', 64), gen_random_uuid(), gen_random_uuid())"),
    "payment_payout_clearances": ({8, 9}, "(id, issued_at, valid_until, period_from, period_to, providers, items, row_count, "
        "sha256, database, issued_by) VALUES (gen_random_uuid(), now(), now() + interval '1 hour', now() - interval '2 hours', "
        "now() - interval '1 hour', '{razorpay}', '[]', 0, repeat('a', 64), 'x', 'migration test')"),
    "agency_invoice_payments": ({10}, "(invoice_id, agency_id, currency, amount_minor, paid_on, method, reference, recorded_by) "
        "VALUES (gen_random_uuid(), gen_random_uuid(), 'INR', 1, current_date, 'wire', 'x', gen_random_uuid())"),
    "agency_finance_switches": ({11, 12}, "(switch, enabled, evidence, reason) VALUES ('payments', true, '{\"t\": 1}', "
        "'migration test')")}


def test_the_count_before_0123_says_ok_for_an_empty_database_and_stop_for_a_row_of_each_kind(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    base = ScriptDirectory.from_config(cfg).get_revision("0123").down_revision
    query = COUNT_0123[COUNT_0123.index("WITH head AS"):COUNT_0123.index("ROLLBACK;")]

    def stopped(conn) -> set:
        rows = conn.execute(query).fetchall()
        assert [r[0] for r in rows] == list(range(13)) and {r[4] for r in rows} <= {"ok", "STOP"}, rows
        return {r[0] for r in rows if r[4] == "STOP"}
    command.upgrade(cfg, "head")
    with _owner() as conn:
        assert 0 in stopped(conn)  # already past 0123
    try:
        command.downgrade(cfg, base)
        with _owner() as conn:
            cur = conn.execute(COUNT_0123)  # the whole file, as psql runs it
            while cur.description is None:
                assert cur.nextset()
            assert len(cur.fetchall()) == 13 and conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
        for table, (lines, row) in {None: (set(), ""), **COUNTED_0123}.items():
            with _owner() as conn, conn.transaction():
                for t in ("ledger_payout_instruction_voids", "ledger_payout_batch_lines", *COUNTED_0123):
                    for name, in conn.execute("SELECT conname FROM pg_constraint WHERE contype = 'f' AND conrelid = "
                                              "%s::regclass", (f"public.{t}",)).fetchall():
                        conn.execute(f'ALTER TABLE public.{t} DROP CONSTRAINT "{name}"')
                    conn.execute(f"ALTER TABLE public.{t} DISABLE TRIGGER USER")
                for source, name in conn.execute(
                        "SELECT conrelid::regclass::text, conname FROM pg_constraint WHERE contype = 'f' AND confrelid = ANY "
                        "(%s::regclass[])", ([f"public.{t}" for t in COUNTED_0123],)).fetchall():
                    conn.execute(f'ALTER TABLE {source} DROP CONSTRAINT "{name}"')
                for t in ("ledger_payout_instruction_voids", "ledger_payout_batch_lines", *COUNTED_0123):
                    conn.execute(f"DELETE FROM public.{t}")
                if table:
                    conn.execute(f"INSERT INTO public.{table} {row}")
                assert stopped(conn) == lines, table
                raise psycopg.Rollback
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── monthly reports and agency statements (migration 0151) ──
MONTHLY_REPORTS = "0151"


def _reports_state() -> tuple:
    with _owner() as conn:
        return (conn.execute("SELECT count(*) FROM pg_class WHERE relname IN ('report_settings', 'report_versions')"
                             ).fetchone()[0],
                conn.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND "
                             "(proname LIKE 'report\\_%' OR proname LIKE 'agency\\_statement\\_%')").fetchone()[0],
                conn.execute("SELECT pg_get_constraintdef(oid) LIKE '%report.correct%' FROM pg_constraint WHERE "
                             "conname = 'stepup_challenges_action_check'").fetchone()[0])


def test_monthly_reports_round_trip_ships_switched_off(monkeypatch):
    """Head-agnostic: down to its base and back; no setting row ships, so reports are off."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(MONTHLY_REPORTS).down_revision
    try:
        command.downgrade(cfg, base)
        assert _reports_state() == (0, 0, False)
        command.upgrade(cfg, MONTHLY_REPORTS)
        assert _reports_state() == (2, 20, True)
        with _owner() as conn:
            assert conn.execute("SELECT count(*) FROM public.report_settings").fetchone()[0] == 0
            assert conn.execute("SELECT public.report_enabled()").fetchone()[0] is False
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── a reserved number without a change (migration 0152, Q-138) ──
RESERVED_NUMBER = "0152"
# every row of these catalogs, the statistics of pg_class apart: autovacuum writes those at any time
CATALOGS = ("pg_attrdef", "pg_attribute", "pg_auth_members", "pg_constraint", "pg_db_role_setting", "pg_default_acl",
            "pg_depend", "pg_description", "pg_event_trigger", "pg_extension", "pg_index", "pg_namespace", "pg_policy",
            "pg_proc", "pg_rewrite", "pg_roles", "pg_sequence", "pg_sequences", "pg_trigger", "pg_type")


def _everything(conn) -> dict:
    """A digest of every catalog above and of every row of every table in public, the version row apart."""
    rows = "SELECT count(*), md5(string_agg(t::text, chr(10) ORDER BY t::text)) FROM {} t"
    tables = [r[0] for r in conn.execute(
        "SELECT format('public.%I', relname) FROM pg_class WHERE relnamespace = 'public'::regnamespace "
        "AND relkind IN ('r', 'p') AND relname <> 'alembic_version' ORDER BY 1").fetchall()]
    assert tables
    out = {t: conn.execute(rows.format(t)).fetchone() for t in [f"pg_catalog.{c}" for c in CATALOGS] + tables}
    out["pg_class"] = conn.execute(
        "SELECT count(*), md5(string_agg(r, chr(10) ORDER BY r)) FROM (SELECT (to_jsonb(c) - ARRAY['relpages', "
        "'reltuples', 'relallvisible', 'relfrozenxid', 'relminmxid'])::text AS r FROM pg_class c) q").fetchone()
    return out


def test_the_reserved_number_changes_nothing_but_the_version_both_ways(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision(RESERVED_NUMBER).down_revision
    try:
        command.downgrade(cfg, base)
        with _owner() as conn:
            first = _everything(conn)
            for change in ("GRANT SELECT ON public.donations TO PUBLIC",  # the comparison does see a right and a row
                           "INSERT INTO public.report_settings (enabled) VALUES (true)"):
                with conn.transaction(force_rollback=True):
                    conn.execute(change)
                    assert _everything(conn) != first, change
            before = _everything(conn)  # again: a rolled back row still moves its sequence
        for go, version in ((command.upgrade, RESERVED_NUMBER), (command.downgrade, base)):
            go(cfg, version)
            with _owner() as conn:
                assert _version() == version and _everything(conn) == before
    finally:
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0153: Q92-G6 reconciler state ──
_G6_PINS_0088 = {"payment_reconciler_record": "2627169aad48fd26c7841c19c3072f5c",
                 "payment_payout_block_rows": "5991ae2d378a70a2f7f5c333a9dd821c"}  # 0150's: what 0153 finds and puts back
_G6_PINS_0153 = {"payment_reconciler_record": "6d7921dc4c107b50e9d1a061dbf29f15",
                 "payment_payout_block_rows": "ff017d3b0d1115c88594e8ae660f1b67"}


def _g6_state() -> tuple:
    with _owner() as conn:
        pins = dict(conn.execute("SELECT proname, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace "
                                 "AND proname = ANY(%s)", (list(_G6_PINS_0088),)).fetchall())
        return conn.execute("SELECT to_regclass('public.stripe_reconciler_last_seen') IS NOT NULL").fetchone()[0], pins


def _clear_last_seen() -> None:
    with _owner() as conn:
        if conn.execute("SELECT to_regclass('public.stripe_reconciler_last_seen') IS NOT NULL").fetchone()[0]:
            conn.execute("DELETE FROM public.stripe_reconciler_last_seen")


def test_0153_round_trip_restores_0088_and_the_downgrade_refuses_while_a_listing_is_recorded(monkeypatch):
    """0153 adds stripe_reconciler_last_seen and re-renders two 0088 definers (the pins are read on PostgreSQL 17 here);
    the downgrade refuses while a listed state is recorded and otherwise restores 0088's bodies exactly."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision("0153").down_revision
    command.downgrade(cfg, "0153")
    try:
        assert _g6_state() == (True, _G6_PINS_0153)
        with _owner() as conn:
            conn.execute("INSERT INTO public.stripe_reconciler_last_seen (provider_ref, kind, provider_payment_id, "
                         "provider_status, amount, currency) VALUES ('re_MIGTEST0153', 'refund', 'pi_MIGTEST0153', "
                         "'failed', 100, 'INR')")
        with pytest.raises(Exception, match="downgrade of 0153 stopped"):
            command.downgrade(cfg, base)
        assert _version() == "0153" and _g6_state() == (True, _G6_PINS_0153)
        _clear_last_seen()
        command.downgrade(cfg, base)
        assert _g6_state() == (False, _G6_PINS_0088)
    finally:
        _clear_last_seen()
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0157: Q92-G4, Razorpay's refunds and disputes ──
_G4_PINS_BEFORE = {**_G6_PINS_0153, "payment_payout_gate": "af11c166bb52a129b42396a87b7064eb",
                   "payment_reversal_monitor": "9d9e84d6585e248f7da05dd7f3bf9cdd",
                   "payment_stripe_coverage": "57840401b6da46409aaa81b7f96f7da7",
                   "payment_evidence_fp": "1caa9aa70ab95d1857ffd5764bb2aa3f"}  # 0150's: the downgrade puts it back
_G4_PINS = {"payment_reconciler_record": "06fad1aa545694d65124527ad09446ba",
            "payment_payout_block_rows": "04c3debd40379d0d8f6260eeb814ba19",
            "payment_payout_gate": "91229a0eea7510c721508bc721e3adf2",
            "payment_reversal_monitor": "cf33cf6827e6212a1737edc9cac7646f",
            "payment_stripe_coverage": "fd80512d5daab8ac7b8c974477448b36",
            "payment_owner_reversal_record": "133febd66e441c2eb88444ca477efcda",
            "payment_razorpay_coverage": "f95ce4312cde8022b323129754fc6383",
            "payment_razorpay_reconciler_record": "b44b3d52e2fa453237e246292d664702",
            "payment_evidence_fp": "2bd5a42cc5a7b3341efe6fc8393565dd"}


def _g4_state() -> tuple:
    """The bodies, the evidence view and the step-up actions, and the columns and constraints of the three tables."""
    with _owner() as conn:
        pins = dict(conn.execute("SELECT proname, md5(prosrc) FROM pg_proc WHERE pronamespace = 'public'::regnamespace "
                                 "AND proname = ANY(%s)", (list(_G4_PINS),)).fetchall())
        shape = conn.execute(
            "SELECT c.relname, a.attname FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND "
            "NOT a.attisdropped WHERE c.relname ~ '^(stripe|razorpay)_reconciler_' AND c.relkind = 'r' "
            "UNION ALL SELECT r.relname, k.conname || ' ' || pg_get_constraintdef(k.oid) FROM pg_constraint k "
            "JOIN pg_class r ON r.oid = k.conrelid WHERE r.relname ~ '^(stripe|razorpay)_reconciler_' "
            "ORDER BY 1, 2").fetchall()
        shape += conn.execute("SELECT 'view', pg_get_viewdef('public.payment_integrity_current'::regclass) UNION ALL "
                              "SELECT 'app', has_table_privilege('hyperchat_app', 'public.stripe_reconciler_last_seen', "
                              "'SELECT')::text UNION ALL SELECT 'actions', md5(regexp_replace(pg_get_constraintdef(oid), "
                              "' NOT VALID$', '')) FROM pg_constraint WHERE conname = 'stepup_challenges_action_check'"
                              ).fetchall()
    return pins, shape


def _clear_g4() -> None:
    with _owner() as conn:
        if conn.execute("SELECT to_regclass('public.razorpay_reconciler_runs') IS NOT NULL").fetchone()[0]:
            conn.execute("DELETE FROM public.razorpay_reconciler_runs")
            conn.execute("DELETE FROM public.stripe_reconciler_last_seen")
            conn.execute("ALTER TABLE public.payment_full_check_marks DISABLE TRIGGER payment_full_check_marks_guard")
            conn.execute("DELETE FROM public.payment_full_check_marks")
            conn.execute("ALTER TABLE public.payment_full_check_marks ENABLE TRIGGER payment_full_check_marks_guard")
            conn.execute("ALTER TABLE public.stripe_reconciler_findings DISABLE TRIGGER stripe_reconciler_findings_guard")
            conn.execute("DELETE FROM public.stripe_reconciler_findings WHERE provider_ref ~ 'MIGTEST'")
            conn.execute("ALTER TABLE public.stripe_reconciler_findings ENABLE TRIGGER stripe_reconciler_findings_guard")


def test_0157_round_trip_restores_0153_and_the_downgrade_refuses_while_a_listing_is_recorded(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    _clear_g4()
    base = ScriptDirectory.from_config(cfg).get_revision("0157").down_revision
    try:
        command.downgrade(cfg, "0157")
        after = _g4_state()
        assert after[0] == _G4_PINS
        command.downgrade(cfg, base)
        before = _g4_state()
        assert before[0] == _G4_PINS_BEFORE and before[1] != after[1]
        with _owner() as conn:  # a Stripe finding and listing of 0153 survive the upgrade unchanged
            conn.execute("INSERT INTO public.stripe_reconciler_findings (kind, provider_ref, provider_payment_id, "
                         "provider_status, amount, currency) VALUES ('refund', 're_MIGTEST0157', 'pi_MIGTEST0157', "
                         "'failed', 100, 'INR')")
        command.upgrade(cfg, "0157")
        assert _g4_state() == after
        with _owner() as conn:
            assert conn.execute("SELECT provider, account, mode, phase FROM public.stripe_reconciler_findings WHERE "
                                "provider_ref = 're_MIGTEST0157'").fetchone() == ("stripe", "stripe", None, None)
            conn.execute("SELECT public.payment_razorpay_reconciler_record('[{\"kind\": \"refund\", \"provider_ref\": "
                         "\"rfnd_MIGTEST0157\", \"payment_id\": \"pay_MIGTEST0157\", \"status\": \"processed\", "
                         "\"amount\": 100, \"currency\": \"INR\", \"account\": \"primary\", \"mode\": \"test\"}]', "
                         "NULL, NULL, NULL)")
        with pytest.raises(Exception, match="downgrade of 0157 stopped"):
            command.downgrade(cfg, base)
        assert _version() == "0157" and _g4_state() == after
        _clear_g4()
        with _owner() as conn:  # Q92-G5: a full check marked after a restore must not be forgotten
            conn.execute("INSERT INTO public.payment_full_check_marks (reason) VALUES ('test: a restore was marked')")
            with pytest.raises(Exception, match="append-only|cannot be"):
                conn.execute("DELETE FROM public.payment_full_check_marks")
        with pytest.raises(Exception, match="a full check was marked"):
            command.downgrade(cfg, base)
        _clear_g4()
        command.downgrade(cfg, base)
        assert _g4_state() == before
    finally:
        _clear_g4()
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 0156: settlement sync controls ──
def test_0156_round_trip_seeds_no_switch_restores_the_sync_bodies_and_refuses_while_records_exist(monkeypatch):
    """0156 adds the switch and configuration tables (empty: off by default), two definers and the switch's step-up
    action, and re-renders six sync definers (same signatures and ACLs; the overview re-created and re-granted). The
    downgrade restores every body exactly and refuses while a switch row exists. (The behaviour:
    backend/tests/payments/test_settlement_sync_controls_db.py.) Head-agnostic."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    query = ("SELECT proname, md5(prosrc), pg_get_userbyid(proowner), proacl::text, proconfig, prosecdef, provolatile "
             "FROM pg_proc WHERE proname LIKE 'ledger_settlement_sync\\_%' AND pronamespace = 'public'::regnamespace")
    tables = ("SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relname IN "
              "('ledger_settlement_sync_switches', 'ledger_settlement_sync_config_reports') ORDER BY relname")
    action = ("SELECT pg_get_constraintdef(oid) LIKE '%ledger.settlement.sync.switch%' FROM pg_constraint "
              "WHERE conname = 'stepup_challenges_action_check'")

    def functions() -> dict:
        with _owner() as conn:
            return {r[0]: r[1:] for r in conn.execute(query)}

    def reader() -> tuple:
        """The administrators' history: its function whole, and every right its role holds, column by column."""
        with _owner() as conn:
            made = conn.execute(
                "SELECT md5(prosrc), pg_get_function_result(oid), pg_get_userbyid(proowner)::text, proacl::text, proconfig, "
                "prosecdef, provolatile::text, has_schema_privilege('hyperchat_history', 'public', 'CREATE') FROM pg_proc "
                "WHERE oid = 'public.admin_closed_history(timestamptz, timestamptz)'::regprocedure").fetchone()
            held = {tuple(r) for r in conn.execute(
                "SELECT c.relname::text, a.attname::text, p FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid "
                "AND a.attnum > 0 AND NOT a.attisdropped CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'REFERENCES']) p "
                "WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'v', 'm', 'p', 'f') "
                "AND has_column_privilege('hyperchat_history', c.oid, a.attnum, p)")}
            return made, held
    scripts = ScriptDirectory.from_config(cfg)
    controls = scripts.get_revision("0156").module
    old_held = {(t, c, "SELECT") for t, cols in controls.OLD_COLUMNS.items() for c in cols}
    records = {source[0] for source in controls.OLD_SOURCES}

    def read_by_the_history() -> set:
        """The earlier sources that the installed function reads, by its own text."""
        with _owner() as conn:
            text = conn.execute("SELECT prosrc FROM pg_proc WHERE oid = "
                                "'public.admin_closed_history(timestamptz, timestamptz)'::regprocedure").fetchone()[0]
        return {t for t in records if f"FROM public.{t} " in text}
    try:
        command.downgrade(cfg, "0155")
        before, old_reader = functions(), reader()
        assert old_reader[1] == old_held
        assert old_reader[0][0] == hashlib.md5(controls.OLD_CLOSED_SQL.split("$$")[1].encode()).hexdigest()
        assert read_by_the_history() == records
        with _owner() as conn:
            assert conn.execute(tables).fetchall() == [] and conn.execute(action).fetchone()[0] is False
        command.upgrade(cfg, "0156")
        after, new_reader = functions(), reader()
        assert read_by_the_history() == records  # every earlier kind of row is still in the text that adds the switch
        assert new_reader[1] - old_held == {("ledger_settlement_sync_switches", c, "SELECT") for c in (
            "provider", "enabled", "changed_by", "changed_at")} and old_held < new_reader[1]
        assert new_reader[0][1] == old_reader[0][1].replace("creator_id uuid)", "creator_id uuid, proof text)")
        assert new_reader[0][2:] == old_reader[0][2:] == (  # owner, who may run it, settings; CREATE taken back
            "hyperchat_history", "{hyperchat_app=X/hyperchat_history}", ["search_path=pg_catalog, pg_temp"], True, "s", False)
        new = {"ledger_settlement_sync_switch_set", "ledger_settlement_sync_config_report"}
        changed = {"ledger_settlement_sync_start", "ledger_settlement_sync_apply", "ledger_settlement_sync_report",
                   "ledger_settlement_sync_request", "ledger_settlement_sync_check_stale",
                   "ledger_settlement_sync_overview"}
        assert set(after) == set(before) | new
        assert {k for k in before if after[k] != before[k]} == changed
        assert after["ledger_settlement_sync_apply"][0] == _verifier_pin("0156", "ledger_settlement_sync_apply")
        stale = "ledger_settlement_sync_check_stale"  # its EXECUTE moves to the role the worker logs in as
        body, owner, acl, *rest = before[stale]
        assert "hyperchat_worker=" in acl and "hyperchat_app=" not in acl
        expected = before | {stale: (body, owner, acl.replace("hyperchat_worker=", "hyperchat_app="), *rest)}
        # otherwise body only: owner, ACL, config, definer, volatility
        assert all(after[k][1:] == expected[k][1:] for k in changed)
        with _owner() as conn:
            assert [r[0] for r in conn.execute(tables)] == ["ledger_settlement_sync_config_reports",
                                                           "ledger_settlement_sync_switches"]
            assert conn.execute("SELECT count(*) FROM public.ledger_settlement_sync_switches").fetchone()[0] == 0
            assert conn.execute(action).fetchone()[0] is True
            conn.execute("INSERT INTO public.ledger_settlement_sync_switches (provider, enabled, reason, changed_by, "
                         "grant_id) VALUES ('razorpay', true, 'migtest0156 switch', gen_random_uuid(), gen_random_uuid())")
        with pytest.raises(Exception, match="downgrade of 0156 refused"):
            command.downgrade(cfg, "0155")
        assert reader() == new_reader  # refused: nothing changed
        with _owner() as conn, conn.transaction():
            conn.execute("ALTER TABLE public.ledger_settlement_sync_switches DISABLE TRIGGER "
                         "ledger_settlement_sync_switches_append_only")
            conn.execute("DELETE FROM public.ledger_settlement_sync_switches WHERE reason = 'migtest0156 switch'")
            conn.execute("ALTER TABLE public.ledger_settlement_sync_switches ENABLE TRIGGER "
                         "ledger_settlement_sync_switches_append_only")
        command.downgrade(cfg, "0155")
        assert functions() == before and reader() == old_reader and read_by_the_history() == records
        with _owner() as conn:
            assert conn.execute(tables).fetchall() == [] and conn.execute(action).fetchone()[0] is False
    finally:  # a failed clean-up must not leave later tests on 0155
        command.upgrade(cfg, "head")
    assert _version() == HEAD


def _rights_0156() -> tuple:
    """Everything 0156 changes around the administrators' history: every function of the schema with its rights and settings,
    the columns hyperchat_history may use, who may create in the schema, the tables, and the step-up actions."""
    with _owner() as conn:
        return tuple(conn.execute(sql).fetchall() for sql in (
            "SELECT oid::regprocedure::text, md5(prosrc), pg_get_function_result(oid), pg_get_userbyid(proowner)::text, "
            "proacl::text, proconfig, prosecdef, provolatile::text FROM pg_proc WHERE pronamespace = 'public'::regnamespace "
            "ORDER BY 1",
            "SELECT c.relname::text, a.attname::text, p FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 "
            "AND NOT a.attisdropped CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'REFERENCES']) p WHERE "
            "c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'v', 'm', 'p', 'f') AND "
            "has_column_privilege('hyperchat_history', c.oid, a.attnum, p) ORDER BY 1, 2, 3",
            "SELECT rolname::text FROM pg_roles WHERE has_schema_privilege(oid, 'public', 'CREATE') ORDER BY 1",
            "SELECT relname::text FROM pg_class WHERE relnamespace = 'public'::regnamespace ORDER BY 1",
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'stepup_challenges_action_check'"))


@pytest.mark.parametrize("fails", ["after the grant", "in the function", "before the revoke"])
@pytest.mark.parametrize("way", ["upgrade", "downgrade"])
def test_0156_lends_create_for_its_own_statements_and_an_error_leaves_nothing(monkeypatch, way, fails):
    """An error while hyperchat_history holds CREATE undoes the whole migration, in both directions: the version, the right,
    the function and every other right are as before."""
    from alembic import op
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    start, target = ("0155", "0156") if way == "upgrade" else ("0156", "0155")
    grant, revoke = (f"{x} hyperchat_history" for x in ("GRANT CREATE ON SCHEMA public TO", "REVOKE CREATE ON SCHEMA public FROM"))
    real, held = op.execute, []
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, start)
        before = _rights_0156()
        assert ("hyperchat_history",) not in before[2]

        def execute(sql, *args, **kw):
            made = held and "CREATE FUNCTION public.admin_closed_history" in str(sql)
            if (made and fails == "in the function") or (sql == revoke and fails == "before the revoke"):
                real("SELECT 1 / 0")
            real(sql, *args, **kw)
            if sql == grant:
                held.append(op.get_bind().exec_driver_sql(
                    "SELECT has_schema_privilege('hyperchat_history', 'public', 'CREATE')").scalar())
                if fails == "after the grant":
                    real("SELECT 1 / 0")
        monkeypatch.setattr(op, "execute", execute)
        with pytest.raises(Exception, match="division by zero"):
            getattr(command, way)(cfg, target)
        assert held == [True]  # it failed while the right was there
        assert (_version(), _rights_0156()) == (start, before)
    finally:
        monkeypatch.setattr(op, "execute", real)
        command.upgrade(cfg, "head")
    assert _version() == HEAD


@pytest.mark.parametrize("way", ["upgrade", "downgrade"])
def test_0156_stops_in_both_directions_when_the_history_can_still_create(monkeypatch, way):
    """PUBLIC holds the right as well: taking it back from hyperchat_history gives no error and changes nothing for it."""
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    start, target = ("0155", "0156") if way == "upgrade" else ("0156", "0155")
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, start)
        with _owner() as conn:
            conn.execute("GRANT CREATE ON SCHEMA public TO PUBLIC")
        before = _rights_0156()
        with pytest.raises(Exception, match="0156 stopped: hyperchat_history still holds CREATE on the schema public"):
            getattr(command, way)(cfg, target)
        assert (_version(), _rights_0156()) == (start, before)
        with _owner() as conn:
            conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        getattr(command, way)(cfg, target)  # without it the same step goes through
        assert _version() == target and ("hyperchat_history",) not in _rights_0156()[2]
    finally:
        with _owner() as conn:
            conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        command.upgrade(cfg, "head")
    assert _version() == HEAD


# ── 9159: two people say what a "closed" dispute meant ──
_CASE_TABLES = ("provider_case_ends", "provider_case_answers", "provider_case_reports", "administrator_persons")


def _second_person_9159() -> tuple:
    """Every payment function's text, owner and rights, the view, the new relations, the action list and the owner's
    record of a reversal, before and after 9159."""
    with _owner() as conn:
        return (dict(conn.execute(
                    "SELECT oid::regprocedure::text, md5(pg_get_functiondef(oid)) || ' ' || proowner::regrole::text || ' ' || "
                    "COALESCE(proacl::text, '-') FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname ~ "
                    "'^(payment|provider|recovery|administrator_persons?)_'").fetchall()),
                {r[0] for r in conn.execute(
                    "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relname = ANY (%s)",
                    ([*_CASE_TABLES, "payment_provider_current", "payment_case_current", "provider_case_proofs"],))},
                conn.execute("SELECT pg_get_viewdef('public.payment_integrity_current'::regclass), (SELECT relacl::text "
                             "FROM pg_class WHERE oid = 'public.payment_integrity_current'::regclass)").fetchone(),
                conn.execute("SELECT md5(regexp_replace(pg_get_constraintdef(oid), ' NOT VALID$', '')) FROM pg_constraint "
                             "WHERE conname = 'stepup_challenges_action_check'").fetchone()[0],
                conn.execute("SELECT attnotnull FROM pg_attribute WHERE attname = 'finding_id' AND attrelid = "
                             "'public.payment_owner_reversal_records'::regclass").fetchone()[0])


def _clear_9159() -> None:
    """No person, report or answer left, also after a failure: a row would stop every later downgrade."""
    with _owner() as conn, conn.transaction():
        if conn.execute("SELECT to_regclass('public.provider_case_reports')").fetchone()[0] is None:
            return
        for table in _CASE_TABLES:
            conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER USER")
            conn.execute(f"DELETE FROM public.{table}")
            conn.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER USER")


def test_9159_round_trip_puts_the_four_texts_and_the_view_back_and_refuses_while_a_person_is_entered(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", DSN)
    cfg = _cfg()
    command.upgrade(cfg, "head")
    base = ScriptDirectory.from_config(cfg).get_revision("9159").down_revision
    try:
        _clear_9159()
        command.downgrade(cfg, base)
        before = _second_person_9159()
        assert before[1] == set() and before[4] is True
        command.upgrade(cfg, "9159")
        after = _second_person_9159()
        assert after[1] == {*_CASE_TABLES, "payment_provider_current", "payment_case_current",
                            "provider_case_proofs"} and after[4] is False
        assert len(set(after[0]) - set(before[0])) == 13 and after[2][1] == before[2][1] and after[3] != before[3]
        assert {n.split("(")[0] for n in before[0] if after[0][n] != before[0][n]} == {
            "payment_payout_block_rows", "payment_reversal_monitor", "payment_razorpay_reconciler_record",
            "payment_owner_reversal_record"}
        with _owner() as conn:
            uid = conn.execute("INSERT INTO public.users (email, role) VALUES ('migtest-9159@example.invalid', 'admin') "
                               "RETURNING id").fetchone()[0]
            conn.execute("SELECT public.administrator_person_set(%s, 'P1', 'MIGTEST 9159 entry')", (uid,))
            with pytest.raises(Exception, match="append-only|cannot be"):
                conn.execute("DELETE FROM public.administrator_persons")
        with pytest.raises(Exception, match="downgrade of 9159 refused"):
            command.downgrade(cfg, base)
        assert (_version(), _second_person_9159()) == ("9159", after)
        _clear_9159()
        command.downgrade(cfg, base)
        assert _second_person_9159() == before
    finally:
        _clear_9159()
        with _owner() as conn:
            conn.execute("DELETE FROM public.users WHERE email = 'migtest-9159@example.invalid'")
        command.upgrade(cfg, "head")
    assert _version() == HEAD
