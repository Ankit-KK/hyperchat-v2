"""Agency portal authentication (Partner Program G02): owner accounts, owner invitations and sessions, isolated from
every other identity (PDP v2.1 CR-07..CR-11).

Isolation, by construction:
* identities: agency_accounts, never users rows. No creator, donor, admin or ClipWave code path reads them, and this
  module reads no users, sessions or partner_api_keys table to authenticate;
* session: agency_sessions with its own cookie (HYPERCHAT_AGENCY_SESSION_COOKIE_NAME, default __Host-hc_agency); the
  main session cookie means nothing here and this cookie means nothing anywhere else;
* origin: HYPERCHAT_AGENCY_ORIGINS (https://partners.hyperchat.space), disjoint from every other tier (startup
  check). Unset, the portal answers 503: it never falls back to the shared frontend origins. Every agency request
  that carries an Origin must carry an agency-tier one; writes need it plus the session's CSRF token;
* database: every write runs as hyperchat_auth, the accounts only through agency_owner_invite_accept and (0079)
  agency_password_reset_redeem;
* access (0080): one database rule, agency_portal_access(agency) -> full | restricted | none, decides sign-in, the
  session insert, every request (resolve) and the password reset. A 'restricted' principal (an agency closed not for
  cause, OD-P5) reaches only RESTRICTED_ROUTES, checked here for every agency route: a new route is closed to it by
  default;
* password reset (0079): its own links (agency_password_reset_tokens), rate-limit buckets and keys, email template and
  portal routes; it never reads users or password_reset_tokens, and the creator reset never reads agency_accounts.

No route here accepts an x-api-key (ClipWave) and no ClipWave route accepts an agency session.
"""

import asyncio
import ipaddress
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import psycopg
from fastapi import Request, Response
from psycopg.rows import dict_row

from app.auth.passwords import hash_password, validate_new_password, verify_password
from app.auth.email import render
from app.auth.service import (
    GENERIC_LOGIN_ERROR,
    RESET_EMAIL_DEADLINE_SECONDS,
    RESET_EMAIL_SLOTS,
    TOO_MANY,
    AuthError,
)
from app.auth.tokens import (
    constant_time_equal,
    csrf_token_for,
    email_throttle_key,
    new_hex_token,
    new_token,
    sha256_hex,
)
from app.security.audit import security_event
from app.security.request_limits import session_accepted, session_refused

UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
# (key kind, bucket, attempts, window seconds); counted before the password check, as app.auth.service.LOGIN_LIMITS
LOGIN_LIMITS = (("ip", "agency-auth:login", 20, 15 * 60), ("account", "agency-auth:login-account", 10, 15 * 60))
ACCEPT_LIMIT = ("agency-auth:invite-accept", 20, 3600)
# Password reset (0079): the creator reset's limits (app.auth.service), in agency buckets, so a person with both
# accounts never throttles the other one.
RESET_IP_LIMIT = ("agency-auth:reset", 10, 3600)
RESET_EMAIL_LIMIT = ("agency-auth:reset", 3, 3600)
RESET_CONFIRM_LIMIT = ("agency-auth:reset-confirm", 20, 3600)
BAD_RESET = "Invalid or expired reset link. Please request a new one."
OPEN = ("full", "restricted")  # agency_portal_access values that let an agency identity in (0080)
# OD-P5 restricted portal: the pre-termination balance and invoice submission only. (method, route path template).
RESTRICTED_ROUTES = frozenset({
    ("GET", "/api/v1/agency/auth/session"), ("POST", "/api/v1/agency/auth/logout"), ("GET", "/api/v1/agency/me"),
    ("GET", "/api/v1/agency/invoices"), ("POST", "/api/v1/agency/invoices/documents"),
    # 0151 (Q-13): its statements stay readable after a closure not for cause (the database limits the periods)
    ("GET", "/api/v1/agency/statements"), ("GET", "/api/v1/agency/statements/{report_id}"),
    ("POST", "/api/v1/agency/invoices"), ("GET", "/api/v1/agency/invoices/{invoice_id}/document"),
})
NOT_CONFIGURED = AuthError(503, "The agency portal is not configured", "agency_portal_not_configured")
BAD_INVITE = "Invalid or expired invite link"


