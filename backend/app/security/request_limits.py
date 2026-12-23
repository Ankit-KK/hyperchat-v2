"""The kind of each request and, when switched on, the limits for signed-in routes (gate P-12,
docs/operations/request-limits.md).

Kind: payments, obs or general, from the path. app.db.pool gives each its own connections. Only a request with an OBS
token takes one of OBS: it is checked first (app.obs.gate, always on), so invalid ones never hold what live alerts need.

Limits (HYPERCHAT_REQUEST_LIMITS_ENABLED), only on the routes nginx serves from `location /`. The routes with limits of
their own in nginx (public, metrics, webhooks) and the OBS and realtime ones are not touched by these:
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
from app.obs.gate import ObsGate
from app.security.buckets import Buckets
from app.security.cors import is_agency_path
from app.security.obs_token import get_obs_token
from app.security.refusals import anonymous_refusal

PAYMENTS = re.compile(r"/api/v1/(?:public/donations/|webhooks/(?:razorpay|stripe)\b"
                      r"|public/streamers/[^/]+/(?:donations|payment-options)/?\Z)")
PUSHER_AUTH = "/api/v1/realtime/pusher/auth"  # an overlay with a token, or a dashboard with a session
OBS = re.compile(r"/api/v1/obs/|" + PUSHER_AUTH + r"\Z")
ANONYMOUS = re.compile(r"/api/v1/(?:obs|realtime)/")  # refusals logged in a bounded number of lines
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
SESSIONS, SESSION_SECONDS = 20_000, 600


def kind_of(path: str) -> str:
    return "payments" if PAYMENTS.match(path) else "obs" if OBS.match(path) else "general"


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
    obs: tuple[ObsGate, str] | None = None  # the gate this request's token passed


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


def obs_token_refused() -> None:
    """PostgreSQL refused the OBS token the gate let through."""
    request = _current.get()
    if request and request.obs:
        gate, token = request.obs
        gate.refused(token)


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
        self.gate: ObsGate | None = None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path, request = scope["path"], _Request()
        kind = kind_of(path)
        if kind == "obs":
            caller = Request(scope)
            token = get_obs_token(caller.headers, caller.query_params)
            if token or path != PUSHER_AUTH:
                if refusal := await self._obs(scope, request, token):
                    status, reason, wait = refusal
                    client = scope.get("client")
                    anonymous_refusal("obs_request_refused", reason, client[0] if client else None)
                    return await _refuse(send, wait, status)
            else:
                kind = "general"  # a dashboard, or nobody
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

        pool, current = KIND.set(kind), _current.set(request)
        try:
            await self.app(scope, receive, send_with_wait)
        finally:
            _current.reset(current)
            KIND.reset(pool)

    async def _obs(self, scope, request: _Request, token: str):
        stores = getattr(getattr(scope.get("app"), "state", None), "security", None)
        if stores is None:
            return None  # no database: the route answers 503
        if self.gate is None or self.gate.store is not stores.obs_tokens:
            self.gate = ObsGate(stores.obs_tokens)
        client = scope.get("client")
        if refusal := await self.gate.refusal(token, limit_address(client[0] if client else None)):
            return refusal
        request.obs = self.gate, token
        return None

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


_ERRORS = {401: "Invalid or missing OBS token", 429: "Too many requests", 503: "OBS links cannot be checked right now"}


async def _refuse(send, wait: float | None, status: int = 429) -> None:
    body = json.dumps({"error": _ERRORS[status]}).encode()
    await send({"type": "http.response.start", "status": status, "headers": [
        (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
        *([] if wait is None else [_header(wait)])]})
    await send({"type": "http.response.body", "body": body})
