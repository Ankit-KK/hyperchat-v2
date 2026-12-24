"""Partner Program G02 (migration 0063): agency owner invitations, accounts and portal sessions, and
their isolation from creators, admins, donors and the ClipWave partner API. Real app, scratch database, synthetic
rows only."""

import logging

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from tests.agency.test_agency_applications_db import TERMS_SHA, TERMS_VERSION, apply
from tests.integration import (
    FRONT,
    DOMAIN,
    ORIGIN,
    PASSWORD,
    CaptureSender,
    FakeGoogle,
    LogCapture,
    db,
    fixture_db,
    make_streamer,
    make_user,
    new_browser,
    requires_db,
    signed_in,
)

pytestmark = requires_db
PARTNERS = "https://partners.hyperchat.test"
AGENCY = {"origin": PARTNERS}
ADMIN_AG = "/api/v1/admin/agencies"
REFUSED = psycopg.errors.InsufficientPrivilege


@pytest.fixture
def portal(env, monkeypatch):
    """The real app with the agency tier configured (and invite links returned, a development convenience)."""
    monkeypatch.setenv("HYPERCHAT_AGENCY_ORIGINS", PARTNERS)
    monkeypatch.setenv("HYPERCHAT_AUTH_RETURN_INVITE_LINKS", "true")
    get_settings.cache_clear()
    from app.main import create_app

    application = create_app()
    capture = LogCapture()
    logging.getLogger().addHandler(capture)
    with TestClient(application, base_url="https://testserver") as client:
        application.state.auth.sender = CaptureSender()
        application.state.auth.google = FakeGoogle()
        application.state.settings.agency_terms_version = TERMS_VERSION
        application.state.settings.agency_terms_sha256 = TERMS_SHA
        client.app_state = application.state
        yield client
    logging.getLogger().removeHandler(capture)


def approved_agency(app, local: str) -> tuple[str, dict]:
    """An approved application's agency id and the admin's headers."""
    headers = signed_in(app, local + "-boss" + DOMAIN, role="admin")
    aid = apply(app, local)
    r = app.post(f"/api/v1/admin/agency-applications/{aid}/approve", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["agency"]["id"], headers


def invite(app, agency_id: str, headers: dict) -> str:
    r = app.post(f"{ADMIN_AG}/{agency_id}/owner-invite", headers=headers)
    assert r.status_code == 201, r.text
    mail = app.app_state.auth.sender.sent[-1]
    assert mail.template == "agency-owner-invite" and r.json()["accept_url"].startswith(PARTNERS + "/accept-invite?")
    return r.json()["accept_url"].split("token=", 1)[1]


def owner(app, local: str):
    """A browser signed in to the agency portal as a new agency's owner: (browser, headers, agency id)."""
    agency_id, admin_headers = approved_agency(app, local)
    token = invite(app, agency_id, admin_headers)
    b = new_browser(app)
    r = b.post("/api/v1/agency/auth/invites/accept", json={"token": token, "password": PASSWORD}, headers=AGENCY)
    assert r.status_code == 200, r.text
    return b, {**AGENCY, "x-csrf-token": r.json()["csrf_token"]}, agency_id


def test_invite_accept_sign_in_and_out(portal):
    b, headers, agency_id = owner(portal, "ag-portal")
    me = b.get("/api/v1/agency/me", headers=AGENCY)
    assert me.status_code == 200 and me.json()["agency"] == {"id": agency_id, "name": "Northwind Talent",  # 0080
                                                               "status": "active", "portal_access": "full"}
    assert me.json()["account"]["email"] == "ag-portal" + DOMAIN
    assert b.post("/api/v1/agency/auth/logout", headers=headers).status_code == 200
    assert b.get("/api/v1/agency/me", headers=AGENCY).status_code == 401
    again = new_browser(portal)
    r = again.post("/api/v1/agency/auth/login", json={"email": "AG-PORTAL" + DOMAIN, "password": PASSWORD},
                   headers=AGENCY)
    assert r.status_code == 200, r.text
    assert again.get("/api/v1/agency/auth/session", headers=AGENCY).json()["agency"]["id"] == agency_id
    bad = new_browser(portal).post("/api/v1/agency/auth/login", json={"email": "ag-portal" + DOMAIN,
                                                                      "password": "wrong-password-1"}, headers=AGENCY)
    assert bad.status_code == 401


def test_an_owner_invite_is_single_use_and_a_resend_revokes_the_previous_link(portal):
    agency_id, headers = approved_agency(portal, "ag-once")
    first = invite(portal, agency_id, headers)
    second = invite(portal, agency_id, headers)
    accept = "/api/v1/agency/auth/invites/accept"
    assert new_browser(portal).post(accept, json={"token": first, "password": PASSWORD},
                                    headers=AGENCY).status_code == 400  # revoked by the resend
    assert new_browser(portal).post(accept, json={"token": second, "password": PASSWORD},
                                    headers=AGENCY).status_code == 200
    assert new_browser(portal).post(accept, json={"token": second, "password": PASSWORD},
                                    headers=AGENCY).status_code == 400  # used
    r = portal.post(f"{ADMIN_AG}/{agency_id}/owner-invite", headers=headers)
    assert (r.status_code, r.json()["error"]) == (409, "This agency already has an owner account")
    listed = portal.get(f"{ADMIN_AG}/{agency_id}").json()["agency"]
    assert listed["owner_account_id"] and listed["owner_invite"] == "accepted"


def test_the_agency_account_is_not_a_hyperchat_account(portal):
    b, _, _ = owner(portal, "ag-separate")
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.users WHERE email = %s",
                            ("ag-separate" + DOMAIN,)).fetchone()[0] == 0
    main = portal.post("/api/v1/auth/login", json={"email": "ag-separate" + DOMAIN, "password": PASSWORD},
                       headers=ORIGIN)
    assert main.status_code == 401  # the agency password signs nothing in on the main site
    for path in ("/api/v1/auth/session", "/api/v1/dashboard/settings", "/api/v1/admin/agency-applications",
                 "/api/v1/me/kyc"):
        assert b.get(path, headers=ORIGIN).status_code in (401, 404), path
    # the agency cookie under the main cookie's name is not a main session either
    token = b.cookies.get(portal.app_state.settings.agency_session_cookie_name)
    forged = new_browser(portal)
    forged.cookies.set(portal.app_state.settings.session_cookie_name, token)
    assert forged.get("/api/v1/auth/session", headers=ORIGIN).status_code == 401


