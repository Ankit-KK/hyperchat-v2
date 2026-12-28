"""The Partner Program status link (11.17) without a database: what is signed, what is refused, and that one stored
email always renders the same message (a repeat with another text is never sent, migration 0112), also when the release
changed in between. The other values signed with the same secret (the Google sign-in, the OBS confirmation) and a status
link never stand in for each other."""

import time
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agency.applications import NOTICES, AgencyApplicationService, status_token
from app.auth.tokens import sign_payload, verify_payload
from app.authz.dependencies import require_streamer_access
from app.core.config import Settings
from app.core.errors import ApiError, install_api_error_handler
from app.email_delivery import EmailDeliverer
from app.obs import confirm
from app.routers import auth, obs
from app.routers.agency import STATUS_RATE, public_router
from app.worker import build_email_deliverer

SECRET, ORIGIN = "TEST-ONLY-secret-of-this-file-000000", "https://auth.example.invalid"
AID = "11111111-2222-3333-4444-555555555555"
NOW = datetime(2026, 12, 23, 10, 0, 0, 123456, tzinfo=UTC)
PATH = "/api/v1/public/agency-applications/status"
# message hashes of stored_email() under SECRET. EARLIER: computed with the release before 11.17 (commit 249d1d32)
EARLIER = {"submitted": "c8fbf82780cdeaaeedb9583bb942d4e907813d9111c610a71d6d8063a6f35af2",
           "approved": "aba81b6a8802c6662f574bd6a61caedbfdabed1f67bf3612af8639bfc3523b05",
           "rejected": "3c55403f48868ac692c37b39d97037944f9312d483b7629d9181e2e43df7b8cc"}
TODAY = {"submitted": "351505249d9a081a46c6bb1daa10200dbf48a403d691105829b14634f293189e",
         "approved": "df09d95a8123a4e2843bf92401c49f0ed2ae5330191d47e28f600abcc708f59b",
         "rejected": "1d228dafb480891beb6e48b1f2a88ed409d3d7acd96a436fe5895b5987db8f72",
         "active": "f29eaae0612ee74f3d8c41e7a5795fa87d5c051ed6d43fd28a5e1c0225eff17b"}


def deliverer(key: str = SECRET) -> EmailDeliverer:
    return EmailDeliverer(None, None, active=True, hash_key=key, dashboard_url="https://app.example.invalid",
                          auth_url=ORIGIN, public_url="https://example.invalid")


def stored_email(status: str = "submitted", **changes) -> dict:
    kind = "creator_activated" if status == "active" else "application_received"
    return {"id": "d1", "kind": kind, "subject_id": AID, "status_shown": status, "as_of": NOW,
            "address": "a@example.invalid", "message_hash": None, **changes}


class Repo:
    def __init__(self) -> None:
        self.asked, self.hits, self.allowed = [], [], True

    async def status(self, application_id: str, as_of: str) -> dict | None:
        self.asked.append(as_of)
        return {"status": "submitted", "applied_at": NOW, "decided_at": None} if application_id == AID else None

    async def hit_rate_limit(self, *args) -> bool:
        self.hits.append(args)
        return self.allowed


@pytest.fixture
def site():
    repo, app = Repo(), FastAPI()
    install_api_error_handler(app)
    app.include_router(public_router)
    app.state.settings = SimpleNamespace(donor_tier=frozenset({ORIGIN}), trust_proxy_headers=False)
    app.state.auth = SimpleNamespace(repo=repo, secret=SECRET)
    app.state.agency_applications = AgencyApplicationService(repo)
    return SimpleNamespace(client=TestClient(app), repo=repo)


def ask(site, token, origin: str = ORIGIN):
    return site.client.post(PATH, json={"token": token}, headers={"origin": origin})


def test_a_fresh_link_shows_the_status_and_the_dates_only(site):
    now = datetime.now(UTC)
    r = ask(site, status_token(SECRET, AID, now))
    assert [datetime.fromisoformat(t) for t in site.repo.asked] == [now]  # the email's exact time, for the lookup
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert r.json() == {"status": "submitted", "message": NOTICES["submitted"],
                        "applied_at": "2026-12-23T10:00:00.123456Z", "decided_at": None}
    assert [h[1:] for h in site.repo.hits] == [STATUS_RATE]


