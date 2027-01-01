"""The recorded administrator is the one who gave the passkey (migration 0117, row 20.5, Q-22), against real PostgreSQL
with the real roles and real passkey ceremonies. The two catalogue tests at the top are the list: a new function or
column that records an administrator fails them until it is guarded or explained here."""

import re
import threading
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest
from psycopg.types.json import Jsonb

from tests.agency.test_agency_commission_rates_db import affiliation, ceiling
from tests.agency.test_agency_invoicing_db import store  # noqa: F401
from tests.agency.test_agency_payments_db import _forget_switches, payments_switch  # noqa: F401
from tests.agency.test_agency_payments_db import approved as approved_invoice
from tests.agency.test_agency_payout_countries_db import _forget_countries, country, relocate  # noqa: F401
from tests.agency.test_agency_portal_db import portal  # noqa: F401
from tests.agency.test_agency_verification_db import EVIDENCE, FIELDS, D, fingerprint, identity, onboarded  # noqa: F401
from tests.agency.test_payee_approval_binding_db import approval, revocation
from tests.integration import DOMAIN, db, fixture_db, make_streamer, make_user, requires_db, update_streamer
from tests.payments.safeguard_standin import AGENCY as AGENCY_SAFEGUARDS, safeguards_present
from tests.stepup.test_mfa_api import ceremony, enroll
from tests.stepup.test_sec_a_f_db import GRANT, A, api, browser, rejected_application, review_status  # noqa: F401
from tests.stepup.test_stepup_db import CONSUME, admin, guards_off, may_reject, verifier  # noqa: F401
from tests.stepup.test_stepup_enforcement_db import approved, key_hash, mode, set_enforcement, signup  # noqa: F401

pytestmark = requires_db
REFUSED = psycopg.errors.InsufficientPrivilege
NOT_THE_PASSKEY = "recorded administrator is not the one who gave the passkey"
EVENT = ("INSERT INTO public.application_events (signup_id, action, actor_user_id) VALUES (%s, 'note', %s) "
         "RETURNING id::text")

