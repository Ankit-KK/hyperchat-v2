"""Stored delivery for three transactional emails: creator activated, Partner application received, application decided
(Q-70, Q-74; owner approval 2026-12-15 with additions). Draft: deployment and production email need their own go.

Revision ID: 0112
Revises: 0111  (TEMPORARY down_revision 0099: 0100-0111 are not on main yet; the real parent is set once, at its turn)

* email_deliveries: one row per email. Ids, codes and times only: no address, name or text. message_hash is a keyed
  hash of the whole message, kept only while the row is unfinished.
* email_delivery_state: one row. start_at (this migration's time: an earlier activation or decision never sends an
  email) and the channel's shared wait.
* Nothing is added to an activation or a decision: email_delivery_collect() reads the event rows they already write
  (creator_status_events 0020, agency_application_events 0062). It compares events with rows and keeps no position, so
  an event whose transaction commits late is still found.
* States: waiting, sending; final: sent, superseded (no longer true), failed (the provider refused it), expired (never
  accepted within 7 days), unknown (it may have arrived). A row with an unclear try can only end as sent or unknown.
* An unclear try (no answer, a provider error, a worker that stopped) is repeated only with the same idempotency key
  (the row id) and the same message_hash, and only within 23 hours of the first unclear try: the provider keeps a key
  for 24 hours. If that cannot be shown there is no further try.
* A channel fault (key, sending domain, quota, rate) is nobody's message: every row waits, then one is tried.

hyperchat_app (the API and the worker) reads both tables and changes them only through collect, claim, settle and
request_receipt. email_delivery_restart() is the owner's, after a restore or a return from an older release.

Downgrade refuses (changing nothing) while a delivery exists: without the record the next upgrade could send twice.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0112"
down_revision = "0099"  # TEMPORARY: 0111 at its turn (see above)
branch_labels = None
depends_on = None


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem[:13]}_for_0112", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ROLES = _load(pathlib.Path(__file__).resolve().parents[1] / "runtime_roles.py")
SEC = "SECURITY DEFINER SET search_path = pg_catalog, pg_temp"
DELIVERIES, STATE = "public.email_deliveries", "public.email_delivery_state"
COLLECT = "public.email_delivery_collect()"
CLAIM = "public.email_delivery_claim(uuid, text)"
SETTLE = "public.email_delivery_settle(uuid, integer, text, text, text)"
RECEIPT = "public.email_delivery_request_receipt(text)"
RESTART = "public.email_delivery_restart()"
WAIT = "public.email_delivery_wait(integer)"
IS_TRUE = "public.email_delivery_is_true(text, uuid, text)"
FINISH = "public.email_delivery_finish(uuid, text, text)"
APP_FUNCTIONS = (COLLECT, CLAIM, SETTLE, RECEIPT)
FUNCTIONS = APP_FUNCTIONS + (RESTART, FINISH, IS_TRUE, WAIT)

TABLES_SQL = f"""
    CREATE TABLE {DELIVERIES} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),  -- also the provider's idempotency key
        kind text NOT NULL CHECK (kind IN ('creator_activated', 'application_received', 'application_decided')),
        subject_id uuid NOT NULL,  -- the creator or the application
        event_id uuid UNIQUE,  -- the event it reports; a receipt has none
        status_shown text NOT NULL,
        as_of timestamptz NOT NULL,
        state text NOT NULL DEFAULT 'waiting'
            CHECK (state IN ('waiting', 'sending', 'sent', 'superseded', 'failed', 'expired', 'unknown')),
        tries integer NOT NULL DEFAULT 0 CHECK (tries >= 0),
        next_try_at timestamptz NOT NULL DEFAULT now(),
        claimed_at timestamptz,
        first_unclear_at timestamptz,
        message_hash text CHECK (message_hash ~ '^[0-9a-f]{{64}}$'),
        reason text CHECK (reason ~ '^[a-z0-9_]{{1,40}}$'),
        provider_message_id text CHECK (provider_message_id ~ '^[A-Za-z0-9._-]{{1,100}}$'),
        created_at timestamptz NOT NULL DEFAULT now(),
        finished_at timestamptz,
        CHECK (CASE kind WHEN 'creator_activated' THEN status_shown = 'active'
                         WHEN 'application_decided' THEN status_shown IN ('approved', 'rejected')
                         ELSE status_shown IN ('submitted', 'approved', 'rejected') END),
        CHECK ((kind = 'application_received') = (event_id IS NULL)),
        CHECK ((state IN ('waiting', 'sending')) = (finished_at IS NULL)),
        CHECK (state <> 'sending' OR claimed_at IS NOT NULL),
        CHECK (state <> 'sent' OR tries > 0),
        CHECK (first_unclear_at IS NULL OR state NOT IN ('superseded', 'failed', 'expired'))
    );
    CREATE UNIQUE INDEX email_deliveries_one_activation ON {DELIVERIES} (subject_id) WHERE kind = 'creator_activated';
    CREATE UNIQUE INDEX email_deliveries_one_open_receipt ON {DELIVERIES} (subject_id, status_shown)
        WHERE kind = 'application_received' AND state IN ('waiting', 'sending');
    CREATE INDEX email_deliveries_due_idx ON {DELIVERIES} (next_try_at) WHERE state IN ('waiting', 'sending');
    CREATE INDEX email_deliveries_list_idx ON {DELIVERIES} (state, created_at DESC);
    CREATE TABLE {STATE} (
        singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
        start_at timestamptz NOT NULL DEFAULT now(),
        channel_failures integer NOT NULL DEFAULT 0 CHECK (channel_failures >= 0),
        channel_next_try_at timestamptz
    );
    INSERT INTO {STATE} DEFAULT VALUES
