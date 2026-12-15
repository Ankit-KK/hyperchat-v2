"""Voice transcription: a durable limit on requests and provider calls per donation (owner decision 2026-12-15, option
B, and Q-88; design OBS-393-DESIGN-0116).

Revision ID: 0116
Revises: 0099  (temporary: 0115 is the real parent, set when this PR's turn comes)

Per donation at most 3 accepted requests and 3 provider calls in total, for good. The records are separate from the
jobs, so no clean-up resets them, and each call is recorded and committed before the provider is contacted: nothing
gives it back. This bounds our calls; it is no exactly-once billing.

* jobs.claim_no: jobs_state_guard adds 1 on every claim, under the row lock, for old and new workers alike. No clock,
  no random number, never lowered, no runtime UPDATE right: no two claims of a job share it.
* transcription_requests, transcription_calls: one row per accepted request and per provider call, numbered 1 to 3 per
  donation. Append-only for every role, the owner too; only a call's outcome is set, once. Ids, numbers, times and codes
  only. No foreign key to donations, so no deletion elsewhere removes a record.
* transcription_restarts: which database the records belong to, and the line before which every donation is too old.
  Transcription is STOPPED while the newest row names another database (transcription_database) or there is none, as
  after this migration. A stop ends only through transcription_restart() (owner only), which blocks every donation that
  exists at that moment: after a restore the records made since the backup are missing, and a set from before 0116 has
  none at all. A disk snapshot or a copy of the data files keeps the identity and is NOT detected:
  docs/backup-recovery.md makes the restart a step of every restore.
* transcription_request, _reserve, _outcome and _save (hyperchat_app, as which the worker connects, and
  hyperchat_worker): SECURITY DEFINER, the only writers. The runtime roles lose their write rights on donation_transcripts; reading a
  transcript depends on none of this.
* The job kind is now 'transcription'. An old worker claims only 'voice_transcription', and job_enqueue creates that kind
  no more, so an old release on this database gets no transcription work. Active jobs of the old kind end as failed.

Lock order: the restart lock, the donation's request lock, the job, the donation.

Downgrade refuses (changing nothing) while a request or call is recorded.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0116"
down_revision = "0099"
branch_labels = None
depends_on = None


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem[:13]}_for_0116", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _replaced(sql: str, *pairs) -> str:
    """0054's function with the given texts replaced, each of which it holds exactly once."""
    for old, new in (("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION"), *pairs):
        assert sql.count(old) == 1, old
        sql = sql.replace(old, new)
    return sql


HERE = pathlib.Path(__file__).resolve()
ROLES = _load(HERE.parents[1] / "runtime_roles.py")
P5 = _load(HERE.with_name("0054_launch_hardening.py"))
SEC = "SECURITY DEFINER SET search_path = pg_catalog, pg_temp"
KIND = "transcription"
MAX_REQUESTS = MAX_CALLS = 3
MAX_ATTEMPTS = 3  # app.jobs.queue.KINDS
OLD_KINDS = "('donation_audio', 'voice_transcription', 'moderator_notify')"  # 0014
NEW_KINDS = f"('donation_audio', 'voice_transcription', 'moderator_notify', '{KIND}')"
RECORDS = ("transcription_requests", "transcription_calls", "transcription_restarts")
DATABASE = "public.transcription_database()"
BLOCK = "public.transcription_block(timestamp with time zone)"
REQUEST = "public.transcription_request(uuid)"
RESERVE = "public.transcription_reserve(uuid, bigint)"
OUTCOME = "public.transcription_outcome(uuid, bigint, integer, text)"
SAVE = "public.transcription_save(uuid, bigint, integer, text, text)"
RESTART = "public.transcription_restart()"
STATE = "public.transcription_state()"
CALLS_GUARD = "public.transcription_calls_guard()"
FUNCTIONS = (STATE, RESTART, SAVE, OUTCOME, RESERVE, REQUEST, BLOCK, DATABASE, CALLS_GUARD)

