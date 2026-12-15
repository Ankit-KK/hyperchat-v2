"""Q-69: no transcription is bought for a donation that was fully refunded or reversed; a transcript made before stays
readable and a partly refunded donation is still transcribed. Real SQL and API, fake provider and storage."""

import asyncio
import threading
import time

import pytest

from app.audio.handlers import VoiceTranscriptionHandler
from app.audio.repository import AudioRepository
from app.jobs.queue import Job, JobQueue
from app.jobs.runner import Worker
from app.storage.memory import StoredObject
from tests.integration import DOMAIN, ORIGIN, db, fixture_db, login, make_streamer, make_user, requires_db
from tests.jobs.test_jobs_db import FakeSarvam, factory, jobs, run, tx_client, url, work  # noqa: F401
from tests.obs.test_obs_reversed_db import paid, refund
from tests.payments.test_accounting_db import APPLY, _evidence, _ref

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


def test_a_refund_before_the_download_reads_no_file_and_calls_no_provider(tx_client, voice):  # noqa: F811
    path, did, pid, headers = voice
    tx_client.post(path, headers=headers)
    refund(did, pid, 10000)
    sarvam, reads = FakeSarvam(), []
    store = During(tx_client.store, lambda: reads.append(1))
    work(VoiceTranscriptionHandler(AudioRepository(factory()), store, sarvam), did)
    assert reads == sarvam.calls == stored(did) == [] and last_job(did) == ("succeeded", 1, None)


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


# ── a reversal while the job runs ───────────────────────────────────────────

class During:
    """A store, provider or repository whose call is preceded by `act` (another session's work at that moment)."""

    def __init__(self, inner, act):
        self.inner, self.act = inner, act

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def get_voice(self, key, **kw):
        await asyncio.to_thread(self.act)
        return await self.inner.get_voice(key, **kw)

    async def transcribe(self, audio):
        await asyncio.to_thread(self.act)
        return await self.inner.transcribe(audio)

    async def store_transcript(self, **kw):
        await asyncio.to_thread(self.act)
        return await self.inner.store_transcript(**kw)


def stored(did: str) -> list[str]:
    with db() as conn:
        return [r[0] for r in conn.execute("SELECT transcript FROM public.donation_transcripts WHERE donation_id = %s",
                                           (did,))]


def last_job(did: str) -> tuple:
    return [j for j in jobs(did) if j[3] == "voice_transcription"][-1][:3]


@pytest.mark.parametrize("paise, calls", [(10000, 0), (9999, 1)])
def test_a_refund_while_the_voice_file_is_fetched_calls_no_provider(tx_client, voice, paise, calls):  # noqa: F811
    path, did, pid, headers = voice
    tx_client.post(path, headers=headers)
    sarvam = FakeSarvam()
    store = During(tx_client.store, lambda: refund(did, pid, paise))
    work(VoiceTranscriptionHandler(AudioRepository(factory()), store, sarvam), did)
    assert len(sarvam.calls) == len(stored(did)) == calls and last_job(did) == ("succeeded", 1, None)


@pytest.mark.parametrize("paise, kept", [(10000, 0), (9999, 1)])
def test_a_refund_during_the_provider_call_stores_nothing(tx_client, voice, paise, kept):  # noqa: F811
    path, did, pid, headers = voice
    tx_client.post(path, headers=headers)
    sarvam = FakeSarvam()
    provider = During(sarvam, lambda: refund(did, pid, paise))
    work(VoiceTranscriptionHandler(AudioRepository(factory()), tx_client.store, provider), did)
    assert len(sarvam.calls) == 1 and len(stored(did)) == kept and last_job(did) == ("succeeded", 1, None)
    assert tx_client.post(path, headers=headers).status_code == (200 if kept else 409)  # never paid for again


def test_a_refund_directly_before_storing_stores_nothing(tx_client, voice):  # noqa: F811
    path, did, pid, headers = voice
    tx_client.post(path, headers=headers)
    sarvam = FakeSarvam()
    repo = During(AudioRepository(factory()), lambda: refund(did, pid, 10000))
    work(VoiceTranscriptionHandler(repo, tx_client.store, sarvam), did)
    assert len(sarvam.calls) == 1 and stored(did) == [] and last_job(did) == ("succeeded", 1, None)


def wait_for(condition) -> None:
    deadline = time.monotonic() + 15
    while not condition():
        assert time.monotonic() < deadline, "the other session never got there"
        time.sleep(0.02)