"""

WAIT_SQL = """
    CREATE FUNCTION public.email_delivery_wait(p_tries integer) RETURNS interval LANGUAGE sql IMMUTABLE
    SET search_path = pg_catalog, pg_temp AS $$
        SELECT CASE WHEN p_tries <= 1 THEN interval '1 minute' WHEN p_tries = 2 THEN interval '5 minutes'
                    WHEN p_tries = 3 THEN interval '30 minutes' WHEN p_tries = 4 THEN interval '2 hours'
                    ELSE interval '6 hours' END
    $$
"""

# what the email would say is still so: the creator is active and has an owner; the application is the newest of its
# address and has the recorded status
IS_TRUE_SQL = f"""
    CREATE FUNCTION public.email_delivery_is_true(p_kind text, p_subject uuid, p_status text) RETURNS boolean
    LANGUAGE sql {SEC} AS $$
        SELECT CASE WHEN p_kind = 'creator_activated' THEN EXISTS (
                SELECT 1 FROM public.streamers s JOIN public.users u ON u.id = s.user_id
                WHERE s.id = p_subject AND s.status = 'active' AND u.is_active)
            ELSE EXISTS (
                SELECT 1 FROM public.agency_applications a
                WHERE a.id = p_subject AND a.review_status = p_status AND NOT EXISTS (
                    SELECT 1 FROM public.agency_applications n WHERE n.contact_email = a.contact_email
                    AND (n.created_at > a.created_at OR (n.created_at = a.created_at AND n.id < a.id)))) END
    $$
"""

# the only writer of a final state: after an unclear try the email may have arrived, so nothing but 'sent' or 'unknown'
FINISH_SQL = f"""
    CREATE FUNCTION public.email_delivery_finish(p_id uuid, p_state text, p_reason text) RETURNS text
    LANGUAGE sql {SEC} AS $$
        UPDATE {DELIVERIES} d SET finished_at = pg_catalog.now(), message_hash = NULL, reason = p_reason,
            state = CASE WHEN p_state <> 'sent' AND d.first_unclear_at IS NOT NULL THEN 'unknown' ELSE p_state END
        WHERE d.id = p_id AND d.finished_at IS NULL RETURNING d.state
    $$
