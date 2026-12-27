"""donation_audio and transcription handlers with in-memory fakes (repository, R2, providers).
tests/jobs/test_jobs_db.py repeats the important flows through PostgreSQL and the real worker."""

import asyncio
import dataclasses
import importlib.util
import logging
import random
import re
import time
import uuid
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from app.audio import handlers
from app.audio.handlers import (
    DonationAudioHandler,
    VoiceTranscriptionHandler,
    audio_key,
    plan_audio,
    route_speech,
)
from app.audio.silence import silent_mp3
from app.audio.transcriptions import REFUSALS
from app.jobs.queue import KINDS, LEASE_SECONDS, Job, LeaseLost
from app.jobs.retry import Permanent, Retryable, Waiting
from app.storage.memory import InMemoryObjectStore, StoredObject
from app.storage.r2 import SILENCE_KEY

BASE = "https://media.example.test"
SID, DID = str(uuid.uuid4()), str(uuid.uuid4())
VOICE_KEY = f"voice-messages/creator-a_1800000000000_{'d' * 32}.webm"
MP3 = silent_mp3()
SECRET_MESSAGE = "my very private donor message"
MOD_KEY = "TEST-ONLY-moderation-key"


def donation(**kw) -> dict:
    row = dict(id=DID, streamer_id=SID, donor_name="Ravi", amount=Decimal("100.00"), currency="INR",
               amount_inr=Decimal("100.00"), message=SECRET_MESSAGE, payment_status="success",
               moderation_status="auto_approved", tts_audio_url=None, voice_message_url=None, hypersound_url=None,
               media_url=None, media_type=None, ai_kind=None, ai_prompt=None, ai_seconds=None,
               streamer_slug="creator-a",
               streamer_name="Creator A", tts_enabled=True, min_tts_amount_inr=None,
               tts_voice_id="moss_audio_creator", el_voice_id=None, tts_language_boost="Hindi", transcribed=False, fully_reversed=False)
    row.update(kw)
    return row


class FakeRepo:
    def __init__(self, row: dict | None) -> None:
        self.row, self.commands, self.blocked, self.fail_probe = row, (0, False), 0, False
        self.blocks, self.hashes, self.urls, self.transcripts, self.ai_queries = [], [], {}, {}, []
        self.save_errors, self.stores, self.owned = [], "stored", True
        self.calls, self.refuse, self.outcome_error = [], None, None  # one entry per reserved call: its outcome
        self.ready = []  # Phase 9: audio-ready outbox events written by the completion effects

    async def donation_context(self, did):
        return dict(self.row) if self.row and self.row["id"] == did else None

    async def recent_ai(self, streamer_id, donor_name, kind, donation_id):
        self.ai_queries.append(kind)
        return self.commands

    async def blocked_recently(self, identity):
        if self.fail_probe:
            raise RuntimeError("db down")
        self.hashes.append(identity)
        return self.blocked

    async def record_block(self, **kw):
        self.blocks.append(kw)

    async def set_audio_url(self, cur, did, url):
        self.urls[did] = url

    async def audio_ready(self, cur, did):
        self.ready.append(did)
        return True

    async def reserve_call(self, job):
        """migration 0116's transcription_reserve, as far as the handler needs it."""
        if self.refuse or not self.owned:
            return {"result": self.refuse or "lost"}
        self.calls.append(None)
        return {"result": "reserved", "call": len(self.calls)}

    async def call_outcome(self, job, call, outcome):
        if self.outcome_error:
            raise self.outcome_error
        self.calls[call - 1] = outcome
        return True

    async def store_transcript(self, job, call, transcript, model):
        if not self.owned:
            return "lost"
        if self.save_errors:
            raise self.save_errors.pop()
        self.transcripts[job.dedupe_key] = {"transcript": transcript, "model": model}
        return self.stores


class FakeSpeech:
    def __init__(self, name, result=MP3):
        self.name, self.result, self.calls = name, result, []

    async def speech(self, text, voice, boost):
        self.calls.append((text, voice, boost))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class FakeCommands:
    def __init__(self, result=MP3):
        self.result, self.sfx, self.music_calls = result, [], []

    async def sound_effect(self, prompt, seconds):
        self.sfx.append((prompt, seconds))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    async def music(self, prompt, seconds):
        self.music_calls.append((prompt, seconds))
        return self.result