def test_main_and_admin_sessions_are_not_agency_sessions(portal):
    creator = new_browser(portal)
    signed_in(creator, "ag-creator" + DOMAIN)
    admin = new_browser(portal)
    admin_headers = signed_in(admin, "ag-admin" + DOMAIN, role="admin")
    for b in (creator, admin):
        assert b.get("/api/v1/agency/me", headers=AGENCY).status_code == 401
        assert b.get("/api/v1/agency/auth/session").status_code == 401
        token = b.cookies.get(portal.app_state.settings.session_cookie_name)
        forged = new_browser(portal)  # a main session token under the agency cookie's name
        forged.cookies.set(portal.app_state.settings.agency_session_cookie_name, token)
        assert forged.get("/api/v1/agency/me", headers=AGENCY).status_code == 401
    assert admin_headers


def test_clipwave_keys_never_grant_agency_rights(portal):
    """CR-11: a ClipWave key (x-api-key) is meaningless on every agency route, and an agency session is meaningless
    on the ClipWave routes."""
    with fixture_db() as conn:
        conn.execute("DELETE FROM public.partner_api_keys WHERE partner_slug = 'authtest-agcw'")
    admin_headers = signed_in(portal, "ag-cw-keys" + DOMAIN, role="admin")
    made = portal.post("/api/v1/admin/partner-keys", json={"partner_slug": "authtest-agcw"}, headers=admin_headers)
    assert made.status_code in (200, 201), made.text
    key = made.json()["api_key"]
    portal.post("/api/v1/auth/logout", headers=admin_headers)
    anon = new_browser(portal)
    for method, path in (("GET", "/api/v1/agency/me"), ("GET", "/api/v1/agency/auth/session"),
                         ("POST", "/api/v1/agency/auth/logout"), ("GET", ADMIN_AG),
                         ("GET", "/api/v1/admin/agency-applications"), ("GET", "/api/v1/agency/invitations"),
                         ("POST", "/api/v1/agency/invitations"), ("GET", "/api/v1/admin/agency-affiliations")):
        r = anon.request(method, path, headers={**AGENCY, "x-api-key": key})
        assert r.status_code in (401, 403), (path, r.status_code)
    ok = anon.post("/api/v1/partner/streamers/check", json={"username": "x"}, headers={"x-api-key": key})
    assert ok.status_code != 401, ok.text  # control: the key is a working ClipWave key
    b, headers, _ = owner(portal, "ag-cw")
    r = b.post("/api/v1/partner/streamers/check", json={"username": "x"}, headers=headers)
    assert r.status_code == 401  # the agency session is no ClipWave credential


