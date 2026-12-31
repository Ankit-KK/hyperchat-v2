"""Every error code that a page waits for is really in the API's answer.

The codes are read from the pages' source. For each one, ANSWERS makes the API give that refusal through its real routes and
error handlers; only the database and other services are stand-ins. A code that a page reads and that has no request here
fails, and so does a new way of reading a code that this file does not know."""

import re
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace as NS

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.admin.service import AdminService
from app.agency.auth import require_agency
from app.auth.dependencies import require_admin, require_user
from app.authz.dependencies import require_streamer_access
from app.main import create_app
from app.obs.queue import ReplayedJustNow
from app.obs.service import ObsService, RevealRefused
from app.routers import ledger_fee_rates, signups
from app.soundboard.service import SoundboardService
from tests.auth import test_email_verification_units as sign_in
from tests.legal.test_legal_gate_units import doc
from tests.payments.test_payments_api import checkout, client, world  # noqa: F401 - the checkout harness

FRONTEND = Path(__file__).parents[2] / "frontend/apps"
ID = "11111111-1111-4111-8111-111111111111"
ORIGIN = "https://page.example.invalid"

# ── what the pages read ─────────────────────────────────────────────────────────────────────────────────────────────

COMPARED = re.compile(r'(?<!typeof )\bcode === "([a-z_]+)"')
IN_A_SET = re.compile(r"\b([A-Z_]+)\.has\([^()]*\bcode\b")
READ = re.compile(r"\berror\??\.code\b|\be\.code\b|\bbody\.code\b")  # an answer's code, compared here or handed on
HANDED_ON = {  # line -> where it goes (its codes are found there)
    "const codeOf = (r: ApiResult<unknown>) => (!r.ok && r.error.kind === \"http\" ? r.error.code : null);",
    "const code = r.error.kind === \"http\" ? r.error.code : null;",
    "if (r && r.ok === false) notice(r.error?.code);",
    "if (typeof body === \"object\" && body && \"code\" in body) notice(body.code);",
}


def codes_read(source: str) -> set[str]:
    """The codes in one page's source; an unknown way of reading one is an error."""
    found = set(COMPARED.findall(source))
    for name in IN_A_SET.findall(source):
        listed = re.search(rf"\bconst {name} = new Set\(\[(.*?)\]\)", source, re.S)
        assert listed, f"{name}: its codes are not listed in the same file"
        found |= set(re.findall(r'"([a-z_]+)"', listed.group(1)))
    unknown = [line.strip() for line in source.splitlines() if READ.search(line) and not COMPARED.search(line)
               and not IN_A_SET.search(line) and line.strip() not in HANDED_ON]
    assert not unknown, unknown
    return found


def pages() -> dict[str, set[str]]:
    files = [p for p in FRONTEND.rglob("*.ts*") if ".test." not in p.name
             and not {"node_modules", ".next"} & set(p.relative_to(FRONTEND).parts)]
    assert len(files) > 100
    return {p.relative_to(FRONTEND).as_posix(): codes for p in files if (codes := codes_read(p.read_text("utf-8")))}


# ── the API's real answers ──────────────────────────────────────────────────────────────────────────────────────────

def answers(value):
    async def call(*_, **__):
        if isinstance(value, Exception):
            raise value
        return value
    return call


def database(row):
    """A database whose every statement gives this one row."""
    cursor = NS(execute=answers(None), fetchone=answers(row))

    @asynccontextmanager
    async def opened(*_, **__):
        yield cursor

    @asynccontextmanager
    async def connection():
        yield NS(cursor=opened, transaction=opened)
    return NS(connection=connection)


USER = NS(id=ID, role="streamer", email="x@example.invalid", streamer_id=None, is_active=True)
CURRENT = NS(user=USER, session=NS(id=ID))