class World:
    def __init__(self, row=None, *, enabled=True, mod_key=MOD_KEY):
        self.repo = FakeRepo(row if row is not None else donation())
        self.store = InMemoryObjectStore(BASE)
        self.minimax, self.eleven, self.commands = FakeSpeech("minimax"), FakeSpeech("elevenlabs"), FakeCommands()
        self.handler = DonationAudioHandler(
            self.repo, self.store, speech={"minimax": self.minimax, "elevenlabs": self.eleven},
            sound_effects=self.commands, music=self.commands, moderation_key=mod_key,
            default_voice="moss_audio_default", providers_enabled=enabled, rng=random.Random(3))

    def provider_calls(self):
        return len(self.minimax.calls) + len(self.eleven.calls) + len(self.commands.sfx) + len(self.commands.music_calls)

    def run(self, job=None):
        done = asyncio.run(self.handler.run(job or make_job()))
        if done.effects:
            asyncio.run(done.effects(None))
        return done


def make_job(did=DID, payload=None) -> Job:
    return Job(str(uuid.uuid4()), "donation_audio", did, {"donation_id": did} if payload is None else payload,
               1, 4, "w1", False)


GEN_KEY = audio_key(SID, DID, MOD_KEY)
GEN_URL = f"{BASE}/{GEN_KEY}"
SILENCE_URL = f"{BASE}/{SILENCE_KEY}"


# ── eligibility and the decision tree ───────────────────────────────────────

@pytest.mark.parametrize("row, reason", [
    (None, "donation_missing"), (donation(payment_status="pending"), "not_approved"),
    (donation(payment_status="failed"), "not_approved"), (donation(moderation_status="rejected"), "not_approved"),
    (donation(moderation_status="pending"), "not_approved"), (donation(fully_reversed=True), "reversed"),
    (donation(fully_reversed=True, ai_kind="sfx", ai_prompt="airhorn", ai_seconds=5), "reversed"),
    (donation(fully_reversed=True, hypersound_url="https://x/y.mp3"), "reversed"),
    (donation(tts_audio_url="https://x/y.mp3"), "already_has_audio"),
])
def test_ineligible_donations_are_skipped(row, reason):
    w = World()
    w.repo.row = row
    done = w.run()
    assert done.result == {"outcome": "skipped", "reason": reason} and done.effects is None and w.provider_calls() == 0
    assert w.repo.ready == []  # no audio-ready event for a skipped job


def test_hypersound_plays_itself():
    w = World(donation(hypersound_url=f"{BASE}/hypersounds/Horn.mp3"))
    assert w.run().result == {"outcome": "hypersound"} and w.repo.urls == {} and w.provider_calls() == 0
    assert w.repo.ready == [DID]  # Phase 9: its own audio is ready


def test_voice_must_be_this_creators_existing_upload():
    w = World(donation(voice_message_url=f"{BASE}/{VOICE_KEY}"))
    w.store.objects[VOICE_KEY] = StoredObject(b"v", "audio/webm", "", {})
    assert w.run().result == {"outcome": "voice"} and w.repo.urls == {} and w.provider_calls() == 0
    assert w.repo.ready == [DID]


@pytest.mark.parametrize("url, reason", [
    (f"https://evil.example/{VOICE_KEY}", "voice_invalid"),
    (f"{BASE}/voice-messages/other-creator_1800000000000_{'d' * 32}.webm", "voice_invalid"),
    (f"{BASE}/voice-messages/../{VOICE_KEY}", "voice_invalid"),
    ("http://169.254.169.254/latest/meta-data", "voice_invalid"),
    (f"{BASE}/{VOICE_KEY}", "voice_missing"),
])
def test_bad_or_missing_voice_is_a_permanent_failure(url, reason):
    w = World(donation(voice_message_url=url))
    with pytest.raises(Permanent) as exc:
        w.run()
    assert exc.value.reason == reason and w.provider_calls() == 0 and w.repo.ready == []


def test_text_donation_uses_minimax_and_a_deterministic_key():
    w = World()
    done = w.run()
    assert done.result["outcome"] == "speech" and done.result["provider"] == "minimax"
    assert w.repo.urls == {DID: GEN_URL} and w.store.objects[GEN_KEY].content_type == "audio/mpeg"
    assert w.repo.ready == [DID]  # exactly one audio-ready, with the URL write
    ((text, voice, boost),) = w.minimax.calls
    assert voice == "moss_audio_creator" and boost == "Hindi" and "Ravi" in text and "100 rupees" in text
    assert SECRET_MESSAGE in text


