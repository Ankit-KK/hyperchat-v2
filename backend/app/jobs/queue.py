"""SQL for the job queue (public.jobs; runs as hyperchat_app).

Claiming is `FOR UPDATE SKIP LOCKED`: concurrent workers never pick the same row. A claimed job holds a
lease (locked_by, locked_until). A job whose lease expired (worker crash, kill -9, lost connection) is
claimed again by any worker, which counts as an attempt. Every later write (finish, retry, release) is
fenced on `locked_by = <this worker>` AND its attempt number AND status = 'running' (the slots of one worker
share its id, so the id alone would let a slow slot write to a job another slot took over): a worker that
lost its lease can never complete, retry or release a job another worker now owns.
"""

import math
import re
import time
from dataclasses import dataclass

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.jobs.retry import Effects

KINDS = {"donation_audio": 4, "voice_transcription": 3, "moderator_notify": 5}  # kind -> max attempts
LEASE_SECONDS = 180
PAYLOAD_KEYS = frozenset({"donation_id"})  # every job kind identifies its subject by database ids only
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")


@dataclass(frozen=True)
class Job:
    id: str
    kind: str
    dedupe_key: str
    payload: dict
    attempts: int  # including the current one
    max_attempts: int
    locked_by: str
    reclaimed: bool  # its previous lease expired while running
    lease_until: float = math.inf  # time.monotonic() at which this lease has surely not ended yet (claim sets it)


# this exact claim of the job is still running and inside its lease (parameters: owned(job))
OWNS_JOB = ("j.id = %s AND j.status = 'running' AND j.locked_by = %s AND j.attempts = %s "
            "AND j.locked_until > clock_timestamp()")


def owned(job: Job) -> tuple:
    return job.id, job.locked_by, job.attempts


class JobLimit(Exception):
    """The subject already had its maximum number of jobs of this kind."""


class LeaseLost(Exception):
    """This worker no longer owns the job (its lease expired and another worker claimed it)."""


def _check_payload(payload: dict) -> dict:
    """Ids only: never donor text, tokens or secrets in a job row."""
    if not isinstance(payload, dict) or not payload or len(payload) > len(PAYLOAD_KEYS):
        raise ValueError("job payload must be a small dict of ids")
    for key, value in payload.items():
        if key not in PAYLOAD_KEYS or not isinstance(value, str) or not _UUID.match(value):
            raise ValueError("job payload values must be known id fields holding UUIDs")
    return payload


async def enqueue(cur, kind: str, dedupe_key: str, payload: dict, *, delay_seconds: float = 0) -> str | None:
    """Insert a job using the CALLER's cursor (so it commits or rolls back with the caller's transaction).
    Returns the new job id, or None when an active (queued/running) job with this dedupe key exists or the
    donation is not eligible for this kind (migration 0054's job_enqueue: paid; donation_audio approved with no
    generated audio yet; voice_transcription a voice message not yet transcribed; moderator_notify never before)."""
    if kind not in KINDS:
        raise ValueError(f"unknown job kind {kind!r}")
    await cur.execute("SELECT public.job_enqueue(%s, %s, %s, %s)::text AS id",
                      (kind, dedupe_key, Jsonb(_check_payload(payload)), float(delay_seconds)))
    row = await cur.fetchone()
    return row["id"] if isinstance(row, dict) else row[0]


