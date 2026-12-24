"""The two logo read routes (Partner Program 11.14) without a database: the real app, routes, refusals and storage client;
only the sign-in, the profile row and the storage's answer are stand-ins."""

import asyncio
import io
import logging
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.agency.auth import AgencyPrincipal, require_agency
from app.agency.profile import LOGO_READ_SLOTS, read_logo
from app.auth.repository import Session, User
from app.core.errors import ApiError
from app.main import create_app
from app.storage.r2 import R2Config, R2Store, StorageError

AGENCY = "12345678-1234-1234-1234-123456789abc"
KEY = f"agency-assets/{AGENCY}/logo/{'a' * 64}.webp"
PORTAL, ADMIN = "/api/v1/agency/profile/logo", f"/api/v1/admin/agencies/{AGENCY}/logo"
BUCKET = "logo-test-bucket"
CORP = "cross-origin-resource-policy"
CAP = 5 * 1024 * 1024


class Body(io.BytesIO):
    asked = None

    def read(self, size=-1):
        self.asked = size
        return super().read(size)


class S3:
    """The storage client under the real R2Store. `gate`: get_object waits in its thread until it is set."""

    def __init__(self, data=b"webp", error=None, gate=None):
        self.data, self.error, self.gate = data, error, gate
        self.started, self.calls, self.body = threading.Semaphore(0), [], None

    def get_object(self, **kwargs):
        self.calls.append(kwargs)
        self.started.release()
        if self.gate:
            assert self.gate.wait(20)
        if self.error:
            raise self.error
        self.body = Body(self.data)
        return {"Body": self.body}


def store(s3) -> R2Store:
    return R2Store(R2Config("https://storage.example.test", BUCKET, "https://media.example.test", "k", "s"), client=s3)


def state(s3, key=KEY, allowed=True):
    """What read_logo needs of app.state."""
    async def hit(*args):
        return allowed

    class Cursor:
        async def execute(self, *args):
            pass

        async def fetchone(self):
            return {"logo_variants": [{"key": key}] if key else None}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

    @asynccontextmanager
    async def connection():
        yield SimpleNamespace(cursor=lambda **kw: Cursor())
    return SimpleNamespace(auth=SimpleNamespace(repo=SimpleNamespace(hit_rate_limit=hit)),
                           db=SimpleNamespace(connection=connection),
                           uploads=SimpleNamespace(store=store(s3) if s3 else None))


# ── how many at a time ──────────────────────────────────────────────────────
def reader(app_state):
    request = SimpleNamespace(app=SimpleNamespace(state=app_state))
    return lambda: read_logo(request, AGENCY, "agency:x")


async def started(s3, n):
    for _ in range(n):
        assert await asyncio.to_thread(s3.started.acquire, timeout=10)


async def refused(read) -> bool:
    try:
        await asyncio.wait_for(read(), 5)
    except ApiError as exc:
        assert (exc.status, exc.reason) == (503, "logo_busy")
        return True
    return False


async def freed(read) -> None:
    """The ended reads give their slots back (their callbacks need a turn of the loop)."""
    for _ in range(200):
        if not await refused(read):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the slots are still taken")


def test_a_read_too_many_is_refused_at_once_and_the_slots_come_back():
    async def go():
        s3 = S3(gate=threading.Event())
        read = reader(state(s3))
        running = [asyncio.ensure_future(read()) for _ in range(LOGO_READ_SLOTS)]
        try:
            await started(s3, LOGO_READ_SLOTS)
            assert await refused(read) and len(s3.calls) == LOGO_READ_SLOTS == 2  # the storage is not asked
        finally:
            s3.gate.set()
        assert await asyncio.gather(*running) == [b"webp"] * LOGO_READ_SLOTS
        await freed(read)
    asyncio.run(go())


