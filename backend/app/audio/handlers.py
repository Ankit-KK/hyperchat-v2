"""Job handlers: donation_audio and transcription.

donation_audio (enqueued in the transaction that approves a paid donation). The donation is re-read when the
job runs; a donation that is gone, unpaid, no longer approved, fully reversed (REQ-P1) or already has audio finishes
as "skipped".
Otherwise, in legacy order:
  1. hypersound            nothing to generate (the library sound plays)
  2. voice message         nothing to generate; the URL must be this creator's Phase 6 upload in this
                           environment's bucket and the object must exist
  3. AI sound effect       ElevenLabs sound effect of the creator's length (migration 0047: the donation's ai_kind
                           'sfx', ai_prompt and ai_seconds; max 10 per donor per hour, one in flight)
  4. AI music              ElevenLabs music of the creator's length ('music'; max 5 per donor per hour, one in flight)
     Both are inside the HyperSound option and always auto-approved; the prompt is moderated before the paid call,
     and a blocked prompt plays silence (the donation stays paid). The typed "!sfx" / "!testmusic" commands are
     retired: a text message is only ever spoken text.
  5. media                 TTS announcement ("... And they sent a GIF.") when the creator's TTS is on
  6. text                  TTS when TTS is on and amount_inr >= max(Rs 40, the creator's TTS minimum)
  7. anything else         the silent fallback
Generated audio goes to tts-audio/<creator id>/<donation id>-<keyed tag>.mp3 (deterministic, audio_key). Before any paid call the
handler looks for that object: a previous attempt that generated and stored it but never reached the database
is reused, never generated again. Every paid call is preceded by the moderation guard (fail closed). A
permanent failure, or the last attempt failing, writes the silence URL instead (fallback): the alert is never lost.
Phase 9: whenever the donation's audio is resolved (URL written, or its own voice message / hypersound), the
same completion transaction writes the realtime 'audio-ready' event (app.realtime.outbox.emit_audio_ready).

transcription (requested from the dashboard). Reads only the donation's own voice object (validated
key, size-capped read), sends it to Sarvam and stores the transcript once. Directly before the call the database reserves
it (migration 0116): the claim still owns the job, the donation is eligible and not fully reversed (Q-69), and one of its 3
calls is left. Nothing gives a reserved call back. The save checks ownership and reversal again. Only a 429 is tried again
by itself; after any other outcome the provider may have charged, so the job ends (docs/audio-jobs.md).
"""

import asyncio
import hashlib
import hmac
import logging
import random
import re
import time
from dataclasses import dataclass
from decimal import Decimal

import psycopg

from app.audio import text as tts_text
from app.audio.moderation import Decision, moderate_for_tts
from app.audio.providers import MusicProvider, SoundEffectProvider, SpeechProvider, TranscriptionProvider, validate_audio
from app.audio.repository import PROBE_LIMIT, AudioRepository, supporter_hash
from app.audio.silence import ensure_silence
from app.core.errors import ApiError
from app.jobs.queue import Job, LeaseLost
from app.jobs.retry import Backoff, Done, Effects, Permanent, Retryable, Waiting
from app.payments import rules as payment_rules
from app.storage.r2 import SILENCE_KEY, ObjectStore, StorageError
from app.uploads.media import VOICE_MAX_BYTES

log = logging.getLogger("hyperchat.audio")

PLATFORM_TTS_FLOOR_INR = Decimal("40")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")


def route_speech(tts_voice_id: str | None, el_voice_id: str | None, emoji_spam: bool,
                 default_voice: str) -> tuple[str, str]:
    """Legacy routing. MiniMax voices (moss_audio_*) stay on MiniMax, except emoji-spam messages when the
    creator also has an ElevenLabs voice. Any other voice uses ElevenLabs when el_voice_id is set; otherwise
    MiniMax with the configured default voice (D4: never an id MiniMax would reject)."""
    is_moss = (tts_voice_id or "").startswith("moss_audio")
    use_el = (emoji_spam and bool(el_voice_id)) if is_moss else bool(el_voice_id)
    if use_el:
        return "elevenlabs", el_voice_id
    return "minimax", tts_voice_id if is_moss else default_voice


