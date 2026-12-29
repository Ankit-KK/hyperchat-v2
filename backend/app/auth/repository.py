"""SQL for authentication. Reads, rate limits, session sliding and revocations run as hyperchat_app; every write
that can create or change credentials, identities, invites or sessions runs as hyperchat_auth (migration 0024: the
general role may not write an administrator's)."""

import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime

from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row

from app.auth.tokens import sha256_hex
from app.core.proxy import limit_address
from app.security.audit import security_event
from app.security.request_limits import retry_after
from app.stepup.grants import Grant, StepUpError, consume


def _enforcement_state(state: str | None) -> str:
    """SEC-F: no stepup_enforcement row means a broken install. The database treats it as enforced (0027); the API
    refuses every step-up-dependent request with a clean 503 instead of a 500 or, worse, skipping the aal2 check."""
    if state is None:
        security_event("stepup_enforcement_missing", status=503)
        raise StepUpError(503, "Passkey verification is unavailable: try again shortly", "stepup_unavailable")
    return state


@dataclass(frozen=True)
class User:
    id: str
    email: str
    username: str | None
    role: str
    streamer_id: str | None
    is_active: bool
    password_hash: str | None
    failed_login_attempts: int
    locked_until: datetime | None
    email_verified_at: datetime | None = None  # 0051: NULL = the address is not proven
    legacy: bool = False  # imported from the legacy platform (legacy_supabase_user_id set)


@dataclass(frozen=True)
class Session:
    id: str
    user_id: str
    idle_expires_at: datetime
    absolute_expires_at: datetime


_USER_COLS = ("id::text, email::text, username, role, streamer_id::text, is_active, password_hash, "
              "failed_login_attempts, locked_until, email_verified_at, legacy_supabase_user_id IS NOT NULL AS legacy")
# The signed-in user of every request is read on the general role: never its password hash or lock state (Q-16,
# migration 0118 lets that role read only these columns). Whatever needs the hash reads it on hyperchat_auth.
_SESSION_USER_COLS = ("id::text, email::text, username, role, streamer_id::text, is_active, email_verified_at, "
                      "legacy_supabase_user_id IS NOT NULL AS legacy")


NEEDS_EMAIL_PROOF = "needs_email_proof"  # password_sign_in: the 0051 imported-account gate holds under the lock
ACCOUNT_CHANGED = "account_changed"  # google_sign_in: the identity or address that found the account is gone (NV7-1)


def mark_verified(via: str) -> str:
    """SET items that prove the address once: an earlier proof (time and how) is kept. Read OLD values only."""
    assert via in ("link", "google", "invite", "password_reset", "bootstrap")
    return (f"email_verified_via = CASE WHEN email_verified_at IS NULL THEN '{via}' ELSE email_verified_via END, "
            "email_verified_at = COALESCE(email_verified_at, now())")


async def burn_reset_tokens(cur, user_id: str) -> int:
    """Invalidate every open password-reset link of the user (inside the caller's transaction); returns how many. An
    expired one opens nothing and stays untouched: the daily clean-up may hold it (it deletes those a day later)."""
    await cur.execute("UPDATE public.password_reset_tokens SET used_at = now() WHERE user_id = %s AND used_at IS NULL "
                      "AND expires_at > now()", (user_id,))
    return cur.rowcount


async def burn_email_tokens(cur, user_id: str) -> int:
    """Invalidate every open email-verification link of the user, as burn_reset_tokens."""
    await cur.execute("UPDATE public.user_email_tokens SET used_at = now() WHERE user_id = %s AND used_at IS NULL "
                      "AND expires_at > now()", (user_id,))
    return cur.rowcount


async def revoke_sessions(cur, user_id: str, except_session_id: str | None = None) -> int:
    """Revoke the user's open sessions (optionally keeping one), inside the caller's transaction."""
    await cur.execute("""
        UPDATE public.sessions SET revoked_at = now()
        WHERE user_id = %s AND revoked_at IS NULL AND (%s::uuid IS NULL OR id <> %s::uuid)
    """, (user_id, except_session_id, except_session_id))
    return cur.rowcount


