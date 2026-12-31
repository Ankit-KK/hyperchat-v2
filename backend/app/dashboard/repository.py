"""SQL for the creator dashboard (runs as hyperchat_app; DML only).

Every query is scoped by streamer_id: a donation or moderator id from another creator never matches.
Indexes used (no new index in Phase 5):
  settings             streamers primary key                                    1 row
  donations / export   donations_streamer_created_idx (streamer_id, created_at DESC)
  stats / queue count  donations_streamer_status_idx (streamer_id, payment_status, moderation_status)
  is_donor_banned      banned_donors_name_idx (donor_name_lower) WHERE is_active = true
  donor totals         UNIQUE (streamer_id, donator_name_lower)
  moderators           streamers_moderators_unique_active (streamer_id, telegram_user_id) prefix
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import psycopg
from psycopg import errors as pg_errors
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.dashboard.moderation import Step, TextShown, transition
from app.dashboard.validation import WRITABLE_SETTINGS
from app.jobs.queue import enqueue
from app.payments import figures
from app.realtime import outbox
from app.stepup.actions import StepUp, signable
from app.stepup.grants import StepUpRefused, consume

# Nullable booleans / mode are served with their column default, as Phase 4 does for the public API.
_SETTINGS_COLS = """streamer_slug AS slug, streamer_name AS name, status,
    text_approval_required, voice_approval_required, media_approval_required,
    COALESCE(telegram_moderation_enabled, true) AS telegram_moderation_enabled,
    COALESCE(discord_moderation_enabled, false) AS discord_moderation_enabled,
    COALESCE(tts_enabled, true) AS tts_enabled, tts_language_boost, el_voice_id,
    COALESCE(media_upload_enabled, false) AS media_upload_enabled,
    min_text_amount_inr AS message_min_amount, min_voice_amount_inr AS voice_min_amount, media_min_amount,
    message_char_tiers,
    (SELECT COALESCE(jsonb_agg(jsonb_build_object('min_amount', t.min_amount_inr,
                                                  'max_duration_seconds', t.max_duration_seconds)
                               ORDER BY t.min_amount_inr), '[]'::jsonb)
     FROM public.streamer_voice_tiers t WHERE t.streamer_id = streamers.id AND t.is_active) AS voice_tiers,
    brand_color, alert_box_scale, alert_overlay_id, leaderboard_overlay_id, goal_overlay_id,
    overlay_adjust_mode, leaderboard_bg_enabled,
    COALESCE(leaderboard_widget_enabled, true) AS leaderboard_widget_enabled,
    goal_name, goal_target_amount, COALESCE(goal_is_active, false) AS goal_is_active, goal_activated_at,
    hypersound_enabled, ai_sfx_enabled, ai_music_enabled, ai_sfx_min_amount_inr AS ai_sfx_min_amount,
    ai_music_min_amount_inr AS ai_music_min_amount, ai_sfx_seconds, ai_music_seconds, preferred_gateway"""

# Column types of the writable settings: parameters are cast so that IS DISTINCT FROM compares values
# exactly as stored (e.g. numeric 1.00 equals 1.0).
SETTINGS_SQL_TYPES = {
    "text_approval_required": "boolean", "voice_approval_required": "boolean", "media_approval_required": "boolean",
    "telegram_moderation_enabled": "boolean", "discord_moderation_enabled": "boolean",
    "tts_enabled": "boolean", "alert_box_scale": "numeric",
    "goal_is_active": "boolean", "goal_name": "text", "goal_target_amount": "numeric",
    "media_upload_enabled": "boolean",
    "tts_language_boost": "text", "alert_overlay_id": "smallint", "leaderboard_overlay_id": "smallint",
    "overlay_adjust_mode": "boolean", "leaderboard_bg_enabled": "boolean", "goal_overlay_id": "smallint",
    "brand_color": "text", "leaderboard_widget_enabled": "boolean", "el_voice_id": "text",
    "message_min_amount": "numeric", "voice_min_amount": "numeric", "media_min_amount": "numeric",
    "message_char_tiers": "jsonb",
    "hypersound_enabled": "boolean", "ai_sfx_enabled": "boolean", "ai_music_enabled": "boolean",
    "ai_sfx_min_amount": "numeric", "ai_music_min_amount": "numeric", "ai_sfx_seconds": "smallint",
    "ai_music_seconds": "smallint",
    "preferred_gateway": "text",
}
# PAY-14 fields stored under their existing legacy column names (the ones checkout and public pricing read).
SETTINGS_COLUMNS = {"message_min_amount": "min_text_amount_inr", "voice_min_amount": "min_voice_amount_inr",
                    "ai_sfx_min_amount": "ai_sfx_min_amount_inr", "ai_music_min_amount": "ai_music_min_amount_inr"}
VOICE_TIERS = "voice_tiers"  # not a streamers column: the creator's rows in streamer_voice_tiers


# Migration 0047: the audio job recorded a moderation block for this AI request (the alert played silence)
_AI_BLOCKED = ("(d.ai_kind IS NOT NULL AND EXISTS (SELECT 1 FROM public.tts_moderation_audit a "
               "WHERE a.donation_id = d.id AND a.blocked))")
# PAY-15 stage 5 (S5-D1): reversed_inr / net_inr (stage 4 figures) and the coarse reversal_flag, from the donation's
# accounting state; every query selecting these columns joins it (figures.REVERSAL_JOIN) inside its creator scope.
# A stored media address never leaves in a list, only whether there is one (has_*). An empty address counts
# as none, and an AI sound is ai_kind, not has_hypersound. POST .../donations/{id}/media signs one donation's media.
# The four old names carry the word 'stored' or null, for pages opened before has_* existed.
_MEDIA_COLS = ", ".join(
    f"COALESCE(d.{column}, '') <> '' AS {flag}, CASE WHEN COALESCE(d.{column}, '') <> '' THEN 'stored' END AS {column}"
    for column, flag in (("voice_message_url", "has_voice"), ("tts_audio_url", "has_tts"),
                         ("hypersound_url", "has_hypersound"), ("media_url", "has_media")))
_DONATION_COLS = f"""d.id::text AS donation_id, d.donor_name, d.amount, d.currency, d.amount_inr, d.message,
    d.message_visible, {_MEDIA_COLS}, d.media_type, d.moderation_status, d.created_at, d.ai_kind,
    CASE WHEN {_AI_BLOCKED} THEN NULL ELSE d.ai_prompt END AS ai_prompt, {_AI_BLOCKED} AS ai_blocked,
    {figures.REVERSED_INR} AS reversed_inr,
    {figures.NET_INR} AS net_inr, {figures.REVERSAL_FLAG} AS reversal_flag"""
_QUEUE_COLS = _DONATION_COLS + """, d.approved_at, d.approved_by_label,
    EXISTS (SELECT 1 FROM public.banned_donors b WHERE b.streamer_id = d.streamer_id AND b.is_active = true
            AND b.donor_name_lower = lower(d.donor_name)) AS is_donor_banned"""


_BAN_COLS = """id::text AS ban_id, donor_name, banned_by_name, reason, is_active, created_at, unbanned_at,
    unbanned_by_label"""

# D-M7: what a creator may change on a moderator (exactly what the bots check at click time, app.bots.permissions).
MODERATOR_PERMISSIONS = ("role", "can_approve", "can_reject", "can_hide_message", "can_ban", "can_replay")

_MODERATOR_COLS = """id::text AS moderator_id, mod_name, telegram_user_id, discord_user_id,
    COALESCE(role::text, 'moderator') AS role, COALESCE(can_approve, true) AS can_approve,
    COALESCE(can_reject, true) AS can_reject, COALESCE(can_hide_message, true) AS can_hide_message,
    COALESCE(can_ban, false) AS can_ban, COALESCE(can_replay, true) AS can_replay, is_active, created_at,
    last_action_at"""


@dataclass(frozen=True)
class BotActor:
    """A moderator acting through a bot (Phase 11): recorded as action_source telegram | discord with the moderator
    row and the platform user id; the moderator's last_action_at / total_actions are updated in the same transaction."""
    platform: str        # "telegram" | "discord"
    moderator_id: str
    platform_user_id: str


