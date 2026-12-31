"""The admin account history (migration 0114, Q-75) against the real database: one record per account change, in the
change's own transaction, naming the administrator the database can vouch for; nobody rewrites it; and the closed tables
show only that something happened. The list itself: test_admin_audit_log."""

import asyncio
import importlib.util
import os
import tempfile
import uuid
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

from app.admin.repository import AdminRepository
from app.cli import connection_factory
from app.core.config import Settings
from app.partners.repository import PartnerRepository
from tests.integration import (
    DOMAIN,
    acting_admin,
    db,
    fixture_db,
    login,
    make_streamer,
    make_user,
    new_browser,
    requires_db,
    signed_in,
)
from tests.stepup.test_mfa_api import _verifier, ceremony, enroll, key_grant
from tests.stepup.test_sec_a_f_db import GRANT

pytestmark = requires_db
ADMIN = "/api/v1/admin"
MIGRATIONS = Path(__file__).resolve().parents[3] / "database" / "migrations"
COLUMNS = ("action", "actor_user_id::text", "proof", "subject_type", "subject_id::text", "related_id::text",
           "changed_fields", "old_role", "new_role", "old_active", "new_active", "sessions_ended")


def _load(path: Path):
    spec = importlib.util.spec_from_file_location(f"_test_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ROLES = _load(MIGRATIONS / "runtime_roles.py")
MIGRATION = _load(MIGRATIONS / "versions" / "0114_admin_account_history.py")
NEWEST = _load(MIGRATIONS / "versions" / "0156_settlement_sync_controls.py")  # admin_closed_history's text


def records(*subjects: str, columns=COLUMNS) -> list[tuple]:
    with db("hyperchat_readonly") as conn:
        return conn.execute(f"SELECT {', '.join(columns)} FROM public.admin_account_events WHERE subject_id = "
                            "ANY(%s::uuid[]) ORDER BY created_at, action DESC", (list(subjects),)).fetchall()


def _user_id(email: str) -> str:
    with fixture_db() as conn:
        return conn.execute("SELECT id::text FROM public.users WHERE email = %s", (email,)).fetchone()[0]


def repositories() -> tuple[AdminRepository, PartnerRepository]:
    app_db = connection_factory(Settings())
    return AdminRepository(app_db, auth_factory=connection_factory(Settings(), "auth")), PartnerRepository(app_db)


# ── One record per change, none for a refused or unchanged request ──────────────────────────────────────────────

def test_every_account_change_writes_one_record_and_a_refused_or_unchanged_one_none(app):
    headers = signed_in(app, "hist-boss" + DOMAIN, role="admin")
    boss = _user_id("hist-boss" + DOMAIN)
    app.app_state.admin.payment_accounts = frozenset({"primary"})

    def call(method: str, path: str, body: dict | None, expected: int = 200):
        r = app.request(method, f"{ADMIN}{path}", json=body, headers=headers)
        assert r.status_code == expected, (path, r.text)
        return r.json()

    user = make_user("hist-user" + DOMAIN)
    other = make_user("hist-other" + DOMAIN)
    assert login(new_browser(app), "hist-user" + DOMAIN).status_code == 200
    call("POST", f"/users/{user}/sessions/revoke", None)
    call("POST", f"/users/{user}/sessions/revoke", None)  # none left: no record
    assert records(user) == [("sessions_ended", boss, "session", "account", user, None, None, None, None, None, None, 1)]

    creator = call("POST", "/creators", {"slug": "authtest-hist", "name": "H", "razorpay_account": "primary"},
                   201)["creator"]["id"]
    call("POST", "/creators", {"slug": "authtest-hist", "name": "H", "razorpay_account": "primary"}, 409)
    call("POST", f"/creators/{creator}/owner", {"user_id": user})
    call("POST", f"/creators/{creator}/owner", {"user_id": other}, 409)
    call("POST", f"/creators/{creator}/owner/transfer", {"user_id": other, "expected_owner_id": boss}, 409)
    call("POST", f"/creators/{creator}/owner/transfer", {"user_id": other, "expected_owner_id": user})
    for enabled in (True, True):  # the second changes nothing
        call("PUT", f"/creators/{creator}/soundboard", {"enabled": enabled})
    nothing = (None,) * 5
    assert records(creator) == [
        ("creator_created", boss, "session", "creator", creator, None, *nothing, None),
        ("creator_owner_assigned", boss, "session", "creator", creator, user, *nothing, None),
        ("creator_owner_transferred", boss, "session", "creator", creator, other, *nothing, None),
        ("creator_owner_removed", boss, "session", "creator", creator, user, *nothing, 0),
        ("soundboard_access_changed", boss, "session", "creator", creator, None, *nothing, None)]

    call("PATCH", f"/users/{other}", {"role": "user", "streamer_id": creator})
    call("PATCH", f"/users/{other}", {"role": "user"})  # unchanged
    call("PATCH", f"/users/{other}", {"is_active": False, "streamer_id": None})
    call("PUT", f"/users/{other}/email", {"email": "hist-new" + DOMAIN})
    call("PUT", f"/users/{other}/email", {"email": "hist-new" + DOMAIN})  # unchanged
    call("PUT", f"/users/{other}/email", {"email": "hist-user" + DOMAIN}, 409)
    assert records(other) == [
        ("account_changed", boss, "session", "account", other, creator, ["role", "streamer_id"], "streamer", "user",
         None, None, 0),
        ("account_changed", boss, "session", "account", other, creator, ["is_active", "streamer_id"], None, None,
         True, False, 0),
        ("account_email_changed", boss, "session", "account", other, None, *nothing, 0)]

    r = app.post("/api/v1/auth/invites", json={"email": "hist-invitee" + DOMAIN}, headers=headers)
    assert r.status_code == 201, r.text
    with fixture_db() as conn:
        invite = conn.execute("SELECT id::text FROM public.user_invites WHERE email = %s",
                              ("hist-invitee" + DOMAIN,)).fetchone()[0]
    call("POST", f"/invites/{invite}/revoke", None)
    call("POST", f"/invites/{invite}/revoke", None, 409)
    assert records(invite) == [("invitation_withdrawn", boss, "session", "invitation", invite, None, *nothing, None)]

    key = call("POST", "/partner-keys", {"partner_slug": "authtest-hist"}, 201)["key"]["id"]
    for _ in range(2):  # the second finds it withdrawn
        call("POST", f"/partner-keys/{key}/revoke", None)
    assert [r[:5] for r in records(key)] == [("partner_key_created", boss, "session", "partner_key", key),
                                             ("partner_key_withdrawn", boss, "session", "partner_key", key)]

    listed = app.get(f"{ADMIN}/audit", params={"area": "accounts", "subject_id": other}, headers=headers).json()
    assert {(e["action"], e["actor_id"], e["from_status"], e["to_status"]) for e in listed["events"]} >= {
        ("account_changed", boss, "active", "inactive/creator_link_changed"),
        ("creator_owner_transferred", boss, None, None)}  # the second id is found too
    with fixture_db() as conn:
        started = conn.execute("SELECT created_at FROM public.admin_account_events WHERE action = 'recording_started'")
        assert listed["accounts_since"][:19] == started.fetchone()[0].astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")
        conn.execute("DELETE FROM public.users WHERE id = %s", (boss,))
    assert {r[1] for r in records(user, other, creator, invite, key)} == {boss}  # the id outlives the account


def test_an_administrators_google_account_is_recorded_when_linked_and_when_removed(app):
    """Linked only by the operator's command, removed only with an email change. Never an address or a Google id."""
    headers = signed_in(app, "hist-gboss" + DOMAIN, role="admin")
    boss, target = _user_id("hist-gboss" + DOMAIN), make_user("hist-gadmin" + DOMAIN, role="admin")
    ordinary = make_user("hist-guser" + DOMAIN, role="user")
    with fixture_db() as conn:
        assert conn.execute("SELECT public.admin_link_google_identity(%s, 'authtest-hist-sub', 'g@x.invalid', 'op', 'call', "
                            "'{\"method\": \"google_device_flow\"}')", ("hist-gadmin" + DOMAIN,)).fetchone()[0] == "ok"
        conn.execute("INSERT INTO public.user_identities (user_id, provider, provider_subject, email) VALUES "
                     "(%s, 'google', 'authtest-hist-sub2', 'h@x.invalid')", (ordinary,))
    for user, new in ((target, "hist-gadmin2"), (ordinary, "hist-guser2"), (target, "hist-gadmin3")):
        r = app.request("PUT", f"{ADMIN}/users/{user}/email", json={"email": new + DOMAIN}, headers=headers)
        assert r.status_code == 200, r.text
    who = ("action", "actor_user_id::text", "proof")
    assert sorted(records(target, columns=who), key=str) == [
        ("account_email_changed", boss, "session"), ("account_email_changed", boss, "session"),  # the 2nd removed none
        ("google_account_linked", None, "operator"), ("google_account_unlinked", boss, "session")]
    assert records(ordinary, columns=who) == [("account_email_changed", boss, "session")]  # not an administrator
    listed = app.get(f"{ADMIN}/audit", params={"area": "accounts", "subject_id": target}, headers=headers)
    assert {(e["action"], e["actor_type"], e["actor_id"]) for e in listed.json()["events"]} == {
        ("google_account_linked", "operator", None), ("google_account_unlinked", "account", boss),
        ("account_email_changed", "account", boss)}
    assert "authtest-hist-sub" not in listed.text and "invalid" not in listed.text


def test_who_sent_an_invitation_is_listed_also_after_that_account_is_deleted(app):
    headers = signed_in(app, "hist-viewer" + DOMAIN, role="admin")
    inviter, lost = make_user("hist-inviter" + DOMAIN, role="admin"), str(uuid.uuid4())
    with fixture_db() as conn:
        sent = conn.execute("INSERT INTO public.user_invites (email, role, token_hash, invited_by, expires_at) VALUES "
                            "(%s, 'admin', %s, %s, now() + interval '1 day') RETURNING id::text",
                            ("hist-invited" + DOMAIN, uuid.uuid4().hex * 2, inviter)).fetchone()[0]
        conn.execute("INSERT INTO public.user_invites (id, email, role, token_hash, expires_at) VALUES "
                     "(%s, %s, 'streamer', %s, now() + interval '1 day')",
                     (lost, "hist-lost" + DOMAIN, uuid.uuid4().hex * 2))  # emptied before 0114
        conn.execute("DELETE FROM public.users WHERE id = %s", (inviter,))

    def event(subject: str) -> dict:
        r = app.get(f"{ADMIN}/audit", params={"action": "invitation_sent", "subject_id": subject}, headers=headers)
        assert "invalid" not in r.text  # never the address
        [found] = r.json()["events"]
        return found
    assert [event(sent)[k] for k in ("actor_type", "actor_id", "to_status")] == ["account", inviter, "admin"]
    assert [event(lost)[k] for k in ("actor_type", "actor_id")] == ["unknown", None]  # never a made-up name


# ── The change and its record are one ───────────────────────────────────────────────────────────────────────────

def _nobody(kind: str) -> SimpleNamespace:
    """A caller the database cannot vouch for."""
    by = acting_admin()
    with fixture_db() as conn:
        if kind == "ended session":
            conn.execute("UPDATE public.sessions SET revoked_at = now() - interval '1 second' WHERE id = %s",
                         (by.session.id,))
        elif kind == "expired session":
            conn.execute("UPDATE public.sessions SET idle_expires_at = now() - interval '1 second' WHERE id = %s",
                         (by.session.id,))
        elif kind == "another administrator's session":
            by.session = acting_admin().session
        else:
            conn.execute("UPDATE public.users SET role = 'user' WHERE id = %s" if kind == "not an administrator"
                         else "UPDATE public.users SET is_active = false WHERE id = %s", (by.user.id,))
    return by


@pytest.mark.parametrize("kind", ["ended session", "expired session", "another administrator's session",
                                  "not an administrator", "inactive"])
def test_a_caller_the_database_cannot_vouch_for_changes_nothing(env, kind):
    by = _nobody(kind)
    repo, partners = repositories()
    owner, user = make_user("hist-keep" + DOMAIN), make_user("hist-target" + DOMAIN)
    creator, free = make_streamer("authtest-hist-keep", user_id=owner), make_streamer("authtest-hist-free")
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, "
                     "absolute_expires_at) VALUES (%s, %s, %s, now() + interval '1 hour', now() + interval '1 hour')",
                     (user, uuid.uuid4().hex * 2, uuid.uuid4().hex * 2))
        invite = conn.execute("INSERT INTO public.user_invites (email, role, token_hash, expires_at) VALUES "
                              "(%s, 'streamer', %s, now() + interval '1 day') RETURNING id::text",
                              ("hist-inv" + DOMAIN, uuid.uuid4().hex * 2)).fetchone()[0]
        key = conn.execute("INSERT INTO public.partner_api_keys (partner_slug, key_hash, key_prefix) VALUES "
                           "('authtest-histk', %s, 'hc_authtest') RETURNING id::text", (uuid.uuid4().hex * 2,)).fetchone()[0]

    def state() -> tuple:
        with fixture_db() as conn:
            return (conn.execute("SELECT count(*) FROM public.streamers").fetchone(),
                    conn.execute("SELECT count(*) FROM public.admin_account_events").fetchone(),
                    conn.execute("SELECT id, user_id, soundboard_enabled FROM public.streamers WHERE id = ANY(%s::uuid[]) "
                                 "ORDER BY id", ([creator, free],)).fetchall(),
                    conn.execute("SELECT email, role, is_active, streamer_id FROM public.users WHERE id = %s",
                                 (user,)).fetchone(),
                    conn.execute("SELECT count(*) FROM public.sessions WHERE user_id = %s AND revoked_at IS NULL",
                                 (user,)).fetchone(),
                    conn.execute("SELECT revoked_at FROM public.user_invites WHERE id = %s", (invite,)).fetchone(),
                    conn.execute("SELECT count(*), bool_or(revoked) FROM public.partner_api_keys WHERE partner_slug = "
                                 "'authtest-histk'").fetchone())
    before = state()
    for change in (lambda: repo.update_user(by, user, {"is_active": False}),
                   lambda: repo.change_email(by, user, "hist-moved" + DOMAIN),
                   lambda: repo.revoke_sessions(by, user), lambda: repo.revoke_invite(by, invite),
                   lambda: repo.create_creator(by, {"streamer_slug": "authtest-hist-x", "streamer_name": "X",
                                                    "razorpay_account": "primary", "custom_page_path": "/x"}, ()),
                   lambda: repo.assign_owner(by, free, user), lambda: repo.transfer_owner(by, creator, user, owner),
                   lambda: repo.set_soundboard_eligibility(by, free, True),
                   lambda: partners.create_key(by, "authtest-histk", uuid.uuid4().hex * 2, "hc_authtest"),
                   lambda: partners.revoke_key(by, key)):
        # 0135: ending a KYC grace refuses first when the account is no signed-in administrator
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="live session of an active administrator"
                           "|KYC restriction names an administrator who is signed in"):
            asyncio.run(change())
        assert state() == before