# Parameters: id, user id, token hash, CSRF hash, UA hash, IP, idle days, absolute days, admin idle hours, admin
# absolute hours. An administrator's session gets the admin limits (post-S3 A4), decided here from the account's role.
_INSERT_SESSION = """
    INSERT INTO public.sessions (id, user_id, token_hash, csrf_token_hash, ua_hash, ip_address,
                                 idle_expires_at, absolute_expires_at)
    SELECT v.id, u.id, v.th, v.ch, v.ua, v.ip::inet,
           now() + CASE WHEN u.role = 'admin' THEN make_interval(hours => v.admin_idle) ELSE make_interval(days => v.idle) END,
           now() + CASE WHEN u.role = 'admin' THEN make_interval(hours => v.admin_abs) ELSE make_interval(days => v.abs) END
    FROM (VALUES (%s::uuid, %s::uuid, %s, %s, %s, %s, %s::int, %s::int, %s::int, %s::int))
         AS v(id, uid, th, ch, ua, ip, idle, abs, admin_idle, admin_abs)
    JOIN public.users u ON u.id = v.uid
    RETURNING id::text, user_id::text, idle_expires_at, absolute_expires_at
"""

_ACCEPT_INSERT = """
    INSERT INTO public.users (email, password_hash, username, role, streamer_id, email_verified_at, email_verified_via,
                              password_changed_at)
    VALUES (%(email)s, %(hash)s, %(username)s, %(role)s, %(streamer_id)s, now(), 'invite', now())
"""
_ACCEPT_INSERT_NEW = _ACCEPT_INSERT + f"ON CONFLICT (email) DO NOTHING RETURNING {_USER_COLS}"
# Ordinary and creator-staff invites may give a password to an existing password-less, active, non-admin account.
_ACCEPT_UPSERT = _ACCEPT_INSERT + f"""
    ON CONFLICT (email) DO UPDATE SET
        password_hash = EXCLUDED.password_hash,
        username = COALESCE(public.users.username, EXCLUDED.username),
        streamer_id = COALESCE(EXCLUDED.streamer_id, public.users.streamer_id),
        role = EXCLUDED.role,
        email_verified_via = CASE WHEN public.users.email_verified_at IS NULL THEN 'invite'
                                  ELSE public.users.email_verified_via END,
        email_verified_at = COALESCE(public.users.email_verified_at, now()),
        password_changed_at = now(), failed_login_attempts = 0, locked_until = NULL
    WHERE public.users.password_hash IS NULL AND public.users.is_active AND public.users.role <> 'admin'
    RETURNING {_USER_COLS}
"""


# A live session under today's limits, and whether its last use is old enough to be written again (gate P-12).
_LIVE = """u.id = s.user_id AND s.token_hash = %(th)s AND s.revoked_at IS NULL
              AND s.idle_expires_at > clock_timestamp() AND s.absolute_expires_at > clock_timestamp()
              AND (u.role <> 'admin' OR (s.created_at > clock_timestamp() - make_interval(hours => %(aa)s)
                                         AND s.last_seen_at > clock_timestamp() - make_interval(hours => %(ai)s)))"""
_DUE = ("s.last_seen_at < now() - make_interval(secs => CASE WHEN u.role = 'admin' THEN LEAST(%(touch)s, 60) "
        "ELSE %(touch)s END)")
_SESSION_COLS = "s.id::text, s.user_id::text, s.idle_expires_at, s.absolute_expires_at"
_LIMIT_IP = re.compile(r"(?:^|(?<=:))ip:(.+)\Z")  # the address at the end of a limiter key
REFUSALS = 10_000  # remembered at most, oldest dropped first


def limit_key(key: str) -> str:
    """Every limiter key that ends in an address counts an IPv6 client per /64 block (app.core.proxy.limit_address)."""
    return _LIMIT_IP.sub(lambda m: f"ip:{limit_address(m[1])}", key)


