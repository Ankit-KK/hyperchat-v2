"""Migration 0116: at most 3 requests and 3 provider calls per donation, for good, whoever asks and whatever fails.
Real SQL and API, fake provider and storage."""

import asyncio
from dataclasses import replace

import psycopg
import pytest

from app.audio.handlers import VoiceTranscriptionHandler
from app.audio.repository import AudioRepository
from app.jobs.queue import JobQueue
from app.jobs.retry import Retryable
from tests.audio.test_reversed_transcription_db import (  # noqa: F401
    SAVE,
    claimed,
    expire_lease,
    last_job,
    refund,
    stored,
    voice,
    worker,
)
from tests.integration import db, fixture_db, requires_db
from tests.jobs.test_jobs_db import FakeSarvam, factory, jobs, key, run, tx_client, work  # noqa: F401

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
RUNTIME = pytest.mark.parametrize("role", ["hyperchat_app", "hyperchat_worker"])
RESERVE = "SELECT public.transcription_reserve(%s::uuid, %s)"


def calls(did: str) -> list[str | None]:
    """The outcome of every recorded provider call."""
    with fixture_db() as conn:
        return [r[0] for r in conn.execute("SELECT outcome FROM public.transcription_calls WHERE donation_id = %s "
                                           "ORDER BY call_no", (did,))]


def requests(did: str) -> int:
    with fixture_db() as conn:
        return conn.execute("SELECT count(*) FROM public.transcription_requests WHERE donation_id = %s",
                            (did,)).fetchone()[0]


def ask(did: str, times: int = 1) -> list[str]:
    async def all_():
        return await asyncio.gather(*(AudioRepository(factory()).request_transcription(did) for _ in range(times)))
    return sorted(run(all_()))


class Answers(FakeSarvam):
    """A provider that gives `result`, or raises it."""

    def __init__(self, result):
        super().__init__()
        self.result = result

    async def transcribe(self, audio):
        self.calls.append(audio)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def attempt(client, did: str, result) -> int:
    """Runs the donation's job until it ends, every wait over; returns the provider calls."""
    sarvam = Answers(result)
    w = worker(VoiceTranscriptionHandler(AudioRepository(factory()), client.store, sarvam))
    for _ in range(5):
        with fixture_db() as conn:
            conn.execute("UPDATE public.jobs SET available_at = now() WHERE dedupe_key = %s AND status = 'queued'",
                         (did,))
        run(w.run_once())
        if last_job(did)[0] in ("succeeded", "failed"):
            return len(sarvam.calls)
    raise AssertionError(last_job(did))


def restart() -> None:
    with fixture_db() as conn:
        conn.execute("SELECT public.transcription_restart()")


def stop() -> None:
    """The newest record names another database, as after a restore."""
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.transcription_restarts (database_identity, blocked_through) "
                     "VALUES ('another database', '2000-01-01')")


# ── the limits ──────────────────────────────────────────────────────────────

def test_parallel_requests_never_pass_three_and_then_get_a_clear_refusal(tx_client, voice):  # noqa: F811
    path, did, _, headers = voice
    for _ in range(3):
        assert ask(did, 8) == ["accepted"] + ["active"] * 7
        assert attempt(tx_client, did, Retryable("provider_timeout")) == 1
    assert ask(did, 8) == ["exhausted"] * 8 and requests(did) == 3 and calls(did) == ["failed"] * 3
    r = tx_client.post(path, headers=headers)
    assert (r.status_code, r.json()["error"]) == (409, "This voice message was already tried the maximum number of "
                                                       "times and cannot be transcribed again.")


def test_rate_limited_calls_use_the_same_three_not_three_per_request(tx_client, voice):  # noqa: F811
    _, did, *_ = voice
    ask(did)
    assert attempt(tx_client, did, Retryable("provider_timeout")) == 1
    ask(did)
    assert attempt(tx_client, did, Retryable("provider_rate_limited", 1)) == 2  # the donation's third call is the last
    assert calls(did) == ["failed", "rate_limited", "rate_limited"]
    assert last_job(did)[0::2] == ("failed", "provider_rate_limited")
    assert ask(did) == ["exhausted"] and requests(did) == 2