GUARDED = {
    "user_signups.reviewed_by", "application_events.actor_user_id", "user_invites.invited_by",
    "creator_status_events.actor_user_id", "kyc_events.actor_user_id", "kyc_enforcement_events.actor_user_id",
    "kyc_payout_holds.cleared_by", "agency_application_events.actor_user_id", "agency_owner_invites.invited_by",
    "agency_affiliation_events.actor_user_id", "agency_status_events.actor_user_id", "agency_commission_rates.set_by",
    "agency_invoice_thresholds.set_by", "agency_invoice_events.actor_user_id", "agency_payee_verifications.verified_by",
    "agency_termination_requests.closed_by_user_id",  # 0120
    "streamer_name_changes.actor_user_id",  # 0135: an administrator's rename; the owner's own is not recorded
}
# Columns that name an account and have no guard, each with the reason.
WITH_EVENT = "a definer function writes it together with the guarded event of the same call; no runtime role may"
FROM_GRANT = "its only writer takes the administrator from the claimed grant"
COMPARED = "its only writer compares the administrator with the claimed grant"
NOT_ADMIN = "a creator, moderator or agency account, not an administrator's passkey action"
COLUMNS = {
    "agencies.created_by": WITH_EVENT, "agency_applications.reviewed_by": WITH_EVENT,
    "agency_affiliations.decided_by": WITH_EVENT, "agency_affiliations.terminated_by": WITH_EVENT,
    "agency_affiliations.activated_by": WITH_EVENT, "agency_invoice_payments.recorded_by": WITH_EVENT,
    "agency_invoice_payment_voids.voided_by": WITH_EVENT,
    "agency_invoices.decided_by": WITH_EVENT, "kyc_grace_grants.revoked_by": WITH_EVENT,
    "kyc_restrictions.created_by": WITH_EVENT, "kyc_restrictions.lifted_by": "nothing writes it yet",
    "kyc_identity_match_resolutions.reviewer_user_id": FROM_GRANT,
    "kyc_identity_matching_policy.reviewer_user_id": "the owner's setting, no runtime writer",
    "ledger_payout_approval_policy.approver_user_id": "the owner's setting, no runtime writer",
    "ledger_payout_batch_events.actor_user_id": FROM_GRANT, "ledger_payout_manifests.actor_user_id": FROM_GRANT,
    "ledger_payout_exports.actor_user_id": FROM_GRANT, "ledger_payout_export_deliveries.actor_user_id": FROM_GRANT,
    "ledger_settlement_batches.imported_by": FROM_GRANT, "ledger_settlement_sync_requests.requested_by": FROM_GRANT,
    "ledger_settlement_sync_switches.changed_by": FROM_GRANT,  # 0156
    "agency_commission_releases.actor_user_id": FROM_GRANT, "ledger_settlement_receipts.actor_user_id": FROM_GRANT,
    "ledger_settlement_transfers.actor_user_id": FROM_GRANT,
    "ledger_settlement_retention_classes.actor_user_id": "nothing writes it: no function, and its insert guard knows no "
                                                         "passkey action for it (0124, gate P-14)",
    "payment_owner_reversal_records.actor_user_id": FROM_GRANT,
    "provider_case_reports.actor_user_id": FROM_GRANT, "provider_case_answers.actor_user_id": FROM_GRANT,  # 9159
    "admin_account_events.actor_user_id": "its writer takes the claimed grant's administrator, or without a grant the "
                                          "live session's (then marked 'session', not 'passkey')",
    "ledger_creator_rates.actor_user_id": COMPARED, "agency_classification_events.actor_user_id": COMPARED,
    "creator_classification_events.actor_user_id": COMPARED,
    "ledger_adjustments.actor_user_id": FROM_GRANT, "ledger_creator_reserve_events.actor_user_id": FROM_GRANT,  # 0150
    "ledger_payout_restore_confirmations.actor_user_id": FROM_GRANT,
    "payment_refund_confirmations.actor_user_id": FROM_GRANT,  # 0134
    "stepup_actor_records.actor_user_id": "the proof itself",
    "report_versions.actor_user_id": "a correction takes the administrator from the claimed grant (report_correct); a "
                                     "range request needs no passkey (information only) and the timer names none",
    "moderation_actions.actor_user_id": NOT_ADMIN, "moderation_actions.moderator_id": NOT_ADMIN,
    "donations.approved_by_moderator_id": NOT_ADMIN, "banned_donors.banned_by_moderator_id": NOT_ADMIN,
    "banned_donors.unbanned_by_user_id": NOT_ADMIN, "moderator_notifications.moderator_id": NOT_ADMIN,
    "telegram_callback_mapping.moderator_id": NOT_ADMIN, "discord_callback_mapping.moderator_id": NOT_ADMIN,
    "creator_image_uploads.uploaded_by": NOT_ADMIN, "agency_invitations.created_by": NOT_ADMIN,
    "agency_invoices.submitted_by": NOT_ADMIN, "agency_invoice_events.actor_account_id": NOT_ADMIN,
    "agency_profile_events.actor_account_id": NOT_ADMIN,  # 0119: the agency owner account changing its own profile
}
# Functions that take an administrator or spend a passkey grant -> what their text must contain: the guarded table they
# record in, the function that does it for them, or the grant they read the administrator from.
GRANT_USER = "public.stepup_grants"
FUNCTIONS = {
    "agency_application_approve": "agency_application_events", "agency_application_reject": "agency_application_events",
    "agency_owner_invite_issue": "agency_owner_invites", "agency_affiliation_resolve": "agency_affiliation_events",
    "agency_affiliation_terminate": "agency_affiliation_events", "agency_close": "agency_status_events",
    "agency_suspend": "agency_status_events", "agency_reinstate": "agency_status_events",
    "agency_commission_rate_set": "agency_commission_rates", "agency_invoice_decide": "agency_invoice_events",
    "agency_invoice_threshold_set": "agency_invoice_thresholds",
    "agency_verification_record": "agency_payee_verifications",
    "agency_affiliation_activate": "agency_affiliation_events",
    "agency_termination_request_decide": "agency_termination_requests",  # 0120
    "agency_invoice_payment_write": "agency_invoice_events",
    "agency_invoice_payment_record": "agency_invoice_payment_write",
    "agency_invoice_payment_correct": "agency_invoice_payment_write",
    "agency_invoice_payment_void": "agency_invoice_events",
    "kyc_change_creator_status": "creator_status_events", "kyc_clear_payout_hold": "kyc_payout_holds",
    "kyc_record_provider_status": "kyc_events", "kyc_apply_refresh": "kyc_record_provider_status",
    "kyc_enforcement_log": "kyc_enforcement_events", "kyc_restrict_creator": "kyc_enforcement_log",
    "kyc_revoke_grace": "kyc_enforcement_log", "onboarding_issue_invite": "application_events",
    "ledger_payout_batch_approve": GRANT_USER, "ledger_payout_batch_reject": GRANT_USER,
    "ledger_payout_manifest_build": GRANT_USER, "ledger_payout_export_batch": GRANT_USER,
    "ledger_settlement_owner_grant": GRANT_USER,  # for the file import, receipt and transfer (0124), and 0150
    "ledger_settlement_sync_request": GRANT_USER,
    "ledger_settlement_sync_switch_set": GRANT_USER,  # 0156
    "kyc_identity_match_resolve": GRANT_USER, "agency_classify": GRANT_USER, "creator_classify": GRANT_USER,
    "agency_commission_release": GRANT_USER, "payment_owner_reversal_record": GRANT_USER,
    "payment_refund_confirm": GRANT_USER, "payment_capture_resolve": GRANT_USER,  # 0134
    "provider_case_report": GRANT_USER, "provider_case_answer": GRANT_USER,  # 9159
    "report_correct": GRANT_USER,  # 0151: the actor is the claimed grant's administrator, never an argument
}
UNGUARDED_FUNCTIONS = {
    "agency_owner_invite_withdraw": "records no name: withdraws only the administrator's own invitation",
    "admin_session_present": "reads only",
    "ledger_admin_entries": "reads only", "ledger_admin_fx": "reads only", "ledger_admin_summary": "reads only",
    "ledger_settlement_transfer_preview": "reads only", "provider_case_read": "reads only",  # 9159
    "ledger_settlement_preview": "reads only", "ledger_admin_creator_rates": "reads only",
    "ledger_admin_creator_fee": "reads only", "ledger_admin_settlement_lines": "reads only",
    "ledger_creator_rate_set": COLUMNS["ledger_creator_rates.actor_user_id"],
    "ledger_creator_reserves_list": "reads only", "ledger_creator_adjustments_list": "reads only",  # 0150
    "ledger_payout_restore_state": "reads only", "ledger_creator_reserve_preview": "reads only",
    "ledger_creator_reinstatements_list": "reads only",
    "admin_session_hold": "records nothing: the check before a write (0135); no runtime role may execute it",
    "donation_audio_replay": "a creator or moderator replays an alert; no passkey action, records only a label",
    "report_actor_ok": "reads only: whether the named account is an active administrator with a live session",
    "report_generate_core": "internal: only the month and range entry points call it; they decide the actor, and a named "
                            "administrator's session is checked again and held here before the insert",
    "report_admin_list": "reads only", "report_admin_get": "reads only",
    "report_request_range": "an information-only range report needs no passkey; it records the named administrator, "
                            "and the report is the record (report_versions.actor_user_id)",
}
FIND_COLUMNS = """
    SELECT c.relname || '.' || a.attname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
    WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p') AND a.attnum > 0
      AND NOT a.attisdropped AND a.atttypid = 'uuid'::regtype
      AND a.attname ~ '(_by$|_by_|actor|admin|reviewer|moderator_id|approver)'
"""
FIND_FUNCTIONS = """
    SELECT p.proname, p.prosrc FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace
      AND p.prorettype <> 'trigger'::regtype  -- a trigger takes no name: it checks the row's action
      AND (p.prosrc LIKE '%stepup\\_authorize(%' OR EXISTS (SELECT 1 FROM unnest(p.proargnames) n
           WHERE n ~ '^p_(actor|admin|reviewer|approver)'))
"""


