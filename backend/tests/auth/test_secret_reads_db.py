"""Q-16 (migration 0118): the general runtime role reads no sign-in secret, and the sign-in routes' use of the
hyperchat_auth connections is counted, not estimated (P-12: 401 gives that role 16 connections in all).

Every statement of each request is recorded with the role it ran as. hyperchat_app must not name a password hash,
a reset or email token table, or a sign-in identity in any of them. For hyperchat_auth, the number of connections a
request opens and how many it holds at once are pinned per route."""

import re
from contextlib import asynccontextmanager

import psycopg
import pytest

from app.auth.google import GoogleIdentity
from tests.integration import (
    DOMAIN,
    ORIGIN,
    PASSWORD,
    csrf_headers,
    fixture_db,
    login,
    make_streamer,
    make_user,
    new_browser,
    requires_db,
)

pytestmark = requires_db
SECRET = re.compile(r"password_hash|password_reset_tokens|user_email_tokens|user_identities", re.I)
NEW_PASSWORD = "Synthetic-Pass-42"  # allow-listed in .gitleaks.toml


class Recorder:
    def __init__(self) -> None:
        self.statements: list[tuple[str, str]] = []
        self.opened = self.held = self.most = 0

    def reset(self) -> None:
        self.statements, self.opened, self.held, self.most = [], 0, 0, 0

    def counting(self, factory):
        @asynccontextmanager
        async def counted():
            self.opened += 1
            self.held += 1
            self.most = max(self.most, self.held)
            try:
                async with factory() as conn:
                    yield conn
            finally:
                self.held -= 1
        return counted


def record(app, monkeypatch) -> Recorder:
    rec = Recorder()
    real = psycopg.AsyncCursor.execute

    async def execute(self, query, params=None, **kwargs):
        rec.statements.append((self.connection.info.user, str(query)))
        return await real(self, query, params, **kwargs)

    monkeypatch.setattr(psycopg.AsyncCursor, "execute", execute)
    state = app.app_state
    for repo in (state.auth.repo, state.admin.repo, state.applications.repo):
        monkeypatch.setattr(repo, "_auth", rec.counting(repo._auth))
    return rec


@pytest.fixture
def recorded(app, monkeypatch):
    return record(app, monkeypatch)


def measure(rec: Recorder, call) -> tuple[int, int]:
    rec.reset()
    response = call()
    assert response.status_code < 400, response.text
    general = [sql for role, sql in rec.statements if role != "hyperchat_auth" and SECRET.search(sql)]
    assert general == [], general
    return rec.opened, rec.most


def _google_start(client) -> str:
    from urllib.parse import parse_qs, urlparse
    r = client.get("/api/v1/auth/google/start", params={"redirect": "/dashboard/settings"}, follow_redirects=False)
    return parse_qs(urlparse(r.headers["location"]).query)["state"][0]