@pytest.mark.parametrize("tts_voice, el_voice, message, provider, voice", [
    ("moss_audio_x", None, "hi", "minimax", "moss_audio_x"),
    ("moss_audio_x", "elv", "hi", "minimax", "moss_audio_x"),
    ("moss_audio_x", "elv", "\U0001F600\U0001F601\U0001F602\U0001F923\U0001F603\U0001F604", "elevenlabs", "elv"),
    ("hindi_female_1_v2", "elv", "hi", "elevenlabs", "elv"),
    ("hindi_female_1_v2", None, "hi", "minimax", "moss_audio_default"),  # D4: never an id MiniMax rejects
    (None, None, "hi", "minimax", "moss_audio_default"),
])
def test_speech_routing(tts_voice, el_voice, message, provider, voice):
    w = World(donation(tts_voice_id=tts_voice, el_voice_id=el_voice, message=message))
    assert w.run().result["provider"] == provider
    calls = w.minimax.calls if provider == "minimax" else w.eleven.calls
    assert calls[0][1] == voice
    assert route_speech(tts_voice, el_voice, False, "d")[0] == ("elevenlabs" if tts_voice and not tts_voice.startswith(
        "moss") and el_voice else "minimax")


@pytest.mark.parametrize("cols, reason", [
    ({"amount_inr": Decimal("39.99")}, "below_tts_minimum"),
    ({"amount_inr": Decimal("79"), "min_tts_amount_inr": Decimal("80")}, "below_tts_minimum"),
    ({"amount_inr": Decimal("39"), "min_tts_amount_inr": Decimal("10")}, "below_tts_minimum"),  # Rs 40 floor wins
    ({"tts_enabled": False}, "tts_disabled"),
    ({"tts_enabled": False, "media_url": f"{BASE}/donation-media/x.png"}, "tts_disabled"),
])
def test_silent_cases(cols, reason):
    w = World(donation(**cols))
    done = w.run()
    assert done.result == {"outcome": "silent", "reason": reason} and w.repo.urls == {DID: SILENCE_URL}
    assert w.repo.ready == [DID]
    assert w.store.objects[SILENCE_KEY].data == silent_mp3() and w.provider_calls() == 0


def test_tts_minimum_boundaries():
    assert plan_audio(donation(amount_inr=Decimal("40"))).kind == "speech"
    assert plan_audio(donation(amount_inr=Decimal("80"), min_tts_amount_inr=Decimal("80"))).kind == "speech"
    assert plan_audio(donation(amount_inr=Decimal("5"), media_url="m", media_type="gif")).kind == "speech"  # media: no minimum


def test_media_announcement():
    w = World(donation(media_url=f"{BASE}/donation-media/a.gif", media_type="gif"))
    done = w.run()
    text = w.minimax.calls[0][0]
    assert done.result["outcome"] == "speech" and text.endswith("And they sent a GIF.") and SECRET_MESSAGE not in text


def ai(kind="sfx", prompt="door creak", seconds=None, **kw):
    """An AI sound request as checkout stores it (migration 0047): the prompt in its own column, no message."""
    return donation(message=None, ai_kind=kind, ai_prompt=prompt,
                    ai_seconds=seconds if seconds is not None else {"sfx": 5, "music": 10}[kind], **kw)


@pytest.mark.parametrize("kind, prompt, seconds, sent", [("sfx", "door creak", 3, "door creak"),
                                                        ("sfx", "  thunder ", 10, "thunder"),
                                                        ("music", "lofi &amp; rain", 30, "lofi & rain")])
def test_ai_requests_use_the_prompt_and_the_creators_length(kind, prompt, seconds, sent):
    w = World(ai(kind, prompt, seconds))
    done = w.run()
    assert done.result["outcome"] == kind and w.repo.urls == {DID: GEN_URL}
    assert (w.commands.sfx if kind == "sfx" else w.commands.music_calls) == [(sent, seconds)]
    assert w.minimax.calls == [] and w.eleven.calls == []


def test_ai_requests_play_even_with_tts_off():  # the AI kinds are HyperSounds, not speech
    w = World(ai("music", tts_enabled=False))
    assert w.run().result["outcome"] == "music"


@pytest.mark.parametrize("message", ["!sfx door creak", "  !SFX thunder", "!testmusic lofi beat"])
def test_the_retired_commands_are_only_spoken_text(message):
    """Owner 2026-11-29: a text donation's message is only spoken text. The typed commands generate nothing."""
    w = World(donation(message=message))
    done = w.run()
    assert done.result["outcome"] == "speech" and w.commands.sfx == [] and w.commands.music_calls == []
    assert w.repo.ai_queries == [] and len(w.minimax.calls) == 1


@pytest.mark.parametrize("kind, limit", [("sfx", 10), ("music", 5)])
def test_ai_limits_per_donor_per_hour_and_one_in_flight(kind, limit):
    w = World(ai(kind))
    w.repo.commands = (limit, False)
    assert w.run().result == {"outcome": "silent", "reason": "ai_rate_limited"} and w.provider_calls() == 0
    assert w.repo.ai_queries == [kind]
    w = World(ai(kind))  # an EARLIER request still waits for its audio: this one waits too, never silenced (run-6)
    w.repo.commands = (0, True)
    with pytest.raises(Waiting, match="ai_in_flight"):
        w.run()
    assert w.provider_calls() == 0 and w.repo.ai_queries == [kind]
    w = World(ai(kind))
    w.repo.commands = (limit - 1, False)
    assert w.run().result["outcome"] == kind