GUARD_SQL = _replaced(P5.JOBS_GUARD_SQL, ("BEGIN\n", """BEGIN
    -- 0116: the identity of a claim. Also for the owner, and before every other rule: nothing else ever changes it
    NEW.claim_no := OLD.claim_no + CASE WHEN n = 'running' AND (o <> 'running' OR NEW.attempts <> OLD.attempts)
                                        THEN 1 ELSE 0 END;
"""))
ENQUEUE_SQL = _replaced(P5.ENQUEUE_SQL, ("""        IF d.voice_message_url IS NULL
           OR EXISTS (SELECT 1 FROM public.donation_transcripts t WHERE t.donation_id = d.id) THEN
            RETURN NULL;
        END IF;
""", "        RETURN NULL;  -- 0116: transcription_request counts the requests; an old release gets no job\n"))

TABLES_SQL = f"""
    CREATE TABLE public.transcription_requests (
        donation_id uuid NOT NULL,
        request_no smallint NOT NULL CHECK (request_no BETWEEN 1 AND {MAX_REQUESTS}),
        job_id uuid NOT NULL UNIQUE,
        accepted_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (donation_id, request_no)
    );
    CREATE TABLE public.transcription_calls (
        donation_id uuid NOT NULL,
        call_no smallint NOT NULL CHECK (call_no BETWEEN 1 AND {MAX_CALLS}),
        job_id uuid NOT NULL REFERENCES public.transcription_requests(job_id),
        claim_no bigint NOT NULL,
        reserved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        outcome text CHECK (outcome IN ('rate_limited', 'timeout', 'failed', 'not_called', 'stored', 'not_stored')),
        outcome_at timestamptz,  -- no outcome: unclear, the worker was lost or could not say
        PRIMARY KEY (donation_id, call_no),
        CHECK ((outcome IS NULL) = (outcome_at IS NULL))
    );
    CREATE INDEX transcription_calls_job_idx ON public.transcription_calls (job_id);
    CREATE TABLE public.transcription_restarts (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        database_identity text NOT NULL,
        blocked_through timestamptz NOT NULL,  -- a donation created then or before is never requested or called again
        restarted_at timestamptz NOT NULL DEFAULT clock_timestamp()
    )
"""

CALLS_GUARD_SQL = f"""
    CREATE FUNCTION {CALLS_GUARD} RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF TG_OP = 'UPDATE' AND OLD.outcome IS NULL AND NEW.outcome IS NOT NULL
           AND (to_jsonb(NEW) - 'outcome' - 'outcome_at') = (to_jsonb(OLD) - 'outcome' - 'outcome_at') THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'transcription calls are append-only: only a missing outcome is set, once'
            USING ERRCODE = 'insufficient_privilege';
    END $$
"""

# Another server: system_identifier. A new database: its oid. Restored with --clean: the table's oid. Point-in-time
# recovery or a promotion: the WAL timeline, from the insert position (pg_control_checkpoint shows the old one until the
# next checkpoint). NULL when any part cannot be read.
DATABASE_SQL = f"""
    CREATE FUNCTION {DATABASE} RETURNS text LANGUAGE plpgsql STABLE {SEC} AS $$
    BEGIN
        RETURN (SELECT c.system_identifier::text FROM pg_control_system() c)
            || ':' || (SELECT d.oid::text FROM pg_database d WHERE d.datname = current_database())
            || ':' || to_regclass('public.transcription_restarts')::oid::text
            || ':' || left(pg_walfile_name(pg_current_wal_lsn()), 8);
    EXCEPTION WHEN OTHERS THEN
        RETURN NULL;
    END $$
"""

BLOCK_SQL = """
    CREATE FUNCTION public.transcription_block(p_created timestamptz) RETURNS text LANGUAGE plpgsql STABLE
    SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE v_identity text := public.transcription_database(); r record;
    BEGIN
        SELECT s.database_identity, s.blocked_through INTO r FROM public.transcription_restarts s
        ORDER BY s.id DESC LIMIT 1;
        IF FOUND AND COALESCE(p_created <= r.blocked_through, true) THEN
            RETURN 'too_old';  -- for good, stopped or not: a later restart never lowers the line
        ELSIF NOT FOUND OR v_identity IS NULL OR r.database_identity <> v_identity THEN
            RETURN 'stopped';
        END IF;
        RETURN NULL;
    END $$
"""

# held by a request and a reservation until they commit; the restart takes it exclusively
_GATE = "hashtextextended('hyperchat:transcription-restart', 0)"
_REVERSED = ("EXISTS (SELECT 1 FROM public.donation_reversals r WHERE r.donation_id = d.id "
             "AND r.applied_reversed_paise >= r.captured_paise)")  # app.payments.figures.FULLY_REVERSED