def blocked_by(pid: int) -> bool:
    with db() as conn:
        return conn.execute("SELECT EXISTS (SELECT 1 FROM pg_locks l WHERE NOT l.granted AND %s = "
                            "ANY(pg_blocking_pids(l.pid)))", (pid,)).fetchone()[0]


@pytest.mark.parametrize("commits", [True, False])
def test_storing_waits_for_an_open_refund_and_follows_its_result(tx_client, voice, commits):  # noqa: F811
    path, did, pid, headers = voice
    tx_client.post(path, headers=headers)
    ref = _ref("refund")
    _evidence(did, pid, "refund", ref, "processed", 10000)
    with db() as conn:
        conn.execute("BEGIN")

        def open_refund():  # applied, not committed: the job's checks before the paid call cannot see it
            conn.execute(APPLY, (did, 10000, None, [], [ref]))

        sarvam = FakeSarvam()
        handler = VoiceTranscriptionHandler(AudioRepository(factory()), tx_client.store, During(sarvam, open_refund))
        worker = threading.Thread(target=work, args=(handler, did))
        worker.start()
        try:
            wait_for(lambda: blocked_by(conn.info.backend_pid))
            assert stored(did) == []
        finally:
            conn.execute("COMMIT" if commits else "ROLLBACK")
            worker.join(15)
    assert not worker.is_alive() and len(sarvam.calls) == 1 and last_job(did) == ("succeeded", 1, None)
    assert len(stored(did)) == (0 if commits else 1)


def test_a_refund_that_starts_while_the_transcript_is_stored_waits_and_is_applied(tx_client, voice):  # noqa: F811
    path, did, pid, _ = voice

    async def store_then(act):
        async with factory()() as conn, conn.transaction(), conn.cursor() as cur:
            sid = (await (await cur.execute("SELECT streamer_id FROM public.donations WHERE id = %s", (did,))).fetchone())[0]
            assert await AudioRepository.insert_transcript(cur, donation_id=did, streamer_id=sid, transcript="first",
                                                           model="m")
            await asyncio.to_thread(act, conn.info.backend_pid)

    refunding = threading.Thread(target=refund, args=(did, pid, 10000))

    def start_and_see_it_wait(holder: int) -> None:
        refunding.start()
        wait_for(lambda: blocked_by(holder))

    run(store_then(start_and_see_it_wait))
    refunding.join(15)
    assert not refunding.is_alive() and stored(did) == ["first"]
    assert tx_client.get(path).json() == {"status": "completed", "transcript": "first"}
    with db() as conn:
        assert conn.execute("SELECT applied_reversed_paise FROM public.donation_reversals WHERE donation_id = %s",
                            (did,)).fetchone() == (10000,)


@pytest.mark.parametrize("refunded", [False, True])
def test_two_jobs_at_once_store_one_transcript_or_none(tx_client, voice, refunded):  # noqa: F811
    """Two runs that both pass every check and both reach the provider (a new request while a slow call is open)."""
    _, did, pid, _ = voice
    sarvam, arrived = FakeSarvam(), threading.Barrier(2)

    def together():
        if arrived.wait(15) == 0 and refunded:
            refund(did, pid, 10000)
        arrived.wait(15)

    async def one(worker: str):
        handler = VoiceTranscriptionHandler(AudioRepository(factory()), tx_client.store, During(sarvam, together))
        done = await handler.run(Job(did, "voice_transcription", did, {"donation_id": did}, 1, 3, worker, False))
        return done.result["outcome"]

    async def both():
        return await asyncio.gather(one("w1"), one("w2"))

    assert sorted(run(both())) == (["not_stored"] * 2 if refunded else ["not_stored", "transcribed"])
    assert len(sarvam.calls) == 2 and len(stored(did)) == (0 if refunded else 1)


def test_without_a_provider_nothing_runs_and_nothing_is_stored(tx_client, voice):  # noqa: F811
    path, did, _, headers = voice
    tx_client.post(path, headers=headers)
    work(VoiceTranscriptionHandler(AudioRepository(factory()), tx_client.store, None), did)
    assert last_job(did) == ("failed", 1, "providers_disabled") and stored(did) == []


# ── no second paid call on a retry ──────────────────────────────────────────

def expire_lease(did: str) -> None:
    with fixture_db() as conn:
        assert conn.execute("UPDATE public.jobs SET locked_until = now() - interval '1 second' WHERE dedupe_key = %s AND "
                            "kind = 'voice_transcription' AND status = 'running'", (did,)).rowcount == 1