def test_agency_routes_answer_only_the_agency_origin_and_need_csrf(portal):
    b, headers, _ = owner(portal, "ag-origin")
    assert b.get("/api/v1/agency/me", headers=ORIGIN).status_code == 403  # the main site's origin
    assert b.get("/api/v1/agency/me").status_code == 200  # no Origin (same-origin GET): allowed
    assert b.post("/api/v1/agency/auth/logout", headers=AGENCY).status_code == 403  # no CSRF token
    assert b.post("/api/v1/agency/auth/logout", headers={**headers, "origin": "https://evil.example"}).status_code \
        == 403
    main_csrf = {**headers, "x-csrf-token": "x" * 43}
    assert b.post("/api/v1/agency/auth/logout", headers=main_csrf).status_code == 403
    login = new_browser(portal).post("/api/v1/agency/auth/login",
                                     json={"email": "ag-origin" + DOMAIN, "password": PASSWORD}, headers=ORIGIN)
    assert login.status_code == 403  # login CSRF: only from the agency origin
    # an agency-tier origin is never credentialed on the main API (CORS) and the main site's never on agency paths
    pre = portal.options("/api/v1/auth/session", headers={**AGENCY, "access-control-request-method": "GET"})
    assert "access-control-allow-origin" not in pre.headers
    pre = portal.options("/api/v1/agency/me", headers={**ORIGIN, "access-control-request-method": "GET"})
    assert "access-control-allow-origin" not in pre.headers
    pre = portal.options("/api/v1/agency/me", headers={**AGENCY, "access-control-request-method": "GET"})
    assert pre.headers["access-control-allow-origin"] == PARTNERS
    assert pre.headers["access-control-allow-credentials"] == "true"


def test_the_portal_is_off_without_the_agency_tier(app):
    assert app.get("/api/v1/agency/me").status_code == 503
    assert app.post("/api/v1/agency/auth/login", json={"email": "x@x.example", "password": "y"},
                    headers=AGENCY).status_code == 503


def test_an_inactive_account_or_closed_agency_cannot_sign_in(portal):
    b, _, agency_id = owner(portal, "ag-closed")
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET status = 'closed' WHERE id = %s", (agency_id,))
    assert b.get("/api/v1/agency/me").status_code == 401
    r = new_browser(portal).post("/api/v1/agency/auth/login",
                                 json={"email": "ag-closed" + DOMAIN, "password": PASSWORD}, headers=AGENCY)
    assert r.status_code == 401


def test_no_runtime_role_creates_an_account_or_reads_a_credential(portal):
    agency_id, headers = approved_agency(portal, "ag-priv")
    invite(portal, agency_id, headers)
    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup"):
        with pytest.raises(REFUSED), db(role) as conn:
            conn.execute("INSERT INTO public.agency_accounts (agency_id, email, password_hash) "
                         "VALUES (%s, 'x@authtest.invalid', %s)", (agency_id, "h" * 40))
    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_readonly", "hyperchat_lifecycle"):
        for sql in ("SELECT password_hash FROM public.agency_accounts", "SELECT token_hash FROM public.agency_owner_invites",
                    "SELECT token_hash FROM public.agency_sessions"):
            with pytest.raises(REFUSED), db(role) as conn:
                conn.execute(sql)
    for role in ("hyperchat_worker", "hyperchat_lifecycle", "hyperchat_readonly", "hyperchat_app"):
        with pytest.raises(REFUSED), db(role) as conn:
            conn.execute("SELECT * FROM public.agency_owner_invite_accept(%s, %s)", ("0" * 64, "h" * 40))
    with pytest.raises(REFUSED), db("hyperchat_auth") as conn:
        conn.execute("SELECT * FROM public.agency_owner_invite_issue(%s, %s, %s, 7)", (agency_id, agency_id, "0" * 64))


