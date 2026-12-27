"""Gate P-12 without a database: kinds and heavy routes against the real route list, the limits, the connection budget."""

import asyncio
import re
from pathlib import Path

import pytest

from app.auth.repository import limit_key
from app.auth.tokens import sha256_hex
from app.core.config import Settings
from app.core.proxy import limit_address
from app.db.pool import KIND
from app.security import request_limits as rl
from tests.legal.test_legal_routes import _flat

DEPLOY = Path(__file__).resolve().parents[3] / "deploy"


@pytest.fixture(scope="module")
def routes():
    from app.main import create_app
    found = [(m, r.path, r.endpoint.__module__.rsplit(".", 1)[-1]) for r in _flat(create_app().routes) for m in r.methods]
    assert len(found) > 200 and {"payments", "obs", "realtime"} <= {module for *_, module in found}
    return found


def test_every_payment_and_obs_route_uses_its_own_pool(routes):
    """By router module, so a new payment or OBS route with a path kind_of does not know fails here."""
    wrong = []
    for method, path, module in routes:
        expected = {"payments": "payments", "obs": "obs", "realtime": "obs"}.get(module, "general")
        if path.startswith(("/api/v1/dashboard/", "/obs")):  # a creator managing OBS links; the player's static files
            expected = "general"
        if path == "/api/v1/realtime/config":  # no token and no session: anybody may call it, so it must not take the
            expected = "general"  # connections of live alerts (SR-C1-2)
        if rl.kind_of(re.sub(r"\{[^}]+\}", "x", path)) != expected:
            wrong.append((method, path, expected))
    assert wrong == []
    assert rl.kind_of("/api/v1/public/streamers/x") == "general"  # the donor page itself


def test_every_heavy_rule_names_a_real_route(routes):
    real = {(m, re.sub(r"\{kind\}", "profile", p)) for m, p, _ in routes}
    real = {(m, re.sub(r"\{[^}]+\}", "x", p)) for m, p in real}
    for method, pattern in rl.HEAVY:
        assert any(m == method and pattern.fullmatch(p) for m, p in real), pattern.pattern


@pytest.mark.parametrize(("address", "counted"), [
    ("203.0.113.7", "203.0.113.7"), ("2001:db8:1:2:aaaa::1", "2001:db8:1:2::/64"),
    ("2001:db8:1:2:ffff:ffff:ffff:ffff", "2001:db8:1:2::/64"), ("2001:db8:1:3::1", "2001:db8:1:3::/64"),
    ("::ffff:203.0.113.7", "203.0.113.7"), ("fe80::1%eth0", "fe80::/64"), ("unknown", "unknown"), (None, "None")])
def test_an_ipv6_client_is_counted_by_its_64_block(address, counted):
    assert limit_address(address) == counted
    assert limit_key(f"ip:{address}") == f"ip:{counted}"
    assert limit_key(f"acct:abc:ip:{address}") == f"acct:abc:ip:{counted}"


def test_other_limiter_keys_are_not_touched():
    for key in ("acct:abc", "user:1", "streamer:ip", "tg:abc", "order:HC-1", "ip", "zip:2001:db8::1"):
        assert limit_key(key) == key


