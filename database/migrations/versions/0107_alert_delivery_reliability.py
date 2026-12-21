"""ALERT-1: an operator alert is never lost because the Discord channel was wrong or down (docs/alerting.md).

Revision ID: 0107
Revises: 0106
Create Date: 2026-12-15

Before: an alert had its own budget (0054: five tries in about 7.5 minutes, one try for a 4xx), so every alert raised
while the channel was broken was given up. From here the CHANNEL carries the fault (alert_delivery_state, at most
one row: empty until the first claim or result creates it, so the migration itself writes no row there):

  * a failed send starts one shared wait (p_base_seconds * 2^n, at most 15 minutes); while it runs nothing is tried,
    and after it one alert is (critical first, then the least tried, then the oldest);
  * no Discord answer ends an alert. Only after 7 days of a failing channel (or of its own failed tries):
      critical      -> delivery_state needs_manual_resolution: still open, still fails payment_launch_readiness, and
                       still announced on its own once delivery works (delivery_announced_at). notified_at stays NULL:
                       only system_alert_acknowledge, the owner's recorded action, ends it;
      not critical  -> delivery_state expired: never sent again, still listed and undelivered;
  * every waiting critical alert is sent on its own. Two or more NON-critical alerts of a kind that waited over 10
    minutes go into one summary (system_alert_claim_batch), which the database refuses for a critical alert;
  * an outage of 5 minutes or more is reported once, after the first accepted message.

Alerts 0054 had already given up become given_up_before_upgrade: not sent again (Q-57), still listed, still counted.

system_alert_delivery_status is the one rule for where an alert's delivery stands (pending_delivery, scheduled_retry,
delivered, manual_resolution_required, manually_resolved): the claim, the 7-day step, the acknowledgement, readiness and
the admin list all read it, and alert_next_attempt_at is both the time the claim waits for and the one the screen shows.
Every key is in context under the delivery_ prefix, which system_alert_record refuses from any runtime role.

system_alert_claim and system_alert_delivered keep their signatures, so the delivery process of an earlier release works
on them and stops losing alerts too (it sends a backlog one by one). Acknowledging an alert changes only its delivery
record, never a refund case or a hold; payment_launch_readiness returns the number as alerts_acknowledged.
"""

import importlib.util
import pathlib
import types

from alembic import op

revision = "0107"
down_revision = "0106"
branch_labels = None
depends_on = None


def _load(path: pathlib.Path) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem[:13]}_for_0107", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _once(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        raise RuntimeError(f"0107: expected exactly one {old[:60]!r}")
    return text.replace(old, new)


_HERE = pathlib.Path(__file__).parent
_M54 = _load(next(_HERE.glob("0054_*.py")))
_M88 = _load(next(_HERE.glob("0088_*.py")))
EVERYONE = _load(_HERE.parent / "runtime_roles.py").everyone()
SP = "SET search_path = pg_catalog, pg_temp"
SEC = f"SECURITY DEFINER {SP}"
INVALID = "USING ERRCODE = 'invalid_parameter_value'"

MAX_WAIT_SECONDS = 900       # the shared wait's ceiling: about 100 tries a day however many alerts wait
MAX_DISCORD_WAIT = 3600
WINDOW = "interval '7 days'"  # owner 2026-12-15
BATCH_AFTER = "interval '10 minutes'"
BATCH_LIMIT = 1000
OUTAGE_NOTICE = "interval '5 minutes'"

CLAIM, DELIVERED, REARM, READINESS = _M54.CLAIM, _M54.DELIVERED, _M54.REARM, _M54.READINESS
STATUS_FN = "public.system_alert_delivery_status(timestamptz, jsonb)"
NEXT_ATTEMPT = "public.alert_next_attempt_at()"
CHANNEL_WAIT = "public.system_alert_channel_wait(double precision)"
CHANNEL = "public.alert_channel_result(boolean, text)"
CLAIM_BATCH = "public.system_alert_claim_batch()"
BATCH_DELIVERED = "public.system_alert_batch_delivered(uuid[], text, text)"
ACKNOWLEDGE = "public.system_alert_acknowledge(uuid, text, text)"
HEALTH = "public.alert_delivery_health()"
NEW_FUNCTIONS = (STATUS_FN, NEXT_ATTEMPT, CHANNEL_WAIT, CHANNEL, CLAIM_BATCH, BATCH_DELIVERED, ACKNOWLEDGE, HEALTH)

