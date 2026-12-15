"""The OBS audio queue (runs as hyperchat_app): the v2 equivalent of legacy claim_next_audio, plus replay.

claim (P10-D4, P10-D7), ONE transaction:
    SELECT the creator's next eligible donation ORDER BY audio_scheduled_at, id LIMIT 1 FOR UPDATE SKIP LOCKED, then
    UPDATE donations SET audio_played_at = now() WHERE id = it AND it is still not fully reversed RETURNING ...
  eligible: audio_played_at IS NULL, paid, approved / auto-approved, not fully reversed (REQ-P1, figures.FULLY_REVERSED),
  audio_scheduled_at <= now() and at most QUEUE_WINDOW_HOURS (24) old, and a hypersound, voice message or TTS URL.
  The second look at the reversal is a statement of its own on purpose: every writer of donation_reversals locks the
  donation first, so a statement that starts after we hold that lock sees every committed reversal, which the picking
  statement's older snapshot may not. Index: donations_audio_queue_idx
  (streamer_id, audio_scheduled_at) WHERE audio_played_at IS NULL AND paid AND approved.
  The item counts as played the moment it is claimed (legacy): two OBS clients never get the same item, a crash
  mid-item does not bring it back (replay does). An item whose URL is not servable (app.obs.media) is marked
  played and skipped; the next one is tried (at most MAX_SKIPS per claim). The served item's
  `audio-now-playing` outbox event is written in the same transaction (Phase 9 outbox).

replay (P10-D15), ONE transaction: the creator's own paid + approved, not fully reversed donation with audio gets
  audio_played_at = NULL and audio_scheduled_at = now(), a moderation_actions 'replay' row, and the outbox events
  donation-updated {action: replay} and audio-ready.
"""

from dataclasses import dataclass

from psycopg.rows import dict_row

from app.core.errors import ApiError
from app.obs.media import SILENCE_PATH, choose
from app.payments.figures import FULLY_REVERSED
from app.payments.rules import upload_key
from app.storage.r2 import NotPlayable
from app.realtime import outbox

QUEUE_WINDOW_HOURS = 24
MAX_SKIPS = 10
REPLAY_COOLDOWN_SECONDS = 10  # REQ-P3: one replay of a donation per this many seconds (double clicks, repeated requests)
RETRY_HINT_SECONDS = 60  # a 204 says when the next item is due if that is within this many seconds
_DONATION = """d.id::text AS id, d.streamer_id::text AS streamer_id, d.donor_name AS name, d.amount,
    d.currency::text AS currency, d.message, d.message_visible, d.moderation_status, d.payment_status,
    d.voice_message_url, d.tts_audio_url, d.hypersound_url, d.media_url, d.media_type, d.ai_kind,
    d.created_at"""
_PICK = f"""
    SELECT d.id FROM public.donations d
    WHERE d.streamer_id = %(sid)s AND d.audio_played_at IS NULL AND d.payment_status = 'success'
      AND d.moderation_status IN ('approved', 'auto_approved')
      AND d.audio_scheduled_at <= now()
      AND d.audio_scheduled_at >= now() - make_interval(hours => %(window)s)
      AND (d.hypersound_url IS NOT NULL OR d.voice_message_url IS NOT NULL OR d.tts_audio_url IS NOT NULL)
      AND NOT {FULLY_REVERSED}
    ORDER BY d.audio_scheduled_at, d.id
    LIMIT 1
    FOR UPDATE OF d SKIP LOCKED
"""


@dataclass(frozen=True)
class Claimed:
    donation: dict
    kind: str
    audio_url: str


@dataclass(frozen=True)
class ClaimResult:
    item: Claimed | None
    skipped: int
    retry_after: int | None  # seconds until the next item is due (only when within RETRY_HINT_SECONDS)


class NotReplayable(Exception):
    """Only the creator's own paid + approved, not fully reversed donations with audio can be replayed."""


class ReplayedJustNow(Exception):
    """This donation was already replayed within REPLAY_COOLDOWN_SECONDS."""


class ReplayRateLimited(Exception):
    """The database's replay rate (migration 0054, the same 30 per hour per creator as the API's) is used up."""


def _signed_or_none(store, url: str | None, slug: str, base: str | None) -> str | None:
    """The donor image of a claimed alert: signed only when it is this creator's upload, else not shown."""
    try:
        upload_key(url or "", base or "", slug, "media")
        return store.presign_get(url)
    except (ApiError, NotPlayable):
        return None