def test_every_limiter_key_ends_with_its_address():
    """limit_key finds the address only at the end of a key."""
    wrong, seen = [], 0
    for path in (Path(__file__).parents[2] / "app").rglob("*.py"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if re.search(r"hit_rate_limit\(|count_rate_limit\(|_?limit\(|keys = |ip = f|for kind, key in", line):
                for key in re.findall(r'f"([^"]*\{(?:client_)?ip\b[^"]*)"', line):
                    seen += 1
                    if not re.search(r"\{(?:client_)?ip\b[^}]*\}\Z", key):
                        wrong.append((path.name, key))
    assert seen >= 15 and wrong == []


# ── the limits, around a small application that answers as the session check would ──────────────────────────────────

class Api:
    """`sessions`: token -> account, what PostgreSQL would accept. `broken`: PostgreSQL does not answer."""

    def __init__(self, enabled=True) -> None:
        self.sessions, self.broken, self.kinds, self.calls = {}, False, [], 0
        self.limits = rl.RequestLimits(self.app, enabled=enabled, session_cookie="s", agency_cookie="a")

    async def app(self, scope, receive, send):
        self.calls += 1
        self.kinds.append(KIND.get())
        token = scope.get("token")
        if self.broken:
            raise TimeoutError
        status = 200
        if token:
            digest = sha256_hex(token)
            account = self.sessions.get(token)
            rl.session_accepted(digest, account) if account else rl.session_refused(digest)
            status = 200 if account else 401
        if scope.get("inner_429"):
            rl.retry_after(scope["inner_429"])
            status = scope.get("status", 429)
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    def get(self, token=None, ip="203.0.113.1", path="/api/v1/me", method="GET", cookie="s", **extra):
        sent = []

        async def send(message):
            sent.append(message)
        scope = {"type": "http", "method": method, "path": path, "client": (ip, 0), "query_string": b"",
                 "token": token, **extra,
                 "headers": [(b"cookie", f"{cookie}={token}".encode())] if token else []}
        asyncio.run(self.limits(scope, None, send))
        return sent[0]["status"], dict(sent[0]["headers"])


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(rl.time, "monotonic", lambda: now[0])
    return now


def until_refused(call, most=5000) -> int:
    for n in range(most):
        if call()[0] == 429:
            return n
    raise AssertionError("never refused")


def test_an_account_has_its_own_limit_and_says_when_to_try_again(clock):
    api = Api()
    api.sessions = {"t1": "user:1", "t2": "user:2"}
    api.get("t1"), api.get("t2")  # the first request of each is a stranger's
    assert until_refused(lambda: api.get("t1")) == 100
    before = api.calls
    status, headers = api.get("t1")
    assert (status, headers[b"retry-after"], api.calls) == (429, b"1", before)  # nothing behind it was called
    assert api.get("t2")[0] == 200
    clock[0] += 1
    assert until_refused(lambda: api.get("t1")) == 10


def test_heavy_operations_have_a_smaller_limit_of_their_own(clock):
    api = Api()
    api.sessions = {"t": "user:1"}
    api.get("t")
    audit = "/api/v1/admin/audit"
    assert until_refused(lambda: api.get("t", path=audit)) == 10
    assert api.get("t", path=audit)[1][b"retry-after"] == b"3"
    assert api.get("t")[0] == 200


def test_strangers_cannot_use_up_what_a_signed_in_account_needs(clock):
    api = Api()
    api.sessions = {"t": "user:1"}
    api.get("t", ip="198.51.100.1")
    assert until_refused(lambda: api.get()) == 100  # one address
    many = iter(range(5000))
    n = until_refused(lambda: api.get(f"invented{next(many)}", ip=f"2001:db8:{next(many):x}::1"))
    assert n <= 200  # everybody without a known session together
    assert api.get(ip="192.0.2.9")[0] == 429
    assert [api.get("t", ip="203.0.113.1")[0] for _ in range(50)] == [200] * 50


def test_a_refused_session_leaves_the_memory_and_its_owner_keeps_the_limit(clock):
    api = Api()
    api.sessions = {"stolen": "user:1", "own": "user:1"}
    api.get("stolen"), api.get("own")
    del api.sessions["stolen"]
    assert api.get("stolen", ip="198.51.100.6")[0] == 401  # PostgreSQL decides, whatever the memory holds
    assert sha256_hex("stolen") not in api.limits.counters.sessions
    for _ in range(150):
        api.get("stolen", ip="198.51.100.6")
    assert until_refused(lambda: api.get("own")) == 100


def test_a_database_error_does_not_remove_a_session(clock):
    api = Api()
    api.sessions = {"t": "user:1"}
    api.get("t")
    api.broken = True
    with pytest.raises(TimeoutError):
        api.get("t")
    assert sha256_hex("t") in api.limits.counters.sessions


def test_the_memory_is_bounded_and_forgets(clock, monkeypatch):
    monkeypatch.setattr(rl, "SESSIONS", 3)
    api = Api()
    api.sessions = {f"t{n}": f"user:{n}" for n in range(5)}
    for n in range(5):
        api.get(f"t{n}")
    assert len(api.limits.counters.sessions) == 3
    small = rl.Buckets(1, 1, size=2)
    for key in "abc":
        small.take(key)
    assert len(small._keys) == 2
    clock[0] += rl.SESSION_SECONDS + 1
    api.limits.counters.accounts.burst = 0
    assert api.get("t4")[0] == 200  # too old: counted as a stranger until PostgreSQL accepts it again


def test_routes_with_limits_of_their_own_are_never_limited_here(clock):
    api = Api()
    for path in ("/api/v1/public/streamers/x", "/api/v1/webhooks/razorpay", "/api/v1/obs/audio/claim", "/health",
                 "/api/v1/realtime/config", "/api/v1/metrics/x"):
        assert [api.get(path=path)[0] for _ in range(150)] == [200] * 150, path


def test_off_by_default_only_the_pool_is_chosen(clock):
    assert Settings.model_fields["request_limits_enabled"].default is False
    api = Api(enabled=False)
    assert [api.get("x", path="/api/v1/webhooks/stripe")[0] for _ in range(300)] == [401] * 300
    assert set(api.kinds) == {"payments"} and KIND.get() == "general"


def test_a_429_of_the_database_limits_says_when_to_try_again_and_a_sign_in_never_does(clock):
    api = Api(enabled=False)
    assert api.get(inner_429=41.2)[1] == {b"retry-after": b"42"}
    assert api.get(inner_429=41.2, status=401)[1] == {}


def test_a_browser_can_read_the_refusal(monkeypatch):
    from app.security.cors import CorsMiddleware
    sent = []

    async def send(message):
        sent.append(message)
    limits = rl.RequestLimits(None, enabled=True, session_cookie="s", agency_cookie="a")
    limits.counters.strangers = rl.Buckets(1, 0, 1)
    app = CorsMiddleware(limits, frozenset({"https://x.test"}))
    asyncio.run(app({"type": "http", "method": "GET", "path": "/api/v1/me", "client": None,
                     "headers": [(b"origin", b"https://x.test")]}, None, send))
    headers = dict(sent[0]["headers"])
    assert sent[0]["status"] == 429 and headers[b"access-control-allow-origin"] == b"https://x.test"
    assert headers[b"access-control-expose-headers"] == b"Retry-After"


# ── connection budget (docs/operations/request-limits.md) ───────────────────────────────────────────────────────────

def test_every_role_can_hold_the_old_and_the_new_processes_at_once():
    size = {name: Settings.model_fields[name].default for name in Settings.model_fields if name.startswith("db_pool_")}
    limits = {role: int(n) for role, n in re.findall(
        r"ALTER ROLE (hyperchat_\w+)\s+(?:NOINHERIT )?CONNECTION LIMIT (\d+);",
        (DEPLOY / "postgres/roles.sql").read_text())}
    for unit in ("hyperchat-api.service", "hyperchat-prod-api.service"):
        processes = int(re.search(r"--workers (\d+)", (DEPLOY / "systemd" / unit).read_text())[1])
        api = processes * (size["db_pool_general"] + size["db_pool_payments"] + size["db_pool_obs"])
        worker, cleanup = size["db_pool_max"], 1
        assert 2 * (api + worker) + cleanup <= limits["hyperchat_app"], unit
        assert 2 * processes * (size["db_pool_auth"] + size["db_pool_agency"]) <= limits["hyperchat_auth"], unit
        # one at a time per factory: each API process one, the worker two (automatic invitation and activation)
        assert 2 * (processes + 2) <= limits["hyperchat_lifecycle"], unit
    # of PostgreSQL's 100, 3 are the superuser's; 10 stay for migrations, backup, restore check and the owner
    assert sum(limits.values()) + 10 <= 97, limits
