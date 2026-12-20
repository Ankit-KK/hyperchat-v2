"""Gate P-12 on PostgreSQL: a revocation counts in every API process at once, session updates under parallel changes,
separate connection pools, and the memory of refused limits."""

import asyncio
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager

import httpx
import pytest

from app.agency.auth import AgencyAuthRepository
from app.auth.repository import AuthRepository
from app.auth.tokens import sha256_hex
from app.core.config import get_settings
from app.db.pool import KIND, Database, single_connection_factory
from app.security.pg_stores import PostgresPartnerKeyStore
from tests.agency.test_agency_portal_db import AGENCY, owner, portal  # noqa: F401
from tests.integration import (
    DOMAIN,
    ORIGIN,
    db,
    fixture_db,
    login,
    make_streamer,
    make_user,
    new_browser,
    requires_db,
    signed_in,
)

pytestmark = requires_db
KINDS = {"creator": ("sessions", "token_hash", "last_seen_at", "revoked_at = now()"),
         "agency": ("agency_sessions", "token_hash", "last_seen_at", "revoked_at = now()"),
         "key": ("partner_api_keys", "key_hash", "last_used_at", "revoked = true")}


def cookies(browser) -> dict:
    return {"cookie": "; ".join(f"{k}={v}" for k, v in browser.cookies.items())}


# ── two real API processes ───────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def two_processes(portal):
    """The same API started twice, each with its own memory, with the limits on."""
    started = []
    for _ in range(2):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port), "--no-access-log", "--log-level",
             "error"], env={**os.environ, "HYPERCHAT_REQUEST_LIMITS_ENABLED": "true", "HYPERCHAT_LOG_LEVEL": "ERROR"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        started.append((process, httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=20)))
    try:
        for process, client in started:
            for _ in range(120):
                try:
                    if client.get("/health").json()["database"]["status"] == "ok":
                        break
                except httpx.HTTPError:
                    assert process.poll() is None, "the API did not start"
                time.sleep(0.25)
            else:
                raise AssertionError("the API did not answer")
        assert started[0][0].pid != started[1][0].pid
        yield [client for _, client in started]
    finally:
        for process, client in started:
            client.close()
            process.terminate()
            process.wait(20)


def test_a_revocation_in_one_process_counts_in_the_other_at_once(portal, two_processes):
    """Each process has accepted the session and remembers it; the other one ends it. The very next request in either
    process is refused: sign-out of a creator and of an administrator, deactivation, agency sign-out."""
    a, b = two_processes
    me = "/api/v1/auth/session"

    def remembered(path, headers):
        for client in (a, b):
            for _ in range(3):
                r = client.get(path, headers=headers)
                assert r.status_code == 200, r.text

    for role, route in (("streamer", "/api/v1/me/streamers"), ("admin", "/api/v1/auth/mfa/status")):
        browser = new_browser(portal)
        make_user(f"twoproc-{role}" + DOMAIN, role=role)
        r = login(browser, f"twoproc-{role}" + DOMAIN)
        headers = cookies(browser)
        remembered(me, headers)
        assert a.get(route, headers=headers).status_code == 200
        out = a.post("/api/v1/auth/logout", headers={**headers, **ORIGIN, "x-csrf-token": r.json()["csrf_token"]})
        assert out.status_code == 200, out.text
        assert [c.get(route, headers=headers).status_code for c in (b, a, b)] == [401] * 3

    browser = new_browser(portal)
    uid = make_user("twoproc-off" + DOMAIN)
    assert login(browser, "twoproc-off" + DOMAIN).status_code == 200
    headers = cookies(browser)
    remembered(me, headers)
    with fixture_db() as conn:  # only the account: resolve() ends the session itself
        conn.execute("UPDATE public.users SET is_active = false WHERE id = %s", (uid,))
    assert [c.get("/api/v1/me/streamers", headers=headers).status_code for c in (b, a)] == [401] * 2

    browser, agency_headers, _ = owner(portal, "twoproc-agency")
    headers = {**cookies(browser), **agency_headers}
    remembered("/api/v1/agency/me", headers)
    assert b.post("/api/v1/agency/auth/logout", headers=headers).status_code == 200
    assert [c.get("/api/v1/agency/me", headers=headers).status_code for c in (a, b)] == [401] * 2


