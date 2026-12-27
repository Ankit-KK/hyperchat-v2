"""SR-C1-2: ordinary use is never throttled by app.obs.gate, what one link or address may do in several API processes
together, and that PostgreSQL has the last word. The real application and OBS service with their own limit values; behind
them one token store and one set of counters for all processes, as PostgreSQL is. The totals are those of
docs/operations/request-limits.md."""

import asyncio
import itertools
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.obs import gate as g
from app.obs import service as s
from app.obs.queue import ClaimResult
from app.obs.service import ObsService
from app.realtime import auth as a
from app.realtime.channels import obs_channel_name, token_tag
from app.realtime.outbox import OVERLAY_SETTINGS
from app.security import buckets
from app.security.crypto import sha256_hex
from tests.security.test_obs_gate import (  # noqa: F401 (quick: a fixture for every test here)
    ATTACKER,
    AUTH,
    ELSEWHERE,
    PAUSE,
    SESSION,
    Store,
    app_gate,
    call,
    new,
    process,
    quick,
)

pytestmark = pytest.mark.anyio
ROOT = Path(__file__).parents[3]
WORKERS = 2  # both API units; a deployment runs the old and the new ones side by side for a moment
CLAIM = "/api/v1/obs/audio/claim"


class Counters:
    """The limits in PostgreSQL (rate_limits): exact, and shared by every process. No window ends during a test."""

    def __init__(self) -> None:
        self.counts = {}

    async def hit_rate_limit(self, key, bucket, limit, _window):
        count = self.counts[key, bucket] = self.counts.get((key, bucket), 0) + 1  # each request learns its own number
        await asyncio.sleep(0)
        return count <= limit


class Creator:
    """Every read of the OBS service: one active creator without a waiting alert."""
    row = {"id": "id", "slug": "creator-a", "name": "A", "status": "active", "pusher_group": 1, "user_id": None,
           **dict.fromkeys(OVERLAY_SETTINGS)}

    async def claim(self, *_):
        return ClaimResult(None, 0, None)

    async def _row(self, _):
        return self.row
    streamer = streamer_by_slug = _row

    async def _nothing(self, *_):
        return None
    top_donor = latest_alert = recent_picture = _nothing


def processes(store, count) -> list:
    limits, creator, apps = Counters(), Creator(), []
    for _ in range(count):
        app = process(store, limits)
        realtime = app.state.realtime
        realtime.repo = creator
        app.state.obs = ObsService(
            tokens=None, queue=creator, realtime=creator, apps=realtime.apps, realtime_enabled=True, public_base=None,
            limiter=limits, store=SimpleNamespace(can_sign=True))
        apps.append(app)
    return apps


def subscribe(app, link, ip, suffix="audio"):
    channel = obs_channel_name("creator-a", suffix, token_tag(sha256_hex(link)))
    return call(app, link, ip, AUTH, "POST", json={"socket_id": "1.2", "channel_name": channel})


def connect(app, link, ip) -> list:
    """What the five sources of one creator ask after a (re)connect: overlay.tsx, alerts.tsx, leaderboard.tsx, goal.tsx
    and player.js. Each reads its session; three subscribe to channels of the token, two of them re-read their state, one claims."""
    def get(path):
        return call(app, link, ip, "/api/v1/obs/" + path)
    return [*(get("session") for _ in range(5)),
            *(subscribe(app, link, ip, x) for x in ("alerts", "settings", "leaderboard", "settings", "audio")),
            get("overlay-config"), get("overlay-config"), get("leaderboard"), get("alerts/current"),
            call(app, link, ip, CLAIM, "POST")]


async def codes(requests) -> list[int]:
    return [r.status_code for r in await asyncio.gather(*requests)]