@dataclass(frozen=True)
class AgencyPrincipal:
    session_id: str
    account_id: str
    agency_id: str
    email: str
    agency_name: str
    agency_status: str
    absolute_expires_at: datetime
    access: str = "full"  # agency_portal_access (0080): 'full' or 'restricted'


def _ip(value: str | None) -> str | None:
    try:
        return str(ipaddress.ip_address(value)) if value else None
    except ValueError:
        return None


class AgencyAuthRepository:
    """Every query runs as hyperchat_auth (`auth_factory`)."""

    def __init__(self, auth_factory, *, touch_seconds: int = 300) -> None:
        self._auth, self._touch = auth_factory, touch_seconds

    async def account_by_email(self, email: str) -> dict | None:
        async with self._auth() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT a.id::text, a.password_hash, a.is_active, g.status AS agency_status, "
                              "public.agency_portal_access(g.id) AS access "
                              "FROM public.agency_accounts a JOIN public.agencies g ON g.id = a.agency_id "
                              "WHERE a.email = %s", (email,))
            return await cur.fetchone()

    async def sign_in(self, account_id: str, verified_hash: str, new_hash: str | None, session: tuple) -> bool:
        """Under the account row lock: still active, the agency's access open (0080), the hash still the verified one;
        then the session. False: nothing was written (also when the agency closed for cause meanwhile: the session-insert
        trigger, 0070/0080, re-checks the same rule under the agency row lock)."""
        try:
            return await self._sign_in(account_id, verified_hash, new_hash, session)
        except psycopg.errors.InsufficientPrivilege:
            return False

    async def _sign_in(self, account_id: str, verified_hash: str, new_hash: str | None, session: tuple) -> bool:
        async with self._auth() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT a.password_hash = %s AND a.is_active "
                              "AND public.agency_portal_access(g.id) IN ('full', 'restricted') "
                              "FROM public.agency_accounts a JOIN public.agencies g ON g.id = a.agency_id "
                              "WHERE a.id = %s FOR UPDATE OF a", (verified_hash, account_id))
            row = await cur.fetchone()
            if not row or not row[0]:
                return False
            await cur.execute("UPDATE public.agency_accounts SET last_login_at = now(), "
                              "password_hash = COALESCE(%s, password_hash) WHERE id = %s", (new_hash, account_id))
            await self._insert_session(cur, account_id, session)
            return True

    async def accept(self, token_hash: str, password_hash: str, session: tuple) -> tuple[str, str | None]:
        async with self._auth() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT o_result, o_account_id::text FROM public.agency_owner_invite_accept(%s, %s)",
                              (token_hash, password_hash))
            result, account_id = await cur.fetchone()
            if result == "accepted":
                await self._insert_session(cur, account_id, session)
            return result, account_id

    @staticmethod
    async def _insert_session(cur, account_id: str, session: tuple) -> None:
        sid, token_hash, csrf_hash, ua_hash, ip, idle_days, absolute_days = session
        await cur.execute("""
            INSERT INTO public.agency_sessions (id, account_id, token_hash, csrf_token_hash, ua_hash, ip_address,
                                                idle_expires_at, absolute_expires_at)
            VALUES (%s, %s, %s, %s, %s, %s::inet, now() + make_interval(days => %s),
                    now() + make_interval(days => %s))
        """, (sid, account_id, token_hash, csrf_hash, ua_hash, ip, idle_days, absolute_days))

    async def resolve(self, token_hash: str, idle_days: int) -> AgencyPrincipal | None:
        """A live session of an active account whose agency's access is open (0080), decided by PostgreSQL on every
        request; slides the idle expiry at most once in `touch_seconds`. Separate statements for the reason given in
        AuthRepository.active_session: only a new read may answer after an update that changed nothing."""
        params = {"idle": idle_days, "th": token_hash, "touch": self._touch}
        live = """a.id = s.account_id AND s.token_hash = %(th)s AND s.revoked_at IS NULL
                  AND s.idle_expires_at > now() AND s.absolute_expires_at > now()
                  AND a.is_active AND public.agency_portal_access(g.id) IN ('full', 'restricted')"""
        due = "s.last_seen_at < now() - make_interval(secs => %(touch)s)"
        read = f"""
            SELECT s.id::text AS session_id, a.id::text AS account_id, g.id::text AS agency_id, a.email,
                   g.name AS agency_name, g.status AS agency_status, s.absolute_expires_at,
                   public.agency_portal_access(g.id) AS access, {due} AS due
            FROM public.agency_sessions s, public.agency_accounts a JOIN public.agencies g ON g.id = a.agency_id
            WHERE {live}"""
        async with self._auth() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(read, params)
            row = await cur.fetchone()
            if row and row["due"]:
                await cur.execute(f"""
                    UPDATE public.agency_sessions s SET last_seen_at = now(),
                           idle_expires_at = LEAST(now() + make_interval(days => %(idle)s), s.absolute_expires_at)
                    FROM public.agency_accounts a JOIN public.agencies g ON g.id = a.agency_id
                    WHERE {live} AND {due}""", params)
                await cur.execute(read, params)
                row = await cur.fetchone()
            if not row:
                return None
            row.pop("due")
            return AgencyPrincipal(**row)

    async def issue_reset(self, email: str, token_hash: str, ttl_minutes: int) -> bool:
        """A reset link for an active account (agency not closed) that still has this address; burns the older ones."""
        async with self._auth() as conn, conn.cursor() as cur:
            await cur.execute("SELECT public.agency_password_reset_issue(%s, %s, %s)", (email, token_hash, ttl_minutes))
            return (await cur.fetchone())[0] == "issued"

    async def redeem_reset(self, token_hash: str, password_hash: str) -> tuple[str, str | None, int]:
        """(result, account id, sessions revoked): one transaction in the definer (single use, every session revoked)."""
        async with self._auth() as conn, conn.cursor() as cur:
            await cur.execute("SELECT o_result, o_account_id::text, o_revoked "
                              "FROM public.agency_password_reset_redeem(%s, %s)", (token_hash, password_hash))
            return await cur.fetchone()

    async def revoke(self, session_id: str) -> None:
        async with self._auth() as conn, conn.cursor() as cur:
            await cur.execute("UPDATE public.agency_sessions SET revoked_at = now() "
                              "WHERE id = %s AND revoked_at IS NULL", (session_id,))