# An alert still to be sent: a waiting one, or a critical one past its window that nobody was told about yet.
STATUS = "public.system_alert_delivery_status(a.notified_at, a.context)"
OPEN = f"a.notified_at IS NULL AND {STATUS} IN ('pending_delivery', 'scheduled_retry')"
SENDABLE = f"""a.notified_at IS NULL AND ({STATUS} IN ('pending_delivery', 'scheduled_retry')
      OR ({STATUS} = 'manual_resolution_required' AND a.context ->> 'delivery_state' = 'needs_manual_resolution'
          AND NOT a.context ? 'delivery_announced_at'))"""

# The one rule. Whatever the system will not send by itself any more needs a person, whatever the reason it ended.
STATUS_SQL = f"""
CREATE FUNCTION {STATUS_FN.replace("(timestamptz, jsonb)", "(p_notified_at timestamptz, p_context jsonb)")}
RETURNS text LANGUAGE sql IMMUTABLE {SP} AS $$
    SELECT CASE WHEN p_notified_at IS NOT NULL THEN 'delivered'
                WHEN p_context ? 'delivery_acknowledged_at' THEN 'manually_resolved'
                WHEN p_context ? 'delivery_state' OR NOT COALESCE(p_context ? 'kind', false)
                    THEN 'manual_resolution_required'
                WHEN p_context ? 'delivery_error' THEN 'scheduled_retry'
                ELSE 'pending_delivery' END
$$
"""

# When the next send may happen: now, or the end of the shared wait or of the wait Discord asked for.
NEXT_ATTEMPT_SQL = f"""
CREATE FUNCTION {NEXT_ATTEMPT} RETURNS timestamptz LANGUAGE sql STABLE {SEC} AS $$
    SELECT GREATEST(now(), s.not_before, CASE WHEN s.failures > 0 THEN s.last_failure_at + make_interval(secs =>
        LEAST({MAX_WAIT_SECONDS}, s.retry_base_seconds * power(2, LEAST(s.failures, 20) - 1))) END)
    FROM (VALUES (1)) one LEFT JOIN public.alert_delivery_state s ON true
$$
"""

# Discord's own wait (a 429), after the failed send was recorded; at most an hour
CHANNEL_WAIT_SQL = f"""
CREATE FUNCTION {CHANNEL_WAIT.replace("(double", "(p_seconds double")} RETURNS void LANGUAGE sql {SEC} AS $$
    UPDATE public.alert_delivery_state
    SET not_before = clock_timestamp() + make_interval(secs => LEAST({MAX_DISCORD_WAIT}, GREATEST(p_seconds, 0)))
    WHERE failures > 0
$$
"""

STATE_TABLE = """
    CREATE TABLE public.alert_delivery_state (
        id boolean PRIMARY KEY DEFAULT true CHECK (id),
        failing_since timestamptz,
        failures integer NOT NULL DEFAULT 0 CHECK (failures >= 0),
        last_failure_at timestamptz,
        retry_base_seconds double precision NOT NULL DEFAULT 30 CHECK (retry_base_seconds >= 0),
        not_before timestamptz,
        last_error text CHECK (last_error ~ '^[a-z0-9_]{1,64}$'),
        last_success_at timestamptz,
        last_active_at timestamptz,
        outage_since timestamptz,
        outage_until timestamptz,
        CONSTRAINT alert_delivery_state_failing CHECK ((failing_since IS NULL) = (failures = 0)),
        CONSTRAINT alert_delivery_state_outage CHECK ((outage_since IS NULL) = (outage_until IS NULL))
    )
"""