@dataclass(frozen=True)
class Plan:
    kind: str                  # sfx | music | speech | silent
    reason: str = ""           # why silent
    prompt: str | None = None  # sfx/music: the donor's prompt (decoded)
    is_media: bool = False
    seconds: int | None = None  # sfx/music: the creator's length, as snapshotted at checkout


def plan_audio(d: dict) -> Plan:
    if d.get("ai_kind") in payment_rules.AI_KINDS:  # migration 0047: the prompt is its own column, never a message
        prompt = tts_text.decode_html_entities(d["ai_prompt"] or "").strip()
        return Plan(d["ai_kind"], prompt=prompt, seconds=d["ai_seconds"]) if prompt \
            else Plan("silent", reason="invalid_prompt")
    if d["tts_enabled"] is False:
        return Plan("silent", reason="tts_disabled")
    if d["media_url"]:
        return Plan("speech", is_media=True)
    minimum = max(PLATFORM_TTS_FLOOR_INR, Decimal(str(d["min_tts_amount_inr"] or PLATFORM_TTS_FLOOR_INR)))
    if Decimal(str(d["amount_inr"] or 0)) < minimum:
        return Plan("silent", reason="below_tts_minimum")
    return Plan("speech")


def audio_key(streamer_id: str, donation_id: str, secret: str) -> str:
    """tts-audio/<creator id>/<donation id>-<tag>.mp3. The tag is keyed so that an OBS token holder, who learns both
    ids, cannot derive the URL of audio it is never handed (a hidden message is claimed as silence). It is
    deterministic, so a stored-but-unrecorded object is still found and reused."""
    if not (_UUID.match(streamer_id or "") and _UUID.match(donation_id or "")):
        raise Permanent("invalid_ids")
    if not secret:
        raise Permanent("hash_key_missing")
    tag = hmac.new(f"tts-audio-key:{secret}".encode(), f"{streamer_id}:{donation_id}".encode(),
                   hashlib.sha256).hexdigest()[:32]
    return f"tts-audio/{streamer_id}/{donation_id}-{tag}.mp3"


def _donation_id(job: Job) -> str:
    did = job.payload.get("donation_id") if isinstance(job.payload, dict) else None
    if not isinstance(did, str) or not _UUID.match(did) or did != job.dedupe_key:
        raise Permanent("bad_payload")
    return did


