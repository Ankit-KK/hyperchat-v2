"""REQ-P1 for the audio job: no provider is paid and no audio is written for a donation that was fully refunded or
reversed before its job ran; a partly refunded one is still spoken (REQ-P2). Real SQL, fake providers and storage."""

import pytest

from app.storage.memory import InMemoryObjectStore
from tests.integration import db, make_streamer, requires_db
from tests.jobs.test_jobs_db import audio_handler, run
from tests.audio.test_handlers import BASE, make_job
from tests.obs.test_obs_reversed_db import paid, refund

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]


def audio(did: str) -> str | None:
    with db() as conn:
        return conn.execute("SELECT tts_audio_url FROM public.donations WHERE id = %s", (did,)).fetchone()[0]


def generate(did: str):
    """One attempt of the donation's audio job: (its result, paid provider calls, stored objects)."""
    store = InMemoryObjectStore(BASE)
    handler, speech = audio_handler(store)
    done = run(handler.run(make_job(did)))
    return done, len(speech.calls), len(store.objects)


def test_a_fully_reversed_donation_gets_no_generated_audio():
    did, pid = paid(make_streamer("authtest-rev-audio"), tts_audio_url=None)
    refund(did, pid, 10000)
    done, calls, stored = generate(did)
    assert (calls, stored) == (0, 0)
    assert done.result == {"outcome": "skipped", "reason": "reversed"} and done.effects is None
    assert audio(did) is None


def test_a_partly_refunded_donation_is_still_spoken():
    did, pid = paid(make_streamer("authtest-rev-audio-part"), tts_audio_url=None)
    refund(did, pid, 9999)
    done, calls, stored = generate(did)
    assert (done.result["outcome"], calls, stored) == ("speech", 1, 1)
