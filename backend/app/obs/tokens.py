"""OBS token management (P10-D1..D3; runs as hyperchat_app; linked Google identities are read as hyperchat_auth, which
alone may since migration 0118).

  create   mints "obs_" + 64 hex characters (32 bytes from the CSPRNG; legacy format) and stores ONLY its SHA-256
           (obs_tokens.token_hash). Under a per-creator advisory lock, the creator's other usable tokens are
           scheduled for revocation 60 s later (legacy rotation grace: a running OBS source is not cut off
           mid-item). The token is returned once, inside the OBS URLs; it is also stored sealed (app.obs.links)
           when the server has a key for that, so that its owner can be shown it again. Only while the creator's
           owner is still the one the access check saw (owner, linked account and administrator alike): checked in
           the same transaction, under the creator's row lock.
  reveal   the sealed token of a usable link, to the creator's present owner only. An account with no linked Google
           identity: a session that signed in within the last 15 minutes. An account with one: a Google browser session
           never counts (owner, 2026-12-16; Q-126), only a fresh Google confirmation (app.obs.confirm), spent here once.
           The ownership check, the read, the confirmation's spending and the audit row are one transaction.
  list     id, state (active | revoking | revoked | expired | inactive), created / last used, use count, expiry.
           Never the token or its hash.
  revoke   immediate (is_active = false, revoked_at = now()).
Scope stays the default (P10-D3): obs_tokens.pusher_channel_scope is never set here. Migrated legacy tokens
keep working (the ETL stored their hashes) but cannot be displayed.
"""

import secrets
import uuid
from datetime import datetime, timedelta, timezone

from psycopg import errors as pg_errors
from psycopg.rows import dict_row

from app.obs.confirm import AUTH_TIME_MAX_AGE, NONCE_PREFIX
from app.obs.links import load_keys, seal, unseal
from app.security.crypto import sha256_hex

GRACE_SECONDS = 60
LIST_LIMIT = 50
REVEAL_SIGN_IN_MINUTES = 15  # owner, 2026-12-16: every sign-in makes a new session, so its age is the check
_STATE = """CASE WHEN expires_at IS NOT NULL AND expires_at <= now() THEN 'expired'
                 WHEN revoked_at IS NOT NULL AND revoked_at <= now() THEN 'revoked'
                 WHEN home <> public.obs_link_home() THEN 'revoked'  -- made before a restore: never accepted again
                 WHEN is_active IS NOT TRUE THEN 'inactive'
                 WHEN revoked_at IS NOT NULL THEN 'revoking'
                 ELSE 'active' END AS state"""
_COLS = f"""id::text AS id, {_STATE}, created_at, last_used_at, COALESCE(usage_count, 0) AS usage_count, expires_at,
    revoked_at, token_key_id"""


def new_token() -> str:
    return "obs_" + secrets.token_hex(32)


def obs_urls(api_base: str, token: str) -> dict:
    """The player URL carries the token in the #fragment (never sent to a server, never in a log); the Media
    Source URL needs it in the query string (OBS Media Source cannot send headers)."""
    base = api_base.rstrip("/")
    return {"player_url": f"{base}/obs/player#token={token}",
            "media_source_url": f"{base}/api/v1/obs/audio/next?token={token}"}


