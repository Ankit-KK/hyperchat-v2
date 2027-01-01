"""GET /api/v1/admin/audit (18.11): what it shows, what it must never show, and that it only reads."""

import asyncio
import hashlib
import re
import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from app.admin import audit_log
from tests.integration import (
    DOMAIN,
    FIXTURE_ROLE,
    PG_HOST,
    db,
    make_donation,
    make_streamer,
    moderate,
    new_browser,
    requires_db,
    signed_in,
    target,
)

pytestmark = requires_db
AUDIT = "/api/v1/admin/audit"
FIELDS = {"created_at", "area", "action", "actor_type", "actor_id", "subject_type", "subject_id", "from_status",
          "to_status", "has_note", "proof"}
PII = "Personal Data leak@example.invalid"  # planted in every free-text, name and address column
NOW = datetime(2026, 12, 10, tzinfo=UTC)


def _admin(app) -> dict:
    return signed_in(app, "boss" + DOMAIN, role="admin")


def _get(app, **params) -> dict:
    r = app.get(AUDIT, params=params)
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    return r.json()


def test_only_an_administrator_reads_it_and_bad_filters_are_refused(app):
    assert new_browser(app).get(AUDIT).status_code == 401
    plain = new_browser(app)
    signed_in(plain, "plain" + DOMAIN)
    assert plain.get(AUDIT).status_code == 403
    _admin(app)
    for params, code in (({"limit": 201}, 422), ({"area": "payouts"}, 422), ({"action": "x' OR 1=1"}, 422),
                         ({"actor_id": "leak@example.invalid"}, 422), ({"subject_id": "x"}, 422),
                         ({"date_from": "2026-01-02", "date_to": "2026-01-01"}, 400),
                         ({"date_from": "2024-01-01", "date_to": "2026-01-01"}, 400),
                         ({"date_to": "0001-01-01"}, 400)):
        assert app.get(AUDIT, params=params).status_code == code, params


def test_a_real_change_shows_who_and_what_but_not_the_note(app):
    headers = _admin(app)
    sid, other = make_streamer("authtest-audit"), make_streamer("authtest-audit-b")
    for creator in (sid, other):
        r = app.post(f"/api/v1/admin/creators/{creator}/suspend", headers=headers,
                     json={"expected_status": "active", "reason": PII})
        assert r.status_code == 200, r.text
    moderate(make_donation(sid), "approved")
    with db() as conn:
        boss = conn.execute("SELECT id::text FROM public.users WHERE email = %s", ("boss" + DOMAIN,)).fetchone()[0]
        before = conn.execute("SELECT count(*) FROM public.creator_status_events").fetchone()

    body = _get(app, subject_id=sid)
    assert body["total"] == 2 and all(set(e) == FIELDS for e in body["events"])
    moderation, suspended = body["events"]  # newest first
    assert (moderation["area"], moderation["action"], moderation["actor_type"]) == ("moderation", "approve", "unknown")
    assert {k: v for k, v in suspended.items() if k != "created_at"} == {
        "area": "creators", "action": "suspend", "actor_type": "account", "actor_id": boss, "subject_type": "creator",
        "subject_id": sid, "from_status": "active", "to_status": "suspended", "has_note": True, "proof": "session"}
    assert PII not in str(body)

    both = _get(app, actor_id=boss, action="suspend", area="creators")
    assert both["total"] == 2
    pages = [_get(app, actor_id=boss, limit=1, offset=n) for n in (0, 1, 2)]
    assert [p["total"] for p in pages] == [2, 2, 2]
    assert [e["subject_id"] for p in pages for e in p["events"]] == [other, sid]
    assert _get(app, subject_id=sid, date_to=suspended["created_at"])["total"] == 0  # date_to is not included
    assert _get(app, subject_id=sid, date_from=suspended["created_at"])["total"] == 2
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.creator_status_events").fetchone() == before


# ── Every table, with its real columns and CHECKs, in a schema that is rolled back ──────────────────────────────