def test_no_sign_in_secret_on_the_general_role_and_the_auth_connections_per_route(app, recorded):
    email = "secret-reads" + DOMAIN
    make_user(email)
    seen = {}
    b = new_browser(app)
    r = None

    def sign_in():
        nonlocal r
        r = login(b, email)
        return r

    seen["POST /auth/login"] = measure(recorded, sign_in)
    headers = csrf_headers(r)
    seen["GET /auth/session"] = measure(recorded, lambda: b.get("/api/v1/auth/session"))
    seen["POST /auth/password/change"] = measure(recorded, lambda: b.post(
        "/api/v1/auth/password/change", headers=headers,
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD}))
    seen["POST /auth/logout"] = measure(recorded, lambda: b.post("/api/v1/auth/logout", headers=headers))
    seen["POST /auth/password/forgot"] = measure(recorded, lambda: app.post(
        "/api/v1/auth/password/forgot", json={"email": email}, headers=ORIGIN))

    google = "secret-google" + DOMAIN
    make_user(google)
    app.app_state.auth.google.identity = GoogleIdentity("secret-sub-1", google, True)
    for label in ("first, by email", "again, by subject"):
        g = new_browser(app)
        state = _google_start(g)
        seen[f"GET /auth/google/callback ({label})"] = measure(recorded, lambda: g.get(
            "/api/v1/auth/google/callback", params={"code": "c", "state": state}, follow_redirects=False))

    admin = new_browser(app)
    admin_email = "secret-admin" + DOMAIN
    make_user(admin_email, role="admin")
    admin_headers = csrf_headers(login(admin, admin_email))
    seen["GET /admin/users"] = measure(recorded, lambda: admin.get("/api/v1/admin/users"))
    account = make_user("secret-account" + DOMAIN)
    seen["GET /admin/users/{id}"] = measure(recorded, lambda: admin.get(f"/api/v1/admin/users/{account}"))

    # moved to this role by migration 0118
    first, second = (make_user(f"secret-owner{n}" + DOMAIN) for n in (1, 2))
    sid, applied = make_streamer("authtest-secret-reads"), make_streamer("authtest-secret-apply")
    with fixture_db() as conn:
        conn.execute("UPDATE public.streamers SET user_id = NULL WHERE id IN (%s, %s)", (sid, applied))
        signup = conn.execute("INSERT INTO public.user_signups (name, email, mobile_number) VALUES "
                              "('S', %s, '+91 90000 00009') RETURNING id::text",
                              ("secret-applicant" + DOMAIN,)).fetchone()[0]
        conn.execute("UPDATE public.user_signups SET review_status = 'approved', streamer_id = %s WHERE id = %s",
                     (applied, signup))
    seen["POST /admin/creators/{id}/owner"] = measure(recorded, lambda: admin.post(
        f"/api/v1/admin/creators/{sid}/owner", headers=admin_headers, json={"user_id": first}))
    seen["POST /admin/creators/{id}/owner/transfer"] = measure(recorded, lambda: admin.post(
        f"/api/v1/admin/creators/{sid}/owner/transfer", headers=admin_headers,
        json={"user_id": second, "expected_owner_id": first}))
    seen["POST /admin/applications/{id}/invite"] = measure(recorded, lambda: admin.post(
        f"/api/v1/admin/applications/{signup}/invite", headers=admin_headers))

    # (connections opened, most held at once). Opened one after another: never more than one per request.
    assert seen == {
        "POST /auth/login": (2, 1),  # the account with its hash; the session insert
        "GET /auth/session": (0, 0),
        "POST /auth/password/change": (2, 1),  # the hash; the change
        "POST /auth/logout": (0, 0),
        "POST /auth/password/forgot": (2, 1),  # the account; the reset token (after the 202, in this request's task)
        "GET /auth/google/callback (first, by email)": (3, 1),  # identity, account by email, link + session
        "GET /auth/google/callback (again, by subject)": (2, 1),  # identity, session
        "GET /admin/users": (1, 1),
        "GET /admin/users/{id}": (0, 0),  # id, email, role and state only
        "POST /admin/creators/{id}/owner": (1, 1),
        "POST /admin/creators/{id}/owner/transfer": (1, 1),
        "POST /admin/applications/{id}/invite": (0, 0),  # hyperchat_lifecycle (0038); with a grant: stepup/test_mfa_api.py
    }, seen


def test_the_api_refuses_to_start_without_the_sign_in_role(env, monkeypatch):
    """Without HYPERCHAT_DB_AUTH_USER every sign-in would fall back to the general role, which 0118 denies."""
    from fastapi.testclient import TestClient

    from app.core.config import get_settings
    from app.main import create_app
    from app.payments.switch import PreconditionError
    monkeypatch.delenv("HYPERCHAT_DB_AUTH_USER")
    get_settings.cache_clear()
    with pytest.raises(PreconditionError, match="HYPERCHAT_DB_AUTH_USER"), TestClient(create_app()):
        pass