def worker(handler, grace: float = 50) -> Worker:
    return Worker(JobQueue(factory()), {handler.kind: handler}, concurrency=1, poll_seconds=0.01, shutdown_grace=grace)


def test_a_slow_job_whose_lease_ran_out_is_not_paid_for_again(tx_client, voice):  # noqa: F811
    """The second worker takes the job over while the first is still in the paid call; the first one's answer is kept."""
    path, did, _, headers = voice
    tx_client.post(path, headers=headers)
    second_calls, first_calls = FakeSarvam(), FakeSarvam()

    def takeover():
        expire_lease(did)
        work(VoiceTranscriptionHandler(AudioRepository(factory()), tx_client.store, second_calls), did)
        assert last_job(did) == ("failed", 2, "earlier_attempt_interrupted") and stored(did) == []

    slow = VoiceTranscriptionHandler(AudioRepository(factory()), tx_client.store, During(first_calls, takeover))
    run(worker(slow).run_once())
    assert (len(first_calls.calls), len(second_calls.calls)) == (1, 0) and len(stored(did)) == 1
    assert last_job(did)[0] == "failed"  # the first worker no longer owns the job row
    assert tx_client.get(path).json()["status"] == "completed"


def test_the_claim_never_overestimates_its_lease(tx_client, voice):  # noqa: F811
    path, did, _, headers = voice
    tx_client.post(path, headers=headers)
    job = run(JobQueue(factory()).claim("w1", ["voice_transcription"]))
    with db() as conn:
        left = conn.execute("SELECT extract(epoch FROM locked_until - clock_timestamp())::float8 FROM public.jobs "
                            "WHERE id = %s", (job.id,)).fetchone()[0]
    assert job.dedupe_key == did and left - 5 < job.lease_until - time.monotonic() <= left + 0.05


def test_a_save_that_fails_is_repeated_and_never_paid_for_again(tx_client, voice):  # noqa: F811
    """The real save fails (no permission) twice, then works: one call, one transcript."""
    path, did, _, headers = voice
    tx_client.post(path, headers=headers)
    sarvam, good, tries = FakeSarvam(), AudioRepository(factory()), []

    class Failing(AudioRepository):
        async def store_transcript(self, **kw):
            tries.append(1)
            return await (AudioRepository(factory("hyperchat_readonly")) if len(tries) < 3 else good).store_transcript(**kw)

    handler = VoiceTranscriptionHandler(Failing(factory()), tx_client.store, sarvam)
    handler.save_delays = (0, 0, 0, 0)
    work(handler, did)
    assert (len(sarvam.calls), len(tries), len(stored(did))) == (1, 3, 1) and last_job(did) == ("succeeded", 1, None)


def test_a_save_that_never_works_ends_the_job_after_one_call(tx_client, voice):  # noqa: F811
    path, did, _, headers = voice
    tx_client.post(path, headers=headers)
    sarvam = FakeSarvam()

    class Failing(AudioRepository):
        async def store_transcript(self, **kw):
            return await AudioRepository(factory("hyperchat_readonly")).store_transcript(**kw)

    handler = VoiceTranscriptionHandler(Failing(factory()), tx_client.store, sarvam)
    handler.save_delays = (0,)
    run(worker(handler).run_once())
    assert last_job(did)[0] == "running"  # nothing written: the lease decides
    expire_lease(did)
    work(VoiceTranscriptionHandler(AudioRepository(factory()), tx_client.store, sarvam), did)
    assert len(sarvam.calls) == 1 and last_job(did) == ("failed", 2, "earlier_attempt_interrupted") and stored(did) == []


def test_a_worker_stopped_during_the_call_does_not_queue_the_job_again(tx_client, voice):  # noqa: F811
    path, did, _, headers = voice
    tx_client.post(path, headers=headers)
    calls, stops = [], []

    class Hanging:
        model = "m"

        async def transcribe(self, audio):
            calls.append(audio)
            stops[0].set()
            await asyncio.Event().wait()

    async def scenario():
        stops.append(asyncio.Event())
        handler = VoiceTranscriptionHandler(AudioRepository(factory()), tx_client.store, Hanging())
        await asyncio.wait_for(worker(handler, grace=0.1).run(stops[0]), 15)

    run(scenario())
    assert len(calls) == 1 and last_job(did) == ("failed", 1, "interrupted") and stored(did) == []
    assert tx_client.get(path).json()["status"] == "failed"
    assert tx_client.post(path, headers=headers).status_code == 202  # the creator may ask again
