"""POST /api/v1/public/signups: creator signup interest (legacy SignupDialog -> public.user_signups)."""

from types import SimpleNamespace

import psycopg
import pytest
from fastapi.testclient import TestClient

import re

from app.auth.tokens import email_throttle_key, sha256_hex
from app.public.signups import FIELDS
from app.routers.signups import BAD_LINK
from tests.integration import DOMAIN, FRONT, ORIGIN, db, fixture_db, requires_db
from tests.uploads.test_uploads_api import FakeLimiter

S = "/api/v1/public/signups"
VALID = {"name": "  Asha  Rao ", "email": " Asha" + DOMAIN.upper() + " ", "mobile_number": "+91 (98765) 43210",
         "youtube_channel": " https://youtube.com/@asha ", "instagram_handle": ""}


def _row(email: str) -> dict | None:
    with db() as conn:
        cur = conn.execute("SELECT name, email, mobile_number, youtube_channel, instagram_handle "
                           "FROM public.user_signups WHERE lower(email) = lower(%s)", (email,))
        row = cur.fetchone()
        return dict(zip([c.name for c in cur.description], row)) if row else None


class FakeRepo:
    """In-memory applications: `confirmed` holds the emails that already have a confirmed application."""

    def __init__(self, fail=False) -> None:
        self.rows, self.fail, self.confirmed, self.tokens = [], fail, set(), []
        self.outcome = ("confirmed", "id-0", "none", "a" + DOMAIN)

    async def add(self, signup):
        if self.fail:
            raise psycopg.OperationalError("TEST-ONLY connection refused")
        self.rows.append(signup.model_dump(include=set(FIELDS)))  # what the repository stores
        return None if signup.email in self.confirmed else f"id-{signup.email}"

    async def create_confirm_token(self, signup_id, token_hash, ttl):
        self.tokens.append((signup_id, token_hash, ttl))
        return signup_id.removeprefix("id-")

    async def unconfirmed_id(self, email):
        return None if email in self.confirmed or not any(r["email"] == email for r in self.rows) else f"id-{email}"

    async def confirm(self, token_hash):
        return self.outcome

    async def context_agency(self, signup_id):
        return None  # no agency link (0078's are tested in tests/agency/test_agency_signups_db.py)


class CaptureSender:
    def __init__(self) -> None:
        self.sent = []

    async def send(self, email) -> None:
        self.sent.append(email)


@pytest.fixture
def offline(monkeypatch):
    """The app without a database: fake storage and rate limiter."""
    monkeypatch.setenv("HYPERCHAT_DB_ENABLED", "false")
    monkeypatch.setenv("HYPERCHAT_APP_ENV", "test")
    monkeypatch.setenv("HYPERCHAT_FRONTEND_URL", FRONT)
    from app.core.config import get_settings

    get_settings.cache_clear()
    from app.main import create_app

    with TestClient(create_app(), base_url="https://testserver") as c:
        c.app.state.signups = FakeRepo()
        c.app.state.auth = SimpleNamespace(repo=FakeLimiter(), sender=CaptureSender())
        yield c
    get_settings.cache_clear()


# ── without a database ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("headers", [{}, {"origin": "https://evil.invalid"}, {"origin": "null"}])
def test_untrusted_origin_is_refused_before_anything_else(offline, headers):
    r = offline.post(S, json={"junk": True}, headers=headers)  # refused before the body is validated
    assert (r.status_code, r.json()) == (403, {"error": "Request origin not allowed"})
    assert offline.app.state.signups.rows == [] and offline.app.state.auth.repo.calls == []


@pytest.mark.parametrize("change", [
    {"name": ""}, {"name": "   "}, {"name": "x" * 101}, {"name": "a\x00b"}, {"name": 5},
    {"email": "a@b"}, {"email": "no-at-sign.example"}, {"email": "a@b.c"}, {"email": "a b@example.com"},
    {"email": "x" * 250 + "@ex.com"}, {"email": None},
    {"mobile_number": "1234567"}, {"mobile_number": "1" * 21}, {"mobile_number": "98765abc43"},
    {"mobile_number": 9876543210},
    {"youtube_channel": "y" * 501}, {"instagram_handle": "i" * 101}, {"instagram_handle": "a\nb"},
    {"role": "admin"},
])
def test_invalid_input_is_refused(offline, change):
    r = offline.post(S, json={**VALID, **change}, headers=ORIGIN)
    assert r.status_code == 422, r.text
    assert offline.app.state.signups.rows == []