ACTOR, CREATOR, ACCOUNT, APPLICATION, AGENCY, AFFILIATION, INVOICE, HOLD, EVENT = (str(uuid.uuid4()) for _ in range(9))
X = str(uuid.uuid4())  # any other required id
CASE = str(uuid.uuid4())


def text_hashes(*columns: str) -> dict:
    """9159: each text's hash as the guard writes it (the fixture's tables have the CHECKs, not the trigger)."""
    return {"text_salt": X, **{c: PII for c in columns},
            **{f"{c}_sha256": hashlib.sha256(f"{X}|{c}|{PII}".encode()).hexdigest() for c in columns}}


RESOLVED = "captured_without_donation_resolved"
# (table, columns, the expected (action, actor_type, has_note), or None when the row must not appear)
LIFT = str(uuid.uuid4())
ROWS = [
    ("creator_status_events", dict(id=EVENT, streamer_id=CREATOR, action="activate", from_status="pending",
                                   to_status="active", reason="auto"), ("activate", "automatic", False)),
    ("creator_status_events", dict(id=X, streamer_id=CREATOR, action="suspend", from_status="active",
                                   to_status="suspended", reason=PII), ("suspend", "unknown", True)),
    ("creator_classification_events", dict(id=1, streamer_id=CREATOR, classification="real", actor_user_id=ACTOR,
                                           grant_id=X, reason=PII), ("creator_classified", "account", True)),
    ("application_events", dict(signup_id=APPLICATION, action="invite", note="auto"), ("invite", "automatic", False)),
    ("application_events", dict(signup_id=APPLICATION, action="reject", note="agency invitation: existing creator (x)"),
     ("reject", "automatic", True)),
    ("application_events", dict(signup_id=APPLICATION, action="note", note=PII, actor_user_id=ACTOR),
     ("note", "account", True)),
    ("kyc_enforcement_events", dict(action="enforcement_activated", operator=PII),
     ("enforcement_activated", "operator", False)),
    ("kyc_enforcement_events", dict(action="grace_expired", streamer_id=CREATOR), ("grace_expired", "automatic", False)),
    ("kyc_events", dict(user_id=ACCOUNT, action="admin_refresh", from_status="In Review", to_status="Declined",
                        source="admin_refresh", actor_user_id=ACTOR), ("kyc_refreshed", "account", False)),
    ("kyc_events", dict(user_id=ACCOUNT, action="status_changed", to_status="Declined", source="webhook"), None),
    ("kyc_account_events", dict(action="pin_moved", account_id=PII, user_id=ACCOUNT, operator=PII, reason=PII),
     ("provider_pin_moved", "operator", True)),
    ("streamer_name_changes", dict(id=1, streamer_id=CREATOR, old_name="x", new_name=PII, actor_user_id=ACTOR,
                                   actor_via="admin"), ("name_changed", "account", False)),
    ("streamer_name_changes", dict(id=2, streamer_id=CREATOR, old_name="x", new_name=PII, actor_user_id=X,
                                   actor_via="owner"), None),
    ("agency_owner_invites", dict(agency_id=AGENCY, email="leak@example.invalid", token_hash="a" * 64,
                                  invited_by=ACTOR, expires_at=NOW + timedelta(days=1)),
     ("owner_invited", "account", False)),
    ("admin_account_events", dict(action="recording_started"), ("recording_started", "automatic", False)),
    ("admin_account_events", dict(action="account_changed", actor_user_id=ACTOR, proof="session", subject_type="account",
                                  subject_id=ACCOUNT, related_id=CREATOR,
                                  changed_fields=["role", "is_active", "streamer_id"], old_role="streamer",
                                  new_role="user", old_active=True, new_active=False),
     ("account_changed", "account", False)),
    ("admin_account_events", dict(action="google_account_linked", proof="operator", subject_type="account",
                                  subject_id=ACCOUNT), ("google_account_linked", "operator", False)),
    ("user_invites", dict(email="leak@example.invalid", role="admin", token_hash="b" * 64, invited_by=ACTOR,
                          expires_at=NOW + timedelta(days=1)), ("invitation_sent", "account", False)),
    ("user_invites", dict(email="leak@example.invalid", role="streamer", streamer_id=CREATOR, token_hash="c" * 64,
                          invited_by=ACTOR, expires_at=NOW + timedelta(days=1), signup_id=APPLICATION), None),
    ("kyc_payout_holds", dict(user_id=ACCOUNT, reason="non_pan_kyc", set_at=NOW, cleared_at=NOW,
                              cleared_reason="admin", cleared_by=ACTOR, clear_note=PII),
     ("payout_hold_cleared", "account", True)),
    ("kyc_payout_holds", dict(user_id=ACCOUNT, reason="non_pan_kyc", set_at=NOW, cleared_at=NOW,
                              cleared_reason="pan_verified"), None),
    ("moderation_actions", dict(streamer_id=CREATOR, donation_id=X, action_type="reject", action_source="telegram",
                                moderator_name=PII, moderator_telegram_id=PII, new_status="rejected", notes=PII),
     ("reject", "moderator", True)),
    ("moderation_actions", dict(streamer_id=CREATOR, donation_id=X, action_type="approve", action_source="system"),
     ("approve", "automatic", False)),
    ("agency_application_events", dict(application_id=X, action="reject", actor_user_id=ACTOR, note=PII),
     ("application_reject", "account", True)),
    ("agency_status_events", dict(agency_id=AGENCY, action="closed", cause="for_cause", previous_status="active",
                                  actor_user_id=ACTOR, note=PII, affiliations_terminated=0, invitations_revoked=0,
                                  sessions_revoked=0), ("agency_closed", "account", True)),
    ("agency_classification_events", dict(agency_id=AGENCY, classification="test", actor_user_id=ACTOR, grant_id=X,
                                          reason=PII), ("agency_classified", "account", True)),
    ("agency_payee_verifications", dict(agency_id=AGENCY, action="revoked", evidence=f'{{"x": "{PII}"}}', reason=PII,
                                        verified_by=ACTOR), ("payee_revoked", "account", True)),
    ("agency_affiliation_events", dict(affiliation_id=AFFILIATION, action="created", note=PII),
     ("affiliation_created", "automatic", False)),
    ("agency_termination_requests", dict(affiliation_id=AFFILIATION, side="creator", creator_user_id=ACCOUNT,
                                         state="refused", closed_at=NOW, closed_by_user_id=ACTOR, decision_note=PII),
     ("termination_request_refused", "account", True)),
    ("agency_termination_requests", dict(affiliation_id=AFFILIATION, side="creator", creator_user_id=ACCOUNT,
                                         state="open"), None),  # an open request is no decision
    ("agency_invoice_events", dict(id=1, invoice_id=INVOICE, action="submitted", to_state="submitted",
                                   actor_account_id=X), ("invoice_submitted", "agency", False)),
    ("agency_invoice_thresholds", dict(agency_id=AGENCY, currency="INR", minimum_minor=1, set_by=ACTOR, reason=PII),
     ("invoice_threshold_set", "account", True)),
    ("agency_commission_rates", dict(affiliation_id=AFFILIATION, agency_id=AGENCY, rate_bp=100, set_by=ACTOR,
                                     effective_from=NOW + timedelta(days=1), reason=PII),
     ("commission_rate_set", "account", True)),
    ("agency_for_cause_holds", dict(id=HOLD, agency_id=AGENCY, opened_by="owner", note=PII, recorded_by=PII),
     ("for_cause_hold_opened", "operator", True)),
    ("agency_for_cause_decisions", dict(hold_id=HOLD, decision="released", note=PII, recorded_by=PII),
     ("for_cause_released", "operator", True)),
    ("agency_commission_loss_approvals", dict(affiliation_id=AFFILIATION, note=PII, recorded_by=PII),
     ("commission_loss_approved", "operator", True)),
    ("agency_commission_hold_lifts", dict(agency_id=AGENCY, basis="active_at_checkout", currency="INR", net_minor=1,
                                          accrual_count=1, note=PII, recorded_by=PII),
     ("commission_hold_lifted", "operator", True)),
    ("agency_commission_hold_lifts", dict(id=LIFT, agency_id=AGENCY, basis="active_at_checkout", currency="INR",
                                          net_minor=1, accrual_count=1, note=PII, recorded_by=PII),
     ("commission_hold_lifted", "account", True)),  # 0113: an administrator's release names its account
    ("agency_margin_cost_inputs", dict(provider="razorpay", currency="INR", component="gateway", cost_bp=1,
                                       evidence=PII, recorded_by=PII), ("margin_cost_recorded", "operator", True)),
    ("payment_accounting_events", dict(id=1, from_state="a", to_state="b", from_mode="hold", to_mode="hold",
                                       operator=PII, reason=PII, ref=PII, db_user=PII, txid=1, from_stripe_mode="hold",
                                       to_stripe_mode="hold"), ("accounting_changed", "operator", True)),
    ("payment_owner_reversal_records", dict(
        donation_id=X, finding_id=X, provider="razorpay", account="primary", mode="test", kind="refund",
        provider_ref="rfnd_A", provider_payment_id="pay_A", provider_status="processed", status="processed",
        amount_paise=1, currency="INR", shown_at=NOW, evidence_sha256="0" * 64, actor_user_id=ACTOR, grant_id=X,
        reason=PII), ("reversal_recorded", "account", True)),
    ("provider_case_reports", dict(  # 9159
        id=CASE, payment_id="pay_A", donation_id=X, dispute_ref="disp_A", phase="chargeback", statement="dispute_won",
        amount_paise=1, currency="INR", deducted_paise=0, provider_at=NOW, money_moved=False, evidence_sha256="0" * 64,
        fingerprint="0" * 64, actor_user_id=ACTOR, grant_id=X, **text_hashes("reason", "evidence_ref")),
     ("dispute_won_reported", "account", True)),
    ("provider_case_answers", dict(
        report_id=CASE, answer="confirmed", evidence_sha256="0" * 64, money_moved=False, actor_user_id=ACTOR, grant_id=X,
        **text_hashes("reason", "own_check")), ("dispute_won_confirmed", "account", True)),
    ("system_alerts", dict(source="payments", severity="info", message=PII, context=(
        f'{{"kind": "{RESOLVED}", "payment_id": "pay_{X}", "refund_id": "{PII}", "actor_user_id": "{ACTOR}"}}')),
     ("capture_resolved", "account", False)),
    ("system_alerts", dict(source="admin", severity="info", message=PII, context=(
        '{"kind": "authority_changed", "actor_user_id": "not-an-id"}')),
     None),
]


