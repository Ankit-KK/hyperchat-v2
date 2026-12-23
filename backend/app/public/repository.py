"""Read-only SQL for the public API (runs as hyperchat_app). Every query is bounded and indexed:

  creator by slug      streamers_streamer_slug_key (unique)                     1 row
  creator list         streamers_streamer_slug_key, keyset on slug              <= 201 rows
  voice tiers          streamer_voice_tiers_streamer_idx / platform (3 rows)    few rows
  soundboard           streamer_soundboard_slug_visible_order_idx (<=45) + platform (<=44)
  goal progress        donations_streamer_created_idx (streamer_id, created_at)  creator's rows since activation
  metrics              one aggregate pass over donations, cached in-process (E7/E8)
"""

from datetime import datetime

from psycopg.rows import dict_row

from app.payments import figures
from app.public import exchange_rates
from app.public.exchange_rates import Rates
from app.soundboard import terms

# soundboard_enabled means the Custom Soundboard is USABLE (eligible AND current terms accepted, D3), not the raw flag.
_PUBLIC_STREAMER_COLS = f"""id::text AS id, streamer_slug, streamer_name, brand_color, brand_logo_url, background_url,
    COALESCE(tts_enabled, true) AS tts_enabled,
    COALESCE(media_upload_enabled, false) AS media_upload_enabled, media_max_file_size_mb,
    {terms.usable_sql("streamers")} AS soundboard_enabled,
    goal_overlay_id, goal_name, goal_target_amount, goal_activated_at, COALESCE(goal_is_active, false) AS goal_is_active,
    min_text_amount_inr, min_tts_amount_inr, min_voice_amount_inr, min_hypersound_amount_inr, media_min_amount,
    message_char_tiers, hypersound_enabled, ai_sfx_enabled, ai_music_enabled, ai_sfx_min_amount_inr,
    ai_music_min_amount_inr, ai_sfx_seconds, ai_music_seconds, preferred_gateway"""

APPROVED = ("approved", "auto_approved")
VISIBLE = "status = 'active'"  # D3: the one rule for which creators are public (single lookup and the list)
# The one rule for which creators the public figures count: marked real by an administrator (0110: the newest event; none
# is not classified), and every agency of theirs marked real too (0108). A refused partnership never began; an ended one
# still counts as that agency's.
_COUNTED = """(SELECT s.id FROM public.streamers s
        WHERE (SELECT e.classification FROM public.creator_classification_events e
               WHERE e.streamer_id = s.id ORDER BY e.id DESC LIMIT 1) = 'real'
          AND NOT EXISTS (
              SELECT 1 FROM public.user_signups u JOIN public.agency_affiliations f ON f.signup_id = u.id
              JOIN public.agencies g ON g.id = f.agency_id
              WHERE u.streamer_id = s.id AND f.state <> 'refused' AND g.classification IS DISTINCT FROM 'real'))"""
_LIST_COLS = "streamer_slug AS slug, streamer_name AS name, brand_logo_url, background_url, brand_color"