# ── the session check under parallel changes ─────────────────────────────────────────────────────────────────────────

def accept(kind: str, digest: str, touch: int = 300) -> bool:
    """The real repository code, on a connection of its own."""
    s = get_settings()
    general, auth = single_connection_factory(s.db_conninfo()), single_connection_factory(s.db_conninfo(role="auth"))
    if kind == "creator":
        return asyncio.run(AuthRepository(general, auth, touch_seconds=touch).active_session(digest, 7, 2, 12)) is not None
    if kind == "agency":
        return asyncio.run(AgencyAuthRepository(auth, touch_seconds=touch).resolve(digest, 7)) is not None
    return asyncio.run(PostgresPartnerKeyStore(general, touch_seconds=touch).find_active_by_hash(digest)) is not None


def seen(kind: str, digest: str, age: str | None = None):
    table, key, column, _ = KINDS[kind]
    with fixture_db() as conn:
        if age:
            conn.execute(f"UPDATE public.{table} SET {column} = now() - %s::interval WHERE {key} = %s", (age, digest))
        return conn.execute(f"SELECT {column} FROM public.{table} WHERE {key} = %s", (digest,)).fetchone()[0]


@pytest.fixture
def live(portal):
    digests = {k: sha256_hex(uuid.uuid4().hex) for k in KINDS}
    uid = make_user("limits-race" + DOMAIN)
    owner(portal, "limits-race-agency")
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, "
                     "absolute_expires_at) VALUES (%s, %s, repeat('a', 64), now() + interval '1 day', "
                     "now() + interval '20 days')", (uid, digests["creator"]))
        conn.execute("INSERT INTO public.agency_sessions (id, account_id, token_hash, csrf_token_hash, idle_expires_at, "
                     "absolute_expires_at) SELECT gen_random_uuid(), id, %s, repeat('a', 64), now() + interval '1 day', "
                     "now() + interval '20 days' FROM public.agency_accounts WHERE email = %s",
                     (digests["agency"], "limits-race-agency" + DOMAIN))
        conn.execute("INSERT INTO public.partner_api_keys (partner_slug, key_hash, key_prefix) "
                     "VALUES ('authtest-race', %s, 'hc_authtest')", (digests["key"],))
    return digests


def while_it_waits(change, request) -> list:
    """`change` is open, `request` starts and waits for its lock, then the change commits."""
    out = []
    with fixture_db() as boss:
        boss.autocommit = False
        change(boss)
        thread = threading.Thread(target=lambda: out.append(request()))
        thread.start()
        with fixture_db() as watch:
            for _ in range(200):
                if watch.execute("SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a USING (pid) "
                                 "WHERE NOT l.granted AND a.datname = current_database()").fetchone()[0]:
                    break
                time.sleep(0.05)
            else:
                out.append("never waited")
        boss.commit()
        thread.join(20)
    return out


@pytest.mark.parametrize("kind", KINDS)
def test_revoked_while_the_update_waits_is_refused(live, kind):
    table, key, _, change = KINDS[kind]
    digest = live[kind]
    before = seen(kind, digest, "10 minutes")
    assert while_it_waits(lambda c: c.execute(f"UPDATE public.{table} SET {change} WHERE {key} = %s", (digest,)),
                          lambda: accept(kind, digest)) == [False]
    assert accept(kind, digest) is False and seen(kind, digest) == before


@pytest.mark.parametrize("change", ["is_active = false", "role = 'admin'"])
def test_deactivated_or_made_administrator_while_the_update_waits_is_refused(live, change):
    digest = live["creator"]
    seen("creator", digest, "10 minutes")

    def both(conn):  # as the API does it: the account and its sessions in one transaction
        uid = conn.execute("SELECT user_id FROM public.sessions WHERE token_hash = %s", (digest,)).fetchone()[0]
        conn.execute(f"UPDATE public.users SET {change} WHERE id = %s", (uid,))
        conn.execute("UPDATE public.sessions SET revoked_at = now() WHERE user_id = %s", (uid,))
    assert while_it_waits(both, lambda: accept("creator", digest)) == [False]