def test_an_agency_session_cannot_be_extended_or_revived(portal):
    b, headers, _ = owner(portal, "ag-guard")
    b.post("/api/v1/agency/auth/logout", headers=headers)
    with pytest.raises(REFUSED), db("hyperchat_auth") as conn:
        conn.execute("UPDATE public.agency_sessions SET revoked_at = NULL WHERE account_id IN "
                     "(SELECT id FROM public.agency_accounts WHERE email = %s)", ("ag-guard" + DOMAIN,))
    with pytest.raises(REFUSED), db("hyperchat_auth") as conn:
        conn.execute("UPDATE public.agency_sessions SET absolute_expires_at = absolute_expires_at + interval '1 day'")


def test_enforced_step_up_refuses_an_owner_invite_without_its_grant(portal):
    from tests.onboarding.conftest import set_enforcement
    agency_id, _ = approved_agency(portal, "ag-stepup")
    with fixture_db() as conn:
        admin_id = conn.execute("SELECT id::text FROM public.users WHERE email = %s",
                                ("ag-stepup-boss" + DOMAIN,)).fetchone()[0]
    set_enforcement("active")
    try:
        with pytest.raises(REFUSED), db() as conn:
            conn.execute("SELECT * FROM public.agency_owner_invite_issue(%s, %s, %s, 7)",
                         (agency_id, admin_id, "1" * 64))
    finally:
        set_enforcement("draft")


def test_a_creator_owner_is_never_affected(portal):
    """The same address may own a creator and an agency: two separate identities, neither reaching the other."""
    creator = new_browser(portal)
    signed_in(creator, "ag-both" + DOMAIN, streamer_id=make_streamer("authtest-ag-both"))
    b, _, _ = owner(portal, "ag-both")
    assert creator.get("/api/v1/agency/me", headers=AGENCY).status_code == 401
    assert b.get("/api/v1/auth/session", headers=ORIGIN).status_code == 401


# ── CR-11 proofs (coordinator 2026-12-02): the agency role and namespace are isolated at the application layer ──

ZERO_ID = "00000000-0000-4000-8000-000000000000"


def _routes(app, keep):
    """(method, concrete path) of every HTTP route whose path `keep` accepts, from the app's own OpenAPI document (no
    route is excluded from it); path parameters filled with a UUID."""
    import re
    for path, ops in app.app.openapi()["paths"].items():
        if keep(path):
            for method in sorted(m.upper() for m in ops if m in ("get", "post", "put", "patch", "delete")):
                yield method, re.sub(r"\{[^}]+\}", ZERO_ID, path)


def _gains(app, credentialed, csrf: str | None, keep) -> list:
    """Every route where `credentialed` (a browser holding some session) gets a 2xx that an anonymous browser does
    not, from either origin. An empty list: the credential grants nothing there."""
    gained = []
    for method, path in _routes(app, keep):
        for origin in (PARTNERS, FRONT):
            headers = {"origin": origin, **({"x-csrf-token": csrf} if csrf else {})}
            anon = new_browser(app).request(method, path, headers=headers, json={})
            got = credentialed.request(method, path, headers=headers, json={})
            if 200 <= got.status_code < 300 and not 200 <= anon.status_code < 300:
                gained.append((method, path, origin, got.status_code))
    return gained


def test_cr11_an_agency_session_grants_nothing_on_any_other_route(portal):
    """CR-11 (1a): on EVERY non-agency route (creator, dashboard, admin, auth, MFA and step-up, ClipWave, public), a
    signed-in agency owner, with its CSRF token, from either origin, gets nothing an anonymous caller does not."""
    b, headers, _ = owner(portal, "ag-cr11-a")
    routes = list(_routes(portal, lambda p: not p.startswith("/api/v1/agency")))
    assert len(routes) > 100 and ("POST", "/api/v1/partner/streamers/check") in routes  # the walk is real
    assert _gains(portal, b, headers["x-csrf-token"], lambda p: not p.startswith("/api/v1/agency")) == []
    assert b.get("/api/v1/agency/me", headers=AGENCY).status_code == 200  # and the session was live throughout


