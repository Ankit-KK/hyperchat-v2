"""SQL for user / invite / creator administration (runs as hyperchat_app; DML only)."""

from datetime import datetime

import psycopg
from psycopg import errors as pg_errors
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.admin.account_history import record
from app.auth.dependencies import CurrentUser
from app.auth.repository import burn_email_tokens, burn_reset_tokens
from app.dashboard.repository import _DONATION_COLS
from app.payments import figures
from app.stepup.grants import Grant, consume

_ADMIN_USER_COLS = """id::text, email::text, username, role, streamer_id::text, is_active,
    password_hash IS NOT NULL AS has_password, (locked_until IS NOT NULL AND locked_until > now()) AS locked,
    last_login_at, created_at"""

_INVITE_COLS = """id::text, email::text, role, streamer_id::text, invited_by::text, created_at, expires_at,
    accepted_at, revoked_at,
    CASE WHEN accepted_at IS NOT NULL THEN 'accepted' WHEN revoked_at IS NOT NULL THEN 'revoked'
         WHEN expires_at <= now() THEN 'expired' ELSE 'pending' END AS status"""

# Active admins who can actually sign in (password or linked Google identity). Used to never leave
# the platform without one.
_SIGN_IN_ADMINS = ("SELECT u.id::text FROM public.users u WHERE u.role = 'admin' AND u.is_active "
                   "AND (u.password_hash IS NOT NULL OR EXISTS "
                   "(SELECT 1 FROM public.user_identities i WHERE i.user_id = u.id))")


async def _lock_accounts(cur, by: CurrentUser, *changed: str, may_remove_admin: bool = False,
                         mode: str = "NO KEY UPDATE") -> list[str]:
    """Every account an account change needs, in id order and before its approval is spent, so two administrators who
    change each other (or end each other's sessions) queue instead of crossing: the changed ones for the change, the
    caller's as stepup_consume and admin_account_record hold it. `may_remove_admin`: when the (only) changed account is
    an administrator, also the other administrators, who must stay for the last-administrator check. `mode`: "UPDATE"
    only for a change of the address, a unique key; the default lets the foreign key check of a transaction that already
    holds the creator pass. Returns the accounts it locked."""
    locks = {by.user.id: "SHARE"}
    if may_remove_admin:
        await cur.execute("SELECT id::text FROM public.users WHERE role = 'admin' AND is_active AND EXISTS "
                          "(SELECT 1 FROM public.users t WHERE t.id = %s AND t.role = 'admin')", changed)
        locks |= {r["id"]: "SHARE" for r in await cur.fetchall()}
    locks |= dict.fromkeys(changed, mode)
    for user_id in sorted(locks):
        await cur.execute(f"SELECT 1 FROM public.users WHERE id = %s FOR {locks[user_id]}", (user_id,))
    return list(locks)


async def _keep_an_admin(cur, user_id: str, locked: list[str]) -> None:
    """LastAdminError unless an administrator other than `user_id` can sign in. Only the `locked` ones count: somebody
    promoted since then could only be locked out of order. In that instant the change is refused although one more
    administrator exists; nothing is changed, and a repeated request sees them."""
    await cur.execute(f"{_SIGN_IN_ADMINS} AND u.id = ANY(%s::uuid[]) AND u.id <> %s LIMIT 1", (locked, user_id))
    if await cur.fetchone() is None:
        raise LastAdminError()


LEGAL_ACTIVATION_REFUSED = "HCL01"  # migration 0091: streamers_legal_activation


class LastAdminError(Exception):
    """The change would leave no active admin who can sign in."""


class UnknownStreamerError(Exception):
    """users.streamer_id must reference an existing creator."""


class _AlreadySet(Exception):
    """The value was set by another request after this one had read it."""


class CreatorConflict(Exception):
    """The slug or the order prefix is already used by another creator."""

    def __init__(self, field: str) -> None:
        super().__init__(field)
        self.field = field  # "slug" | "order_prefix"