class AgencyAuthService:
    def __init__(self, settings, repo: AgencyAuthRepository, limiter) -> None:
        self.settings, self.repo, self.limiter = settings, repo, limiter
        self.reset_slots = asyncio.Semaphore(RESET_EMAIL_SLOTS)  # per process, as the creator reset

    @property
    def secret(self) -> str:
        if not self.settings.auth_secret:
            raise NOT_CONFIGURED
        return self.settings.auth_secret.get_secret_value()

    def csrf_token(self, session_id: str) -> str:
        return csrf_token_for(self.secret, "agency:" + session_id)  # never equal to a main session's token

    def _new_session(self, ip: str | None, user_agent: str | None) -> tuple[str, str, tuple]:
        token, session_id = new_token(32), str(uuid.uuid4())
        csrf = self.csrf_token(session_id)
        s = self.settings
        return token, csrf, (session_id, sha256_hex(token), sha256_hex(csrf),
                             sha256_hex(user_agent) if user_agent else None, _ip(ip), s.session_idle_days,
                             s.session_absolute_days)

    async def login(self, email: str, password: str, ip: str | None, user_agent: str | None) -> tuple[str, str]:
        email = (email or "").strip().lower()
        keys = {"ip": f"ip:{ip}", "account": f"agency:{sha256_hex(email_throttle_key(email))}"}
        for kind, bucket, limit, window in LOGIN_LIMITS:
            if not await self.limiter.hit_rate_limit(keys[kind], bucket, limit, window):
                security_event("agency_login_failed", reason="rate_limited", client_ip=ip)
                raise AuthError(401, GENERIC_LOGIN_ERROR, "rate_limited")
        account = await self.repo.account_by_email(email)
        stored = account["password_hash"] if account else None
        ok = await asyncio.to_thread(verify_password, password or "", stored)  # runs (dummy hash) for unknown too
        if not ok or not account or not account["is_active"] or account["access"] not in OPEN:
            security_event("agency_login_failed", reason="invalid", client_ip=ip)
            raise AuthError(401, GENERIC_LOGIN_ERROR, "invalid_credentials")
        token, csrf, row = self._new_session(ip, user_agent)
        if not await self.repo.sign_in(account["id"], stored, None, row):
            raise AuthError(401, GENERIC_LOGIN_ERROR, "invalid_credentials")
        security_event("agency_login", level=20, agency_account_id=account["id"], client_ip=ip)
        return token, csrf

    async def accept_invite(self, token: str, password: str, ip: str | None, user_agent: str | None) -> tuple[str, str]:
        err = validate_new_password(password or "", self.settings.password_min_length,
                                    self.settings.password_max_length)
        if err:
            raise AuthError(400, err, "weak_password")
        if not await self.limiter.hit_rate_limit(f"ip:{ip}", *ACCEPT_LIMIT):
            raise AuthError(429, TOO_MANY, "ip_rate_limited")
        password_hash = await asyncio.to_thread(hash_password, password)
        session_token, csrf, row = self._new_session(ip, user_agent)
        result, account_id = await self.repo.accept(sha256_hex(token or ""), password_hash, row)
        if result == "account_exists":
            security_event("agency_invite_rejected", reason="account_exists", client_ip=ip)
            raise AuthError(409, "An agency account already exists for this agency or address. Please sign in.",
                            "account_exists")
        if result != "accepted":
            security_event("agency_invite_rejected", reason=result, client_ip=ip)
            raise AuthError(400, BAD_INVITE, "bad_invite_token")
        security_event("agency_invite_accepted", level=20, agency_account_id=account_id, client_ip=ip)
        return session_token, csrf

    # ── password reset (migration 0079) ───────────────────────────────────────────────────────────────────────────
    async def request_reset(self, email: str, ip: str | None, defer, sender) -> None:
        """Always the same answer (no account enumeration): only the rate limits run on the response path, the same
        for every address; the lookup, the link and the email run in `defer` after the response (as the creator
        reset, security audit F11)."""
        email = (email or "").strip().lower()
        if not await self.limiter.hit_rate_limit(f"ip:{ip}", *RESET_IP_LIMIT):
            raise AuthError(429, TOO_MANY, "ip_rate_limited")
        if not email or not await self.limiter.hit_rate_limit(f"agency:{sha256_hex(email_throttle_key(email))}",
                                                              *RESET_EMAIL_LIMIT):
            return
        defer(self.send_reset_link, email, ip, sender)

    async def send_reset_link(self, email: str, ip: str | None, sender) -> None:
        """After the response: a link to an existing active account of an agency that is not closed. Never raises;
        logs no address, token or link. Shed when this process's slots are busy; bounded by the creator deadline."""
        if self.reset_slots.locked():  # no await between this check and the acquire below
            security_event("agency_password_reset_email_shed", level=40, reason="overloaded", client_ip=ip)
            return
        async with self.reset_slots:
            try:
                async with asyncio.timeout(RESET_EMAIL_DEADLINE_SECONDS):
                    token = new_hex_token(32)
                    if not await self.repo.issue_reset(email, sha256_hex(token), self.settings.reset_token_ttl_minutes):
                        return  # no such account, inactive, or its agency closed: nothing is sent
                    url = f"{self.settings.agency_link_url}/reset-password?token={token}"
                    await sender.send(render("agency-reset-password", email, url))
                security_event("agency_password_reset_requested", level=20, client_ip=ip)
            except Exception as exc:  # noqa: BLE001 - background work: log and stop, never propagate
                security_event("agency_password_reset_email_failed", level=40, reason=type(exc).__name__,
                               client_ip=ip)

    async def reset_password(self, token: str, new_password: str, ip: str | None) -> None:
        err = validate_new_password(new_password or "", self.settings.password_min_length,
                                    self.settings.password_max_length)
        if err:
            raise AuthError(400, err, "weak_password")
        if not await self.limiter.hit_rate_limit(f"ip:{ip}", *RESET_CONFIRM_LIMIT):
            raise AuthError(429, TOO_MANY, "ip_rate_limited")
        password_hash = await asyncio.to_thread(hash_password, new_password)  # before any row lock
        result, account_id, revoked = await self.repo.redeem_reset(sha256_hex(token or ""), password_hash)
        if result != "reset":
            security_event("agency_password_reset_rejected", reason=result, client_ip=ip)
            raise AuthError(400, BAD_RESET, "bad_reset_token")
        security_event("agency_password_reset_completed", level=20, agency_account_id=account_id, client_ip=ip,
                       reason=f"sessions_revoked:{revoked}")