# ── 1. ordinary use is never throttled ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("count", [1, WORKERS])
async def test_one_link_may_use_up_all_its_limits_in_postgresql_at_the_same_moment(count):
    """120 simultaneous claims and, with them, everything else a link may ask for in one minute."""
    link = new()
    apps = processes(Store(link), count)
    turn = itertools.cycle(apps)

    def many(rate, request):
        return [request(next(turn)) for _ in range(rate[1])]
    got = await codes([
        *many(s.RATE_CLAIM, lambda app: call(app, link, path=CLAIM, method="POST")),
        *many(s.RATE_SESSION, lambda app: call(app, link)),
        *many(s.RATE_OVERLAY, lambda app: call(app, link, path="/api/v1/obs/overlay-config")),
        *many(a.RATE_CREDENTIAL, lambda app: subscribe(app, link, ATTACKER)),
        *many(s.RATE_PICTURE, lambda app: call(app, link, path="/api/v1/obs/donations/x/picture", method="POST"))])
    assert s.RATE_CLAIM[1] == 120 and len(got) == 270
    # 404: the picture route's answer for an unknown donation, after the gate and the limits
    assert got == [204] * 120 + [200] * 30 + [200] * 60 + [200] * 30 + [404] * 30


async def test_everybody_behind_one_address_reconnects_after_a_restart_without_a_refusal():
    """Both processes start with an empty list; 100 creators' sources, each creator with a link of their own, and a link
    made while they reconnect. 1,502 requests from one address."""
    links = [new() for _ in range(100)]
    store = Store(*links)
    apps = processes(store, WORKERS)
    turn = itertools.cycle(apps)
    storm = asyncio.gather(*(codes(connect(next(turn), link, ATTACKER)) for link in links))
    await asyncio.sleep(0)
    made = store.add(new())
    just_made = codes([call(apps[0], made), call(apps[1], made)])
    got, new_link = await asyncio.gather(storm, just_made)
    assert {code for each in got for code in each} == {200, 204}
    assert new_link == [200, 200]
    assert store.queries <= 3 * WORKERS  # the lists, not a query per link


async def test_more_than_may_wait_at_once_get_a_429_and_pass_on_their_next_try(monkeypatch):
    """The one refusal a restart can cause: over 1,000 requests with links the process does not know yet, before its
    first query has answered. Never a 401."""
    monkeypatch.setattr(g, "MAX_WAITING", 20)
    links = [new() for _ in range(50)]
    [app] = processes(Store(*links), 1)
    first = await asyncio.gather(*(call(app, link) for link in links))
    assert sorted(r.status_code for r in first) == [200] * 20 + [429] * 30
    assert {r.headers["retry-after"] for r in first if r.status_code == 429} == {"5"}
    assert set(await codes(call(app, link) for link in links)) == {200}


async def test_a_new_link_behind_an_address_that_used_up_its_failures_passes_on_its_next_try():
    store = Store()
    apps = processes(store, WORKERS)
    for app in apps:
        await codes(call(app, new()) for _ in range(60))
    made = store.add(new())
    assert await codes(call(app, made) for app in apps) == [429] * WORKERS  # each process has its own list
    await asyncio.sleep(3 * PAUSE)
    assert await codes(call(app, made) for app in apps) == [200] * WORKERS


def test_every_client_tries_again_after_a_429():
    """The recovery times of docs/obs-audio.md, from the clients' own code."""
    player = (ROOT / "backend/app/obs/static/player.js").read_text(encoding="utf-8")
    assert "schedule(r.status === 429 ? 30 : 10)" in player and "setTimeout(start, 30000)" in player
    overlay = ROOT / "frontend/apps/web"
    source = (overlay / "app/(overlay)/obs/overlay.tsx").read_text(encoding="utf-8")
    assert "SESSION_RETRY_MS = 30_000" in source and "POLL_MS = 60_000" in source
    assert "RETRY_MS = [5_000, 10_000, 30_000, 60_000]" in (overlay / "lib/pusher.ts").read_text(encoding="utf-8")


# ── 2. what several processes allow together ───────────────────────────────────────────────────────────────────────

def test_the_units_run_the_number_of_processes_the_document_counts_with():
    for unit in ("hyperchat-api.service", "hyperchat-prod-api.service"):
        text = (ROOT / "deploy/systemd" / unit).read_text(encoding="utf-8")
        assert re.findall(r"--workers (\d+)", text) == [str(WORKERS)], unit


@pytest.fixture
def still(monkeypatch):
    """The counters' clock, moved by hand."""
    now = [1000.0]
    monkeypatch.setattr(buckets, "time", SimpleNamespace(monotonic=lambda: now[0]))
    return now


def totals(count: int) -> dict:
    """The effective limits of `count` processes. Read by the tests below and compared with the document."""
    return {"link at once": g.AT_ONCE * count, "link a second": g.PER_SECOND * count,
            "wrong at once": g.FAILURES_AT_ONCE * count, "wrong a minute": round(g.FAILURES_PER_SECOND * 60) * count}