def test_every_link_that_does_not_work_gets_one_answer_and_asks_the_database_nothing(site):
    now = time.time()
    good = status_token(SECRET, AID, datetime.now(UTC))
    refused = [
        sign_payload(SECRET, {"p": "agency-application-status", "a": AID}, -1),  # expired
        sign_payload("TEST-ONLY-other-secret", {"p": "agency-application-status", "a": AID}, 600),
        sign_payload(SECRET, {"s": "state", "n": "nonce", "v": "verifier", "a": AID}, 600),  # as a sign-in's value
        *(sign_payload(SECRET, {"p": purpose, "a": AID}, 600)
          for purpose in ("another-purpose", obs.STATE_PURPOSE, obs.CONFIRM_PURPOSE)),
        sign_payload(SECRET, {"p": "agency-application-status", "a": AID}, 600),  # without its email's time
        good[:-1], "." + good.split(".")[1], "no-dot", "", "\u00e9.\u00e9",
    ]
    answers = [ask(site, t) for t in refused]
    assert site.repo.asked == []
    answers.append(ask(site, status_token(SECRET, AID.replace("1", "9"), datetime.now(UTC))))  # no such application
    assert {(r.status_code, r.text) for r in answers} == {(400, answers[0].text)}
    assert "newest email" in answers[0].text and "pply again" not in answers[0].text and time.time() - now < 60


def test_the_origin_and_the_rate_limit_come_before_the_token(site):
    good = status_token(SECRET, AID, datetime.now(UTC))
    assert ask(site, good, "https://evil.example").status_code == 403
    site.repo.allowed = False
    assert ask(site, good).status_code == 429
    assert site.repo.asked == []


@pytest.mark.parametrize("step", ["hit_rate_limit", "status"])
def test_without_the_database_the_answer_is_a_plain_503(site, monkeypatch, step):
    async def down(*args):
        raise psycopg.OperationalError("connection failed")
    monkeypatch.setattr(site.repo, step, down)
    r = ask(site, status_token(SECRET, AID, datetime.now(UTC)))
    assert (r.status_code, r.json()) == (
        503, {"error": "The application status is unavailable right now. Please try again later."})


@pytest.mark.parametrize("state", ["x", None])
def test_a_status_link_is_no_google_sign_in(state):
    exchanged = []

    async def google_login(*args):
        exchanged.append(args)
        raise AssertionError("no code is exchanged for a status link")
    app = FastAPI()
    app.include_router(auth.router)
    app.state.auth = SimpleNamespace(settings=SimpleNamespace(auth_link_url=ORIGIN), secret=SECRET,
                                     google_login=google_login)
    client = TestClient(app, base_url="https://testserver")
    client.cookies.set(auth.OAUTH_COOKIE, status_token(SECRET, AID, datetime.now(UTC)))
    r = client.get("/api/v1/auth/google/callback", params={"code": "c"} | ({"state": state} if state else {}),
                   follow_redirects=False)
    assert (r.status_code, r.headers["location"], exchanged) == (302, f"{ORIGIN}/?error=invalid_state", [])