def records(source_id) -> list[tuple]:
    with fixture_db() as conn:
        return conn.execute("SELECT source_table, actor_user_id::text, grant_id::text FROM public.stepup_actor_records "
                            "WHERE source_id = %s ORDER BY id", (str(source_id),)).fetchall()


def other_admin(name: str) -> str:
    return admin(name)[0]  # signed in: 0135 refuses the name of one who is not


# ── the catalogue ───────────────────────────────────────────────────────────────

def test_every_column_that_names_an_account_is_guarded_or_explained():
    with fixture_db() as conn:
        found = {r[0] for r in conn.execute(FIND_COLUMNS)}
        guards = {r[0] for r in conn.execute("""
            SELECT c.relname || '.' || split_part(encode(t.tgargs, 'escape'), '\\000', 1)
            FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
            WHERE t.tgfoid = 'public.stepup_actor_guard()'::regprocedure AND t.tgenabled = 'O'""")}
    assert guards == GUARDED
    assert found - GUARDED - set(COLUMNS) == set(), "new column: guard it, or explain it in COLUMNS"
    assert (GUARDED | set(COLUMNS)) - found == set(), "stale entry"


def test_every_function_that_records_an_administrator_is_guarded_or_explained():
    with fixture_db() as conn:
        found = dict(conn.execute(FIND_FUNCTIONS).fetchall())
    assert set(found) - set(FUNCTIONS) - set(UNGUARDED_FUNCTIONS) == set(), "new function: guard it, or explain it"
    assert (set(FUNCTIONS) | set(UNGUARDED_FUNCTIONS)) - set(found) == set(), "stale entry"
    tables = {c.split(".")[0] for c in GUARDED}
    for name, via in FUNCTIONS.items():
        assert via in tables or via == GRANT_USER or via in FUNCTIONS, (name, via)
        writes = rf"(INSERT INTO|UPDATE)\s+public\.{via}\b" if via in tables else rf"\b{re.escape(via)}\b"
        assert re.search(writes, found[name]), (name, via)