def test_an_administrator_ending_their_own_sessions_is_recorded(env):
    by = acting_admin()
    assert asyncio.run(repositories()[0].revoke_sessions(by, by.user.id)) == 1
    assert records(by.user.id, columns=("action", "actor_user_id::text")) == [("sessions_ended", by.user.id)]


# ── With a passkey the database names the administrator ─────────────────────────────────────────────────────────

@pytest.fixture
def with_passkeys(env, monkeypatch, request):
    path = os.path.join(tempfile.mkdtemp(prefix="stepup-"), "stepup.sock")
    server, thread = _verifier(path)
    monkeypatch.setenv("HYPERCHAT_STEPUP_SOCKET", path)
    yield request.getfixturevalue("app")  # after the socket is set: the app reads it at start
    server.should_exit = True
    thread.join(10)


def test_with_a_grant_its_administrator_is_named_whoever_the_api_names(with_passkeys):
    app = with_passkeys
    b = new_browser(app)
    headers = signed_in(b, "hist-key" + DOMAIN, role="admin")
    auth, boss = enroll(app, b, headers, "hist-key" + DOMAIN), _user_id("hist-key" + DOMAIN)
    grant = key_grant(b, headers, auth, "authtest-histg")
    r = b.post(f"{ADMIN}/partner-keys", json={"partner_slug": "authtest-histg"}, headers={**headers, GRANT: grant})
    assert r.status_code == 201, r.text
    assert records(r.json()["key"]["id"], columns=("actor_user_id::text", "proof", "grant_id::text")) == [
        (boss, "passkey", grant)]

    other, creator = acting_admin(), make_streamer("authtest-hist-g")  # a taken-over API names someone else
    grant = ceremony(b, headers, auth, "creator.soundboard", f"creator:{creator}", {"enabled": True})["grant_id"]
    with fixture_db() as conn:
        bound = conn.execute("SELECT id, user_id, session_id, action, target, params_hash FROM public.stepup_grants "
                             "WHERE id = %s", (grant,)).fetchone()
    write = "SELECT public.admin_account_record(%s, %s, %s, %s, NULL, NULL, NULL, NULL, NULL, NULL, NULL)"
    with db() as conn:
        for action, subject in (("creator_created", creator), ("soundboard_access_changed", str(uuid.uuid4())),
                                ("partner_key_withdrawn", creator)):  # the grant is for something else
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match="for another action"), conn.transaction():
                assert conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)", bound).fetchone()[0] == "ok"
                conn.execute(write, (action, other.user.id, other.session.id, subject))
        with conn.transaction():
            assert conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)", bound).fetchone()[0] == "ok"
            conn.execute(write, ("soundboard_access_changed", other.user.id, other.session.id, creator))
    assert records(creator, columns=("actor_user_id::text", "proof", "grant_id::text")) == [(boss, "passkey", grant)]


