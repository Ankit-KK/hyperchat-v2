"""SR-C1-2 (gate P-12): invalid OBS requests cost no connection of their own, a bounded number of log lines, and nothing to
a usable link. The real application, its routes and middleware; the token store, the services and PostgreSQL are fakes
that count. test_obs_gate_db.py has the store itself."""

import asyncio
import logging
import secrets
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.db.pool import KIND
from app.main import create_app
from app.obs import gate as g
from app.realtime.auth import RealtimeService
from app.realtime.channels import obs_channel_name, token_tag
from app.security import refusals
from app.security.crypto import sha256_hex
from app.security.obs_token import ObsTokenInfo

pytestmark = pytest.mark.anyio
SESSION, AUTH = "/api/v1/obs/session", "/api/v1/realtime/pusher/auth"
ATTACKER, ELSEWHERE = "203.0.113.7", "198.51.100.9"
PAUSE = 0.05
REAL_PAUSE = g.PAUSE_SECONDS  # before the fixture below shortens it


def new() -> str:
    return "obs_" + secrets.token_hex(32)


class Store:
    """public.obs_tokens. `kinds`: whose connections each call would have taken."""

    def __init__(self, *tokens) -> None:
        self.usable = {sha256_hex(t) for t in tokens}
        self.lookups, self.queries, self.kinds, self.broken, self.slow = 0, 0, [], False, 0.0

    def add(self, token: str) -> str:
        self.usable.add(sha256_hex(token))
        return token

    async def validate(self, token_hash):
        self.lookups += 1
        self.kinds.append(KIND.get())
        return ObsTokenInfo("id", "creator-a", "A") if token_hash in self.usable else None

    async def usable_hashes(self, limit):
        self.queries += 1
        self.kinds.append(KIND.get())
        if self.broken:
            raise TimeoutError
        seen = list(self.usable)[:limit]  # as a statement's snapshot: taken when it starts
        await asyncio.sleep(self.slow)
        return seen

    async def channel_scope(self, *_):
        return None


class Limiter:
    """The limits in PostgreSQL: how often each address was counted, and on whose connections."""

    def __init__(self) -> None:
        self.keys, self.kinds = [], []

    async def hit_rate_limit(self, key, *_):
        self.keys.append(key)
        self.kinds.append(KIND.get())
        return True


async def nobody(_cookie):
    return None


@pytest.fixture
def records():
    """Everything logged. The application replaces the root logger's handlers, caplog's included: call after process()."""
    kept = []

    class Keep(logging.Handler):
        def emit(self, record):
            kept.append(record)
    handler = Keep()

    def start():
        logging.getLogger().addHandler(handler)
        return kept
    yield start
    logging.getLogger().removeHandler(handler)


def process(store, limiter=None):
    """One API process."""
    app = create_app()
    app.state.security = SimpleNamespace(obs_tokens=store)

    async def session(caller):
        return {"ok": True}

    async def streamer_by_slug(slug):
        limiter.kinds.append(KIND.get())
        return {"id": "id", "slug": slug, "name": "A", "status": "active", "pusher_group": 1, "user_id": None}
    app.state.obs = SimpleNamespace(session=session)
    app.state.auth = SimpleNamespace(settings=app.state.settings, resolve=nobody)
    pusher = SimpleNamespace(key="k", secret="s", cluster="ap2")
    app.state.realtime = RealtimeService(
        enabled=True, apps=SimpleNamespace(groups=[1], resolve=lambda _: pusher),
        repo=SimpleNamespace(streamer_by_slug=streamer_by_slug), obs_tokens=store, limiter=limiter)
    return app