def test_the_catalogue_notices_a_new_function_and_a_new_column():
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        conn.execute("CREATE FUNCTION public.authtest_new(p_actor uuid) RETURNS void LANGUAGE sql AS 'SELECT NULL::void'")
        conn.execute("CREATE TABLE public.authtest_new_events (id uuid, approved_by uuid)")
        functions = {r[0] for r in conn.execute(FIND_FUNCTIONS)}
        columns = {r[0] for r in conn.execute(FIND_COLUMNS)}
    assert functions - set(FUNCTIONS) - set(UNGUARDED_FUNCTIONS) == {"authtest_new"}
    assert columns - GUARDED - set(COLUMNS) == {"authtest_new_events.approved_by"}


def test_no_runtime_role_writes_a_record_or_calls_the_guard_and_the_history_is_append_only():
    write = "INSERT INTO public.stepup_actor_records (source_table, source_id, actor_user_id) VALUES ('x', 'x', %s)"
    uid = other_admin("actor-acl")
    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
                 "hyperchat_readonly"):
        with pytest.raises((REFUSED, psycopg.errors.ReadOnlySqlTransaction)), db(role) as conn:
            conn.execute(write, (uid,))  # readonly connects read-only; its missing grant is checked below
        with fixture_db() as conn:
            assert not conn.execute("SELECT has_function_privilege(%s, 'public.stepup_actor_guard()', 'EXECUTE')",
                                    (role,)).fetchone()[0], role
    with fixture_db() as conn:
        assert conn.execute("SELECT has_table_privilege('hyperchat_readonly', 'public.stepup_actor_records', 'INSERT')"
                            ).fetchone()[0] is False
    for sql in ("UPDATE public.stepup_actor_records SET grant_id = NULL", "DELETE FROM public.stepup_actor_records",
                "TRUNCATE public.stepup_actor_records"):  # the schema owner neither
        with fixture_db() as conn, pytest.raises(REFUSED), conn.transaction():
            conn.execute(write, (uid,))
            conn.execute(sql)


# ── every function, called directly with its own valid grant ─────────────────────

@pytest.fixture
def agency_safeguards():
    """One of the recorded actions is an agency payment, which 0123 keeps closed."""
    with safeguards_present(AGENCY_SAFEGUARDS):
        yield