def test_parallel_reservations_of_one_claim_get_one_call(tx_client, voice):  # noqa: F811
    _, did, *_ = voice
    ask(did)
    job = run(JobQueue(factory()).claim("w1", ["transcription"]))

    async def all_():
        return await asyncio.gather(*(AudioRepository(factory()).reserve_call(job) for _ in range(8)))
    assert sorted(r["result"] for r in run(all_())) == ["reserved"] + ["unclear"] * 7 and calls(did) == [None]


@RUNTIME
def test_a_direct_caller_that_keeps_reporting_rate_limits_gets_three_calls(tx_client, voice, role):  # noqa: F811
    """Past the worker's own limit: the database refuses the fourth call, and the table could not hold it."""
    _, did, *_ = voice
    ask(did)
    job = run(JobQueue(factory()).claim("w1", ["transcription"]))
    repo = AudioRepository(factory(role))
    for n in (1, 2, 3):
        assert run(repo.reserve_call(job)) == {"result": "reserved", "call": n}
        assert run(repo.call_outcome(job, n, "rate_limited"))
    assert run(repo.reserve_call(job)) == {"result": "exhausted"} and len(calls(did)) == 3
    with fixture_db() as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO public.transcription_calls (donation_id, call_no, job_id, claim_no) "
                     "VALUES (%s, 4, %s, %s)", (did, job.id, job.claim_no))


def test_requests_that_never_reach_the_provider_are_used_up_too(tx_client, voice):  # noqa: F811
    _, did, *_ = voice
    tx_client.store.objects.clear()  # voice_missing: the job ends before its call
    for _ in range(3):
        assert ask(did) == ["accepted"] and attempt(tx_client, did, "never") == 0
    assert ask(did) == ["exhausted"] and calls(did) == []


def test_clean_up_of_old_jobs_and_rate_limits_gives_nothing_back(tx_client, voice):  # noqa: F811
    _, did, *_ = voice
    for _ in range(3):
        ask(did)
        attempt(tx_client, did, Retryable("provider_timeout"))
    with fixture_db() as conn:
        conn.execute("UPDATE public.jobs SET completed_at = now() - interval '400 days' WHERE dedupe_key = %s", (did,))
        conn.execute("DELETE FROM public.rate_limits")
    with db() as conn:
        conn.execute("SELECT public.jobs_purge(false)")
    assert [j for j in jobs(did) if j[3] == "transcription"] == []  # the purge has no list of kinds
    assert ask(did) == ["exhausted"] and len(calls(did)) == 3 and requests(did) == 3


# ── crashes ─────────────────────────────────────────────────────────────────

def test_a_connection_lost_during_the_reservations_commit_makes_no_call_and_gives_none_back(tx_client, voice):  # noqa: F811
    _, did, *_ = voice
    ask(did)

    class Lost(AudioRepository):
        async def reserve_call(self, job):
            await super().reserve_call(job)  # committed, but the answer never arrives
            raise psycopg.OperationalError("server closed the connection unexpectedly")
    sarvam = FakeSarvam()
    run(worker(VoiceTranscriptionHandler(Lost(factory()), tx_client.store, sarvam)).run_once())
    assert sarvam.calls == [] and calls(did) == [None] and last_job(did)[0] == "running"
    expire_lease(did)
    work(VoiceTranscriptionHandler(AudioRepository(factory()), tx_client.store, sarvam), did)
    assert sarvam.calls == [] and last_job(did) == ("failed", 2, "earlier_attempt_interrupted")
    assert ask(did) == ["accepted"]  # a deliberate new request may use the second call


def test_an_outcome_is_set_once_and_only_by_the_claim_that_made_the_call(tx_client, voice):  # noqa: F811
    _, did, *_ = voice
    ask(did)
    job, repo = claimed(did), AudioRepository(factory())
    assert run(repo.call_outcome(replace(job, claim_no=job.claim_no + 1), 1, "failed")) is False
    assert run(repo.call_outcome(job, 1, "timeout")) is True and run(repo.call_outcome(job, 1, "failed")) is False
    with pytest.raises(psycopg.errors.InvalidParameterValue):
        run(repo.call_outcome(job, 1, "stored"))  # only the save says so
    assert calls(did) == ["timeout"]