"""

COLLECT_SQL = f"""
    CREATE FUNCTION public.email_delivery_collect() RETURNS integer LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_start timestamptz; v_activated integer; v_decided integer;
    BEGIN
        SELECT s.start_at INTO STRICT v_start FROM {STATE} s;
        INSERT INTO {DELIVERIES} (kind, subject_id, event_id, status_shown, as_of)
        SELECT 'creator_activated', e.streamer_id, e.id, 'active', e.created_at FROM public.creator_status_events e
        WHERE e.action = 'activate' AND e.created_at >= v_start
          AND NOT EXISTS (SELECT 1 FROM {DELIVERIES} d WHERE d.kind = 'creator_activated' AND d.subject_id = e.streamer_id)
        ORDER BY e.created_at, e.id ON CONFLICT DO NOTHING;
        GET DIAGNOSTICS v_activated = ROW_COUNT;
        INSERT INTO {DELIVERIES} (kind, subject_id, event_id, status_shown, as_of)
        SELECT 'application_decided', e.application_id, e.id,
               CASE e.action WHEN 'approve' THEN 'approved' ELSE 'rejected' END, e.created_at
        FROM public.agency_application_events e
        WHERE e.action IN ('approve', 'reject') AND e.created_at >= v_start
          AND NOT EXISTS (SELECT 1 FROM {DELIVERIES} d WHERE d.event_id = e.id)
        ORDER BY e.created_at, e.id ON CONFLICT DO NOTHING;
        GET DIAGNOSTICS v_decided = ROW_COUNT;
        -- a worker that stopped between the claim and the answer: that try is unclear from its claim on
        UPDATE {DELIVERIES} d SET state = 'waiting', reason = 'worker_stopped', next_try_at = pg_catalog.now(),
            first_unclear_at = COALESCE(d.first_unclear_at, d.claimed_at)
        WHERE d.state = 'sending' AND d.claimed_at < pg_catalog.now() - interval '10 minutes';
        -- also while email is disabled, so switching it on never sends old messages. Locked first: another worker may
        -- be claiming the row, and the lock checks 'waiting' again; a row it holds is left to it
        PERFORM public.email_delivery_finish(d.id, 'unknown', 'key_window_over') FROM (
            SELECT x.id FROM {DELIVERIES} x WHERE x.state = 'waiting'
            AND x.first_unclear_at <= pg_catalog.now() - interval '23 hours' FOR UPDATE SKIP LOCKED) d;
        PERFORM public.email_delivery_finish(d.id, 'expired', 'too_old') FROM (
            SELECT x.id FROM {DELIVERIES} x WHERE x.state = 'waiting'
            AND x.as_of <= pg_catalog.now() - interval '7 days' FOR UPDATE SKIP LOCKED) d;
        RETURN v_activated + v_decided;
    END $$
"""

# every rule is checked here, right before the call to the provider, and the try is stored before that call
CLAIM_SQL = f"""
    CREATE FUNCTION public.email_delivery_claim(p_id uuid, p_message_hash text, OUT o_result text, OUT o_try integer)
    LANGUAGE plpgsql {SEC} AS $$
    DECLARE d {DELIVERIES}%ROWTYPE; s {STATE}%ROWTYPE;
    BEGIN
        SELECT * INTO STRICT s FROM {STATE} FOR UPDATE;  -- one claim at a time
        SELECT * INTO d FROM {DELIVERIES} x WHERE x.id = p_id FOR UPDATE;
        IF NOT FOUND OR d.state <> 'waiting' OR d.next_try_at > pg_catalog.now() THEN
            o_result := 'not_due';
        ELSIF d.first_unclear_at <= pg_catalog.now() - interval '23 hours' THEN
            o_result := public.email_delivery_finish(p_id, 'unknown', 'key_window_over');
        ELSIF d.as_of <= pg_catalog.now() - interval '7 days' THEN
            o_result := public.email_delivery_finish(p_id, 'expired', 'too_old');
        ELSIF NOT public.email_delivery_is_true(d.kind, d.subject_id, d.status_shown) THEN
            o_result := public.email_delivery_finish(p_id, 'superseded', 'no_longer_true');
        ELSIF d.tries > 0 AND (d.message_hash IS NULL OR d.message_hash IS DISTINCT FROM p_message_hash) THEN
            -- another address or text under a used key, or no proof that it is the same
            o_result := public.email_delivery_finish(p_id, 'failed', 'message_changed');
        ELSIF s.channel_next_try_at > pg_catalog.now() THEN
            o_result := 'paused';
        ELSE
            IF s.channel_failures > 0 THEN  -- this is the one try; the others wait for its answer
                UPDATE {STATE} SET channel_next_try_at = pg_catalog.now() + public.email_delivery_wait(s.channel_failures);
            END IF;
            UPDATE {DELIVERIES} x SET state = 'sending', tries = x.tries + 1, claimed_at = pg_catalog.now(),
                message_hash = p_message_hash WHERE x.id = p_id RETURNING x.tries INTO o_try;
            o_result := 'claimed';
        END IF;
    END $$
