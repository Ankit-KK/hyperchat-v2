"""W8: the Stripe payment monitor, recovery and reconciler, per-provider readiness and payout gate; the W4 verifier
gate I20-I22.

Revision ID: 0088  (reserved for W8 by the coordinator, 2026-12-06; the final number is set at merge)
Revises: 0087 (main's head; its payment objects are as registered at 0085: 0086 and 0087 change none)

Owner approval: STRIPE-LEDGER-DECISION-REGISTER-20261205 Section 0 (binding; OD-S2, OD-S08-1..4, OD-9 (b)); the
coordinator's W8 rulings of 2026-12-08 (definers 1-6, D1 per-donation block, D2 contiguous coverage, D3 units). Nothing
here activates anything: no unit is enabled, Stripe stays disabled and its dispute mode stays hold.

* payment_monitor_runs gains provider ('razorpay' default: every existing row and run is Razorpay's) and, for Stripe,
  the reconciler coverage of the run: covered_from, covered_through and watermark (the contiguous covered-through after
  the run, anchored on the first paid V2 Stripe donation). A failed run covers nothing and moves no watermark.
* payment_monitor_alert (DROP the 3-argument 0069 function + CREATE): (p_provider, p_order_id, p_payment_id,
  p_account), per-provider id patterns (Razorpay order_/pay_/primary as before; Stripe cs_/pi_/stripe); 0069's
  payment-aware suppression, per provider. Razorpay alerts keep their exact context.
* payment_monitor_heartbeat (DROP the 4-argument 0054 function + CREATE): (p_provider, p_ok, p_checked, p_alerted,
  p_error, p_covered_from, p_covered_through). A Stripe ok run must state its coverage; the database clamps it to its
  own clock and folds it into the contiguous watermark. The failed-run alert is per provider, reason and hour.
  The Razorpay monitor code calls the new signatures: code and migration deploy together (the timer is off on DEV).
* payment_stripe_coverage() (STABLE, EXECUTE paymonitor, readonly): (anchor, watermark, gap). gap: a paid V2 Stripe
  donation exists and the contiguous watermark does not reach within 30 minutes of now.
* stripe_reconciler_findings (append-only, 0029's evidence guard; readonly SELECT): a Stripe refund or dispute the
  reconciler listed (OD-9 (b)) with no signed evidence of the same id covering its amount and currency. A finding is
  never evidence and never moves money. stripe_reconciler_resolutions (append-only; the owner alone INSERTs, with a
  reason): the audited release. payment_reconciler_record(items) (EXECUTE paymonitor) records findings and alerts
  stripe_reconciliation_unmatched (critical) for a finding still unmatched at the next run.
* payment_payout_block_rows (CREATE OR REPLACE, 0085's body): the 8th reason reconciler_unmatched (at risk: captured;
  no grace): a paid V2 Stripe donation whose PaymentIntent has an unresolved finding no signed evidence covers.
* payment_payout_gate (CREATE OR REPLACE, 0084's body): the capture monitor's freshness is per provider
  (monitor_stale); the reversal monitor's stays global; Stripe's no_reconciler becomes reconciler_gap (the coverage).
* payment_monitor_expiry_alerts() (EXECUTE paymonitor): stripe_expiry_unsignaled (error) once per session for a V2
  Stripe attempt still pending 25 hours after creation with no signed outcome.
* payment_launch_readiness (CREATE OR REPLACE, 0054's body): top-level ready is unchanged (the global checks and the
  Razorpay monitor); a new "providers" map: razorpay (the same) and stripe (the global checks, a current webhook
  secret, the Stripe definers, a fresh ok Stripe run, no coverage gap, accounting active: OD-S08-2).
* payment_recovery_policy (one row, owner only): the enhanced-review threshold, INR 5000 (OD-S08-3, configurable).
* payment_recovery_events gains provider and provider-conditional CHECKs (Stripe: cs_ / pi_ / stripe, status
  succeeded for a recovery).
* payment_recover_captured_stripe(order_id, evidence, operator, reason, amount_ack) (EXECUTE payrecovery): SEC-04
  parity for Stripe. Refuses (each audited) unless the session, PaymentIntent and charge evidence agree with the
  pending V2 Stripe attempt; refuses any refunded or disputed charge, and any PaymentIntent that already has evidence,
  a pending row, a snapshot or a finding: those go to evidence reconciliation (OD-S08-4).

Downgrade refuses while any Stripe run, finding, resolution, Stripe recovery event or alert of the new kinds exists;
otherwise it restores the 0054 / 0069 / 0084 / 0085 bodies and their grants.
"""

import importlib.util
import pathlib
import types

from alembic import op

revision = "0088"
down_revision = "0087"
branch_labels = None
depends_on = None

RUNTIME = ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
           "hyperchat_readonly", "hyperchat_payrecovery", "hyperchat_paymonitor", "hyperchat_alertdelivery",
           "hyperchat_rates", "hyperchat_ledger", "hyperchat_invoice_scan", "hyperchat_ledger_poster")  # 0087's poster role too
EVERYONE = ", ".join(RUNTIME) + ", PUBLIC"
SP = "SET search_path = pg_catalog, pg_temp"
SEC = f"SECURITY DEFINER {SP}"
INVALID = "USING ERRCODE = 'invalid_parameter_value'"


def _sibling(name: str) -> types.ModuleType:
    (path,) = pathlib.Path(__file__).parent.glob(f"{name}_*.py")
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name}_for_w8", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _once(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, old[:80]
    return text.replace(old, new, 1)


def _lit(values) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


_M53, _M54, _M69, _M71, _M84, _M85 = (_sibling(n) for n in ("0053", "0054", "0069", "0071", "0084", "0085"))

ALERT_OLD = "public.payment_monitor_alert(text, text, text)"
ALERT = "public.payment_monitor_alert(text, text, text, text)"
HEARTBEAT_OLD = "public.payment_monitor_heartbeat(boolean, integer, integer, text)"
HEARTBEAT = ("public.payment_monitor_heartbeat(text, boolean, integer, integer, text, timestamp with time zone, "
             "timestamp with time zone)")
COVERAGE = "public.payment_stripe_coverage()"
RECORD = "public.payment_reconciler_record(jsonb)"
EXPIRY = "public.payment_monitor_expiry_alerts()"
RECOVER = "public.payment_recover_captured_stripe(text, jsonb, text, text, text)"
READINESS = _M54.READINESS
GATE, BLOCK_ROWS = _M84.GATE, _M84.BLOCK_ROWS
NEW_FUNCTIONS = (ALERT, HEARTBEAT, COVERAGE, RECORD, EXPIRY, RECOVER)
KINDS = ("stripe_reconciliation_unmatched", "stripe_expiry_unsignaled")
SESSION_PATTERN = "^cs_[A-Za-z0-9_]{1,250}$"  # app.payments.stripe.SESSION_ID
PI_PATTERN, CHARGE_PATTERN, STRIPE_REF = _M71.PI_PATTERN, _M71.CHARGE_PATTERN, _M71.STRIPE_REF
MONITOR_FRESH_MINUTES = _M54.MONITOR_FRESH_MINUTES  # 15
COVERAGE_GAP_MINUTES = 30  # the contiguous watermark must reach within this of now (the run lists up to now - 15 min)
EXPIRY_HOURS = 25  # Stripe's default Checkout Session lifetime (24 h; checkout sets none) + 1 h
ENHANCED_REVIEW_INR = 5000  # OD-S08-3 (provisional, configurable in payment_recovery_policy)
V2_STRIPE_PAID = ("d.payment_provider = 'stripe' AND d.payment_status = 'success' AND d.legacy_source_table IS NULL "
                  "AND d.payment_account IS NOT NULL AND d.provider_order_id IS NOT NULL")