def test_cr11_creator_and_admin_sessions_grant_nothing_on_any_agency_route(portal):
    """CR-11 (1b), the reverse: on EVERY /api/v1/agency route a creator's or an admin's session, with its CSRF token,
    gets nothing an anonymous caller does not."""
    agency_paths = lambda p: p.startswith("/api/v1/agency")  # noqa: E731
    assert len(list(_routes(portal, agency_paths))) >= 5
    for name, kw in (("ag-cr11-creator", {}), ("ag-cr11-admin", {"role": "admin"})):
        b = new_browser(portal)
        csrf = signed_in(b, name + DOMAIN, **kw)["x-csrf-token"]
        assert _gains(portal, b, csrf, agency_paths) == [], name
        if name == "ag-cr11-creator":  # control: the same walk does see what a real credential grants
            assert ("GET", "/api/v1/auth/session") in {g[:2] for g in _gains(portal, b, csrf, lambda p: p.startswith("/api/v1/auth/session"))}


def test_cr11_only_the_agency_functions_touch_agency_identities(portal):
    """CR-11 (2): no creator, auth, admin or payment database function reads or writes an agency account, invitation
    or session; only the agency owner-invite functions do (and, from the invitations migration, the invitation
    functions, which read an owner's account to check it). No trigger but the session guard sits on these tables."""
    with fixture_db() as conn:
        touching = {r[0] for r in conn.execute(
            "SELECT proname FROM pg_proc WHERE pronamespace = 'public'::regnamespace "
            "AND prosrc ~ 'agency_(accounts|sessions|owner_invites)'")}
        triggers = {r[0] for r in conn.execute(
            "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal AND tgrelid IN ('public.agency_accounts'::regclass, "
            "'public.agency_sessions'::regclass, 'public.agency_owner_invites'::regclass)")}
    # the invitation functions read an owner's account; closing an agency revokes its own portal sessions, and the
    # 0070 session-insert trigger reads the account's agency (a closed agency gets no new session); the 0074 invoice
    # submission checks that the submitting account belongs to the agency; the 0079 password reset is the agency
    # identity's own (it never reads users or password_reset_tokens: test_agency_password_reset_db)
    # 0119 (profile): both definers check that the signed-in owner account is active and read its agency
    assert touching - {"agency_invitation_create", "agency_invitation_revoke", "agency_close",
                       "agency_session_agency_open", "agency_invoice_submit", "agency_profile_update",
                       "agency_profile_logo_set", "agency_termination_request_create_agency",
                       "agency_termination_request_withdraw",  # 0120: the same account check, then the request
                       "stepup_grant_proves"} == {  # 9025: compares table names it is given, reads no table
        "agency_owner_invite_issue", "agency_owner_invite_accept", "agency_owner_invite_withdraw",
        "agency_password_reset_issue", "agency_password_reset_redeem",
        "agency_for_cause_holds_guard"}  # 0080: an agency-wide hold on a closed agency revokes its own sessions
    # 0117: the recorded-administrator check on agency_owner_invites.invited_by reads no agency identity
    assert triggers == {"agency_sessions_guard", "agency_sessions_agency_open", "stepup_actor_guard"}