class DonationAudioHandler:
    kind = "donation_audio"
    backoff = Backoff(base_seconds=5, cap_seconds=60, jitter=0.2)

    def __init__(self, repo: AudioRepository, store: ObjectStore, *, speech: dict[str, SpeechProvider],
                 sound_effects: SoundEffectProvider | None, music: MusicProvider | None,
                 moderation_key: str, default_voice: str, providers_enabled: bool,
                 rng: random.Random | None = None) -> None:
        self.repo, self.store = repo, store
        self.speech, self.sound_effects, self.music = speech, sound_effects, music
        self.moderation_key, self.default_voice = moderation_key, default_voice
        self.providers_enabled = providers_enabled
        self.rng = rng or random.Random()

    def _set(self, donation_id: str, url: str) -> Effects:
        async def effects(cur) -> None:
            await self.repo.set_audio_url(cur, donation_id, url)
            await self.repo.audio_ready(cur, donation_id)  # Phase 9: commits with the audio URL (or neither does)
        return effects

    def _ready(self, donation_id: str) -> Effects:
        """Voice message / hypersound: nothing to generate, the donation's own audio is ready."""
        async def effects(cur) -> None:
            await self.repo.audio_ready(cur, donation_id)
        return effects

    async def _silence(self, donation_id: str, reason: str) -> Done:
        try:
            url = await ensure_silence(self.store)
        except StorageError:
            raise Retryable("storage_unavailable") from None
        return Done({"outcome": "silent", "reason": reason}, self._set(donation_id, url))

    async def run(self, job: Job) -> Done:
        did = _donation_id(job)
        d = await self.repo.donation_context(did)
        if d is None:
            return Done({"outcome": "skipped", "reason": "donation_missing"})
        if d["payment_status"] != "success" or d["moderation_status"] not in ("approved", "auto_approved"):
            return Done({"outcome": "skipped", "reason": "not_approved"})
        if d["fully_reversed"]:  # REQ-P1: it is never played, so no provider is paid for it
            return Done({"outcome": "skipped", "reason": "reversed"})
        if d["tts_audio_url"]:
            return Done({"outcome": "skipped", "reason": "already_has_audio"})
        if d["hypersound_url"]:
            return Done({"outcome": "hypersound"}, self._ready(did))
        if d["voice_message_url"]:
            return await self._voice(d)
        plan = plan_audio(d)
        if plan.kind == "silent":
            return await self._silence(did, plan.reason)
        if not self.moderation_key:  # moderation fails closed without it, and it also keys the object name
            return await self._silence(did, "moderation_unavailable")
        key = audio_key(d["streamer_id"], did, self.moderation_key)
        try:
            existing = await self.store.head_generated(key)
        except StorageError:
            raise Retryable("storage_unavailable") from None
        if existing is not None and existing.size > 0 and existing.content_type == "audio/mpeg":
            return Done({"outcome": plan.kind, "reused": True}, self._set(did, self.store.public_url(key)))
        provider, call, words = self._provider(d, plan)
        if provider is None:
            return await self._silence(did, call)  # call holds the reason here
        if plan.kind in payment_rules.AI_KINDS:
            limited = await self._ai_limit(d, plan.kind)
            if limited:
                return await self._silence(did, limited)
        content = plan.prompt if plan.prompt is not None else self._spoken_message(d, plan)
        blocked = await self._moderate(d, plan.kind if plan.kind in payment_rules.AI_KINDS else "tts", content, plan,
                                       words)
        if blocked:
            return await self._silence(did, blocked)
        audio = await call()
        seconds = validate_audio(audio)
        try:
            await self.store.put_object(key, audio, content_type="audio/mpeg")
        except StorageError:
            raise Retryable("storage_unavailable") from None
        return Done({"outcome": plan.kind, "provider": provider, "seconds": round(seconds, 2), "bytes": len(audio)},
                    self._set(did, self.store.public_url(key)))

    async def _voice(self, d: dict) -> Done:
        try:
            key = payment_rules.upload_key(d["voice_message_url"], self.store.public_url(""), d["streamer_slug"],
                                           "voice")
        except ApiError:
            raise Permanent("voice_invalid") from None
        try:
            head = await self.store.head_upload(key)
        except StorageError:
            raise Retryable("storage_unavailable") from None
        if head is None:
            raise Permanent("voice_missing")
        return Done({"outcome": "voice"}, self._ready(d["id"]))

    @staticmethod
    def _spoken_message(d: dict, plan: Plan) -> str | None:
        if plan.is_media or not d["message"]:
            return None
        return tts_text.sanitize_for_tts(tts_text.decode_html_entities(d["message"])) or None

    def _provider(self, d: dict, plan: Plan):
        """(provider name, zero-argument coroutine factory, exact speech text or None) or (None, reason, None)."""
        if not self.providers_enabled:
            return None, "providers_disabled", None
        if plan.kind == "sfx":
            return ("elevenlabs", lambda: self.sound_effects.sound_effect(plan.prompt, plan.seconds), None) \
                if self.sound_effects else (None, "provider_not_configured", None)
        if plan.kind == "music":
            return ("elevenlabs", lambda: self.music.music(plan.prompt, plan.seconds), None) if self.music \
                else (None, "provider_not_configured", None)
        spam = not plan.is_media and tts_text.is_emoji_spam(tts_text.decode_html_entities(d["message"] or ""))
        name, voice = route_speech(d["tts_voice_id"], d["el_voice_id"], spam, self.default_voice)
        provider = self.speech.get(name)
        if provider is None:
            return None, "provider_not_configured", None
        words = tts_text.announcement(
            donor_name=d["donor_name"], amount=d["amount"], currency=d["currency"], amount_inr=d["amount_inr"],
            message=d["message"], media_type=d["media_type"], is_media=plan.is_media,
            language_boost=d["tts_language_boost"], rng=self.rng)
        return name, lambda: provider.speech(words, voice, d["tts_language_boost"]), words

    async def _ai_limit(self, d: dict, kind: str) -> str | None:
        """The backstop of the checkout pre-check (two orders paid in a race): the same limits, counted over the
        donor's requests made BEFORE this one only, so the request made first always plays. While an earlier one is
        still waiting for its audio this job waits too (Waiting: its attempts are not used up) instead of being
        silenced."""
        count, in_flight = await self.repo.recent_ai(d["streamer_id"], d["donor_name"], kind, d["id"])
        if count >= payment_rules.AI_HOURLY_LIMITS[kind]:
            return "ai_rate_limited"
        if in_flight:
            raise Waiting("ai_in_flight")
        return None

    async def _moderate(self, d: dict, source: str, content: str | None, plan: Plan | None = None,
                        words: str | None = None) -> str | None:
        """None when allowed, else the silent reason. Fails closed: no key or any error blocks. Speech must pass
        on the stored strings, again on the exact spoken name and message, and finally on `words`, the exact
        sentence the provider is sent (the hype line can complete a phrase or context rule across its joins)."""
        name = tts_text.decode_html_entities(d["donor_name"] or "")
        streamer = d["streamer_name"] or d["streamer_slug"]
        try:
            identity = supporter_hash(self.moderation_key, d["streamer_id"], name)
            if await self.repo.blocked_recently(identity) >= PROBE_LIMIT:
                decision = Decision(False, "HIGH_RISK", "probing", "probe_limit")
            else:
                decision = moderate_for_tts(name, content, streamer)
                if decision.allowed and plan is not None and plan.kind == "speech":
                    spoken_name, spoken_msg = tts_text.spoken_parts(
                        d["donor_name"], d["message"], is_media=plan.is_media, language_boost=d["tts_language_boost"])
                    decision = moderate_for_tts(spoken_name, spoken_msg or None, streamer)
                    if decision.allowed and words is not None:
                        decision = moderate_for_tts(spoken_name, words, streamer)
            if decision.allowed:
                return None
            if decision.invalid:
                return "moderation_invalid"
            await self.repo.record_block(donation_id=d["id"], streamer_id=d["streamer_id"], identity_hash=identity,
                                         source=source, decision=decision)
            return "moderation_blocked"
        except Exception as exc:  # noqa: BLE001 - fail closed; never logs names or content
            log.warning("moderation unavailable", extra={"reason": "moderation_unavailable", "error": type(exc).__name__})
            return "moderation_unavailable"

    async def fallback(self, job: Job, reason: str) -> Effects | None:
        """Final failure: the silent audio, so the alert still plays (no effect when the donation has a voice
        message or hypersound of its own, already has audio or is no longer paid + approved)."""
        try:
            did = _donation_id(job)
        except Permanent:
            return None
        # No I/O here (R2 may be the very thing that is failing): the worker uploads the silence object at start.
        return self._set(did, self.store.public_url(SILENCE_KEY))


