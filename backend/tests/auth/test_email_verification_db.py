"""Migration 0051 (owner 2026-11-29), account side, against PostgreSQL: links are stored hashed, work once, expire
after 1 hour and are burned by a newer link and by an email change; the proven-email paths (Google with the same
address, an invite, a password reset) verify the account and record how; an imported account's first password
sign-in sends a link instead of a session, and the next sign-in after the link proceeds. Controlled
@authtest.invalid accounts only."""

from urllib.parse import parse_qs, urlparse

import pytest

from app.auth.google import GoogleIdentity
from app.auth.tokens import sha256_hex
from tests.integration import DOMAIN, db, fixture_db, login, make_user, new_browser, requires_db

VERIFY = "/api/v1/auth/email/verify"
RESEND = "/api/v1/auth/email/resend"


def legacy_user(email: str, **kw) -> str:
    uid = make_user(email, **kw)
    with fixture_db() as conn:  # as the legacy import loads it: a legacy id, never verified
        conn.execute("UPDATE public.users SET legacy_supabase_user_id = gen_random_uuid(), email_verified_at = NULL "
                     "WHERE id = %s", (uid,))
    return uid


def state(uid: str) -> tuple:
    with db() as conn:
        return conn.execute("SELECT email_verified_at IS NOT NULL, email_verified_via FROM public.users WHERE id = %s",
                            (uid,)).fetchone()


def last_token(app) -> str:
    return app.app_state.auth.sender.last_token()


@requires_db
def test_an_imported_accounts_first_sign_in_sends_a_link_and_the_next_one_proceeds(app):
    uid = legacy_user("ev-legacy" + DOMAIN)
    first = login(app, "ev-legacy" + DOMAIN)
    assert first.status_code == 403 and first.json()["code"] == "email_verification_sent"
    assert "set-cookie" not in first.headers  # no session
    mail = app.app_state.auth.sender.sent[-1]
    assert (mail.template, mail.to) == ("verify-email", "ev-legacy" + DOMAIN)
    token = last_token(app)
    with fixture_db() as conn:
        stored, ttl = conn.execute("SELECT token_hash, expires_at - created_at FROM public.user_email_tokens "
                                   "WHERE user_id = %s", (uid,)).fetchone()
    assert stored == sha256_hex(token) and stored != token and 3590 <= ttl.total_seconds() <= 3610
    assert login(app, "ev-legacy" + DOMAIN).status_code == 403  # still unverified: another link, still no session
    newest = last_token(app)
    assert app.post(VERIFY, json={"token": token}).json()["code"] == "email_not_verified"  # burned by the newer one
    assert app.post(VERIFY, json={"token": newest}).status_code == 200
    assert state(uid) == (True, "link")
    assert app.post(VERIFY, json={"token": newest}).status_code == 400  # single use
    assert login(app, "ev-legacy" + DOMAIN).status_code == 200
    assert all(newest not in r and "ev-legacy" + DOMAIN not in r for r in app.app_state.log_capture.records)


@requires_db
def test_an_expired_link_is_refused_and_audited(app):
    uid = legacy_user("ev-expired" + DOMAIN)
    login(app, "ev-expired" + DOMAIN)
    token = last_token(app)
    with fixture_db() as conn:
        conn.execute("UPDATE public.user_email_tokens SET expires_at = now() - interval '1 second' WHERE user_id = %s",
                     (uid,))
    r = app.post(VERIFY, json={"token": token})
    assert (r.status_code, r.json()["code"]) == (400, "email_not_verified") and state(uid) == (False, None)
    assert any("email_verification_expired" in r for r in app.app_state.log_capture.records)


@requires_db
def test_a_wrong_password_never_sends_a_link(app):
    legacy_user("ev-wrong" + DOMAIN)
    before = len(app.app_state.auth.sender.sent)
    r = login(app, "ev-wrong" + DOMAIN, "Not-The-Password-1")
    assert r.status_code == 401 and "code" not in r.json() and len(app.app_state.auth.sender.sent) == before


@requires_db
def test_google_with_the_same_address_verifies_the_imported_account(app):
    uid = legacy_user("ev-google" + DOMAIN)
    browser = new_browser(app)
    app.app_state.auth.google.identity = GoogleIdentity("ev-google-sub", "EV-Google" + DOMAIN, True)
    r = browser.get("/api/v1/auth/google/start", params={"redirect": "/dashboard"}, follow_redirects=False)
    st = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    browser.get("/api/v1/auth/google/callback", params={"code": "c", "state": st}, follow_redirects=False)
    assert state(uid) == (True, "google")
    assert login(app, "ev-google" + DOMAIN).status_code == 200  # the password sign-in proceeds now


@requires_db
def test_a_password_reset_proves_the_address(app):
    uid = legacy_user("ev-reset" + DOMAIN)
    assert app.post("/api/v1/auth/password/forgot", json={"email": "ev-reset" + DOMAIN}).status_code == 202
    r = app.post("/api/v1/auth/password/reset", json={"token": last_token(app), "new_password": "New-Password-42"})
    assert r.status_code == 200 and state(uid) == (True, "password_reset")
    assert login(app, "ev-reset" + DOMAIN, "New-Password-42").status_code == 200


def test_the_invite_insert_records_how_the_address_was_proven():
    from app.auth.repository import _ACCEPT_INSERT, _ACCEPT_UPSERT
    assert "'invite'" in _ACCEPT_INSERT and "email_verified_via" in _ACCEPT_INSERT
    assert "THEN 'invite'" in _ACCEPT_UPSERT  # an earlier proof (and how) is kept


@requires_db
def test_resend_answers_the_same_and_sends_only_to_an_unverified_account(app):
    legacy_user("ev-resend" + DOMAIN)
    sent = app.app_state.auth.sender.sent
    before = len(sent)
    a = app.post(RESEND, json={"email": "ev-resend" + DOMAIN})
    b = app.post(RESEND, json={"email": "ev-nobody" + DOMAIN})
    assert a.status_code == b.status_code == 202 and a.json() == b.json()
    assert [m.to for m in sent[before:]] == ["ev-resend" + DOMAIN]


def test_an_admin_email_correction_unverifies_and_burns_open_links():
    """AdminRepository.change_email: a link sent to the old address must never verify the new one."""
    import inspect

    from app.admin.repository import AdminRepository
    src = inspect.getsource(AdminRepository)
    assert "email_verified_at = NULL, email_verified_via = NULL" in src and "await burn_email_tokens(cur, user_id)" in src


@requires_db
def test_the_runtime_role_cannot_mint_a_link_but_can_burn_one(app):
    uid = legacy_user("ev-guard" + DOMAIN)
    import psycopg
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db() as conn:
        conn.execute("INSERT INTO public.user_email_tokens (user_id, token_hash, expires_at) "
                     "VALUES (%s, %s, now() + interval '1 hour')", (uid, "a" * 64))
    login(app, "ev-guard" + DOMAIN)
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db() as conn:
        conn.execute("UPDATE public.user_email_tokens SET expires_at = now() + interval '1 year' WHERE user_id = %s",
                     (uid,))
    with db() as conn:
        assert conn.execute("UPDATE public.user_email_tokens SET used_at = now() WHERE user_id = %s "
                            "AND used_at IS NULL", (uid,)).rowcount == 1


@requires_db
def test_a_verified_via_needs_a_verified_time():
    import psycopg
    uid = make_user("ev-check" + DOMAIN)
    with pytest.raises(psycopg.errors.CheckViolation), fixture_db() as conn:
        conn.execute("UPDATE public.users SET email_verified_at = NULL, email_verified_via = 'link' WHERE id = %s",
                     (uid,))
