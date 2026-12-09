"""B9: with HYPERCHAT_ADMIN_ORIGINS set, a password sign-in never issues an administrator session outside the admin
host (it would be hidden there and that page could not end it). Without a database; synthetic data only."""

import asyncio

import pytest

from app.auth import service as svc_mod
from app.auth.service import ADMIN_SITE_ONLY, GENERIC_LOGIN_ERROR, AuthError, AuthService
from app.core.config import Settings
from tests.auth.test_email_verification_units import DOMAIN, VERIFIED, Repo, Sender, user

ADMIN = "https://admin.hyperchat.space"
AUTH = "https://auth.hyperchat.space"


def service(monkeypatch, **tiers) -> tuple[AuthService, Repo]:
    async def right_password(password, stored):
        return password == "right"
    monkeypatch.setattr(svc_mod, "_verify", right_password)
    repo = Repo(user("boss", role="admin", verified=VERIFIED), user("creator", legacy=False))
    s = AuthService(Settings(db_enabled=False, auth_secret="test-only-" + "x" * 32,
                             frontend_url="https://hyperchat.invalid", **tiers), repo, Sender(), None)
    return s, repo


def login(s, name, origin, password="right"):
    return asyncio.run(s.login(name + DOMAIN, password, "203.0.113.9", None, origin))


TIERS = {"admin_origins": ADMIN, "session_origins": AUTH}


@pytest.mark.parametrize("origin", [AUTH, None, "https://evil.invalid"])
def test_an_admin_gets_no_session_off_the_admin_host(monkeypatch, origin):
    s, repo = service(monkeypatch, **TIERS)
    with pytest.raises(AuthError) as err:
        login(s, "boss", origin)
    assert (err.value.status, err.value.body()) == (403, {"error": ADMIN_SITE_ONLY})
    assert repo.signed_in == []


def test_the_refusal_needs_the_right_password(monkeypatch):
    s, repo = service(monkeypatch, **TIERS)
    with pytest.raises(AuthError) as err:
        login(s, "boss", AUTH, password="wrong")
    assert err.value.body() == {"error": GENERIC_LOGIN_ERROR}  # says nothing about the role
    assert repo.signed_in == []


def test_admin_host_and_creators_are_unchanged(monkeypatch):
    s, repo = service(monkeypatch, **TIERS)
    login(s, "boss", ADMIN)
    login(s, "creator", AUTH)
    assert repo.signed_in == ["id-boss", "id-creator"]


def test_without_admin_origins_the_rule_is_off(monkeypatch):
    s, repo = service(monkeypatch)
    login(s, "boss", AUTH)
    assert repo.signed_in == ["id-boss"]