class World:
    def __init__(self, request) -> None:
        self.request, self.app, self.patch = request, create_app(), request.getfixturevalue("monkeypatch")
        self.client = TestClient(self.app, base_url="https://testserver", raise_server_exceptions=False)

    def settings(self, **changes) -> None:
        self.app.state.settings = self.app.state.settings.model_copy(update=changes)

    def creator(self, via: str = "owner") -> str:
        """Signed in, with access to one creator."""
        self.app.dependency_overrides[require_streamer_access] = lambda: NS(
            via=via, current=CURRENT, streamer=NS(id=ID, slug="creator-a"))
        return "/api/v1/dashboard/streamers/creator-a"

    def admin(self) -> None:
        self.app.dependency_overrides[require_admin] = lambda: CURRENT
        self.app.state.auth = NS(repo=NS(stepup_enforcement=answers("draft")))


def soundboard(w, **state):
    base = w.creator()
    terms = {"enabled": True, "accepted_at": None, "revoked_at": None, **state}
    w.app.state.soundboard = SoundboardService(NS(terms_state=answers(terms)), None, None)
    return w.client.get(f"{base}/soundboard")


def replayed(w):
    base = w.creator()
    w.app.state.obs = service = ObsService.__new__(ObsService)
    service._limit, service.queue = answers(None), NS(replay=answers(ReplayedJustNow()))
    w.patch.setattr("app.obs.service.actor_label", lambda user: "x")
    return w.client.post(f"{base}/donations/{ID}/replay")


def reveal(reason):
    def ask(w):
        base = w.creator()
        w.app.state.obs = service = ObsService.__new__(ObsService)
        service._limit, service.tokens = answers(None), NS(keys=("k",), reveal=answers(RevealRefused(reason)))
        return w.client.post(f"{base}/obs-tokens/{ID}/reveal")
    return ask


def application(w):
    w.settings(agency_creator_agreement_version="2", agency_creator_agreement_sha256="b" * 64)
    w.app.dependency_overrides[signups._guard] = lambda: None
    return w.client.post("/api/v1/public/signups", json={
        "name": "Test", "email": "x@example.com", "mobile_number": "+919999999999", "agency_invite": "a" * 64,
        "agreement_version": "1", "agreement_sha256": "a" * 64, "accept_agreement": True})


def partnership(w):
    return w.client.get(f"{w.creator(via='linked')}/agency/termination-request")


def restricted_agency(w):
    """Its three senders: a route closed to it, a profile change and a request to end a partnership."""
    who = NS(session_id=ID, account_id=ID, agency_id=ID, access="restricted")
    w.settings(agency_origins=ORIGIN)
    w.client.headers["origin"] = ORIGIN
    settings = NS(agency_session_cookie_name="agency", session_idle_days=1)
    w.app.state.agency_auth = NS(settings=settings, repo=NS(resolve=answers(who)), limiter=NS(hit_rate_limit=answers(True)))
    w.client.cookies.set("agency", "t")
    closed = w.client.get("/api/v1/agency/invitations")
    w.app.dependency_overrides[require_agency] = lambda: who
    w.app.state.db = database({"o_result": "not_full"})
    ended = w.client.post(f"/api/v1/agency/invitations/{ID}/termination-request", json={})
    changed = w.client.patch("/api/v1/agency/profile", json={"description": "x"})
    return [closed, ended, changed]


def fee(changed):
    def ask(w):
        w.admin()
        if changed:  # the database is protected and answers something unknown
            w.app.state.db = database(None)
            w.patch.setattr(ledger_fee_rates, "fee_protections", answers(ledger_fee_rates.PROTECTED))
            w.patch.setattr(ledger_fee_rates, "consume", answers(None))
            w.patch.setattr(ledger_fee_rates, "set_creator_rate", answers(("something new", None)))
            w.patch.setattr("app.stepup.actions.StepUp.bind", lambda *_: "grant")
        return w.client.post(f"/api/v1/admin/ledger/creators/{ID}/fee-rates", json={"fee_bp": 500, "reason": "a test reason"})
    return ask