def test_cr11_the_agency_session_is_its_own_row_cookie_and_origin(portal):
    """CR-11 (3): accepting the invitation writes one agency_sessions row and no sessions row, sets only the agency
    cookie (__Host-, SameSite=Strict), and the session answers only the partners origin."""
    agency_id, admin_headers = approved_agency(portal, "ag-cr11-own")
    token = invite(portal, agency_id, admin_headers)
    b = new_browser(portal)
    r = b.post("/api/v1/agency/auth/invites/accept", json={"token": token, "password": PASSWORD}, headers=AGENCY)
    assert r.status_code == 200
    cookies = r.headers.get_list("set-cookie")
    assert len(cookies) == 1 and cookies[0].startswith(portal.app_state.settings.agency_session_cookie_name + "=")
    assert "__Host-" in cookies[0] and "samesite=strict" in cookies[0].lower() and "httponly" in cookies[0].lower()
    assert portal.app_state.settings.session_cookie_name not in cookies[0]
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.agency_sessions s JOIN public.agency_accounts a "
                            "ON a.id = s.account_id WHERE a.agency_id = %s", (agency_id,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM public.sessions s JOIN public.users u ON u.id = s.user_id "
                            "WHERE u.email = %s", ("ag-cr11-own" + DOMAIN,)).fetchone()[0] == 0
    assert b.get("/api/v1/agency/me", headers=AGENCY).status_code == 200
    assert b.get("/api/v1/agency/me", headers=ORIGIN).status_code == 403
    assert b.get("/api/v1/agency/me", headers={"origin": "https://admin.hyperchat.space"}).status_code == 403


def test_cr11_admin_step_up_is_never_satisfiable_by_an_agency_session(portal):
    """CR-11 (4): every step-up table binds a MAIN session (a foreign key to public.sessions), so an agency session id
    cannot own a challenge, grant or assurance; the passkey routes and a step-up route answer an agency session as
    anonymous, even with a forged grant header."""
    with fixture_db() as conn:
        refs = conn.execute("""
            SELECT c.conrelid::regclass::text, c.confrelid::regclass::text FROM pg_constraint c
            JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
            WHERE c.contype = 'f' AND a.attname = 'session_id' AND c.conrelid::regclass::text LIKE '%stepup%'
        """).fetchall()
    assert refs and {target for _, target in refs} == {"sessions"}
    b, headers, _ = owner(portal, "ag-cr11-stepup")
    forged = {**headers, "x-step-up-grant": ZERO_ID}
    agency_id = b.get("/api/v1/agency/me", headers=AGENCY).json()["agency"]["id"]
    assert b.post(f"/api/v1/admin/agencies/{agency_id}/owner-invite", headers=forged).status_code == 401
    assert b.post("/api/v1/admin/agency-applications/" + ZERO_ID + "/approve", headers=forged).status_code == 401
    for method, path in _routes(portal, lambda p: p.startswith("/api/v1/auth/mfa")):
        assert b.request(method, path, headers=forged, json={}).status_code == 401, path


def test_only_the_issuing_admin_withdraws_an_open_owner_invite(portal):
    """Coordinator review of #244: agency_owner_invite_withdraw needs an active admin, and only the admin who issued
    the link may withdraw it; anyone else (a non-admin id, another admin, a random id) changes nothing."""
    agency_id, headers = approved_agency(portal, "ag-withdraw")
    invite(portal, agency_id, headers)
    make_user("ag-withdraw-other" + DOMAIN, role="admin")
    with fixture_db() as conn:
        boss, other = (conn.execute("SELECT id::text FROM public.users WHERE email = %s", (e + DOMAIN,)).fetchone()[0]
                       for e in ("ag-withdraw-boss", "ag-withdraw-other"))
        inv = conn.execute("SELECT id::text FROM public.agency_owner_invites WHERE agency_id = %s AND revoked_at IS NULL",
                           (agency_id,)).fetchone()[0]
    with db() as conn:
        for actor in (other, agency_id, ZERO_ID):  # another admin, a non-user id, nobody
            assert conn.execute("SELECT public.agency_owner_invite_withdraw(%s, %s)", (inv, actor)).fetchone()[0] is False
    with fixture_db() as conn:
        assert conn.execute("SELECT revoked_at FROM public.agency_owner_invites WHERE id = %s", (inv,)).fetchone()[0] \
            is None
    with db() as conn:
        assert conn.execute("SELECT public.agency_owner_invite_withdraw(%s, %s)", (inv, boss)).fetchone()[0] is True
        assert conn.execute("SELECT public.agency_owner_invite_withdraw(%s, %s)", (inv, boss)).fetchone()[0] is False
    for role in ("hyperchat_auth", "hyperchat_worker", "hyperchat_readonly", "hyperchat_lifecycle"):
        with pytest.raises(REFUSED), db(role) as conn:
            conn.execute("SELECT public.agency_owner_invite_withdraw(%s, %s)", (inv, boss))