# The legacy launch defaults for a new creator (legacy docs/ADD_NEW_STREAMER.md, step 3 "Recommended: one insert
# with every launch default"). Written explicitly: some column defaults differ (e.g. telegram_moderation_enabled
# defaults to true in the schema, false at launch).
# Per-mode moderation (migration 0046): the one place a new creator's approval defaults are decided. Owner decision
# 2026-11-28 "Keep manual approval": images/GIFs and voice messages wait for a moderator, text is auto-approved. (Before
# 0046 the launch defaults wrote media_moderation_enabled = False, which auto-approved voice and media.)
NEW_CREATOR_MODERATION = {"text_approval_required": False, "voice_approval_required": True,
                          "media_approval_required": True}
LAUNCH_DEFAULTS = {
    "status": "pending", **NEW_CREATOR_MODERATION, "tts_enabled": True,
    "telegram_moderation_enabled": False, "discord_moderation_enabled": False, "leaderboard_widget_enabled": True,
    "media_upload_enabled": True,
    "min_text_amount_inr": 40, "min_tts_amount_inr": 40, "min_voice_amount_inr": 150,
    "min_hypersound_amount_inr": 30, "media_min_amount": 100, "media_max_file_size_mb": 10,
    "message_char_tiers": [{"min_amount": 40, "max_chars": 200}, {"min_amount": 100, "max_chars": 300},
                           {"min_amount": 500, "max_chars": 500}],
    "goal_is_active": False,
}
CREATOR_CLASSIFICATION = """(SELECT e.classification FROM public.creator_classification_events e
    WHERE e.streamer_id = streamers.id ORDER BY e.id DESC LIMIT 1)"""  # 0110: real, test or NULL (not classified)
_CREATOR_COLS = """id::text, streamer_slug AS slug, streamer_name AS name, status, razorpay_account, pusher_group,
    order_prefix, brand_color, text_approval_required, voice_approval_required, media_approval_required,
    user_id IS NOT NULL AS claimed, created_at"""


async def insert_creator(cur, fields: dict, pusher_groups: tuple[int, ...]) -> dict:
    """Insert a new, unclaimed creator with the legacy launch defaults on the caller's cursor (so an application
    approval creates it in the same transaction). The Pusher group is the least-loaded configured group (legacy rule;
    ties -> the lowest), 1 when none is configured. Raises CreatorConflict when the slug or the order prefix is taken
    (the unique constraints decide, so two concurrent creations of one slug can never both succeed)."""
    row = {**LAUNCH_DEFAULTS, **fields}
    row["message_char_tiers"] = Jsonb(row["message_char_tiers"])
    group = 1
    if pusher_groups:
        await cur.execute("""
            SELECT g FROM unnest(%s::int[]) AS g
            ORDER BY (SELECT count(*) FROM public.streamers s WHERE s.pusher_group = g), g LIMIT 1
        """, (list(pusher_groups),))
        group = (await cur.fetchone())["g"]
    row["pusher_group"] = group
    try:
        await cur.execute(f"INSERT INTO public.streamers ({', '.join(row)}) VALUES "
                          f"({', '.join(f'%({c})s' for c in row)}) RETURNING {_CREATOR_COLS}", row)
    except pg_errors.UniqueViolation as exc:
        name = exc.diag.constraint_name or ""
        if "order_prefix" in name:
            raise CreatorConflict("order_prefix") from None
        if "slug" in name:
            raise CreatorConflict("slug") from None
        raise
    return await cur.fetchone()


