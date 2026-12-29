"""Every route of the application refuses every caller it is not for.

Who may call a route follows from its path (WHO), not from what the code declares, so a check that is taken away or
replaced by a weaker one fails here, and so does a new route that nobody placed. The routes that answer anybody are named one
by one in OPEN. The real application, its middleware and its access checks run; only what they would read from the database
is made up (Callers), so no database is needed. That real sessions, links and keys resolve to these callers is tested where
they are issued (tests/auth, tests/agency, tests/obs, tests/partners).
"""

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from anyio.from_thread import start_blocking_portal
from fastapi.testclient import TestClient

from app.agency.auth import AgencyPrincipal
from app.auth.repository import Session, User
from app.authz.access import StreamerRef
from app.core.config import get_settings
from app.main import create_app
from app.security.crypto import sha256_hex
from app.security.shared_secret import ERR_PARTNER_KEY
from tests.integration import FRONT
from tests.legal.test_legal_routes import _flat

PARTNERS = "https://partners.hyperchat.test"
CREATOR = "11111111-1111-4111-8111-111111111111"
SOME_ID = "99999999-9999-4999-8999-999999999999"
CSRF = "made-up-csrf-value"
LATER = datetime.now(UTC) + timedelta(hours=1)

# The first matching line decides; a route named in OPEN is not looked up here.
WHO = (
    (r"\S+ /api/v1/admin/", "administrator"),
    (r"POST /api/v1/auth/invites$", "administrator"),
    (r"\S+ /api/v1/auth/mfa/", "administrator, passkey not yet given"),
    (r"\S+ /api/v1/(dashboard/)?streamers/\{streamer\}/", "creator"),
    (r"\S+ /api/v1/agency/", "agency"),
    (r"\S+ /api/v1/me/", "account"),
    (r"POST /api/v1/auth/(logout|logout-all|password/change)$", "account"),
    (r"\S+ /api/v1/obs/", "OBS link"),
    (r"\S+ /api/v1/partner/", "partner key"),
)
# Read one by one: public reading and forms, sign-in, or a check of its own in the handler (signature, status token of a
# donation, upload grant, state cookie, OBS link or session for the realtime channels).
OPEN = set("""
GET /health
GET /obs/player
GET /obs/player.css
GET /obs/player.js
GET /obs/silence.mp3
GET /api/v1/auth/google/callback
GET /api/v1/auth/google/start
GET /api/v1/auth/session
GET /api/v1/dashboard/obs-links/google/callback
GET /api/v1/metrics/agencies
GET /api/v1/metrics/platform
GET /api/v1/metrics/showcase
GET /api/v1/public/config
GET /api/v1/public/donations/{order_id}/status
GET /api/v1/public/hypersounds
GET /api/v1/public/legal/viewer-terms
GET /api/v1/public/streamers
GET /api/v1/public/streamers/{slug}
GET /api/v1/public/streamers/{slug}/goal
GET /api/v1/public/streamers/{slug}/payment-options
GET /api/v1/public/streamers/{slug}/pricing
GET /api/v1/public/streamers/{slug}/soundboard
GET /api/v1/realtime/config
POST /api/v1/agency/auth/invites/accept
POST /api/v1/agency/auth/login
POST /api/v1/agency/auth/password/forgot
POST /api/v1/agency/auth/password/reset
POST /api/v1/auth/email/resend
POST /api/v1/auth/email/verify
POST /api/v1/auth/invites/accept
POST /api/v1/auth/login
POST /api/v1/auth/password/forgot
POST /api/v1/auth/password/reset
POST /api/v1/public/agency-applications
POST /api/v1/public/donations/{order_id}/attempts
POST /api/v1/public/donations/{order_id}/confirm
POST /api/v1/public/signups
POST /api/v1/public/signups/agency-invitation
POST /api/v1/public/signups/confirm
POST /api/v1/public/signups/resend
POST /api/v1/public/streamers/{slug}/donations
POST /api/v1/public/streamers/{slug}/sounds/play
POST /api/v1/public/streamers/{slug}/upload-grant
POST /api/v1/public/streamers/{slug}/uploads/media
POST /api/v1/public/streamers/{slug}/uploads/voice
POST /api/v1/realtime/pusher/auth
POST /api/v1/webhooks/didit
POST /api/v1/webhooks/discord
POST /api/v1/webhooks/razorpay
POST /api/v1/webhooks/stripe
POST /api/v1/webhooks/telegram
""".strip().splitlines())

MAIN = ("administrator", "administrator without passkey", "owner", "linked account", "other creator")
LINKS = {"OBS link": "a" * 64, "ended OBS link": "b" * 64}
CALLERS = (*MAIN, "agency", *LINKS, "partner key", "nobody")
NOBODY = (401, "Not signed in")
NOT_ADMIN, NOT_YOURS = (403, "Admin access required"), (403, "Forbidden")
NO_PASSKEY = (403, "Verify with your passkey to continue")
_ACCOUNTS = {"owner": NOT_ADMIN, "linked account": NOT_ADMIN, "other creator": NOT_ADMIN}
# who -> what each caller it is not for is told; a caller without a line here is told what "nobody" is told
REFUSED = {
    "administrator": {**_ACCOUNTS, "administrator without passkey": NO_PASSKEY},
    "administrator, passkey not yet given": _ACCOUNTS,
    "creator": {"other creator": NOT_YOURS, "administrator without passkey": NO_PASSKEY},
    "agency": {}, "account": {}, "OBS link": {}, "partner key": {},
}
ALLOWED = {
    "administrator": {"administrator"},
    "administrator, passkey not yet given": {"administrator", "administrator without passkey"},
    "creator": {"administrator", "owner", "linked account"},
    "agency": {"agency"}, "account": set(MAIN), "OBS link": {"OBS link"}, "partner key": {"partner key"},
}
NOBODY_AT = {"OBS link": (401, "Invalid or missing OBS token"), "partner key": (401, ERR_PARTNER_KEY)}