def test_a_status_link_is_no_obs_confirmation():
    """What reaches the OBS service from its two cookies: its own signed value, and nothing for a status link."""
    seen = []

    async def refuse(*args):
        seen.append(next((a for a in args if isinstance(a, dict)), None))
        raise ApiError(403, "refused", "refused")
    app = FastAPI()
    app.include_router(obs.dashboard_router)
    app.include_router(obs.player_router)
    app.dependency_overrides[require_streamer_access] = lambda: None
    app.state.obs = SimpleNamespace(reveal_link=refuse, google_confirm_callback=refuse)
    app.state.auth = SimpleNamespace(secret=SECRET, google=object(), settings=SimpleNamespace(
        obs_link_google_confirm_enabled=True, obs_link_google_redirect_uri="https://api.example.invalid/callback",
        dashboard_link_url="https://app.example.invalid"))
    link = status_token(SECRET, AID, datetime.now(UTC))
    for method, path, cookie, purpose in (
            ("GET", confirm.CALLBACK_PATH, confirm.STATE_COOKIE, obs.STATE_PURPOSE),
            ("POST", f"{confirm.CONFIRM_PATH}/one/obs-tokens/t1/reveal", confirm.CONFIRM_COOKIE, obs.CONFIRM_PURPOSE)):
        for value in (sign_payload(SECRET, {"p": purpose}, 600), link):
            client = TestClient(app, base_url="https://testserver", cookies={cookie: value})
            client.request(method, path, follow_redirects=False)
        own, from_link = seen
        assert own["p"] == purpose and from_link is None, path
        seen.clear()


def test_the_worker_builds_emails_whose_links_work(site):
    """app.worker's own sender, not one made here: another secret or address would leave every emailed link dead."""
    worker = build_email_deliverer(Settings(
        auth_secret=SECRET, auth_url=ORIGIN, dashboard_url="https://app.example.invalid",
        public_url="https://example.invalid"), None)

    def link(**row) -> str:
        return worker._message(stored_email(**row)).text.splitlines()[3]
    page, token = link(as_of=datetime.now(UTC)).split("?token=")
    assert page == f"{ORIGIN}/partner-application"
    assert ask(site, token).json()["status"] == "submitted"
    assert link(status="active") == "https://app.example.invalid/"
    assert link(message_hash=EARLIER["submitted"]) == "https://example.invalid"


def test_one_stored_email_renders_the_same_message_and_link_on_every_try(monkeypatch):
    row = stored_email()
    first = deliverer(SECRET)._message(row)
    monkeypatch.setattr(time, "time", lambda: NOW.timestamp() + 22 * 3600)  # a try near the end of the key's window
    assert deliverer(SECRET)._message(row) == first
    link = first.text.splitlines()[3]
    assert link.startswith(f"{ORIGIN}/partner-application?token=") and link in first.html
    payload = verify_payload(SECRET, link.split("token=")[1])
    assert payload == {"p": "agency-application-status", "a": AID, "t": "2026-12-23T10:00:00.123456+00:00",
                       "exp": int(NOW.timestamp()) + 30 * 86400}
    abroad = row | {"as_of": NOW.astimezone(timezone(timedelta(hours=5, minutes=30)))}  # another session time zone
    assert deliverer(SECRET)._message(abroad) == first
    assert status_token(SECRET, AID, NOW) != status_token(SECRET, AID, NOW + timedelta(microseconds=1))
    assert deliverer("")._message(row).text.splitlines()[3] == "https://example.invalid"  # no key: nothing signed


@pytest.mark.parametrize("status", EARLIER)
def test_an_email_first_tried_before_11_17_is_repeated_with_exactly_that_text(status):
    d = deliverer()
    assert d._hash(d._message(stored_email(status, message_hash=EARLIER[status]))) == EARLIER[status]


def test_every_other_email_gets_the_status_link():
    d = deliverer()
    new = d._message(stored_email())  # never tried
    assert "/partner-application?token=" in new.text
    for tried_with in (d._hash(new), "0" * 64):
        assert d._message(stored_email(message_hash=tried_with)) == new
    moved = d._message(stored_email(message_hash=EARLIER["submitted"], address="b@example.invalid"))
    assert moved.text == new.text  # another address is another message: the claim refuses it (0112)


@pytest.mark.parametrize("status", TODAY)
def test_the_text_of_a_stored_email_does_not_change_unnoticed(status):
    d = deliverer()
    assert d._hash(d._message(stored_email(status))) == TODAY[status], (
        "The text or link of a stored email changed. Keep the one before for emails already tried with it, as "
        "EmailDeliverer._message does (docs/email-architecture-proposal.md, section 7); then pin the new hash here.")
