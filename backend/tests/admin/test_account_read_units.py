"""GET /api/v1/admin/users/{user_id} and the agency list's limit, without a database: the real app and routes; only the
administrator and the rows are stand-ins. Access through real sessions: test_admin_api.py."""

import asyncio
from types import SimpleNamespace

import psycopg
import pytest
from fastapi.testclient import TestClient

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
    ("transfer_owner", lambda s, by: s.transfer_creator_owner(by, ACCOUNT, ACCOUNT, OTHER, None))],
    ids=["account", "email", "owner"])
def test_a_change_that_waited_too_long_says_that_nothing_happened(what, call):
    async def waited(*_):
        raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
    service = AdminService.__new__(AdminService)
    service.repo = SimpleNamespace(**{what: waited})
    with pytest.raises(AuthError) as refused:
        asyncio.run(call(service, SimpleNamespace(user=SimpleNamespace(id="a"))))
    assert (refused.value.status, refused.value.body()) == (503, {"error": CHANGE_WAITED, "code": "change_busy"})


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