def test_providers_disabled_means_silence_and_no_call():
    w = World(enabled=False)
    assert w.run().result == {"outcome": "silent", "reason": "providers_disabled"} and w.provider_calls() == 0


def test_routed_provider_not_configured():
    w = World(donation(tts_voice_id="other", el_voice_id="elv"))
    del w.handler.speech["elevenlabs"]
    assert w.run().result == {"outcome": "silent", "reason": "provider_not_configured"}
    w = World(ai("sfx"))
    w.handler.sound_effects = None
    assert w.run().result["reason"] == "provider_not_configured"


# ── idempotency ─────────────────────────────────────────────────────────────

def test_existing_object_is_reused_without_a_provider_call():
    w = World()
    w.store.objects[GEN_KEY] = StoredObject(MP3, "audio/mpeg", "", {})
    done = w.run()
    assert done.result == {"outcome": "speech", "reused": True} and w.repo.urls == {DID: GEN_URL}
    assert w.repo.ready == [DID]
    assert w.provider_calls() == 0


def test_audio_keys_only_from_uuids():
    assert re.fullmatch(rf"tts-audio/{SID}/{DID}-[0-9a-f]{{32}}\.mp3", audio_key(SID, DID, MOD_KEY))
    for bad in ("../x", "x/../../y", SID.upper(), "", None):
        with pytest.raises(Permanent):
            audio_key(bad, DID, MOD_KEY)
    with pytest.raises(Permanent):
        audio_key(SID, DID, "")


def test_audio_key_is_not_derivable_from_the_ids_alone():
    # An OBS token holder learns both ids; without the server key it cannot name a hidden message's audio.
    key = audio_key(SID, DID, MOD_KEY)
    assert key != f"tts-audio/{SID}/{DID}.mp3" and key != audio_key(SID, DID, "another-key")
    assert key == audio_key(SID, DID, MOD_KEY) and key != audio_key(SID, str(uuid.uuid4()), MOD_KEY)


def test_hidden_message_audio_is_not_at_the_legacy_key():
    w = World()
    w.run()
    assert f"tts-audio/{SID}/{DID}.mp3" not in w.store.objects and GEN_KEY in w.store.objects


@pytest.mark.parametrize("did, payload", [("not-a-uuid", {"donation_id": "not-a-uuid"}),
                                          (DID, {"donation_id": str(uuid.uuid4())}), (DID, {})])
def test_bad_payload_is_permanent(did, payload):
    w = World()
    with pytest.raises(Permanent) as exc:
        asyncio.run(w.handler.run(make_job(did, payload)))
    assert exc.value.reason == "bad_payload"


# ── moderation ──────────────────────────────────────────────────────────────

def test_moderation_block_is_audited_with_a_hash_and_silenced():
    w = World(donation(message="you are a nigger", donor_name="Rahul"))
    done = w.run()
    assert done.result == {"outcome": "silent", "reason": "moderation_blocked"} and w.provider_calls() == 0
    (block,) = w.repo.blocks
    assert block["source"] == "tts" and block["decision"].category == "racial"
    assert len(block["identity_hash"]) == 64 and "Rahul" not in block["identity_hash"].lower()


@pytest.mark.parametrize("name, rule", [("Rahul " * 12 + "Om niggard", "rac.nword.3"),
                                        ("Rahul " * 12 + "Ram rapeseed", "sv.rape.0")])
def test_spoken_name_cut_is_moderated(name, rule):
    # Security audit 2026-11-26: the full name is allowlisted, but the 80-char spoken cut ends in a blocked term.
    from app.audio.moderation import moderate_for_tts
    assert moderate_for_tts(name, None, "Creator A").allowed
    w = World(donation(donor_name=name, message=None))
    assert w.run().result == {"outcome": "silent", "reason": "moderation_blocked"} and w.provider_calls() == 0
    assert w.repo.blocks[0]["decision"].rule_id == rule


class PickLine:
    """An rng whose randrange always returns one hype-line index (the donor cannot choose it, the test can)."""

    def __init__(self, index: int) -> None:
        self.index = index

    def randrange(self, n: int) -> int:
        assert 0 <= self.index < n
        return self.index