# The one row, created on first use. NOT EXISTS first: ON CONFLICT alone would wait for a process that is sending.
FIRST_USE = """INSERT INTO public.alert_delivery_state (id)
        SELECT true WHERE NOT EXISTS (SELECT 1 FROM public.alert_delivery_state) ON CONFLICT DO NOTHING;"""

# What a new start would overwrite goes to delivery_history first: an alert's delivery record is never lost.
HISTORY = """jsonb_build_object('delivery_history', COALESCE(context -> 'delivery_history', '[]')
            || jsonb_build_array((SELECT jsonb_object_agg(e.key, e.value) FROM jsonb_each(context) e
                                  WHERE starts_with(e.key, 'delivery_') AND e.key <> 'delivery_history')))"""

# The one place a send's result reaches the channel state. Owner only: called by the two definers below.
CHANNEL_SQL = f"""
CREATE FUNCTION {CHANNEL.replace("(boolean, text)", "(p_ok boolean, p_reason text)")}
RETURNS void LANGUAGE plpgsql {SP} AS $$
DECLARE
    v_since timestamptz;
BEGIN
    {FIRST_USE}
    IF p_ok THEN
        UPDATE public.alert_delivery_state SET
            outage_since = CASE WHEN failing_since <= now() - {OUTAGE_NOTICE} THEN COALESCE(outage_since, failing_since)
                                ELSE outage_since END,
            outage_until = CASE WHEN failing_since <= now() - {OUTAGE_NOTICE} THEN now() ELSE outage_until END,
            failing_since = NULL, failures = 0, not_before = NULL, last_success_at = now();
        RETURN;
    END IF;
    UPDATE public.alert_delivery_state SET failing_since = COALESCE(failing_since, now()), failures = failures + 1,
        last_failure_at = now(), last_error = p_reason
    RETURNING failing_since INTO v_since;
    -- the window runs while the channel fails or the alert itself does: a stopped process alone expires nothing
    UPDATE public.system_alerts a SET context = a.context || jsonb_build_object('delivery_state',
        CASE WHEN a.severity = 'critical' THEN 'needs_manual_resolution' ELSE 'expired' END,
        'delivery_state_at', now())
    WHERE {OPEN}
      AND GREATEST(COALESCE((a.context ->> 'delivery_since')::timestamptz, a.created_at),
                   LEAST(v_since, (a.context ->> 'delivery_first_attempt_at')::timestamptz)) <= now() - {WINDOW};
END $$
"""

CLAIM_SQL = f"""
CREATE FUNCTION {CLAIM.replace("(integer, double precision)", "(p_max integer, p_base_seconds double precision)")}
RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
DECLARE
    v_alert jsonb;
BEGIN
    -- p_max is 0054's budget per alert: accepted from an earlier release, no longer used
    {FIRST_USE}
    PERFORM 1 FROM public.alert_delivery_state FOR UPDATE SKIP LOCKED;
    IF NOT FOUND THEN
        RETURN NULL;  -- another delivery process is sending: one message at a time, never the same one twice
    END IF;
    UPDATE public.alert_delivery_state SET last_active_at = now(), retry_base_seconds = p_base_seconds;
    IF public.alert_next_attempt_at() > now() THEN
        RETURN NULL;
    END IF;
    SELECT to_jsonb(a) INTO v_alert FROM public.system_alerts a
    WHERE {SENDABLE}
    ORDER BY a.severity = 'critical' DESC, COALESCE((a.context ->> 'delivery_attempts')::int, 0), a.created_at, a.id
    LIMIT 1 FOR UPDATE SKIP LOCKED;
    RETURN v_alert;
END $$
"""

