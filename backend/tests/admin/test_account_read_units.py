"""GET /api/v1/admin/users/{user_id} and the agency list's limit, without a database: the real app and routes; only the
administrator and the rows are stand-ins. Access through real sessions: test_admin_api.py."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.admin.repository import AdminRepository
from app.admin.service import CHANGE_WAITED, SESSIONS_WAITED, AdminService
from app.auth.dependencies import require_admin
from app.auth.service import AuthError
from app.main import create_app
from app.routers import agency_portal

ACCOUNT = "12345678-1234-1234-1234-123456789abc"
OTHER = "00000000-0000-0000-0000-000000000001"
ROW = {"id": ACCOUNT, "email": "owner@example.invalid", "role": "streamer", "is_active": False}
U = "/api/v1/admin/users"


class Repo:
    def __init__(self):
        self.asked = []

    async def account(self, user_id):
        self.asked.append(user_id)
        return ROW if user_id == ACCOUNT else None


@pytest.fixture
def api():
    app = create_app()
    app.state.admin = AdminService.__new__(AdminService)
    app.state.admin.repo = Repo()
    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(user=SimpleNamespace(id="a"))
    return TestClient(app)


def test_one_account_by_id_with_only_what_identifies_it(api):
    r = api.get(f"{U}/{ACCOUNT}")
    assert (r.status_code, r.json()) == (200, {"user": ROW})
    assert r.headers["cache-control"] == "no-store"
    assert api.get(f"{U}/{ACCOUNT.upper()}").json() == {"user": ROW}


def test_an_unknown_and_an_invalid_id_get_the_same_answer(api):
    unknown = api.get(f"{U}/00000000-0000-0000-0000-000000000000")
    invalid = api.get(f"{U}/not-an-id")
    assert unknown.status_code == invalid.status_code == 404
    assert unknown.json() == invalid.json() == {"error": "User not found"}
    assert "not-an-id" not in api.app.state.admin.repo.asked  # never reaches the database


def test_the_read_is_for_administrators(api):
    route = next(d for d in _routes(api.app) if d.path == f"{U}/{{user_id}}" and "GET" in d.methods)
    assert require_admin in [d.call for d in route.dependant.dependencies]
    api.app.dependency_overrides.clear()  # the real check: no session
    assert api.get(f"{U}/{ACCOUNT}").status_code in (401, 503)
    assert api.app.state.admin.repo.asked == []


def test_ending_sessions_that_waited_too_long_says_that_nothing_happened(api):
    async def user(user_id):
        return ROW

    async def revoke_sessions(by, user_id):
        raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
    api.app.state.admin.repo.user, api.app.state.admin.repo.revoke_sessions = user, revoke_sessions
    r = api.post(f"{U}/{ACCOUNT}/sessions/revoke")
    assert (r.status_code, r.json()) == (503, {"error": SESSIONS_WAITED, "code": "sessions_busy"})


@pytest.mark.parametrize("what, call", [
    ("update_user", lambda s, by: s.update_user(by, ACCOUNT, {"is_active": False})),
    ("change_email", lambda s, by: s.change_email(by, ACCOUNT, "new@example.invalid", None)),
    ("transfer_owner", lambda s, by: s.transfer_creator_owner(by, ACCOUNT, ACCOUNT, OTHER, None)),
    ("assign_owner", lambda s, by: s.assign_creator_owner(by, ACCOUNT, OTHER)),
    ("create_creator", lambda s, by: s.create_creator(by, {"slug": "new-creator", "name": "New"})),
    ("set_soundboard_eligibility", lambda s, by: s.set_soundboard_eligibility(by, ACCOUNT, True)),
    ("revoke_invite", lambda s, by: s.revoke_invite(by, ACCOUNT))],
    ids=["account", "email", "owner", "first owner", "new creator", "soundboard", "invitation withdrawn"])
def test_a_change_that_waited_too_long_says_that_nothing_happened(what, call):
    async def waited(*_):
        raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
    service = AdminService.__new__(AdminService)
    service.repo = SimpleNamespace(**{what: waited})
    service.payment_accounts, service.pusher_groups = frozenset({"primary"}), (1,)
    with pytest.raises(AuthError) as refused:
        asyncio.run(call(service, SimpleNamespace(user=SimpleNamespace(id="a"))))
    assert (refused.value.status, refused.value.body()) == (503, {"error": CHANGE_WAITED, "code": "change_busy"})


@pytest.mark.parametrize("action", ["activate", "suspend", "reactivate"])
@pytest.mark.parametrize("stopped", ["the change", "the read after it"])
def test_a_status_change_is_called_undone_only_when_the_change_itself_was_stopped(action, stopped):
    """The creator is read again after the commit: if that read is stopped, the status has changed."""
    def connections(result):
        class Cursor:
            async def execute(self, query, params):
                part = "the change" if "kyc_change_creator_status" in query else "the read after it"
                if part == stopped and not query.startswith("SELECT razorpay_account"):  # read before the change
                    raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")

            async def fetchone(self):
                return (result,)

        @asynccontextmanager
        async def opened(**_):
            yield SimpleNamespace(cursor=lambda **_: held(Cursor()), transaction=lambda: held(None))
        return opened

    @asynccontextmanager
    async def held(value):
        yield value
    service = AdminService.__new__(AdminService)
    service.payment_accounts, service.enforcement = frozenset({"primary"}), None
    service.repo = AdminRepository(connections("primary"), lifecycle_factory=connections("ok"))
    call = service.change_creator_status(SimpleNamespace(id="a"), ACCOUNT, action, "active", "a reason", None)
    if stopped == "the change":
        with pytest.raises(AuthError) as refused:
            asyncio.run(call)
        assert (refused.value.status, refused.value.body()) == (503, {"error": CHANGE_WAITED, "code": "change_busy"})
    else:
        with pytest.raises(psycopg.errors.QueryCanceled):
            asyncio.run(call)


def _routes(app):
    def walk(routes):
        for r in routes:
            if hasattr(r, "dependant"):
                yield r
            inner = getattr(r, "routes", None) or getattr(getattr(r, "original_router", None), "routes", None)
            yield from walk(inner or [])
    return walk(app.routes)


def test_the_agency_list_has_the_users_lists_page_limit(api, monkeypatch):
    asked = []

    async def agencies(request, where, params, limit=200, offset=0):
        asked.append(offset)
        return []
    monkeypatch.setattr(agency_portal, "_agencies", agencies)
    assert api.get("/api/v1/admin/agencies", params={"offset": 100_000}).status_code == 200
    for offset in (100_001, 2**63):
        assert api.get("/api/v1/admin/agencies", params={"offset": offset}).status_code == 422
    assert asked == [100_000]