@pytest.mark.parametrize("name, message, amount, line, rule", [
    # legendary line 13 "{user_name}, you didn't have to do that!" completes the CRITICAL phrase "kms you"
    ("kms", "nice job bro", "5000.00", 13, "thr.term.1"),
    # insane line 15 "{user_name}, what are you doing?!" puts a target before the message's "should die"
    ("Jo", "should die nice job bro", "2500.00", 15, "ctx.threat.die_target"),
])
def test_the_exact_spoken_sentence_is_moderated(name, message, amount, line, rule):
    # Security audit run-4: the donor parts pass alone; only the assembled hype-line sentence is blocked.
    from app.audio.moderation import moderate_for_tts
    assert moderate_for_tts(name, message, "Creator A").allowed
    w = World(donation(donor_name=name, message=message, amount=Decimal(amount), amount_inr=Decimal(amount)))
    w.handler.rng = PickLine(line)
    assert w.run().result == {"outcome": "silent", "reason": "moderation_blocked"} and w.provider_calls() == 0
    assert w.repo.blocks[0]["decision"].rule_id == rule


def test_every_hype_line_alone_passes_moderation():
    # The final pass must not silence ordinary donations: no hype line with a benign name and message is blocked.
    from app.audio.moderation import moderate_for_tts
    from app.audio.text import announcement
    for amount in ("40.00", "100.00", "250.00", "500.00", "1000.00", "2500.00", "5000.00"):  # all seven tiers
        for line in range(20):
            words = announcement(donor_name="Ravi", amount=Decimal(amount), currency="INR", amount_inr=Decimal(amount),
                                 message="great stream", media_type=None, is_media=False, language_boost=None,
                                 rng=PickLine(line))
            assert moderate_for_tts("Ravi", words, "Creator A").allowed, (amount, line)


def test_probe_limit_blocks_clean_text_too():
    w = World(donation(message="nice stream"))
    w.repo.blocked = 3
    assert w.run().result["reason"] == "moderation_blocked" and w.repo.blocks[0]["decision"].rule_id == "probe_limit"


@pytest.mark.parametrize("kind", ["sfx", "music"])
def test_a_blocked_prompt_plays_silence_with_an_audit_row(kind):
    """Today's blocked-command behaviour: the donation stays paid and approved, the alert plays silence and the block is
    recorded (the dashboard shows it as blocked by moderation, the prompt hidden)."""
    w = World(ai(kind, "kill you"))
    done = w.run()
    assert done.result == {"outcome": "silent", "reason": "moderation_blocked"} and w.repo.urls == {DID: SILENCE_URL}
    assert w.repo.blocks[0]["source"] == kind and w.provider_calls() == 0


@pytest.mark.parametrize("setup", ["no_key", "probe_error"])
def test_moderation_fails_closed(setup):
    w = World(mod_key="" if setup == "no_key" else MOD_KEY)
    w.repo.fail_probe = setup == "probe_error"
    assert w.run().result == {"outcome": "silent", "reason": "moderation_unavailable"}
    assert w.provider_calls() == 0 and w.repo.blocks == []


def test_same_supporter_same_hash_per_creator():
    from app.audio.repository import supporter_hash
    assert supporter_hash("k", SID, " Ravi ") == supporter_hash("k", SID, "ravi")
    assert supporter_hash("k", SID, "ravi") != supporter_hash("k", str(uuid.uuid4()), "ravi")
    assert supporter_hash("k", SID, "ravi") != supporter_hash("other", SID, "ravi")
    with pytest.raises(ValueError):
        supporter_hash("", SID, "ravi")


# ── failures and fallback ───────────────────────────────────────────────────

@pytest.mark.parametrize("error", [Retryable("provider_timeout"), Retryable("provider_rate_limited", 7),
                                   Permanent("provider_auth"), Permanent("provider_quota")])
def test_provider_errors_propagate(error):
    w = World()
    w.minimax.result = error
    with pytest.raises(type(error)) as exc:
        w.run()
    assert exc.value.reason == error.reason and w.repo.urls == {}


def test_malformed_audio_is_retryable_and_never_stored():
    w = World()
    w.minimax.result = b"<html>gateway error</html>" * 20
    with pytest.raises(Retryable) as exc:
        w.run()
    assert exc.value.reason == "invalid_audio" and not any(k.startswith("tts-audio/") for k in w.store.objects)


def test_r2_failures_are_retryable():
    w = World()
    w.store.fail_with, w.store.fail_ops = "r2_InternalError", {"put"}
    with pytest.raises(Retryable) as exc:
        w.run()
    assert exc.value.reason == "storage_unavailable" and w.repo.urls == {}
    w = World()
    w.store.fail_with, w.store.fail_ops = "r2_InternalError", {"head"}
    with pytest.raises(Retryable):
        w.run()