@pytest.mark.usefixtures("agency_safeguards")
def test_a_grant_of_one_administrator_never_records_another(portal, store, identity, mode):  # noqa: F811
    """For each function: A's grant for exactly this operation, B (also an active administrator) as the recorded name.
    Refused, nothing written, A's grant unspent; the same call with A's name then succeeds and is recorded as proven.
    0137: before that, the same call with the name of anyone not signed in is refused, and while passkeys are enforced
    A's own live session does not replace A's passkey."""
    from tests.stepup.test_audit_record_rights_db import not_present  # it imports this module
    b, absent = other_admin("actor-b"), not_present("actor-absent")
    numbers = iter(range(100))
    with fixture_db() as conn:
        enforced = conn.execute("SELECT state FROM public.stepup_enforcement").fetchone()[0] == "active"

    def without_passkey(sql, values) -> str:
        """What the function answers, or why the database refuses; rolled back."""
        try:
            with db() as conn, conn.transaction(force_rollback=True):
                return str(conn.execute(sql, values).fetchone()[0])
        except REFUSED as refused:
            return str(refused)

    def check(action, target, params, sql, args, table, role="hyperchat_app"):
        g, spend = approved(mode, f"actor-a{next(numbers)}", action, target, params)
        a = spend[1]
        with pytest.raises(REFUSED, match=NOT_THE_PASSKEY), db(role) as conn, conn.transaction():
            assert conn.execute(CONSUME, spend).fetchone()[0] == "ok"
            conn.execute(sql, args(b))
        if role == "hyperchat_app":  # 0135 covers hyperchat_lifecycle (test_audit_record_rights_db.py)
            assert {without_passkey(sql, args(who)) for who in absent} == {"not_authorized"}, action
            if enforced:
                assert "step" in without_passkey(sql, args(a)), action  # "step-up required", "step_up_required"
        with db(role) as conn, conn.transaction():
            assert conn.execute(CONSUME, spend).fetchone()[0] == "ok", action
            result = conn.execute(sql, args(a)).fetchone()
        with fixture_db() as conn:
            rows = conn.execute("SELECT DISTINCT source_table, actor_user_id::text FROM public.stepup_actor_records "
                                "WHERE grant_id = %s", (g["grant_id"],)).fetchall()
        assert (table, a) in rows and {who for _, who in rows} == {a}, (action, result, rows)
        return result

    email = ("actor-new-agency" + DOMAIN).lower()
    with fixture_db() as conn:
        application = conn.execute(
            "INSERT INTO public.agency_applications (organization_name, organization_type, country_code, "
            "representative_name, contact_email, description, terms_version, terms_sha256) VALUES "
            "('Actor Agency', 'agency', 'IN', 'Rep', %s, 'd', 'v1', repeat('a', 64)) RETURNING id::text",
            (email,)).fetchone()[0]
    result = check("agency.application.approve", f"agency-application:{application}",
                   {"email": email, "organization_name": "Actor Agency"},
                   "SELECT * FROM public.agency_application_approve(%s, %s)", lambda who: (application, who),
                   "agency_application_events")
    agency, token = str(result[1]), key_hash()
    check("agency.owner.invite", f"agency:{agency}", {"email": email},
          "SELECT * FROM public.agency_owner_invite_issue(%s, %s, %s, 7)", lambda who: (agency, who, token),
          "agency_owner_invites")
    check("agency.invoice_threshold.set", f"agency:{agency}", {"currency": "INR", "minimum_minor": 100},
          "SELECT * FROM public.agency_invoice_threshold_set(%s, %s, 'INR', 100, 'x')", lambda who: (agency, who),
          "agency_invoice_thresholds")
    relocate(agency, "XY")
    country("XY", True)
    verification = "SELECT * FROM public.agency_verification_record(%s, %s, %s, %s, %s, 'x')"
    for action, fields in (("verify", FIELDS), ("revoke", {})):
        check("agency.verification.record", f"agency:{agency}",
              approval(FIELDS, "XY", EVIDENCE, "x") if action == "verify" else revocation(agency, EVIDENCE, "x"), verification,
              lambda who, a=action, f=fields: (agency, who, a, Jsonb(f), Jsonb(EVIDENCE)), "agency_payee_verifications")
    check("agency.suspend", f"agency:{agency}", {"cause": "admin_decision"},
          "SELECT public.agency_suspend(%s, %s, 'admin_decision', 'x')", lambda who: (agency, who),
          "agency_status_events")
    check("agency.reinstate", f"agency:{agency}", {},
          "SELECT public.agency_reinstate(%s, %s, 'x')", lambda who: (agency, who), "agency_status_events")
    check("agency.close", f"agency:{agency}", {"cause": "admin_decision"},
          "SELECT public.agency_close(%s, %s, 'admin_decision', 'x')", lambda who: (agency, who),
          "agency_status_events")

    with fixture_db() as conn:
        state = conn.execute("SELECT state FROM public.stepup_enforcement").fetchone()[0]
    set_enforcement("draft")  # the partner fixture's own administrators have no passkey
    aff, _ = affiliation(portal, "actor-aff")
    ceiling(300)
    joining, creator, _ = onboarded(portal, "actor-act")
    fingerprint(creator, D)
    owed = approved_invoice(portal, "actor-pay", "XZ")[3]
    payments_switch(True)
    set_enforcement(state)
    with fixture_db() as conn:
        partner, account = conn.execute(
            "SELECT f.agency_id::text, a.id::text FROM public.agency_affiliations f JOIN public.agency_accounts a "
            "ON a.agency_id = f.agency_id WHERE f.id = %s", (aff,)).fetchone()
        invoice = conn.execute(
            "INSERT INTO public.agency_invoices (agency_id, submitted_by, currency, amount_minor, invoice_number, "
            "invoice_date, legal_name, billing_address, document_id, document_sha256, document_size, idempotency_key, "
            "request_hash) VALUES (%s, %s, 'INR', 100, 'ACTOR-1', current_date, 'L', 'B', gen_random_uuid(), %s, 10, "
            "'actor-guard-1', %s) RETURNING id::text", (partner, account, key_hash(), key_hash())).fetchone()[0]
    at = int((datetime.now(UTC) + timedelta(days=2)).timestamp())
    check("agency.commission.set", f"agency-affiliation:{aff}", {"rate_bp": 100, "effective_from": at},
          "SELECT * FROM public.agency_commission_rate_set(%s, %s, 100, %s, 'x')", lambda who: (aff, who, at),
          "agency_commission_rates")
    check("agency.invoice.decide", f"agency-invoice:{invoice}", {"action": "reject"},
          "SELECT * FROM public.agency_invoice_decide(%s, %s, 'reject', 'x')", lambda who: (invoice, who),
          "agency_invoice_events")
    with fixture_db() as conn:
        conn.execute("UPDATE public.agency_affiliations SET state = 'needs_admin_review', match_result = 'ambiguous' "
                     "WHERE id = %s", (aff,))
    check("agency.affiliation.clear", f"agency-affiliation:{aff}", {},
          "SELECT public.agency_affiliation_resolve(%s, %s, 'clear', 'x')", lambda who: (aff, who),
          "agency_affiliation_events")
    check("agency.affiliation.terminate", f"agency-affiliation:{aff}", {"cause": "admin_decision"},
          "SELECT public.agency_affiliation_terminate(%s, %s, 'admin_decision', 'x')", lambda who: (aff, who),
          "agency_affiliation_events")

    check("agency.affiliation.activate", f"agency-affiliation:{joining}", {"action": "activate"},
          "SELECT * FROM public.agency_affiliation_activate(%s, %s)", lambda who: (joining, who),
          "agency_affiliation_events")
    asker = make_user("actor-asker" + DOMAIN)  # 0120: the creator's request to end the partnership, decided twice
    with fixture_db() as conn:
        requests = [conn.execute("INSERT INTO public.agency_termination_requests (affiliation_id, side, creator_user_id, "
                                 "reason) VALUES (%s, 'creator', %s, 'x') RETURNING id::text", (f, asker)).fetchone()[0]
                    for f in (aff, joining)]
    check("agency.termination_request.refuse", f"agency-termination-request:{requests[0]}", {},
          "SELECT public.agency_termination_request_decide(%s, %s, 'refuse', 'x')", lambda who: (requests[0], who),
          "agency_termination_requests")
    check("agency.affiliation.terminate", f"agency-affiliation:{joining}", {"cause": "creator_request"},
          "SELECT public.agency_termination_request_decide(%s, %s, 'approve', 'x')", lambda who: (requests[1], who),
          "agency_termination_requests")
    target, paid = f"agency-invoice:{owed}", {"method": "bank_transfer", "reference": "ACTOR-UTR-1"}
    payment = check("agency.invoice.pay", target, paid,
                    "SELECT * FROM public.agency_invoice_payment_record(%s, %s, %s, 'bank_transfer', 'ACTOR-UTR-1', NULL, "
                    "NULL)", lambda who: (owed, who, date.today()), "agency_invoice_events")[1]
    check("agency.invoice.payment.void", target, {"action": "void"},
          "SELECT * FROM public.agency_invoice_payment_void(%s, %s, 'x')", lambda who: (owed, who),
          "agency_invoice_events")
    check("agency.invoice.payment.correct", target, {**paid, "corrects": str(payment)},
          "SELECT * FROM public.agency_invoice_payment_correct(%s, %s, %s, %s, 'bank_transfer', 'ACTOR-UTR-1', 'x', NULL, "
          "NULL)", lambda who: (owed, who, payment, date.today()), "agency_invoice_events")

    user = make_user("actor-hold" + DOMAIN)
    with fixture_db() as conn:
        hold = conn.execute("INSERT INTO public.kyc_payout_holds (user_id, reason) VALUES (%s, 'non_pan_kyc') "
                            "RETURNING id::text", (user,)).fetchone()[0]
    check("kyc.payout_hold.clear", f"user:{user}", {"hold_id": hold},
          "SELECT public.kyc_clear_payout_hold(%s, %s, 'x')", lambda who: (hold, who), "kyc_payout_holds")
    creator = make_streamer("authtest-actor-react", make_user("actor-react" + DOMAIN))
    update_streamer(creator, status="suspended")
    check("creator.reactivate", f"creator:{creator}", {"expected_status": "suspended"},
          "SELECT public.kyc_change_creator_status(%s, 'reactivate', 'suspended', %s, NULL, NULL)",
          lambda who: (creator, who), "creator_status_events", role="hyperchat_lifecycle")


