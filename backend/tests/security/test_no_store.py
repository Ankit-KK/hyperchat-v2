"""Cache-Control (gate P-5): every answer under /api/ outside the public read routes is `no-store`, errors included."""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse, PlainTextResponse

from app.main import create_app
from app.security.no_store import PUBLIC, NoStore, is_private_path
from tests.legal.test_legal_routes import _flat


@pytest.fixture(scope="module")
def app():
    return create_app()


def test_every_private_route_answers_no_store_and_public_routes_are_left_alone(app):
    client, seen = TestClient(app, raise_server_exceptions=False), set()
    for route in _flat(app.routes):
        for method in sorted((getattr(route, "methods", None) or set()) - {"HEAD", "OPTIONS"}):
            path = re.sub(r"{[^}]+}", "x", route.path)
            if not path.startswith("/api/"):
                continue
            r = client.request(method, path)
            if path.startswith(PUBLIC):
                assert r.status_code < 400 or "cache-control" not in r.headers, (method, path)
            else:
                assert r.headers.get("cache-control") == "no-store", (method, path, r.status_code)
                seen.add(path)
    assert len(seen) > 150  # routers are nested: an empty walk must not pass
    assert {"/api/v1/auth/session", "/api/v1/agency/me", "/api/v1/admin/users"} <= seen


def test_refusals_made_before_the_routes_are_not_stored_either(app):
    client = TestClient(app)
    big = client.post("/api/v1/auth/login", content=b"x" * 3_000_000, headers={"content-type": "application/json"})
    assert big.status_code == 413 and big.headers["cache-control"] == "no-store"
    assert client.get("/api/v1/nothing-here").headers["cache-control"] == "no-store"
    assert "cache-control" not in client.get("/api/v1/public/nothing-here").headers


def test_the_429_of_the_request_limits_is_not_stored(monkeypatch):
    """RequestLimits answers it itself, before anything inside it runs: NoStore must sit outside."""
    from app.core.config import get_settings
    monkeypatch.setenv("HYPERCHAT_REQUEST_LIMITS_ENABLED", "true")
    get_settings.cache_clear()
    try:
        client = TestClient(create_app())
        answers = [client.get("/api/v1/nothing-here") for _ in range(130)]
    finally:
        get_settings.cache_clear()
    refused = [r for r in answers if r.status_code == 429]
    assert refused and answers[0].status_code == 404
    assert all(r.json() == {"error": "Too many requests"} and "retry-after" in r.headers for r in refused)
    assert all(r.headers["cache-control"] == "no-store" for r in answers)


def test_a_public_routes_own_429_is_not_stored():
    """RequestLimits and the private rule both leave public routes alone; their own limit's answer still says no-store."""
    app = create_app()

    @app.get("/api/v1/public/limited")
    def limited():
        return JSONResponse({}, 429, {"Cache-Control": "public, max-age=30"})
    r = TestClient(app).get("/api/v1/public/limited")
    assert r.status_code == 429 and r.headers.get_list("cache-control") == ["no-store"]


async def _answer(path, headers=None, status=200):
    sent = []

    async def send(message):
        sent.append(message)
    await NoStore(PlainTextResponse("ok", status, headers))({"type": "http", "method": "GET", "path": path, "headers": []},
                                                            None, send)
    return dict(sent[0]["headers"]).get(b"cache-control")


@pytest.mark.anyio
async def test_a_success_is_not_stored_unless_the_route_says_so():
    assert await _answer("/api/v1/auth/session") == b"no-store"
    assert await _answer("/api/v1/realtime/config", {"Cache-Control": "public, max-age=300"}) == b"public, max-age=300"
    assert await _answer("/api/v1/public/streamers/x") is None
    assert is_private_path("/api/v1/publicity") and not is_private_path("/obs/media.html")


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["/api/v1/public/streamers/x", "/api/v1/metrics/platform", "/api/v1/me", "/obs/media.html", "/health"])
async def test_a_429_is_never_stored_on_any_path(path):
    assert await _answer(path, status=429) == b"no-store"
    assert await _answer(path, {"Cache-Control": "public, max-age=30"}, 429) == b"no-store"
    assert await _answer("/api/v1/public/streamers/x", status=404) is None


def test_only_these_files_allow_storing():
    """A new `max-age` must be looked at: is the answer the same for everybody?"""
    app_dir = Path(__file__).resolve().parents[2] / "app"
    found = {p.relative_to(app_dir).as_posix() for p in app_dir.rglob("*.py")
             if re.search(r"Cache-Control[^\n]*max-age", p.read_text(encoding="utf-8"))}
    assert found == {"routers/obs.py", "routers/public.py", "routers/realtime.py", "routers/soundboard.py"}