class DuplicateModerator(Exception):
    """An active moderator of this creator already has the Telegram or Discord id."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind  # "telegram" | "discord"


def _db_value(value):
    # JSON numbers arrive as float; numeric columns get the exact decimal the client wrote. Lists are jsonb tiers.
    if isinstance(value, list):
        return Jsonb(value)
    return Decimal(repr(value)) if isinstance(value, float) else value


class DashboardRepository:
    def __init__(self, connection_factory) -> None:
        self._conn = connection_factory

    async def _all(self, sql: str, params: dict | tuple | None = None) -> list[dict]:
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params or None)
            return await cur.fetchall()

    async def _one(self, sql: str, params: dict | tuple | None = None) -> dict | None:
        rows = await self._all(sql, params)
        return rows[0] if rows else None

    # ── G1 settings ────────────────────────────────────────────────────────
    async def settings(self, streamer_id: str) -> dict | None:
        return await self._one(f"SELECT {_SETTINGS_COLS} FROM public.streamers WHERE id = %s", (streamer_id,))

    async def update_settings(self, streamer_id: str, changes: dict) -> tuple[dict | None, list[str]]:
        """Write only the settings whose value differs (compared by PostgreSQL under a row lock).

        Returns (settings row, changed fields). When nothing differs, no UPDATE runs, so updated_at
        is untouched.

        D-G: goal_activated_at is stamped here with the database clock (now(), timestamptz) on a real
        activation only: goal_is_active set to true while it was false/NULL, or while no activation time
        exists (imported rows). It is never taken from the client and never moved by other edits.

        PAY-14: voice_tiers replaces the creator's streamer_voice_tiers rows (inactive ones included) in the same
        transaction, under the same row lock, only when the active set differs.
        """
        cols = [c for c in WRITABLE_SETTINGS if c in changes and c != VOICE_TIERS]
        params = {**{c: _db_value(changes[c]) for c in cols}, "id": streamer_id}
        col = {c: SETTINGS_COLUMNS.get(c, c) for c in cols}
        differs = [f"({col[c]} IS DISTINCT FROM %({c})s::{SETTINGS_SQL_TYPES[c]}) AS {c}" for c in cols]
        async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(f"SELECT {', '.join([*differs, 'goal_activated_at IS NULL AS unstamped'])} "
                              "FROM public.streamers WHERE id = %(id)s FOR UPDATE", params)
            diff = await cur.fetchone()
            if diff is None:
                return None, []
            changed = [c for c in cols if diff[c]]
            sets = [f"{col[c]} = %({c})s::{SETTINGS_SQL_TYPES[c]}" for c in changed]
            if VOICE_TIERS in changes and await self._replace_voice_tiers(cur, streamer_id, changes[VOICE_TIERS]):
                changed.append(VOICE_TIERS)
                sets.append("updated_at = now()")  # G7: the creator's page changed (app.public.revalidate reads it)
            if changes.get("goal_is_active") is True and ("goal_is_active" in changed or diff["unstamped"]):
                sets.append("goal_activated_at = now()")
                changed.append("goal_activated_at")
            if sets:
                await cur.execute(f"UPDATE public.streamers SET {', '.join(sets)} WHERE id = %(id)s", params)
            if changed:
                await outbox.emit_settings_changed(cur, streamer_id, changed)  # Phase 9: live overlay settings
            await cur.execute(f"SELECT {_SETTINGS_COLS} FROM public.streamers WHERE id = %(id)s", params)
            return await cur.fetchone(), changed

    async def change_name(self, streamer_id: str, name: str, *, actor_user_id: str, via: str, max_changes: int,
                          window_days: int, stepup: StepUp | None = None) -> tuple[str, int] | None:
        """T19: (result, changes remaining in the window) or None when the creator is gone. Under the creator's row
        lock, so concurrent requests count each other: 'unchanged' (same name, nothing written), 'limited' (the
        window's changes are used up, nothing written) or 'applied' (streamers and its audit row, one transaction).
        `stepup`: an administrator's; its approval names the old and the new name and is spent only by a change. It is
        spent before the creator is locked (every path takes accounts before a creator), so everything is asked again
        under the lock: anything but a change of the very name it was given for rolls it back."""
        params = {"id": streamer_id, "name": name, "actor": actor_user_id, "via": via, "days": window_days}

        async def look(cur, lock: str = "") -> tuple[str | None, int, tuple[str, int] | None]:
            """(the name now, changes left, the answer when nothing is to be changed)."""
            await cur.execute(f"SELECT streamer_name FROM public.streamers WHERE id = %(id)s {lock}", params)
            row = await cur.fetchone()
            await cur.execute("SELECT count(*) AS n FROM public.streamer_name_changes WHERE streamer_id = %(id)s "
                              "AND created_at > now() - make_interval(days => %(days)s)", params)
            left = max(max_changes - (await cur.fetchone())["n"], 0)
            old = row["streamer_name"] if row else None
            return old, left, ("unchanged", left) if old == name else ("limited", 0) if left == 0 else None

        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            async with conn.transaction() as tx:
                if via == "admin":
                    approved, _, answer = await look(cur)
                    if approved is None:
                        return None
                    if answer:
                        return answer
                    await consume(cur, stepup.require(f"creator:{streamer_id}", {
                        "name": name, "old_name": signable(approved, "old_name")}))
                old, left, answer = await look(cur, "FOR NO KEY UPDATE")
                if old is None or answer:
                    raise psycopg.Rollback(tx)  # nothing changes, so the approval is not spent
                if via == "admin" and old != approved:
                    raise StepUpRefused("mismatch")  # as an approval that names another old name
                # updated_at: the creator's page changed (app.public.revalidate reads it); streamers has no trigger for it
                await cur.execute("UPDATE public.streamers SET streamer_name = %(name)s, updated_at = now() "
                                  "WHERE id = %(id)s", params)
                await cur.execute("INSERT INTO public.streamer_name_changes (streamer_id, old_name, new_name, "
                                  "actor_user_id, actor_via) VALUES (%(id)s, %(old)s, %(name)s, %(actor)s, %(via)s)",
                                  {**params, "old": old})
                return "applied", left - 1
            return answer if old is not None else None

    @staticmethod
    async def _replace_voice_tiers(cur, streamer_id: str, tiers: list[dict]) -> bool:
        """Make the creator's tiers exactly `tiers` (all active); False when the active set already is that."""
        await cur.execute("SELECT min_amount_inr, max_duration_seconds, is_active FROM public.streamer_voice_tiers "
                          "WHERE streamer_id = %s ORDER BY min_amount_inr", (streamer_id,))
        current = [(r["min_amount_inr"], r["max_duration_seconds"]) for r in await cur.fetchall() if r["is_active"]]
        if current == [(t["min_amount"], t["max_duration_seconds"]) for t in tiers]:
            return False
        await cur.execute("DELETE FROM public.streamer_voice_tiers WHERE streamer_id = %s", (streamer_id,))
        if tiers:
            await cur.executemany("INSERT INTO public.streamer_voice_tiers (streamer_id, min_amount_inr, "
                                  "max_duration_seconds, is_active) VALUES (%s, %s, %s, true)",
                                  [(streamer_id, t["min_amount"], t["max_duration_seconds"]) for t in tiers])
        return True

    # ── G2 donations (paid only) ───────────────────────────────────────────
    async def donations(self, streamer_id: str, *, statuses: tuple[str, ...] | None, limit: int,
                        after: tuple[datetime, str] | None, queue: bool = False) -> list[dict]:
        """Paid donations, newest first (created_at DESC, id DESC), after the keyset position `after`.
        `queue` adds the moderation columns (approved_at, approved_by_label, is_donor_banned)."""
        where = ["d.streamer_id = %(sid)s", "d.payment_status = 'success'"]
        params: dict = {"sid": streamer_id, "limit": limit}
        if statuses is not None:
            where.append("d.moderation_status = ANY(%(statuses)s)")
            params["statuses"] = list(statuses)
        if after is not None:
            where.append("(d.created_at, d.id) < (%(after_at)s, %(after_id)s::uuid)")
            params.update(after_at=after[0], after_id=after[1])
        columns = _QUEUE_COLS if queue else _DONATION_COLS
        return await self._all(f"SELECT {columns} FROM public.donations d {figures.REVERSAL_JOIN} "
                               f"WHERE {' AND '.join(where)} "
                               "ORDER BY d.created_at DESC, d.id DESC LIMIT %(limit)s", params)

    async def agency_partnership(self, streamer_id: str) -> dict | None:
        """The creator's one partnership (user_signups.streamer_id and agency_affiliations.signup_id are UNIQUE). Review
        stages collapse into 'pending' and a refusal is 'closed', as the agency portal shows them; no reason, rate or
        match result is read."""
        return await self._one("""
            SELECT g.name AS agency_name, f.accepted_at, f.terminated_at,
                   CASE WHEN f.state IN ('needs_admin_review', 'pending_identity') THEN 'pending'
                        WHEN f.state IN ('active', 'terminated') THEN f.state ELSE 'closed' END AS status
            FROM public.user_signups s JOIN public.agency_affiliations f ON f.signup_id = s.id
            JOIN public.agencies g ON g.id = f.agency_id
            WHERE s.streamer_id = %s
        """, (streamer_id,))

    async def reserves(self, streamer_id: str) -> list[dict]:
        return (await self._one("SELECT public.ledger_creator_reserve_own(%s) AS r", (streamer_id,)))["r"]

    async def donation_stats(self, streamer_id: str, *, day: tuple[datetime, datetime],
                             month: tuple[datetime, datetime]) -> dict:
        # PAY-15 stage 4 (S4-D2, S4-D4): revenue is NET of applied reversals; the reversed sums are reported next to
        # it. Each donation's reversal is rounded down to the paisa before any sum, in the bucket of its created_at.
        in_day = "x.created_at >= %(day_start)s AND x.created_at < %(day_end)s"
        in_month = "x.created_at >= %(month_start)s AND x.created_at < %(month_end)s"
        return await self._one(f"""
            SELECT COALESCE(sum(x.net), 0) AS total_revenue_inr, count(*) AS total_donations,
                   COALESCE(sum(x.net) FILTER (WHERE {in_day}), 0) AS today_revenue_inr,
                   COALESCE(sum(x.net) FILTER (WHERE {in_month}), 0) AS month_revenue_inr,
                   COALESCE(sum(x.reversed), 0) AS total_reversed_inr,
                   COALESCE(sum(x.reversed) FILTER (WHERE {in_day}), 0) AS today_reversed_inr,
                   COALESCE(sum(x.reversed) FILTER (WHERE {in_month}), 0) AS month_reversed_inr
            FROM (SELECT d.created_at, {figures.REVERSED_INR} AS reversed, {figures.NET_INR} AS net
                  FROM public.donations d {figures.REVERSAL_JOIN}
                  WHERE d.streamer_id = %(sid)s AND d.payment_status = 'success') x
        """, {"sid": streamer_id, "day_start": day[0], "day_end": day[1], "month_start": month[0],
              "month_end": month[1]})

    async def export_rows(self, streamer_id: str, *, start: datetime, end: datetime, limit: int) -> list[dict]:
        """Paid donations with start <= created_at < end, newest first (no order ids: D6). amount_inr stays gross;
        reversed_inr and net_inr (PAY-15 stage 4, S4-D3) come from app.payments.figures."""
        return await self._all(f"""
            SELECT d.created_at, d.donor_name, d.amount, d.currency, d.amount_inr,
                   {figures.REVERSED_INR} AS reversed_inr, {figures.NET_INR} AS net_inr
            FROM public.donations d {figures.REVERSAL_JOIN}
            WHERE d.streamer_id = %s AND d.payment_status = 'success' AND d.created_at >= %s AND d.created_at < %s
            ORDER BY d.created_at DESC, d.id DESC LIMIT %s
        """, (streamer_id, start, end, limit))

    # ── G3 moderation ──────────────────────────────────────────────────────
    async def pending_count(self, streamer_id: str) -> int:
        row = await self._one("SELECT count(*) AS n FROM public.donations WHERE streamer_id = %s "
                              "AND payment_status = 'success' AND moderation_status = 'pending'", (streamer_id,))
        return row["n"]

    async def moderate(self, streamer_id: str, donation_id: str, action: str, *, actor_user_id: str | None,
                       actor_label: str, notes: str | None, bot: BotActor | None = None,
                       only_if_hidden: bool = False) -> tuple[str, Step, dict] | None:
        """One action in ONE transaction: lock the donation (scoped to the creator), decide with
        transition(), then write the donation, the donor total, the ban and the audit row.

        The SHARED moderation core (Phase 11): the dashboard (bot=None) and the Telegram / Discord bots (bot=BotActor)
        all moderate through here, with the same state machine, audio job and realtime events.

        Returns (previous status, step, donation row), or None when this creator has no such donation.
        only_if_hidden (the bots' approve_hidden button): TextShown instead of an approval when the text is visible.
        NotPaid (raised by transition) and TextShown roll back with nothing written; so does any other error.
        Concurrent actions on one donation serialise on the row lock: the second sees the new state.
        """
        async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT donor_name, amount_inr, payment_status, moderation_status, message_visible "
                              "FROM public.donations WHERE id = %s AND streamer_id = %s FOR UPDATE",
                              (donation_id, streamer_id))
            current = await cur.fetchone()
            if current is None:
                return None
            banned = False
            if action == "ban_donor":
                # Two bans of one donor (e.g. on two of their donations) must not both insert a ban.
                await cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s::text || lower(%s::text), 0))",
                                  (f"hyperchat:ban:{streamer_id}:", current["donor_name"]))
                banned = await self._donor_banned(cur, streamer_id, current["donor_name"])
            step = transition(action, payment_status=current["payment_status"],
                              moderation_status=current["moderation_status"],
                              message_visible=current["message_visible"], donor_banned=banned)
            if step.approve and only_if_hidden and current["message_visible"]:
                raise TextShown()  # under the row lock: an unhide has either committed before this or waits
            if step.result == "applied":
                # The audit row is written BEFORE _write_donation: migration 0055's donations_moderation_audit_guard
                # refuses a runtime-role moderation_status change (the UPDATE in _write_donation) that has no matching
                # moderation_actions row, so a silent flip is impossible. An immediate trigger cannot see a row
                # inserted after the UPDATE, so the audit row goes first.
                if bot is None:
                    await self._record_action(cur, streamer_id, donation_id, action, current["moderation_status"],
                                              step.new_status, actor_user_id, actor_label, notes)
                else:
                    await self._record_bot_action(cur, streamer_id, donation_id, action, current["moderation_status"],
                                                  step.new_status, bot, actor_label)
                await self._write_donation(cur, streamer_id, donation_id, current, step, actor_label)
                # the donor total follows from this UPDATE: the donations credit writer (migration 0031)
                if step.ban:
                    await self._insert_ban(cur, streamer_id, current["donor_name"], actor_label, notes)
                if step.approve:  # Phase 8: the audio job commits with the approval (or neither does)
                    await enqueue(cur, "donation_audio", donation_id, {"donation_id": donation_id})
                # Phase 9: the realtime events commit with the action (or neither does).
                await outbox.emit(cur, streamer_id, "donation-updated", subject_id=donation_id,
                                  facts={"action": action, "previous_status": current["moderation_status"]})
                if step.totals_delta:
                    await outbox.emit_totals_changed(cur, streamer_id)
            await cur.execute(f"SELECT {_QUEUE_COLS} FROM public.donations d {figures.REVERSAL_JOIN} "
                              "WHERE d.id = %s", (donation_id,))
            return current["moderation_status"], step, await cur.fetchone()

    @staticmethod
    async def _donor_banned(cur, streamer_id: str, donor_name: str) -> bool:
        await cur.execute("SELECT EXISTS (SELECT 1 FROM public.banned_donors WHERE streamer_id = %s "
                          "AND is_active = true AND donor_name_lower = lower(%s)) AS banned", (streamer_id, donor_name))
        return (await cur.fetchone())["banned"]

    async def _write_donation(self, cur, streamer_id: str, donation_id: str, current: dict, step: Step,
                              actor_label: str) -> None:
        if not step.approve and (step.new_status, step.message_visible) == (current["moderation_status"],
                                                                            current["message_visible"]):
            return  # e.g. a ban on an already rejected donation: only the ban row is new
        sets = ["moderation_status = %(status)s", "message_visible = %(visible)s"]
        if step.approve:
            sets += ["approved_at = now()", "audio_scheduled_at = now()", "approved_by_label = %(label)s",
                     "approved_by_moderator_id = NULL"]
        await cur.execute(f"UPDATE public.donations SET {', '.join(sets)} WHERE id = %(id)s AND streamer_id = %(sid)s",
                          {"status": step.new_status, "visible": step.message_visible, "label": actor_label,
                           "id": donation_id, "sid": streamer_id})

    async def _insert_ban(self, cur, streamer_id: str, donor_name: str, actor_label: str, notes: str | None) -> None:
        await cur.execute("INSERT INTO public.banned_donors (streamer_id, donor_name, banned_by_moderator_id, "
                          "banned_by_name, reason, is_active) VALUES (%s, %s, NULL, %s, %s, true)",
                          (streamer_id, donor_name, actor_label, notes))

    # ── D-R8 / D-M6 ban list and unban by id ───────────────────────────────
    async def banned_donors(self, streamer_id: str, limit: int) -> tuple[list[dict], int]:
        """The creator's active bans, newest first (at most `limit`), and how many there are in total."""
        rows = await self._all(f"SELECT {_BAN_COLS} FROM public.banned_donors WHERE streamer_id = %s "
                               "AND is_active = true ORDER BY created_at DESC, id DESC LIMIT %s", (streamer_id, limit))
        total = await self._one("SELECT count(*) AS n FROM public.banned_donors WHERE streamer_id = %s "
                                "AND is_active = true", (streamer_id,))
        return rows, total["n"]

    async def unban(self, streamer_id: str, ban_id: str, *, actor_user_id: str | None,
                    actor_label: str) -> tuple[int, dict] | None:
        """Lift a ban by id, in ONE transaction: every active ban of that donor name for this creator becomes
        inactive (legacy data can hold duplicates; leaving one active would keep the donor banned) and records who
        and when. Takes the same per-creator, per-donor lock as ban_donor, so a ban and an unban of one donor never
        interleave. Only a ban that is still active acts: a stale id (lifted already, e.g. a retried request or an old
        page) changes nothing, so it can never lift a NEWER ban of the same donor made since. Returns (bans
        deactivated, the ban row), or None when this creator has no such ban."""
        async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            # No row lock before the per-donor lock: two unbans of different ban ids of one name (legacy duplicates)
            # would otherwise each hold a row the other's UPDATE needs while waiting for the lock (a deadlock). The
            # donor name of a ban never changes, so reading it unlocked is safe.
            await cur.execute("SELECT donor_name FROM public.banned_donors WHERE id = %s AND streamer_id = %s",
                              (ban_id, streamer_id))
            ban = await cur.fetchone()
            if ban is None:
                return None
            await cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s::text || lower(%s::text), 0))",
                              (f"hyperchat:ban:{streamer_id}:", ban["donor_name"]))
            # Every write to this donor's bans holds the lock above, so this read is current.
            await cur.execute(f"SELECT {_BAN_COLS} FROM public.banned_donors WHERE id = %s", (ban_id,))
            row = await cur.fetchone()
            if not row["is_active"]:
                return 0, row
            await cur.execute("""
                UPDATE public.banned_donors SET is_active = false, updated_at = now(), unbanned_at = now(),
                    unbanned_by_label = %s, unbanned_by_user_id = %s
                WHERE streamer_id = %s AND is_active = true AND donor_name_lower = lower(%s)
            """, (actor_label, actor_user_id, streamer_id, ban["donor_name"]))
            deactivated = cur.rowcount
            await cur.execute(f"SELECT {_BAN_COLS} FROM public.banned_donors WHERE id = %s", (ban_id,))
            return deactivated, await cur.fetchone()

    async def _record_action(self, cur, streamer_id: str, donation_id: str, action: str, previous: str, new: str,
                             actor_user_id: str | None, actor_label: str, notes: str | None) -> None:
        # created_at = clock_timestamp(), not the column default now() (the transaction START, taken before this
        # transaction waited for the donation's row lock): the audit rows of one donation sort in the order the
        # actions were applied, also when they raced.
        await cur.execute("""
            INSERT INTO public.moderation_actions (streamer_id, moderator_id, moderator_telegram_id, moderator_name,
                donation_id, action_type, action_source, previous_status, new_status, notes, actor_user_id, created_at)
            VALUES (%s, NULL, NULL, %s, %s, %s, 'dashboard', %s, %s, %s, %s, clock_timestamp())
        """, (streamer_id, actor_label, donation_id, action, previous, new, notes, actor_user_id))

    @staticmethod
    async def _record_bot_action(cur, streamer_id: str, donation_id: str, action: str, previous: str, new: str,
                                 bot: BotActor, actor_label: str) -> None:
        # One audit row per APPLIED action, so a decision repeated after a reversal (reject, approve, reject) is
        # recorded every time (migration 0015 dropped the unique index that silently swallowed it). Duplicates never
        # get here: a redelivered webhook is dropped by its update / interaction id nonce, and the same action on a
        # donation already in that state is "unchanged" (no audit row, no counter). created_at: see _record_action.
        await cur.execute("""
            INSERT INTO public.moderation_actions (streamer_id, moderator_id, moderator_telegram_id, moderator_name,
                donation_id, action_type, action_source, previous_status, new_status, notes, actor_user_id, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, NULL, clock_timestamp())
        """, (streamer_id, bot.moderator_id, bot.platform_user_id, actor_label, donation_id, action, bot.platform,
              previous, new))
        await cur.execute("UPDATE public.streamers_moderators SET last_action_at = now(), "
                          "total_actions = COALESCE(total_actions, 0) + 1 WHERE id = %s AND streamer_id = %s",
                          (bot.moderator_id, streamer_id))

    # ── G4 moderators ──────────────────────────────────────────────────────
    async def moderators(self, streamer_id: str) -> list[dict]:
        """Active and removed moderators, newest first (legacy order)."""
        return await self._all(f"SELECT {_MODERATOR_COLS} FROM public.streamers_moderators WHERE streamer_id = %s "
                               "ORDER BY created_at DESC, id DESC", (streamer_id,))

    async def add_moderator(self, streamer_id: str, mod_name: str, telegram_user_id: str | None,
                            discord_user_id: str | None) -> dict:
        """Insert an active moderator. Raises DuplicateModerator: Telegram ids through the existing unique
        index (active rows only), Discord ids through a check made under a per-creator lock (there is no
        Discord index: existing data already has duplicates, which stay untouched)."""
        try:
            async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s::text, 0))",
                                  (f"hyperchat:moderators:{streamer_id}",))
                if discord_user_id is not None:
                    await cur.execute("SELECT EXISTS (SELECT 1 FROM public.streamers_moderators WHERE streamer_id = %s "
                                      "AND is_active = true AND discord_user_id = %s) AS taken",
                                      (streamer_id, discord_user_id))
                    if (await cur.fetchone())["taken"]:
                        raise DuplicateModerator("discord")
                return await self._insert_moderator(cur, streamer_id, mod_name, telegram_user_id, discord_user_id)
        except pg_errors.UniqueViolation as exc:
            if exc.diag.constraint_name == "streamers_moderators_unique_active":
                raise DuplicateModerator("telegram") from None
            raise

    async def _insert_moderator(self, cur, streamer_id: str, mod_name: str, telegram_user_id: str | None,
                                discord_user_id: str | None) -> dict:
        await cur.execute(f"INSERT INTO public.streamers_moderators (streamer_id, mod_name, telegram_user_id, "
                          f"discord_user_id) VALUES (%s, %s, %s, %s) RETURNING {_MODERATOR_COLS}",
                          (streamer_id, mod_name, telegram_user_id, discord_user_id))
        return await cur.fetchone()

    async def update_moderator(self, streamer_id: str, moderator_id: str,
                               changes: dict) -> tuple[str, list[str], dict] | None:
        """D-M7: change an ACTIVE moderator's role / can_* flags, in one transaction under the row lock. Values are
        compared with the effective ones (NULL = the column default, as every read COALESCEs) and only differing
        columns are written. Returns ("applied" | "unchanged" | "removed", changed columns, row), or None when this
        creator has no such moderator. A removed (inactive) moderator is never changed."""
        async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(f"SELECT {_MODERATOR_COLS} FROM public.streamers_moderators WHERE id = %s "
                              "AND streamer_id = %s FOR UPDATE", (moderator_id, streamer_id))
            row = await cur.fetchone()
            if row is None:
                return None
            if not row["is_active"]:
                return "removed", [], row
            changed = [c for c in MODERATOR_PERMISSIONS if c in changes and changes[c] != row[c]]
            if not changed:
                return "unchanged", [], row
            sets = ", ".join(f"{c} = %({c})s" + ("::public.moderator_role" if c == "role" else "") for c in changed)
            await cur.execute(f"UPDATE public.streamers_moderators SET {sets} "
                              f"WHERE id = %(id)s AND streamer_id = %(sid)s RETURNING {_MODERATOR_COLS}",
                              {**{c: changes[c] for c in changed}, "id": moderator_id, "sid": streamer_id})
            return "applied", changed, await cur.fetchone()

    async def remove_moderator(self, streamer_id: str, moderator_id: str) -> tuple[str, dict] | None:
        """Soft removal (is_active = false). ("removed" | "unchanged", row), or None when this creator has
        no such moderator."""
        async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(f"UPDATE public.streamers_moderators SET is_active = false WHERE id = %s "
                              f"AND streamer_id = %s AND is_active = true RETURNING {_MODERATOR_COLS}",
                              (moderator_id, streamer_id))
            row = await cur.fetchone()
            if row is not None:
                return "removed", row
            await cur.execute(f"SELECT {_MODERATOR_COLS} FROM public.streamers_moderators "
                              "WHERE id = %s AND streamer_id = %s", (moderator_id, streamer_id))
            row = await cur.fetchone()
            return ("unchanged", row) if row else None