@pytest.mark.parametrize("kind", KINDS)
def test_the_last_use_is_written_once_per_interval_and_every_request_still_checked(live, kind):
    table, key, _, change = KINDS[kind]
    digest = live[kind]
    old = seen(kind, digest, "10 minutes")
    gate, out = threading.Barrier(5), []

    def one():
        gate.wait(20)
        out.append(accept(kind, digest))
    threads = [threading.Thread(target=one) for _ in range(5)]
    [t.start() for t in threads], [t.join(30) for t in threads]
    first = seen(kind, digest)
    assert out == [True] * 5 and first > old
    assert accept(kind, digest) and seen(kind, digest) == first  # within the interval: accepted, not written
    assert accept(kind, digest, touch=0) and seen(kind, digest) > first  # the setting's 0: every request, as before
    with fixture_db() as conn:
        conn.execute(f"UPDATE public.{table} SET {change} WHERE {key} = %s", (digest,))
    assert accept(kind, digest) is False


def test_idle_and_absolute_limits_hold_exactly_or_earlier(live):
    """Every case is inside the write interval, so only the read decides."""
    digest = live["creator"]

    def session(**values):
        with fixture_db() as conn:
            conn.execute("UPDATE public.sessions SET " + ", ".join(f"{k} = now() + %s::interval" for k in values)
                         + " WHERE token_hash = %s", (*values.values(), digest))
        return accept("creator", digest)
    assert session(last_seen_at="0", idle_expires_at="1 day", absolute_expires_at="20 days")
    assert not session(idle_expires_at="-1 second")
    assert not session(absolute_expires_at="-1 second", idle_expires_at="-2 seconds")
    seen("creator", digest, "10 minutes")
    assert session(idle_expires_at="1 hour", absolute_expires_at="2 hours", last_seen_at="-10 minutes")
    with db() as conn:  # the slide never passes the absolute end
        assert conn.execute("SELECT idle_expires_at = absolute_expires_at FROM public.sessions WHERE token_hash = %s",
                            (digest,)).fetchone()[0]


def test_an_administrator_session_is_written_at_least_every_minute(env):
    uid = make_user("limits-admin" + DOMAIN, role="admin")
    digest = sha256_hex(uuid.uuid4().hex)
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, "
                     "absolute_expires_at) VALUES (%s, %s, repeat('a', 64), now() + interval '2 hours', "
                     "now() + interval '12 hours')", (uid, digest))
    assert accept("creator", digest)
    old = seen("creator", digest, "30 seconds")
    assert accept("creator", digest) and seen("creator", digest) == old
    old = seen("creator", digest, "61 seconds")
    assert accept("creator", digest) and seen("creator", digest) > old
    seen("creator", digest, "2 hours 1 second")
    assert not accept("creator", digest)


# ── separate pools ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_full_general_pool_takes_nothing_from_payments_and_obs_and_the_other_way_round(env):
    """Donor pages, dashboard and administration share the general pool: whatever fills it, the others still answer."""
    async def check():
        database = Database(get_settings(), split=True)
        await database.open()

        @asynccontextmanager
        async def full(kind):
            token = KIND.set(kind)
            held = [database._pools[kind].connection() for _ in range(database._pools[kind].max_size)]
            try:
                for conn in held:
                    await conn.__aenter__()
                yield
            finally:
                for conn in held:
                    await conn.__aexit__(None, None, None)
                KIND.reset(token)

        async def answers(kind):
            token = KIND.set(kind)
            try:
                return await database.ping(timeout=1)
            finally:
                KIND.reset(token)
        try:
            for kind in ("general", "payments", "obs"):
                async with full(kind):
                    assert [await answers(k) for k in ("general", "payments", "obs")] == [
                        "unavailable" if k == kind else "ok" for k in ("general", "payments", "obs")]
            stats = database.stats()
            assert stats["general"]["max"] == 3 and stats["general"]["timeouts"] == 1
        finally:
            await database.close()
    asyncio.run(check())


