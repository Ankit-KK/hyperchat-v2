"""Migration 0051 (owner 2026-11-29), account side, without a database: an imported (legacy) account proves its address
on its first password sign-in; links are single use, 1 hour; resend never tells whether an account exists. The SQL
behind the fakes (single use, newer-burns-older, expiry, the proven-email paths) is in test_email_verification_db.py.
Synthetic data only."""

import asyncio
import logging
import re
from datetime import UTC, datetime

import pytest

from app.auth import service as svc_mod
from app.auth.repository import User
from app.auth.service import BAD_VERIFY_LINK, CHECK_EMAIL, GENERIC_LOGIN_ERROR, AuthError, AuthService
from app.auth.tokens import email_throttle_key, sha256_hex
from app.core.config import Settings

DOMAIN = "@verify.invalid"
VERIFIED = datetime(2026, 1, 1, tzinfo=UTC)


def user(name: str, *, legacy=True, verified=None, role="streamer", active=True) -> User:
    return User(id=f"id-{name}", email=name + DOMAIN, username=None, role=role, streamer_id=None, is_active=active,
                password_hash="stored", failed_login_attempts=0, locked_until=None, email_verified_at=verified,
                legacy=legacy)


class Repo:
    def __init__(self, *users: User) -> None:
        self.users = {u.email: u for u in users}
        self.counts, self.tokens, self.signed_in = {}, [], []
        self.verify_outcome = ("verified", "id-x")

    async def hit_rate_limit(self, key, bucket, limit, window):
        self.counts[(key, bucket)] = self.counts.get((key, bucket), 0) + 1
        return self.counts[(key, bucket)] <= limit

    async def clear_rate_limits(self, key, buckets):
        return None

    async def user_by_email(self, email):
        return self.users.get(email.strip().lower())

    async def create_email_token(self, user_id, email, token_hash, ttl):
        self.tokens.append((user_id, token_hash, ttl))
        return True

    async def password_sign_in(self, user_id, verified_hash, new_hash, row):
        self.signed_in.append(user_id)
        return svc_mod.Session(id="s", user_id=user_id, idle_expires_at=VERIFIED, absolute_expires_at=VERIFIED)

    async def verify_email(self, token_hash):
        return self.verify_outcome


class Sender:
    def __init__(self) -> None:
        self.sent = []

    async def send(self, email) -> None:
        self.sent.append(email)


@pytest.fixture
def world(monkeypatch):
    async def right_password(password, stored):
        return password == "right"
    monkeypatch.setattr(svc_mod, "_verify", right_password)
    repo = Repo(user("legacy"), user("legacy-verified", verified=VERIFIED), user("native", legacy=False),
                user("legacy-admin", role="admin"), user("legacy-off", active=False))
    s = AuthService(Settings(db_enabled=False, auth_secret="test-only-" + "x" * 32,
                             frontend_url="https://hyperchat.invalid"), repo, Sender(), None)
    return s, repo


def login(s, name, password="right"):
    return asyncio.run(s.login(name + DOMAIN, password, "203.0.113.5", None))


def events(caplog, name):
    return [r for r in caplog.records if getattr(r, "security_event", None) == name]


def test_an_imported_unverified_account_gets_a_link_instead_of_a_session(world, caplog):
    s, repo = world
    caplog.set_level(logging.INFO, "hyperchat.security")
    with pytest.raises(AuthError) as err:
        login(s, "legacy")
    assert (err.value.status, err.value.body()) == (403, {"error": CHECK_EMAIL, "code": "email_verification_sent"})
    assert repo.signed_in == []  # no session
    (mail,) = s.sender.sent
    assert (mail.template, mail.to) == ("verify-email", "legacy" + DOMAIN)
    link = mail.text.splitlines()[3]
    assert re.fullmatch(r"https://hyperchat\.invalid/verify-email\?token=[0-9a-f]{64}", link)
    assert repo.tokens == [("id-legacy", sha256_hex(link.rsplit("=", 1)[1]), 60)]  # stored hashed, 1 hour
    (sent,) = events(caplog, "email_verification_sent")
    assert sent.user_id == "id-legacy" and "legacy" + DOMAIN not in caplog.text  # no address in the logs


