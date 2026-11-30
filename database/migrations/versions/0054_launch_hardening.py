"""Payment authenticity, stage P5 (owner 2026-11-29, SEC-03 and SEC-06): the mandatory launch gate. Production checkout
opens only with this migration fully applied (payment_launch_readiness, test 41).

Revision ID: 0054
Revises: 0053

Design of record: 0052-FINAL-REGISTER.md (SEC-03, SEC-06) and 0052-DESIGN-rev2.md §9; the verifier entry is P0 §4.3.
Threat: a stolen runtime database credential (hyperchat_app / hyperchat_worker). Root, the owner and the migrator are
out of scope, as for 0052 and 0053.

Writers. The runtime roles lose INSERT and DELETE on realtime_outbox, jobs and system_alerts (0007's default
privileges gave them DML). Every INSERT goes through a SECURITY DEFINER writer that refuses what the application
never writes:
* realtime_emit(streamer, event, subject, facts) -> boolean: the outbox's event allow-list and channel map, facts of
  known keys holding short codes. Donation events need that creator's paid donation: new-donation and
  vaani-celebration once per donation (and only within the 7 days the outbox keeps rows), audio-ready only for an
  approved donation with audio, audio-now-playing only in the transaction whose OBS claim set audio_played_at.
  The coalesced goal / leaderboard / settings events carry no subject and no facts (one pending per creator, as
  before). false: refused or coalesced; nothing written.
* job_enqueue(kind, dedupe_key, payload, delay) -> uuid: the queue's kinds and attempt limits, payload exactly
  {"donation_id": <uuid>} with dedupe_key = that id, a delay of 0-3600 s. donation_audio needs a paid, approved
  donation with no generated audio yet (the audio handler's own rule), voice_transcription a paid voice message not
  yet transcribed, moderator_notify a paid donation never notified before (within the 30 days the queue keeps
  finished jobs). NULL: refused or already active.
* system_alert_record(kind, source, code, context) -> uuid: the alert kinds with their fixed source and severity,
  a reason code, a flat context of short ids (never 'kind' or a delivery_* key); a resolution only of an open
  capture. At most RATE_PER_HOUR alerts per kind per hour (resolutions: CAPTURE_RATE_PER_HOUR): beyond it one
  alerts_rate_limited row per kind and hour, and NULL. The payment-critical kinds are not on this allow-list: only
  the definer that observes the fact writes them (captured_without_donation: 0053's receive definer;
  payment_recovered / payment_recovery_refused: 0053's recovery definer; payment_capture_unfinalized /
  payment_monitor_failed: the monitor's definers below).
* realtime_outbox_purge / jobs_purge (maintenance): exactly app.maintenance's retention rules, through the owner.

State. The runtime roles keep UPDATE on the state columns only (column grants; the event, payload, kind, subject and
facts are immutable to them), and a BEFORE UPDATE guard (current_user, so the owner-run definers of 0053 are not
bound) allows exactly the transitions app.realtime.outbox / app.jobs.queue make. A finished row never moves again:
nothing re-arms a published event or a finished job (P0 N10).
* outbox: pending -> publishing (+1 attempt); publishing (lease expired) -> publishing (+1); publishing -> pending
  (retry, or release -1); pending / publishing -> expired / skipped; publishing -> published / failed.
* jobs: queued -> running (+1); running (lease expired) -> running (+1); running -> queued (retry, or defer /
  release -1); running -> succeeded / failed.

Operator alerts. No runtime role may write system_alerts at all. Delivery runs as its own role,
hyperchat_alertdelivery (deploy/postgres/roles.sql, its own OS user): system_alert_claim takes the oldest due alert
FOR UPDATE SKIP LOCKED, system_alert_delivered records the outcome. notified_at is set once and never cleared, the
attempt count only grows. So the API / worker credential can neither delete, rewrite, mark delivered, give up nor
replay an alert. It can still RECORD well-formed alerts (the shape and the hourly rate bound it; a capture alert's
payment id is not checked against Razorpay), and spending a kind's hourly rate drops that kind's later alerts for the
hour (one alerts_rate_limited row says so): both are stated residuals (PR description).

Prerequisite: deploy/postgres/roles.sql (hyperchat_paymonitor, hyperchat_alertdelivery) runs on the cluster before this
migration; its REVOKE and GRANT statements name both roles.

Audio and replay (donations_audio_guard, BEFORE UPDATE on donations, runtime roles only):
* audio_played_at: only NULL -> now() (the OBS claim). The reset (replay) goes through donation_audio_replay, which
  keeps the dashboard's rate (REPLAYS_PER_HOUR per creator, counted from moderation_actions, now append-only for the
  runtime roles) and writes its audit row.
* tts_audio_url: only NULL -> a URL (the audio worker), or a URL -> the silence object (maintenance's legacy repoint).
  It is never cleared, so a stolen credential cannot make the worker spend TTS quota again.
* created_at is frozen (the once-per-donation rules above count from it).

SEC-06 (the captured-but-unfinalized monitor): hyperchat_paymonitor (roles.sql) runs app.paymonitor on its own timer,
independent of the webhook. It may SELECT the donations columns in MONITOR_COLUMNS (no donor data) and EXECUTE
payment_monitor_alert (one critical payment_capture_unfinalized alert per payment id, with the order id, payment id
and account only; none once the donation is paid) and payment_monitor_heartbeat (one payment_monitor_runs row per run;
a failed run raises payment_monitor_failed at most once per hour and code). It holds nothing else: it can never
complete, credit or record evidence.

payment_launch_readiness() -> jsonb {"ready", "problems"}: every 0054 object present, a definer owned by the owner,
the guards enabled, no runtime write right restored, a successful monitor run in the last MONITOR_FRESH_MINUTES, and no
critical alert undelivered for more than UNDELIVERED_MINUTES (given-up ones included: delivery must be running). The
migration refuses to finish unless everything but those two runtime conditions is in place.

system_alert_rearm(alert, operator, reason) -> uuid (coordinator 2026-11-30): OWNER ONLY (no role holds EXECUTE; the
operator runs it through the migrator). It re-arms an alert whose delivery was given up (delivery_attempts back to 0,
the last delivery_error kept, rearmed_count + 1; nothing else of the alert changes) and writes an alert_rearmed audit
alert (who, which alert, why), which is delivered too. At most REARMS_PER_HOUR an hour.

Every touched table is revoked from every non-owner role and PUBLIC first (0007's default privileges), then granted
exactly. Downgrade restores 0007's grants and drops what 0054 added (the monitor runs go with it).
"""