# ── the rows the API writes itself ──────────────────────────────────────────────

def test_the_api_cannot_record_another_administrator_with_a_passkey(api, monkeypatch):  # noqa: F811
    """Over HTTP: an API that hands the operation another administrator's id is refused by the database, and the same
    approval still works for its own administrator."""
    from app.admin.applications import ApplicationRepository
    a_id, b_id = other_admin("actor-http-a"), other_admin("actor-http-b")
    application = rejected_application("actor-http-app")
    b, h = browser(api, "actor-http-a" + DOMAIN)
    auth = enroll(api, b, h, "actor-http-a" + DOMAIN)
    grant = ceremony(b, h, auth, "application.reopen", f"application:{application}", {})["grant_id"]
    url, headers = f"{A}/applications/{application}/reopen", {**h, GRANT: grant}
    real = ApplicationRepository.reopen

    async def swapped(self, signup_id, actor_id, note, grant=None):
        return await real(self, signup_id, b_id, note, grant)

    with monkeypatch.context() as patch:
        patch.setattr(ApplicationRepository, "reopen", swapped)
        try:
            assert b.post(url, json={}, headers=headers).status_code >= 500
        except REFUSED:
            pass  # the test client re-raises what the server answers as a 500
    assert review_status(application) == "rejected"
    r = b.post(url, json={}, headers=headers)
    assert r.status_code == 200, r.text
    with fixture_db() as conn:
        events = conn.execute("SELECT id, actor_user_id::text FROM public.application_events WHERE signup_id = %s",
                              (application,)).fetchall()
    assert [who for _, who in events] == [a_id]
    assert records(events[0][0]) == [("application_events", a_id, grant)]
    assert records(application) == [("user_signups", a_id, grant)]