def test_fallback_writes_silence_without_touching_r2():
    w = World()
    w.store.fail_with = "r2_InternalError"  # every R2 operation fails
    effects = asyncio.run(w.handler.fallback(make_job(), "provider_auth"))
    asyncio.run(effects(None))
    assert w.repo.urls == {DID: SILENCE_URL} and w.repo.ready == [DID]  # the fallback also announces readiness
    assert asyncio.run(w.handler.fallback(make_job("bad", {"donation_id": "bad"}), "x")) is None


def test_nothing_sensitive_is_logged(caplog):
    caplog.set_level(logging.DEBUG)
    w = World(donation(message=SECRET_MESSAGE))
    w.run()
    w2 = World(mod_key="")
    w2.repo.fail_probe = True
    w2.run()
    text = "\n".join(r.getMessage() + str(r.__dict__) for r in caplog.records)
    assert SECRET_MESSAGE not in text and MOD_KEY not in text and "Ravi" not in text


# ── voice transcription ─────────────────────────────────────────────────────

class FakeSarvam:
    model = "saaras:v3"

    def __init__(self, result="namaste"):
        self.result, self.calls = result, []

    async def transcribe(self, audio):
        self.calls.append(audio)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def transcribe(row, store=None, provider="default"):
    repo = FakeRepo(row)
    store = store or InMemoryObjectStore(BASE)
    sarvam = FakeSarvam() if provider == "default" else provider
    h = VoiceTranscriptionHandler(repo, store, sarvam)
    job = Job(str(uuid.uuid4()), "transcription", DID, {"donation_id": DID}, 1, 3, "w", False)
    done = asyncio.run(h.run(job))
    if done.effects:
        asyncio.run(done.effects(None))
    return done, repo, sarvam


def test_transcription_reads_only_the_donations_own_voice_object():
    store = InMemoryObjectStore(BASE)
    store.objects[VOICE_KEY] = StoredObject(b"OPUS-BYTES", "audio/webm", "", {})
    done, repo, sarvam = transcribe(donation(voice_message_url=f"{BASE}/{VOICE_KEY}"), store)
    assert done.result == {"outcome": "transcribed", "chars": 7} and sarvam.calls == [b"OPUS-BYTES"]
    assert repo.transcripts[DID]["transcript"] == "namaste" and repo.transcripts[DID]["model"] == "saaras:v3"


@pytest.mark.parametrize("url", ["http://169.254.169.254/latest/meta-data", "file:///etc/passwd",
                                 f"https://evil.example/{VOICE_KEY}", f"{BASE}/voice-messages/../../system/silence.mp3",
                                 f"{BASE}/voice-messages/other-creator_1800000000000_{'d' * 32}.webm"])
def test_transcription_never_fetches_other_urls(url):
    sarvam = FakeSarvam()
    with pytest.raises(Permanent) as exc:
        transcribe(donation(voice_message_url=url), provider=sarvam)
    assert exc.value.reason == "voice_invalid" and sarvam.calls == []


@pytest.mark.parametrize("row, reason", [(donation(transcribed=True, voice_message_url="x"), "already_transcribed"),
                                         (donation(payment_status="pending", voice_message_url="x"), "not_eligible"),
                                         (donation(), "not_eligible"), (None, "donation_missing"),
                                         (donation(fully_reversed=True, voice_message_url="x"), "reversed")])
def test_transcription_skips(row, reason):
    done, _, sarvam = transcribe(row)
    assert done.result["reason"] == reason and sarvam.calls == []


@pytest.mark.parametrize("refusal, reason", [("reversed", "reversed"), ("transcribed", "already_transcribed"),
                                             ("not_eligible", "not_eligible")])
def test_a_donation_that_changed_during_the_fetch_is_skipped_without_a_call(refusal, reason):
    handler, job, repo, sarvam = voice_job(refuse=refusal)
    done = asyncio.run(handler.run(job))
    assert done.result == {"outcome": "skipped", "reason": reason} and sarvam.calls == [] and done.effects is None


@pytest.mark.parametrize("refusal, reason", [("unclear", "earlier_attempt_interrupted"), ("too_old", "message_too_old"),
                                             ("stopped", "transcription_stopped"), ("exhausted", "attempts_exhausted")])
def test_a_call_the_database_refuses_is_never_made(refusal, reason):
    handler, job, repo, sarvam = voice_job(refuse=refusal)
    with pytest.raises(Permanent, match=reason):
        asyncio.run(handler.run(job))
    assert sarvam.calls == []


def test_the_call_is_reserved_before_the_provider_is_contacted():
    handler, job, repo, sarvam = voice_job()
    call, seen = sarvam.transcribe, []

    async def transcribe(audio):
        seen.append(list(repo.calls))
        return await call(audio)
    sarvam.transcribe = transcribe
    asyncio.run(handler.run(job))
    assert seen == [[None]]