from alembic import op

revision = "0054"
down_revision = "0053"
branch_labels = None
depends_on = None

OWNER = "hyperchat_owner"
RUNTIME = "hyperchat_app, hyperchat_worker"
EVERYONE = ("hyperchat_app, hyperchat_worker, hyperchat_auth, hyperchat_lifecycle, hyperchat_readonly, "
            "hyperchat_stepup, hyperchat_paymonitor, hyperchat_alertdelivery, hyperchat_payrecovery, PUBLIC")
SP = "SET search_path = pg_catalog, pg_temp"
SEC = f"SECURITY DEFINER {SP}"

# app.realtime.outbox.EVENT_CHANNELS / COALESCED / FACT_KEYS / MAX_ATTEMPTS (a unit test compares them)
EVENT_CHANNELS = {"new-donation": "dashboard", "donation-updated": "dashboard", "audio-ready": "audio",
                  "settings-updated": "settings", "leaderboard-updated": "leaderboard", "goal-progress": "goal",
                  "audio-now-playing": "alerts", "vaani-celebration": "alerts"}
COALESCED = ("settings-updated", "leaderboard-updated", "goal-progress")
FACT_KEYS = ("action", "previous_status", "kind")
OUTBOX_MAX_ATTEMPTS = 6
OUTBOX_KEEP_DAYS = 7  # app.maintenance (finished rows, by created_at)
# app.jobs.queue.KINDS
JOB_KINDS = {"donation_audio": 4, "voice_transcription": 3, "moderator_notify": 5}
JOBS_KEEP_DAYS = 30  # app.maintenance (finished jobs, by completed_at)
MAX_DELAY_SECONDS = 3600
# app.alerts.KINDS -> (source, severity); severity was 'error' for every record() kind, as before
ALERT_KINDS = {
    "job_failed": ("worker", "error"), "payment_on_hold": ("payments", "error"),
    "invite_failed": ("auto_invite", "error"), "kyc_account_unavailable": ("kyc", "error"),
    # captured_without_donation: written by 0053's receive definer only (owner, in the receive transaction)
    "captured_without_donation_resolved": ("payments", "info"),
    "authority_changed": ("admin", "error"), "creator_created": ("admin", "error"),
    "exchange_rates_rejected": ("worker", "error"), "exchange_rates_stale": ("worker", "error"),
    "exchange_rates_moved": ("worker", "error"), "payment_shadow_divergence": ("payments", "error"),
}
RESOLVE_REASONS = ("refunded", "not_charged", "duplicate")  # app.alerts.RESOLVE_REASONS
RATE_PER_HOUR, CAPTURE_RATE_PER_HOUR = 60, 200
ALERT_MAX_ATTEMPTS = 5  # app.alerts.MAX_ATTEMPTS
REPLAYS_PER_HOUR = 30  # app.obs.service.RATE_REPLAY
MONITOR_COLUMNS = ("id", "provider_order_id", "provider_payment_id", "payment_status", "payment_account",
                   "legacy_source_table", "created_at")
MONITOR_FRESH_MINUTES = 15
UNDELIVERED_MINUTES = 15
REARMS_PER_HOUR = 10
ACCOUNTS = ("primary",)  # donations_payment_account_check (0018)
OUTBOX_STATE = ("status", "attempts", "available_at", "locked_by", "locked_until", "published_at", "last_error")
JOB_STATE = ("status", "attempts", "available_at", "locked_by", "locked_until", "started_at", "completed_at",
             "last_error", "result")

EMIT = "public.realtime_emit(uuid, text, uuid, jsonb)"
ENQUEUE = "public.job_enqueue(text, text, jsonb, double precision)"
RECORD = "public.system_alert_record(text, text, text, jsonb)"
CLAIM = "public.system_alert_claim(integer, double precision)"
DELIVERED = "public.system_alert_delivered(uuid, text, text)"
OUTBOX_PURGE = "public.realtime_outbox_purge(boolean)"
JOBS_PURGE = "public.jobs_purge(boolean)"
REPLAY = "public.donation_audio_replay(uuid, uuid, uuid, text)"
MONITOR_ALERT = "public.payment_monitor_alert(text, text, text)"
HEARTBEAT = "public.payment_monitor_heartbeat(boolean, integer, integer, text)"
READINESS = "public.payment_launch_readiness()"
REARM = "public.system_alert_rearm(uuid, text, text)"
OUTBOX_GUARD = "public.realtime_outbox_state_guard()"
JOBS_GUARD = "public.jobs_state_guard()"
AUDIO_GUARD = "public.donations_audio_guard()"
DEFINERS = (EMIT, ENQUEUE, RECORD, CLAIM, DELIVERED, OUTBOX_PURGE, JOBS_PURGE, REPLAY, MONITOR_ALERT, HEARTBEAT,
            READINESS)
GUARDS = (OUTBOX_GUARD, JOBS_GUARD, AUDIO_GUARD)
OWNER_FUNCTIONS = (REARM,)


def _lit(values) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


def _cases(mapping: dict, value=lambda v: f"'{v}'") -> str:
    return " ".join(f"WHEN '{k}' THEN {value(v)}" for k, v in mapping.items())


_ROLLBACK = "USING ERRCODE = 'insufficient_privilege'"