# ── Rights, as each role itself ─────────────────────────────────────────────────────────────────────────────────

CLOSED = tuple(source[0] for source in NEWEST.CLOSED_SOURCES)


def test_no_runtime_role_writes_the_record_and_the_closed_tables_stay_closed(env):
    with fixture_db() as conn:
        rights = {(role, right): conn.execute(
            "SELECT has_table_privilege(%(r)s, 'public.admin_account_events', %(p)s) OR (%(p)s IN ('SELECT', 'INSERT', "
            "'UPDATE') AND has_any_column_privilege(%(r)s, 'public.admin_account_events', %(p)s))",
            {"r": role, "p": right}).fetchone()[0]
            for role in ROLES.ALL_RUNTIME for right in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "TRIGGER")}
        assert {k for k, has in rights.items() if has} == {("hyperchat_app", "SELECT"), ("hyperchat_readonly", "SELECT")}
        for function, allowed in ((MIGRATION.RECORD, {"hyperchat_app", "hyperchat_auth"}),
                                  (MIGRATION.CLOSED, {"hyperchat_app"})):
            assert {r for r in ROLES.ALL_RUNTIME if conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                                                                 (r, function)).fetchone()[0]} == allowed
        for table in CLOSED:
            readable = conn.execute("SELECT has_any_column_privilege('hyperchat_app', %s, 'SELECT')",
                                    (f"public.{table}",)).fetchone()[0]
            assert readable is False, table
    for role in set(ROLES.ALL_RUNTIME) - ROLES.NOLOGIN:
        with db(role) as conn:
            conn.execute("SET default_transaction_read_only = off")  # the missing right refuses, not readonly's default
            for statement in ("INSERT INTO public.admin_account_events (action) VALUES ('recording_started')",
                              "UPDATE public.admin_account_events SET actor_user_id = NULL",
                              "DELETE FROM public.admin_account_events", "TRUNCATE public.admin_account_events"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(statement)
    with db() as conn:
        for table in CLOSED:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(f"SELECT 1 FROM public.{table}")


# ── The closed tables: that it happened, never what ─────────────────────────────────────────────────────────────

ACTOR, CREATOR, X = (str(uuid.uuid4()) for _ in range(3))
MARK = "marked-secret-value-in-every-text-column"
NOW = "2026-12-10T12:00:00+00:00"
# (table, columns, the expected (action, actor, type, creator); None: the row must not appear)
PLANTED = [
    ("payment_refund_confirmations", dict(alert_id=X, provider="razorpay", payment_id="pay_MARKED",
                                          refund_reference="rfnd_MARKED", reason=MARK, actor_user_id=ACTOR, created_at=NOW),
     ("refund_confirmed", ACTOR, "account", None)),
    ("ledger_settlement_batches", dict(id=1, provider="razorpay", label=MARK, sha256="a" * 64, size_bytes=1,
                                       format_version="razorpay-v1", amount_unit="minor", row_count=1, imported_by=ACTOR,
                                       grant_id=X, imported_at=NOW), ("settlement_imported", ACTOR, "account", None)),
    ("ledger_settlement_receipts", dict(id=1, provider="razorpay", stage="bank_credit", settlement_ref="MARKED", currency="INR",
                                        amount_minor=987654, received_on="2026-12-01", source="owner_passkey", note=MARK,
                                        reference="MARKED", actor_user_id=ACTOR, grant_id=X,
                                        entered_by=MARK, entered_at=NOW),
     ("settlement_receipt_recorded", None, "operator", None)),
    ("ledger_settlement_sync_requests", dict(id=1, provider="razorpay", requested_by=ACTOR, grant_id=X, requested_at=NOW),
     ("settlement_sync_requested", ACTOR, "account", None)),
    *(("ledger_settlement_sync_switches", dict(id=n, provider=provider, enabled=on, reason=MARK, changed_by=ACTOR,
                                               grant_id=X, changed_at=NOW), (f"settlement_sync_switch_{provider}_{state}", ACTOR,
                                                                 "account", None))
      for n, provider, on, state in ((1, "razorpay", True, "on"), (2, "stripe", False, "off"))),
    ("ledger_payout_rules", dict(id=1, provider="razorpay", payable=False, requires_funds_control=True, holdback_days=1,
                                 reserve_bp=1, reserve_days=1, effective_from=NOW, reason=MARK, recorded_by=MARK,
                                 recorded_at=NOW), ("payout_rule_recorded", None, "operator", None)),
    ("ledger_creator_rates", dict(id=1, streamer_id=CREATOR, fee_bp=987, tds_bp=1, effective_from=NOW, previous_fee_bp=1,
                                  previous_tds_bp=1, actor_user_id=ACTOR, actor_email=MARK, reason=MARK, recorded_at=NOW),
     ("creator_fee_changed", ACTOR, "account", CREATOR)),
    ("ledger_creator_reserve_events", dict(id=1, entry_no=1, streamer_id=CREATOR, kind="rate", step="imposed", rate_bp=987,
                                           reason=MARK, creator_text=MARK, release_condition=MARK, review_on="2026-12-31",
                                           evidence_ref=MARK, evidence_sha256="a" * 64, actor_user_id=ACTOR, grant_id=X,
                                           recorded_at=NOW), ("creator_reserve_recorded", ACTOR, "account", CREATOR)),
    ("ledger_adjustments", dict(id=1, streamer_id=CREATOR, kind="adjustment", amount_inr_paise=987, reason=MARK,
                                evidence_ref=MARK, evidence_sha256="a" * 64, actor_user_id=ACTOR, actor_email=MARK,
                                grant_id=X, entry_no=1, recorded_at=NOW),
     ("creator_adjustment_recorded", ACTOR, "account", CREATOR)),
    ("ledger_payout_restore_confirmations", dict(id=1, database_identity=MARK, fingerprint_sha256="a" * 64, reserve_steps=987,
                                                 adjustments=987, exports=987, exported_voids=987, reason=MARK, evidence_ref=MARK,
                                                 evidence_sha256="a" * 64,
                                                 actor_user_id=ACTOR, grant_id=X, confirmed_at=NOW),
     ("payout_restore_confirmed", ACTOR, "account", None)),
    ("payment_recovery_events", dict(id=1, order_id="MARKED", operator=MARK, reason=MARK, enhanced_review=False,
                                     result="refused", refusal="marked", created_at=NOW),
     ("payment_recovery_run", None, "operator", None)),
    ("payment_security_events", dict(id=1, kind="secret_promoted", account=MARK, operator=MARK, created_at=NOW),
     ("payment_security_changed", None, "operator", None)),
    ("payment_evidence_mismatch_resolutions", dict(webhook_event_id=X, reason=MARK, resolved_by=MARK, resolved_at=NOW),
     ("payment_evidence_resolved", None, "operator", None)),
    ("stripe_reconciler_resolutions", dict(finding_id=X, reason=MARK, resolved_by=MARK, resolved_at=NOW),
     ("stripe_finding_resolved", None, "operator", None)),
    ("kyc_identity_match_resolutions", dict(case_id=X, decision="same_person", reason=MARK, reviewer_user_id=ACTOR,
                                            grant_id=X, created_at=NOW),
     ("identity_match_decided", ACTOR, "account", None)),
    ("onboarding_settings_events", dict(auto_activation=True, changed_by=MARK, approval_reference=MARK, created_at=NOW),
     ("auto_activation_on", None, "operator", None)),
    *(("stepup_events", dict(id=n, at=NOW, event=event, user_id=X, operator=MARK), shown and (shown, None, "operator", None))
      for n, (event, shown) in enumerate((("credential_approved", "passkey_approved"),
                                          ("credential_revoked", "passkey_withdrawn"),
                                          ("admin_recovered", "administrator_recovered"),
                                          ("enforcement_changed", "passkey_enforcement_changed"),
                                          ("assertion_failed", None), ("grant_issued", None)))),
]


def test_the_closed_tables_show_a_time_a_code_and_who_and_nothing_else(env):
    """The migration's own query over copies of the real tables (their columns and CHECKs), every text column marked."""
    assert {t for t, _, _ in PLANTED} == set(CLOSED)
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        conn.execute("CREATE SCHEMA closed_fixture")
        for table in CLOSED:
            conn.execute(f"CREATE TABLE closed_fixture.{table} "
                         f"(LIKE public.{table} INCLUDING DEFAULTS INCLUDING CONSTRAINTS)")
        for table, cols, _ in PLANTED:
            conn.execute(f"INSERT INTO closed_fixture.{table} ({', '.join(cols)}) VALUES "
                         f"({', '.join(['%s'] * len(cols))})", list(cols.values()))
        conn.execute(NEWEST.CLOSED_SQL.replace("public.", "closed_fixture."))
        ask = "SELECT * FROM closed_fixture.admin_closed_history(%s, %s)"
        cur = conn.execute(ask, (NOW, "2026-12-11"))
        assert [c.name for c in cur.description] == ["created_at", "action", "actor_user_id", "actor_type", "creator_id",
                                                       "proof"]
        rows = cur.fetchall()
        assert conn.execute(ask, ("2026-12-01", NOW)).fetchall() == []  # the end is not included
    got = sorted((a, u and str(u), t, c and str(c)) for _, a, u, t, c, _ in rows)
    assert got == sorted((e for _, _, e in PLANTED if e), key=lambda e: e[0])
    assert {(r[1].startswith("settlement_sync_switch_"), r[5]) for r in rows} == {(True, "passkey"), (False, None)}
    assert "marked" not in str(rows).lower() and "987" not in str(got).replace(ACTOR, "").replace(CREATOR, "")


def test_the_installed_function_runs_as_the_api_role(env):
    with db() as conn:
        rows = conn.execute("SELECT action, actor_type FROM public.admin_closed_history('2020-01-01', 'infinity')").fetchall()
    assert ("payout_rule_recorded", "operator") in rows  # 0075's seed
