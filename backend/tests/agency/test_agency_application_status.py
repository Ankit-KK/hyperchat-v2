"""The Partner Program status link (11.17) without a database: what is signed, what is refused, and that one stored
email always renders the same message (a repeat with another text is never sent, migration 0112)."""

import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agency.applications import NOTICES, AgencyApplicationService, status_token
from app.auth.tokens import sign_payload, verify_payload
from app.core.errors import install_api_error_handler
from app.email_delivery import EmailDeliverer
from app.routers.agency import STATUS_RATE, public_router

SECRET, ORIGIN = "TEST-ONLY-secret-of-this-file-000000", "https://auth.example.invalid"
AID = "11111111-2222-3333-4444-555555555555"
NOW = datetime(2026, 12, 23, 10, 0, 0, 123456, tzinfo=UTC)
PATH = "/api/v1/public/agency-applications/status"


class Repo:
    def __init__(self) -> None:
        self.asked, self.hits, self.allowed = [], [], True

    async def status(self, application_id: str) -> dict | None:
        self.asked.append(application_id)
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
    r = ask(site, status_token(SECRET, AID, datetime.now(UTC)))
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
        sign_payload(SECRET, {"p": "another-purpose", "a": AID}, 600),
        good[:-1], "." + good.split(".")[1], "no-dot", "", "\u00e9.\u00e9",
    ]
    answers = [ask(site, t) for t in refused]
    assert site.repo.asked == []
    answers.append(ask(site, status_token(SECRET, AID.replace("1", "9"), datetime.now(UTC))))  # no such application
    assert {(r.status_code, r.text) for r in answers} == {(400, answers[0].text)}
    assert "invalid or has expired" in answers[0].text and time.time() - now < 60


def test_the_origin_and_the_rate_limit_come_before_the_token(site):
    good = status_token(SECRET, AID, datetime.now(UTC))
    assert ask(site, good, "https://evil.example").status_code == 403
    site.repo.allowed = False
    assert ask(site, good).status_code == 429
    assert site.repo.asked == []


def test_one_stored_email_renders_the_same_message_and_link_on_every_try(monkeypatch):
    row = {"id": "d1", "kind": "application_received", "subject_id": AID, "status_shown": "submitted", "as_of": NOW,
           "address": "a@example.invalid"}
    def deliverer(key):
        return EmailDeliverer(None, None, active=True, hash_key=key, dashboard_url="https://app.example.invalid",
                              auth_url=ORIGIN, public_url="https://example.invalid")
    first = deliverer(SECRET)._message(row)
    monkeypatch.setattr(time, "time", lambda: NOW.timestamp() + 22 * 3600)  # a try near the end of the key's window
    assert deliverer(SECRET)._message(row) == first
    link = first.text.splitlines()[3]
    assert link.startswith(f"{ORIGIN}/partner-application?token=") and link in first.html
    payload = verify_payload(SECRET, link.split("token=")[1])
    assert payload == {"p": "agency-application-status", "a": AID, "exp": int(NOW.timestamp()) + 30 * 86400}
    assert deliverer("")._message(row).text.splitlines()[3] == "https://example.invalid"  # no key: nothing signed