class Callers:
    """What the access checks would read from the database."""

    def __init__(self, settings):
        self.settings, self.repo = settings, self

    async def resolve(self, value, *_):
        if value in MAIN:
            user = User(id=value, email="somebody@authtest.invalid", username=None, is_active=True,
                        streamer_id=CREATOR if value == "linked account" else None,
                        role="admin" if value.startswith("administrator") else "streamer", password_hash=None,
                        failed_login_attempts=0, locked_until=None)
            return Session(id=value, user_id=value, idle_expires_at=LATER, absolute_expires_at=LATER), user
        return None

    def csrf_token(self, _):
        return CSRF

    async def stepup_session(self, session_id):
        return "active", 1 if session_id == "administrator without passkey" else 2

    async def streamer(self, _):
        return StreamerRef(CREATOR, "authtest-routes", "Routes", "owner")


class Agencies(Callers):
    async def resolve(self, digest, *_):
        return AgencyPrincipal(session_id="s", account_id="a", agency_id=SOME_ID, email="agency@authtest.invalid",
                               agency_name="Made up", agency_status="active", absolute_expires_at=LATER) if digest else None


@pytest.fixture(scope="module")
def app():
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HYPERCHAT_FRONTEND_URL", FRONT)
        patch.setenv("HYPERCHAT_AGENCY_ORIGINS", PARTNERS)
        get_settings.cache_clear()
        application = create_app()
        settings = application.state.settings = get_settings()
        application.state.auth = application.state.authz = Callers(settings)
        application.state.agency_auth = Agencies(settings)

        async def known(digest):
            return (SimpleNamespace(streamer_id=CREATOR, streamer_slug="authtest-routes")
                    if digest != sha256_hex(LINKS["ended OBS link"]) else None)

        async def both(_):  # app.obs.gate, in front of the routes, still knows the ended link: the route must refuse it
            return [sha256_hex(link) for link in LINKS.values()]

        def links():
            return SimpleNamespace(validate=known, usable_hashes=both)
        application.state.security = SimpleNamespace(links=links, partner_keys=SimpleNamespace(find_active_by_hash=known))
        # one event loop for all requests: a new one for each (TestClient's way) now and then never starts on Windows
        with start_blocking_portal() as application.state.portal:
            yield application
    get_settings.cache_clear()


def routes(app) -> list[str]:
    return sorted({f"{method} {r.path}" for r in _flat(app.routes)
                   for method in (getattr(r, "methods", None) or set()) - {"HEAD", "OPTIONS"}})


def who(route: str) -> str | None:
    return next((name for pattern, name in WHO if re.match(pattern, route)), None)


def call(app, route: str, caller: str) -> tuple[int, str | None]:
    settings, (method, path) = app.state.settings, route.split(" ")
    # each caller comes from the right site with the right CSRF value: only who it is can be the reason of the refusal
    headers = {"origin": PARTNERS if path.startswith("/api/v1/agency/") else FRONT, "x-csrf-token": CSRF}
    client = TestClient(app, base_url="https://testserver", raise_server_exceptions=False, follow_redirects=False)
    client.portal = app.state.portal
    if caller in MAIN:
        client.cookies.set(settings.session_cookie_name, caller)
    elif caller == "agency":
        client.cookies.set(settings.agency_session_cookie_name, "agency")
    elif caller in LINKS:
        headers["x-obs-token"] = LINKS[caller]
    elif caller == "partner key":
        headers["x-api-key"] = "made-up-partner-key-for-this-test"
    app.state.security.obs_tokens = app.state.security.links()  # new, so the gate forgets the refusals before
    r = client.request(method, re.sub(r"\{(\w+)[^}]*\}", SOME_ID, path), headers=headers)
    try:
        return r.status_code, r.json().get("error")
    except ValueError:
        return r.status_code, None


def test_every_route_refuses_every_caller_it_is_not_for(app):
    wrong, asked = [], 0
    for route in routes(app):
        name = who(route)
        if route in OPEN or name is None:
            continue
        for caller in CALLERS:
            if caller in ALLOWED[name]:
                continue
            wanted, got = REFUSED[name].get(caller, NOBODY_AT.get(name, NOBODY)), call(app, route, caller)
            asked += 1
            if got != wanted:
                wrong.append(f"{route}: {caller}: {got}, not {wanted}")
    assert not wrong, "\n".join(wrong)
    assert asked > 1000  # an empty walk must not pass


def test_whoever_it_is_for_is_not_refused(app):
    """Otherwise a made-up caller that nobody accepts would prove nothing above."""
    wrong = []
    for route in routes(app):
        name = who(route)
        if route in OPEN or name is None:
            continue
        refusals = {NOBODY, NOT_ADMIN, NOT_YOURS, NO_PASSKEY, NOBODY_AT.get(name)}
        wrong += [f"{route}: {c}: {got}" for c in ALLOWED[name] if (got := call(app, route, c)) in refusals]
    assert not wrong, "\n".join(wrong)


def test_every_route_is_placed(app):
    """A new route needs a line in WHO by its path, or is read and named in OPEN."""
    assert [r for r in routes(app) if r not in OPEN and who(r) is None] == []
    assert [r.path for r in _flat(app.routes) if not getattr(r, "methods", None)] == []  # not walked
    assert not [r for r in OPEN if "/admin/" in r]