# the bodies this revision replaces, as registered at head 0085 (app.payments.verify HEAD_DELTAS 0054 / 0069 / 0085)
PINS_BEFORE = {"payment_launch_readiness": "635a411292d7a5cb68de8b4ddde4a99f",
               "payment_payout_gate": "3b58c0ae822bd5ee1c1c4e8645c46e82",
               "payment_payout_block_rows": "8014e57516ecdaba83e526f6a6f8d400"}

# ── the monitor: alert (4 arguments), heartbeat (provider + coverage), coverage ──
ALERT_SQL = f"""
CREATE FUNCTION public.payment_monitor_alert(p_provider text, p_order_id text, p_payment_id text, p_account text)
RETURNS uuid LANGUAGE plpgsql {SEC} AS $$
DECLARE
    v_id uuid;
BEGIN
    IF NOT coalesce((p_provider = 'razorpay' AND p_order_id ~ '^order_[A-Za-z0-9]{{1,40}}$'
                     AND p_payment_id ~ '^pay_[A-Za-z0-9]{{1,40}}$' AND p_account IN {_lit(_M54.ACCOUNTS)})
                    OR (p_provider = 'stripe' AND p_order_id ~ '{SESSION_PATTERN}' AND p_payment_id ~ '{PI_PATTERN}'
                        AND p_account = 'stripe'), false) THEN
        RAISE EXCEPTION 'payment_monitor_alert: a provider and its order id, payment id and account' {INVALID};
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:capture-unfinalized:' || p_payment_id, 0));
    -- this payment is the success payment of a donation of this provider (0069, F8), or it was alerted already
    IF EXISTS (SELECT 1 FROM public.donations x WHERE x.provider_payment_id = p_payment_id
               AND x.payment_status = 'success' AND x.payment_provider::text = p_provider)
       OR EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.context ->> 'kind' = 'payment_capture_unfinalized'
                  AND a.context ->> 'payment_id' = p_payment_id) THEN
        RETURN NULL;
    END IF;
    INSERT INTO public.system_alerts (source, severity, message, context)
        VALUES ('payments_monitor', 'critical', 'capture_unfinalized',
                jsonb_strip_nulls(jsonb_build_object('kind', 'payment_capture_unfinalized', 'order_id', p_order_id,
                    'payment_id', p_payment_id, 'account', p_account,
                    'provider', CASE WHEN p_provider <> 'razorpay' THEN p_provider END))) RETURNING id INTO v_id;
    RETURN v_id;
END $$
"""

COVERAGE_SQL = f"""
CREATE FUNCTION {COVERAGE.replace("()", "(OUT anchor timestamp with time zone, OUT watermark timestamp with time zone, "
                                         "OUT gap boolean)")}
LANGUAGE sql STABLE {SEC} AS $$
    -- the first paid V2 Stripe donation anchors the coverage: nothing before it can need reconciling
    WITH a AS (SELECT min(d.created_at) AS anchor FROM public.donations d WHERE {V2_STRIPE_PAID}),
         w AS (SELECT m.watermark FROM public.payment_monitor_runs m
               WHERE m.provider = 'stripe' AND m.ok AND m.watermark IS NOT NULL ORDER BY m.id DESC LIMIT 1)
    SELECT a.anchor, coalesce((SELECT w.watermark FROM w), a.anchor),
           a.anchor IS NOT NULL
           AND coalesce((SELECT w.watermark FROM w), a.anchor) < now() - interval '{COVERAGE_GAP_MINUTES} minutes'
    FROM a
$$
"""

HEARTBEAT_SQL = f"""
CREATE FUNCTION public.payment_monitor_heartbeat(p_provider text, p_ok boolean, p_checked integer, p_alerted integer,
    p_error text, p_covered_from timestamp with time zone, p_covered_through timestamp with time zone)
RETURNS bigint LANGUAGE plpgsql {SEC} AS $$
DECLARE
    v_run bigint;
    v_id uuid;
    v_from timestamptz;
    v_through timestamptz;
    v_mark timestamptz;
    v_now timestamptz := now();
BEGIN
    IF p_provider IS NULL OR p_provider NOT IN ('razorpay', 'stripe') THEN
        RAISE EXCEPTION 'payment_monitor_heartbeat: a provider' {INVALID};
    END IF;
    IF p_provider = 'stripe' AND p_ok THEN
        -- the reconciler's coverage, on the database clock: never in the future, never empty
        v_through := LEAST(p_covered_through, v_now);
        v_from := p_covered_from;
        IF v_from IS NULL OR v_through IS NULL OR v_from >= v_through THEN
            RAISE EXCEPTION 'payment_monitor_heartbeat: an ok Stripe run states the span it listed' {INVALID};
        END IF;
        PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:stripe-coverage', 0));
        SELECT c.watermark INTO v_mark FROM {COVERAGE} c;
        -- contiguous: the span starts at or before the watermark (with no Stripe payment yet, any span starts it)
        v_mark := CASE WHEN v_mark IS NULL OR v_from <= v_mark THEN GREATEST(coalesce(v_mark, v_through), v_through)
                       ELSE v_mark END;
    END IF;
    INSERT INTO public.payment_monitor_runs (provider, ok, checked, alerted, error, covered_from, covered_through,
                                             watermark)
    VALUES (p_provider, p_ok, p_checked, p_alerted, p_error, v_from, v_through, v_mark) RETURNING id INTO v_run;
    -- 30 days kept, but never a provider's latest watermark (the coverage chain lives in it)
    DELETE FROM public.payment_monitor_runs m WHERE m.finished_at < v_now - interval '30 days'
        AND m.id <> ALL (ARRAY(SELECT max(x.id) FROM public.payment_monitor_runs x
                               WHERE x.ok AND x.watermark IS NOT NULL GROUP BY x.provider));
    IF NOT p_ok AND NOT EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.source = 'payments_monitor'
                                AND a.created_at > v_now - interval '1 hour'
                                AND a.context ->> 'kind' = 'payment_monitor_failed' AND a.message = p_error
                                AND coalesce(a.context ->> 'provider', 'razorpay') = p_provider) THEN
        INSERT INTO public.system_alerts (source, severity, message, context)
            VALUES ('payments_monitor', 'error', p_error,
                    jsonb_strip_nulls(jsonb_build_object('kind', 'payment_monitor_failed', 'run_id', v_run::text,
                        'provider', CASE WHEN p_provider <> 'razorpay' THEN p_provider END))) RETURNING id INTO v_id;
    END IF;
    RETURN v_run;
END $$
"""