def test_the_wrong_password_never_reveals_the_verification_state(world):
    s, repo = world
    with pytest.raises(AuthError) as err:
        login(s, "legacy", "wrong")
    assert (err.value.status, err.value.body()) == (401, {"error": GENERIC_LOGIN_ERROR})
    assert s.sender.sent == [] and repo.tokens == []


@pytest.mark.parametrize("name", ["legacy-verified", "native", "legacy-admin"])
def test_verified_native_and_admin_accounts_sign_in_as_before(world, name):
    s, repo = world
    signed_in_user, _ = login(s, name)
    assert signed_in_user.id == f"id-{name}" and repo.signed_in == [f"id-{name}"] and s.sender.sent == []


def test_a_deactivated_imported_account_gets_the_generic_answer_and_no_link(world):
    s, _ = world
    with pytest.raises(AuthError) as err:
        login(s, "legacy-off")
    assert err.value.status == 401 and s.sender.sent == []


def test_sign_in_sends_at_most_three_links_an_hour_per_account_and_answers_the_same(world, caplog):
    s, repo = world
    for _ in range(5):
        with pytest.raises(AuthError) as err:
            login(s, "legacy")
        assert err.value.code == "email_verification_sent"
    assert len(s.sender.sent) == 3 and len(events(caplog, "email_verification_not_sent")) == 2
    key = f"email:{sha256_hex(email_throttle_key('legacy' + DOMAIN))}"  # the #200 fold
    assert repo.counts[(key, "auth:verify-email")] == 5


@pytest.mark.parametrize("outcome, event", [(("verified", "id-legacy"), "email_verified"),
                                            (("expired", "id-legacy"), "email_verification_expired"),
                                            (("invalid", None), None)])
def test_redeeming_a_link(world, caplog, outcome, event):
    s, repo = world
    caplog.set_level(logging.INFO, "hyperchat.security")
    repo.verify_outcome = outcome
    if outcome[0] == "verified":
        asyncio.run(s.verify_email("a" * 64, "203.0.113.5"))
    else:
        with pytest.raises(AuthError) as err:
            asyncio.run(s.verify_email("a" * 64, "203.0.113.5"))
        assert (err.value.status, err.value.body()) == (400, {"error": BAD_VERIFY_LINK, "code": "email_not_verified"})
    names = {getattr(r, "security_event", None) for r in caplog.records}
    assert (event in names) if event else not names & {"email_verified", "email_verification_expired"}


def test_resend_does_the_lookup_after_the_response_and_sends_only_to_an_unverified_account(world):
    s, _ = world
    deferred = []
    for email in ("legacy" + DOMAIN, "legacy-verified" + DOMAIN, "nobody" + DOMAIN, "legacy-off" + DOMAIN):
        asyncio.run(s.resend_verification(email, "203.0.113.5", lambda fn, *a: deferred.append((fn, a))))
    assert len(deferred) == 4  # the same work for every address on the response path
    for fn, args in deferred:
        asyncio.run(fn(*args))
    assert [m.to for m in s.sender.sent] == ["legacy" + DOMAIN]


def test_resend_is_limited_per_address(world):
    s, _ = world
    with pytest.raises(AuthError) as err:
        for _ in range(11):
            asyncio.run(s.resend_verification("x" + DOMAIN, "203.0.113.9", lambda *a: None))
    assert err.value.status == 429


def test_the_verification_email_says_one_hour_and_single_use():
    from app.auth.email import render
    text = render("verify-email", "a" + DOMAIN, "https://x.invalid/verify-email?token=" + "a" * 64).text
    assert "expires in 1 hour" in text and "works once" in text
