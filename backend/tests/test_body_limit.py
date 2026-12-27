"""Security audit run-6 NV6-3: request bodies are capped before any route reads or parses them. The cap counts the
bytes actually streamed (a chunked body has no Content-Length), refuses with 413 without calling the route, and passes
every legitimate body through unchanged. Upload routes keep their own limits."""

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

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


# ── SR-C1-4 / SR-C1-5: a route's own cap and the shared table never drift apart ─────────────────────────────────

LOGO, IMPORT, STRIPE = ("/api/v1/agency/profile/logo", "/api/v1/admin/ledger/settlements/import", "/api/v1/webhooks/stripe")
IMPORT_URL = IMPORT + "?provider=razorpay&amount_unit=minor&filename=report.csv"
RAW_READERS = {"stream", "body", "_read_body", "_capped_body"}


def raw_body_routes() -> dict[str, tuple[str, int | None]]:
    """Every function that reads a raw request body: (its path, its own cap; None: a cap per request, tested elsewhere)."""
    from app.bots import discord, telegram
    from app.ledger import settlement_import
    from app.onboarding.images import SPECS
    from app.payments import service as payments
    from app.routers import kyc, partners, realtime
    return {
        "agency/profile.py:upload_logo": (LOGO, SPECS["profile"].max_bytes),
        "routers/ledger_settlements.py:import_settlement": (IMPORT, settlement_import.MAX_BYTES),
        "routers/payments.py:stripe_webhook": (STRIPE, payments.STRIPE_WEBHOOK_MAX_BYTES),
        "routers/payments.py:razorpay_webhook": ("/api/v1/webhooks/razorpay", payments.WEBHOOK_MAX_BYTES),
        "routers/kyc.py:didit_webhook": ("/api/v1/webhooks/didit", kyc.WEBHOOK_MAX_BYTES),
        "routers/bots.py:telegram_webhook": ("/api/v1/webhooks/telegram", telegram.MAX_BODY),
        "routers/bots.py:discord_webhook": ("/api/v1/webhooks/discord", discord.MAX_BODY),
        "routers/partners.py:_guarded_body": ("/api/v1/partner/signups", partners.SIGNUP_MAX_BYTES),
        "routers/realtime.py:_fields": ("/api/v1/realtime/pusher/auth", realtime.MAX_BODY),
        "routers/creator_images.py:_upload": ("/api/v1/streamers/x/images/background", None),
        "routers/uploads.py:_upload": ("/api/v1/public/streamers/x/uploads/media", None),
    }


def test_every_raw_body_route_is_known_and_the_shared_cap_lets_its_own_cap_decide():
    app_dir = Path(__file__).resolve().parents[1] / "app"
    found = set()
    for file in app_dir.rglob("*.py"):
        for fn in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            if not isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef)) or fn.name in RAW_READERS:
                continue
            for call in (n for n in ast.walk(fn) if isinstance(n, ast.Call)):
                on_request = isinstance(call.func, ast.Attribute) and getattr(call.func.value, "id", "") == "request"
                name = call.func.attr if on_request else getattr(call.func, "id", None)
                if name in RAW_READERS:
                    found.add(f"{file.relative_to(app_dir).as_posix()}:{fn.name}")
    known = raw_body_routes()
    assert found == set(known), "a route that reads a raw body needs an entry here and, over MAX_BODY, in body_limit.py"
    for where, (path, own) in known.items():
        shared = limit_for(path)
        if own is None:
            assert shared is None, where
        else:
            assert shared == (own if own > MAX_BODY else MAX_BODY), (where, shared, own)


@pytest.fixture
def signed_in(api):
    """The real app with a signed-in agency and administrator; nothing behind the two upload routes and Stripe's."""
    from app.agency.auth import AgencyPrincipal, require_agency
    from app.auth.dependencies import require_admin

    received = []

    class Payments:
        async def stripe_webhook(self, body, signature, received_at, defer):
            received.append(len(body))
            return {"status": "ok"}

    async def allowed(*_):
        return True

    async def draft():
        return "draft"
    repo = SimpleNamespace(hit_rate_limit=allowed, stepup_enforcement=draft)
    api.state.settings = api.state.settings.model_copy(update={"agency_origins": "https://partners.example.test"})
    api.state.agency_auth = SimpleNamespace(limiter=repo)
    api.state.auth = SimpleNamespace(repo=repo)
    api.state.uploads = SimpleNamespace(store=object())
    api.state.payments = Payments()
    ids = SimpleNamespace(id="11111111-1111-4111-8111-111111111111")
    api.dependency_overrides[require_agency] = lambda: AgencyPrincipal("s", "a", "g", "e", "n", "active", None)
    api.dependency_overrides[require_admin] = lambda: SimpleNamespace(user=ids, session=ids)
    return api, received