OUTBOX_GUARD_SQL = f"""
CREATE FUNCTION {OUTBOX_GUARD} RETURNS trigger LANGUAGE plpgsql {SP} AS $$
DECLARE
    o text := OLD.status;
    n text := NEW.status;
BEGIN
    IF current_user = '{OWNER}' THEN
        RETURN NEW;
    END IF;
    IF NOT COALESCE((CASE
              WHEN o = 'pending' AND n = 'publishing' THEN NEW.attempts = OLD.attempts + 1
              WHEN o = 'publishing' AND n = 'publishing' THEN NEW.attempts = OLD.attempts + 1
                                                              AND OLD.locked_until < now()
              WHEN o = 'publishing' AND n = 'pending' THEN NEW.attempts IN (OLD.attempts, GREATEST(OLD.attempts - 1, 0))
              WHEN o IN ('pending', 'publishing') AND n IN ('expired', 'skipped') THEN NEW.attempts = OLD.attempts
              WHEN o = 'publishing' AND n IN ('published', 'failed') THEN NEW.attempts = OLD.attempts
              ELSE false END)
       AND (NEW.published_at IS NOT DISTINCT FROM OLD.published_at
            OR (n = 'published' AND NEW.published_at = now()))
       AND (NEW.available_at IS NOT DISTINCT FROM OLD.available_at
            OR (o = 'publishing' AND n = 'pending' AND NEW.available_at >= now())), false) THEN
        RAISE EXCEPTION 'realtime_outbox: % -> % is not a transition the publisher makes', o, n {_ROLLBACK};
    END IF;
    RETURN NEW;
END $$
"""

JOBS_GUARD_SQL = f"""
CREATE FUNCTION {JOBS_GUARD} RETURNS trigger LANGUAGE plpgsql {SP} AS $$
DECLARE
    o text := OLD.status;
    n text := NEW.status;
BEGIN
    IF current_user = '{OWNER}' THEN
        RETURN NEW;
    END IF;
    IF NOT COALESCE((CASE
              WHEN o = 'queued' AND n = 'running' THEN NEW.attempts = OLD.attempts + 1
              WHEN o = 'running' AND n = 'running' THEN NEW.attempts = OLD.attempts + 1 AND OLD.locked_until < now()
              WHEN o = 'running' AND n = 'queued' THEN NEW.attempts IN (OLD.attempts, GREATEST(OLD.attempts - 1, 0))
              WHEN o = 'running' AND n IN ('succeeded', 'failed') THEN NEW.attempts = OLD.attempts
              ELSE false END)
       AND (NEW.completed_at IS NOT DISTINCT FROM OLD.completed_at
            OR (n IN ('succeeded', 'failed') AND NEW.completed_at = now()))
       AND (NEW.result IS NOT DISTINCT FROM OLD.result OR n IN ('succeeded', 'failed'))
       AND (NEW.started_at IS NOT DISTINCT FROM OLD.started_at OR (n = 'running' AND NEW.started_at = now()))
       AND (NEW.available_at IS NOT DISTINCT FROM OLD.available_at
            OR (o = 'running' AND n = 'queued' AND NEW.available_at >= now())), false) THEN
        RAISE EXCEPTION 'jobs: % -> % is not a transition the worker makes', o, n {_ROLLBACK};
    END IF;
    RETURN NEW;
END $$
"""

AUDIO_GUARD_SQL = f"""
CREATE FUNCTION {AUDIO_GUARD} RETURNS trigger LANGUAGE plpgsql {SP} AS $$
BEGIN
    IF current_user = '{OWNER}' THEN
        RETURN NEW;
    END IF;
    IF NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'donations: created_at is frozen' {_ROLLBACK};
    END IF;
    IF NEW.audio_played_at IS DISTINCT FROM OLD.audio_played_at
       AND NOT COALESCE(OLD.audio_played_at IS NULL AND NEW.audio_played_at = now(), false) THEN
        RAISE EXCEPTION 'donations: audio_played_at is only set by the OBS claim (a replay goes through '
                        'donation_audio_replay)' {_ROLLBACK};
    END IF;
    IF NEW.tts_audio_url IS DISTINCT FROM OLD.tts_audio_url
       AND NOT COALESCE((OLD.tts_audio_url IS NULL AND NEW.tts_audio_url IS NOT NULL)
                        OR (OLD.tts_audio_url IS NOT NULL AND NEW.tts_audio_url LIKE '%/system/silence.mp3'), false) THEN
        RAISE EXCEPTION 'donations: tts_audio_url is never cleared or replaced' {_ROLLBACK};
    END IF;
    RETURN NEW;
END $$
"""

EMIT_SQL = f"""
CREATE FUNCTION {EMIT.replace("(uuid, text, uuid, jsonb)",
                              "(p_streamer uuid, p_event text, p_subject uuid, p_facts jsonb)")}
RETURNS boolean LANGUAGE plpgsql {SEC} AS $$
DECLARE
    v_channel text := CASE p_event {_cases(EVENT_CHANNELS)} END;
    v_facts jsonb := COALESCE(p_facts, '{{}}'::jsonb);
    v_streamer uuid := p_streamer;
    d record;
BEGIN
    IF v_channel IS NULL THEN
        RAISE EXCEPTION 'realtime_emit: unknown event' USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF jsonb_typeof(v_facts) <> 'object' OR EXISTS (
            SELECT 1 FROM jsonb_each(v_facts) AS f(k, v)
            WHERE f.k NOT IN {_lit(FACT_KEYS)} OR jsonb_typeof(f.v) <> 'string'
               OR NOT (f.v #>> '{{}}') ~ '^[a-z_]{{1,32}}$') THEN
        RAISE EXCEPTION 'realtime_emit: facts must be known keys holding short codes'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF p_event IN {_lit(COALESCED)} THEN
        IF p_subject IS NOT NULL OR v_facts <> '{{}}'::jsonb OR p_streamer IS NULL
           OR NOT EXISTS (SELECT 1 FROM public.streamers s WHERE s.id = p_streamer) THEN
            RETURN false;
        END IF;
        INSERT INTO public.realtime_outbox (streamer_id, channel, event, coalesce_key, max_attempts)
        VALUES (p_streamer, v_channel, p_event, p_event || ':' || p_streamer::text, {OUTBOX_MAX_ATTEMPTS})
        ON CONFLICT (coalesce_key) WHERE status = 'pending' DO NOTHING;
        RETURN FOUND;
    END IF;
    -- a donation event: that creator's paid donation, locked against a concurrent second emit
    SELECT x.id, x.streamer_id, x.moderation_status, x.created_at, x.audio_played_at,
           (x.tts_audio_url IS NOT NULL OR x.voice_message_url IS NOT NULL OR x.hypersound_url IS NOT NULL) AS has_audio
    INTO d FROM public.donations x
    WHERE x.id = p_subject AND x.payment_status = 'success' AND (p_streamer IS NULL OR x.streamer_id = p_streamer)
    FOR SHARE;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    v_streamer := d.streamer_id;
    IF p_event IN ('new-donation', 'vaani-celebration') THEN
        PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:emit-once:' || p_event || ':' || p_subject, 0));
        IF COALESCE(v_facts <> '{{}}'::jsonb OR d.created_at <= now() - interval '{OUTBOX_KEEP_DAYS} days'
           OR (p_event = 'vaani-celebration' AND d.moderation_status <> 'auto_approved')
           OR EXISTS (SELECT 1 FROM public.realtime_outbox e WHERE e.event = p_event AND e.subject_id = p_subject),
           true) THEN
            RETURN false;
        END IF;
    ELSIF p_event = 'donation-updated' THEN
        IF v_facts ? 'kind' THEN
            RETURN false;
        END IF;
    ELSIF p_event = 'audio-ready' THEN
        IF COALESCE(v_facts <> '{{}}'::jsonb OR d.moderation_status NOT IN ('approved', 'auto_approved')
                    OR NOT d.has_audio, true) THEN
            RETURN false;
        END IF;
    ELSIF p_event = 'audio-now-playing' THEN
        IF COALESCE((v_facts - 'kind') <> '{{}}'::jsonb OR d.moderation_status NOT IN ('approved', 'auto_approved')
                    OR d.audio_played_at IS DISTINCT FROM now(), true) THEN  -- the claim of this very transaction
            RETURN false;
        END IF;
    END IF;
    INSERT INTO public.realtime_outbox (streamer_id, channel, event, subject_id, facts, max_attempts)
    VALUES (v_streamer, v_channel, p_event, p_subject, v_facts, {OUTBOX_MAX_ATTEMPTS});
    RETURN true;
END $$
"""

