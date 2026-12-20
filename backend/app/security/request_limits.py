"""The kind of each request and, when switched on, the limits for signed-in routes (gate P-12,
docs/operations/request-limits.md).

Kind: payments, obs or general, from the path. app.db.pool gives each its own connections.

Limits (HYPERCHAT_REQUEST_LIMITS_ENABLED), only on the routes nginx serves from `location /`. The routes with limits of
their own in nginx (public, metrics, webhooks) and the OBS ones are not touched:
  * a session PostgreSQL accepted in the last minutes counts against its account, and heavy operations once more;
  * everybody else is a stranger: counted per address (IPv6 per /64) and all together, so strangers can never use up
    what a signed-in creator needs.

The memory of sessions NEVER decides whether a session is valid: PostgreSQL checks every request in every process
(AuthRepository.active_session, AgencyAuthRepository.resolve), so a revocation counts everywhere at once. The memory
only picks the limit. A session PostgreSQL refuses leaves it, and that request is counted as a stranger's instead.

shortcut: each API process counts for itself, so the real maximum is a limit times the processes; share the counters
when that is too much. Limits that must be exact (sign-in, uploads, payments) are in PostgreSQL (hit_rate_limit).
"""

import json
import math
import re
import time
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass

from starlette.requests import Request

from app.auth.tokens import sha256_hex
from app.core.proxy import limit_address
from app.db.pool import KIND
from app.security.cors import is_agency_path
from app.security.refusals import anonymous_refusal

PAYMENTS = re.compile(r"/api/v1/(?:public/donations/|webhooks/(?:razorpay|stripe)\b"
                      r"|public/streamers/[^/]+/(?:donations|payment-options)/?\Z)")
OBS = re.compile(r"/api/v1/(?:obs|realtime)/")
OWN_LIMITS = re.compile(r"/api/v1/(?:public|metrics|webhooks|obs|realtime)/")  # not limited here
_ID = r"/[^/]+"
HEAVY = tuple((method, re.compile("/api/v1" + path)) for method, path in (
    ("GET", f"/admin/agencies{_ID}/margins"), ("GET", "/admin/agency-affiliations/margin-warnings"),
    ("GET", f"/admin/agency-invoices{_ID}/document"), ("GET", "/admin/audit"),
    ("GET", "/admin/kyc/enforcement/preview"), ("GET", f"/admin/ledger/creators{_ID}/summary"),
    ("POST", "/admin/ledger/settlements/import"), ("GET", "/admin/payments/integrity"),
    ("POST", f"/admin/payouts/batches{_ID}/export"), ("POST", f"/admin/payouts/batches{_ID}/manifest"),
    ("GET", f"/admin/payouts/batches{_ID}/manifest"), ("GET", f"/agency/invoices{_ID}/document"),
    ("GET", f"/dashboard/streamers{_ID}/donations/export\\.csv"), ("GET", f"/dashboard/streamers{_ID}/donations/stats"),
    ("PUT", f"/streamers{_ID}/images/(?:profile|background)")))
SESSIONS, SESSION_SECONDS, KEYS = 20_000, 600, 10_000


def kind_of(path: str) -> str:
    return "payments" if PAYMENTS.match(path) else "obs" if OBS.match(path) else "general"


class Buckets:
    """Token buckets per key, least recently used dropped first."""

    def __init__(self, rate: float, burst: int, size: int = KEYS) -> None:
        self.rate, self.burst, self.size = rate, burst, size
        self._keys: OrderedDict[str, tuple[float, float]] = OrderedDict()

    def take(self, key: str) -> float:
        """0 when the request fits; otherwise the seconds until the next one does. A refusal takes nothing."""
        now = time.monotonic()
        tokens, at = self._keys.get(key, (self.burst, now))
        tokens = min(self.burst, tokens + (now - at) * self.rate)
        wait = 0.0 if tokens >= 1 else (1 - tokens) / self.rate
        self._keys[key] = (tokens if wait else tokens - 1, now)
        self._keys.move_to_end(key)
        if len(self._keys) > self.size:
            self._keys.popitem(last=False)
        return wait

    def give_back(self, key: str) -> None:
        if key in self._keys:
            tokens, at = self._keys[key]
            self._keys[key] = (min(self.burst, tokens + 1), at)