# ── request plumbing ──────────────────────────────────────────────────────────────────────────────────────────────

def agency_auth(request: Request) -> AgencyAuthService:
    svc = getattr(request.app.state, "agency_auth", None)
    if svc is None or not request.app.state.settings.agency_tier:
        raise NOT_CONFIGURED
    return svc


def require_agency_origin(request: Request, *, required: bool) -> None:
    """An Origin, when present (always, for writes and sign-in), must be in the agency tier."""
    origin = request.headers.get("origin")
    if (origin or required) and origin not in request.app.state.settings.agency_tier:
        raise AuthError(403, "Request origin not allowed", "bad_origin")


async def require_agency(request: Request) -> AgencyPrincipal:
    svc = agency_auth(request)
    unsafe = request.method in UNSAFE_METHODS
    require_agency_origin(request, required=unsafe)
    token = request.cookies.get(svc.settings.agency_session_cookie_name)
    digest = sha256_hex(token) if token else None
    principal = await svc.repo.resolve(digest, svc.settings.session_idle_days) if digest else None
    if principal is None:
        session_refused(digest)
        raise AuthError(401, "Not signed in", "no_session")
    session_accepted(digest, f"agency:{principal.account_id}")
    if principal.access != "full":  # OD-P5 restricted portal: an allow-list, so a new route is closed by default
        route = request.scope.get("route")
        if (request.method, getattr(route, "path", None)) not in RESTRICTED_ROUTES:
            raise AuthError(403, "This closed agency can only view its balance and submit invoices",
                            "agency_restricted", code="agency_restricted")
    if unsafe:
        presented = request.headers.get("x-csrf-token") or ""
        if not presented or not constant_time_equal(presented, svc.csrf_token(principal.session_id)):
            raise AuthError(403, "Invalid CSRF token", "bad_csrf")
    return principal


def set_agency_cookie(response: Response, svc: AgencyAuthService, token: str) -> None:
    s = svc.settings
    response.set_cookie(s.agency_session_cookie_name, token, max_age=s.session_absolute_days * 86400, path="/",
                        secure=True, httponly=True, samesite="strict")


def clear_agency_cookie(response: Response, svc: AgencyAuthService) -> None:
    response.delete_cookie(svc.settings.agency_session_cookie_name, path="/", secure=True, httponly=True,
                           samesite="strict")


def public_principal(p: AgencyPrincipal) -> dict:
    return {"account": {"id": p.account_id, "email": p.email, "role": "owner"},
            "agency": {"id": p.agency_id, "name": p.agency_name, "status": p.agency_status, "portal_access": p.access},
            "session_expires_at": p.absolute_expires_at.astimezone(UTC).isoformat()}