ENQUEUE_SQL = f"""
CREATE FUNCTION {ENQUEUE.replace("(text, text, jsonb, double precision)",
                                 "(p_kind text, p_dedupe_key text, p_payload jsonb, p_delay_seconds double precision)")}
RETURNS uuid LANGUAGE plpgsql {SEC} AS $$
DECLARE
    v_max integer := CASE p_kind {_cases(JOB_KINDS, str)} END;
    v_id uuid;
    d record;
BEGIN
    IF v_max IS NULL THEN
        RAISE EXCEPTION 'job_enqueue: unknown kind' USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF COALESCE(jsonb_typeof(p_payload) IS DISTINCT FROM 'object'
       OR (SELECT count(*) FROM jsonb_object_keys(p_payload)) <> 1
       OR jsonb_typeof(p_payload -> 'donation_id') IS DISTINCT FROM 'string'
       OR NOT (p_payload ->> 'donation_id') ~ '^[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}}$'
       OR p_dedupe_key IS DISTINCT FROM p_payload ->> 'donation_id'
       OR p_delay_seconds IS NULL OR NOT (p_delay_seconds >= 0 AND p_delay_seconds <= {MAX_DELAY_SECONDS}), true) THEN
        RAISE EXCEPTION 'job_enqueue: the payload is one donation id, its dedupe key that id, the delay 0-{MAX_DELAY_SECONDS} s'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    SELECT x.id, x.created_at, x.moderation_status, x.tts_audio_url, x.voice_message_url INTO d
    FROM public.donations x WHERE x.id = (p_payload ->> 'donation_id')::uuid AND x.payment_status = 'success'
    FOR SHARE;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    IF p_kind = 'donation_audio' THEN
        IF COALESCE(d.moderation_status NOT IN ('approved', 'auto_approved') OR d.tts_audio_url IS NOT NULL, true) THEN
            RETURN NULL;
        END IF;
    ELSIF p_kind = 'voice_transcription' THEN
        IF d.voice_message_url IS NULL
           OR EXISTS (SELECT 1 FROM public.donation_transcripts t WHERE t.donation_id = d.id) THEN
            RETURN NULL;
        END IF;
    ELSE  -- moderator_notify: once per donation
        PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:notify-once:' || p_dedupe_key, 0));
        IF COALESCE(d.created_at <= now() - interval '{JOBS_KEEP_DAYS} days' OR EXISTS (
                SELECT 1 FROM public.jobs j WHERE j.kind = 'moderator_notify' AND j.dedupe_key = p_dedupe_key), true) THEN
            RETURN NULL;
        END IF;
    END IF;
    INSERT INTO public.jobs (kind, dedupe_key, payload, max_attempts, available_at)
    VALUES (p_kind, p_dedupe_key, jsonb_build_object('donation_id', p_dedupe_key), v_max,
            now() + make_interval(secs => p_delay_seconds))
    ON CONFLICT (kind, dedupe_key) WHERE status IN ('queued', 'running') DO NOTHING
    RETURNING id INTO v_id;
    RETURN v_id;
END $$
"""

# the one place an alert row is inserted (record, the monitor, the rate marker): kind, source, severity, code, context
_ALERT_INSERT = """INSERT INTO public.system_alerts (source, severity, message, context)
        VALUES ({source}, {severity}, {code}, {context}) RETURNING id INTO v_id;"""