class AuthRepository:
    def __init__(self, connection_factory, auth_factory=None, *, touch_seconds: int = 300,
                 refusal_seconds: int = 0) -> None:
        self._touch, self._refusal_seconds = touch_seconds, refusal_seconds
        self._refused: OrderedDict[tuple[str, str], tuple[int, float, float]] = OrderedDict()
        self._conn = connection_factory
        self._auth = auth_factory or connection_factory  # hyperchat_auth connections (credential / session writes)

    async def _one(self, sql: str, params: tuple) -> dict | None:
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            return await cur.fetchone()

    async def _exec(self, sql: str, params: tuple) -> int:
        async with self._conn() as conn, conn.cursor() as cur:
            await cur.execute(sql, params)
            return cur.rowcount

    # ── users ──────────────────────────────────────────────────────────────
    async def user_by_email(self, email: str) -> User | None:
        """With its password hash: hyperchat_auth (Q-16)."""
        row = await self._auth_one(f"SELECT {_USER_COLS} FROM public.users WHERE email = %s", (email,))
        return User(**row) if row else None

    async def user_by_id(self, user_id: str) -> User | None:
        """The signed-in user of a request, without its password hash (general role)."""
        row = await self._one(f"SELECT {_SESSION_USER_COLS} FROM public.users WHERE id = %s", (user_id,))
        return User(**row, password_hash=None, failed_login_attempts=0, locked_until=None) if row else None

    async def password_hash(self, user_id: str) -> str | None:
        row = await self._auth_one("SELECT password_hash FROM public.users WHERE id = %s", (user_id,))
        return row["password_hash"] if row else None

    async def google_sign_in(self, user_id: str, subject: str, email: str | None, session: tuple,
                             by_identity: bool = False) -> Session | str | None:
        """Finish a Google sign-in in ONE transaction under the user-row lock (security audit F10 follow-up): require
        that the account is still active, link the Google identity, record the sign-in and insert the session.
        Serialized with every reset, password change, deactivation and D11 email correction, which take the same row
        lock first: one that commits before this is seen here (a deactivated account gets None: no session, no link,
        nothing recorded; a reset or change doesn't affect a Google sign-in, so this session is simply issued after
        it); one that commits after this revokes the session in its own transaction. Nothing is written unless the
        session is. The reason the caller picked this account is re-checked under the lock (run-7 NV7-1): an account
        found by its linked identity must still have it, one found by the Google address must still have that
        address; a D11 correction in between gets ACCOUNT_CHANGED and nothing is written."""
        async with self._auth() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT is_active AS active, role, lower(email::text) = lower(%s) AS same_email, "
                              "legacy_supabase_user_id IS NOT NULL AND email_verified_at IS NULL "
                              "AND role <> 'admin' AS needs_proof FROM public.users WHERE id = %s FOR UPDATE",
                              (email, user_id))
            row = await cur.fetchone()
            if row is None or not row["active"]:
                return None
            if by_identity or row["role"] == "admin":
                await cur.execute("SELECT 1 FROM public.user_identities WHERE provider = 'google' "
                                  "AND provider_subject = %s AND user_id = %s", (subject, user_id))
                linked = await cur.fetchone() is not None
                # S2: an administrator signs in with Google only through an identity already linked to them, never
                # by a matching email (migration 0026 refuses it as well)
                if row["role"] == "admin" and not linked:
                    raise GoogleLinkRefused()
                if not linked:
                    return ACCOUNT_CHANGED
            elif not row["same_email"]:
                return ACCOUNT_CHANGED
            if row["needs_proof"] and not row["same_email"]:
                # The 0051 gate (run-7 NV7-1): an imported, unproven account found by an (imported) identity whose
                # Google address is not the account's proves nothing by this sign-in; the same address would.
                return NEEDS_EMAIL_PROOF
            await cur.execute("""
                INSERT INTO public.user_identities (user_id, provider, provider_subject, email, last_login_at)
                VALUES (%s, 'google', %s, %s, now())
                ON CONFLICT (provider, provider_subject) DO UPDATE SET last_login_at = now()
            """, (user_id, subject, email))
            await cur.execute("""
                UPDATE public.users SET failed_login_attempts = 0, locked_until = NULL, last_login_at = now()
                WHERE id = %s
            """, (user_id,))
            if email:  # 0051: Google said email_verified for this address; it proves the account only if it matches
                await cur.execute(f"UPDATE public.users SET {mark_verified('google')} WHERE id = %s "
                                  "AND email_verified_at IS NULL AND lower(email::text) = lower(%s)", (user_id, email))
                if cur.rowcount:
                    await burn_email_tokens(cur, user_id)
            await cur.execute(_INSERT_SESSION, session)
            return Session(**await cur.fetchone())

    async def password_sign_in(self, user_id: str, verified_hash: str, new_hash: str | None,
                               session: tuple) -> Session | str | None:
        """Finish a password sign-in in ONE transaction (security audit F10): lock the user row, require that the
        account is still active and its stored hash is still the one the password was verified against, record the
        sign-in (with the optional rehash) and insert the session. A reset or change that commits first makes this
        return None (no session); one that commits after it revokes the session in its own transaction, so a session
        authenticated against an old password can never outlive a completed reset or change. `session` holds
        _INSERT_SESSION's parameters; Argon2 runs before the call."""
        async with self._auth() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT password_hash, is_active, legacy_supabase_user_id IS NOT NULL "
                              "AND email_verified_at IS NULL AND role <> 'admin' AS needs_proof "
                              "FROM public.users WHERE id = %s FOR UPDATE", (user_id,))
            row = await cur.fetchone()
            if row is None or not row["is_active"] or row["password_hash"] != verified_hash:
                return None
            if row["needs_proof"]:
                # The 0051 gate re-applied under the lock (run-6 NV6-2): a D11 correction that cleared the proof after
                # the caller's unlocked read must not yield a session.
                return NEEDS_EMAIL_PROOF
            await cur.execute("""
                UPDATE public.users SET failed_login_attempts = 0, locked_until = NULL, last_login_at = now(),
                       password_hash = COALESCE(%s, password_hash)
                WHERE id = %s
            """, (new_hash, user_id))
            await cur.execute(_INSERT_SESSION, session)
            return Session(**await cur.fetchone())

    # Lock order for every path that sets a password, changes is_active or issues a session:
    # users row -> password_reset_tokens / user_identities -> sessions (change_password, reset_password,
    # password_sign_in, google_sign_in, accept_invite, AdminRepository.bootstrap_admin / update_user), so two of them
    # can never deadlock (security audit F10). accept_invite locks its user_invites row first; no path locks an invite
    # row while holding a user row.

    async def change_password(self, user_id: str, verified_hash: str, new_hash: str,
                              keep_session_id: str) -> int | None:
        """Set a new password only if the stored hash is still the one the current password was verified against
        (compare-and-set): a reset or another change that finished in the meantime wins, and this one is refused
        (None). In the same transaction: burn the user's open reset links and revoke every other session (the
        current one is kept). Returns the number of sessions revoked (security audit F10)."""
        async with self._auth() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("""
                UPDATE public.users SET password_hash = %s, password_changed_at = now(),
                       failed_login_attempts = 0, locked_until = NULL
                WHERE id = %s AND password_hash = %s
            """, (new_hash, user_id, verified_hash))
            if cur.rowcount != 1:
                return None
            await burn_reset_tokens(cur, user_id)
            return await revoke_sessions(cur, user_id, except_session_id=keep_session_id)

    # ── sessions ───────────────────────────────────────────────────────────
    async def _auth_one(self, sql: str, params: tuple) -> dict | None:
        async with self._auth() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            return await cur.fetchone()

    async def create_session(self, session_id: str, user_id: str, token_hash: str, csrf_hash: str,
                             ua_hash: str | None, ip: str | None, idle_days: int, absolute_days: int,
                             admin_idle_hours: int, admin_absolute_hours: int) -> Session:
        row = await self._auth_one(_INSERT_SESSION, (session_id, user_id, token_hash, csrf_hash, ua_hash, ip, idle_days,
                                                     absolute_days, admin_idle_hours, admin_absolute_hours))
        return Session(**row)

    async def active_session(self, token_hash: str, idle_days: int, admin_idle_hours: int,
                             admin_absolute_hours: int) -> Session | None:
        """Valid, unexpired, unrevoked session, decided by PostgreSQL on every request; slides the idle expiry (never
        past the absolute expiry) at most once in `touch_seconds`, so it can end that much early, never late. An
        administrator's session slides by the admin idle limit and also ends at the admin limits counted from its
        creation and last use, so a session issued before those limits existed is held to them too (post-S3 A4).

        Separate statements, never one: the row is locked first, because an update decides about the expiry before it
        waits (for a revocation, or for an action that holds the session, 0140); if it then finds no row, only a NEW
        read may answer. One combined statement would return the row from before the wait."""
        params = {"ai": admin_idle_hours, "idle": idle_days, "th": token_hash, "aa": admin_absolute_hours,
                  "touch": self._touch}
        read = f"SELECT {_SESSION_COLS}, {_DUE} AS due FROM public.sessions s, public.users u WHERE {_LIVE}"
        row = await self._one(read, params)
        if row and row["due"]:
            row = await self._touch_locked(f"""
                UPDATE public.sessions s SET last_seen_at = now(),
                       idle_expires_at = LEAST(now() + CASE WHEN u.role = 'admin' THEN make_interval(hours => %(ai)s)
                                                            ELSE make_interval(days => %(idle)s) END,
                                               s.absolute_expires_at)
                FROM public.users u WHERE {_LIVE} AND {_DUE} RETURNING {_SESSION_COLS}
            """, params) or await self._one(read, params)
        if not row:
            return None
        row.pop("due", None)
        return Session(**row)

    async def _touch_locked(self, update: str, params: dict) -> dict | None:
        async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT 1 FROM public.sessions WHERE token_hash = %(th)s FOR NO KEY UPDATE", params)
            await cur.execute(update, params)
            return await cur.fetchone()

    async def revoke_session(self, session_id: str) -> None:
        await self._exec("UPDATE public.sessions SET revoked_at = now() WHERE id = %s AND revoked_at IS NULL",
                         (session_id,))

    async def revoke_all_sessions(self, user_id: str, except_session_id: str | None = None) -> int:
        async with self._auth() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT 1 FROM public.users WHERE id = %s FOR NO KEY UPDATE", (user_id,))  # users first
            await cur.execute("""
                UPDATE public.sessions SET revoked_at = now()
                WHERE user_id = %s AND revoked_at IS NULL AND (%s::uuid IS NULL OR id <> %s::uuid)
            """, (user_id, except_session_id, except_session_id))
            return cur.rowcount

    # ── password reset ─────────────────────────────────────────────────────
    async def create_reset_token(self, user_id: str, email: str, token_hash: str, ttl_minutes: int) -> bool:
        """A reset link for an active account that still has the address it will be mailed to, checked under the
        user-row lock (run-6 NV6-2): a D11 email correction committed after the caller read the row means no link, so
        none reaches the old address (redeeming one also proves the address since 0051). False when refused."""
        async with self._auth() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT 1 FROM public.users WHERE id = %s AND is_active "
                              "AND lower(email::text) = lower(%s) FOR UPDATE", (user_id, email))
            if await cur.fetchone() is None:
                return False
            await cur.execute("INSERT INTO public.password_reset_tokens (user_id, token_hash, expires_at) "
                              "VALUES (%s, %s, now() + make_interval(mins => %s))", (user_id, token_hash, ttl_minutes))
            return True

    async def create_email_token(self, user_id: str, email: str, token_hash: str, ttl_minutes: int) -> bool:
        """A new email-verification link for an active, still unverified account that still has the address it will be
        mailed to (checked under the user-row lock, run-6 NV6-2: a D11 correction committed after the caller read the
        row means no link to the old address); every older open link is burned (only the newest one works). False
        (nothing written) when the account is verified, inactive, gone or now has another address."""
        async with self._auth() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT 1 FROM public.users WHERE id = %s AND is_active AND email_verified_at IS NULL "
                              "AND lower(email::text) = lower(%s) FOR UPDATE", (user_id, email))
            if await cur.fetchone() is None:
                return False
            await burn_email_tokens(cur, user_id)
            await cur.execute("INSERT INTO public.user_email_tokens (user_id, token_hash, expires_at) "
                              "VALUES (%s, %s, now() + make_interval(mins => %s))", (user_id, token_hash, ttl_minutes))
            return True

    async def verify_email(self, token_hash: str) -> tuple[str, str | None]:
        """Redeem a verification link in ONE transaction under the user-row lock: ('verified', user id), ('expired',
        user id) for a link that was valid but ran out, or ('invalid', None) for an unknown, used, burned or
        inactive one. Verifying burns every other open link of the account."""
        async with self._auth() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT user_id::text FROM public.user_email_tokens WHERE token_hash = %s", (token_hash,))
            found = await cur.fetchone()
            if found is None:
                return "invalid", None
            user_id = found[0]
            await cur.execute("SELECT is_active FROM public.users WHERE id = %s FOR UPDATE", (user_id,))  # users first
            user = await cur.fetchone()
            await cur.execute("SELECT used_at IS NULL, expires_at > now() FROM public.user_email_tokens "
                              "WHERE token_hash = %s FOR UPDATE", (token_hash,))
            unused, fresh = await cur.fetchone()
            if user is None or not user[0] or not unused:
                return "invalid", None
            if not fresh:
                return "expired", user_id
            await cur.execute(f"UPDATE public.users SET {mark_verified('link')} WHERE id = %s", (user_id,))
            await burn_email_tokens(cur, user_id)
            return "verified", user_id

    async def reset_password(self, token_hash: str, new_hash: str) -> str | None:
        """Redeem a reset link and set the password in ONE transaction (security audit F10): lock the user row,
        require an active account and a valid (unused, unexpired) link, set the password, burn every open link.
        A change or reset that committed first has burned the link, so this one is refused and never overwrites it.
        Revokes every session in the same transaction. The caller hashes before calling, so no row lock is held while
        Argon2 runs. Returns (user id, sessions revoked) or None."""
        async with self._auth() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT user_id::text FROM public.password_reset_tokens WHERE token_hash = %s",
                              (token_hash,))
            found = await cur.fetchone()
            if found is None:
                return None
            user_id = found[0]
            await cur.execute("SELECT is_active FROM public.users WHERE id = %s FOR UPDATE", (user_id,))  # users first
            user = await cur.fetchone()
            if user is None or not user[0]:
                return None
            await cur.execute("""
                UPDATE public.password_reset_tokens SET used_at = now()
                WHERE token_hash = %s AND user_id = %s AND used_at IS NULL AND expires_at > now()
            """, (token_hash, user_id))
            if cur.rowcount != 1:
                return None  # used, burned by a password change, or expired (re-checked under the user lock)
            await cur.execute(f"""
                UPDATE public.users SET password_hash = %s, password_changed_at = now(),
                       failed_login_attempts = 0, locked_until = NULL, {mark_verified('password_reset')}
                WHERE id = %s
            """, (new_hash, user_id))  # 0051: the reset link reached this inbox, so the address is proven
            await burn_reset_tokens(cur, user_id)
            await burn_email_tokens(cur, user_id)
            return user_id, await revoke_sessions(cur, user_id)

    # ── invites ────────────────────────────────────────────────────────────
    async def create_invite(self, email: str, role: str, streamer_id: str | None, token_hash: str,
                            invited_by: str, ttl_days: int, grant: Grant | None = None) -> dict:
        """A step-up grant (S2, admin invitations) is consumed in the same transaction as the insert."""
        async with self._auth() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await consume(cur, grant)
            await cur.execute("""
                INSERT INTO public.user_invites (email, role, streamer_id, token_hash, invited_by, expires_at)
                VALUES (%s, %s, %s, %s, %s, now() + make_interval(days => %s))
                RETURNING id::text, expires_at
            """, (email, role, streamer_id, token_hash, invited_by, ttl_days))
            return await cur.fetchone()

    async def withdraw_invite(self, invite_id: str) -> bool:
        """Revoke an invitation whose delivery could not be confirmed. Only an open one, once (True when this call
        revoked it); the S3 and 0024 guards allow exactly this change for every invitation, an admin's included."""
        async with self._auth() as conn, conn.cursor() as cur:
            await cur.execute("UPDATE public.user_invites SET revoked_at = now() "
                              "WHERE id = %s AND accepted_at IS NULL AND revoked_at IS NULL", (invite_id,))
            return cur.rowcount == 1

    async def accept_invite(self, token: str, password_hash: str, username: str | None,
                            session: tuple) -> tuple[User, Session] | None:
        """Consume the invite, create (or give a password to) the account, burn its reset links and insert its session,
        all in ONE transaction (security audit F10 follow-up). The account's row is locked from the upsert on, so a
        reset is serialized with it: one that commits first gave the account a password, so the invite is refused
        (InviteConflict) and nothing is consumed; one that commits after finds its link burned (if it predates the
        acceptance) or revokes this session (if requested afterwards). Any failure leaves nothing behind: no consumed
        invite, no account or password, no session. An admin invite or an application invite is insert-only (ON
        CONFLICT DO NOTHING): any account with the address, including one inserted concurrently, is InviteConflict.
        For other invites an existing account must be password-less, active AND not an admin: the check
        is the upsert's own condition, evaluated under that row lock (ON CONFLICT locks the row even when the condition
        fails), so a deactivation that commits first is always seen (InviteAccountDisabled, nothing changed) and one
        that commits after revokes this session and burns the links as usual. `session` holds _INSERT_SESSION's
        parameters; its user id is replaced by the accepted account's. Lock order: user_invites -> streamers (an
        application invite) -> users -> password_reset_tokens -> sessions; no path locks a user row before an invite
        row, and the creator row comes before users as in the admin owner routes (D13).

        An invite issued for an approved application (KYC PR2, signup_id set) also makes the new account the OWNER of
        the application's creator, atomically and only while that creator is unclaimed: an owner already there is
        refused (InviteCreatorClaimed: nothing consumed, never a transfer), and such an invite never takes over an
        existing account (InviteConflict). It never activates the creator (it stays pending until an admin does).

        The raw token is presented to the database for this transaction only (migration 0027 accepts an invitation
        only when it hashes to the invitation's token_hash), so a database role alone cannot accept one."""
        async with self._auth() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT set_config('hyperchat.invite_token', %s, true)", (token,))
            await cur.execute("""
                UPDATE public.user_invites SET accepted_at = now()
                WHERE token_hash = %s AND accepted_at IS NULL AND revoked_at IS NULL AND expires_at > now()
                RETURNING id, email::text, role, streamer_id, signup_id
            """, (sha256_hex(token),))
            invite = await cur.fetchone()
            if not invite:
                return None
            if invite["signup_id"] is not None:
                await cur.execute("""
                    SELECT s.user_id, a.review_status, a.streamer_id, lower(a.email) AS email
                    FROM public.user_signups a JOIN public.streamers s ON s.id = a.streamer_id
                    WHERE a.id = %s FOR NO KEY UPDATE OF s
                """, (invite["signup_id"],))
                app = await cur.fetchone()
                if (app is None or app["review_status"] != "approved" or app["streamer_id"] != invite["streamer_id"]
                        or app["email"] != invite["email"].lower()):
                    raise InviteNotApplicable()  # no longer bound to its approved application and creator
                if app["user_id"] is not None:
                    raise InviteCreatorClaimed()
            # An admin (migration 0024: no identity, reset link or password prepared on an existing row may come with
            # the privilege) and an application's owner are always a NEW account: insert-only, and an account with the
            # address, even one committed concurrently, refuses the whole transaction (the invite is not consumed).
            new_only = invite["role"] == "admin" or invite["signup_id"] is not None
            try:
                await cur.execute(_ACCEPT_INSERT_NEW if new_only else _ACCEPT_UPSERT,
                                  {"email": invite["email"], "hash": password_hash, "username": username,
                                   "role": invite["role"], "streamer_id": invite["streamer_id"]})
            except UniqueViolation as exc:
                if exc.diag.constraint_name != "users_username_ci_key":
                    raise
                raise InviteUsernameTaken() from None  # rolls back: the invite is not consumed
            user = await cur.fetchone()
            if not user and new_only:  # DO NOTHING waited for a concurrent insert of the address and saw it commit
                raise InviteConflict()
            if not user:  # the existing row is locked now (ON CONFLICT), so this reading is stable
                await cur.execute("SELECT password_hash IS NULL AND role <> 'admin' AS password_less FROM public.users "
                                  "WHERE email = %s", (invite["email"],))
                existing = await cur.fetchone()
                if existing and existing["password_less"]:
                    raise InviteAccountDisabled()  # password-less but deactivated
                raise InviteConflict()  # has a password or is an admin: never taken over (active or not)
            await cur.execute("UPDATE public.user_invites SET accepted_user_id = %s WHERE id = %s",
                              (user["id"], invite["id"]))
            if invite["signup_id"] is not None:  # the creator row is locked above: this cannot race another claim
                await cur.execute("UPDATE public.streamers SET user_id = %s WHERE id = %s AND user_id IS NULL",
                                  (user["id"], invite["streamer_id"]))
                if cur.rowcount != 1:
                    raise InviteCreatorClaimed()
            await burn_reset_tokens(cur, user["id"])  # F10: the account now has a password
            await burn_email_tokens(cur, user["id"])  # 0051: the invite proved the address
            await cur.execute(_INSERT_SESSION, (session[0], user["id"], *session[2:]))
            return User(**user), Session(**await cur.fetchone())

    # ── Google identities ──────────────────────────────────────────────────
    async def user_by_identity(self, provider: str, subject: str) -> User | None:
        """Sign-in identities are read on hyperchat_auth only (Q-16)."""
        row = await self._auth_one(f"""
            SELECT {', '.join('u.' + c.strip() for c in _USER_COLS.split(','))}
            FROM public.user_identities i JOIN public.users u ON u.id = i.user_id
            WHERE i.provider = %s AND i.provider_subject = %s
        """, (provider, subject))
        return User(**row) if row else None

    # ── rate limiting (fixed window in public.rate_limits) ─────────────────
    # ── step-up (migration 0025; read-only for this role) ─────────────────────────────────────────────────────
    async def stepup_enforcement(self) -> str:
        row = await self._one("SELECT state FROM public.stepup_enforcement", ())
        return _enforcement_state(row["state"] if row else None)

    async def stepup_session(self, session_id: str) -> tuple[str, int]:
        """(enforcement state, the session's assurance level: 2 only while its passkey ceremony still holds)."""
        row = await self._one("SELECT (SELECT state FROM public.stepup_enforcement) AS state, "
                              "public.stepup_session_aal(%s) AS aal", (session_id,))
        return _enforcement_state(row["state"]), row["aal"]

    async def hit_rate_limit(self, key: str, bucket: str, limit: int, window_seconds: int) -> bool:
        """Count one request; True while within the limit. A key PostgreSQL refused is refused from memory until its
        window ends, at most `refusal_seconds`: a window's start never moves while it runs, so the calls not counted
        meanwhile would have been refused as well."""
        memo, now = (limit_key(key), bucket), time.monotonic()
        seen = self._refused.get(memo)
        if seen and limit <= seen[0] and now < seen[1]:
            retry_after(seen[2] - now)
            return False
        row = await self._count(memo[0], bucket, window_seconds, 1)
        if row["request_count"] <= limit:
            return True
        retry_after(row["left_seconds"])
        if self._refusal_seconds:
            self._refused[memo] = (limit, now + min(row["left_seconds"], self._refusal_seconds), now + row["left_seconds"])
            self._refused.move_to_end(memo)
            if len(self._refused) > REFUSALS:
                self._refused.popitem(last=False)
        return False

    async def count_rate_limit(self, key: str, bucket: str, window_seconds: int, amount: int = 1) -> int:
        """Add `amount` to the key's current window and return the window's total."""
        return (await self._count(limit_key(key), bucket, window_seconds, amount))["request_count"]

    async def _count(self, key: str, bucket: str, window_seconds: int, amount: int) -> dict:
        return await self._one("""
            INSERT INTO public.rate_limits (ip_address, endpoint, request_count, window_start)
            VALUES (%s, %s, %s, now())
            ON CONFLICT (ip_address, endpoint) DO UPDATE SET
              request_count = CASE WHEN public.rate_limits.window_start < now() - make_interval(secs => %s)
                                   THEN excluded.request_count
                                   ELSE public.rate_limits.request_count + excluded.request_count END,
              window_start = CASE WHEN public.rate_limits.window_start < now() - make_interval(secs => %s)
                                  THEN now() ELSE public.rate_limits.window_start END
            RETURNING request_count, GREATEST(0, EXTRACT(EPOCH FROM window_start - now()) + %s)::float AS left_seconds
        """, (key, bucket, amount, window_seconds, window_seconds, window_seconds))

    async def clear_rate_limits(self, key: str, buckets: list[str]) -> None:
        key = limit_key(key)
        await self._exec("DELETE FROM public.rate_limits WHERE ip_address = %s AND endpoint = ANY(%s)", (key, buckets))
        for bucket in buckets:
            self._refused.pop((key, bucket), None)


class InviteCreatorClaimed(Exception):
    """An application invite's creator already has an owner: the invite never transfers ownership."""


class InviteNotApplicable(Exception):
    """An application invite no longer matches its approved application, creator and applicant email."""


class GoogleLinkRefused(Exception):
    """S2: a Google sign-in for an administrator whose identity is not already linked (never linked by email)."""


class InviteConflict(Exception):
    """The invited email already belongs to an account that has a password."""


class InviteUsernameTaken(Exception):
    """Another account already has the username typed with the invite."""


class InviteAccountDisabled(Exception):
    """The invited email belongs to a password-less account that is deactivated."""