def test_missing_fields_are_refused(offline):
    for field in ("name", "email", "mobile_number"):
        body = {k: v for k, v in VALID.items() if k != field}
        assert offline.post(S, json=body, headers=ORIGIN).status_code == 422
    assert offline.app.state.signups.rows == []


def test_values_are_normalized(offline):
    r = offline.post(S, json=VALID, headers=ORIGIN)
    assert (r.status_code, r.json(), r.headers["cache-control"]) == (201, {"status": "received"}, "no-store")
    assert offline.app.state.signups.rows == [{
        "name": "Asha  Rao", "email": "asha" + DOMAIN, "mobile_number": "+91 (98765) 43210",
        "youtube_channel": "https://youtube.com/@asha", "instagram_handle": None}]


def test_rate_limit_is_per_ip(offline):
    limiter = offline.app.state.auth.repo
    codes = [offline.post(S, json=VALID, headers=ORIGIN).status_code for _ in range(6)]
    assert codes == [201] * 5 + [429]
    assert {c for c in limiter.calls if c[0].startswith("ip:")} == {("ip:testclient", "signup:create", 5, 3600)}
    assert len(offline.app.state.signups.rows) == 5


def test_database_failure_is_a_clean_503(offline):
    offline.app.state.signups = FakeRepo(fail=True)
    r = offline.post(S, json=VALID, headers=ORIGIN)
    assert (r.status_code, r.json()) == (503, {"error": "Signups are unavailable right now. Please try again later."})
    assert "TEST-ONLY" not in r.text

    async def broken(*args):
        raise psycopg.OperationalError("TEST-ONLY pool timeout")
    offline.app.state.signups = FakeRepo()
    offline.app.state.auth.repo.hit_rate_limit = broken
    assert offline.post(S, json=VALID, headers=ORIGIN).status_code == 503
    assert offline.app.state.signups.rows == []


def test_not_configured_is_503(offline):
    offline.app.state.signups = None
    assert offline.post(S, json=VALID, headers=ORIGIN).status_code == 503


# ── email confirmation (migration 0051), without a database ─────────────────────

def test_a_new_application_is_answered_the_same_and_its_confirmation_link_is_sent_after_the_response(offline):
    r = offline.post(S, json=VALID, headers=ORIGIN)
    assert (r.status_code, r.json()) == (201, {"status": "received"})
    (mail,) = offline.app.state.auth.sender.sent
    assert (mail.template, mail.to) == ("confirm-application", "asha" + DOMAIN)
    link = mail.text.splitlines()[3]
    assert re.fullmatch(r"https://\S+/confirm-application\?token=[0-9a-f]{64}", link)
    (signup_id, token_hash, ttl), = offline.app.state.signups.tokens
    assert (signup_id, ttl) == ("id-asha" + DOMAIN, 60) and token_hash == sha256_hex(link.rsplit("=", 1)[1])
    assert "hours" not in mail.text and "1 hour" in mail.text


def test_an_already_confirmed_address_gets_the_same_answer_and_no_email(offline):
    offline.app.state.signups.confirmed.add("asha" + DOMAIN)
    r = offline.post(S, json=VALID, headers=ORIGIN)
    assert (r.status_code, r.json()) == (201, {"status": "received"})
    assert offline.app.state.auth.sender.sent == [] and offline.app.state.signups.tokens == []


def test_confirmation_emails_are_limited_per_address_with_the_email_fold(offline):
    limiter = offline.app.state.auth.repo
    for spelling in ("asha" + DOMAIN, "ASHA" + DOMAIN, " Asha" + DOMAIN + " ", "asha" + DOMAIN):
        offline.post(S, json={**VALID, "email": spelling}, headers=ORIGIN)
    assert len(offline.app.state.auth.sender.sent) == 3  # one bucket for every spelling: the 4th sends nothing
    keys = {c[0] for c in limiter.calls if c[1] == "signup:confirm-email"}
    assert keys == {f"email:{sha256_hex(email_throttle_key('asha' + DOMAIN))}"}