RECORD_SQL = f"""
CREATE FUNCTION {RECORD.replace("(text, text, text, jsonb)",
                                "(p_kind text, p_source text, p_code text, p_context jsonb)")}
RETURNS uuid LANGUAGE plpgsql {SEC} AS $$
DECLARE
    v_source text := CASE p_kind {_cases({k: s for k, (s, _) in ALERT_KINDS.items()})} END;
    v_severity text := CASE p_kind {_cases({k: v for k, (_, v) in ALERT_KINDS.items()})} END;
    v_context jsonb := COALESCE(p_context, '{{}}'::jsonb);
    v_limit integer := CASE WHEN p_kind = 'captured_without_donation_resolved' THEN {CAPTURE_RATE_PER_HOUR}
                            ELSE {RATE_PER_HOUR} END;
    v_payment text := v_context ->> 'payment_id';
    v_id uuid;
BEGIN
    IF v_source IS NULL OR p_source IS DISTINCT FROM v_source THEN
        RAISE EXCEPTION 'system_alert_record: unknown kind or wrong source' USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF COALESCE(p_code IS NULL OR NOT p_code ~ '^[a-z0-9_]{{1,64}}$' OR jsonb_typeof(v_context) <> 'object'
       OR (SELECT count(*) FROM jsonb_object_keys(v_context)) > 16 OR EXISTS (
            SELECT 1 FROM jsonb_each(v_context) AS c(k, v)
            WHERE NOT c.k ~ '^[a-z_]{{1,32}}$' OR c.k = 'kind' OR c.k LIKE 'delivery%'
               OR NOT (jsonb_typeof(c.v) = 'number' OR (jsonb_typeof(c.v) = 'string'
                       AND char_length(c.v #>> '{{}}') BETWEEN 1 AND 80 AND (c.v #>> '{{}}') !~ '[[:cntrl:]]'))),
       true) THEN
        RAISE EXCEPTION 'system_alert_record: a reason code and a flat context of short ids'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF p_kind = 'captured_without_donation_resolved' THEN
        IF v_payment IS NULL OR NOT v_payment ~ '^pay_[A-Za-z0-9]{{1,40}}$' THEN
            RAISE EXCEPTION 'system_alert_record: a resolution names its payment' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        -- the lock the receive definer (0053) takes for this payment id: a resolution never races its capture
        PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:captured-without-donation:' || v_payment, 0));
        IF COALESCE(p_code NOT IN {_lit(RESOLVE_REASONS)} OR v_context ->> 'reason' IS DISTINCT FROM p_code
              OR NOT (v_context ->> 'actor_user_id') ~ '^[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}}$'
              OR NOT EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.context ->> 'kind' = 'captured_without_donation'
                             AND a.context ->> 'payment_id' = v_payment)
              OR EXISTS (SELECT 1 FROM public.system_alerts r WHERE r.context ->> 'kind' = p_kind
                         AND r.context ->> 'payment_id' = v_payment), true) THEN
            RETURN NULL;  -- a resolution only of an open capture
        END IF;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:alert-rate:' || p_kind, 0));
    IF (SELECT count(*) FROM public.system_alerts a WHERE a.source = v_source AND a.created_at > now() - interval '1 hour'
        AND a.context ->> 'kind' = p_kind) >= v_limit THEN
        IF NOT EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.source = 'alerts'
                       AND a.created_at > now() - interval '1 hour' AND a.context ->> 'kind' = 'alerts_rate_limited'
                       AND a.context ->> 'limited_kind' = p_kind) THEN
            {_ALERT_INSERT.format(source="'alerts'", severity="'error'", code="'rate_limited'",
                                  context="jsonb_build_object('kind', 'alerts_rate_limited', 'limited_kind', p_kind)")}
        END IF;
        RETURN NULL;
    END IF;
    {_ALERT_INSERT.format(source="v_source", severity="v_severity", code="p_code",
                          context="jsonb_build_object('kind', p_kind) || v_context")}
    RETURN v_id;
END $$
"""

CLAIM_SQL = f"""
CREATE FUNCTION {CLAIM.replace("(integer, double precision)", "(p_max integer, p_base_seconds double precision)")}
RETURNS jsonb LANGUAGE sql {SEC} AS $$
    SELECT to_jsonb(a) FROM public.system_alerts a
    WHERE a.notified_at IS NULL AND a.context ? 'kind'
      AND COALESCE((a.context ->> 'delivery_attempts')::int, 0) < LEAST(p_max, {ALERT_MAX_ATTEMPTS})
      AND (a.context ->> 'delivery_attempted_at' IS NULL
           OR (a.context ->> 'delivery_attempted_at')::timestamptz + make_interval(
                secs => p_base_seconds * power(2, (a.context ->> 'delivery_attempts')::int - 1)) <= now())
    ORDER BY a.created_at, a.id LIMIT 1 FOR UPDATE SKIP LOCKED
$$
"""

DELIVERED_SQL = f"""
CREATE FUNCTION {DELIVERED.replace("(uuid, text, text)", "(p_id uuid, p_outcome text, p_reason text)")}
RETURNS text LANGUAGE plpgsql {SEC} AS $$
DECLARE
    v_attempts integer;
BEGIN
    IF COALESCE(p_outcome NOT IN ('sent', 'retryable', 'permanent')
       OR (p_outcome <> 'sent' AND (p_reason IS NULL OR NOT p_reason ~ '^[a-z0-9_]{{1,64}}$')), true) THEN
        RAISE EXCEPTION 'system_alert_delivered: an outcome and a reason code' USING ERRCODE = 'invalid_parameter_value';
    END IF;
    SELECT COALESCE((a.context ->> 'delivery_attempts')::int, 0) + 1 INTO v_attempts
    FROM public.system_alerts a WHERE a.id = p_id AND a.notified_at IS NULL
      AND COALESCE((a.context ->> 'delivery_attempts')::int, 0) < {ALERT_MAX_ATTEMPTS}
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN NULL;  -- delivered or given up already: never sent or counted again
    END IF;
    IF p_outcome = 'sent' THEN
        UPDATE public.system_alerts SET notified_at = now(),
            context = context || jsonb_build_object('delivery_attempts', v_attempts) WHERE id = p_id;
        RETURN 'sent';
    END IF;
    IF p_outcome = 'permanent' THEN
        v_attempts := {ALERT_MAX_ATTEMPTS};
    END IF;
    UPDATE public.system_alerts SET context = context || jsonb_build_object('delivery_attempts', v_attempts,
        'delivery_attempted_at', now(), 'delivery_error', p_reason) WHERE id = p_id;
    RETURN CASE WHEN v_attempts >= {ALERT_MAX_ATTEMPTS} THEN 'given_up' ELSE 'retry' END;
END $$
"""

OUTBOX_PURGE_SQL = f"""
CREATE FUNCTION {OUTBOX_PURGE.replace("(boolean)", "(p_dry_run boolean)")}
RETURNS bigint LANGUAGE plpgsql {SEC} AS $$
DECLARE
    n bigint;
BEGIN
    IF p_dry_run THEN
        SELECT count(*) INTO n FROM public.realtime_outbox WHERE status IN ('published', 'failed', 'expired', 'skipped')
          AND created_at < now() - interval '{OUTBOX_KEEP_DAYS} days';
    ELSE
        DELETE FROM public.realtime_outbox WHERE status IN ('published', 'failed', 'expired', 'skipped')
          AND created_at < now() - interval '{OUTBOX_KEEP_DAYS} days';
        GET DIAGNOSTICS n = ROW_COUNT;
    END IF;
    RETURN n;
END $$
"""