class AudioQueue:
    def __init__(self, connection_factory) -> None:
        self._conn = connection_factory

    async def claim(self, streamer_id: str, slug: str, public_base: str | None, store) -> ClaimResult:
        skipped = 0
        async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            for _ in range(MAX_SKIPS + 1):
                await cur.execute(_PICK, {"sid": streamer_id, "window": QUEUE_WINDOW_HOURS})
                picked = await cur.fetchone()
                if picked is None:
                    break
                await cur.execute(f"UPDATE public.donations d SET audio_played_at = now() WHERE d.id = %s "
                                  f"AND NOT {FULLY_REVERSED} RETURNING {_DONATION}", (picked["id"],))
                row = await cur.fetchone()
                if row is None:
                    continue  # reversed just before we got its lock: never played; the next pick no longer sees it
                chosen = choose(row, public_base, slug)
                if chosen is None:
                    skipped += 1  # not servable: stays played, never redirected to
                    continue
                kind, url = chosen
                # A refused item is skipped like an unservable one. Any other signing failure raises and rolls the
                # claim back, so the alert is not consumed.
                try:
                    url = SILENCE_PATH if kind == "silence" else store.presign_get(url)
                except NotPlayable:
                    skipped += 1
                    continue
                row["media_url"] = _signed_or_none(store, row["media_url"], slug, public_base)
                await outbox.emit(cur, streamer_id, "audio-now-playing", subject_id=row["id"], facts={"kind": kind})
                return ClaimResult(Claimed(row, kind, url), skipped, None)
            await cur.execute(f"""
                SELECT ceil(extract(epoch FROM min(audio_scheduled_at) - now()))::int AS due FROM public.donations d
                WHERE streamer_id = %s AND audio_played_at IS NULL AND payment_status = 'success'
                  AND moderation_status IN ('approved', 'auto_approved') AND audio_scheduled_at > now()
                  AND audio_scheduled_at <= now() + make_interval(secs => %s)
                  AND (hypersound_url IS NOT NULL OR voice_message_url IS NOT NULL OR tts_audio_url IS NOT NULL)
                  AND NOT {FULLY_REVERSED}
            """, (streamer_id, RETRY_HINT_SECONDS))
            due = (await cur.fetchone())["due"]
        return ClaimResult(None, skipped, max(1, due) if due is not None else None)

    async def recent_picture(self, streamer_id: str, donation_id: str, minutes: int) -> str | None:
        """The stored picture URL of the creator's paid, approved, not fully reversed donation claimed in the last
        `minutes` (the alerts overlay shows it while its audio plays), else None. Read only."""
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(f"""
                SELECT d.media_url FROM public.donations d
                WHERE d.id = %(did)s AND d.streamer_id = %(sid)s AND d.payment_status = 'success'
                  AND d.moderation_status IN ('approved', 'auto_approved')
                  AND d.audio_played_at >= now() - make_interval(mins => %(minutes)s)
                  AND NOT {FULLY_REVERSED}
            """, {"did": donation_id, "sid": streamer_id, "minutes": minutes})
            row = await cur.fetchone()
        return row["media_url"] if row else None

    async def replay(self, streamer_id: str, donation_id: str, *, actor_user_id: str | None, actor_label: str) -> dict:
        async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(f"SELECT {_DONATION} FROM public.donations d WHERE d.id = %s AND d.streamer_id = %s "
                              "FOR UPDATE", (donation_id, streamer_id))
            d = await cur.fetchone()
            if d is None:
                raise LookupError(donation_id)
            # a statement of its own, after the row lock (see claim): the first one may have waited for the reversal
            await cur.execute(f"SELECT {FULLY_REVERSED} AS reversed FROM public.donations d WHERE d.id = %s",
                              (donation_id,))
            if (await cur.fetchone())["reversed"]:
                raise NotReplayable()
            if d["payment_status"] != "success" or d["moderation_status"] not in ("approved", "auto_approved") \
                    or not (d["hypersound_url"] or d["voice_message_url"] or d["tts_audio_url"]):
                raise NotReplayable()
            # Replays of one donation queue up on its row lock above; this later statement sees the audit row the one
            # before committed (clock_timestamp(), append-only for the runtime roles: 0054).
            await cur.execute("SELECT EXISTS (SELECT 1 FROM public.moderation_actions m WHERE m.donation_id = %s "
                              "AND m.action_type = 'replay' AND m.created_at > now() - make_interval(secs => %s)) "
                              "AS again", (donation_id, REPLAY_COOLDOWN_SECONDS))
            if (await cur.fetchone())["again"]:
                raise ReplayedJustNow()
            # migration 0054: only this definer re-arms audio_played_at (with its rate and its audit row)
            await cur.execute("SELECT public.donation_audio_replay(%s, %s, %s, %s) AS outcome",
                              (streamer_id, donation_id, actor_user_id, actor_label))
            outcome = (await cur.fetchone())["outcome"]
            if outcome == "rate_limited":
                raise ReplayRateLimited()
            if outcome != "replayed":
                raise NotReplayable()
            await outbox.emit(cur, streamer_id, "donation-updated", subject_id=donation_id,
                              facts={"action": "replay", "previous_status": d["moderation_status"]})
            await outbox.emit_audio_ready(cur, donation_id)
            return d
