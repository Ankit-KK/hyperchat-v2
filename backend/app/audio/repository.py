"""SQL for donation audio and transcription (runs as hyperchat_app). Every write is conditional:

  set_audio_url      tts_audio_url only while it is NULL, the donation is still paid + approved and has no
                     voice message / hypersound of its own (those play themselves): never overwritten
  insert_transcript  once per donation (ON CONFLICT DO NOTHING), never for a fully reversed one (Q-69)
  audio_ready        Phase 9: the realtime 'audio-ready' event, only while the donation is paid + approved and
                     its audio is resolved (app.realtime.outbox.emit_audio_ready)

All run inside the job's completion transaction (app.jobs.queue.finish), fenced by the job lease, except the transcript:
it is paid for, so it is stored on its own as soon as it arrives (store_transcript).
"""

import hashlib
import hmac
import unicodedata

from psycopg.rows import dict_row

from app.audio.moderation import MODERATION_VERSION, NORMALIZATION_VERSION, Decision
from app.jobs.queue import OWNS_JOB, Job, LeaseLost, owned
from app.payments.figures import FULLY_REVERSED
from app.payments.rules import AI_WINDOW_MINUTES
from app.realtime.outbox import emit_audio_ready

APPROVED = ("approved", "auto_approved")
PROBE_LIMIT = 3            # blocked messages per supporter per hour before every further one is blocked
PROBE_WINDOW_MINUTES = 60
# Migration 0047: one donor's paid AI requests of one kind to one creator within the window, and whether one is still
# waiting for its audio job. Shared by the checkout pre-check (did NULL: every such row) and the audio job, which
# counts only the rows created before its own donation (run-6: a later or concurrent sibling must never silence the
# request made first; ties broken by id, so of two rows exactly one is "earlier").
AI_RECENT_SQL = """
    SELECT count(*) AS n, COALESCE(bool_or(EXISTS (SELECT 1 FROM public.jobs j WHERE j.kind = 'donation_audio'
               AND j.dedupe_key = d.id::text AND j.status IN ('queued', 'running'))), false) AS in_flight
    FROM public.donations d
    WHERE d.streamer_id = %(sid)s AND d.donor_name = %(name)s AND d.id IS DISTINCT FROM %(did)s::uuid
      AND d.payment_status = 'success' AND d.ai_kind = %(kind)s
      AND d.created_at >= now() - make_interval(mins => %(mins)s)
      AND (%(did)s::uuid IS NULL
           OR (d.created_at, d.id) < (SELECT o.created_at, o.id FROM public.donations o WHERE o.id = %(did)s::uuid))
"""


def supporter_hash(key: str, streamer_id: str, supporter_name: str) -> str:
    """Legacy pseudonym: HMAC-SHA256("tts-moderation:<key>", "<streamer id>:<NFKC, trimmed, lower-cased name>")."""
    if not key:
        raise ValueError("hash_key_missing")
    ident = f"{streamer_id}:{unicodedata.normalize('NFKC', supporter_name or '').strip().lower()}"
    return hmac.new(f"tts-moderation:{key}".encode(), ident.encode(), hashlib.sha256).hexdigest()


CONTEXT_SQL = f"""
    SELECT d.id::text AS id, d.streamer_id::text AS streamer_id, d.donor_name, d.amount,
           d.currency::text AS currency, d.amount_inr, d.message, d.payment_status, d.moderation_status,
           d.tts_audio_url, d.voice_message_url, d.hypersound_url, d.media_url, d.media_type,
           d.ai_kind, d.ai_prompt, d.ai_seconds, s.streamer_slug, s.streamer_name, s.tts_enabled, s.min_tts_amount_inr, s.tts_voice_id,
           s.el_voice_id, s.tts_language_boost,
           EXISTS (SELECT 1 FROM public.donation_transcripts t WHERE t.donation_id = d.id) AS transcribed,
           {FULLY_REVERSED} AS fully_reversed {{owned}}
    FROM public.donations d JOIN public.streamers s ON s.id = d.streamer_id WHERE d.id = %s
"""