REQUEST_SQL = f"""
    CREATE FUNCTION public.transcription_request(p_donation uuid) RETURNS text LANGUAGE plpgsql {SEC} AS $$
    DECLARE d record; v_block text; v_used integer; v_job uuid;
    BEGIN
        PERFORM pg_advisory_xact_lock_shared({_GATE});
        PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:transcription-request:' || p_donation, 0));
        SELECT x.id, x.created_at, x.payment_status, x.voice_message_url INTO d FROM public.donations x
        WHERE x.id = p_donation FOR SHARE;
        IF NOT FOUND OR d.payment_status IS DISTINCT FROM 'success' OR d.voice_message_url IS NULL THEN
            RETURN 'not_eligible';
        ELSIF EXISTS (SELECT 1 FROM public.donation_transcripts t WHERE t.donation_id = d.id) THEN
            RETURN 'transcribed';
        ELSIF EXISTS (SELECT 1 FROM public.jobs j WHERE j.kind = '{KIND}' AND j.dedupe_key = d.id::text
                      AND j.status IN ('queued', 'running')) THEN
            RETURN 'active';
        ELSIF {_REVERSED} THEN
            RETURN 'reversed';
        END IF;
        v_block := public.transcription_block(d.created_at);
        IF v_block IS NOT NULL THEN
            RETURN v_block;
        END IF;
        SELECT count(*) INTO v_used FROM public.transcription_requests q WHERE q.donation_id = d.id;
        IF v_used >= {MAX_REQUESTS}
           OR (SELECT count(*) FROM public.transcription_calls c WHERE c.donation_id = d.id) >= {MAX_CALLS} THEN
            RETURN 'exhausted';
        END IF;
        INSERT INTO public.jobs (kind, dedupe_key, payload, max_attempts)
        VALUES ('{KIND}', d.id::text, jsonb_build_object('donation_id', d.id::text), {MAX_ATTEMPTS}) RETURNING id INTO v_job;
        INSERT INTO public.transcription_requests (donation_id, request_no, job_id) VALUES (d.id, v_used + 1, v_job);
        RETURN 'accepted';
    END $$
"""

RESERVE_SQL = f"""
    CREATE FUNCTION public.transcription_reserve(p_job uuid, p_claim bigint) RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
    DECLARE j record; d record; v_block text; v_used integer;
    BEGIN
        PERFORM pg_advisory_xact_lock_shared({_GATE});
        SELECT x.id, x.dedupe_key, x.locked_until INTO j FROM public.jobs x
        WHERE x.id = p_job AND x.kind = '{KIND}' AND x.status = 'running' AND x.claim_no = p_claim FOR UPDATE;
        IF NOT FOUND THEN
            RETURN jsonb_build_object('result', 'lost');
        END IF;
        SELECT x.id, x.created_at, x.payment_status, x.voice_message_url INTO d FROM public.donations x
        WHERE x.id = j.dedupe_key::uuid FOR SHARE;  -- every writer of a reversal holds it FOR UPDATE
        IF NOT FOUND OR d.payment_status IS DISTINCT FROM 'success' OR d.voice_message_url IS NULL
           OR NOT EXISTS (SELECT 1 FROM public.transcription_requests q WHERE q.job_id = j.id) THEN
            RETURN jsonb_build_object('result', 'not_eligible');
        ELSIF EXISTS (SELECT 1 FROM public.donation_transcripts t WHERE t.donation_id = d.id) THEN
            RETURN jsonb_build_object('result', 'transcribed');
        ELSIF {_REVERSED} THEN
            RETURN jsonb_build_object('result', 'reversed');
        ELSIF EXISTS (SELECT 1 FROM public.transcription_calls c WHERE c.job_id = j.id
                      AND c.outcome IS DISTINCT FROM 'rate_limited') THEN
            RETURN jsonb_build_object('result', 'unclear');  -- only a 429 is tried again by itself
        END IF;
        v_block := public.transcription_block(d.created_at);
        IF v_block IS NOT NULL THEN
            RETURN jsonb_build_object('result', v_block);
        END IF;
        SELECT count(*) INTO v_used FROM public.transcription_calls c WHERE c.donation_id = d.id;
        IF v_used >= {MAX_CALLS} THEN
            RETURN jsonb_build_object('result', 'exhausted');
        ELSIF j.locked_until <= clock_timestamp() THEN  -- checked last: the locks above may have waited
            RETURN jsonb_build_object('result', 'lost');
        END IF;
        INSERT INTO public.transcription_calls (donation_id, call_no, job_id, claim_no)
        VALUES (d.id, v_used + 1, j.id, p_claim);
        RETURN jsonb_build_object('result', 'reserved', 'call', v_used + 1);
    END $$
"""