class PublicRepository:
    def __init__(self, connection_factory) -> None:
        self._conn = connection_factory

    async def _all(self, sql: str, params: tuple = ()) -> list[dict]:
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params or None)
            return await cur.fetchall()

    async def active_streamer(self, slug: str) -> dict | None:
        """Only `active` creators are public (D3). The id stays server-side, never in a response."""
        rows = await self._all(f"SELECT {_PUBLIC_STREAMER_COLS} FROM public.streamers "
                               f"WHERE streamer_slug = %s AND {VISIBLE}", (slug,))
        return rows[0] if rows else None

    async def active_streamers(self, limit: int, after: str | None, q: str | None) -> list[dict]:
        """Active creators ordered by slug, after the keyset position `after`; `q` (lowercase) is a literal prefix of
        the slug or the lowercased name (starts_with, so '_' and '%' are not wildcards). Fetch limit + 1 to see more."""
        where, params = [VISIBLE], []
        if after is not None:
            where.append("streamer_slug > %s")
            params.append(after)
        if q is not None:
            where.append("(starts_with(streamer_slug, %s) OR starts_with(lower(streamer_name), %s))")
            params += [q, q]
        params.append(limit)
        return await self._all(f"SELECT {_LIST_COLS} FROM public.streamers WHERE {' AND '.join(where)} "
                               "ORDER BY streamer_slug LIMIT %s", tuple(params))

    async def donation_block(self, streamer_id: str) -> str | None:
        """public.creator_donation_block: None when the creator may accept a NEW donation, else the reason code. The
        donations insert trigger runs the same function again, so no path can skip it."""
        return (await self._all("SELECT public.creator_donation_block(%s) AS block", (streamer_id,)))[0]["block"]

    async def enforcement(self, anchor_generation: int) -> tuple[str, int, str | None]:
        """KYC enforcement (migration 0023): (state, generation, the history chain at the witness's anchor)."""
        row = (await self._all("SELECT e.state, e.generation, (SELECT ev.chain FROM public.kyc_enforcement_events ev "
                               "WHERE ev.generation = %s) AS anchor_chain FROM public.kyc_enforcement e",
                               (anchor_generation,)))[0]
        return row["state"], row["generation"], row["anchor_chain"]

    async def enforcement_state(self) -> str:
        return (await self._all("SELECT state FROM public.kyc_enforcement"))[0]["state"]

    async def exchange_rates(self) -> Rates:
        """The newest stored exchange rates (migration 0050), or the built-in table before the first fetch."""
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            return await exchange_rates.latest(cur)

    async def voice_tiers(self, streamer_id: str) -> tuple[list[tuple], list[tuple]]:
        own = await self._all("SELECT min_amount_inr, max_duration_seconds FROM public.streamer_voice_tiers "
                              "WHERE streamer_id = %s AND is_active ORDER BY min_amount_inr", (streamer_id,))
        if own:
            return [(r["min_amount_inr"], r["max_duration_seconds"]) for r in own], []
        platform = await self._all("SELECT min_amount_inr, max_duration_seconds FROM public.platform_voice_tiers "
                                   "WHERE is_active ORDER BY min_amount_inr")
        return [], [(r["min_amount_inr"], r["max_duration_seconds"]) for r in platform]

    async def soundboard_slots(self, slug: str) -> tuple[list[dict], list[dict]]:
        platform = await self._all("SELECT id::text AS id, display_name, audio_url, audio_key, image_url, default_order_index "
                                   "FROM public.platform_soundboard_slots ORDER BY default_order_index")
        own = await self._all("SELECT id::text AS id, platform_slot_id::text AS platform_slot_id, is_visible, "
                              "order_index, display_name, audio_url, audio_key, image_url "
                              "FROM public.streamer_soundboard_slots WHERE streamer_slug = %s", (slug,))
        return platform, own

    async def goal_progress_inr(self, streamer_id: str, since: datetime) -> float:
        """Net of applied refunds / lost disputes (PAY-15 stage 4: app.payments.figures)."""
        rows = await self._all(figures.GOAL_PROGRESS, (streamer_id, since))
        return float(rows[0]["total"])

    async def platform_metrics(self) -> dict:
        rows = await self._all(f"""
            SELECT count(*) FILTER (WHERE payment_status = 'success') AS total_interactions,
                   count(*) FILTER (WHERE payment_status = 'success'
                                    AND moderation_status IN ('approved', 'auto_approved')) AS total_alerts,
                   count(DISTINCT streamer_id) FILTER (WHERE payment_status = 'success') AS active_streams
            FROM public.donations WHERE streamer_id IN {_COUNTED}
        """)
        return rows[0]

    async def showcase_metrics(self) -> dict:
        rows = await self._all(f"""
            SELECT (SELECT count(*) FROM public.streamers
                    WHERE {VISIBLE} AND id IN {_COUNTED}) AS streamers_live,
                   (SELECT count(*) FROM public.donations
                    WHERE payment_status = 'success' AND moderation_status IN ('approved', 'auto_approved')
                      AND created_at > now() - interval '24 hours'
                      AND streamer_id IN {_COUNTED}) AS alerts_last_24h
        """)
        return rows[0]

    async def active_agencies(self) -> int:
        """Owner decision A13 B: approved, active agencies, and only those an administrator marked real (0108: a test
        or an unclassified agency is not counted, so a forgotten choice makes the figure too low, never too high). A
        pending or rejected application has no agency row."""
        rows = await self._all("SELECT count(*) AS n FROM public.agencies g JOIN public.agency_applications a "
                               "ON a.agency_id = g.id AND a.review_status = 'approved' "
                               "WHERE g.status = 'active' AND g.classification = 'real'")
        return rows[0]["n"]