# ── the reconciler (OD-9 (b), D1) ──
FINDINGS_SQL = f"""
    CREATE TABLE public.stripe_reconciler_findings (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        kind text NOT NULL CHECK (kind IN ('refund', 'dispute')),
        provider_ref text NOT NULL CHECK (provider_ref ~ '{STRIPE_REF}'),
        provider_payment_id text NOT NULL CHECK (provider_payment_id ~ '{PI_PATTERN}'),
        provider_status text NOT NULL CHECK (provider_status ~ '^[a-z_]{{1,40}}$'),
        amount bigint NOT NULL CHECK (amount >= 0),
        currency text NOT NULL CHECK (currency ~ '^[A-Z]{{3}}$'),
        first_seen_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT stripe_reconciler_findings_fact UNIQUE (provider_ref, provider_status, amount, currency),
        CONSTRAINT stripe_reconciler_findings_kind_ref CHECK ((kind = 'dispute') = (provider_ref ~ '^(du|dp)_'))
    )
"""
RESOLUTIONS_SQL = """
    CREATE TABLE public.stripe_reconciler_resolutions (
        finding_id uuid PRIMARY KEY REFERENCES public.stripe_reconciler_findings (id) ON DELETE RESTRICT,
        reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 20 AND 500),
        resolved_by text NOT NULL DEFAULT session_user,
        resolved_at timestamptz NOT NULL DEFAULT now()
    )
"""


def _unmatched(f: str) -> str:
    """Finding `f` stands: no owner resolution, and no signed evidence of the same id covers its amount and currency
    (D1: any other event on the same payment releases nothing)."""
    return f"""NOT EXISTS (SELECT 1 FROM public.stripe_reconciler_resolutions sr WHERE sr.finding_id = {f}.id)
                  AND NOT EXISTS (SELECT 1 FROM public.payment_integrity_events se
                                  WHERE se.provider = 'stripe' AND se.provider_ref = {f}.provider_ref
                                    AND se.amount_paise >= {f}.amount AND se.currency = {f}.currency)"""


RECORD_SQL = f"""
CREATE FUNCTION public.payment_reconciler_record(p_items jsonb) RETURNS integer LANGUAGE plpgsql {SEC} AS $$
DECLARE
    e jsonb;
    r record;
    v_kind text; v_ref text; v_pi text; v_status text; v_amount bigint; v_currency text;
    v_alerted integer := 0;
    v_last timestamptz;
BEGIN
    IF p_items IS NULL OR jsonb_typeof(p_items) <> 'array' OR jsonb_array_length(p_items) > 10000 THEN
        RAISE EXCEPTION 'payment_reconciler_record: an array of listed refunds and disputes' {INVALID};
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:stripe-reconciler', 0));
    FOR e IN SELECT x FROM jsonb_array_elements(p_items) AS x LOOP
        v_kind := e ->> 'kind';
        v_ref := e ->> 'provider_ref';
        v_pi := e ->> 'payment_id';
        v_status := e ->> 'status';
        v_currency := upper(e ->> 'currency');
        v_amount := CASE WHEN jsonb_typeof(e -> 'amount') = 'number' AND (e ->> 'amount') ~ '^(0|[1-9][0-9]{{0,15}})$'
                         THEN (e ->> 'amount')::bigint END;
        IF NOT coalesce(v_kind IN ('refund', 'dispute') AND v_ref ~ '{STRIPE_REF}' AND v_pi ~ '{PI_PATTERN}'
                        AND v_status ~ '^[a-z_]{{1,40}}$' AND v_currency ~ '^[A-Z]{{3}}$' AND v_amount IS NOT NULL
                        AND (v_kind = 'dispute') = (v_ref ~ '^(du|dp)_'), false) THEN
            RAISE EXCEPTION 'payment_reconciler_record: a malformed item' {INVALID};
        END IF;
        -- a listed fact signed evidence already covers is no finding (a finding is never evidence)
        IF NOT EXISTS (SELECT 1 FROM public.payment_integrity_events se WHERE se.provider = 'stripe'
                       AND se.provider_ref = v_ref AND se.amount_paise >= v_amount AND se.currency = v_currency) THEN
            INSERT INTO public.stripe_reconciler_findings (kind, provider_ref, provider_payment_id, provider_status,
                                                           amount, currency)
            VALUES (v_kind, v_ref, v_pi, v_status, v_amount, v_currency) ON CONFLICT DO NOTHING;
        END IF;
    END LOOP;
    -- alert a finding still unmatched at the next run (a webhook may only be minutes late; the block is immediate)
    SELECT max(m.finished_at) INTO v_last FROM public.payment_monitor_runs m WHERE m.provider = 'stripe' AND m.ok;
    FOR r IN SELECT f.*, (SELECT d.id FROM public.donations d WHERE d.provider_payment_id = f.provider_payment_id
                                        AND d.payment_provider = 'stripe') AS donation_id
             FROM public.stripe_reconciler_findings f
             WHERE f.first_seen_at < v_last AND {_unmatched("f")}
               AND NOT EXISTS (SELECT 1 FROM public.system_alerts a
                               WHERE a.context ->> 'kind' = 'stripe_reconciliation_unmatched'
                                 AND a.context ->> 'key' = f.id::text)
    LOOP
        INSERT INTO public.system_alerts (source, severity, message, context)
        VALUES ('{_M84.SOURCE}', 'critical', 'reconciliation_unmatched',
                jsonb_strip_nulls(jsonb_build_object('provider', 'stripe', 'finding_id', r.id::text,
                    'evidence_kind', r.kind, 'provider_ref', r.provider_ref, 'payment_id', r.provider_payment_id,
                    'provider_status', r.provider_status, 'amount', r.amount, 'currency', r.currency,
                    'donation_id', r.donation_id::text)
                    || jsonb_build_object('kind', 'stripe_reconciliation_unmatched', 'key', r.id::text)));
        v_alerted := v_alerted + 1;
    END LOOP;
    RETURN v_alerted;
END $$
"""

EXPIRY_SQL = f"""
CREATE FUNCTION public.payment_monitor_expiry_alerts() RETURNS integer LANGUAGE plpgsql {SEC} AS $$
DECLARE
    r record;
    v_n integer := 0;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:stripe-expiry', 0));
    FOR r IN SELECT d.id, d.provider_order_id, d.order_id FROM public.donations d
             WHERE d.payment_provider = 'stripe' AND d.payment_status = 'pending' AND d.attempt_finality IS NULL
               AND d.legacy_source_table IS NULL AND d.provider_order_id ~ '{SESSION_PATTERN}'
               AND d.created_at < now() - interval '{EXPIRY_HOURS} hours'
               AND d.created_at > now() - interval '30 days'
               AND NOT EXISTS (SELECT 1 FROM public.payment_webhook_events w
                               WHERE w.provider = 'stripe' AND w.provider_order_id = d.provider_order_id
                                 AND w.outcome IN ('completed', 'failed', 'already_failed', 'already_paid'))
               AND NOT EXISTS (SELECT 1 FROM public.system_alerts a
                               WHERE a.context ->> 'kind' = 'stripe_expiry_unsignaled'
                                 AND a.context ->> 'key' = d.provider_order_id)
    LOOP
        INSERT INTO public.system_alerts (source, severity, message, context)
        VALUES ('payments_monitor', 'error', 'expiry_unsignaled',
                jsonb_build_object('provider', 'stripe', 'session_id', r.provider_order_id, 'order_id', r.order_id,
                                   'donation_id', r.id::text, 'kind', 'stripe_expiry_unsignaled',
                                   'key', r.provider_order_id));
        v_n := v_n + 1;
    END LOOP;
    RETURN v_n;
END $$
"""