MAX_CALLS = 3  # provider calls per donation, for good: migration 0116 enforces it


class VoiceTranscriptionHandler:
    kind = "transcription"
    backoff = Backoff(base_seconds=30, cap_seconds=300, jitter=0.2)
    # everything ends inside the job's lease (180 s), counted from the claim: no call starts later than
    # lease - SAVE - CALL, so a worker that was frozen or had a slow download never starts one too late
    CALL_SECONDS = 60.0  # the whole paid call (the HTTP client's own limit is per network step)
    SAVE_SECONDS = 45.0  # kept free after it for storing the answer, with all its tries
    FINISH_SECONDS = 5.0  # the part of those kept for finishing the job itself
    RESERVE_SECONDS = 5.0  # the download ends this long before latest_start, for reserving the call
    save_delays = (1, 2, 4, 8)  # seconds between tries to store an answer

    # the database's refusals to reserve a call (migration 0116)
    SKIPS = {"transcribed": "already_transcribed", "not_eligible": "not_eligible", "reversed": "reversed"}
    REFUSALS = {"unclear": "earlier_attempt_interrupted", "too_old": "message_too_old",
                "stopped": "transcription_stopped", "exhausted": "attempts_exhausted"}

    def __init__(self, repo: AudioRepository, store: ObjectStore | None,
                 provider: TranscriptionProvider | None) -> None:
        self.repo, self.store, self.provider = repo, store, provider

    @staticmethod
    def _skip(d: dict | None) -> Done | None:
        reason = ("donation_missing" if d is None
                  else "already_transcribed" if d["transcribed"]
                  else "not_eligible" if d["payment_status"] != "success" or not d["voice_message_url"]
                  else "reversed" if d["fully_reversed"]  # Q-69: also when it was reversed after the request
                  else None)
        return Done({"outcome": "skipped", "reason": reason}) if reason else None

    async def run(self, job: Job) -> Done:
        did = _donation_id(job)
        d = await self.repo.donation_context(did)
        if skip := self._skip(d):
            return skip
        if self.provider is None or self.store is None:
            raise Permanent("providers_disabled")
        try:  # only ever this donation's own Phase 6 voice object in this environment's bucket
            key = payment_rules.upload_key(d["voice_message_url"], self.store.public_url(""), d["streamer_slug"],
                                           "voice")
        except ApiError:
            raise Permanent("voice_invalid") from None
        latest_start = job.lease_until - self.SAVE_SECONDS - self.CALL_SECONDS
        try:
            async with asyncio.timeout_at(latest_start - self.RESERVE_SECONDS):
                audio = await self.store.get_voice(key, max_bytes=VOICE_MAX_BYTES)
        except TimeoutError:
            raise Retryable("storage_unavailable") from None
        except StorageError as exc:
            if str(exc) == "too_large":
                raise Permanent("voice_too_large") from None
            if "NoSuchKey" in str(exc) or "404" in str(exc):
                raise Permanent("voice_missing") from None
            raise Retryable("storage_unavailable") from None
        if time.monotonic() > latest_start:  # no call is reserved yet, so another attempt may follow
            raise Retryable("too_late_for_call")
        reserved = await self.repo.reserve_call(job)  # committed, and its connection is given back
        result = reserved["result"]
        if result == "lost":
            raise LeaseLost()
        if result in self.SKIPS:
            return Done({"outcome": "skipped", "reason": self.SKIPS[result]})
        if result != "reserved":
            raise Permanent(self.REFUSALS[result])
        call = reserved["call"]
        try:
            if time.monotonic() > latest_start:
                await self._outcome(job, call, "not_called")
                raise Permanent("too_late_for_call")  # the reserved call is used up all the same
            try:
                async with asyncio.timeout(self.CALL_SECONDS):
                    transcript = await self.provider.transcribe(audio)
            except TimeoutError:
                await self._outcome(job, call, "timeout")
                raise Permanent("provider_timeout") from None
            except Retryable as exc:
                # a 429 may be tried again, unless it asks for a longer wait than the backoff allows or was the last
                # call; whether the provider charges for it is not documented
                limited = exc.reason == "provider_rate_limited"
                noted = await self._outcome(job, call, "rate_limited" if limited else "failed")
                if limited and noted and call < MAX_CALLS and (exc.retry_after or 0) <= self.backoff.cap_seconds:
                    raise
                raise Permanent(exc.reason) from None
            except Exception as exc:
                await self._outcome(job, call, "failed")
                if isinstance(exc, Permanent):
                    raise
                log.warning("transcription error", extra={"job_id": job.id, "error": type(exc).__name__})
                raise Permanent("internal_error") from None
            try:
                async with asyncio.timeout_at(job.lease_until - self.FINISH_SECONDS):
                    stored = await self._save(job, call, transcript)
            except TimeoutError:
                raise Permanent("save_timeout") from None
        except asyncio.CancelledError:  # shutdown: the call counts; a released job would only be refused (unclear)
            raise Permanent("interrupted") from None
        if stored == "lost":
            raise LeaseLost()
        return Done({"outcome": "transcribed" if stored == "stored" else "not_stored", "chars": len(transcript)})

    async def _outcome(self, job: Job, call: int, outcome: str) -> bool:
        """Whether it was noted. Without it the call stays unclear, and the job gets no other one."""
        try:
            return await self.repo.call_outcome(job, call, outcome)
        except psycopg.Error as exc:
            log.warning("transcription outcome not noted", extra={"job_id": job.id, "error": type(exc).__name__})
            return False

    async def _save(self, job: Job, call: int, transcript: str) -> str:
        """The database's answer (store_transcript). After the last try its error ends the attempt: the lease expires,
        and the next claim is refused another call."""
        for delay in (*self.save_delays, None):
            try:
                return await self.repo.store_transcript(job, call, transcript, self.provider.model)
            except psycopg.Error as exc:
                if delay is None:
                    raise
                log.warning("transcript not saved yet", extra={"reason": "database_unavailable",
                                                               "error": type(exc).__name__})
                await asyncio.sleep(delay)

    async def fallback(self, job: Job, reason: str) -> Effects | None:
        return None