def send(app, method: str, path: str, size: int, headers: dict, chunked: bool) -> tuple[int, dict, int]:
    """(status, JSON, bytes the server actually took)."""
    taken = [0]

    async def body():
        left = size
        while left:
            n = min(left, 65536)
            left -= n
            taken[0] += n
            yield b"x" * n

    async def go():
        transport = httpx.ASGITransport(app=app, client=("203.0.113.40", 4000))
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
            declared = {} if chunked else {"content-length": str(size)}
            return await client.request(method, path, content=body(), headers={**headers, **declared})
    r = asyncio.run(go())
    return r.status_code, r.json(), taken[0]


# (request, type header, own cap, the answer to a body of that size that is not a real file, the answer past the cap)
CASES = [
    ("PUT", LOGO, {"content-type": "image/png"}, (415, "Unsupported file type. Allowed: JPG, PNG, WebP"),
     (413, "File too large. Maximum size is 5MB.")),
    ("POST", IMPORT_URL, {}, (422, "The file is not a valid settlement report; nothing was recorded"),
     (413, "The file is larger than 10 MB")),
]


@pytest.mark.parametrize("chunked", [False, True], ids=["declared", "chunked"])
@pytest.mark.parametrize("method, url, headers, at_cap, past", CASES, ids=["logo", "import"])
def test_an_upload_reaches_its_route_up_to_the_routes_own_cap_and_no_further(signed_in, method, url, headers, at_cap,
                                                                          past, chunked):
    app, _ = signed_in
    cap = limit_for(url.split("?")[0])
    for size in (MAX_BODY + 1, cap - 1, cap):  # the first is SR-C1-5: refused by the shared cap before
        status, answer, _ = send(app, method, url, size, headers, chunked)
        assert (status, answer["error"]) == at_cap, size
    status, answer, taken = send(app, method, url, cap + 1, headers, chunked)
    assert (status, answer["error"]) == past
    status, answer, taken = send(app, method, url, cap * 3, headers, chunked)
    assert (status, answer["error"]) == past
    assert taken <= cap + 65536  # stopped reading, not after 3 times the cap


@pytest.mark.parametrize("method, url, headers", [c[:3] for c in CASES], ids=["logo", "import"])
def test_an_upload_from_nobody_is_refused_without_reading_it(signed_in, method, url, headers):
    from app.agency.auth import require_agency
    from app.auth.dependencies import require_admin
    from app.auth.service import AuthError

    app, _ = signed_in

    def nobody():
        raise AuthError(401, "Not signed in", "no_session")
    app.dependency_overrides.update({require_agency: nobody, require_admin: nobody})
    status, _, taken = send(app, method, url, 4 * 1024 * 1024, headers, True)
    assert (status, taken) == (401, 0)


def test_a_route_that_ignores_its_own_cap_still_cannot_read_past_it():
    cap = limit_for(LOGO)
    status, seen, read = drive(LOGO, [b"x" * 65536] * 1000)  # drive's route reads until the client is gone
    assert status == 200 and len(seen[0]) <= cap + 65536 and read <= cap // 65536 + 1


def test_a_stripe_event_of_the_size_the_database_accepts_arrives_and_a_larger_one_does_not(signed_in):
    app, received = signed_in
    cap = limit_for(STRIPE)
    for chunked in (False, True):
        for size in (MAX_BODY + 1, cap - 1, cap):
            assert send(app, "POST", STRIPE, size, {"stripe-signature": "t=1,v1=x"}, chunked)[0] == 200
        assert send(app, "POST", STRIPE, cap + 1, {"stripe-signature": "t=1,v1=x"}, chunked)[0] == 413
    assert received == [MAX_BODY + 1, cap - 1, cap] * 2


@pytest.mark.parametrize("method, path", [
    ("POST", "/api/v1/auth/login"), ("PATCH", "/api/v1/agency/profile"), ("POST", "/api/v1/agency/invoices"),
    ("POST", "/api/v1/admin/ledger/settlements/sync"), ("PUT", LOGO + "/"), ("POST", IMPORT + "/x"),
    ("POST", "/api/v1/webhooks/razorpay")])
@pytest.mark.parametrize("chunked", [False, True], ids=["declared", "chunked"])
def test_every_other_route_still_refuses_more_than_128_kib(signed_in, method, path, chunked):
    status, answer, _ = send(signed_in[0], method, path, MAX_BODY + 1024, {"content-type": "application/json"}, chunked)
    assert (status, answer) == (413, {"error": "Request body too large"})