# ── block rows (0085's body) and the gate (0084's body) ──
BLOCK_ROWS_BEFORE = _M85.BLOCK_ROWS_NEW
BLOCK_ROWS_NEW = _once(BLOCK_ROWS_BEFORE, """        ) AS x(reason, amount, ref, since) ON true""",
                       f"""            UNION ALL
            -- W8 (D1): the reconciler listed a refund or dispute no signed evidence of the same id covers
            SELECT 'reconciler_unmatched', p.captured, NULL, min(rf.first_seen_at)
            FROM public.stripe_reconciler_findings rf
            WHERE p.provider = 'stripe' AND rf.provider_payment_id = p.provider_payment_id AND {_unmatched("rf")}
            HAVING count(*) > 0
        ) AS x(reason, amount, ref, since) ON true""")
GATE_BEFORE = _once(_M84.GATE_SQL, "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
_GATE_MONITOR_0084 = f"""        SELECT m.ok, m.finished_at INTO v_last FROM public.payment_monitor_runs m ORDER BY m.id DESC LIMIT 1;
        IF NOT FOUND OR NOT v_last.ok
           OR v_last.finished_at < pg_catalog.now() - interval '{MONITOR_FRESH_MINUTES} minutes' THEN
            v_common := v_common || 'monitor_stale'::text;  -- the alerting path is down: nothing can be trusted
        ELSE  -- the reversal monitor has its own run record (never payment_launch_readiness's: checkout is unchanged)
            SELECT m.ok, m.finished_at INTO v_last FROM public.payment_reversal_monitor_runs m ORDER BY m.id DESC LIMIT 1;
            IF NOT FOUND OR NOT v_last.ok
               OR v_last.finished_at < pg_catalog.now() - interval '{MONITOR_FRESH_MINUTES} minutes' THEN
                v_common := v_common || 'monitor_stale'::text;
            END IF;
        END IF;"""
_GATE_MONITOR_0088 = f"""        -- the reversal monitor (both providers' alerts) is global; the capture monitor is per provider (W8, D2)
        SELECT m.ok, m.finished_at INTO v_last FROM public.payment_reversal_monitor_runs m ORDER BY m.id DESC LIMIT 1;
        IF NOT FOUND OR NOT v_last.ok
           OR v_last.finished_at < pg_catalog.now() - interval '{MONITOR_FRESH_MINUTES} minutes' THEN
            v_common := v_common || 'monitor_stale'::text;
        END IF;"""
GATE_NEW = _once(GATE_BEFORE, _GATE_MONITOR_0084, _GATE_MONITOR_0088)
GATE_NEW = _once(GATE_NEW, """            IF p = 'stripe' THEN
                v_reasons := v_reasons || 'no_reconciler'::text;  -- W8 (OD-9) replaces this with its watermark
            END IF;""", f"""            IF NOT 'monitor_stale' = ANY (v_reasons) THEN  -- this provider's capture monitor (W8, D2)
                SELECT m.ok, m.finished_at INTO v_last FROM public.payment_monitor_runs m WHERE m.provider = p
                ORDER BY m.id DESC LIMIT 1;
                IF NOT FOUND OR NOT v_last.ok
                   OR v_last.finished_at < pg_catalog.now() - interval '{MONITOR_FRESH_MINUTES} minutes' THEN
                    v_reasons := v_reasons || 'monitor_stale'::text;
                END IF;
            END IF;
            IF p = 'stripe' AND (SELECT c.gap FROM {COVERAGE} c) THEN
                v_reasons := v_reasons || 'reconciler_gap'::text;  -- a listing hole: nothing after it is trusted
            END IF;""")

# ── readiness (0054's body): top-level ready unchanged, plus the per-provider map ──
READINESS_BEFORE = _once(_M54.READINESS_SQL, "\nCREATE FUNCTION ", "\nCREATE OR REPLACE FUNCTION ")
READINESS_NEW = _once(READINESS_BEFORE, f"'{ALERT_OLD}'", f"'{ALERT}'")
READINESS_NEW = _once(READINESS_NEW, f"'{HEARTBEAT_OLD}'", f"'{HEARTBEAT}'")
READINESS_NEW = _once(READINESS_NEW, """    last record;
BEGIN""", """    last record;
    v_global text[];
    s text[];
BEGIN""")
_STRIPE_DEFINERS = ("public.stripe_webhook_signer(bytea, text)",
                    "public.stripe_webhook_receive(bytea, text, timestamp with time zone, jsonb)",
                    RECOVER, COVERAGE, RECORD, EXPIRY)
READINESS_NEW = _once(READINESS_NEW, f"""    SELECT m.ok, m.finished_at INTO last FROM public.payment_monitor_runs m ORDER BY m.id DESC LIMIT 1;
    IF NOT FOUND THEN
        problems := problems || 'monitor_missing'::text;
    ELSIF NOT last.ok THEN
        problems := problems || 'monitor_failing'::text;
    ELSIF last.finished_at < now() - interval '{MONITOR_FRESH_MINUTES} minutes' THEN
        problems := problems || 'monitor_stale'::text;
    END IF;
    RETURN jsonb_build_object('ready', cardinality(problems) = 0, 'problems', to_jsonb(problems));""",
                      f"""    v_global := problems;
    -- the Razorpay capture monitor (every run before 0088 was Razorpay's): top-level ready keeps its meaning
    SELECT m.ok, m.finished_at INTO last FROM public.payment_monitor_runs m WHERE m.provider = 'razorpay'
    ORDER BY m.id DESC LIMIT 1;
    IF NOT FOUND THEN
        problems := problems || 'monitor_missing'::text;
    ELSIF NOT last.ok THEN
        problems := problems || 'monitor_failing'::text;
    ELSIF last.finished_at < now() - interval '{MONITOR_FRESH_MINUTES} minutes' THEN
        problems := problems || 'monitor_stale'::text;
    END IF;
    -- W8: Stripe checkout is ready only with its own monitor, coverage and live reversal accounting (OD-S08-2)
    s := v_global;
    FOREACH f IN ARRAY ARRAY[{", ".join(f"'{d}'" for d in _STRIPE_DEFINERS)}] LOOP
        IF to_regprocedure(f) IS NULL OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_proc p WHERE p.oid = to_regprocedure(f)
                                                     AND p.prosecdef AND p.proowner = '{_M54.OWNER}'::regrole) THEN
            s := s || ('definer:' || f);
        END IF;
    END LOOP;
    IF NOT EXISTS (SELECT 1 FROM public.stripe_webhook_secrets w WHERE w.account = 'stripe' AND w.slot = 'current'
                   AND w.retired_at IS NULL) THEN
        s := s || 'stripe_secret_missing'::text;
    END IF;
    SELECT m.ok, m.finished_at INTO last FROM public.payment_monitor_runs m WHERE m.provider = 'stripe'
    ORDER BY m.id DESC LIMIT 1;
    IF NOT FOUND THEN
        s := s || 'stripe_monitor_missing'::text;
    ELSIF NOT last.ok THEN
        s := s || 'stripe_monitor_failing'::text;
    ELSIF last.finished_at < now() - interval '{MONITOR_FRESH_MINUTES} minutes' THEN
        s := s || 'stripe_monitor_stale'::text;
    END IF;
    IF (SELECT c.gap FROM {COVERAGE} c) THEN
        s := s || 'stripe_reconciler_gap'::text;
    END IF;
    IF (SELECT a.state FROM public.payment_accounting_state a) IS DISTINCT FROM 'active' THEN
        s := s || 'accounting_not_active'::text;
    END IF;
    RETURN jsonb_build_object('ready', cardinality(problems) = 0, 'problems', to_jsonb(problems),
        'providers', jsonb_build_object(
            'razorpay', jsonb_build_object('ready', cardinality(problems) = 0, 'problems', to_jsonb(problems)),
            'stripe', jsonb_build_object('ready', cardinality(s) = 0, 'problems', to_jsonb(s))));""")

# ── recovery (OD-S08-3, OD-S08-4) ──
POLICY_SQL = f"""
    CREATE TABLE public.payment_recovery_policy (
        id boolean PRIMARY KEY DEFAULT true CHECK (id),
        enhanced_review_inr numeric(12, 2) NOT NULL CHECK (enhanced_review_inr > 0),
        changed_at timestamptz NOT NULL DEFAULT now(),
        changed_by text NOT NULL DEFAULT session_user
    )
"""
_RECOVERY_CHECKS = {  # name -> (0053's expression, this revision's)
    "payment_recovery_events_provider_order_id_check": (
        "provider_order_id ~ '^order_[A-Za-z0-9]{1,40}$'",
        "(provider = 'razorpay' AND provider_order_id ~ '^order_[A-Za-z0-9]{1,40}$') "
        f"OR (provider = 'stripe' AND provider_order_id ~ '{SESSION_PATTERN}')"),
    "payment_recovery_events_provider_payment_id_check": (
        "provider_payment_id ~ '^pay_[A-Za-z0-9]{1,40}$'",
        "(provider = 'razorpay' AND provider_payment_id ~ '^pay_[A-Za-z0-9]{1,40}$') "
        f"OR (provider = 'stripe' AND provider_payment_id ~ '{PI_PATTERN}')"),
    "payment_recovery_events_account_check": (
        "account IN ('primary')",
        "(provider = 'razorpay' AND account IN ('primary')) OR (provider = 'stripe' AND account = 'stripe')"),
    "payment_recovery_recovered": (
        "result <> 'recovered' OR (donation_id IS NOT NULL AND provider_status = 'captured' AND provider_payment_id "
        "IS NOT NULL AND order_sha256 IS NOT NULL AND payments_sha256 IS NOT NULL AND payment_sha256 IS NOT NULL)",
        "result <> 'recovered' OR (donation_id IS NOT NULL AND provider_payment_id IS NOT NULL "
        "AND order_sha256 IS NOT NULL AND payments_sha256 IS NOT NULL AND payment_sha256 IS NOT NULL "
        "AND ((provider = 'razorpay' AND provider_status = 'captured') "
        "OR (provider = 'stripe' AND provider_status = 'succeeded')))"),
}

_EV = "p_evidence"
_jstr, _jint, _jhex = _M53._jstr, _M53._jint, _M53._jhex


def _jbool(e: str) -> str:
    return f"(CASE WHEN pg_catalog.jsonb_typeof({e}) = 'boolean' THEN ({e})::text::boolean END)"


RECOVER_SQL = f"""
    CREATE FUNCTION public.payment_recover_captured_stripe(p_order_id text, p_evidence jsonb, p_operator text,
        p_reason text, p_amount_ack text) RETURNS jsonb
    LANGUAGE plpgsql VOLATILE {SEC} AS $$
    DECLARE
        v_id uuid; v_n bigint; r record; v_found boolean := false; v_refusal text; v_result text := 'refused';
        v_enhanced boolean := false; v_auto boolean := false; v_emitted boolean; v_notify uuid; v_route text;
        v_threshold numeric; v_environment text;
        v_session text := {_jstr(f"{_EV} #> '{{session,id}}'", SESSION_PATTERN)};
        v_session_status text := {_jstr(f"{_EV} #> '{{session,status}}'", '^[a-z_]{1,32}$')};
        v_session_paid text := {_jstr(f"{_EV} #> '{{session,payment_status}}'", '^[a-z_]{1,32}$')};
        v_reference text := {_jstr(f"{_EV} #> '{{session,client_reference_id}}'", '^[A-Za-z0-9_-]{1,100}$')};
        v_session_amount bigint := {_jint(f"{_EV} #> '{{session,amount_total}}'")};
        v_session_currency text := upper({_jstr(f"{_EV} #> '{{session,currency}}'", '^[a-z]{3}$')});
        v_livemode boolean := {_jbool(f"{_EV} #> '{{session,livemode}}'")};
        v_session_intent text := {_jstr(f"{_EV} #> '{{session,payment_intent}}'", PI_PATTERN)};
        v_intent text := {_jstr(f"{_EV} #> '{{payment_intent,id}}'", PI_PATTERN)};
        v_intent_status text := {_jstr(f"{_EV} #> '{{payment_intent,status}}'", '^[a-z_]{1,32}$')};
        v_received bigint := {_jint(f"{_EV} #> '{{payment_intent,amount_received}}'")};
        v_intent_currency text := upper({_jstr(f"{_EV} #> '{{payment_intent,currency}}'", '^[a-z]{3}$')});
        v_latest_charge text := {_jstr(f"{_EV} #> '{{payment_intent,latest_charge}}'", CHARGE_PATTERN)};
        v_charge text := {_jstr(f"{_EV} #> '{{charge,id}}'", CHARGE_PATTERN)};
        v_charge_paid boolean := {_jbool(f"{_EV} #> '{{charge,paid}}'")};
        v_charge_captured boolean := {_jbool(f"{_EV} #> '{{charge,captured}}'")};
        v_charge_refunded bigint := {_jint(f"{_EV} #> '{{charge,amount_refunded}}'")};
        v_charge_disputed boolean := {_jbool(f"{_EV} #> '{{charge,disputed}}'")};
        v_sha_session bytea := {_jhex(f"{_EV} #> '{{sha256,session}}'")};
        v_sha_intent bytea := {_jhex(f"{_EV} #> '{{sha256,payment_intent}}'")};
        v_sha_charge bytea := {_jhex(f"{_EV} #> '{{sha256,charge}}'")};
        v_fetched timestamptz;
    BEGIN
        IF p_operator IS NULL OR pg_catalog.char_length(pg_catalog.btrim(p_operator)) NOT BETWEEN 1 AND 128
           OR p_operator ~ '[[:cntrl:]]' OR p_reason IS NULL
           OR pg_catalog.char_length(pg_catalog.btrim(p_reason)) NOT BETWEEN 10 AND 2000 OR p_order_id IS NULL
           OR p_order_id !~ '^[A-Za-z0-9_-]{{1,100}}$' THEN
            RAISE EXCEPTION 'recovery needs an order id, an operator label and a reason of 10-2000 characters'
                {INVALID};
        END IF;
        BEGIN
            v_fetched := ({_EV} ->> 'fetched_at')::timestamptz;
        EXCEPTION WHEN data_exception THEN
            v_fetched := NULL;
        END;
        -- one recovery at a time (the hourly count is shared with Razorpay's), L-1, the PaymentIntent key (0071),
        -- then the donation row
        PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('hyperchat:payment-recovery', 0));
        PERFORM public.payment_accounting_lock_state();
        IF v_intent IS NOT NULL THEN
            {_M71._PI_KEY.format('v_intent')}
        END IF;
        SELECT dn.id INTO v_id FROM public.donations dn WHERE dn.order_id = p_order_id;
        {_M53.LOCK_DONATION}
        SELECT p.enhanced_review_inr INTO v_threshold FROM public.payment_recovery_policy p;
        SELECT w.environment INTO v_environment FROM public.stripe_webhook_secrets w
        WHERE w.account = 'stripe' AND w.slot = 'current' AND w.retired_at IS NULL;
        IF v_found THEN
            v_enhanced := r.amount_inr >= coalesce(v_threshold, {ENHANCED_REVIEW_INR});  -- the stored amount_inr
        END IF;
        v_refusal := CASE
            WHEN NOT v_found THEN 'not_found'
            WHEN NOT r.v2 THEN 'not_a_v2_checkout'
            WHEN NOT (SELECT dn.payment_provider = 'stripe' FROM public.donations dn WHERE dn.id = r.id)
                 OR r.payment_account IS DISTINCT FROM 'stripe' THEN 'not_a_stripe_attempt'
            WHEN r.payment_status = 'success' AND r.provider_payment_id = v_intent THEN NULL
            WHEN r.payment_status = 'success' THEN 'paid_with_another_payment'
            WHEN r.payment_status NOT IN ('pending', 'failed') THEN 'not_recoverable'
            WHEN v_session IS NULL OR v_session_status IS NULL OR v_session_paid IS NULL OR v_reference IS NULL
                 OR v_session_amount IS NULL OR v_session_currency IS NULL OR v_livemode IS NULL
                 OR v_session_intent IS NULL OR v_intent IS NULL OR v_intent_status IS NULL OR v_received IS NULL
                 OR v_intent_currency IS NULL OR v_latest_charge IS NULL OR v_charge IS NULL OR v_charge_paid IS NULL
                 OR v_charge_captured IS NULL OR v_charge_refunded IS NULL OR v_charge_disputed IS NULL
                 OR v_sha_session IS NULL OR v_sha_intent IS NULL OR v_sha_charge IS NULL OR v_fetched IS NULL
                THEN 'evidence_incomplete'
            WHEN r.created_at > pg_catalog.now() - pg_catalog.make_interval(mins => {_M53.RECOVERY_MIN_AGE_MINUTES})
                THEN 'too_recent'
            WHEN (SELECT dn.attempt_finality IS NOT NULL FROM public.donations dn WHERE dn.id = r.id)
                THEN 'attempt_final'  -- a signed expiry and the provider say no money was taken: stop, investigate
            WHEN EXISTS (SELECT 1 FROM public.payment_webhook_events e WHERE e.outcome = 'completed'
                         AND (e.donation_id = r.id OR e.provider_order_id = r.provider_order_id))
                THEN 'signed_completion_exists'
            -- OD-S08-4: money that may be leaving never passes through recovery; evidence reconciliation handles it
            WHEN EXISTS (SELECT 1 FROM public.payment_integrity_events e WHERE e.provider_payment_id = v_intent
                         OR e.donation_id = r.id)
                 OR EXISTS (SELECT 1 FROM public.payment_integrity_pending p WHERE p.provider_payment_id = v_intent)
                 OR EXISTS (SELECT 1 FROM public.stripe_charge_snapshots c WHERE c.provider_payment_id = v_intent)
                 OR EXISTS (SELECT 1 FROM public.stripe_reconciler_findings f WHERE f.provider_payment_id = v_intent)
                THEN 'evidence_present'
            WHEN v_charge_refunded > 0 OR v_charge_disputed THEN 'charge_refunded_or_disputed'
            WHEN v_session IS DISTINCT FROM r.provider_order_id OR v_reference IS DISTINCT FROM r.order_id
                THEN 'order_mismatch'
            WHEN v_session_status <> 'complete' OR v_session_paid <> 'paid' THEN 'session_not_paid'
            WHEN v_environment IS NULL OR v_livemode IS DISTINCT FROM (v_environment = 'live') THEN 'livemode_mismatch'
            WHEN v_session_intent IS DISTINCT FROM v_intent OR v_latest_charge IS DISTINCT FROM v_charge
                THEN 'intent_mismatch'
            WHEN v_intent_status <> 'succeeded' OR NOT v_charge_paid OR NOT v_charge_captured THEN 'not_captured'
            WHEN v_session_currency IS DISTINCT FROM r.currency OR v_intent_currency IS DISTINCT FROM r.currency
                THEN 'currency_mismatch'
            WHEN v_session_amount IS DISTINCT FROM r.amount * 100 OR v_received IS DISTINCT FROM r.amount * 100
                THEN 'amount_mismatch'
            WHEN EXISTS (SELECT 1 FROM public.donations x WHERE x.provider_payment_id = v_intent AND x.id <> r.id)
                THEN 'payment_in_use'
            WHEN public.donation_intent_sibling_paid(r.id) THEN 'sibling_paid'
            WHEN v_enhanced AND (pg_catalog.char_length(pg_catalog.btrim(p_reason)) < {_M53.ENHANCED_REASON_MIN}
                                 OR p_amount_ack IS DISTINCT FROM r.amount::text || ' ' || r.currency)
                THEN 'enhanced_review_required'
            WHEN (SELECT pg_catalog.count(*) FROM public.payment_recovery_events e WHERE e.result = 'recovered'
                  AND e.created_at > pg_catalog.now() - pg_catalog.make_interval(hours => 1))
                 >= {_M53.RECOVERY_RATE_PER_HOUR} THEN 'rate_limited'
        END;
        IF v_found AND r.payment_status = 'success' AND v_refusal IS NULL THEN
            v_result := 'already_paid';
        ELSIF v_refusal IS NULL THEN
            v_result := 'recovered';
            v_auto := NOT r.banned AND (r.has_hypersound OR (CASE WHEN r.has_voice THEN r.voice_approval_required
                WHEN r.has_media THEN r.media_approval_required ELSE r.text_approval_required END) IS FALSE);
            UPDATE public.donations SET payment_status = 'success', provider_payment_id = v_intent,
                moderation_status = CASE WHEN v_auto THEN 'auto_approved' ELSE 'pending' END,
                approved_at = CASE WHEN v_auto THEN pg_catalog.now() END,
                approved_by_label = CASE WHEN v_auto THEN 'system' END,
                approved_by_moderator_id = NULL,
                audio_scheduled_at = CASE WHEN v_auto THEN pg_catalog.now()
                    + pg_catalog.make_interval(secs => {_M53.AUDIO_DELAY_SECONDS}) END
            WHERE id = r.id;
            v_emitted := public.realtime_emit(r.streamer_id, 'new-donation', r.id, '{{}}'::jsonb);
            v_notify := public.job_enqueue('moderator_notify', r.id::text,
                pg_catalog.jsonb_build_object('donation_id', r.id::text),
                CASE WHEN v_auto THEN {_M53.AUDIO_DELAY_SECONDS} ELSE 0 END);
            IF v_auto THEN
                PERFORM public.job_enqueue('donation_audio', r.id::text,
                    pg_catalog.jsonb_build_object('donation_id', r.id::text), 0);
                PERFORM public.realtime_emit(r.streamer_id, 'goal-progress', NULL, '{{}}'::jsonb);
                PERFORM public.realtime_emit(r.streamer_id, 'leaderboard-updated', NULL, '{{}}'::jsonb);
            END IF;
            INSERT INTO public.system_alerts (source, severity, message, context)
            VALUES ('payments', CASE WHEN v_enhanced THEN 'critical' ELSE 'warning' END, 'payment_recovered',
                    pg_catalog.jsonb_build_object('kind', 'payment_recovered', 'provider', 'stripe',
                        'donation_id', r.id::text, 'order_id', r.order_id, 'provider_order_id', r.provider_order_id,
                        'payment_id', v_intent, 'account', 'stripe', 'amount_subunits', v_received::text,
                        'currency', r.currency, 'operator', pg_catalog.left(pg_catalog.btrim(p_operator), 80),
                        'enhanced_review', v_enhanced::text,
                        'new_donation_event', CASE WHEN v_emitted THEN 'written' ELSE 'skipped_retention' END,
                        'moderator_notify', CASE WHEN v_notify IS NOT NULL THEN 'queued' ELSE 'skipped_retention' END,
                        'session_sha256', pg_catalog.left(pg_catalog.encode(v_sha_session, 'hex'), 16),
                        'payment_intent_sha256', pg_catalog.left(pg_catalog.encode(v_sha_intent, 'hex'), 16),
                        'charge_sha256', pg_catalog.left(pg_catalog.encode(v_sha_charge, 'hex'), 16)));
        END IF;
        v_route := CASE WHEN v_refusal IN ('evidence_present', 'charge_refunded_or_disputed')
                        THEN 'evidence_reconciliation' WHEN v_refusal = 'sibling_paid' THEN 'refund_queue' END;
        IF v_route IS NOT NULL THEN  -- the operator learns where the money goes instead (OD-S08-4, S01 sibling rule)
            INSERT INTO public.system_alerts (source, severity, message, context)
            VALUES ('payments', 'warning', 'manual_review_required',
                    pg_catalog.jsonb_strip_nulls(pg_catalog.jsonb_build_object('kind', 'payment_recovery_refused',
                        'provider', 'stripe', 'refusal', v_refusal, 'route', v_route, 'donation_id', r.id::text,
                        'order_id', r.order_id, 'provider_order_id', r.provider_order_id, 'payment_id', v_intent,
                        'operator', pg_catalog.left(pg_catalog.btrim(p_operator), 80))));
        END IF;
        INSERT INTO public.payment_recovery_events (provider, donation_id, order_id, provider_order_id,
            provider_payment_id, account, amount_subunits, currency, order_status, provider_status, captured_count,
            order_sha256, payments_sha256, payment_sha256, provider_fetched_at, operator, reason, enhanced_review,
            result, refusal)
        VALUES ('stripe', CASE WHEN v_found THEN r.id END, p_order_id, v_session, v_intent, 'stripe', v_received,
                v_intent_currency, v_session_status, v_intent_status, CASE WHEN v_charge_captured THEN 1 END,
                v_sha_session, v_sha_intent, v_sha_charge, v_fetched, pg_catalog.btrim(p_operator),
                pg_catalog.btrim(p_reason), v_enhanced, v_result, v_refusal);
        RETURN pg_catalog.jsonb_strip_nulls(pg_catalog.jsonb_build_object('result', v_result, 'refusal', v_refusal,
            'route', v_route, 'donation_id', CASE WHEN v_found THEN r.id::text END, 'auto', v_auto,
            'enhanced_review', v_enhanced)
            || CASE WHEN v_result = 'recovered' THEN pg_catalog.jsonb_build_object(
                'new_donation_event', CASE WHEN v_emitted THEN 'written' ELSE 'skipped_retention' END,
                'moderator_notify', CASE WHEN v_notify IS NOT NULL THEN 'queued' ELSE 'skipped_retention' END)
               ELSE '{{}}'::jsonb END);
    END $$
"""


def _recovery_checks(which: int) -> None:
    for name, exprs in _RECOVERY_CHECKS.items():
        op.execute(f"ALTER TABLE public.payment_recovery_events DROP CONSTRAINT {name}, "
                   f"ADD CONSTRAINT {name} CHECK ({exprs[which]})")


def upgrade() -> None:
    checks = " OR ".join(f"(SELECT md5(prosrc) FROM pg_catalog.pg_proc WHERE proname = '{n}' "
                         f"AND pronamespace = 'public'::regnamespace) IS DISTINCT FROM '{m}'"
                         for n, m in PINS_BEFORE.items())
    op.execute(f"""
        DO $$
        BEGIN
            IF {checks} OR to_regprocedure('{ALERT_OLD}') IS NULL OR to_regprocedure('{HEARTBEAT_OLD}') IS NULL THEN
                RAISE EXCEPTION '0088 stopped: a body this revision replaces is not the one registered at 0085';
            END IF;
        END $$
    """)
    # ── the run record: provider and the reconciler coverage ──
    op.execute("ALTER TABLE public.payment_monitor_runs "
               "ADD COLUMN provider text NOT NULL DEFAULT 'razorpay' "
               "CONSTRAINT payment_monitor_runs_provider CHECK (provider IN ('razorpay', 'stripe')), "
               "ADD COLUMN covered_from timestamptz, ADD COLUMN covered_through timestamptz, "
               "ADD COLUMN watermark timestamptz, "
               "ADD CONSTRAINT payment_monitor_runs_coverage CHECK ("
               "(provider = 'razorpay' AND covered_from IS NULL AND covered_through IS NULL AND watermark IS NULL) "
               "OR (provider = 'stripe' AND NOT ok AND covered_from IS NULL AND covered_through IS NULL "
               "AND watermark IS NULL) "
               "OR (provider = 'stripe' AND ok AND covered_from < covered_through AND watermark IS NOT NULL))")
    op.execute("CREATE INDEX payment_monitor_runs_provider_idx ON public.payment_monitor_runs (provider, id)")
    # ── the monitor definers (the old signatures go: one function, one pin each) ──
    op.execute(f"DROP FUNCTION {ALERT_OLD}")
    op.execute(f"DROP FUNCTION {HEARTBEAT_OLD}")
    op.execute(ALERT_SQL)
    op.execute(COVERAGE_SQL)
    op.execute(HEARTBEAT_SQL)
    # ── the reconciler ──
    op.execute(FINDINGS_SQL)
    op.execute("CREATE INDEX stripe_reconciler_findings_payment_idx ON public.stripe_reconciler_findings "
               "(provider_payment_id)")
    op.execute(RESOLUTIONS_SQL)
    for table in ("stripe_reconciler_findings", "stripe_reconciler_resolutions"):
        for name, level, events in (("guard", "ROW", "UPDATE OR DELETE"), ("guard_truncate", "STATEMENT", "TRUNCATE")):
            op.execute(f"CREATE TRIGGER {table}_{name} BEFORE {events} ON public.{table} FOR EACH {level} "
                       "EXECUTE FUNCTION public.payment_evidence_guard()")
    op.execute(RECORD_SQL)
    op.execute(EXPIRY_SQL)
    op.execute(BLOCK_ROWS_NEW)
    op.execute(GATE_NEW)
    # ── recovery ──
    op.execute(POLICY_SQL)
    op.execute(f"INSERT INTO public.payment_recovery_policy (enhanced_review_inr, changed_by) "
               f"VALUES ({ENHANCED_REVIEW_INR}, 'migration 0088')")
    op.execute("CREATE TRIGGER payment_recovery_policy_guard BEFORE INSERT OR DELETE ON public.payment_recovery_policy "
               "FOR EACH ROW EXECUTE FUNCTION public.payment_evidence_guard()")  # one row: the owner may only UPDATE it
    op.execute("ALTER TABLE public.payment_recovery_events ADD COLUMN provider text NOT NULL DEFAULT 'razorpay' "
               "CONSTRAINT payment_recovery_events_provider CHECK (provider IN ('razorpay', 'stripe'))")
    _recovery_checks(1)
    op.execute(RECOVER_SQL)
    op.execute(READINESS_NEW)

    # ── privileges (0007's default privileges gave app / worker DML and readonly SELECT on new tables) ──
    for table in ("stripe_reconciler_findings", "stripe_reconciler_resolutions", "payment_recovery_policy"):
        op.execute(f"REVOKE ALL ON public.{table} FROM {EVERYONE}")
        op.execute(f"GRANT SELECT ON public.{table} TO hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(NEW_FUNCTIONS)} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {ALERT}, {HEARTBEAT}, {COVERAGE}, {RECORD}, {EXPIRY} TO hyperchat_paymonitor")
    op.execute(f"GRANT EXECUTE ON FUNCTION {COVERAGE} TO hyperchat_readonly")
    op.execute(f"GRANT EXECUTE ON FUNCTION {RECOVER} TO hyperchat_payrecovery")
    # the verifier reads these from 0088 on (I20-I22): their ACLs, unchanged, re-stated here so this revision decides
    # them (0084's view: readonly and ledger SELECT; 0071's pending evidence: readonly SELECT)
    op.execute(f"REVOKE ALL ON public.payment_payout_blocks FROM {EVERYONE}")
    op.execute("GRANT SELECT ON public.payment_payout_blocks TO hyperchat_readonly, hyperchat_ledger")
    op.execute(f"REVOKE ALL ON public.payment_integrity_pending FROM {EVERYONE}")
    op.execute("GRANT SELECT ON public.payment_integrity_pending TO hyperchat_readonly")
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_proc
                       WHERE oid IN ({', '.join(f"'{f}'::regprocedure" for f in NEW_FUNCTIONS)})
                         AND (proowner <> 'hyperchat_owner'::regrole OR NOT prosecdef
                              OR NOT proconfig @> ARRAY['search_path=pg_catalog, pg_temp'])) THEN
                RAISE EXCEPTION '0088 stopped: a new definer has the wrong owner, security or search path';
            END IF;
            IF has_function_privilege('hyperchat_app', '{RECOVER}', 'EXECUTE')
               OR has_function_privilege('hyperchat_paymonitor', '{RECOVER}', 'EXECUTE')
               OR has_function_privilege('hyperchat_payrecovery', '{RECORD}', 'EXECUTE')
               OR has_table_privilege('hyperchat_paymonitor', 'public.stripe_reconciler_findings', 'INSERT')
               OR has_table_privilege('hyperchat_ledger', 'public.stripe_reconciler_resolutions', 'INSERT') THEN
                RAISE EXCEPTION '0088 stopped: a runtime role holds a right beyond the design';
            END IF;
            IF NOT (public.payment_launch_readiness() -> 'problems') <@ (SELECT pg_catalog.jsonb_agg(x) FROM (VALUES
                    ('alerts_undelivered'), ('monitor_missing'), ('monitor_failing'), ('monitor_stale')) v(x)) THEN
                RAISE EXCEPTION '0088 stopped: readiness reports a structural problem after the upgrade';
            END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.payment_monitor_runs WHERE provider = 'stripe')
               OR EXISTS (SELECT 1 FROM public.stripe_reconciler_findings)
               OR EXISTS (SELECT 1 FROM public.payment_recovery_events WHERE provider = 'stripe')
               OR EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.context ->> 'kind' IN {_lit(KINDS)}) THEN
                RAISE EXCEPTION 'downgrade of 0088 stopped: a Stripe monitor run, finding, recovery event or alert '
                                'exists (rollback of a deployed migration is a restore)';
            END IF;
        END $$
    """)
    op.execute(READINESS_BEFORE)
    op.execute(f"DROP FUNCTION {RECOVER}")
    _recovery_checks(0)
    op.execute("ALTER TABLE public.payment_recovery_events DROP COLUMN provider")
    op.execute("DROP TABLE public.payment_recovery_policy")
    op.execute(GATE_BEFORE)
    op.execute(BLOCK_ROWS_BEFORE)
    op.execute(f"DROP FUNCTION {EXPIRY}, {RECORD}")
    op.execute("DROP TABLE public.stripe_reconciler_resolutions, public.stripe_reconciler_findings")
    op.execute(f"DROP FUNCTION {HEARTBEAT}, {COVERAGE}, {ALERT}")
    op.execute(_M54.HEARTBEAT_SQL)
    op.execute(_M69.ALERT_NEW.replace("\nCREATE OR REPLACE FUNCTION ", "\nCREATE FUNCTION ", 1))
    op.execute(f"REVOKE ALL ON FUNCTION {ALERT_OLD}, {HEARTBEAT_OLD} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {ALERT_OLD}, {HEARTBEAT_OLD} TO hyperchat_paymonitor")
    op.execute("DROP INDEX public.payment_monitor_runs_provider_idx")
    op.execute("ALTER TABLE public.payment_monitor_runs DROP CONSTRAINT payment_monitor_runs_coverage, "
               "DROP COLUMN watermark, DROP COLUMN covered_through, DROP COLUMN covered_from, DROP COLUMN provider")
