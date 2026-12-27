"""Paid audio providers over httpx (server-side only; keys never logged, returned or put in an exception).

  SpeechProvider        MiniMax t2a_v2 (speech-2.8-hd), ElevenLabs TTS (eleven_v4 -> eleven_multilingual_v2)
  SoundEffectProvider   ElevenLabs sound-generation (eleven_text_to_sound_v3, the creator's 3-10 s)
  MusicProvider         ElevenLabs music (music_v2_5, the creator's 5-30 s)
  TranscriptionProvider Sarvam speech-to-text-translate (saaras:v3, mode transcribe)

Failures raise the job errors with a fixed reason code (never a provider body):
  Retryable  timeout, network, HTTP 429 (Retry-After honoured), 5xx, malformed response
  Permanent  401/403 (credentials), 402 (quota), other 4xx (rejected / bad prompt), invalid audio limits
Generated audio must be a non-empty MP3 of at most 5 MB and 60 s (Phase 6 MP3 parser).
"""

import math
import re
from typing import Protocol

import httpx

from app.audio.text import strip_audio_tags
from app.jobs.retry import Permanent, Retryable
from app.soundboard.audio import Mp3Error, parse_mp3

MAX_AUDIO_BYTES = 5 * 1024 * 1024
MAX_AUDIO_SECONDS = 60.0
MAX_TRANSCRIPT_CHARS = 5000
RETRY_AFTER_CAP = 60.0
_EL_VOICE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
_MINIMAX_VOICE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")
_HEX = re.compile(r"^(?:[0-9a-fA-F]{2})+\Z")


class SpeechProvider(Protocol):
    name: str

    async def speech(self, text: str, voice_id: str, language_boost: str | None) -> bytes: ...


class SoundEffectProvider(Protocol):
    async def sound_effect(self, prompt: str, seconds: int) -> bytes: ...


class MusicProvider(Protocol):
    async def music(self, prompt: str, seconds: int) -> bytes: ...


class TranscriptionProvider(Protocol):
    model: str

    async def transcribe(self, audio: bytes) -> str: ...


def validate_audio(data: bytes) -> float:
    """Seconds of a provider's MP3, or a job error. Non-MP3 bytes are a malformed (retryable) response."""
    if not data:
        raise Retryable("empty_audio")
    if len(data) > MAX_AUDIO_BYTES:
        raise Permanent("audio_too_large")
    try:
        seconds = parse_mp3(data).duration_s
    except Mp3Error:
        raise Retryable("invalid_audio") from None
    if seconds > MAX_AUDIO_SECONDS:
        raise Permanent("audio_too_long")
    return seconds


def _retry_after(response: httpx.Response, cap: float) -> float | None:
    value = (response.headers.get("retry-after") or "").strip()
    if value.isdigit():
        return min(float(value), cap)
    return cap if value and cap == math.inf else None  # a date, uncapped: an unknown wait, the caller gives up


def raise_for_status(response: httpx.Response, retry_after_cap: float = RETRY_AFTER_CAP) -> None:
    status = response.status_code
    if 200 <= status < 300:
        return
    if status == 429:
        raise Retryable("provider_rate_limited", _retry_after(response, retry_after_cap))
    if status >= 500:
        raise Retryable("provider_unavailable")
    if status in (401, 403):
        raise Permanent("provider_auth")
    if status == 402:
        raise Permanent("provider_quota")
    raise Permanent("provider_rejected")


class _Http:
    retry_after_cap = RETRY_AFTER_CAP

    def __init__(self, api_key: str, base_url: str, timeout: float, transport: httpx.AsyncBaseTransport | None):
        if not api_key:
            raise ValueError("provider key missing")
        self._key, self._base, self._timeout, self._transport = api_key, base_url, timeout, transport

    def __repr__(self) -> str:
        return f"{type(self).__name__}(<redacted>)"

    async def _post(self, path: str, *, headers: dict, timeout: float | None = None, **kwargs) -> httpx.Response:
        try:
            async with httpx.AsyncClient(base_url=self._base, transport=self._transport,
                                         timeout=timeout or self._timeout, follow_redirects=False) as client:
                response = await client.post(path, headers=headers, **kwargs)
        except httpx.TimeoutException:
            raise Retryable("provider_timeout") from None
        except httpx.HTTPError:
            raise Retryable("provider_network") from None
        raise_for_status(response, self.retry_after_cap)
        return response


class MiniMaxProvider(_Http):
    """MiniMax t2a_v2. Errors arrive as HTTP 200 with base_resp.status_code != 0."""
    name = "minimax"
    MODEL = "speech-2.8-hd"
    _CODES = {1000: Retryable, 1001: Retryable, 1002: Retryable, 1039: Retryable,  # unknown/timeout/rate limits
              1004: Permanent, 1008: Permanent}  # auth / insufficient balance; anything else: rejected
    _REASONS = {1002: "provider_rate_limited", 1039: "provider_rate_limited", 1004: "provider_auth",
                1008: "provider_quota"}

    def __init__(self, api_key: str, *, transport=None, base_url: str = "https://api-uw.minimax.io",
                 timeout: float = 45.0) -> None:
        super().__init__(api_key, base_url, timeout, transport)

    async def speech(self, text: str, voice_id: str, language_boost: str | None) -> bytes:
        if not _MINIMAX_VOICE.match(voice_id or ""):
            raise Permanent("invalid_voice")
        response = await self._post("/v1/t2a_v2", headers={"Authorization": f"Bearer {self._key}"}, json={
            "model": self.MODEL, "text": strip_audio_tags(text), "stream": False,
            "language_boost": language_boost or "Hindi", "output_format": "hex",
            "voice_setting": {"voice_id": voice_id, "speed": 1.1, "vol": 5, "pitch": 0},
            "audio_setting": {"sample_rate": 32000, "bitrate": 128000, "format": "mp3", "channel": 1},
        })
        try:
            body = response.json()
        except ValueError:
            raise Retryable("bad_response") from None
        base = body.get("base_resp") if isinstance(body, dict) else None
        code = base.get("status_code") if isinstance(base, dict) else None
        if not isinstance(code, int) or isinstance(code, bool):
            raise Retryable("bad_response")
        if code != 0:
            error = self._CODES.get(code, Permanent)
            raise error(self._REASONS.get(code, "provider_unavailable" if error is Retryable else "provider_rejected"))
        data = body.get("data")
        if not isinstance(data, dict) or data.get("status") != 2 or not isinstance(data.get("audio"), str) \
                or not _HEX.match(data["audio"]):
            raise Retryable("bad_response")
        return bytes.fromhex(data["audio"])