"""

SETTLE_SQL = f"""
    CREATE FUNCTION public.email_delivery_settle(p_id uuid, p_try integer, p_result text, p_reason text,
                                                 p_message_id text) RETURNS text LANGUAGE plpgsql {SEC} AS $$
    DECLARE d {DELIVERIES}%ROWTYPE; s {STATE}%ROWTYPE;
    BEGIN
        IF p_result IS NULL OR p_result NOT IN ('accepted', 'refused', 'channel', 'unclear', 'conflict') THEN
            RAISE EXCEPTION 'email_delivery_settle: unknown result' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        SELECT * INTO STRICT s FROM {STATE} FOR UPDATE;  -- the same order as the claim
        SELECT * INTO d FROM {DELIVERIES} x WHERE x.id = p_id FOR UPDATE;
        IF NOT FOUND OR d.state <> 'sending' OR d.tries IS DISTINCT FROM p_try THEN
            RETURN 'stale';  -- an answer to a try that was given up meanwhile
        END IF;
        IF p_result = 'accepted' OR (p_result = 'refused' AND p_reason ~ '^http_') THEN  -- the channel answered
            UPDATE {STATE} SET channel_failures = 0, channel_next_try_at = NULL WHERE channel_failures > 0;
        END IF;
        IF p_result = 'accepted' THEN
            UPDATE {DELIVERIES} x SET provider_message_id = p_message_id WHERE x.id = p_id;
            RETURN public.email_delivery_finish(p_id, 'sent', NULL);
        ELSIF p_result = 'refused' THEN
            RETURN public.email_delivery_finish(p_id, 'failed', p_reason);
        ELSIF p_result = 'conflict' THEN  -- the provider knows this key with another message
            RETURN public.email_delivery_finish(p_id, 'unknown', p_reason);
        ELSIF p_result = 'unclear' THEN
            UPDATE {DELIVERIES} x SET state = 'waiting', reason = p_reason,
                first_unclear_at = COALESCE(x.first_unclear_at, x.claimed_at),
                next_try_at = pg_catalog.now() + public.email_delivery_wait(x.tries) WHERE x.id = p_id;
            RETURN 'waiting';
        END IF;
        UPDATE {STATE} SET channel_failures = s.channel_failures + 1,
            channel_next_try_at = pg_catalog.now() + public.email_delivery_wait(s.channel_failures + 1);
        UPDATE {DELIVERIES} x SET state = 'waiting', reason = p_reason,
            next_try_at = pg_catalog.now() + public.email_delivery_wait(s.channel_failures + 1) WHERE x.id = p_id;
        RETURN 'waiting';
    END $$
"""

# the form asks after its answer and after its limits; what exists for the address is only ever told to the address
RECEIPT_SQL = f"""
    CREATE FUNCTION public.email_delivery_request_receipt(p_email text) RETURNS void LANGUAGE sql {SEC} AS $$
        INSERT INTO {DELIVERIES} (kind, subject_id, status_shown, as_of)
        SELECT 'application_received', a.id, a.review_status, pg_catalog.now() FROM public.agency_applications a
        WHERE a.contact_email = p_email ORDER BY a.created_at DESC, a.id LIMIT 1
        ON CONFLICT DO NOTHING
    $$
"""

RESTART_SQL = f"""
    CREATE FUNCTION public.email_delivery_restart() RETURNS integer LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_n integer;
    BEGIN
        UPDATE {STATE} SET start_at = pg_catalog.clock_timestamp(), channel_failures = 0, channel_next_try_at = NULL;
        SELECT count(public.email_delivery_finish(d.id, 'unknown', 'restarted')) INTO v_n FROM {DELIVERIES} d
        WHERE d.finished_at IS NULL;
        RETURN v_n;
    END $$
"""


def upgrade() -> None:
    op.execute(TABLES_SQL)
    for sql in (WAIT_SQL, IS_TRUE_SQL, FINISH_SQL, COLLECT_SQL, CLAIM_SQL, SETTLE_SQL, RECEIPT_SQL, RESTART_SQL):
        op.execute(sql)
    for table in (DELIVERIES, STATE):
        op.execute(f"REVOKE ALL ON {table} FROM {ROLES.everyone()}")
        op.execute(f"GRANT SELECT ON {table} TO hyperchat_app, hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(FUNCTIONS)} FROM {ROLES.everyone()}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(APP_FUNCTIONS)} TO hyperchat_app")


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {DELIVERIES}) THEN
                RAISE EXCEPTION 'downgrade of 0112 stopped: email deliveries are recorded (nothing was changed); '
                                'the operational rollback is a restore';
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {', '.join(FUNCTIONS)}")
    op.execute(f"DROP TABLE {DELIVERIES}, {STATE}")