def test_a_database_error_while_reserving_makes_no_call():
    handler, job, repo, sarvam = voice_job()

    async def down(_):
        raise psycopg.OperationalError("connection lost during the commit")
    repo.reserve_call = down
    with pytest.raises(psycopg.OperationalError):
        asyncio.run(handler.run(job))
    assert sarvam.calls == []


def test_a_rate_limit_on_the_last_call_or_one_that_was_not_noted_ends_the_job():
    for state, outcomes in (({"calls": ["rate_limited"] * 2}, ["rate_limited"] * 3),
                            ({"outcome_error": psycopg.OperationalError("down")}, [None])):
        handler, job, repo, sarvam = voice_job(**state)
        sarvam.result = Retryable("provider_rate_limited", 7)
        with pytest.raises(Permanent, match="provider_rate_limited"):
            asyncio.run(handler.run(job))
        assert repo.calls == outcomes


def voice_job(*, reclaimed=False, **repo_state):
    """(handler, job, repo, provider) of a voice donation whose file is there; saves are retried without waiting."""
    repo, store, sarvam = FakeRepo(donation(voice_message_url=f"{BASE}/{VOICE_KEY}")), InMemoryObjectStore(BASE), FakeSarvam()
    vars(repo).update(repo_state)
    store.objects[VOICE_KEY] = StoredObject(b"OPUS-BYTES", "audio/webm", "", {})
    handler = VoiceTranscriptionHandler(repo, store, sarvam)
    handler.save_delays = (0, 0, 0, 0)
    return handler, Job(str(uuid.uuid4()), "transcription", DID, {"donation_id": DID}, 1, 3, "w", reclaimed), repo, sarvam


def test_a_paid_answer_is_saved_again_not_bought_again():
    handler, job, repo, sarvam = voice_job(save_errors=[psycopg.OperationalError("down") for _ in range(4)])
    assert asyncio.run(handler.run(job)).result["outcome"] == "transcribed"
    assert len(sarvam.calls) == 1 and repo.transcripts[DID]["transcript"] == "namaste"


def test_a_database_that_stays_away_ends_the_attempt_after_one_call():
    handler, job, repo, sarvam = voice_job(save_errors=[psycopg.OperationalError("down") for _ in range(9)])
    with pytest.raises(psycopg.OperationalError):
        asyncio.run(handler.run(job))
    assert len(sarvam.calls) == 1 and repo.transcripts == {}


def test_a_transcript_the_database_declines_is_reported_as_not_stored():
    handler, job, _, _ = voice_job(stores="reversed")
    assert asyncio.run(handler.run(job)).result["outcome"] == "not_stored"


@pytest.mark.parametrize("error, raised", [(Retryable("provider_rate_limited", 7), Retryable), *[
    (e, Permanent) for e in (Retryable("provider_rate_limited", 301), Retryable("provider_timeout"), Retryable("provider_network"), Retryable("provider_unavailable"),
                             Retryable("bad_response"), Permanent("provider_quota"), KeyError("bug"))]])
def test_only_a_rate_limit_within_the_backoff_is_retried(error, raised):
    handler, job, repo, sarvam = voice_job()

    async def transcribe(audio):
        raise error
    sarvam.transcribe = transcribe
    with pytest.raises(raised) as exc:
        asyncio.run(handler.run(job))
    assert exc.value.reason == getattr(error, "reason", "internal_error")
    assert repo.calls == ["rate_limited" if exc.value.reason == "provider_rate_limited" else "failed"]


def timed(left: float, **limits):
    """voice_job with `left` seconds until a call may no longer start, and shorter limits."""
    handler, job, repo, sarvam = voice_job()
    vars(handler).update(limits)
    until = time.monotonic() + left + handler.SAVE_SECONDS + handler.CALL_SECONDS
    return handler, dataclasses.replace(job, lease_until=until), repo, sarvam


async def forever(*_, **__):
    await asyncio.Event().wait()