@pytest.mark.parametrize("outcome, status, body", [
    (("confirmed", "id-1", "none", "a" + DOMAIN), 200, {"status": "confirmed"}),
    (("expired", "id-1", None, None), 400, {"error": BAD_LINK, "code": "email_not_verified"}),
    (("invalid", None, None, None), 400, {"error": BAD_LINK, "code": "email_not_verified"}),
])
def test_confirming_a_link(offline, outcome, status, body, caplog):
    offline.app.state.signups.outcome = outcome
    r = offline.post(S + "/confirm", json={"token": "a" * 64}, headers=ORIGIN)
    assert (r.status_code, r.json()) == (status, body)
    events = [getattr(rec, "security_event", None) for rec in caplog.records]
    expected = {"confirmed": "signup_confirmed", "expired": "signup_confirmation_expired"}.get(outcome[0])
    assert (expected in events) if expected else not any(e and e.startswith("signup_conf") for e in events)
    assert offline.post(S + "/confirm", json={"token": "x"}, headers={"origin": "https://evil.invalid"}
                        ).status_code == 403


def test_resend_answers_the_same_whether_or_not_an_application_waits(offline):
    offline.post(S, json=VALID, headers=ORIGIN)
    offline.app.state.auth.sender.sent.clear()
    waiting = offline.post(S + "/resend", json={"email": " ASHA" + DOMAIN}, headers=ORIGIN)
    unknown = offline.post(S + "/resend", json={"email": "nobody" + DOMAIN}, headers=ORIGIN)
    assert (waiting.status_code, waiting.json()) == (unknown.status_code, unknown.json()) == (202, {"status": "received"})
    assert [m.to for m in offline.app.state.auth.sender.sent] == ["asha" + DOMAIN]  # only the waiting one gets a link
    limiter = offline.app.state.auth.repo
    assert ("ip:testclient", "signup:resend", 10, 3600) in limiter.calls


# ── PostgreSQL ──────────────────────────────────────────────────────────────────

@requires_db
def test_signup_is_stored(app):
    r = app.post(S, json=VALID, headers=ORIGIN)
    assert (r.status_code, r.json()) == (201, {"status": "received"})
    assert _row("asha" + DOMAIN) == {"name": "Asha  Rao", "email": "asha" + DOMAIN,
                                     "mobile_number": "+91 (98765) 43210",
                                     "youtube_channel": "https://youtube.com/@asha", "instagram_handle": None}


@requires_db
def test_duplicates_get_the_same_answer_and_store_nothing(app):
    with fixture_db() as conn:  # a legacy row with mixed case
        conn.execute("INSERT INTO public.user_signups (name, email, mobile_number) VALUES ('Old', %s, '12345678')",
                     ("Old.Signup" + DOMAIN,))
    legacy_dup = app.post(S, json={**VALID, "email": "old.signup" + DOMAIN}, headers=ORIGIN)
    new = app.post(S, json=VALID, headers=ORIGIN)
    repeat = app.post(S, json={**VALID, "name": "Other", "email": "ASHA" + DOMAIN}, headers=ORIGIN)
    assert [(r.status_code, r.json()) for r in (legacy_dup, new, repeat)] == [(201, {"status": "received"})] * 3
    with db() as conn:
        rows = conn.execute("SELECT name FROM public.user_signups WHERE lower(email) IN (%s, %s) ORDER BY name",
                            ("old.signup" + DOMAIN, "asha" + DOMAIN)).fetchall()
    assert rows == [("Asha  Rao",), ("Old",)]  # the first submission of each email is kept, nothing overwritten


@requires_db
def test_rate_limit_and_origin_with_the_real_limiter(app):
    assert app.post(S, json=VALID, headers={"origin": "https://evil.invalid"}).status_code == 403
    codes = [app.post(S, json={**VALID, "email": f"rl{i}" + DOMAIN}, headers=ORIGIN).status_code for i in range(6)]
    assert codes == [201] * 5 + [429]
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.user_signups WHERE email LIKE %s",
                            ("rl%" + DOMAIN,)).fetchone()[0] == 5
    assert any("signup_rejected" in r and "rate_limited" in r for r in app.app_state.log_capture.records)
    assert not any("rl0" in r for r in app.app_state.log_capture.records)  # no email in the logs


# ── email confirmation (migration 0051), PostgreSQL ───────────────────────────────

def _queue(app) -> set[str]:
    import asyncio
    rows, _ = asyncio.run(app.app_state.applications.repo.search(None, 500, 0))
    return {r["email"] for r in rows}