@pytest.fixture
def every_table(monkeypatch):
    """`rows(**filters)`: the list over ROWS instead of the real tables."""
    name, port = target()
    monkeypatch.setattr(audit_log, "_EVENTS", audit_log._EVENTS.replace("public.", "audit_fixture."))

    async def run(**filters):
        conninfo = f"host={PG_HOST} port={port} dbname={name} user={FIXTURE_ROLE}"
        async with await psycopg.AsyncConnection.connect(conninfo) as conn:
            async with conn.transaction(force_rollback=True):
                await conn.execute("SET LOCAL ROLE hyperchat_owner")
                await conn.execute("CREATE SCHEMA audit_fixture")
                for table in {t for t, _, _ in ROWS}:
                    await conn.execute(f"CREATE TABLE audit_fixture.{table} "
                                       f"(LIKE public.{table} INCLUDING DEFAULTS INCLUDING CONSTRAINTS)")
                for table in ("onboarding_activations", "agency_affiliations", "agency_invoices",
                              "agency_commission_releases"):  # joined only
                    await conn.execute(f"CREATE TABLE audit_fixture.{table} AS TABLE public.{table} WITH NO DATA")
                await conn.execute("INSERT INTO audit_fixture.onboarding_activations (status_event_id) VALUES (%s)",
                                   (EVENT,))
                await conn.execute("INSERT INTO audit_fixture.agency_commission_releases (lift_id, actor_user_id) "
                                   "VALUES (%s, %s)", (LIFT, ACTOR))
                for table, key in (("agency_affiliations", AFFILIATION), ("agency_invoices", INVOICE)):
                    await conn.execute(f"INSERT INTO audit_fixture.{table} (id, agency_id) VALUES (%s, %s)",
                                       (key, AGENCY))
                for n, (table, cols, _) in enumerate(ROWS):
                    at = {"agency_payee_verifications": "verified_at",
                          "payment_owner_reversal_records": "recorded_at", "provider_case_reports": "recorded_at",
                          "provider_case_answers": "recorded_at"}.get(table, "created_at")
                    cols = {**cols, at: NOW + timedelta(minutes=n)} if table != "kyc_payout_holds" else cols
                    await conn.execute(f"INSERT INTO audit_fixture.{table} ({', '.join(cols)}) "
                                       f"VALUES ({', '.join(['%s'] * len(cols))})", list(cols.values()))

                class Factory:
                    async def __aenter__(self):
                        return conn

                    async def __aexit__(self, *exc):
                        return None

                # the closed tables' function (its own rows: test_account_history_db)
                await conn.execute("""
                    CREATE FUNCTION audit_fixture.admin_closed_history(timestamptz, timestamptz) RETURNS TABLE (
                        created_at timestamptz, action text, actor_user_id uuid, actor_type text, creator_id uuid,
                        proof text)
                    LANGUAGE sql AS $$ SELECT $2 - interval '1 hour', 'passkey_approved', NULL::uuid, 'operator',
                                              NULL::uuid, NULL::text $$""")

                args = {"area": None, "action": None, "actor": None, "subject": None, "limit": 200, "offset": 0}
                return await audit_log.search(Factory, since=NOW - timedelta(days=1), until=NOW + timedelta(days=1),
                                              **{**args, **filters})

    return lambda **filters: asyncio.run(run(**filters))