def agency_payment(w):
    w.admin()
    return w.client.post(f"/api/v1/admin/agency-invoices/{ID}/payment", json={
        "paid_on": "2026-01-01", "method": "wire", "reference": "ABC123", "transferred_at": None,
        "documents": [{"kind": "bank_receipt", "sha256": "a" * 64, "name": "receipt.pdf"}]})


def waited(path):
    """The database stopped waiting for a lock."""
    def ask(w):
        w.admin()
        stopped = answers(psycopg.errors.QueryCanceled("stopped"))
        w.app.state.admin = AdminService(NS(user=answers(USER), revoke_sessions=stopped, revoke_invite=stopped))
        return w.client.post(f"/api/v1/admin/{path}/revoke")
    return ask


def legal(result):
    def ask(w):
        w.app.dependency_overrides[require_user] = lambda: CURRENT
        if result:
            w.app.state.legal = NS(record=answers(result))
        return w.client.post("/api/v1/me/terms/accept", json={
            "document_key": "creator_terms", "version": "1", "sha256": "a" * 64})
    return ask


def legal_gate(w):
    """The owner of a creator, without a record of the current terms, on a creator route."""
    w.app.dependency_overrides[require_user] = lambda: CURRENT
    w.app.state.authz = NS(streamer=answers(NS(id=ID, slug="creator-a", user_id=ID)))
    w.app.state.legal = NS(status=answers([doc("creator_terms", False)]))
    return w.client.get("/api/v1/dashboard/streamers/creator-a/obs-tokens")


def imported_account(w):
    service, _ = w.request.getfixturevalue("sign_in_world")
    w.app.state.auth = service
    w.patch.setattr(service, "origin_allowed", lambda origin: True)
    return w.client.post("/api/v1/auth/login", json={"email": "legacy" + sign_in.DOMAIN, "password": "right"})


def viewer(**sent):
    def ask(w):
        page, shop = w.request.getfixturevalue("client"), w.request.getfixturevalue("world")
        shop.repo.viewer = {"required": True, "viewer_version": "2", "viewer_sha256": "c" * 64}
        return checkout(page, **sent)
    return ask


sign_in_world = sign_in.world


ANSWERS = {
    "agency_restricted": restricted_agency,
    "agreement_not_accepted": application,
    "fee_protections_unverified": fee(changed=False),
    "change_busy": waited(f"invites/{ID}"),
    "email_verification_sent": imported_account,
    "legal_acceptance_required": legal_gate,
    "legal_not_published": legal("not_published"),
    "legal_registry_unavailable": legal(None),
    "legal_version_mismatch": legal("version_mismatch"),
    "obs_link_auth_time_stale": reveal("auth_time_stale"),
    "obs_link_confirmation_invalid": reveal("confirmation_invalid"),
    "obs_link_confirmation_not_yours": reveal("confirmation_not_yours"),
    "obs_link_confirmation_used": reveal("confirmation_used"),
    "obs_link_google_confirmation_required": reveal("google_confirmation_required"),
    "owner_only": partnership,
    "payments_unavailable": agency_payment,
    "replayed_just_now": replayed,
    "sessions_busy": waited(f"users/{ID}/sessions"),
    "soundboard_disabled": lambda w: soundboard(w, enabled=False),
    "soundboard_terms_required": soundboard,
    "unknown_answer": fee(changed=True),
    "viewer_terms_required": viewer(),
    "viewer_terms_version_mismatch": viewer(viewer_terms={"version": "1", "sha256": "c" * 64}),
}


def test_every_code_a_page_reads_has_a_request_here():
    read = set().union(*pages().values())
    assert read == set(ANSWERS)


@pytest.mark.parametrize("code", ANSWERS)
def test_the_api_sends_the_code_the_page_waits_for(request, code):
    got = ANSWERS[code](World(request))
    said = {r.request.url.path: r.json() for r in (got if isinstance(got, list) else [got])}
    assert {path: body.get("code") for path, body in said.items()} == dict.fromkeys(said, code), said