def test_a_decision_cannot_keep_or_arrive_with_another_administrators_name(mode):  # noqa: F811
    """hyperchat_app writes applications itself: with A's passkey, a reopened application that keeps or takes B's name
    and a new one inserted with B's name are all refused."""
    b = other_admin("actor-keep-b")
    apps = [rejected_application(f"actor-keep-{i}") for i in range(3)]
    with fixture_db() as conn:
        conn.execute("UPDATE public.user_signups SET reviewed_by = %s WHERE id = ANY(%s::uuid[])", (b, apps))
    before = [records(app) for app in apps]
    assert before == [[("user_signups", b, None)]] * 3
    reopen = "UPDATE public.user_signups SET review_status = 'submitted', rejection_reason = NULL WHERE id = %s"
    insert = ("INSERT INTO public.user_signups (name, email, mobile_number, reviewed_by) "
              "VALUES ('K', %s, '+91 90000 41171', %s) RETURNING id::text")
    g, spend = approved(mode, "actor-keep-a", "application.reopen", f"application:{apps[0]}", {})
    a = spend[1]
    named = reopen.replace("SET ", "SET reviewed_by = %s, reviewed_at = now(), ")
    for sql, args, why in (
            (named, (b, apps[0]), NOT_THE_PASSKEY),
            (reopen, (apps[0],), "dated now and names"),  # 0135: neither B's old name nor nobody's
            (named, (None, apps[0]), "dated now and names"),
            (insert, ("actor-keep-new" + DOMAIN, b), "")):  # nor may a new application arrive reviewed
        with pytest.raises(REFUSED, match=why), db() as conn, conn.transaction():
            assert conn.execute(CONSUME, spend).fetchone()[0] == "ok"
            conn.execute(sql, args)
    with db() as conn, conn.transaction():
        assert conn.execute(CONSUME, spend).fetchone()[0] == "ok"
        conn.execute(named, (a, apps[0]))
    assert records(apps[0]) == [("user_signups", b, None), ("user_signups", a, g["grant_id"])]
    with pytest.raises(REFUSED), db() as conn:  # nor without a passkey
        conn.execute(insert, ("actor-keep-new" + DOMAIN, b))

    g, spend = approved(mode, "actor-keep-c", "application.reopen", f"application:{apps[1]}", {})
    with fixture_db() as conn, conn.transaction(force_rollback=True):  # the gap, with the trigger as it was
        conn.execute("DROP TRIGGER stepup_actor_guard ON public.user_signups")
        conn.execute("CREATE TRIGGER stepup_actor_guard AFTER UPDATE OF reviewed_by ON public.user_signups FOR EACH ROW "
                     "EXECUTE FUNCTION public.stepup_actor_guard('reviewed_by')")
        assert conn.execute(CONSUME, spend).fetchone()[0] == "ok"
        conn.execute(reopen, (apps[1],))
        conn.execute(insert, ("actor-keep-gap" + DOMAIN, b))
        assert conn.execute("SELECT count(*) FROM public.stepup_actor_records WHERE grant_id = %s",
                            (g["grant_id"],)).fetchone()[0] == 0  # both written, neither noticed