JOBS_PURGE_SQL = f"""
CREATE FUNCTION {JOBS_PURGE.replace("(boolean)", "(p_dry_run boolean)")}
RETURNS bigint LANGUAGE plpgsql {SEC} AS $$
DECLARE
    n bigint;
BEGIN
    IF p_dry_run THEN
        SELECT count(*) INTO n FROM public.jobs WHERE status IN ('succeeded', 'failed')
          AND completed_at < now() - interval '{JOBS_KEEP_DAYS} days';
    ELSE
        DELETE FROM public.jobs WHERE status IN ('succeeded', 'failed')
          AND completed_at < now() - interval '{JOBS_KEEP_DAYS} days';
        GET DIAGNOSTICS n = ROW_COUNT;
    END IF;
    RETURN n;
END $$
"""

REPLAY_SQL = f"""
CREATE FUNCTION {REPLAY.replace("(uuid, uuid, uuid, text)",
                                "(p_streamer uuid, p_donation uuid, p_actor_user uuid, p_actor_label text)")}
RETURNS text LANGUAGE plpgsql {SEC} AS $$
DECLARE
    d record;
BEGIN
    IF p_actor_label IS NULL OR char_length(p_actor_label) NOT BETWEEN 1 AND 200 THEN
        RAISE EXCEPTION 'donation_audio_replay: an actor label' USING ERRCODE = 'invalid_parameter_value';
    END IF;
    SELECT x.payment_status, x.moderation_status,
           (x.tts_audio_url IS NOT NULL OR x.voice_message_url IS NOT NULL OR x.hypersound_url IS NOT NULL) AS has_audio
    INTO d FROM public.donations x WHERE x.id = p_donation AND x.streamer_id = p_streamer FOR UPDATE;
    IF NOT FOUND THEN
        RETURN 'not_found';
    END IF;
    IF COALESCE(d.payment_status <> 'success' OR d.moderation_status NOT IN ('approved', 'auto_approved')
                OR NOT d.has_audio, true) THEN
        RETURN 'not_replayable';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:replay:' || p_streamer, 0));
    IF (SELECT count(*) FROM public.moderation_actions m WHERE m.streamer_id = p_streamer AND m.action_type = 'replay'
        AND m.created_at > now() - interval '1 hour') >= {REPLAYS_PER_HOUR} THEN
        RETURN 'rate_limited';
    END IF;
    UPDATE public.donations SET audio_played_at = NULL, audio_scheduled_at = now() WHERE id = p_donation;
    INSERT INTO public.moderation_actions (streamer_id, moderator_id, moderator_telegram_id, moderator_name,
        donation_id, action_type, action_source, previous_status, new_status, notes, actor_user_id, created_at)
    VALUES (p_streamer, NULL, NULL, p_actor_label, p_donation, 'replay', 'dashboard', d.moderation_status,
            d.moderation_status, NULL, p_actor_user, clock_timestamp());
    RETURN 'replayed';
END $$
"""

MONITOR_ALERT_SQL = f"""
CREATE FUNCTION {MONITOR_ALERT.replace("(text, text, text)", "(p_order_id text, p_payment_id text, p_account text)")}
RETURNS uuid LANGUAGE plpgsql {SEC} AS $$
DECLARE
    v_id uuid;
BEGIN
    IF p_order_id IS NULL OR NOT p_order_id ~ '^order_[A-Za-z0-9]{{1,40}}$'
       OR p_payment_id IS NULL OR NOT p_payment_id ~ '^pay_[A-Za-z0-9]{{1,40}}$'
       OR p_account IS NULL OR p_account NOT IN {_lit(ACCOUNTS)} THEN
        RAISE EXCEPTION 'payment_monitor_alert: an order id, a payment id and an account'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:capture-unfinalized:' || p_payment_id, 0));
    IF EXISTS (SELECT 1 FROM public.donations x WHERE x.provider_order_id = p_order_id AND x.payment_status = 'success')
       OR EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.context ->> 'kind' = 'payment_capture_unfinalized'
                  AND a.context ->> 'payment_id' = p_payment_id) THEN
        RETURN NULL;  -- finalized meanwhile, or already alerted (never repeated)
    END IF;
    {_ALERT_INSERT.format(source="'payments_monitor'", severity="'critical'", code="'capture_unfinalized'",
                          context="jsonb_build_object('kind', 'payment_capture_unfinalized', 'order_id', p_order_id, "
                                  "'payment_id', p_payment_id, 'account', p_account)")}
    RETURN v_id;
END $$
"""

HEARTBEAT_SQL = f"""
CREATE FUNCTION {HEARTBEAT.replace("(boolean, integer, integer, text)",
                                   "(p_ok boolean, p_checked integer, p_alerted integer, p_error text)")}
RETURNS bigint LANGUAGE plpgsql {SEC} AS $$
DECLARE
    v_run bigint;
    v_id uuid;
BEGIN
    INSERT INTO public.payment_monitor_runs (ok, checked, alerted, error)
    VALUES (p_ok, p_checked, p_alerted, p_error) RETURNING id INTO v_run;
    DELETE FROM public.payment_monitor_runs WHERE finished_at < now() - interval '30 days';
    IF NOT p_ok AND NOT EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.source = 'payments_monitor'
                                AND a.created_at > now() - interval '1 hour'
                                AND a.context ->> 'kind' = 'payment_monitor_failed' AND a.message = p_error) THEN
        {_ALERT_INSERT.format(source="'payments_monitor'", severity="'error'", code="p_error",
                              context="jsonb_build_object('kind', 'payment_monitor_failed', 'run_id', v_run::text)")}
    END IF;
    RETURN v_run;
END $$
"""