def test_every_table_shows_its_events_and_never_a_name_a_note_or_a_payment_id(every_table):
    events, total = every_table()
    expected = [e for _, _, e in ROWS if e] + [("passkey_approved", "operator", False)]
    assert total == len(expected)
    assert sorted((e["action"], e["actor_type"], e["has_note"]) for e in events) == sorted(expected)
    assert all(set(e) == FIELDS for e in events)
    assert not re.search(r"Personal|leak@|pay_|Declined|In Review", str(events))
    assert {e["area"] for e in events} == set(audit_log.AREAS)
    assert {t for t, _, _ in ROWS} == set(re.findall(r"FROM audit_fixture\.(\w+) t ", audit_log._EVENTS))
    [change] = every_table(action="account_changed")[0]
    assert (change["from_status"], change["to_status"]) == ("streamer/active", "user/inactive/creator_link_changed")
    assert change["proof"] == "session"
    assert {e["action"]: e["proof"] for e in events if e["proof"]} == {
        "account_changed": "session", "google_account_linked": "operator", "dispute_won_reported": "passkey",
        "dispute_won_confirmed": "passkey"}
    assert every_table(subject=CREATOR, area="accounts")[1] == 1  # the linked creator finds it


def test_an_agency_id_finds_everything_recorded_under_the_agency(every_table):
    events, total = every_table(subject=AGENCY)
    assert total == 14 and {e["subject_type"] for e in events} == {"agency", "affiliation", "invoice"}
    assert every_table(subject=AFFILIATION)[1] == 4
    assert every_table(actor=ACTOR, area="kyc")[1] == 2
    # over every area: another alert kind's malformed actor must not fail the list
    # 18: 0120's refused termination request and 0157's owner record of a lost reversal are one event by ACTOR each
    # 9159: a report on a closed dispute and its answer
    assert every_table(actor=ACTOR)[1] == 20
