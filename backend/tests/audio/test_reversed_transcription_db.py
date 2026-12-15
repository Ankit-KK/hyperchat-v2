"""Q-69: no transcription is bought for a donation that was fully refunded or reversed; a transcript made before stays
readable and a partly refunded donation is still transcribed. Real SQL and API, fake provider and storage."""

import pytest

from app.audio.handlers import VoiceTranscriptionHandler
from app.audio.repository import AudioRepository
from app.storage.memory import StoredObject
from tests.integration import DOMAIN, ORIGIN, login, make_streamer, make_user, requires_db
from tests.jobs.test_jobs_db import FakeSarvam, factory, jobs, tx_client, url, work  # noqa: F401
from tests.obs.test_obs_reversed_db import paid, refund

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]


@pytest.fixture
def voice(tx_client):  # noqa: F811
    """A paid INR 100 voice donation of a signed-in creator: (its transcription URL, donation, payment, headers)."""
    slug = "authtest-rev-tx"
    sid = make_streamer(slug, user_id=make_user("revtx" + DOMAIN))
    key = f"voice-messages/{slug}_1800000000000_{'a' * 32}.webm"
    tx_client.store.objects[key] = StoredObject(b"OPUS-BYTES", "audio/webm", "", {})
    did, pid = paid(sid, tts_audio_url=None, message=None, voice_message_url=f"https://media.example.test/{key}")
    token = login(tx_client, "revtx" + DOMAIN).json()["csrf_token"]
    return url(slug, did), did, pid, {**ORIGIN, "x-csrf-token": token}


def transcribe(client, did: str) -> int:
    """Run the donation's queued job; returns the paid provider calls."""
    sarvam = FakeSarvam()
    work(VoiceTranscriptionHandler(AudioRepository(factory()), client.store, sarvam), did)
    return len(sarvam.calls)


def test_a_fully_reversed_donation_is_refused_and_queues_nothing(tx_client, voice):  # noqa: F811
    path, did, pid, headers = voice
    refund(did, pid, 10000)
    r = tx_client.post(path, headers=headers)
    assert r.status_code == 409 and "fully refunded or reversed" in r.json()["error"]
    assert [j for j in jobs(did) if j[3] == "voice_transcription"] == []
    assert tx_client.get(path).json() == {"status": "none", "transcript": None}


def test_a_reversal_between_the_request_and_the_job_calls_no_provider(tx_client, voice):  # noqa: F811
    path, did, pid, headers = voice
    assert tx_client.post(path, headers=headers).status_code == 202
    refund(did, pid, 10000)
    assert transcribe(tx_client, did) == 0
    assert tx_client.get(path).json()["transcript"] is None
    assert tx_client.post(path, headers=headers).status_code == 409


def test_a_transcript_made_before_the_reversal_stays_readable(tx_client, voice):  # noqa: F811
    path, did, pid, headers = voice
    tx_client.post(path, headers=headers)
    assert transcribe(tx_client, did) == 1
    refund(did, pid, 10000)
    for r in (tx_client.get(path), tx_client.post(path, headers=headers)):
        assert (r.status_code, r.json()["status"], r.json()["transcript"]) == (200, "completed", "namaste, great stream")


def test_a_partly_refunded_donation_is_still_transcribed(tx_client, voice):  # noqa: F811
    path, did, pid, headers = voice
    refund(did, pid, 9999)
    assert tx_client.post(path, headers=headers).status_code == 202 and transcribe(tx_client, did) == 1