async def call(app, token=None, ip=ATTACKER, path=SESSION, method="GET", **kwargs):
    transport = httpx.ASGITransport(app=app, client=(ip, 1), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://api.test") as client:
        headers = {} if token is None else {"x-obs-token": token}
        return await client.request(method, path, headers=headers, **kwargs)


async def statuses(app, tokens, ip=ATTACKER, at_once=50):
    out = []
    for n in range(0, len(tokens), at_once):
        out += [r.status_code for r in await asyncio.gather(*(
            call(app, t, ip if isinstance(ip, str) else ip(n + i)) for i, t in enumerate(tokens[n:n + at_once])))]
    return out


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(g, "PAUSE_SECONDS", PAUSE)
    monkeypatch.setattr(refusals, "_hours", {})


def most_queries(seconds: float) -> int:
    return int(seconds / PAUSE) + 2


# ── the attack ─────────────────────────────────────────────────────────────────────────────────────────────────────

async def test_wrong_tokens_from_one_address_get_429_without_a_lookup_each():
    store = Store(new())
    app, started = process(store), time.monotonic()
    got = await statuses(app, [new() for _ in range(1000)])
    # the first 50 come together and wait for one answer; after it the address has no failures left
    assert got.count(401) <= 50 + 1 and got.count(401) + got.count(429) == 1000
    assert store.lookups == 0 and store.queries <= most_queries(time.monotonic() - started)
    refused = await call(app, new())
    assert (refused.status_code, refused.json(), refused.headers["retry-after"]) == (
        429, {"error": "Too many requests"}, "5")
    assert "no-store" in refused.headers["cache-control"]


async def test_wrong_tokens_from_a_thousand_addresses_cost_no_more():
    store = Store(new())
    app, started = process(store), time.monotonic()
    got = await statuses(app, [new() for _ in range(1000)], ip=lambda n: f"10.0.{n // 250}.{n % 250 + 1}")
    assert set(got) == {401}
    assert store.lookups == 0 and store.queries <= most_queries(time.monotonic() - started) < 1000


@pytest.mark.parametrize(("takes", "apart"), [(0.0, 1.0), (0.08, 1.6), (3.0, 2.0)])
async def test_two_queries_are_never_closer_than_the_pause(monkeypatch, takes, apart):
    """What makes "at most one query a second" true. The tests on the real clock do not notice a missing pause on every
    machine (SEC2). This clock moves only when the gate sleeps or a query takes time; a longer query is followed by a
    longer pause."""
    now, began, ended = [1000.0], [], []

    async def sleep(seconds):
        now[0] += seconds
        await asyncio.sleep(0)

    class Clocked(Store):
        async def usable_hashes(self, limit):
            began.append(now[0])
            now[0] += takes
            ended.append(now[0])
            return await super().usable_hashes(limit)
    monkeypatch.setattr(g, "PAUSE_SECONDS", REAL_PAUSE)
    monkeypatch.setattr(g, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(g, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": sleep}))
    gate = g.ObsGate(Clocked())
    for n in range(50):  # each waits for a query of its own: nothing is shared here
        assert await gate.refusal(new(), f"10.0.0.{n}") == g.INVALID
    assert len(began) == 50
    pauses = [start - end for end, start in zip(ended, began[1:])]
    assert min(pauses) == pytest.approx(apart) == max(pauses)
    assert len(began) <= now[0] - 1000 + 1  # at most one a second


async def test_more_requests_than_may_wait_are_told_to_try_again(monkeypatch):
    monkeypatch.setattr(g, "MAX_WAITING", 5)
    store = Store()
    store.slow = 0.2
    got = await statuses(process(store), [new() for _ in range(40)], ip=lambda n: f"10.0.0.{n + 1}")
    assert sorted(got) == [401] * 5 + [429] * 35


@pytest.mark.parametrize("token", [None, "", "wrong-1", "x" * 15, "x" * 201, "obs_" + "0" * 63 + ".",
                                   "obs_" + "0" * 64 + "\n", "x" * 4000])
async def test_a_missing_or_malformed_token_never_reaches_the_database(token):
    store = Store()
    app = process(store)
    by_query = await call(app, path=SESSION, params={} if token is None else {"token": token})
    assert (by_query.status_code, by_query.json()) == (401, {"error": "Invalid or missing OBS token"})
    if token and "\n" not in token:
        assert (await call(app, token)).status_code == 401
        assert (await call(app, token, path=AUTH, method="POST")).status_code == 401
    assert store.kinds == []


# ── usable links meanwhile ─────────────────────────────────────────────────────────────────────────────────────────

async def test_a_usable_link_is_served_from_the_attacking_address_and_from_another():
    good = new()
    app = process(Store(good))

    async def valid(ip):
        return [(await call(app, good, ip)).status_code for _ in range(40)]  # 80: one link has a limit
    attack, same, other = await asyncio.gather(statuses(app, [new() for _ in range(600)]), valid(ATTACKER),
                                               valid(ELSEWHERE))
    assert attack.count(429) > 500 and same == other == [200] * 40


@pytest.mark.parametrize("link", ["obs_" + "a" * 32, "authtest-obs-" + "Az09_-" * 5, "x" * 16, "x" * 200])
async def test_a_usable_link_of_any_shape_the_player_accepts_is_served(link):
    """CI run 51054049056: the gate took new_token's shape for the only one and refused links PostgreSQL accepts."""
    app = process(Store(link))
    assert (await call(app, link)).status_code == 200
    assert (await call(app, params={"token": link})).status_code == 200


def test_the_shape_is_the_players():
    player = (Path(g.__file__).parent / "static" / "player.js").read_text(encoding="utf-8")
    assert "/^" + g.TOKEN.pattern.removesuffix("\\Z") + "$/" in player


async def test_a_link_made_during_the_attack_gets_at_most_one_429_and_no_401():
    store = Store()
    app = process(store)
    await statuses(app, [new() for _ in range(60)])
    link, got = store.add(new()), []
    while 200 not in got and len(got) < 3:
        got.append((await call(app, link)).status_code)
        await asyncio.sleep(2 * PAUSE)
    assert got in ([200], [429, 200])
    assert (await call(app, store.add(new()), ELSEWHERE)).status_code == 200  # an address without failures: at once


async def test_a_query_that_began_before_a_link_was_made_never_refuses_it(monkeypatch):
    monkeypatch.setattr(g, "MAX_PAUSE_SECONDS", PAUSE)
    store = Store()
    store.slow = 0.2
    app = process(store)
    older = asyncio.create_task(call(app, new()))
    await asyncio.sleep(0.1)
    assert store.queries == 1  # running, and it cannot see the next line
    link = store.add(new())
    assert (await call(app, link)).status_code == 200
    assert (await older).status_code == 401 and store.queries == 2


async def test_one_link_used_without_end_takes_nothing_from_the_others():
    leaked, good = new(), new()
    store = Store(leaked, good)
    app = process(store)
    got = await statuses(app, [leaked] * 800, ip=lambda n: f"10.0.0.{n % 250 + 1}")
    assert g.AT_ONCE <= got.count(200) <= g.AT_ONCE + 200 and got.count(200) + got.count(429) == 800
    assert store.lookups == got.count(200)  # a refused one asked nothing
    assert int((await call(app, leaked)).headers.get("retry-after", 1)) == 1
    assert (await call(app, good)).status_code == 200


def test_the_limit_of_one_link_is_above_everything_its_sources_may_do_today():
    from app.obs import service
    from app.realtime import auth
    each = (service.RATE_CLAIM, service.RATE_SESSION, service.RATE_OVERLAY, service.RATE_PICTURE, auth.RATE_CREDENTIAL)
    assert sum(limit / window for _, limit, window in each) <= g.PER_SECOND / 2
    assert sum(limit for _, limit, _ in each) <= g.AT_ONCE  # each window may be used up at once


async def test_after_a_restart_one_query_serves_every_source():
    links = [new() for _ in range(50)]
    store = Store(*links)
    assert set(await statuses(process(store), links)) == {200} and store.queries == 1


async def test_a_revoked_link_stops_with_its_next_request_although_it_is_in_the_list():
    link = new()
    store = Store(link)
    app = process(store)
    assert (await call(app, link)).status_code == 200
    store.usable.clear()
    assert (await call(app, link)).status_code == 401
    lookups = store.lookups
    assert (await call(app, link)).status_code == 401 and store.lookups == lookups  # it has left the list


async def test_while_the_links_cannot_be_read_nobody_is_told_that_a_link_is_wrong():
    known, unknown = new(), new()
    store = Store(known)
    app = process(store)
    assert (await call(app, known)).status_code == 200
    store.broken = True
    store.add(unknown)
    for _ in range(g.FAILURES_AT_ONCE + 5):  # nor does it use up the address's failures
        r = await call(app, unknown)
        assert (r.status_code, r.headers["retry-after"]) == (503, "5")
        assert (await call(app, known)).status_code == 200
    store.broken = False
    assert (await call(app, unknown)).status_code == 200


def test_a_waiting_request_outlasts_the_longest_pause():
    assert g.WAIT_SECONDS >= g.MAX_PAUSE_SECONDS + 2


async def test_a_database_that_does_not_answer_ends_the_wait(monkeypatch):
    monkeypatch.setattr(g, "WAIT_SECONDS", 0.1)
    store = Store()
    store.slow = 1.0
    assert (await call(process(store), new())).status_code == 503


async def test_two_processes_keep_their_own_lists_and_postgresql_decides_for_both():
    link = new()
    store = Store(link)
    one, two = process(store), process(store)
    await statuses(one, [new() for _ in range(60)])
    assert [(await call(app, link)).status_code for app in (one, two)] == [200, 200] and store.queries >= 2
    assert (await call(two, new())).status_code == 401  # the failures counted by the other process are its own
    later = store.add(new())
    assert [(await call(app, later, ELSEWHERE)).status_code for app in (one, two)] == [200, 200]
    store.usable.discard(sha256_hex(link))
    assert [(await call(app, link)).status_code for app in (one, two)] == [401, 401]


async def test_more_links_than_the_list_holds_all_keep_working(monkeypatch, records):
    monkeypatch.setattr(g, "MAX_KNOWN", 3)
    links = [new() for _ in range(30)]
    store = Store(*links)
    app = process(store)
    logged = records()
    assert set(await statuses(app, links)) == {200}
    assert (await call(app, new())).status_code == 401  # by PostgreSQL's own check
    assert len(app_gate(app).known) == 3
    assert [r.levelname for r in logged if "than the gate holds" in r.getMessage()] == ["ERROR"]  # once
    store.usable = {sha256_hex(links[0])}
    await call(app, new())
    await asyncio.sleep(2 * PAUSE)
    assert app_gate(app).complete


def app_gate(app):
    layer = app.middleware_stack
    while not hasattr(layer, "gate"):
        layer = layer.app
    return layer.gate


async def test_only_hashes_are_kept():
    link = new()
    app = process(Store(link))
    await call(app, link)
    await call(app, new())
    kept = app_gate(app)
    assert kept.known == {bytes.fromhex(sha256_hex(link))} and link not in repr(vars(kept))


# ── connections and logs ───────────────────────────────────────────────────────────────────────────────────────────

async def test_an_anonymous_request_never_takes_a_connection_of_live_alerts():
    store, limiter = Store(), Limiter()
    app = process(store, limiter)
    assert (await call(app, path="/api/v1/realtime/config", params={"streamer": "creator-a"})).status_code == 200
    body = {"socket_id": "1.2", "channel_name": "private-creator-a-dashboard"}
    assert (await call(app, path=AUTH, method="POST", json=body)).status_code == 401
    assert set(limiter.kinds) == {"general"} and store.kinds == []
    await statuses(app, [new() for _ in range(5)])
    assert set(store.kinds) == {"obs"} and store.lookups == 0  # the shared query only


async def test_a_hundred_overlays_behind_one_address_reconnect_together():
    links, limiter = [new() for _ in range(100)], Limiter()
    app = process(Store(*links), limiter)

    async def subscribe(token):
        channel = obs_channel_name("creator-a", "audio", token_tag(sha256_hex(token)))
        return (await call(app, token, path=AUTH, method="POST",
                           json={"socket_id": "1.2", "channel_name": channel})).status_code
    assert set(await asyncio.gather(*map(subscribe, links))) == {200}
    assert len(limiter.keys) == 100 and not [k for k in limiter.keys if k.startswith("ip:")]  # one limit per token


async def test_ten_thousand_refusals_write_a_bounded_number_of_lines_and_no_token(records):
    app, tokens = process(Store(new())), [new() for _ in range(9_000)]
    logged = records()
    await statuses(app, tokens, ip=lambda n: f"10.{n % 3}.{n // 250 % 250}.{n % 250 + 1}", at_once=300)
    await statuses(app, ["wrong"] * 1_000, at_once=300)
    lines = [r for r in logged if hasattr(r, "security_event") or r.name == "hyperchat.access"]
    reasons = {r.reason for r in lines}
    assert "invalid_token" in reasons and reasons <= {"invalid_token", "too_many_failures", "too_many_waiting"}
    assert len(lines) <= len(reasons) * (refusals.SOURCES * refusals.LINES + 5)
    assert not [r for r in lines if r.name == "hyperchat.access"]
    assert "obs_" not in "".join(str(vars(r)) for r in lines).replace("obs_request_refused", "")


async def test_the_other_refusals_of_these_routes_are_bounded_too(records):
    app = process(Store(), Limiter())
    logged = records()
    for _ in range(200):
        assert (await call(app, path=AUTH, method="POST", content=b"{")).status_code == 400
    events = [r for r in logged if getattr(r, "security_event", None) == "request_rejected"]
    assert 0 < len(events) <= refusals.LINES + 5