def test_a_name_without_a_grant_is_recorded_as_not_proven_and_a_missing_name_is_the_grants(mode):  # noqa: F811
    app, b = signup("actor-draft"), other_admin("actor-draft-b")
    with db() as conn:  # an action that needs no passkey
        event = conn.execute(EVENT, (app, b)).fetchone()[0]
        automatic = conn.execute(EVENT, (app, None)).fetchone()[0]
    assert records(event) == [("application_events", b, None)]
    assert records(automatic) == []  # nobody to prove
    g, spend = approved(mode, "actor-draft-a", "application.reopen", f"application:{app}", {})
    with db() as conn, conn.transaction():
        assert conn.execute(CONSUME, spend).fetchone()[0] == "ok"
        hidden = conn.execute(EVENT, (app, None)).fetchone()[0]
    assert records(hidden) == [("application_events", spend[1], None)]  # 0135: a note is not what A approved
    _, again = approved(mode, "actor-draft-c", "application.reopen", f"application:{app}", {})
    with db() as conn, conn.transaction():  # a row created in a passkey transaction is not decided by its administrator
        assert conn.execute(CONSUME, again).fetchone()[0] == "ok"
        created = conn.execute("INSERT INTO public.user_signups (name, email, mobile_number) VALUES ('A', %s, "
                               "'+91 90000 41170') RETURNING id::text", ("actor-created" + DOMAIN,)).fetchone()[0]
    assert records(created) == []


def test_the_record_outlives_the_account_and_a_later_change_of_the_name_is_recorded_too():
    app, b, c = signup("actor-gone"), other_admin("actor-gone-b"), other_admin("actor-gone-c")
    with db() as conn:
        event = conn.execute(EVENT, (app, b)).fetchone()[0]
        for who, status, reason in ((b, "rejected", "x"), (c, "submitted", None)):
            with conn.transaction():
                if status == "rejected":  # 0136: never without its passkey
                    spend = may_reject(who, app, reason)
                    assert conn.execute(*spend).fetchone()[0] == "ok"
                conn.execute("UPDATE public.user_signups SET review_status = %s, rejection_reason = %s, reviewed_by = %s, "
                             "reviewed_at = now() WHERE id = %s", (status, reason, who, app))
    with fixture_db() as conn:
        conn.execute("DELETE FROM public.users WHERE id = ANY(%s::uuid[])", ([b, c],))
        assert conn.execute("SELECT reviewed_by::text FROM public.user_signups WHERE id = %s",
                            (app,)).fetchone()[0] == c  # 0135: the id stays
    assert records(event) == [("application_events", b, None)]
    assert records(app) == [("user_signups", b, spend[1][0]), ("user_signups", c, None)]


# ── transactions ────────────────────────────────────────────────────────────────

def test_two_administrators_at_once_each_prove_only_themselves(mode):  # noqa: F811
    apps = [rejected_application("actor-race-1"), rejected_application("actor-race-2")]
    reopen = ("UPDATE public.user_signups SET review_status = 'submitted', rejection_reason = NULL, reviewed_by = %s, "
              "reviewed_at = now() WHERE id = %s")
    grants = [approved(mode, f"actor-race-{i}", "application.reopen", f"application:{app}", {})
              for i, app in enumerate(apps)]
    barrier, errors = threading.Barrier(2, timeout=20), []

    def act(i):
        own, other = grants[i][1][1], grants[1 - i][1][1]
        try:
            with db() as conn, conn.transaction():
                assert conn.execute(CONSUME, grants[i][1]).fetchone()[0] == "ok"
                barrier.wait()  # both grants are spent, neither transaction has committed
                with pytest.raises(REFUSED, match=NOT_THE_PASSKEY), conn.transaction():
                    conn.execute(EVENT, (apps[i], other))
                conn.execute(reopen, (own, apps[i]))
                barrier.wait()
        except BaseException as exc:  # noqa: BLE001 - reported by the main thread
            errors.append(exc)
            barrier.abort()

    threads = [threading.Thread(target=act, args=(i,)) for i in (0, 1)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert errors == []
    for i in (0, 1):
        assert records(apps[i])[-1:] == [("user_signups", grants[i][1][1], grants[i][0]["grant_id"])]


def test_an_old_grant_from_a_restored_backup_proves_and_refuses_nothing(verifier):  # noqa: F811
    """A restored database counts transactions from a lower number: an old grant may carry the id of a new one."""
    app, b = signup("actor-restore"), other_admin("actor-restore-b")
    g, _ = approved(verifier, "actor-restore-a", "application.reopen", f"application:{app}", {})
    with guards_off("stepup_grants") as conn:
        conn.execute("UPDATE public.stepup_grants SET consumed_at = now() - interval '1 day', "
                     "consumed_txid = pg_current_xact_id() WHERE id = %s", (g["grant_id"],))
        event = conn.execute(EVENT, (app, b)).fetchone()[0]
    assert records(event) == [("application_events", b, None)]
