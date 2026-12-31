"""Authentication use-cases. Routers stay thin; every rule lives here."""

import asyncio
import ipaddress
import uuid
from dataclasses import dataclass

import psycopg

from app.auth.email import EmailSender, render, sender_from_settings
from app.auth.google import GoogleAuthError, GoogleOAuth
from app.auth.passwords import hash_password, needs_rehash, validate_new_password, verify_password
from app.auth.repository import (
    ACCOUNT_CHANGED,
    NEEDS_EMAIL_PROOF,
    AuthRepository,
    GoogleLinkRefused,
    InviteAccountDisabled,
    InviteConflict,
    InviteCreatorClaimed,
    InviteNotApplicable,
    InviteUsernameTaken,
    Session,
    User,
)
from app.auth.tokens import csrf_token_for, email_throttle_key, new_hex_token, new_token, sha256_hex
from app.core.config import Settings
from app.security.audit import security_event
from app.security.request_limits import session_accepted, session_refused
from app.stepup.grants import Grant

# Security audit F2: every failed sign-in, including a throttled one, gets this one answer (status 401), so a response
# never tells whether the account exists, the password was right, or a limit was hit.
GENERIC_LOGIN_ERROR = "Invalid email or password, or too many attempts. Please try again later."
TOO_MANY = "Too many attempts. Please try again later."
SIGN_OUT_WAITED = ("You are still signed in, because another action of yours had not finished. Please try again in a "
                   "moment.")
CHANGE_WAITED = ("Nothing was changed, because another action on the same account or creator had not finished. Please "
                 "try again in a moment.")
# Security audit F2: layered sign-in throttling. (key, bucket, attempts, window seconds).
# Every attempt is counted BEFORE the password check (atomic upsert in rate_limits), so concurrent requests cannot
# exceed a limit and a throttled request reveals nothing about the password. "account_ip" = the normalized email at
# one client IP: a failure from one IP never throttles the same account from another IP. "account" (security audit
# run-5, NV5-2) = the normalized email alone, whatever the address: a client that can choose its address (a forged
# X-Forwarded-For, or many real addresses) still gets at most 20 guesses per account per 15 minutes. The price is a
# bounded lockout: past 20 attempts in a window the account itself waits out the window, with the same generic answer.
# The account buckets are cleared by a successful sign-in; all windows expire on their own (the daily cleanup deletes
# the rows).
LOGIN_LIMITS = (
    ("ip", "auth:login", 20, 15 * 60),
    ("ip", "auth:login-day", 100, 24 * 3600),
    ("account_ip", "auth:login-account", 5, 15 * 60),
    ("account_ip", "auth:login-account-day", 15, 24 * 3600),
    ("account", "auth:login-account-all", 20, 15 * 60),
)
PASSWORD_CHANGE_LIMIT = (5, 3600)  # current-password verifications per user per hour (security audit F3)
# Reset-email work after the response (security audit F11 follow-up). Each API process runs at most RESET_EMAIL_SLOTS
# at once and sheds the rest instead of queueing them, so memory and provider calls stay bounded; with the fixed
# `--workers 2` of the systemd units that is at most 2 x 4 per environment (tests/test_deploy_production.py pins
# it). Each one ends within RESET_EMAIL_DEADLINE_SECONDS (lookup, token, send), inside the units' TimeoutStopSec=20,
# so a restart lets in-flight sends finish or time out instead of killing them midway.
RESET_EMAIL_SLOTS = 4
# Email verification (migration 0051, owner 2026-11-29): links work once and expire in 1 hour, like reset links.
EMAIL_TOKEN_TTL_MINUTES = 60
VERIFY_IP_LIMIT = ("auth:verify-email", 10, 3600)  # resend / sign-in-triggered sends per client address per hour
VERIFY_ACCOUNT_LIMIT = ("auth:verify-email", 3, 3600)  # per account (the #200 email fold) per hour
VERIFY_CONFIRM_LIMIT = ("auth:verify-confirm", 20, 3600)  # link redemptions per client address per hour
ADMIN_SITE_ONLY = "Administrators sign in on the admin site."
CHECK_EMAIL = "Check your email: we sent you a link to confirm your address. Open it, then sign in again."
INVITER_NOT_SIGNED_IN = "an invitation names an administrator who is signed in"  # migration 0137's trigger
BAD_VERIFY_LINK = "This confirmation link is invalid or has expired. Sign in again to get a new one."
RESET_EMAIL_DEADLINE_SECONDS = 15.0