def test_a_cancelled_request_keeps_its_slot_until_the_storage_thread_ends():
    async def go():
        s3 = S3(gate=threading.Event())
        read = reader(state(s3))
        running = [asyncio.ensure_future(read()) for _ in range(LOGO_READ_SLOTS)]
        try:
            await started(s3, LOGO_READ_SLOTS)
            for task in running:
                task.cancel()
            assert all(isinstance(r, asyncio.CancelledError)
                       for r in await asyncio.gather(*running, return_exceptions=True))
            assert await refused(read)  # both threads still wait for the storage
        finally:
            s3.gate.set()
        await freed(read)
    asyncio.run(go())


@pytest.mark.parametrize("cancelled", [False, True])
def test_a_failed_read_gives_its_slot_back(caplog, cancelled):
    async def go():
        s3 = S3(error=OSError(f"{BUCKET}/{KEY}"), gate=threading.Event())
        read = reader(state(s3))
        for _ in range(LOGO_READ_SLOTS + 1):  # one more than the slots: a slot kept by a failure is noticed
            s3.gate.clear()
            task = asyncio.ensure_future(read())
            await started(s3, 1)
            if cancelled:
                task.cancel()
            s3.gate.set()
            [result] = await asyncio.gather(task, return_exceptions=True)
            assert isinstance(result, asyncio.CancelledError) if cancelled else result.reason == "logo_unavailable"
            await asyncio.sleep(0.05)
        s3.error = None
        assert await asyncio.wait_for(read(), 5) == b"webp"
    asyncio.run(go())
    assert BUCKET not in caplog.text and "agency-assets" not in caplog.text  # nor in asyncio's own entry


def test_shutting_down_gives_the_slots_back():
    async def go():
        s3 = S3(gate=threading.Event())
        app_state = state(s3)
        read = reader(app_state)
        running = [asyncio.ensure_future(read()) for _ in range(LOGO_READ_SLOTS)]
        try:
            await started(s3, LOGO_READ_SLOTS)
            others = asyncio.all_tasks() - {asyncio.current_task()}
            assert len(others) == 2 * LOGO_READ_SLOTS  # each request and its storage read
            for task in others:  # as asyncio.run ends a loop
                task.cancel()
            await asyncio.gather(*others, return_exceptions=True)
            await asyncio.sleep(0)
            assert not app_state.agency_logo_reads.locked()
        finally:
            s3.gate.set()
        assert all(task.cancelled() for task in running)
    asyncio.run(go())


# ── the storage client's own cap ────────────────────────────────────────────
@pytest.mark.parametrize(("size", "ok"), [(9, True), (10, True), (11, False), (500, False)])
def test_the_real_client_never_reads_past_the_cap(size, ok):
    s3 = S3(data=b"x" * size)
    read = store(s3).get_agency_logo(KEY, max_bytes=10)
    if ok:
        assert asyncio.run(read) == b"x" * size
    else:
        with pytest.raises(StorageError, match="^too_large$"):
            asyncio.run(read)
    assert s3.calls == [{"Bucket": BUCKET, "Key": KEY, "Range": "bytes=0-10"}]
    assert s3.body.asked == 11 and s3.body.closed


# ── the routes: who, which headers, what is logged ──────────────────────────
@pytest.fixture
def app():
    return create_app()


def signed_in(app, *, role="admin", enforcement="draft", aal=1, access="full", s3=None, **kwargs):
    """The app with stand-ins behind the real checks: an administrator's (or other user's) and an agency's session."""
    app_state = state(s3, **kwargs)
    app.state.db, app.state.uploads = app_state.db, app_state.uploads
    user = User("u1", "u1@example.test", None, role, None, True, None, 0, None)

    async def resolve(token, *args):
        return (Session("s1", "u1", None, None), user) if token else None

    async def stepup_session(session_id):
        return enforcement, aal
    app_state.auth.repo.stepup_session = stepup_session
    app_state.auth.resolve = resolve
    app_state.auth.settings = SimpleNamespace(session_cookie_name="sid", admin_tier_enforced=False,
                                              admin_tier=frozenset(), session_tier=frozenset())
    app.state.auth = app_state.auth
    app.dependency_overrides[require_agency] = lambda: AgencyPrincipal(
        "a1", "acct1", AGENCY, "a@example.test", "A", "active", None, access)
    return TestClient(app, base_url="https://testserver", cookies={"sid": "x"})


