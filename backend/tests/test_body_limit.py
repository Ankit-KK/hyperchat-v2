"""Security audit run-6 NV6-3: request bodies are capped before any route reads or parses them. The cap counts the
bytes actually streamed (a chunked body has no Content-Length), refuses with 413 without calling the route, and passes
every legitimate body through unchanged. Upload routes keep their own limits."""

import asyncio
import json

import httpx
import pytest

from app.core.body_limit import MAX_BODY, BodyLimit, limit_for

CHUNK = b"x" * 16384


def drive(path: str, chunks: list[bytes], headers: list[tuple[bytes, bytes]] = ()) -> tuple[int, list, int]:
    """Run BodyLimit around a spy route: (status, the bodies the route received, chunks the client sent)."""
    seen, sent, status = [], [0], []

    async def route(scope, receive, send):
        body, more = b"", True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
        seen.append(body)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive():
        i = sent[0]
        sent[0] += 1
        return {"type": "http.request", "body": chunks[i] if i < len(chunks) else b"",
                "more_body": i < len(chunks) - 1}

    async def send(message):
        if message["type"] == "http.response.start":
            status.append(message["status"])

    scope = {"type": "http", "method": "POST", "path": path, "headers": list(headers)}
    asyncio.run(BodyLimit(route)(scope, receive, send))
    return status[0], seen, sent[0]


def test_a_chunked_body_past_the_cap_is_refused_before_the_route_runs_and_reading_stops():
    chunks = [CHUNK] * 1000  # 16 MB, no Content-Length
    status, seen, read = drive("/api/v1/auth/email/verify", chunks)
    assert (status, seen) == (413, [])
    assert read == MAX_BODY // len(CHUNK) + 1  # stopped at the first chunk past the cap, not at 16 MB


def test_a_declared_length_past_the_cap_is_refused_without_reading():
    status, seen, read = drive("/api/v1/public/signups/confirm", [b"{}"], [(b"content-length", b"999999")])
    assert (status, seen, read) == (413, [], 0)
    assert drive("/api/v1/auth/login", [b"{}"], [(b"content-length", b"12x")])[0] == 413  # malformed: refused


def test_a_body_under_the_cap_reaches_the_route_unchanged_however_it_is_chunked():
    body = b"y" * (MAX_BODY - 10)
    status, seen, _ = drive("/api/v1/auth/login", [body[:100], body[100:5000], body[5000:]])
    assert (status, seen) == (200, [body])
    assert drive("/api/v1/auth/login", [b"z" * MAX_BODY])[0] == 200  # exactly the cap is allowed


@pytest.mark.parametrize("path, limit", [
    ("/api/v1/public/streamers/ankit/uploads/voice", None),     # donor uploads: the route's per-ticket limit
    ("/api/v1/public/streamers/ankit/uploads/media", None),
    ("/api/v1/streamers/0000/images/background", None),         # creator images: the route's per-kind limit
    ("/api/v1/webhooks/didit", 512 * 1024),
    ("/api/v1/webhooks/telegram", 256 * 1024),
    ("/api/v1/webhooks/razorpay", MAX_BODY),
    ("/api/v1/public/streamers/ankit/uploads/voice/x", MAX_BODY),  # only the exact upload paths are left alone
    ("/api/v1/auth/email/resend", MAX_BODY),
])
def test_upload_routes_keep_their_own_limits(path, limit):
    assert limit_for(path) == limit


def test_an_upload_past_the_json_cap_still_reaches_its_route():
    status, seen, _ = drive("/api/v1/public/streamers/ankit/uploads/media", [CHUNK] * 20)
    assert (status, [len(b) for b in seen]) == (200, [len(CHUNK) * 20])


def test_the_largest_legitimate_body_fits_with_a_margin():
    """The soundboard PATCH at every limit (4 lists of 100, 60-character names in 4-byte characters, 64-character
    ids, the widest order index) is the API's largest JSON body; it must fit under half the cap."""
    from app.soundboard import rules
    sid = "a" * 64
    order = min(rules.ORDER_MIN, -abs(rules.ORDER_MAX))
    body = {"hide": [{"id": sid}] * rules.MAX_CHANGES,
            "update": [{"id": sid, "display_name": "\U0001F600" * rules.NAME_MAX}] * rules.MAX_CHANGES,
            "reorder": [{"id": sid, "order_index": order}] * rules.MAX_CHANGES,
            "unhide": [{"id": sid, "order_index": order}] * rules.MAX_CHANGES}
    size = len(json.dumps(body, ensure_ascii=False).encode())
    assert size * 2 <= MAX_BODY, size


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_DB_ENABLED", "false")
    monkeypatch.setenv("HYPERCHAT_APP_ENV", "test")
    from app.core.config import get_settings

    get_settings.cache_clear()
    from app.main import create_app

    yield create_app()
    get_settings.cache_clear()


def test_the_real_app_refuses_a_chunked_oversized_body_on_the_anonymous_routes_and_serves_normal_ones(api):
    async def scenario():
        async def chunked():
            for _ in range(64):  # 1 MB, sent without Content-Length
                yield CHUNK
        transport = httpx.ASGITransport(app=api, client=("203.0.113.40", 4000))
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
            refused = [await client.post(path, content=chunked(), headers={"content-type": "application/json"})
                       for path in ("/api/v1/auth/email/verify", "/api/v1/auth/email/resend",
                                    "/api/v1/public/signups/confirm")]
            normal = await client.post("/api/v1/auth/email/verify", json={"token": "short"})
        return refused, normal
    refused, normal = asyncio.run(scenario())
    for r in refused:
        assert "content-length" not in r.request.headers  # really streamed
        assert (r.status_code, r.json()) == (413, {"error": "Request body too large"})
    assert normal.status_code == 503  # reached the route (no auth service in this app): not refused by the cap