class AuthError(Exception):
    def __init__(self, status: int, error: str, reason: str, code: str | None = None) -> None:
        super().__init__(reason)
        self.status, self.error, self.reason = status, error, reason
        self.code = code  # a machine-readable code for the frontend (email verification only); None = no code field

    def body(self) -> dict:
        return {"error": self.error} if self.code is None else {"error": self.error, "code": self.code}


class AdminGoogleNotLinked(AuthError):
    """S2: an administrator's Google account is not linked and never links itself. Nothing is recorded: a link is made
    only by the operator, who verifies the Google account independently of the API (app.stepup.operator link-google)."""

    def __init__(self) -> None:
        super().__init__(403, "Administrators sign in with their password and passkey; ask the operator to link "
                              "this Google account", "admin_google_not_linked")


@dataclass(frozen=True)
class IssuedSession:
    token: str
    csrf_token: str
    session: Session


async def _verify(password: str, stored_hash: str | None) -> bool:
    """Argon2 / bcrypt (~50 ms) in the default thread pool (bounded), so the event loop keeps serving other requests
    while a password is checked (security audit F9)."""
    return await asyncio.to_thread(verify_password, password, stored_hash)


async def _hash(password: str) -> str:
    return await asyncio.to_thread(hash_password, password)


def _valid_ip(ip: str | None) -> str | None:
    try:
        return str(ipaddress.ip_address(ip)) if ip else None
    except ValueError:
        return None


def public_user(user: User) -> dict:
    return {"id": user.id, "email": user.email, "username": user.username, "role": user.role,
            "streamer_id": user.streamer_id}