def test_the_code_and_migration_0116_agree_on_the_limits_and_refusals():
    (path,) = (Path(__file__).resolve().parents[3] / "database" / "migrations" / "versions").glob("0116_*.py")
    spec = importlib.util.spec_from_file_location("m0116", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    h = VoiceTranscriptionHandler
    assert (handlers.MAX_CALLS, KINDS[h.kind], h.kind) == (m.MAX_CALLS, m.MAX_ATTEMPTS, m.KIND) and m.MAX_REQUESTS == 3
    answers = {"lost", "reserved", "too_old", "stopped"} | set(re.findall(r"'result', '(\w+)'", m.RESERVE_SQL))
    assert answers == {"lost", "reserved", *h.SKIPS, *h.REFUSALS}
    asked = set(re.findall(r"RETURN '(\w+)'", m.REQUEST_SQL)) | {"too_old", "stopped"}
    assert asked == {"accepted", "active", "transcribed", *REFUSALS}


def test_the_limits_fit_into_the_lease():
    h = VoiceTranscriptionHandler
    assert sum(h.save_delays) + h.FINISH_SECONDS < h.SAVE_SECONDS and h.RESERVE_SECONDS + h.CALL_SECONDS + h.SAVE_SECONDS < LEASE_SECONDS


def test_a_slow_download_is_given_up_before_a_call_would_be_late():
    handler, job, _, sarvam = timed(0.05)
    handler.store.get_voice = forever
    with pytest.raises(Retryable, match="storage_unavailable"):
        asyncio.run(handler.run(job))
    assert sarvam.calls == []


@pytest.mark.parametrize("at, reserved, raised", [("get_voice", [], Retryable), ("reserve_call", ["not_called"], Permanent)])
def test_a_worker_frozen_before_the_call_does_not_start_it(at, reserved, raised):
    """Before the reservation nothing is used up; after it the call is lost, never given back."""
    handler, job, repo, sarvam = timed(0.5, RESERVE_SECONDS=0)
    owner = handler.store if at == "get_voice" else repo
    inner = getattr(owner, at)

    async def frozen(*args, **kw):
        result = await inner(*args, **kw)
        time.sleep(0.7)  # the whole process stands still
        return result
    setattr(owner, at, frozen)
    with pytest.raises(raised, match="too_late_for_call|storage_unavailable"):
        asyncio.run(handler.run(job))
    assert repo.calls == reserved and sarvam.calls == []


def test_the_whole_call_has_one_time_limit_and_is_not_retried():
    handler, job, _, sarvam = timed(5, CALL_SECONDS=0.05)
    sarvam.transcribe = forever
    with pytest.raises(Permanent, match="provider_timeout"):
        asyncio.run(handler.run(job))


def test_saving_ends_before_the_lease_does():
    handler, job, repo, sarvam = timed(0.2, CALL_SECONDS=0.1, SAVE_SECONDS=0.2, FINISH_SECONDS=0.1)
    repo.store_transcript = forever
    with pytest.raises(Permanent, match="save_timeout"):
        asyncio.run(handler.run(job))
    assert time.monotonic() < job.lease_until and len(sarvam.calls) == 1


@pytest.mark.parametrize("at, calls", [("before_the_call", 0), ("during_the_call", 1)])
def test_a_worker_that_lost_its_job_neither_calls_nor_saves(at, calls):
    handler, job, repo, sarvam = voice_job(owned=at != "before_the_call")
    call = sarvam.transcribe

    async def transcribe(audio):
        repo.owned = False
        return await call(audio)
    sarvam.transcribe = transcribe
    with pytest.raises(LeaseLost):
        asyncio.run(handler.run(job))
    assert len(sarvam.calls) == calls and repo.transcripts == {}


@pytest.mark.parametrize("at", ["transcribe", "store_transcript"])
def test_a_shutdown_during_the_call_or_the_save_is_final(at):
    handler, job, repo, sarvam = voice_job()

    async def scenario():
        reached = asyncio.Event()

        async def hang(*_, **__):
            reached.set()
            await asyncio.Event().wait()
        setattr(sarvam if at == "transcribe" else repo, at, hang)
        task = asyncio.create_task(handler.run(job))
        await asyncio.wait_for(reached.wait(), 5)
        task.cancel()
        with pytest.raises(Permanent, match="interrupted"):
            await task
    asyncio.run(scenario())


def test_transcription_failures():
    url = f"{BASE}/{VOICE_KEY}"
    with pytest.raises(Permanent) as exc:
        transcribe(donation(voice_message_url=url), provider=None)
    assert exc.value.reason == "providers_disabled"
    with pytest.raises(Permanent) as exc:
        transcribe(donation(voice_message_url=url))  # object missing
    assert exc.value.reason == "voice_missing"
    big = InMemoryObjectStore(BASE)
    big.objects[VOICE_KEY] = StoredObject(b"x" * (5 * 1024 * 1024 + 1), "audio/webm", "", {})
    with pytest.raises(Permanent) as exc:
        transcribe(donation(voice_message_url=url), big)
    assert exc.value.reason == "voice_too_large"
    down = InMemoryObjectStore(BASE)
    down.fail_with = "r2_InternalError"
    with pytest.raises(Retryable):
        transcribe(donation(voice_message_url=url), down)