REARM_SQL = f"""
CREATE FUNCTION {REARM.replace("(uuid, text, text)", "(p_alert uuid, p_operator text, p_reason text)")}
RETURNS uuid LANGUAGE plpgsql {SP} AS $$
DECLARE
    v_kind text;
    v_id uuid;
BEGIN
    IF COALESCE(NOT p_operator ~ '^[a-z0-9_.@-]{{1,64}}$' OR char_length(p_reason) NOT BETWEEN 10 AND 200
                OR p_reason ~ '[[:cntrl:]]', true) THEN
        RAISE EXCEPTION 'system_alert_rearm: an operator label and a reason of 10-200 characters'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:alert-rearm', 0));
    IF (SELECT count(*) FROM public.system_alerts a WHERE a.source = 'alerts' AND a.context ->> 'kind' = 'alert_rearmed'
        AND a.created_at > now() - interval '1 hour') >= {REARMS_PER_HOUR} THEN
        RAISE EXCEPTION 'system_alert_rearm: at most {REARMS_PER_HOUR} re-arms an hour' USING ERRCODE = 'check_violation';
    END IF;
    SELECT a.context ->> 'kind' INTO v_kind FROM public.system_alerts a
    WHERE a.id = p_alert AND a.notified_at IS NULL
      AND COALESCE((a.context ->> 'delivery_attempts')::int, 0) >= {ALERT_MAX_ATTEMPTS}
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'system_alert_rearm: only an undelivered alert whose delivery was given up'
            USING ERRCODE = 'check_violation';
    END IF;
    UPDATE public.system_alerts SET context = (context - 'delivery_attempted_at')
        || jsonb_build_object('delivery_attempts', 0,
                              'rearmed_count', COALESCE((context ->> 'rearmed_count')::int, 0) + 1)
    WHERE id = p_alert;
    {_ALERT_INSERT.format(source="'alerts'", severity="'warning'", code="'rearmed'",
                          context="jsonb_build_object('kind', 'alert_rearmed', 'rearmed_alert_id', p_alert::text, "
                                  "'rearmed_kind', v_kind, 'operator', p_operator, 'reason', p_reason)")}
    RETURN v_id;
END $$
"""

_PRIVATE = ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
            "hyperchat_paymonitor", "hyperchat_alertdelivery", "hyperchat_payrecovery")
READINESS_SQL = f"""
CREATE FUNCTION {READINESS} RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
DECLARE
    problems text[] := '{{}}';
    f text;
    t text;
    r text;
    last record;
BEGIN
    FOREACH f IN ARRAY ARRAY[{", ".join(f"'{d}'" for d in DEFINERS)}] LOOP
        IF to_regprocedure(f) IS NULL OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_proc p WHERE p.oid = to_regprocedure(f)
                                                     AND p.prosecdef AND p.proowner = '{OWNER}'::regrole) THEN
            problems := problems || ('definer:' || f);
        END IF;
    END LOOP;
    FOREACH t IN ARRAY ARRAY['realtime_outbox.realtime_outbox_state_guard', 'jobs.jobs_state_guard',
                             'donations.donations_audio_guard'] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_trigger g JOIN pg_catalog.pg_class c ON c.oid = g.tgrelid
                       JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                       WHERE n.nspname = 'public' AND c.relname || '.' || g.tgname = t AND g.tgenabled = 'O') THEN
            problems := problems || ('trigger:' || t);
        END IF;
    END LOOP;
    FOREACH r IN ARRAY ARRAY[{", ".join(f"'{x}'" for x in _PRIVATE)}, 'public'] LOOP
        FOREACH t IN ARRAY ARRAY['public.realtime_outbox', 'public.jobs', 'public.system_alerts',
                                 'public.payment_monitor_runs'] LOOP
            IF has_table_privilege(r, t, 'INSERT') OR has_table_privilege(r, t, 'UPDATE')
               OR has_table_privilege(r, t, 'DELETE') OR has_table_privilege(r, t, 'TRUNCATE') THEN
                problems := problems || ('write:' || r || ':' || t);
            END IF;
        END LOOP;
        IF has_any_column_privilege(r, 'public.system_alerts', 'INSERT, UPDATE')
           OR has_table_privilege(r, 'public.moderation_actions', 'UPDATE')
           OR has_table_privilege(r, 'public.moderation_actions', 'DELETE')
           OR has_sequence_privilege(r, 'public.realtime_outbox_id_seq', 'USAGE, UPDATE')
           OR (r NOT IN ('hyperchat_app', 'hyperchat_worker')
               AND (has_any_column_privilege(r, 'public.realtime_outbox', 'INSERT, UPDATE')
                    OR has_any_column_privilege(r, 'public.jobs', 'INSERT, UPDATE')))
           OR (r = 'hyperchat_paymonitor' AND (has_any_column_privilege(r, 'public.donations', 'INSERT, UPDATE')
                                              OR has_table_privilege(r, 'public.donations', 'DELETE'))) THEN
            problems := problems || ('write:' || r);
        END IF;
    END LOOP;
    IF EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.severity = 'critical' AND a.notified_at IS NULL
               AND a.created_at < now() - interval '{UNDELIVERED_MINUTES} minutes') THEN
        problems := problems || 'alerts_undelivered'::text;  -- nobody was told: delivery is not running or gave up
    END IF;
    SELECT m.ok, m.finished_at INTO last FROM public.payment_monitor_runs m ORDER BY m.id DESC LIMIT 1;
    IF NOT FOUND THEN
        problems := problems || 'monitor_missing'::text;
    ELSIF NOT last.ok THEN
        problems := problems || 'monitor_failing'::text;
    ELSIF last.finished_at < now() - interval '{MONITOR_FRESH_MINUTES} minutes' THEN
        problems := problems || 'monitor_stale'::text;
    END IF;
    RETURN jsonb_build_object('ready', cardinality(problems) = 0, 'problems', to_jsonb(problems));
END $$
"""