def test_a_refund_between_the_reservation_and_the_call_is_not_stored(tx_client, voice):  # noqa: F811
    _, did, pid, _ = voice
    ask(did)

    class RefundAfter(AudioRepository):
        async def reserve_call(self, job):
            result = await super().reserve_call(job)
            await asyncio.to_thread(refund, did, pid, 10000)
            return result
    sarvam = FakeSarvam()
    run(worker(VoiceTranscriptionHandler(RefundAfter(factory()), tx_client.store, sarvam)).run_once())
    assert len(sarvam.calls) == 1 and stored(did) == [] and calls(did) == ["not_stored"]


# ── too old, stopped, used up ───────────────────────────────────────────────

def test_stopped_and_too_old_are_told_apart_and_use_nothing(tx_client, voice):  # noqa: F811
    path, did, _, headers = voice
    stop()
    r = tx_client.post(path, headers=headers)
    assert (r.status_code, r.json()["error"]) == (503, "Transcription is not available right now.")
    restart()
    r = tx_client.post(path, headers=headers)
    assert (r.status_code, r.json()["error"]) == (409, "This voice message is too old to be transcribed. You can still "
                                                       "play it.")
    assert requests(did) == 0 and [j for j in jobs(did) if j[3] == "transcription"] == []


@pytest.mark.parametrize("change, refusal, reason", [(restart, "too_old", "message_too_old"),
                                                     (stop, "stopped", "transcription_stopped")])
def test_a_job_queued_before_a_stop_or_restart_makes_no_call(tx_client, voice, change, refusal, reason):  # noqa: F811
    _, did, *_ = voice
    ask(did)
    change()
    assert attempt(tx_client, did, "never") == 0 and calls(did) == [] and last_job(did)[0::2] == ("failed", reason)
    assert ask(did) == [refusal]


@pytest.mark.parametrize("change", [stop, restart])
def test_a_stored_transcript_stays_readable_and_the_donation_unchanged(tx_client, voice, change):  # noqa: F811
    path, did, _, headers = voice
    ask(did)
    attempt(tx_client, did, "kept")

    def donation():
        with db() as conn:
            return conn.execute("SELECT to_jsonb(d) FROM public.donations d WHERE id = %s", (did,)).fetchone()
    before = donation()
    change()
    for r in (tx_client.get(path), tx_client.post(path, headers=headers)):
        assert r.status_code == 200 and r.json() == {"status": "completed", "transcript": "kept"}
    assert donation() == before


def test_the_line_never_moves_back(tx_client, voice):  # noqa: F811
    with fixture_db() as conn:
        first = conn.execute("SELECT public.transcription_restart()").fetchone()[0]
        assert conn.execute("SELECT public.transcription_restart()").fetchone()[0] > first
        state = conn.execute("SELECT public.transcription_state()").fetchone()[0]
    assert state["stopped"] is False and state["donations_after"] == 0


# ── no way around it for the runtime roles ──────────────────────────────────

@RUNTIME
def test_a_runtime_role_cannot_write_records_transcripts_or_the_line(tx_client, voice, role):  # noqa: F811
    _, did, *_ = voice
    ask(did)
    job = claimed(did)
    with db(role) as conn:
        for sql in ("SELECT public.transcription_restart()",
                    "SELECT public.transcription_database()",
                    "INSERT INTO public.transcription_restarts (database_identity, blocked_through) "
                    "VALUES ('x', '2000-01-01')",
                    "UPDATE public.transcription_restarts SET blocked_through = '2000-01-01'",
                    "DELETE FROM public.transcription_restarts", "TRUNCATE public.transcription_restarts",
                    "INSERT INTO public.transcription_requests (donation_id, request_no, job_id) VALUES "
                    "(gen_random_uuid(), 1, gen_random_uuid())",
                    "DELETE FROM public.transcription_requests", "DELETE FROM public.transcription_calls",
                    "UPDATE public.transcription_calls SET outcome = 'rate_limited'",
                    "UPDATE public.jobs SET claim_no = 0",
                    "INSERT INTO public.jobs (kind, dedupe_key, max_attempts) VALUES ('transcription', 'x', 3)",
                    f"INSERT INTO public.donation_transcripts (donation_id, streamer_id, transcript, provider, model) "
                    f"SELECT id, streamer_id, 'x', 'sarvam', 'm' FROM public.donations WHERE id = '{did}'",
                    "DELETE FROM public.donation_transcripts"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)
        # another call for the claimed job, a stale claim, and a save without its call
        assert conn.execute(RESERVE, (job.id, job.claim_no)).fetchone()[0] == {"result": "unclear"}
        assert conn.execute(RESERVE, (job.id, job.claim_no - 1)).fetchone()[0] == {"result": "lost"}
        assert conn.execute(SAVE, (job.id, job.claim_no, 2, "x", "m")).fetchone()[0] == "lost"
    assert stored(did) == []