_OUTCOME_CHECK = f"""IF COALESCE(p_outcome NOT IN ('sent', 'retryable', 'permanent')
       OR (p_outcome <> 'sent' AND p_reason IS NULL) OR p_reason !~ '^[a-z0-9_]{{{{1,64}}}}$', p_outcome IS NULL) THEN
        RAISE EXCEPTION '{{name}}: an outcome and a reason code' {INVALID};
    END IF;"""

DELIVERED_SQL = f"""
CREATE FUNCTION {DELIVERED.replace("(uuid, text, text)", "(p_id uuid, p_outcome text, p_reason text)")}
RETURNS text LANGUAGE plpgsql {SEC} AS $$
DECLARE
    v public.system_alerts%ROWTYPE;
BEGIN
    {_OUTCOME_CHECK.format(name="system_alert_delivered")}
    PERFORM 1 FROM public.alert_delivery_state FOR UPDATE;
    SELECT * INTO v FROM public.system_alerts a WHERE a.id = p_id AND {SENDABLE} FOR UPDATE;
    IF NOT FOUND THEN
        RETURN NULL;  -- delivered, announced, expired or acknowledged already: never sent or counted again
    END IF;
    v.context := v.context || jsonb_build_object('delivery_attempts',
        COALESCE((v.context ->> 'delivery_attempts')::int, 0) + 1);
    IF p_outcome = 'sent' THEN
        IF p_reason IS NOT NULL THEN
            v.context := v.context || jsonb_build_object('delivery_note', p_reason);
        END IF;
        IF v.context ? 'delivery_state' THEN  -- announced, not resolved: notified_at stays NULL, the item stays open
            UPDATE public.system_alerts x SET context = v.context || jsonb_build_object('delivery_announced_at', now())
            WHERE x.id = p_id;
        ELSE
            UPDATE public.system_alerts x SET notified_at = now(), context = v.context WHERE x.id = p_id;
        END IF;
        PERFORM public.alert_channel_result(true, NULL);
        RETURN 'sent';
    END IF;
    -- 'permanent' (an earlier release's word for a 4xx) is the channel's fault like any other: the alert waits
    UPDATE public.system_alerts x SET context = jsonb_build_object('delivery_first_attempt_at', now()) || v.context
        || jsonb_build_object('delivery_attempted_at', now(), 'delivery_error', p_reason)
    WHERE x.id = p_id;
    PERFORM public.alert_channel_result(false, p_reason);
    RETURN 'retry';
END $$
"""

CLAIM_BATCH_SQL = f"""
CREATE FUNCTION {CLAIM_BATCH} RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
DECLARE
    s public.alert_delivery_state%ROWTYPE;
    v_batch jsonb;
BEGIN
    {FIRST_USE}
    SELECT * INTO s FROM public.alert_delivery_state FOR UPDATE SKIP LOCKED;
    IF NOT FOUND OR s.failures > 0 THEN
        RETURN NULL;  -- only a working channel gets a notice or a summary; system_alert_claim probes a failing one
    END IF;
    IF s.outage_since IS NOT NULL THEN
        RETURN (SELECT jsonb_build_object('type', 'outage', 'since', s.outage_since, 'until', s.outage_until,
            'waiting', count(*) FILTER (WHERE {SENDABLE}),
            'manual', count(*) FILTER (WHERE a.context ->> 'delivery_state' = 'needs_manual_resolution'
                                       AND NOT a.context ? 'delivery_acknowledged_at'),
            'expired', count(*) FILTER (WHERE a.context ->> 'delivery_state' = 'expired'
                                        AND NOT a.context ? 'delivery_acknowledged_at'))
            FROM public.system_alerts a WHERE a.notified_at IS NULL);
    END IF;
    IF EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.severity = 'critical' AND {SENDABLE}) THEN
        RETURN NULL;  -- critical alerts first, each on its own
    END IF;
    WITH waiting AS (
        SELECT a.id, a.created_at, a.context ->> 'kind' AS kind FROM public.system_alerts a
        WHERE a.severity <> 'critical' AND a.created_at <= now() - {BATCH_AFTER} AND {SENDABLE}
    ), chosen AS (
        SELECT w.kind FROM waiting w GROUP BY w.kind HAVING count(*) > 1 ORDER BY min(w.created_at), w.kind LIMIT 1
    ), picked AS (
        SELECT w.* FROM waiting w JOIN chosen c USING (kind) ORDER BY w.created_at, w.id LIMIT {BATCH_LIMIT}
    )
    SELECT jsonb_build_object('type', 'summary', 'kind', min(p.kind), 'ids', jsonb_agg(p.id ORDER BY p.created_at, p.id),
                              'oldest', min(p.created_at), 'newest', max(p.created_at))
    INTO v_batch FROM picked p HAVING count(*) > 0;
    RETURN v_batch;
END $$
"""