@pytest.mark.parametrize("count", [WORKERS, 2 * WORKERS])
async def test_one_links_total_is_the_limit_times_the_processes(still, count):
    link = new()
    gates = [g.ObsGate(Store(link)) for _ in range(count)]

    async def passed() -> int:
        """Until every process refuses, from many addresses: a link's limit does not depend on them."""
        n = 0
        for i, gate in enumerate(gates):
            while (refusal := await gate.refusal(link, f"10.0.{i}.{n % 250}")) is None:
                n += 1
            assert refusal[:2] == (429, "too_many_for_token") and refusal[2] <= 0.1
        return n
    assert await passed() == totals(count)["link at once"]
    still[0] += 1
    assert await passed() == totals(count)["link a second"]


@pytest.mark.parametrize("count", [WORKERS, 2 * WORKERS])
async def test_one_addresss_wrong_tokens_total_is_the_limit_times_the_processes(still, monkeypatch, count):
    monkeypatch.setattr(g, "PAUSE_SECONDS", 0.0)
    gates = [g.ObsGate(Store()) for _ in range(count)]

    async def proven() -> int:
        n = 0
        for gate in gates:
            while (refusal := await gate.refusal(new(), ATTACKER)) == g.INVALID:
                n += 1
            assert refusal[:2] == (429, "too_many_failures")
        return n
    assert await proven() == totals(count)["wrong at once"]
    still[0] += 60
    assert await proven() == totals(count)["wrong a minute"]


def test_the_document_states_these_totals():
    text = (ROOT / "docs/operations/request-limits.md").read_text(encoding="utf-8")
    table = text[text.index("### OBS links and wrong OBS tokens"):]
    for words, key in (("one usable link, at once", "link at once"), ("one usable link, a second", "link a second"),
                       ("wrong tokens of one address, at once", "wrong at once"),
                       ("wrong tokens of one address, a minute", "wrong a minute")):
        row = f"| {words} | " + " | ".join(str(totals(n)[key]) for n in (1, WORKERS, 2 * WORKERS)) + " |"
        assert row in table, row


@pytest.mark.parametrize("count", [WORKERS, 2 * WORKERS])
async def test_postgresqls_limits_are_shared_and_decide_before_the_gates(count):
    """A source that asks too often is told so by the limit that counts for all processes together: 120 claims pass, not
    120 per process, and the gate let every request through."""
    link = new()
    apps = processes(Store(link), count)
    turn = itertools.cycle(apps)
    got = await codes(call(next(turn), link, path=CLAIM, method="POST") for _ in range(150))
    assert got.count(204) == 120 and got.count(429) == 30
    counters = apps[0].state.obs.limiter.counts
    assert list(counters.values()) == [150]  # so the 30 refusals are PostgreSQL's
    assert (await call(apps[0], link)).status_code == 200  # and the link's other requests go on


# ── 3. PostgreSQL has the last word ────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("count", [WORKERS, 2 * WORKERS])
async def test_every_process_refuses_a_revoked_link_at_its_next_request(count):
    link, other = new(), new()
    store = Store(link, other)
    apps = processes(store, count)
    assert await codes(call(app, link) for app in apps) == [200] * count
    store.usable.discard(sha256_hex(link))
    digest = bytes.fromhex(sha256_hex(link))
    assert all(digest in app_gate(app).known for app in apps)  # every list still has it
    assert await codes(call(app, link, ELSEWHERE) for app in apps) == [401] * count
    assert not any(digest in app_gate(app).known for app in apps)
    assert await codes(call(app, other) for app in apps) == [200] * count


@pytest.mark.parametrize("path", [SESSION, AUTH])
async def test_a_link_in_the_list_that_postgresql_refuses_is_refused(path):
    """However it got there: the list alone never lets a request in."""
    link, store = new(), Store()
    [app] = processes(store, 1)
    await call(app, new())
    for _ in range(3):
        app_gate(app).known.add(bytes.fromhex(sha256_hex(link)))
        r = await (subscribe(app, link, ATTACKER) if path == AUTH else call(app, link, path=path))
        assert (r.status_code, r.json()) == (401, {"error": "Invalid or missing OBS token"})
        assert bytes.fromhex(sha256_hex(link)) not in app_gate(app).known