@RUNTIME
def test_the_line_cannot_be_passed_by_a_direct_call_or_a_changed_date(tx_client, voice, role):  # noqa: F811
    _, did, *_ = voice
    ask(did)
    job = run(JobQueue(factory()).claim("w1", ["transcription"]))
    restart()
    created = "SELECT created_at FROM public.donations WHERE id = %s"
    with db(role) as conn:
        before = conn.execute(created, (did,)).fetchone()
        try:
            conn.execute("UPDATE public.donations SET created_at = now() + interval '1 day' WHERE id = %s", (did,))
        except psycopg.Error:
            pass  # refused, or ignored: what counts is the date
        assert conn.execute(created, (did,)).fetchone() == before
        assert conn.execute("SELECT public.transcription_request(%s)", (did,)).fetchone()[0] == "active"
        assert conn.execute(RESERVE, (job.id, job.claim_no)).fetchone()[0] == {"result": "too_old"}
        conn.execute("UPDATE public.jobs SET status = 'failed', completed_at = now(), locked_by = NULL, "
                     "locked_until = NULL WHERE id = %s", (job.id,))
        assert conn.execute("SELECT public.transcription_request(%s)", (did,)).fetchone()[0] == "too_old"
    assert calls(did) == []


def test_the_records_are_append_only_for_the_owner_too(tx_client, voice):  # noqa: F811
    _, did, *_ = voice
    ask(did)
    claimed(did)
    statements = [f"{verb} public.{table}" for table in ("transcription_requests", "transcription_calls",
                                                         "transcription_restarts") for verb in ("DELETE FROM", "TRUNCATE")]
    statements.remove("TRUNCATE public.transcription_requests")  # refused earlier, for the calls' foreign key
    with fixture_db() as conn:
        for sql in (*statements, "TRUNCATE public.transcription_requests CASCADE",
                    "UPDATE public.transcription_calls SET reserved_at = now()",
                    "UPDATE public.transcription_calls SET claim_no = 9, outcome = 'failed', outcome_at = now()",
                    "UPDATE public.transcription_requests SET accepted_at = now()",
                    "UPDATE public.transcription_restarts SET blocked_through = '2000-01-01'"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)


# ── old and new workers on the same database ────────────────────────────────

# the claim of the release before 0116 (app.jobs.queue.JobQueue.claim), which knows no claim_no
OLD_CLAIM = """
    WITH picked AS (
        SELECT id FROM public.jobs WHERE kind = ANY(%(kinds)s) AND ((status = 'queued' AND available_at <= now())
            OR (status = 'running' AND locked_until <= now()))
        ORDER BY available_at, created_at LIMIT 1 FOR UPDATE SKIP LOCKED)
    UPDATE public.jobs j SET status = 'running', attempts = j.attempts + 1, locked_by = 'old', started_at = now(),
        locked_until = now() + interval '180 seconds' FROM picked WHERE j.id = picked.id
    RETURNING j.id::text, j.claim_no"""


def test_an_old_worker_gets_no_transcription_and_its_claims_are_counted_too(tx_client, voice):  # noqa: F811
    _, did, *_ = voice
    ask(did)
    k, q = key(), JobQueue(factory())
    assert run(q.enqueue("donation_audio", k, {"donation_id": k}))
    with db() as conn:
        assert conn.execute(OLD_CLAIM, {"kinds": ["voice_transcription"]}).fetchone() is None
        mine = run(q.claim("new", ["donation_audio"]))
        assert mine.dedupe_key == k
        with fixture_db() as owner:
            owner.execute("UPDATE public.jobs SET locked_until = now() - interval '1 second' WHERE id = %s", (mine.id,))
        assert conn.execute(OLD_CLAIM, {"kinds": ["donation_audio"]}).fetchone() == (mine.id, mine.claim_no + 1)
    assert run(q.finish(mine, "succeeded", result={}, last_error=None)) is False  # the old worker has it now
    assert last_job(did)[0] == "queued"