BATCH_DELIVERED_SQL = f"""
CREATE FUNCTION {BATCH_DELIVERED.replace("(uuid[], text, text)", "(p_ids uuid[], p_outcome text, p_reason text)")}
RETURNS text LANGUAGE plpgsql {SEC} AS $$
DECLARE
    n bigint;
BEGIN
    {_OUTCOME_CHECK.format(name="system_alert_batch_delivered")}
    IF p_ids IS NULL OR cardinality(p_ids) > {BATCH_LIMIT} THEN
        RAISE EXCEPTION 'system_alert_batch_delivered: the claimed ids (none for an outage notice)' {INVALID};
    END IF;
    PERFORM 1 FROM public.alert_delivery_state FOR UPDATE;
    IF EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.id = ANY(p_ids) AND a.severity = 'critical') THEN
        RAISE EXCEPTION 'system_alert_batch_delivered: a critical alert is only ever sent on its own'
            USING ERRCODE = 'check_violation';
    END IF;
    IF p_outcome <> 'sent' THEN
        UPDATE public.system_alerts a SET context = jsonb_build_object('delivery_first_attempt_at', now()) || a.context
            || jsonb_build_object('delivery_attempts', COALESCE((a.context ->> 'delivery_attempts')::int, 0) + 1,
                                  'delivery_attempted_at', now(), 'delivery_error', p_reason)
        WHERE a.id = ANY(p_ids) AND {SENDABLE};
        PERFORM public.alert_channel_result(false, p_reason);
        RETURN 'retry';
    END IF;
    IF cardinality(p_ids) = 0 THEN
        UPDATE public.alert_delivery_state SET outage_since = NULL, outage_until = NULL;
    ELSE
        UPDATE public.system_alerts a SET notified_at = now(), context = a.context
            || jsonb_build_object('delivery_attempts', COALESCE((a.context ->> 'delivery_attempts')::int, 0) + 1,
                                  'delivery_note', 'summary')
        WHERE a.id = ANY(p_ids) AND {SENDABLE};
        GET DIAGNOSTICS n = ROW_COUNT;
        IF n <> cardinality(p_ids) THEN  -- the claim and this run in one transaction: anything else is a wrong list
            RAISE EXCEPTION 'system_alert_batch_delivered: not the claimed alerts' USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    PERFORM public.alert_channel_result(true, NULL);
    RETURN 'sent';
END $$
"""