def upgrade() -> None:
    # ── the monitor's run record (0007's default privileges are revoked below) ──
    op.execute("""
        CREATE TABLE public.payment_monitor_runs (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            finished_at timestamptz NOT NULL DEFAULT now(),
            ok boolean NOT NULL,
            checked integer NOT NULL CHECK (checked >= 0),
            alerted integer NOT NULL CHECK (alerted >= 0),
            error text CHECK (error ~ '^[a-z0-9_]{1,64}$'),
            CONSTRAINT payment_monitor_runs_error_iff_failed CHECK (ok = (error IS NULL))
        )
    """)

    # ── state guards (not definers: current_user is the owner inside the definers and 0053's) ──
    op.execute(OUTBOX_GUARD_SQL)
    op.execute(JOBS_GUARD_SQL)
    op.execute(AUDIO_GUARD_SQL)
    # the existing updated_at triggers are re-created so this text states every trigger on the newly scoped tables
    op.execute("DROP TRIGGER realtime_outbox_set_updated_at ON public.realtime_outbox")
    op.execute("CREATE TRIGGER realtime_outbox_set_updated_at BEFORE UPDATE ON public.realtime_outbox "
               "FOR EACH ROW EXECUTE FUNCTION public.set_updated_at()")
    op.execute("CREATE TRIGGER realtime_outbox_state_guard BEFORE UPDATE ON public.realtime_outbox "
               "FOR EACH ROW EXECUTE FUNCTION public.realtime_outbox_state_guard()")
    op.execute("DROP TRIGGER jobs_set_updated_at ON public.jobs")
    op.execute("CREATE TRIGGER jobs_set_updated_at BEFORE UPDATE ON public.jobs "
               "FOR EACH ROW EXECUTE FUNCTION public.set_updated_at()")
    op.execute("CREATE TRIGGER jobs_state_guard BEFORE UPDATE ON public.jobs "
               "FOR EACH ROW EXECUTE FUNCTION public.jobs_state_guard()")
    op.execute("CREATE TRIGGER donations_audio_guard BEFORE UPDATE ON public.donations "
               "FOR EACH ROW EXECUTE FUNCTION public.donations_audio_guard()")

    # ── the writers ──
    for sql in (EMIT_SQL, ENQUEUE_SQL, RECORD_SQL, CLAIM_SQL, DELIVERED_SQL, OUTBOX_PURGE_SQL, JOBS_PURGE_SQL,
                REPLAY_SQL, MONITOR_ALERT_SQL, HEARTBEAT_SQL, READINESS_SQL, REARM_SQL):
        op.execute(sql)

    # ── privileges: every touched table revoked from everyone first, then granted exactly ──
    for table in ("realtime_outbox", "jobs", "system_alerts", "payment_monitor_runs"):
        op.execute(f"REVOKE ALL ON public.{table} FROM {EVERYONE}")
    op.execute(f"REVOKE ALL ON SEQUENCE public.realtime_outbox_id_seq FROM {EVERYONE}")
    op.execute(f"REVOKE ALL ON SEQUENCE public.payment_monitor_runs_id_seq FROM {EVERYONE}")
    op.execute(f"GRANT SELECT ON public.realtime_outbox TO {RUNTIME}, hyperchat_readonly")
    op.execute(f"GRANT UPDATE ({', '.join(OUTBOX_STATE)}) ON public.realtime_outbox TO {RUNTIME}")
    op.execute(f"GRANT SELECT ON public.jobs TO {RUNTIME}, hyperchat_readonly")
    op.execute(f"GRANT UPDATE ({', '.join(JOB_STATE)}) ON public.jobs TO {RUNTIME}")
    op.execute(f"GRANT SELECT ON public.system_alerts TO {RUNTIME}, hyperchat_readonly")
    op.execute("GRANT SELECT ON public.payment_monitor_runs TO hyperchat_readonly")
    # the replay rate counts moderation_actions: append-only for the runtime roles (nothing updates or deletes it)
    op.execute(f"REVOKE UPDATE, DELETE ON public.moderation_actions FROM {RUNTIME}")
    op.execute(f"GRANT SELECT ({', '.join(MONITOR_COLUMNS)}) ON public.donations TO hyperchat_paymonitor")
    op.execute("GRANT USAGE ON SCHEMA public TO hyperchat_paymonitor")
    op.execute("GRANT USAGE ON SCHEMA public TO hyperchat_alertdelivery")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(DEFINERS + GUARDS + OWNER_FUNCTIONS)} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {EMIT}, {ENQUEUE}, {RECORD}, {OUTBOX_PURGE}, {JOBS_PURGE}, {REPLAY} "
               f"TO {RUNTIME}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {CLAIM}, {DELIVERED} TO hyperchat_alertdelivery")
    op.execute(f"GRANT EXECUTE ON FUNCTION {MONITOR_ALERT}, {HEARTBEAT} TO hyperchat_paymonitor")
    op.execute(f"GRANT EXECUTE ON FUNCTION {READINESS} TO hyperchat_app, hyperchat_readonly")
    # everything but the monitor's first run must be in place before this revision is recorded
    op.execute(f"""
        DO $$
        DECLARE
            p text[];
        BEGIN
            SELECT array_agg(x) INTO p FROM jsonb_array_elements_text({READINESS} -> 'problems') AS x
            WHERE x NOT LIKE 'monitor_%' AND x <> 'alerts_undelivered';  -- runtime state, not structure
            IF p IS NOT NULL THEN
                RAISE EXCEPTION '0054 stopped: %', array_to_string(p, ', ');
            END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {', '.join(DEFINERS + OWNER_FUNCTIONS)}")
    op.execute("DROP TRIGGER donations_audio_guard ON public.donations")
    op.execute("DROP TRIGGER jobs_state_guard ON public.jobs")
    op.execute("DROP TRIGGER realtime_outbox_state_guard ON public.realtime_outbox")
    op.execute(f"DROP FUNCTION {', '.join(GUARDS)}")
    op.execute("DROP TABLE public.payment_monitor_runs")
    op.execute(f"REVOKE SELECT ({', '.join(MONITOR_COLUMNS)}) ON public.donations FROM hyperchat_paymonitor")
    op.execute("REVOKE USAGE ON SCHEMA public FROM hyperchat_paymonitor, hyperchat_alertdelivery")
    # 0007's grants (column grants go with the table-level revoke)
    for table in ("realtime_outbox", "jobs", "system_alerts"):
        op.execute(f"REVOKE ALL ON public.{table} FROM {RUNTIME}")
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO {RUNTIME}")
    op.execute(f"GRANT USAGE, SELECT ON SEQUENCE public.realtime_outbox_id_seq TO {RUNTIME}")
    op.execute(f"GRANT UPDATE, DELETE ON public.moderation_actions TO {RUNTIME}")
