"""Migration 0051 (owner 2026-11-29), account side, against PostgreSQL: links are stored hashed, work once, expire
after 1 hour and are burned by a newer link and by an email change; the proven-email paths (Google with the same
address, an invite, a password reset) verify the account and record how; an imported account's first password
sign-in sends a link instead of a session, and the next sign-in after the link proceeds. Controlled
@authtest.invalid accounts only."""

from urllib.parse import parse_qs, urlparse

import pytest

from app.auth.google import GoogleIdentity
from app.auth.tokens import sha256_hex
from tests.integration import DOMAIN, acting_admin, db, fixture_db, login, make_user, new_browser, requires_db

VERIFY = "/api/v1/auth/email/verify"
RESEND = "/api/v1/auth/email/resend"


def legacy_user(email: str, **kw) -> str:
    uid = make_user(email, **kw)
    with fixture_db() as conn:  # as the legacy import loads it: a legacy id, never verified
        conn.execute("UPDATE public.users SET legacy_supabase_user_id = gen_random_uuid(), email_verified_at = NULL "
                     "WHERE id = %s", (uid,))
    return uid


def state(uid: str) -> tuple:
    with fixture_db() as conn:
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
def test_the_runtime_role_can_neither_mint_nor_change_nor_burn_a_link(app):
    uid = legacy_user("ev-guard" + DOMAIN)
    import psycopg
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db() as conn:
        conn.execute("INSERT INTO public.user_email_tokens (user_id, token_hash, expires_at) "
                     "VALUES (%s, %s, now() + interval '1 hour')", (uid, "a" * 64))
    login(app, "ev-guard" + DOMAIN)
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db() as conn:
        conn.execute("UPDATE public.user_email_tokens SET expires_at = now() + interval '1 year' WHERE user_id = %s",
                     (uid,))
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db() as conn:  # 0118: hyperchat_auth burns them
        conn.execute("UPDATE public.user_email_tokens SET used_at = now() WHERE user_id = %s", (uid,))


@requires_db
def test_a_verified_via_needs_a_verified_time():
    import psycopg
    uid = make_user("ev-check" + DOMAIN)
    with pytest.raises(psycopg.errors.CheckViolation), fixture_db() as conn:
        conn.execute("UPDATE public.users SET email_verified_at = NULL, email_verified_via = 'link' WHERE id = %s",
                     (uid,))


# ── security audit run-6 NV6-2: an admin email correction (D11) between the unlocked read and the locked write ──────
# Each test reads the account as the request would, commits a D11 correction, then lets the request continue with
# its stale row. No link may reach the old address and no session may be issued.

def _d11(uid: str, new_email: str) -> None:
    import asyncio

    from app.admin.repository import AdminRepository
    from app.cli import connection_factory
    from app.core.config import Settings
    repo = AdminRepository(connection_factory(Settings()), auth_factory=connection_factory(Settings(), "auth"))
    assert asyncio.run(repo.change_email(acting_admin(), uid, new_email))[0] == "ok"


def _stale(app, email: str):
    import asyncio
    return asyncio.run(app.app_state.auth.repo.user_by_email(email))


def _open_links(uid: str, table: str) -> int:
    with fixture_db() as conn:
        return conn.execute(f"SELECT count(*) FROM public.{table} WHERE user_id = %s AND used_at IS NULL",
                            (uid,)).fetchone()[0]


@requires_db
def test_v1_no_verification_link_goes_to_the_old_address_after_a_correction(app):
    import asyncio
    old, new = "ev-v1-old" + DOMAIN, "ev-v1-new" + DOMAIN
    uid = legacy_user(old)
    stale = _stale(app, old)  # the sign-in / resend read
    _d11(uid, new)
    sent = app.app_state.auth.sender.sent
    before = len(sent)
    assert asyncio.run(app.app_state.auth._send_verification(stale, "203.0.113.9")) is False
    assert [m.to for m in sent[before:]] == [] and _open_links(uid, "user_email_tokens") == 0
    assert state(uid) == (False, None)


@requires_db
def test_v2_a_sign_in_read_before_a_correction_gets_no_session(app, monkeypatch):
    old, new = "ev-v2-old" + DOMAIN, "ev-v2-new" + DOMAIN
    uid = legacy_user(old)
    with fixture_db() as conn:  # verified when the sign-in reads it
        conn.execute("UPDATE public.users SET email_verified_at = now(), email_verified_via = 'link' WHERE id = %s",
                     (uid,))
    stale = _stale(app, old)
    _d11(uid, new)  # clears the proof and revokes every session
    auth = app.app_state.auth

    async def stale_read(email):
        return stale
    monkeypatch.setattr(auth.repo, "user_by_email", stale_read)
    sent, before = auth.sender.sent, len(auth.sender.sent)
    r = login(app, old)
    assert (r.status_code, r.json()["code"]) == (403, "email_verification_sent") and "set-cookie" not in r.headers
    assert [m.to for m in sent[before:]] == []  # the gate's link is refused too: the address changed
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.sessions WHERE user_id = %s AND revoked_at IS NULL",
                            (uid,)).fetchone()[0] == 0


@requires_db
def test_v3_no_reset_link_goes_to_the_old_address_after_a_correction(app, monkeypatch):
    import asyncio
    old, new = "ev-v3-old" + DOMAIN, "ev-v3-new" + DOMAIN
    uid = legacy_user(old)
    stale = _stale(app, old)
    _d11(uid, new)
    auth = app.app_state.auth

    async def stale_read(email):
        return stale
    monkeypatch.setattr(auth.repo, "user_by_email", stale_read)
    sent, before = auth.sender.sent, len(auth.sender.sent)
    asyncio.run(auth.send_reset_link(old, "203.0.113.9"))
    assert [m.to for m in sent[before:]] == [] and _open_links(uid, "password_reset_tokens") == 0
    assert state(uid) == (False, None)
    assert asyncio.run(auth.repo.create_reset_token(uid, new, "f" * 64, 30)) is True  # the current address still works


@requires_db
def test_an_imported_google_identity_with_another_address_proves_nothing_and_gets_a_link_not_a_session(app):
    """Run-7 NV7-1: the 0051 gate on the Google path, under the lock. An imported, unproven account found by an
    imported identity whose Google address differs is not proven by that sign-in: no session, a link to its own
    address. The same address would prove it (test_google_with_the_same_address_verifies_the_imported_account)."""
    from app.auth.service import AuthError
    email = "ev-g-imported" + DOMAIN
    uid = legacy_user(email)
    with fixture_db() as conn:  # identities imported from Supabase Auth at cutover
        conn.execute("INSERT INTO public.user_identities (user_id, provider, provider_subject, email) "
                     "VALUES (%s, 'google', 'ev-g-imported-sub', %s)", (uid, "elsewhere" + DOMAIN))
    auth = app.app_state.auth
    auth.google.identity = GoogleIdentity("ev-g-imported-sub", "elsewhere" + DOMAIN, True)
    sent, before = auth.sender.sent, len(auth.sender.sent)
    with pytest.raises(AuthError) as refused:
        app.portal.call(auth.google_login, "code", "verifier", "nonce", "203.0.113.9", None)
    assert refused.value.reason == "email_verification_sent"
    assert [m.to for m in sent[before:]] == [email] and state(uid) == (False, None)
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.sessions WHERE user_id = %s", (uid,)).fetchone()[0] == 0
        assert conn.execute("SELECT last_login_at FROM public.user_identities WHERE user_id = %s",
                            (uid,)).fetchone()[0] is None  # nothing written by the refused sign-in