ACKNOWLEDGE_SQL = f"""
CREATE FUNCTION {ACKNOWLEDGE.replace("(uuid, text, text)", "(p_alert uuid, p_operator text, p_reason text)")}
RETURNS uuid LANGUAGE plpgsql {SP} AS $$
DECLARE
    v_kind text;
    v_state text;
    v_id uuid;
BEGIN
    IF COALESCE(NOT p_operator ~ '^[a-z0-9_.@-]{{1,64}}$' OR char_length(p_reason) NOT BETWEEN 10 AND 200
                OR p_reason ~ '[[:cntrl:]]', true) THEN
        RAISE EXCEPTION 'system_alert_acknowledge: an operator label and a reason of 10-200 characters' {INVALID};
    END IF;
    SELECT a.context ->> 'kind', a.context ->> 'delivery_state' INTO v_kind, v_state FROM public.system_alerts a
    WHERE a.id = p_alert AND {STATUS} = 'manual_resolution_required'
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'system_alert_acknowledge: only an open alert whose delivery ended'
            USING ERRCODE = 'check_violation';
    END IF;
    UPDATE public.system_alerts SET context = COALESCE(context, '{{}}') || jsonb_build_object(
        'delivery_acknowledged_at', now(), 'delivery_acknowledged_by', p_operator, 'delivery_acknowledged_reason', p_reason) WHERE id = p_alert;
    {_M54._ALERT_INSERT.format(source="'alerts'", severity="'warning'", code="'acknowledged'",
                               context="jsonb_build_object('kind', 'alert_acknowledged', 'acknowledged_alert_id', "
                                       "p_alert::text, 'acknowledged_kind', v_kind, 'acknowledged_state', v_state, "
                                       "'operator', p_operator, 'reason', p_reason)")}
    RETURN v_id;
END $$
"""

# Counts and times only (the admin banner): never an alert's content.
HEALTH_SQL = f"""
CREATE FUNCTION {HEALTH} RETURNS jsonb LANGUAGE sql STABLE {SEC} AS $$
    SELECT jsonb_build_object(
        'failing_since', s.failing_since, 'last_error', CASE WHEN s.failures > 0 THEN s.last_error END,
        'last_success_at', s.last_success_at, 'last_active_at', s.last_active_at,
        'waiting', c.waiting, 'waiting_critical', c.waiting_critical, 'oldest_waiting_at', c.oldest,
        'needs_manual_resolution', c.manual, 'expired', c.expired, 'given_up_before_upgrade', c.given_up,
        'acknowledged', c.acknowledged, 'critical_unsendable', c.critical_unsendable)
    FROM (
        SELECT count(*) FILTER (WHERE x.status IN ('pending_delivery', 'scheduled_retry')) AS waiting,
               count(*) FILTER (WHERE x.status IN ('pending_delivery', 'scheduled_retry')
                                  AND x.severity = 'critical') AS waiting_critical,
               min(x.created_at) FILTER (WHERE x.status IN ('pending_delivery', 'scheduled_retry')) AS oldest,
               count(*) FILTER (WHERE x.status = 'manual_resolution_required'
                                  AND x.state = 'needs_manual_resolution') AS manual,
               count(*) FILTER (WHERE x.status = 'manual_resolution_required' AND x.state = 'expired') AS expired,
               count(*) FILTER (WHERE x.status = 'manual_resolution_required'
                                  AND x.state = 'given_up_before_upgrade') AS given_up,
               count(*) FILTER (WHERE x.status = 'manually_resolved') AS acknowledged,
               -- every critical alert nothing will send any more and nobody resolved, whatever the reason it ended
               -- (the one status rule: also an old row without a kind or with no context at all)
               count(*) FILTER (WHERE x.status = 'manual_resolution_required'
                                  AND x.severity = 'critical') AS critical_unsendable
        FROM (SELECT a.severity, a.created_at, {STATUS} AS status, a.context ->> 'delivery_state' AS state
              FROM public.system_alerts a WHERE a.notified_at IS NULL) x) c
    LEFT JOIN public.alert_delivery_state s ON true
$$
"""

REARM_BEFORE = _once(_M54.REARM_SQL, "\nCREATE FUNCTION ", "\nCREATE OR REPLACE FUNCTION ")
# needs_manual_resolution is not re-armed: it is announced in full anyway, and only an acknowledgement ends it
REARM_NEW = _once(REARM_BEFORE, f"""      AND COALESCE((a.context ->> 'delivery_attempts')::int, 0) >= {_M54.ALERT_MAX_ATTEMPTS}
""", """      AND a.context ->> 'delivery_state' IN ('given_up_before_upgrade', 'expired')
      AND NOT a.context ? 'delivery_acknowledged_at'
""")
REARM_NEW = _once(REARM_NEW, "(context - 'delivery_attempted_at')",
                  "(context - 'delivery_attempted_at' - 'delivery_first_attempt_at' - 'delivery_state' "
                  f"- 'delivery_state_at') || {HISTORY}")
