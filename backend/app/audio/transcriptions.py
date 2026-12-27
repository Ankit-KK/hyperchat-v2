"""Dashboard voice transcription (D1; replaces legacy transcribe-voice-sarvam).

Legacy fetched ANY URL the browser sent and re-ran the paid transcription on every dashboard view. Here the
browser only names a donation of a creator it may access; the worker reads that donation's own voice object
from this environment's bucket; the transcript is stored once (donation_transcripts) and served from there.
"""

import re

from app.audio.repository import AudioRepository
from app.authz.dependencies import StreamerAccess
from app.core.errors import ApiError
from app.jobs.queue import JobQueue
from app.security.audit import security_event

RATE = ("transcription:request", 30, 3600)  # per creator: 30 requests an hour
# migration 0116's refusals (transcription_request); the dashboard shows the sentence as it is
REFUSALS = {
    "not_eligible": (409, "This donation has no voice message to transcribe", "no_voice_message"),
    "reversed": (409, "This donation was fully refunded or reversed and cannot be transcribed", "donation_reversed"),
    "too_old": (409, "This voice message is too old to be transcribed. You can still play it.",
                "transcription_message_too_old"),
    "exhausted": (409, "This voice message was already tried the maximum number of times and cannot be transcribed "
                       "again.", "transcription_attempts_exhausted"),
    "stopped": (503, "Transcription is not available right now.", "transcription_stopped"),
}
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")


class TranscriptionService:
    def __init__(self, repo: AudioRepository, queue: JobQueue, limiter, *, available: bool) -> None:
        self.repo, self.queue, self.limiter, self.available = repo, queue, limiter, available

    async def _donation(self, access: StreamerAccess, donation_id: str) -> dict:
        row = None
        if _UUID.match(donation_id or ""):
            row = await self.repo.voice_donation(access.streamer.id, donation_id)
        if row is None:  # unknown, malformed or another creator's donation: identical 404
            raise ApiError(404, "Donation not found", "donation_not_found")
        if row["payment_status"] != "success" or not row["voice_message_url"]:
            raise ApiError(*REFUSALS["not_eligible"])
        return row

    async def _job_status(self, donation_id: str) -> str:
        job = await self.queue.latest("transcription", donation_id)
        return job["status"] if job else "none"

    async def status(self, access: StreamerAccess, donation_id: str) -> dict:
        row = await self._donation(access, donation_id)
        if row["transcript"] is not None:
            return {"status": "completed", "transcript": row["transcript"]}
        status = await self._job_status(donation_id)
        return {"status": "failed" if status == "succeeded" else status, "transcript": None}

    async def request(self, access: StreamerAccess, donation_id: str) -> tuple[int, dict]:
        row = await self._donation(access, donation_id)
        if row["transcript"] is not None:
            return 200, {"status": "completed", "transcript": row["transcript"]}
        if row["fully_reversed"]:  # Q-69: no provider is paid for it; a transcript made earlier stays readable (above)
            raise ApiError(*REFUSALS["reversed"])
        if not self.available:
            raise ApiError(503, "Transcription is not available", "transcription_unavailable")
        bucket, limit, window = RATE
        if not await self.limiter.hit_rate_limit(f"streamer:{access.streamer.id}", bucket, limit, window):
            security_event("transcription_rejected", reason="rate_limited", streamer_id=access.streamer.id)
            raise ApiError(429, "Too many transcription requests. Please try again later.", "transcription_rate_limited")
        result = await self.repo.request_transcription(donation_id)
        if result in REFUSALS:
            security_event("transcription_rejected", reason=result, streamer_id=access.streamer.id)
            raise ApiError(*REFUSALS[result])
        if result == "transcribed":  # finished since it was read above
            return 200, await self.status(access, donation_id)
        return 202, {"status": "queued" if result == "accepted" else await self._job_status(donation_id),
                     "transcript": None}