class RevealRefused(Exception):
    """The link is not shown; `reason` is one of the codes in ObsService.reveal_link."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class OwnerChanged(Exception):
    """The creator's owner is no longer the one the request's access check saw: no link made, none replaced."""


class TokenRepository:
    def __init__(self, connection_factory, auth_factory, keys: dict[int, bytes] | None = None) -> None:
        self._conn = connection_factory
        self._auth = auth_factory  # hyperchat_auth
        self.keys = load_keys() if keys is None else keys

    async def create(self, streamer_id: str, owner_id: str | None) -> tuple[str, dict, int]:
        """(token, the new row, number of previous tokens scheduled for revocation). OwnerChanged unless `owner_id`,
        the owner the access check saw, still owns the creator. The creator's row is locked first (lock order:
        streamers, then obs_tokens), so an owner change either commits before this check or waits for this commit and
        then ends the new link too (streamers_obs_links_owner_change). The insert's foreign key would not wait."""
        token, token_id = new_token(), str(uuid.uuid4())
        sealed, key_id = seal(self.keys, token, token_id, streamer_id)
        async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT user_id::text FROM public.streamers WHERE id = %s FOR SHARE", (streamer_id,))
            creator = await cur.fetchone()
            if creator is None or creator["user_id"] != owner_id:
                raise OwnerChanged
            await cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s::text, 0))",
                              (f"hyperchat:obs-tokens:{streamer_id}",))
            await cur.execute("""
                UPDATE public.obs_tokens SET revoked_at = now() + make_interval(secs => %s)
                WHERE streamer_id = %s AND is_active IS TRUE
                  AND (revoked_at IS NULL OR revoked_at > now() + make_interval(secs => %s))
            """, (GRACE_SECONDS, streamer_id, GRACE_SECONDS))
            rotated = cur.rowcount
            await cur.execute(f"INSERT INTO public.obs_tokens (id, streamer_id, token_hash, is_active, token_sealed, "
                              f"token_key_id) VALUES (%s, %s, %s, true, %s, %s) RETURNING {_COLS}",
                              (token_id, streamer_id, sha256_hex(token), sealed, key_id))
            return token, await cur.fetchone(), rotated

    async def reveal(self, streamer_id: str, token_id: str, user_id: str, session_id: str,
                     confirmation: dict | None = None, confirmation_refusal: str | None = None) -> str:
        """The link's token, recorded in obs_link_reveals; RevealRefused otherwise (nothing recorded, the confirmation
        not spent). The creator's row is locked first, as a transfer does: the owner checked here is the owner when the
        answer is recorded. `confirmation` is a Google confirmation already checked for this user, session, creator
        and freshness (app.obs.confirm.confirmation_problem), or None."""
        # Q-126: a session's age says nothing about how it was made, so for an account with a linked Google identity
        # only a fresh Google confirmation counts, for the subject linked to it now (fail closed). Read before the
        # transaction below, so that no request holds connections of two pools. A change in that gap is safe (SEC1,
        # 2026-12-21) because of two transactions elsewhere: google_sign_in writes an identity together with its
        # session, so a Google session never gets here before its identity is visible; and change_email, the only code
        # that removes an identity, revokes the sessions with it, which _reveal checks. Review this again before adding
        # a way to link Google to an existing session, or to unlink it without revoking the sessions.
        async with self._auth() as conn, conn.cursor() as cur:
            await cur.execute("SELECT provider_subject FROM public.user_identities WHERE user_id = %s "
                              "AND provider = 'google'", (user_id,))
            subjects = {subject for (subject,) in await cur.fetchall()}
        try:
            return await self._reveal(streamer_id, token_id, user_id, session_id, subjects, confirmation,
                                      confirmation_refusal)
        except pg_errors.UniqueViolation:  # the confirmation's nonce: spent by another reveal (the whole one rolled back)
            raise RevealRefused("confirmation_used") from None

    async def _reveal(self, streamer_id: str, token_id: str, user_id: str, session_id: str, subjects: set[str],
                      confirmation: dict | None, confirmation_refusal: str | None) -> str:
        async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT user_id::text FROM public.streamers WHERE id = %s FOR SHARE", (streamer_id,))
            creator = await cur.fetchone()
            if creator is None or creator["user_id"] != user_id:
                raise RevealRefused("not_owner")
            await cur.execute("SELECT s.created_at > now() - make_interval(mins => %s) AS recent FROM public.sessions s "
                              "JOIN public.users u ON u.id = s.user_id WHERE s.id = %s AND s.user_id = %s "
                              "AND s.revoked_at IS NULL AND u.is_active AND u.role <> 'admin'",
                              (REVEAL_SIGN_IN_MINUTES, session_id, user_id))
            session = await cur.fetchone()
            if session is None:
                raise RevealRefused("not_owner")
            # Q-126 R3: in a restored database nothing is shown until the restore step verified that no link from
            # before the restore is usable (obs_link_restore_checks, migration 0121)
            await cur.execute("SELECT EXISTS (SELECT 1 FROM public.obs_link_restore_checks "
                              "WHERE home = public.obs_link_home()) AS verified")
            if not (await cur.fetchone())["verified"]:
                raise RevealRefused("restore_unverified")
            if subjects:
                if confirmation is None:
                    raise RevealRefused(confirmation_refusal or "google_confirmation_required")
                if confirmation["g"] not in subjects:
                    raise RevealRefused("confirmation_not_yours")
            elif not session["recent"]:
                raise RevealRefused("sign_in_again")
            await cur.execute(f"SELECT {_STATE}, token_hash, token_sealed, token_key_id FROM public.obs_tokens "
                              "WHERE id = %s AND streamer_id = %s FOR SHARE", (token_id, streamer_id))
            row = await cur.fetchone()
            if row is None:
                raise RevealRefused("not_found")
            if row["state"] != "active":
                raise RevealRefused("ended")
            if row["token_sealed"] is None:
                raise RevealRefused("not_stored")
            token = unseal(self.keys, bytes(row["token_sealed"]), row["token_key_id"], token_id, streamer_id)
            if token is None or sha256_hex(token) != row["token_hash"]:
                raise RevealRefused("key_unavailable")
            if subjects:  # spent here, so a refusal above or any failure below leaves it unspent (one transaction)
                expires = datetime.fromtimestamp(confirmation["t"] + AUTH_TIME_MAX_AGE, timezone.utc) + timedelta(days=1)
                await cur.execute("INSERT INTO public.request_nonces (nonce, user_id, expires_at) VALUES (%s, %s, %s)",
                                  (NONCE_PREFIX + confirmation["j"], user_id, expires))
            await cur.execute("INSERT INTO public.obs_link_reveals (token_id, streamer_id, user_id) VALUES (%s, %s, %s)",
                              (token_id, streamer_id, user_id))
            return token

    async def google_confirmable(self, streamer_id: str, user_id: str, session_id: str, subject: str) -> bool:
        """The confirmation's bindings at the callback: the Google subject is linked to this user, who owns the
        creator, with this session live and not an administrator's. The reveal checks them again."""
        async with self._auth() as conn, conn.cursor() as cur:
            await cur.execute("""
                SELECT EXISTS (
                    SELECT 1 FROM public.streamers st
                    JOIN public.users u ON u.id = st.user_id
                    JOIN public.sessions s ON s.user_id = u.id
                    JOIN public.user_identities i ON i.user_id = u.id
                    WHERE st.id = %s AND u.id = %s AND s.id = %s AND i.provider = 'google' AND i.provider_subject = %s
                      AND u.is_active AND u.role <> 'admin' AND s.revoked_at IS NULL
                      AND s.idle_expires_at > now() AND s.absolute_expires_at > now())
            """, (streamer_id, user_id, session_id, subject))
            return (await cur.fetchone())[0]

    async def list(self, streamer_id: str) -> list[dict]:
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(f"SELECT {_COLS} FROM public.obs_tokens WHERE streamer_id = %s "
                              "ORDER BY created_at DESC, id DESC LIMIT %s", (streamer_id, LIST_LIMIT))
            return await cur.fetchall()

    async def revoke(self, streamer_id: str, token_id: str) -> dict | None:
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(f"""
                UPDATE public.obs_tokens SET is_active = false,
                    revoked_at = CASE WHEN revoked_at IS NOT NULL AND revoked_at <= now() THEN revoked_at ELSE now() END
                WHERE id = %s AND streamer_id = %s RETURNING {_COLS}
            """, (token_id, streamer_id))
            return await cur.fetchone()