class AuthService:
    def __init__(self, settings: Settings, repo: AuthRepository, sender: EmailSender,
                 google: GoogleOAuth | None) -> None:
        self.settings, self.repo, self.sender, self.google = settings, repo, sender, google
        self.reset_slots = asyncio.Semaphore(RESET_EMAIL_SLOTS)  # per process; see RESET_EMAIL_SLOTS

    @classmethod
    def from_settings(cls, settings: Settings, repo: AuthRepository) -> "AuthService":
        sender = sender_from_settings(settings)
        google = None
        if settings.google_enabled:
            google = GoogleOAuth(settings.google_client_id, settings.google_client_secret.get_secret_value(),
                                 settings.google_redirect_uri)
        return cls(settings, repo, sender, google)

    # ── secrets / origins ──────────────────────────────────────────────────
    @property
    def secret(self) -> str:
        if not self.settings.auth_secret:
            raise AuthError(503, "Authentication is not configured", "auth_secret_missing")
        return self.settings.auth_secret.get_secret_value()

    def origin_allowed(self, origin: str | None) -> bool:
        """Pre-session checks (login, invite acceptance): the auth/dashboard hosts and the admin host's own login."""
        return bool(origin) and origin in self.settings.session_tier | self.settings.admin_tier

    def csrf_token(self, session: Session) -> str:
        return csrf_token_for(self.secret, session.id)

    # ── sessions ───────────────────────────────────────────────────────────
    def _new_session(self, user_id: str | None, ip: str | None, user_agent: str | None) -> tuple[str, str, tuple]:
        """(token, csrf token, the session row's insert parameters); nothing is stored yet. `user_id` is None only for
        invite acceptance, where the repository fills in the accepted account's id."""
        token, session_id = new_token(32), str(uuid.uuid4())
        csrf = csrf_token_for(self.secret, session_id)
        s = self.settings
        return token, csrf, (session_id, user_id, sha256_hex(token), sha256_hex(csrf),
                             sha256_hex(user_agent) if user_agent else None, _valid_ip(ip), s.session_idle_days,
                             s.session_absolute_days, s.admin_session_idle_hours, s.admin_session_absolute_hours)

    async def issue_session(self, user: User, ip: str | None, user_agent: str | None) -> IssuedSession:
        """A session outside any sign-in flow (tests and tooling). Password sign-in, Google sign-in and invite
        acceptance insert theirs under the user-row lock (AuthRepository.password_sign_in / google_sign_in /
        accept_invite, security audit F10)."""
        token, csrf, row = self._new_session(user.id, ip, user_agent)
        return IssuedSession(token=token, csrf_token=csrf, session=await self.repo.create_session(*row))

    async def resolve(self, token: str | None) -> tuple[Session, User] | None:
        if not token:
            return None
        s, digest = self.settings, sha256_hex(token)
        session = await self.repo.active_session(digest, s.session_idle_days, s.admin_session_idle_hours,
                                                 s.admin_session_absolute_hours)
        if session is None:
            session_refused(digest)
            return None
        user = await self.repo.user_by_id(session.user_id)
        if user is None or not user.is_active:
            session_refused(digest)
            await self.repo.revoke_session(session.id)
            return None
        session_accepted(digest, f"user:{user.id}")
        return session, user

    # ── login ──────────────────────────────────────────────────────────────
    async def login(self, email: str, password: str, ip: str | None, user_agent: str | None,
                    origin: str | None = None) -> tuple[User, IssuedSession]:
        email = (email or "").strip()
        account = f"acct:{sha256_hex(email_throttle_key(email))}"
        keys = {"ip": f"ip:{ip}", "account_ip": f"{account}:ip:{ip}", "account": account}

        async def over(kind: str) -> list[str]:  # every bucket of this kind is counted, none skipped
            return [bucket for k, bucket, limit, window in LOGIN_LIMITS if k == kind
                    and not await self.repo.hit_rate_limit(keys[kind], bucket, limit, window)]
        if exceeded := await over("ip"):
            # Security audit F9: no password hashing once the IP is over its limit, so one client cannot make the
            # server hash without bound. Same answer as every failure; only the latency differs, and that tells
            # nothing about the account (the IP buckets are the same whatever account is tried). Accepted 2026-10-11.
            security_event("login_rate_limited", reason=exceeded[0], client_ip=ip)
            raise AuthError(401, GENERIC_LOGIN_ERROR, "rate_limited")
        if exceeded := await over("account_ip") + await over("account"):
            await _verify(password or "", None)  # account-specific throttling must cost what a real attempt costs
            security_event("login_rate_limited", reason=exceeded[0], client_ip=ip)
            raise AuthError(401, GENERIC_LOGIN_ERROR, "rate_limited")
        user = await self.repo.user_by_email(email) if email else None
        ok = await _verify(password or "", user.password_hash if user else None)
        if not user or not user.is_active or not ok:
            security_event("login_rejected", reason="bad_credentials" if user else "unknown_account",
                           user_id=user.id if user else None, client_ip=ip)
            raise AuthError(401, GENERIC_LOGIN_ERROR, "bad_credentials")
        if user.role == "admin" and self.settings.admin_tier_enforced and origin not in self.settings.admin_tier:
            # B9: an admin session issued on the auth or dashboard host would be hidden there (treated as signed out)
            # and that page could not end it either, so none is created. Only after the right password.
            security_event("login_rejected", reason="admin_off_admin_origin", user_id=user.id, client_ip=ip)
            raise AuthError(403, ADMIN_SITE_ONLY, "admin_off_admin_origin")
        if user.legacy and user.email_verified_at is None and user.role != "admin":
            # 0051, owner "Verify on first sign-in": an imported account proves its address before its first session.
            # Only after the right password, so it tells nothing to someone who does not have it.
            await self._send_verification(user, ip)
            raise AuthError(403, CHECK_EMAIL, "email_verification_sent", code="email_verification_sent")
        new_hash = await _hash(password) if needs_rehash(user.password_hash) else None  # Argon2 before the lock
        token, csrf, row = self._new_session(user.id, ip, user_agent)
        session = await self.repo.password_sign_in(user.id, user.password_hash, new_hash, row)
        if session == NEEDS_EMAIL_PROOF:  # proof cleared (a D11 correction) after the read above: the gate, again
            await self._send_verification(user, ip)  # create_email_token refuses if the address changed
            raise AuthError(403, CHECK_EMAIL, "email_verification_sent", code="email_verification_sent")
        if session is None:
            # The password was reset or changed (or the account deactivated) after it was verified: no session.
            security_event("login_rejected", reason="password_changed_meanwhile", user_id=user.id, client_ip=ip)
            raise AuthError(401, GENERIC_LOGIN_ERROR, "bad_credentials")
        for kind in ("account_ip", "account"):
            await self.repo.clear_rate_limits(keys[kind], [b for k, b, _, _ in LOGIN_LIMITS if k == kind])
        issued = IssuedSession(token=token, csrf_token=csrf, session=session)
        security_event("login_succeeded", level=20, reason="password", user_id=user.id, client_ip=ip)
        return user, issued

    async def _sign_out(self, work):
        """An action of the same person holds their session until it is finished (migration 0140). A sign-out that waited
        too long for it ended nothing and says so; the route then keeps the cookie."""
        try:
            return await work
        except psycopg.errors.QueryCanceled:
            raise AuthError(503, SIGN_OUT_WAITED, "sign_out_waited") from None

    async def logout(self, session: Session) -> None:
        await self._sign_out(self.repo.revoke_session(session.id))

    async def logout_all(self, user: User) -> int:
        return await self._sign_out(self.repo.revoke_all_sessions(user.id))

    # ── password reset / change ────────────────────────────────────────────
    async def request_reset(self, email: str, ip: str | None, defer) -> None:
        """Always succeeds from the caller's point of view (no account enumeration). Security audit F11: the
        response path only applies the rate limits, which are the same for every email; the account lookup, the
        token and the email happen in `defer` (the route's BackgroundTasks.add_task), after the response is sent,
        so the response time no longer depends on whether the account exists."""
        email = (email or "").strip()
        if not await self.repo.hit_rate_limit(f"ip:{ip}", "auth:reset", 10, 3600):
            raise AuthError(429, TOO_MANY, "ip_rate_limited")
        if not email or not await self.repo.hit_rate_limit(f"email:{sha256_hex(email_throttle_key(email))}",
                                                           "auth:reset", 3, 3600):
            return
        defer(self.send_reset_link, email, ip)

    async def send_reset_link(self, email: str, ip: str | None) -> None:
        """After the response: create the token and send the link to an existing active account. Never raises (there
        is no caller left to tell); a failure is logged without the email address, token or link. Bounded: when all
        of this process's slots are busy the request is shed (nothing looked up, no token, nothing sent; the caller
        already had the generic 202 and may ask again), and each run ends within RESET_EMAIL_DEADLINE_SECONDS."""
        if self.reset_slots.locked():  # no await between this check and the acquire below: no other task can interleave
            security_event("password_reset_email_shed", level=40, reason="overloaded", client_ip=ip)
            return
        async with self.reset_slots:
            user = None
            try:
                async with asyncio.timeout(RESET_EMAIL_DEADLINE_SECONDS):
                    user = await self.repo.user_by_email(email)
                    if not user or not user.is_active:
                        return
                    token = new_hex_token(32)
                    if not await self.repo.create_reset_token(user.id, user.email, sha256_hex(token),
                                                              self.settings.reset_token_ttl_minutes):
                        return  # deactivated, deleted or its address corrected (D11) since the read: no link
                    url = f"{self.settings.auth_link_url}/reset-password?token={token}"
                    await self.sender.send(render("reset-password", user.email, url))
                security_event("password_reset_requested", level=20, user_id=user.id, client_ip=ip)
            except Exception as exc:  # noqa: BLE001 - background work: log and stop, never propagate
                security_event("password_reset_email_failed", level=40, reason=type(exc).__name__,
                               user_id=user.id if user else None, client_ip=ip)

    # ── email verification (migration 0051) ────────────────────────────────
    async def _send_verification(self, user: User, ip: str | None) -> bool:
        """A new verification link to an unverified account, within the per-account hourly limit. Never raises: a
        refusal or failure is an audit event (no address, token or link) and the caller answers the same way."""
        key = f"email:{sha256_hex(email_throttle_key(user.email))}"
        if not await self.repo.hit_rate_limit(key, *VERIFY_ACCOUNT_LIMIT):
            security_event("email_verification_not_sent", reason="account_rate_limited", user_id=user.id, client_ip=ip)
            return False
        try:
            async with asyncio.timeout(RESET_EMAIL_DEADLINE_SECONDS):
                token = new_hex_token(32)
                if not await self.repo.create_email_token(user.id, user.email, sha256_hex(token),
                                                          EMAIL_TOKEN_TTL_MINUTES):
                    return False  # verified, deactivated, deleted or its address corrected (D11) meanwhile
                await self.sender.send(render("verify-email", user.email,
                                              f"{self.settings.auth_link_url}/verify-email?token={token}"))
        except Exception as exc:  # noqa: BLE001 - the answer never depends on the mail provider
            security_event("email_verification_failed", level=40, reason=type(exc).__name__, user_id=user.id,
                           client_ip=ip)
            return False
        security_event("email_verification_sent", level=20, user_id=user.id, client_ip=ip)
        return True

    async def resend_verification(self, email: str, ip: str | None, defer) -> None:
        """POST /auth/email/resend: always the same answer (no enumeration). The per-address limit is applied on the
        response path, the lookup and the send after it (`defer`), as for password resets."""
        if not await self.repo.hit_rate_limit(f"ip:{ip}", *VERIFY_IP_LIMIT):
            raise AuthError(429, TOO_MANY, "ip_rate_limited")
        if (email or "").strip():
            defer(self._resend_after_response, email.strip(), ip)

    async def _resend_after_response(self, email: str, ip: str | None) -> None:
        try:
            user = await self.repo.user_by_email(email)
            if user and user.is_active and user.email_verified_at is None:
                await self._send_verification(user, ip)
        except Exception as exc:  # noqa: BLE001 - background work: log and stop
            security_event("email_verification_failed", level=40, reason=type(exc).__name__, client_ip=ip)

    async def verify_email(self, token: str, ip: str | None) -> None:
        """POST /auth/email/verify: redeem a link (single use, 1 hour). The next sign-in then proceeds."""
        if not await self.repo.hit_rate_limit(f"ip:{ip}", *VERIFY_CONFIRM_LIMIT):
            raise AuthError(429, TOO_MANY, "ip_rate_limited")
        outcome, user_id = await self.repo.verify_email(sha256_hex(token or ""))
        if outcome == "verified":
            security_event("email_verified", level=20, reason="link", user_id=user_id, client_ip=ip)
            return
        if outcome == "expired":
            security_event("email_verification_expired", level=20, user_id=user_id, client_ip=ip)
        raise AuthError(400, BAD_VERIFY_LINK, "bad_verification_token", code="email_not_verified")

    async def reset_password(self, token: str, new_password: str, ip: str | None) -> None:
        self._check_new_password(new_password)
        if not await self.repo.hit_rate_limit(f"ip:{ip}", "auth:reset-confirm", 20, 3600):
            raise AuthError(429, TOO_MANY, "ip_rate_limited")
        new_hash = await _hash(new_password)  # before any row lock (security audit F10)
        done = await self.repo.reset_password(sha256_hex(token or ""), new_hash)  # also revokes every session
        if not done:
            raise AuthError(400, "Invalid or expired reset link. Please request a new one.", "bad_reset_token")
        user_id, revoked = done
        security_event("password_reset_completed", level=20, user_id=user_id, client_ip=ip,
                       reason=f"sessions_revoked:{revoked}")

    async def change_password(self, user: User, session: Session, current: str, new_password: str,
                              ip: str | None = None) -> None:
        self._check_new_password(new_password)
        # Security audit F3: bound guesses of the current password from a (possibly stolen) session. Every
        # verification counts, so once the limit is reached even the right password answers 429 (no oracle).
        if not await self.repo.hit_rate_limit(f"user:{user.id}", "auth:password-change", *PASSWORD_CHANGE_LIMIT):
            security_event("password_change_rate_limited", reason="user_limit", user_id=user.id, client_ip=ip)
            raise AuthError(429, TOO_MANY, "password_change_rate_limited")
        stored = await self.repo.password_hash(user.id)  # the session's user carries no hash (Q-16)
        if not await _verify(current or "", stored):
            security_event("password_change_rejected", reason="bad_current_password", user_id=user.id, client_ip=ip)
            raise AuthError(400, "Current password is incorrect", "bad_current_password")
        new_hash = await _hash(new_password)  # before any row lock
        revoked = await self.repo.change_password(user.id, stored, new_hash, keep_session_id=session.id)
        if revoked is None:  # (other sessions are revoked in the same transaction as the password change)
            # The password changed since it was verified (a reset or another change finished first): that one wins.
            security_event("password_change_rejected", reason="password_changed_meanwhile", user_id=user.id,
                           client_ip=ip)
            raise AuthError(400, "Current password is incorrect", "bad_current_password")

    def _check_new_password(self, password: str) -> None:
        err = validate_new_password(password, self.settings.password_min_length, self.settings.password_max_length)
        if err:
            raise AuthError(400, err, "weak_password")

    # ── invites ────────────────────────────────────────────────────────────
    async def create_invite(self, admin: User, email: str, role: str, streamer_id: str | None,
                            grant: Grant | None = None) -> dict:
        email = (email or "").strip()
        if "@" not in email or len(email) > 254:
            raise AuthError(400, "A valid email is required", "bad_email")
        if role not in ("streamer", "user", "admin"):
            raise AuthError(400, "Invalid role", "bad_role")
        existing = await self.repo.user_by_email(email)
        if existing and existing.password_hash:
            raise AuthError(409, "An account with this email already exists", "account_exists")
        token = new_hex_token(32)
        try:
            row = await self.repo.create_invite(email, role, streamer_id, sha256_hex(token), admin.id,
                                                self.settings.invite_ttl_days, grant)
        except psycopg.errors.InsufficientPrivilege as exc:
            if INVITER_NOT_SIGNED_IN not in str(exc):
                raise
            raise AuthError(403, "Only an administrator who is signed in can invite", "not_authorized") from None
        except psycopg.errors.QueryCanceled:  # waited too long for a lock: rolled back, the approval is not spent
            raise AuthError(503, CHANGE_WAITED, "change_busy", "change_busy") from None
        url = f"{self.settings.auth_link_url}/invite?token={token}"
        try:
            await self.sender.send(render("invite", email, url))
        except Exception as exc:  # noqa: BLE001 - any provider failure: the class only, never the address or link
            # Delivery is unknown: the provider may have accepted the message before failing (a timeout). The link is
            # revoked either way, so a message that still arrives carries a dead link; this token is never resent. A
            # retry is a new invitation with a new token (and, for an admin or creator-linked one, a new step-up grant).
            security_event("invite_delivery_unconfirmed", reason=type(exc).__name__, user_id=admin.id,
                           invite_id=row["id"])
            await self._withdraw_unconfirmed_invite(admin, row["id"])
            raise AuthError(502, "Invitation delivery could not be confirmed. Please retry.",
                            "invite_delivery_unconfirmed") from None
        security_event("invite_created", level=20, user_id=admin.id)
        result = {"invite_id": row["id"], "expires_at": row["expires_at"].isoformat()}
        if self.settings.auth_return_invite_links:
            result["accept_url"] = url
        return result

    async def _withdraw_unconfirmed_invite(self, admin: User, invite_id: str) -> None:
        """Revoke an invitation whose delivery is unknown; `invite_withdrawn` only when the database confirms it. If the
        database refuses or is unreachable, the link stays valid until it expires (invite_ttl_days): the ERROR event
        names the invitation for an operator to revoke, and accepting it (or a retry's link) still creates at most one
        account (a second acceptance for the same address is refused)."""
        try:
            revoked = await self.repo.withdraw_invite(invite_id)
        except Exception as exc:  # noqa: BLE001 - reported; the caller answers 502 either way
            security_event("invite_withdraw_failed", level=40, reason=type(exc).__name__, user_id=admin.id,
                           invite_id=invite_id)
            return
        if revoked:
            security_event("invite_withdrawn", level=20, user_id=admin.id, invite_id=invite_id)
        else:  # no longer open (accepted meanwhile: the message did arrive; or revoked): nothing was changed
            security_event("invite_withdraw_failed", level=40, reason="not_open", user_id=admin.id, invite_id=invite_id)

    async def accept_invite(self, token: str, password: str, username: str | None, ip: str | None,
                            user_agent: str | None) -> tuple[User, IssuedSession]:
        self._check_new_password(password)
        # Security audit 2026-11-26 NV-2 (F9 pattern): bound per-IP work before Argon2, as reset_password does.
        if not await self.repo.hit_rate_limit(f"ip:{ip}", "auth:invite-accept", 20, 3600):
            raise AuthError(429, TOO_MANY, "ip_rate_limited")
        password_hash = await _hash(password)  # Argon2 before any row lock
        session_token, csrf, row = self._new_session(None, ip, user_agent)
        try:
            accepted = await self.repo.accept_invite(token or "", password_hash, username, row)
        except InviteConflict:
            raise AuthError(409, "This account already exists. Please sign in.", "account_exists") from None
        except InviteUsernameTaken:
            raise AuthError(409, "This username is already taken. Please choose another one or leave it empty.",
                            "username_taken") from None
        except InviteAccountDisabled:  # same answer as a disabled account's Google sign-in; nothing was changed
            security_event("invite_rejected", reason="account_disabled", client_ip=ip)
            raise AuthError(403, "This account is disabled", "account_disabled") from None
        except InviteCreatorClaimed:  # application invite: never a transfer; nothing was changed
            security_event("invite_rejected", reason="creator_claimed", client_ip=ip)
            raise AuthError(409, "This creator already has an owner. Please contact support.",
                            "creator_claimed") from None
        except InviteNotApplicable:  # the same answer as an invalid link
            security_event("invite_rejected", reason="application_mismatch", client_ip=ip)
            raise AuthError(400, "Invalid or expired invite link", "bad_invite_token") from None
        if accepted is None:
            raise AuthError(400, "Invalid or expired invite link", "bad_invite_token")
        user, session = accepted
        security_event("invite_accepted", level=20, user_id=user.id, client_ip=ip)
        return user, IssuedSession(token=session_token, csrf_token=csrf, session=session)

    # ── Google ─────────────────────────────────────────────────────────────
    async def _admin_google_not_linked(self, user: User, ip: str | None):
        security_event("google_login_rejected", reason="admin_not_linked", user_id=user.id, client_ip=ip)
        raise AdminGoogleNotLinked()

    async def google_login(self, code: str, code_verifier: str, nonce: str, ip: str | None,
                           user_agent: str | None) -> tuple[User, IssuedSession]:
        if self.google is None:
            raise AuthError(404, "Google sign-in is not enabled", "google_disabled")
        try:
            identity = await self.google.exchange(code, code_verifier, nonce)
        except GoogleAuthError as exc:
            security_event("google_login_rejected", reason=exc.reason, client_ip=ip)
            raise AuthError(400, "Google sign-in failed", exc.reason) from None
        user = await self.repo.user_by_identity("google", identity.subject)
        by_identity = user is not None
        if user is None:
            user = await self.repo.user_by_email(identity.email)
            if user is None:
                security_event("google_login_rejected", reason="no_account", client_ip=ip)
                raise AuthError(403, "No HyperChat account uses this Google address", "no_account")
            if user.role == "admin":  # S2: a matching (even verified) Google email never links to an administrator
                await self._admin_google_not_linked(user, ip)
        if not user.is_active:
            raise AuthError(403, "This account is disabled", "account_disabled")
        token, csrf, row = self._new_session(user.id, ip, user_agent)
        try:
            session = await self.repo.google_sign_in(user.id, identity.subject, identity.email, row,
                                                     by_identity=by_identity)
        except GoogleLinkRefused:  # became an admin, or the identity was never linked: re-checked under the row lock
            await self._admin_google_not_linked(user, ip)
        if session == ACCOUNT_CHANGED:  # run-7 NV7-1: a D11 correction removed the identity or address meanwhile
            security_event("google_login_rejected", reason="account_changed_meanwhile", user_id=user.id, client_ip=ip)
            raise AuthError(403, "No HyperChat account uses this Google address", "no_account")
        if session == NEEDS_EMAIL_PROOF:  # the 0051 gate, under the lock: a link to the account's own address
            await self._send_verification(user, ip)  # create_email_token refuses if the address changed
            raise AuthError(403, CHECK_EMAIL, "email_verification_sent", code="email_verification_sent")
        if session is None:  # deactivated after the check above: same answer, nothing written
            security_event("google_login_rejected", reason="account_disabled_meanwhile", user_id=user.id, client_ip=ip)
            raise AuthError(403, "This account is disabled", "account_disabled")
        if user.email_verified_at is None and identity.email.lower() == user.email.lower():
            security_event("email_verified", level=20, reason="google", user_id=user.id, client_ip=ip)  # 0051
        security_event("login_succeeded", level=20, reason="google", user_id=user.id, client_ip=ip)
        return user, IssuedSession(token=token, csrf_token=csrf, session=session)