class ElevenLabsProvider(_Http):
    name = "elevenlabs"
    TTS_MODEL, TTS_FALLBACK = "eleven_v4", "eleven_multilingual_v2"  # tags first; the fallback speaks them stripped
    # The donation's length is the creator's (migration 0047: sound effect 3-10 s, music 5-30 s). ElevenLabs:
    # duration_seconds "at least 0.5 and at most 30" (api-reference/text-to-sound-effects/convert); music_length_ms
    # "between 3000ms and 600000ms" (api-reference/music/compose). eleven_text_to_sound_v2, the sound-generation
    # default, "will be removed March 1, 2027" (overview/capabilities/sound-effects): v3 is pinned.
    MUSIC_MODEL = "music_v2_5"
    SFX_MODEL, SFX_PROMPT_INFLUENCE = "eleven_text_to_sound_v3", 0.3

    def __init__(self, api_key: str, *, transport=None, base_url: str = "https://api.elevenlabs.io",
                 timeout: float = 45.0, music_timeout: float = 90.0, sfx_timeout: float = 60.0) -> None:
        super().__init__(api_key, base_url, timeout, transport)
        self._music_timeout, self._sfx_timeout = music_timeout, sfx_timeout

    def _headers(self) -> dict:
        return {"xi-api-key": self._key, "Accept": "audio/mpeg"}

    async def _tts(self, text: str, voice_id: str, model: str) -> bytes:
        # eleven_v4 takes only Stability and Similarity (its docs: no style, speed or speaker boost)
        settings = ({"stability": 0.5, "similarity_boost": 0.75} if model == self.TTS_MODEL
                    else {"stability": 0.5, "similarity_boost": 0.75, "style": 0.3, "use_speaker_boost": True})
        response = await self._post(f"/v1/text-to-speech/{voice_id}", headers=self._headers(),
                                    params={"output_format": "mp3_44100_128"},
                                    json={"text": text, "model_id": model, "voice_settings": settings})
        return response.content

    async def speech(self, text: str, voice_id: str, language_boost: str | None) -> bytes:
        """eleven_v4 (owner 2026-11-28) performs the hype line's square-bracket audio tags; on any failure,
        eleven_multilingual_v2 speaks the line without them (legacy), so an alert never goes silent while either
        model answers, and its error is the one reported when both fail."""
        if not _EL_VOICE.match(voice_id or ""):
            raise Permanent("invalid_voice")
        try:
            return await self._tts(text, voice_id, self.TTS_MODEL)
        except (Retryable, Permanent):
            return await self._tts(strip_audio_tags(text), voice_id, self.TTS_FALLBACK)

    async def sound_effect(self, prompt: str, seconds: int) -> bytes:
        try:
            response = await self._post("/v1/sound-generation", headers=self._headers(),
                                        params={"output_format": "mp3_44100_128"}, timeout=self._sfx_timeout,
                                        json={"text": prompt, "duration_seconds": seconds,
                                              "prompt_influence": self.SFX_PROMPT_INFLUENCE, "loop": False,
                                              "model_id": self.SFX_MODEL})
        except Permanent as exc:
            raise Permanent("bad_prompt" if exc.reason == "provider_rejected" else exc.reason) from None
        return response.content

    async def music(self, prompt: str, seconds: int) -> bytes:
        try:
            response = await self._post("/v1/music", headers=self._headers(), timeout=self._music_timeout,
                                        params={"output_format": "mp3_44100_128"},
                                        json={"prompt": prompt, "music_length_ms": seconds * 1000,
                                              "model_id": self.MUSIC_MODEL})
        except Permanent as exc:
            raise Permanent("bad_prompt" if exc.reason == "provider_rejected" else exc.reason) from None
        return response.content


class SarvamProvider(_Http):
    name = "sarvam"
    model = "saaras:v3"
    retry_after_cap = math.inf  # the handler must see a wait longer than its own backoff

    def __init__(self, api_key: str, *, transport=None, base_url: str = "https://api.sarvam.ai",
                 timeout: float = 60.0) -> None:
        super().__init__(api_key, base_url, timeout, transport)

    async def transcribe(self, audio: bytes) -> str:
        response = await self._post("/speech-to-text-translate", headers={"api-subscription-key": self._key},
                                    files={"file": ("audio.webm", audio, "audio/webm")},
                                    data={"model": self.model, "mode": "transcribe"})
        try:
            body = response.json()
        except ValueError:
            raise Retryable("bad_response") from None
        if not isinstance(body, dict):
            raise Retryable("bad_response")
        transcript = next((body[k] for k in ("transcript", "text", "result") if isinstance(body.get(k), str)), None)
        if transcript is None:
            raise Retryable("bad_response")
        return transcript.strip()[:MAX_TRANSCRIPT_CHARS]