class AudioRepository:
    def __init__(self, connection_factory) -> None:
        self._conn = connection_factory

    async def _one(self, sql: str, params) -> dict | None:
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            return await cur.fetchone()

    async def donation_context(self, donation_id: str) -> dict | None:
        return await self._one(CONTEXT_SQL.format(owned=""), (donation_id,))

    async def owned_context(self, job: Job, donation_id: str) -> dict | None:
        """donation_context plus `owned`: whether this claim still owns its job. One query, so one moment."""
        return await self._one(CONTEXT_SQL.format(
            owned=f", EXISTS (SELECT 1 FROM public.jobs j WHERE {OWNS_JOB}) AS owned"), (*owned(job), donation_id))

    async def recent_ai(self, streamer_id: str, donor_name: str, kind: str, donation_id: str) -> tuple[int, bool]:
        """(this donor's paid AI requests of `kind` to this creator in the window made before `donation_id`; whether
        one of them is still waiting for its audio job). Migration 0047: counted by donations.ai_kind (the legacy
        limits)."""
        row = await self._one(AI_RECENT_SQL, {"sid": streamer_id, "name": donor_name, "kind": kind, "did": donation_id,
                                              "mins": AI_WINDOW_MINUTES})
        return row["n"], row["in_flight"]

    async def blocked_recently(self, identity_hash: str) -> int:
        row = await self._one("""
            SELECT count(*) AS n FROM public.tts_moderation_audit WHERE supporter_identity_hash = %s AND blocked
              AND created_at >= now() - make_interval(mins => %s)
        """, (identity_hash, PROBE_WINDOW_MINUTES))
        return row["n"]

    async def record_block(self, *, donation_id: str, streamer_id: str, identity_hash: str, source: str,
                           decision: Decision) -> None:
        await self._one("""
            INSERT INTO public.tts_moderation_audit (donation_id, streamer_id, supporter_identity_hash, blocked, source,
                category, severity, rule_id, moderation_version, normalization_version)
            VALUES (%s, %s, %s, true, %s, %s, %s, %s, %s, %s) RETURNING id
        """, (donation_id, streamer_id, identity_hash, source, decision.category, decision.severity,
              decision.rule_id, MODERATION_VERSION, NORMALIZATION_VERSION))

    @staticmethod
    async def set_audio_url(cur, donation_id: str, url: str) -> bool:
        await cur.execute("""
            UPDATE public.donations SET tts_audio_url = %s
            WHERE id = %s AND tts_audio_url IS NULL AND voice_message_url IS NULL AND hypersound_url IS NULL
              AND payment_status = 'success' AND moderation_status IN ('approved', 'auto_approved')
        """, (url, donation_id))
        return cur.rowcount == 1

    @staticmethod
    async def audio_ready(cur, donation_id: str) -> bool:
        return await emit_audio_ready(cur, donation_id)

    @staticmethod
    async def insert_transcript(cur, *, donation_id: str, streamer_id: str, transcript: str, model: str) -> bool:
        """Whether it was stored. Every writer of a reversal holds the donation row FOR UPDATE, so after this lock a
        reversal is either committed (READ COMMITTED: the INSERT, a new statement, sees it) or starts after this
        transaction. Lock order: the job row (store_transcript), then the donation, as JobQueue.finish; no writer of a
        reversal ever takes a job row."""
        await cur.execute("SELECT 1 FROM public.donations WHERE id = %s FOR SHARE", (donation_id,))
        await cur.execute(f"""
            INSERT INTO public.donation_transcripts (donation_id, streamer_id, transcript, provider, model)
            SELECT d.id, %s, %s, 'sarvam', %s FROM public.donations d WHERE d.id = %s AND NOT {FULLY_REVERSED}
            ON CONFLICT (donation_id) DO NOTHING
        """, (streamer_id, transcript, model, donation_id))
        return cur.rowcount == 1

    async def store_transcript(self, job: Job, **kw) -> bool:
        """insert_transcript for the claim that still owns the job, else LeaseLost. The job row stays locked until the
        commit, and claim() skips locked rows: nobody can take the job over while its transcript is being stored."""
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(f"SELECT 1 FROM public.jobs j WHERE {OWNS_JOB} FOR UPDATE", owned(job))
            if await cur.fetchone() is None:
                raise LeaseLost()
            return await self.insert_transcript(cur, **kw)

    # ── dashboard transcription endpoints ───────────────────────────────────
    async def voice_donation(self, streamer_id: str, donation_id: str) -> dict | None:
        """The creator's own donation (scoped by streamer_id) with its transcript, if any."""
        return await self._one(f"""
            SELECT d.id::text AS id, d.payment_status, d.voice_message_url, t.transcript,
                   {FULLY_REVERSED} AS fully_reversed
            FROM public.donations d LEFT JOIN public.donation_transcripts t ON t.donation_id = d.id
            WHERE d.id = %s AND d.streamer_id = %s
        """, (donation_id, streamer_id))