def test_an_administrators_logo_read_needs_the_passkey_sign_in_once_enforcement_is_active(app):
    assert signed_in(app, s3=S3(), enforcement="draft").get(ADMIN).status_code == 200
    r = signed_in(app, s3=S3(), enforcement="active", aal=1).get(ADMIN)
    assert (r.status_code, r.json().get("reason") or r.json().get("code")) == (403, "mfa_required"), r.text
    assert signed_in(app, s3=S3(), enforcement="active", aal=2).get(ADMIN).status_code == 200


@pytest.mark.parametrize(("status", "setup"), [
    (200, {"s3": S3()}), (404, {"s3": S3(), "key": None}), (429, {"s3": S3(), "allowed": False}), (503, {})])
def test_every_answer_of_both_routes_is_for_the_platforms_own_pages(app, status, setup):
    client = signed_in(app, **setup)
    for path in (PORTAL, ADMIN):
        r = client.get(path)
        assert r.status_code == status and r.headers.get_list(CORP) == ["same-origin"], (path, r.status_code, r.text)


def test_the_refusals_before_the_routes_carry_the_same_header(app):
    creator = signed_in(app, role="user", s3=S3())
    assert (creator.get(ADMIN).status_code, creator.get(ADMIN).headers.get(CORP)) == (403, "same-origin")
    creator.cookies.clear()
    assert (creator.get(ADMIN).status_code, creator.get(ADMIN).headers.get(CORP)) == (401, "same-origin")
    unknown = creator.get("/api/v1/admin/agencies/not-a-uuid/logo")
    assert unknown.headers.get(CORP) == "same-origin"
    app.dependency_overrides.clear()  # the real portal check, which refuses before the route
    r = creator.get(PORTAL)
    assert r.status_code >= 400 and r.headers.get(CORP) == "same-origin"
    for other in ("/api/v1/agency/profile", f"/api/v1/admin/agencies/{AGENCY}/profile", "/api/v1/admin/users"):
        assert CORP not in creator.get(other).headers  # these two routes only


def test_the_general_limits_429_carries_the_header_too(monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setenv("HYPERCHAT_REQUEST_LIMITS_ENABLED", "true")
    get_settings.cache_clear()
    try:
        client = TestClient(create_app(), base_url="https://testserver")
        answers = [client.get(ADMIN) for _ in range(130)]
    finally:
        get_settings.cache_clear()
    assert 429 in {r.status_code for r in answers}
    assert all(r.headers.get(CORP) == "same-origin" for r in answers)


FOREIGN = f"agency-assets/00000000-0000-0000-0000-000000000000/logo/{'b' * 64}.webp"


@pytest.mark.parametrize(("setup", "reason"), [
    ({}, "not_configured"), ({"s3": S3(error=OSError(f"{BUCKET}/{KEY}"))}, "r2_OSError"),
    ({"s3": S3(data=b"x" * (CAP + 1))}, "too_large"), ({"s3": S3(), "key": FOREIGN}, "not this agency's logo"),
    ({"s3": S3(), "key": f"agency-assets/{AGENCY}/logo/x.webp"}, None)])
def test_the_log_entry_of_a_failed_read_names_no_object(app, caplog, setup, reason):
    with caplog.at_level(logging.DEBUG):
        r = signed_in(app, **setup).get(PORTAL)
    assert r.status_code == 503
    [entry] = [rec for rec in caplog.records if getattr(rec, "security_event", None) == "agency_logo_unavailable"]
    assert entry.agency_id == AGENCY and (reason is None or entry.reason == reason)
    written = " ".join(str(v) for rec in caplog.records for v in vars(rec).values())
    for secret in (KEY, FOREIGN, "a" * 64, "b" * 64, "x.webp", f"agency-assets/{AGENCY}", BUCKET, "storage.example.test"):
        assert secret not in written, secret