def _confirmed(email: str):
    with db() as conn:
        return conn.execute("SELECT email_confirmed_at IS NOT NULL FROM public.user_signups WHERE lower(email) = %s",
                            (email,)).fetchone()


@requires_db
def test_an_application_waits_unconfirmed_until_its_link_is_opened(app):
    email = "confirm-me" + DOMAIN
    assert app.post(S, json={**VALID, "email": email}, headers=ORIGIN).status_code == 201
    assert _confirmed(email) == (False,) and email not in _queue(app)  # not in the admin queue yet
    first = app.app_state.auth.sender.last_token()
    app.post(S, json={**VALID, "email": email}, headers=ORIGIN)  # submitted again: a new link replaces the old one
    newest = app.app_state.auth.sender.last_token()
    with db() as conn:
        hashes = conn.execute("SELECT token_hash FROM public.signup_confirm_tokens t JOIN public.user_signups a "
                              "ON a.id = t.signup_id WHERE a.email = %s", (email,)).fetchall()
    assert sha256_hex(newest) in {h for (h,) in hashes} and newest not in {h for (h,) in hashes}  # hashed at rest
    assert app.post(S + "/confirm", json={"token": first}, headers=ORIGIN).json()["code"] == "email_not_verified"
    ok = app.post(S + "/confirm", json={"token": newest}, headers=ORIGIN)
    assert (ok.status_code, ok.json()) == (200, {"status": "confirmed"})
    assert _confirmed(email) == (True,) and email in _queue(app)
    again = app.post(S + "/confirm", json={"token": newest}, headers=ORIGIN)
    assert again.status_code == 400  # single use
    before = len(app.app_state.auth.sender.sent)
    repeat = app.post(S, json={**VALID, "email": email}, headers=ORIGIN)  # confirmed: the same answer, no email
    assert (repeat.status_code, len(app.app_state.auth.sender.sent)) == (201, before)


@requires_db
def test_an_expired_confirmation_link_is_refused(app):
    email = "confirm-late" + DOMAIN
    app.post(S, json={**VALID, "email": email}, headers=ORIGIN)
    token = app.app_state.auth.sender.last_token()
    with db() as conn:
        conn.execute("UPDATE public.signup_confirm_tokens SET expires_at = now() - interval '1 second' "
                     "WHERE token_hash = %s", (sha256_hex(token),))
    r = app.post(S + "/confirm", json={"token": token}, headers=ORIGIN)
    assert (r.status_code, r.json()["code"]) == (400, "email_not_verified") and _confirmed(email) == (False,)
    assert any("signup_confirmation_expired" in rec for rec in app.app_state.log_capture.records)


@requires_db
def test_the_database_refuses_to_review_an_unconfirmed_application(app):
    """So neither an admin, the auto-invite loop (Stage 2A) nor onboarding_issue_invite (0038), which all need an
    approved application, can ever reach one."""
    email = "confirm-guard" + DOMAIN
    app.post(S, json={**VALID, "email": email}, headers=ORIGIN)
    with pytest.raises(psycopg.errors.CheckViolation), db() as conn:
        conn.execute("UPDATE public.user_signups SET review_status = 'rejected', rejection_reason = 'x' "
                     "WHERE email = %s", (email,))
    from app.onboarding.auto_invite import PICK
    assert "a.email_confirmed_at IS NOT NULL" in PICK


@requires_db
def test_the_daily_cleanup_purges_unconfirmed_applications_after_7_days(app):
    import asyncio

    from app.cli import connection_factory
    from app.core.config import Settings
    from app.maintenance import cleanup
    for name in ("purge-old", "purge-fresh", "purge-confirmed"):
        app.post(S, json={**VALID, "email": name + DOMAIN}, headers=ORIGIN)
    with db() as conn:
        conn.execute("UPDATE public.user_signups SET created_at = now() - interval '8 days' WHERE email IN (%s, %s)",
                     ("purge-old" + DOMAIN, "purge-confirmed" + DOMAIN))
        conn.execute("UPDATE public.user_signups SET email_confirmed_at = now() WHERE email = %s",
                     ("purge-confirmed" + DOMAIN,))
    asyncio.run(cleanup(connection_factory(Settings()), dry_run=False))
    assert _confirmed("purge-old" + DOMAIN) is None  # gone, with its links
    assert _confirmed("purge-fresh" + DOMAIN) == (False,) and _confirmed("purge-confirmed" + DOMAIN) == (True,)