class JobQueue:
    def __init__(self, connection_factory, lease_seconds: int = LEASE_SECONDS) -> None:
        self._conn, self.lease_seconds = connection_factory, lease_seconds

    async def enqueue(self, kind: str, dedupe_key: str, payload: dict) -> str | None:
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            return await enqueue(cur, kind, dedupe_key, payload)

    async def enqueue_limited(self, kind: str, dedupe_key: str, payload: dict, *, max_jobs: int) -> str | None:
        """enqueue, but JobLimit once the subject has `max_jobs` jobs of this kind, finished ones included (jobs_purge
        deletes those 30 days after they finished). Counted and inserted under one lock, so parallel requests cannot
        pass the limit together."""
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                              (f"hyperchat:job-limit:{kind}:{dedupe_key}",))
            await cur.execute("SELECT count(*), count(*) FILTER (WHERE status IN ('queued', 'running')) "
                              "FROM public.jobs WHERE kind = %s AND dedupe_key = %s", (kind, dedupe_key))
            total, active = await cur.fetchone()
            if active:
                return None
            if total >= max_jobs:
                raise JobLimit()
            return await enqueue(cur, kind, dedupe_key, payload)

    async def claim(self, worker_id: str, kinds: list[str]) -> Job | None:
        asked = time.monotonic()  # before the database starts the lease, so lease_until is never too late
        async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("""
                WITH picked AS (
                    SELECT id, status AS previous FROM public.jobs
                    WHERE kind = ANY(%(kinds)s)
                      AND ((status = 'queued' AND available_at <= now())
                           OR (status = 'running' AND locked_until < now()))
                    ORDER BY available_at, created_at
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                )
                UPDATE public.jobs j SET status = 'running', attempts = j.attempts + 1, locked_by = %(worker)s,
                    locked_until = now() + make_interval(secs => %(lease)s), started_at = now(),
                    last_error = CASE WHEN picked.previous = 'running' THEN 'lease_expired' ELSE j.last_error END
                FROM picked WHERE j.id = picked.id
                RETURNING j.id::text AS id, j.kind, j.dedupe_key, j.payload, j.attempts, j.max_attempts,
                          j.locked_by, picked.previous = 'running' AS reclaimed
            """, {"kinds": list(kinds), "worker": worker_id, "lease": self.lease_seconds})
            row = await cur.fetchone()
        return Job(**row, lease_until=asked + self.lease_seconds) if row else None

    async def finish(self, job: Job, status: str, *, result: dict | None, last_error: str | None,
                     effects: Effects | None = None) -> bool:
        """Mark the job succeeded/failed and run `effects` in the SAME transaction. False (and nothing
        written) when this worker lost the lease."""
        assert status in ("succeeded", "failed")
        try:
            async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("""
                    UPDATE public.jobs SET status = %s, completed_at = now(), locked_by = NULL, locked_until = NULL,
                        result = %s, last_error = COALESCE(%s, last_error)  -- a success keeps the earlier error
                    WHERE id = %s AND status = 'running' AND locked_by = %s AND attempts = %s
                """, (status, Jsonb(result) if result is not None else None, last_error, job.id, job.locked_by, job.attempts))
                if cur.rowcount != 1:
                    raise LeaseLost()
                if effects is not None:
                    await effects(cur)
        except LeaseLost:
            return False
        return True

    async def retry(self, job: Job, delay_seconds: float, reason: str) -> bool:
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("""
                UPDATE public.jobs SET status = 'queued', available_at = now() + make_interval(secs => %s),
                    locked_by = NULL, locked_until = NULL, last_error = %s
                WHERE id = %s AND status = 'running' AND locked_by = %s AND attempts = %s
            """, (delay_seconds, reason, job.id, job.locked_by, job.attempts))
            return cur.rowcount == 1

    async def defer(self, job: Job, delay_seconds: float, reason: str) -> bool:
        """Back to 'queued' after the delay without counting this attempt (retry.Waiting)."""
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("""
                UPDATE public.jobs SET status = 'queued', available_at = now() + make_interval(secs => %s),
                    locked_by = NULL, locked_until = NULL, last_error = %s, attempts = GREATEST(attempts - 1, 0)
                WHERE id = %s AND status = 'running' AND locked_by = %s AND attempts = %s
            """, (delay_seconds, reason, job.id, job.locked_by, job.attempts))
            return cur.rowcount == 1

    async def release(self, job: Job) -> bool:
        """Graceful shutdown: hand an unfinished job back without counting the interrupted attempt."""
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("""
                UPDATE public.jobs SET status = 'queued', available_at = now(), locked_by = NULL,
                    locked_until = NULL, attempts = GREATEST(attempts - 1, 0)
                WHERE id = %s AND status = 'running' AND locked_by = %s AND attempts = %s
            """, (job.id, job.locked_by, job.attempts))
            return cur.rowcount == 1

    async def list(self, *, status: str, kind: str | None, limit: int, offset: int) -> list[dict]:
        """Jobs in one status, most recently finished first (jobs_finished_idx for succeeded / failed). Never the
        payload or result bodies."""
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("""
                SELECT id::text AS id, kind, status, attempts, max_attempts, last_error, dedupe_key, created_at,
                       started_at, completed_at
                FROM public.jobs WHERE status = %(status)s AND (%(kind)s::text IS NULL OR kind = %(kind)s)
                ORDER BY completed_at DESC, created_at DESC, id DESC LIMIT %(limit)s OFFSET %(offset)s
            """, {"status": status, "kind": kind, "limit": limit, "offset": offset})
            return await cur.fetchall()

    async def latest(self, kind: str, dedupe_key: str) -> dict | None:
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT id::text AS id, status, attempts, last_error, result FROM public.jobs "
                              "WHERE kind = %s AND dedupe_key = %s ORDER BY created_at DESC LIMIT 1", (kind, dedupe_key))
            return await cur.fetchone()