OUTCOME_SQL = f"""
    CREATE FUNCTION public.transcription_outcome(p_job uuid, p_claim bigint, p_call integer, p_outcome text)
    RETURNS boolean LANGUAGE plpgsql {SEC} AS $$
    BEGIN
        IF p_outcome IS NULL OR p_outcome NOT IN ('rate_limited', 'timeout', 'failed', 'not_called') THEN
            RAISE EXCEPTION 'transcription_outcome: unknown outcome' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        UPDATE public.transcription_calls c SET outcome = p_outcome, outcome_at = clock_timestamp()
        WHERE c.job_id = p_job AND c.claim_no = p_claim AND c.call_no = p_call AND c.outcome IS NULL;
        RETURN FOUND;
    END $$
"""

SAVE_SQL = f"""
    CREATE FUNCTION public.transcription_save(p_job uuid, p_claim bigint, p_call integer, p_transcript text, p_model text)
    RETURNS text LANGUAGE plpgsql {SEC} AS $$
    DECLARE d record; v_result text;
    BEGIN
        -- claim() skips a locked job, so nobody takes it over before this commits
        SELECT x.dedupe_key::uuid AS id INTO d FROM public.jobs x
        WHERE x.id = p_job AND x.kind = '{KIND}' AND x.status = 'running' AND x.claim_no = p_claim
          AND x.locked_until > clock_timestamp() FOR UPDATE;
        IF NOT FOUND OR NOT EXISTS (SELECT 1 FROM public.transcription_calls c WHERE c.donation_id = d.id
                                    AND c.job_id = p_job AND c.claim_no = p_claim AND c.call_no = p_call) THEN
            RETURN 'lost';
        END IF;
        SELECT x.id, x.streamer_id INTO d FROM public.donations x WHERE x.id = d.id FOR SHARE;
        IF NOT FOUND THEN
            v_result := 'not_eligible';
        ELSIF EXISTS (SELECT 1 FROM public.donation_transcripts t WHERE t.donation_id = d.id) THEN
            RETURN 'transcribed';
        ELSIF {_REVERSED} THEN
            v_result := 'reversed';
        ELSE
            INSERT INTO public.donation_transcripts (donation_id, streamer_id, transcript, provider, model)
            VALUES (d.id, d.streamer_id, p_transcript, 'sarvam', p_model);
            v_result := 'stored';
        END IF;
        UPDATE public.transcription_calls c SET outcome_at = clock_timestamp(),
            outcome = CASE v_result WHEN 'stored' THEN 'stored' ELSE 'not_stored' END
        WHERE c.job_id = p_job AND c.claim_no = p_claim AND c.call_no = p_call AND c.outcome IS NULL;
        RETURN v_result;
    END $$
"""

RESTART_SQL = f"""
    CREATE FUNCTION {RESTART} RETURNS timestamptz LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_identity text := public.transcription_database(); v_line timestamptz;
    BEGIN
        IF v_identity IS NULL THEN
            RAISE EXCEPTION 'transcription_restart: this database cannot be identified; transcription stays stopped'
                USING ERRCODE = 'object_not_in_prerequisite_state';
        END IF;
        PERFORM pg_advisory_xact_lock({_GATE});
        v_line := GREATEST(clock_timestamp(), (SELECT max(d.created_at) FROM public.donations d),
                           (SELECT max(s.blocked_through) FROM public.transcription_restarts s));
        INSERT INTO public.transcription_restarts (database_identity, blocked_through) VALUES (v_identity, v_line);
        RETURN v_line;
    END $$
"""