REARM_NEW = _once(REARM_NEW, "jsonb_build_object('delivery_attempts', 0,",
                  "jsonb_build_object('delivery_attempts', 0, 'delivery_since', now(),")

READINESS_BEFORE = _M88.READINESS_NEW
READINESS_NEW = _once(READINESS_BEFORE, "a.severity = 'critical' AND a.notified_at IS NULL\n",
                      "a.severity = 'critical' AND a.notified_at IS NULL\n"
                      f"               AND {STATUS} <> 'manually_resolved'\n")
READINESS_NEW = _once(READINESS_NEW, "'problems', to_jsonb(problems),\n        'providers'",
                      "'problems', to_jsonb(problems),\n"
                      "        'alerts_acknowledged', (SELECT count(*) FROM public.system_alerts a\n"
                      f"                                WHERE {STATUS} = 'manually_resolved'),\n"
                      "        'providers'")


def upgrade() -> None:
    op.execute(STATE_TABLE)
    op.execute(f"REVOKE ALL ON public.alert_delivery_state FROM {EVERYONE}")
    op.execute(f"""
        UPDATE public.system_alerts SET context = context || jsonb_build_object(
            'delivery_state', 'given_up_before_upgrade', 'delivery_state_at', now())
        WHERE notified_at IS NULL AND context ? 'kind' AND NOT context ? 'delivery_state'
          AND COALESCE((context ->> 'delivery_attempts')::int, 0) >= {_M54.ALERT_MAX_ATTEMPTS}
    """)
    op.execute(f"DROP FUNCTION {CLAIM}, {DELIVERED}")
    for sql in (STATUS_SQL, NEXT_ATTEMPT_SQL, CHANNEL_WAIT_SQL, CHANNEL_SQL, CLAIM_SQL, DELIVERED_SQL,
                CLAIM_BATCH_SQL, BATCH_DELIVERED_SQL, ACKNOWLEDGE_SQL, HEALTH_SQL, REARM_NEW, READINESS_NEW):
        op.execute(sql)
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join((CLAIM, DELIVERED, *NEW_FUNCTIONS))} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {CLAIM}, {DELIVERED}, {CLAIM_BATCH}, {BATCH_DELIVERED}, "
               f"{CHANNEL_WAIT} "
               "TO hyperchat_alertdelivery")
    op.execute(f"GRANT EXECUTE ON FUNCTION {HEALTH}, {STATUS_FN}, {NEXT_ATTEMPT} TO hyperchat_app, hyperchat_readonly")


def downgrade() -> None:
    """Every alert, its state keys and its earlier count (delivery_history) stay. 0054 sends only an alert under its
    budget: what still waits gets a fresh one, what ended here stays ended (an acknowledged alert counts as undelivered again: 0054 cannot tell)."""
    op.execute(f"""
        UPDATE public.system_alerts SET context = context
            || CASE WHEN context ? 'delivery_attempts' THEN {HISTORY} ELSE '{{}}' END
            || jsonb_build_object('delivery_attempts',
                CASE WHEN context ? 'delivery_state' THEN {_M54.ALERT_MAX_ATTEMPTS} ELSE 0 END)
        WHERE notified_at IS NULL AND context ? 'kind'
    """)
    op.execute(f"DROP FUNCTION {', '.join((CLAIM, DELIVERED, *NEW_FUNCTIONS))}")
    op.execute("DROP TABLE public.alert_delivery_state")
    for sql in (_M54.CLAIM_SQL, _M54.DELIVERED_SQL, REARM_BEFORE, READINESS_BEFORE):
        op.execute(sql)
    op.execute(f"REVOKE ALL ON FUNCTION {CLAIM}, {DELIVERED} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {CLAIM}, {DELIVERED} TO hyperchat_alertdelivery")