class _Counters:
    def __init__(self) -> None:
        self.accounts, self.heavy = Buckets(10, 100), Buckets(20 / 60, 10)
        self.addresses, self.strangers = Buckets(5, 100), Buckets(50, 200, 1)
        self.sessions: OrderedDict[str, tuple[str, float]] = OrderedDict()  # token hash -> (account, accepted at)


@dataclass
class _Request:
    counters: _Counters | None = None  # None: nothing is limited for this request
    digest: str | None = None
    address: str = ""
    account: str | None = None  # whom it was counted against; None: a stranger
    heavy: bool = False
    retry_after: float | None = None


_current: ContextVar[_Request | None] = ContextVar("hyperchat_request", default=None)


def session_accepted(digest: str, account: str) -> None:
    """PostgreSQL accepted this session just now."""
    request = _current.get()
    if request and request.counters and request.digest == digest:
        sessions = request.counters.sessions
        sessions[digest] = (account, time.monotonic())
        sessions.move_to_end(digest)
        if len(sessions) > SESSIONS:
            sessions.popitem(last=False)


def session_refused(digest: str | None) -> None:
    """PostgreSQL refused this session (never called for a database error)."""
    request = _current.get()
    if not (request and request.counters and digest and request.digest == digest):
        return
    c = request.counters
    c.sessions.pop(digest, None)
    if request.account:
        c.accounts.give_back(request.account)
        if request.heavy:
            c.heavy.give_back(request.account)
        request.account = None
        c.addresses.take(request.address)
        c.strangers.take("")


def retry_after(seconds: float) -> None:
    """A limiter refused this request for that long: sent as Retry-After if the answer is a 429."""
    request = _current.get()
    if request:
        request.retry_after = seconds


class RequestLimits:
    def __init__(self, app, *, enabled: bool, session_cookie: str, agency_cookie: str) -> None:
        self.app = app
        self.counters = _Counters() if enabled else None
        self.session_cookie, self.agency_cookie = session_cookie, agency_cookie

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path, request = scope["path"], _Request()
        if self.counters and path.startswith("/api/v1/") and not OWN_LIMITS.match(path):
            rule, wait = self._count(scope, path, request)
            if wait:
                client = scope.get("client")
                anonymous_refusal("request_limited", rule, client[0] if client else None)
                return await _refuse(send, wait)

        async def send_with_wait(message):
            if (message["type"] == "http.response.start" and message["status"] == 429
                    and request.retry_after is not None):
                message = {**message, "headers": [*message.get("headers", []), _header(request.retry_after)]}
            await send(message)

        kind, current = KIND.set(kind_of(path)), _current.set(request)
        try:
            await self.app(scope, receive, send_with_wait)
        finally:
            _current.reset(current)
            KIND.reset(kind)

    def _count(self, scope, path: str, request: _Request) -> tuple[str, float]:
        c, client = self.counters, scope.get("client")
        token = Request(scope).cookies.get(self.agency_cookie if is_agency_path(path) else self.session_cookie)
        request.counters, request.address = c, limit_address(client[0] if client else None)
        request.digest = sha256_hex(token) if token else None
        account, accepted = c.sessions.get(request.digest, (None, 0.0))
        if account and time.monotonic() - accepted < SESSION_SECONDS:
            request.account = account
            request.heavy = any(scope["method"] == m and p.fullmatch(path) for m, p in HEAVY)
            if wait := c.accounts.take(account):
                return "account", wait
            return "heavy", c.heavy.take(account) if request.heavy else 0.0
        if wait := c.addresses.take(request.address):
            return "address", wait
        return "strangers", c.strangers.take("")


def _header(seconds: float) -> tuple[bytes, bytes]:
    return b"retry-after", str(max(1, math.ceil(seconds))).encode()


async def _refuse(send, wait: float) -> None:
    body = json.dumps({"error": "Too many requests"}).encode()
    await send({"type": "http.response.start", "status": 429, "headers": [
        (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()), _header(wait)]})
    await send({"type": "http.response.body", "body": body})