STATE_SQL = f"""
    CREATE FUNCTION {STATE} RETURNS jsonb LANGUAGE sql STABLE {SEC} AS $$
        SELECT jsonb_build_object(
            'stopped', r.id IS NULL OR (r.database_identity = public.transcription_database()) IS NOT TRUE,
            'restarted_at', r.restarted_at, 'blocked_through', r.blocked_through,
            'donations_after', (SELECT count(*) FROM public.donations d
                                WHERE r.id IS NOT NULL AND d.created_at > r.blocked_through),
            'requests', (SELECT count(*) FROM public.transcription_requests),
            'calls', (SELECT count(*) FROM public.transcription_calls))
        FROM (SELECT 1) one LEFT JOIN (SELECT * FROM public.transcription_restarts ORDER BY id DESC LIMIT 1) r ON true
    $$
"""


def _kind_check(kinds: str) -> None:
    op.execute("ALTER TABLE public.jobs DROP CONSTRAINT jobs_kind_check")
    op.execute(f"ALTER TABLE public.jobs ADD CONSTRAINT jobs_kind_check CHECK (kind IN {kinds})")


def upgrade() -> None:
    op.execute("ALTER TABLE public.jobs ADD COLUMN claim_no bigint NOT NULL DEFAULT 0")  # no rewrite
    op.execute(GUARD_SQL)
    op.execute(ENQUEUE_SQL)
    op.execute("UPDATE public.jobs SET status = 'failed', completed_at = now(), locked_by = NULL, locked_until = NULL, "
               "last_error = 'superseded' WHERE kind = 'voice_transcription' AND status IN ('queued', 'running')")
    _kind_check(NEW_KINDS)

    op.execute(TABLES_SQL)
    op.execute(CALLS_GUARD_SQL)
    for table in RECORDS:
        guard = CALLS_GUARD if table == "transcription_calls" else "public.ledger_entries_append_only()"
        op.execute(f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON public.{table} "
                   f"FOR EACH ROW EXECUTE FUNCTION {guard}")
        op.execute(f"CREATE TRIGGER {table}_append_only_truncate BEFORE TRUNCATE ON public.{table} "
                   f"FOR EACH STATEMENT EXECUTE FUNCTION {guard}")
    for sql in (DATABASE_SQL, BLOCK_SQL, REQUEST_SQL, RESERVE_SQL, OUTCOME_SQL, SAVE_SQL, RESTART_SQL, STATE_SQL):
        op.execute(sql)

    # 0007's default privileges gave the runtime roles DML: revoke, then grant exactly
    for table in RECORDS:
        op.execute(f"REVOKE ALL ON public.{table} FROM {ROLES.everyone()}")
        op.execute(f"GRANT SELECT ON public.{table} TO hyperchat_readonly")
    op.execute(f"REVOKE ALL ON SEQUENCE public.transcription_restarts_id_seq FROM {ROLES.everyone()}")
    op.execute("REVOKE INSERT, UPDATE, DELETE ON public.donation_transcripts FROM hyperchat_app, hyperchat_worker")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(FUNCTIONS)} FROM {ROLES.everyone()}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {REQUEST}, {RESERVE}, {OUTCOME}, {SAVE} TO hyperchat_app, hyperchat_worker")
    op.execute(f"GRANT EXECUTE ON FUNCTION {STATE} TO hyperchat_readonly")


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.transcription_requests) OR EXISTS (SELECT 1 FROM public.transcription_calls) THEN
                RAISE EXCEPTION 'downgrade of 0116 stopped: transcription requests or calls are recorded (nothing was '
                                'changed); run the previous release on this schema instead';
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {', '.join(f for f in FUNCTIONS if f != CALLS_GUARD)}")
    op.execute("DROP TABLE public.transcription_calls, public.transcription_requests, public.transcription_restarts")
    op.execute(f"DROP FUNCTION {CALLS_GUARD}")
    _kind_check(OLD_KINDS)  # no job of the new kind exists without a request
    op.execute(_replaced(P5.JOBS_GUARD_SQL))
    op.execute(_replaced(P5.ENQUEUE_SQL))
    op.execute("ALTER TABLE public.jobs DROP COLUMN claim_no")
    op.execute("GRANT INSERT, UPDATE, DELETE ON public.donation_transcripts TO hyperchat_app, hyperchat_worker")