def test_the_pools_for_payments_and_obs_can_be_switched_off(env, monkeypatch):
    for name, value in (("GENERAL", 4), ("PAYMENTS", 0), ("OBS", 0)):
        monkeypatch.setenv(f"HYPERCHAT_DB_POOL_{name}", str(value))
    get_settings.cache_clear()

    async def check():
        database = Database(get_settings(), split=True)
        await database.open()
        KIND.set("payments")
        try:
            assert set(database._pools) == {"general"} and await database.ping() == "ok"
        finally:
            await database.close()
    asyncio.run(check())


def test_the_agency_portal_cannot_take_the_connections_of_sign_in(portal):
    pools = portal.app_state.db._pools
    assert pools["auth"] is not pools["agency"] and (pools["auth"].max_size, pools["agency"].max_size) == (2, 2)
    auth, agency = portal.app_state.auth.repo._auth, portal.app_state.agency_auth.repo._auth
    make_user("limits-signin" + DOMAIN)

    async def hold(make, entered):
        for conn in entered:
            await conn.__aenter__()
    held = [agency() for _ in range(2)]
    portal.portal.call(hold, agency, held)
    try:
        assert login(new_browser(portal), "limits-signin" + DOMAIN).status_code == 200
    finally:
        async def release():
            for conn in held:
                await conn.__aexit__(None, None, None)
        portal.portal.call(release)
    assert auth is not agency


def test_nothing_sticks_to_a_shared_connection_after_the_payment_report(app):
    headers = signed_in(app, "limits-report" + DOMAIN, role="admin")
    sid = make_streamer("authtest-limits-report")
    for n in range(8):
        assert app.get("/api/v1/admin/payments/integrity").json()["read_only"] is True
        r = app.put(f"/api/v1/admin/creators/{sid}/soundboard", json={"enabled": n % 2 == 0}, headers=headers)
        assert r.status_code == 200, r.text


# ── the memory of refused limits ─────────────────────────────────────────────────────────────────────────────────────

def test_a_refused_key_is_not_written_again_until_its_window_ends(env):
    key, bucket = "ip:2001:db8:5:6::1", "authtest:memory"

    def stored(sql="SELECT request_count FROM public.rate_limits WHERE endpoint = %s"):
        with db() as conn:
            return conn.execute(sql, (bucket,)).fetchall()

    async def check():
        database = Database(get_settings())
        await database.open()
        repo = AuthRepository(database.connection, refusal_seconds=60)
        try:
            assert [await repo.hit_rate_limit(key, bucket, 2, 3) for _ in range(6)] == [True, True, False, False, False,
                                                                                        False]
            assert await repo.hit_rate_limit("ip:2001:db8:5:6:7::9", bucket, 2, 3) is False  # the same /64 block
            assert stored() == [(3,)]  # the refusals after the first one wrote nothing
            assert await repo.hit_rate_limit("ip:2001:db8:5:7::1", bucket, 2, 3) is True
            assert await repo.hit_rate_limit(key, bucket, 9, 3) is True  # a higher limit is another question
            await asyncio.sleep(3.1)
            assert await repo.hit_rate_limit(key, bucket, 2, 3) is True  # a new window, not a minute later
            await repo.hit_rate_limit(key, bucket, 2, 3), await repo.hit_rate_limit(key, bucket, 2, 3)
            await repo.clear_rate_limits(key, [bucket])  # as a successful sign-in does
            assert await repo.hit_rate_limit(key, bucket, 2, 3) is True
        finally:
            await database.close()
    try:
        asyncio.run(check())
    finally:
        with fixture_db() as conn:
            conn.execute("DELETE FROM public.rate_limits WHERE endpoint = %s", (bucket,))


def test_a_429_carries_the_rest_of_the_window(app):
    for _ in range(10):
        r = app.post("/api/v1/auth/password/forgot", json={"email": "nobody" + DOMAIN}, headers=ORIGIN)
    r = app.post("/api/v1/auth/password/forgot", json={"email": "nobody" + DOMAIN}, headers=ORIGIN)
    assert r.status_code == 429 and 3500 < int(r.headers["retry-after"]) <= 3600
    assert r.headers["access-control-expose-headers"] == "Retry-After"