class BootstrapRefused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _like(term: str) -> str:
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class AdminRepository:
    def __init__(self, connection_factory, lifecycle_factory=None, auth_factory=None) -> None:
        self._conn = connection_factory
        self._lifecycle = lifecycle_factory  # hyperchat_lifecycle connections (creator status transitions only)
        self._auth = auth_factory or connection_factory  # hyperchat_auth (role / activity / email / bootstrap)

    # ── creators ───────────────────────────────────────────────────────────
    async def create_creator(self, by: CurrentUser, fields: dict, pusher_groups: tuple[int, ...],
                             grant: Grant | None = None) -> dict:
        """Insert a new, unclaimed creator with the legacy launch defaults, in one transaction (insert_creator). A
        step-up grant (S2) is consumed first, in the same transaction."""
        async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await consume(cur, grant)
            creator = await insert_creator(cur, fields, pusher_groups)
            await record(cur, by, "creator_created", creator["id"])
            return creator

    async def assign_owner(self, by: CurrentUser, streamer_id: str, user_id: str,
                           grant: Grant | None = None) -> tuple[str, dict | None]:
        async with self._auth() as conn:  # streamers.user_id: hyperchat_auth only (migration 0118)
            async with conn.transaction() as tx, conn.cursor(row_factory=dict_row) as cur:
                await _lock_accounts(cur, by)  # before the creator, without an approval too
                await consume(cur, grant)
                result = await self._assign_owner(cur, streamer_id, user_id)
                if result[0] == "ok":
                    await record(cur, by, "creator_owner_assigned", streamer_id, related_id=user_id)
                if grant is not None and result[0] != "ok":
                    raise psycopg.Rollback(tx)  # a refused operation never spends its grant
        return result

    async def _assign_owner(self, cur, streamer_id: str, user_id: str) -> tuple[str, dict | None]:
        """Make an existing, active user the owner of an UNCLAIMED creator (streamers.user_id, which the access
        rules require: an unclaimed creator is admin-only). Never replaces an owner. One transaction with the creator
        row locked, so two concurrent assignments cannot both win. Returns ("ok" | "not_found" | "claimed" |
        "bad_user", the creator row)."""
        await cur.execute("SELECT user_id FROM public.streamers WHERE id = %s FOR NO KEY UPDATE", (streamer_id,))
        current = await cur.fetchone()
        if current is None:
            return "not_found", None
        if current["user_id"] is not None:
            await cur.execute(f"SELECT {_CREATOR_COLS} FROM public.streamers WHERE id = %s", (streamer_id,))
            return "claimed", await cur.fetchone()
        await cur.execute("SELECT 1 FROM public.users WHERE id = %s AND is_active", (user_id,))
        if await cur.fetchone() is None:
            return "bad_user", None
        await cur.execute(f"UPDATE public.streamers SET user_id = %s WHERE id = %s RETURNING {_CREATOR_COLS}",
                          (user_id, streamer_id))
        return "ok", await cur.fetchone()

    async def transfer_owner(self, by: CurrentUser, streamer_id: str, user_id: str, expected_owner_id: str,
                             grant: Grant | None = None) -> tuple[str, dict | None, dict]:
        async with self._auth() as conn:  # as assign_owner
            async with conn.transaction() as tx, conn.cursor(row_factory=dict_row) as cur:
                result = await self._transfer_owner(cur, by, streamer_id, user_id, expected_owner_id, grant)
                if result[0] == "ok":
                    await record(cur, by, "creator_owner_transferred", streamer_id, related_id=user_id)
                    await record(cur, by, "creator_owner_removed", streamer_id,
                                 related_id=result[2]["previous_owner_id"], sessions=result[2]["sessions_revoked"])
                if grant is not None and result[0] != "ok":
                    raise psycopg.Rollback(tx)  # a refused operation never spends its grant
        return result

    async def _transfer_owner(self, cur, by: CurrentUser, streamer_id: str, user_id: str, expected_owner_id: str,
                              grant: Grant | None) -> tuple[str, dict | None, dict]:
        """D13: move a CLAIMED creator from its current owner (who must be `expected_owner_id`) to an active user, in
        one transaction. Locks: the caller's, the expected owner's and the new owner's rows in id order, the approval's,
        then the creator row FOR NO KEY UPDATE (not FOR UPDATE: a concurrent users.streamer_id change takes a key-share
        lock on it for its foreign key, which this does not block), then the sessions: every path takes accounts before
        a creator. The previous owner loses the creator: their users.streamer_id is cleared only when it links to THIS
        creator, and their sessions are revoked; nothing else on either account changes (role, email, password, identities, the new owner's link). Creator data (donations,
        payment account, settings, media, soundboard rows) is untouched; its OBS links end (0121 trigger, Q-126 R2);
        the old owner's KYC grace is revoked (migration 0023: grace is bound to its owner). Returns ("ok" | "unchanged" |
        "not_found" | "unclaimed" | "owner_changed" | "bad_user", the creator, the counts)."""
        await _lock_accounts(cur, by, expected_owner_id, user_id)
        await consume(cur, grant)
        await cur.execute("SELECT user_id::text FROM public.streamers WHERE id = %s FOR NO KEY UPDATE",
                          (streamer_id,))
        current = await cur.fetchone()
        if current is None:
            return "not_found", None, {}
        owner = current["user_id"]
        if owner is None:
            return "unclaimed", None, {}
        if owner != expected_owner_id:
            return "owner_changed", None, {}
        if owner == user_id:
            await cur.execute(f"SELECT {_CREATOR_COLS} FROM public.streamers WHERE id = %s", (streamer_id,))
            return "unchanged", await cur.fetchone(), {}
        await cur.execute("SELECT is_active FROM public.users WHERE id = %s", (user_id,))
        target = await cur.fetchone()
        if target is None or not target["is_active"]:
            return "bad_user", None, {}
        await cur.execute(f"UPDATE public.streamers SET user_id = %s WHERE id = %s RETURNING {_CREATOR_COLS}",
                          (user_id, streamer_id))
        row = await cur.fetchone()
        await cur.execute("UPDATE public.users SET streamer_id = NULL WHERE id = %s AND streamer_id = %s",
                          (owner, streamer_id))
        unlinked = cur.rowcount == 1
        await cur.execute("SELECT public.kyc_revoke_grace(%s, 'owner_changed', %s)", (streamer_id, by.user.id))
        revoked = await self._revoke_sessions(cur, owner)
        await cur.execute("SELECT count(*) AS n FROM public.obs_tokens WHERE streamer_id = %s AND is_active IS TRUE "
                          "AND (expires_at IS NULL OR expires_at > now()) "
                          "AND (revoked_at IS NULL OR revoked_at > now())", (streamer_id,))
        obs = (await cur.fetchone())["n"]
        return "ok", row, {"previous_owner_id": owner, "sessions_revoked": revoked, "old_owner_unlinked": unlinked,
                           "active_obs_tokens": obs}

    async def list_creators(self, *, query: str | None, status: str | None, classification: str | None = None,
                            limit: int, offset: int) -> tuple[list[dict], int]:
        """`classification`: real, test or unclassified (0110; administrators only, so not in _CREATOR_COLS)."""
        where, params = ["true"], []
        if query:
            where.append("(streamer_slug ILIKE %s OR streamer_name ILIKE %s)")
            params += [_like(query), _like(query)]
        if status:
            where.append("status = %s")
            params.append(status)
        if classification:
            where.append(f"COALESCE({CREATOR_CLASSIFICATION}, 'unclassified') = %s")
            params.append(classification)
        cond = " AND ".join(where)
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(f"SELECT count(*) AS n FROM public.streamers WHERE {cond}", params)
            total = (await cur.fetchone())["n"]
            await cur.execute(f"SELECT {_CREATOR_COLS}, {CREATOR_CLASSIFICATION} AS classification "
                              f"FROM public.streamers WHERE {cond} "
                              "ORDER BY streamer_slug LIMIT %s OFFSET %s", [*params, limit, offset])
            return await cur.fetchall(), total

    async def classify_creators(self, creator_ids: list[str], actor_id: str, classification: str, reason: str,
                                grant: Grant) -> str:
        """public.creator_classify (migration 0110): "classified", or a refusal code with nothing changed and the
        grant unspent."""
        async with self._conn() as conn, conn.transaction() as tx, conn.cursor() as cur:
            await consume(cur, grant)
            await cur.execute("SELECT public.creator_classify(%s::uuid[], %s, %s, %s)",
                              (creator_ids, actor_id, classification, reason))
            result = (await cur.fetchone())[0]
            if result != "classified":
                raise psycopg.Rollback(tx)
        return result

    async def list_donations(self, *, streamer_slug: str | None, limit: int,
                             after: tuple[datetime, str] | None) -> list[dict]:
        """Paid donations of every creator (or one, by slug), newest first (created_at DESC, id DESC), after the
        keyset position `after`: DashboardRepository.donations without the creator scope, plus the creator's slug.
        shortcut: the unfiltered sort has no (created_at, id) index (a scan + sort); add one if this gets slow."""
        where = ["d.payment_status = 'success'"]
        params: dict = {"limit": limit}
        if streamer_slug is not None:
            where.append("s.streamer_slug = %(slug)s")
            params["slug"] = streamer_slug
        if after is not None:
            where.append("(d.created_at, d.id) < (%(after_at)s, %(after_id)s::uuid)")
            params.update(after_at=after[0], after_id=after[1])
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(f"SELECT {_DONATION_COLS}, s.streamer_slug FROM public.donations d "
                              f"JOIN public.streamers s ON s.id = d.streamer_id {figures.REVERSAL_JOIN} "
                              f"WHERE {' AND '.join(where)} "
                              "ORDER BY d.created_at DESC, d.id DESC LIMIT %(limit)s", params)
            return await cur.fetchall()

    async def donation_block(self, streamer_id: str) -> str | None:
        """public.creator_donation_block (migration 0020): None when the creator may accept new donations."""
        async with self._conn() as conn, conn.cursor() as cur:
            await cur.execute("SELECT public.creator_donation_block(%s)", (streamer_id,))
            return (await cur.fetchone())[0]

    async def change_status(self, streamer_id: str, action: str, expected_status: str, actor_id: str,
                            reason: str | None, accounts, grant: Grant | None = None) -> tuple[str, dict | None]:
        """activate / suspend / reactivate through public.kyc_change_creator_status (migration 0023), on the
        dedicated hyperchat_lifecycle connection (the application role may not execute it): the compare-and-set, the
        checks (owner, the Razorpay account configured here, the owner's own KYC and no restriction to activate, the
        full donation rule to reactivate), the transition, grace revocation on suspension and the audit row, in one
        transaction on the locked creator row. The account is checked against this server's configuration first and
        then compare-and-set in the function. Returns ("ok" | a refusal code, the creator)."""
        if self._lifecycle is None:
            return "lifecycle_not_configured", None
        account = None
        if action == "activate":
            async with self._conn() as conn, conn.cursor() as cur:
                await cur.execute("SELECT razorpay_account FROM public.streamers WHERE id = %s", (streamer_id,))
                current = await cur.fetchone()
            if current is not None and current[0] not in accounts:
                return "account_not_configured", None
            account = current[0] if current is not None else None
        try:
            async with self._lifecycle() as conn:
                async with conn.transaction() as tx, conn.cursor() as cur:  # grant and transition: one transaction
                    await consume(cur, grant)
                    await cur.execute("SELECT public.kyc_change_creator_status(%s, %s, %s, %s, %s, %s)",
                                      (streamer_id, action, expected_status, actor_id, reason, account))
                    result = (await cur.fetchone())[0]
                    if grant is not None and result != "ok":
                        raise psycopg.Rollback(tx)
        except psycopg.errors.QueryCanceled:  # waited too long for a lock: rolled back. Not around the read below
            return "change_busy", None
        except psycopg.Error as exc:  # 0091's streamers_legal_activation: rolled back, the grant is not spent
            if exc.sqlstate != LEGAL_ACTIVATION_REFUSED:
                raise
            return "legal_acceptance_required", None
        if result != "ok":
            return result, None
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(f"SELECT {_CREATOR_COLS} FROM public.streamers WHERE id = %s", (streamer_id,))
            return "ok", await cur.fetchone()

    async def set_soundboard_eligibility(self, by: CurrentUser, streamer_id: str, enabled: bool,
                                         grant: Grant | None = None) -> bool | None:
        """streamers.soundboard_enabled (D3 eligibility only: terms acceptances are never created or removed here).
        Returns the previous value, or None for an unknown creator. A step-up grant (SEC-A) is consumed first, in the
        same transaction; an unknown creator rolls the consumption back, so the grant is not spent. The record comes before
        the change: it holds the administrator's account, and every path takes accounts before a creator."""
        try:
            async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
                await consume(cur, grant)
                await cur.execute("SELECT soundboard_enabled FROM public.streamers WHERE id = %s", (streamer_id,))
                row = await cur.fetchone()
                if row is None:
                    raise UnknownStreamerError
                if row["soundboard_enabled"] != enabled:
                    await record(cur, by, "soundboard_access_changed", streamer_id)
                    await cur.execute("UPDATE public.streamers SET soundboard_enabled = %s WHERE id = %s AND "
                                      "soundboard_enabled = %s", (enabled, streamer_id, row["soundboard_enabled"]))
                    if cur.rowcount != 1:  # another request made this very change meanwhile: undo the record
                        raise _AlreadySet
                return row["soundboard_enabled"]
        except UnknownStreamerError:
            return None
        except _AlreadySet:
            return enabled

    # ── users ──────────────────────────────────────────────────────────────
    async def list_users(self, *, query: str | None, role: str | None, active: bool | None,
                         limit: int, offset: int) -> tuple[list[dict], int]:
        where, params = ["true"], []
        if query:
            where.append("(email::text ILIKE %s OR username ILIKE %s)")
            params += [_like(query), _like(query)]
        if role:
            where.append("role = %s")
            params.append(role)
        if active is not None:
            where.append("is_active = %s")
            params.append(active)
        cond = " AND ".join(where)
        async with self._auth() as conn, conn.cursor(row_factory=dict_row) as cur:  # has_password reads the hash
            await cur.execute(f"SELECT count(*) AS n FROM public.users WHERE {cond}", params)
            total = (await cur.fetchone())["n"]
            await cur.execute(f"SELECT {_ADMIN_USER_COLS} FROM public.users WHERE {cond} "
                              "ORDER BY email LIMIT %s OFFSET %s", [*params, limit, offset])
            return await cur.fetchall(), total

    async def account(self, user_id: str) -> dict | None:
        """What identifies an account to an administrator; reads no sign-in secret, so the general role."""
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT id::text, email::text, role, is_active FROM public.users WHERE id = %s", (user_id,))
            return await cur.fetchone()

    async def user(self, user_id: str) -> dict | None:
        async with self._auth() as conn, conn.cursor(row_factory=dict_row) as cur:  # has_password reads the hash
            await cur.execute(f"SELECT {_ADMIN_USER_COLS} FROM public.users WHERE id = %s", (user_id,))
            return await cur.fetchone()

    async def update_user(self, by: CurrentUser, user_id: str, changes: dict,
                          grant: Grant | None = None) -> tuple[dict | None, list[str], int]:
        async with self._auth() as conn:
            async with conn.transaction() as tx, conn.cursor(row_factory=dict_row) as cur:
                locked = await _lock_accounts(cur, by, user_id, may_remove_admin=(
                    changes.get("role", "admin") != "admin" or changes.get("is_active") is False))
                await consume(cur, grant)
                result = await self._update_user(cur, by, user_id, changes, locked)
                if grant is not None and not result[1]:
                    raise psycopg.Rollback(tx)  # a refused operation never spends its grant
        return result

    async def _update_user(self, cur, by: CurrentUser, user_id: str, changes: dict,
                           locked: list[str]) -> tuple[dict | None, list[str], int]:
        """Apply role / is_active / streamer_id changes atomically.

        Returns (user, changed_fields, sessions_revoked). Any change revokes the user's sessions, so
        new privileges (or their loss) take effect immediately.
        """
        await cur.execute("SELECT u.id::text, u.role, u.is_active, u.streamer_id::text, "
                          "(u.password_hash IS NOT NULL OR EXISTS (SELECT 1 FROM public.user_identities i "
                          "WHERE i.user_id = u.id)) AS can_sign_in FROM public.users u WHERE u.id = %s "
                          "FOR NO KEY UPDATE OF u", (user_id,))
        current = await cur.fetchone()
        if current is None:
            return None, [], 0
        changed = [k for k in ("role", "is_active", "streamer_id") if k in changes and changes[k] != current[k]]
        if not changed:
            return await self._fetch_user(cur, user_id), [], 0

        loses_admin = (current["role"] == "admin" and current["is_active"] and current["can_sign_in"]
                       and (changes.get("role", "admin") != "admin" or changes.get("is_active", True) is False))
        if loses_admin:
            await _keep_an_admin(cur, user_id, locked)

        sets = ", ".join(f"{k} = %({k})s" for k in changed)
        try:
            await cur.execute(f"UPDATE public.users SET {sets} WHERE id = %(id)s",
                              {**{k: changes[k] for k in changed}, "id": user_id})
        except pg_errors.ForeignKeyViolation:
            raise UnknownStreamerError() from None
        if changes.get("is_active") is False:  # security audit F10: deactivation also kills open reset links
            await burn_reset_tokens(cur, user_id)
        revoked = await self._revoke_sessions(cur, user_id)  # users -> reset tokens -> sessions (lock order)
        old_new = {k: (current[k], changes[k]) for k in changed}
        link = old_new.get("streamer_id", (None, None))
        await record(cur, by, "account_changed", user_id, related_id=link[1] or link[0], fields=changed,
                     role=old_new.get("role", (None, None)), active=old_new.get("is_active", (None, None)),
                     sessions=revoked)
        return await self._fetch_user(cur, user_id), changed, revoked

    async def change_email(self, by: CurrentUser, user_id: str, email: str,
                           grant: Grant | None = None) -> tuple[str, dict | None, dict]:
        """D11: correct a user's email (admin recovery). One transaction under the user-row lock: the new address
        becomes unverified, open reset links are burned, linked Google identities are removed (they may belong to the
        old address's holder; an ordinary user re-links by verified email, an administrator only through the operator, migration 0026) and every session is revoked. Nothing is
        written unless all of it is. `email` is already normalized. Returns ("ok" | "unchanged" | "not_found" |
        "email_taken" | "invite_pending", the user, the counts). Raises LastAdminError when removing the identities
        would leave no active admin who can sign in. The unique constraint decides races for one address. Lock order
        as update_user: users -> reset tokens / identities -> sessions."""
        try:
            async with self._auth() as conn:
                async with conn.transaction() as tx, conn.cursor(row_factory=dict_row) as cur:
                    locked = await _lock_accounts(cur, by, user_id, may_remove_admin=True, mode="UPDATE")
                    await consume(cur, grant)
                    result = await self._change_email(cur, user_id, email, locked)
                    if result[0] == "ok":
                        await record(cur, by, "account_email_changed", user_id, sessions=result[2]["sessions_revoked"])
                        if result[1]["role"] == "admin" and result[2]["identities_removed"]:
                            await record(cur, by, "google_account_unlinked", user_id)
                    if grant is not None and result[0] != "ok":
                        raise psycopg.Rollback(tx)  # a refused change never spends its grant
            return result
        except pg_errors.UniqueViolation:
            return "email_taken", None, {}

    async def _change_email(self, cur, user_id: str, email: str, locked: list[str]) -> tuple[str, dict | None, dict]:
        await cur.execute("SELECT u.role, u.is_active, u.password_hash IS NOT NULL AS has_password, "
                          "u.email = %s AS same FROM public.users u WHERE u.id = %s FOR UPDATE",
                          (email, user_id))
        current = await cur.fetchone()
        if current is None:
            return "not_found", None, {}
        if current["same"]:  # citext: equal ignoring case
            return "unchanged", await self._fetch_user(cur, user_id), {}
        await cur.execute("SELECT 1 FROM public.user_invites WHERE email = %s AND accepted_at IS NULL "
                          "AND revoked_at IS NULL AND expires_at > now()", (email,))
        if await cur.fetchone():  # accepting it would upsert onto this account by email
            return "invite_pending", None, {}
        await cur.execute("SELECT count(*) AS n FROM public.user_identities WHERE user_id = %s", (user_id,))
        identities = (await cur.fetchone())["n"]
        if (identities and current["role"] == "admin" and current["is_active"]
                and not current["has_password"]):  # Google was this admin's only way in
            await _keep_an_admin(cur, user_id, locked)
        await cur.execute("UPDATE public.users SET email = %s, email_verified_at = NULL, email_verified_via = NULL "
                          "WHERE id = %s", (email, user_id))
        burned = await burn_reset_tokens(cur, user_id)
        await burn_email_tokens(cur, user_id)  # 0051: a link sent to the old address must not verify the new one
        await cur.execute("DELETE FROM public.user_identities WHERE user_id = %s", (user_id,))
        revoked = await self._revoke_sessions(cur, user_id)
        return "ok", await self._fetch_user(cur, user_id), {
            "sessions_revoked": revoked, "reset_tokens_burned": burned, "identities_removed": identities}

    async def revoke_sessions(self, by: CurrentUser, user_id: str) -> int:
        """On hyperchat_auth: hyperchat_app may not lock an account row (migration 0118)."""
        async with self._auth() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await _lock_accounts(cur, by, user_id)
            revoked = await self._revoke_sessions(cur, user_id)
            if revoked:
                await record(cur, by, "sessions_ended", user_id, sessions=revoked)
            return revoked

    @staticmethod
    async def _revoke_sessions(cur, user_id: str) -> int:
        await cur.execute("UPDATE public.sessions SET revoked_at = now() WHERE user_id = %s AND revoked_at IS NULL",
                          (user_id,))
        return cur.rowcount

    @staticmethod
    async def _fetch_user(cur, user_id: str) -> dict:
        await cur.execute(f"SELECT {_ADMIN_USER_COLS} FROM public.users WHERE id = %s", (user_id,))
        return await cur.fetchone()

    # ── invites ────────────────────────────────────────────────────────────
    async def list_invites(self, *, status: str, limit: int, offset: int) -> tuple[list[dict], int]:
        cond = ("accepted_at IS NULL AND revoked_at IS NULL AND expires_at > now()" if status == "pending"
                else "true")
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(f"SELECT count(*) AS n FROM public.user_invites WHERE {cond}")
            total = (await cur.fetchone())["n"]
            await cur.execute(f"SELECT {_INVITE_COLS} FROM public.user_invites WHERE {cond} "
                              "ORDER BY created_at DESC, id LIMIT %s OFFSET %s", (limit, offset))
            return await cur.fetchall(), total

    async def revoke_invite(self, by: CurrentUser, invite_id: str) -> str:
        """'ok' when revoked now, 'not_found', or the invite's current status when it cannot be revoked."""
        async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("UPDATE public.user_invites SET revoked_at = now() WHERE id = %s "
                              "AND accepted_at IS NULL AND revoked_at IS NULL RETURNING id", (invite_id,))
            if await cur.fetchone():
                await record(cur, by, "invitation_withdrawn", invite_id)
                return "ok"
            await cur.execute(f"SELECT {_INVITE_COLS} FROM public.user_invites WHERE id = %s", (invite_id,))
            row = await cur.fetchone()
            return row["status"] if row else "not_found"

    # ── bootstrap ──────────────────────────────────────────────────────────
    async def bootstrap_admin(self, email: str, password_hash: str) -> str:
        """Create a NEW admin account, only while no admin can sign in. Insert-only (migration 0024): an existing
        account with the address, including one inserted concurrently, is refused (account_exists), so no identity,
        reset link or session prepared on an existing row can come with the privilege."""
        async with self._auth() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(f"{_SIGN_IN_ADMINS} ORDER BY u.id FOR SHARE OF u")
            if await cur.fetchall():
                raise BootstrapRefused("admin_exists")
            await cur.execute("""
                INSERT INTO public.users (email, password_hash, role, is_active, email_verified_at, email_verified_via,
                                          password_changed_at)
                VALUES (%s, %s, 'admin', true, now(), 'bootstrap', now())
                ON CONFLICT (email) DO NOTHING
                RETURNING id::text
            """, (email, password_hash))
            row = await cur.fetchone()
            if row is None:
                raise BootstrapRefused("account_exists")
            return row["id"]


def iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None
