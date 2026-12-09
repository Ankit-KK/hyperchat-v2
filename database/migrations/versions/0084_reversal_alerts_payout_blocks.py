"""Stripe reversals B (W4): reversal alerts, payout blocks and the fail-closed payout clearance (OD-5), the evaluation
failure fact (OD-7), Razorpay parity alerts (OD-8 (a)) and the refund-evidence alert (OD-S01-2).

Revision ID: 0084  (reserved for W4 B by the coordinator, 2026-12-06; the final number is set when the PR opens)
Revises: 0083 (main's head; re-pointed to the newest merged migration at each merge)

Owner approval 2026-12-05 (register Section 0) and 2026-12-06 (OD-5 mechanism: D:\\tmp\\hyperchat-w4\\
OD5-FAIL-CLOSED-DESIGN.md section 2; no V2 money is paid by any process before G5 and a cutover approval). Nothing
here pays, settles, activates or changes what is reversed: Stripe disputes stay held (0071), Razorpay behaviour is
unchanged, no receive definer is re-rendered.

Objects (owner-owned, search path pg_catalog, pg_temp; every name schema-qualified):
* payment_payout_block_rows()  SECURITY DEFINER, STABLE. One row per paid V2 donation (Razorpay or Stripe) and reason
      it must not be paid out, derived only from signed evidence, the PAY-15 state and the evaluation facts. Nothing
      sets or clears a block: a row disappears only when its condition is false. Reasons:
        chargeback_open    a current dispute of the completing payment, open / under_review / action_required, phase
                           chargeback, fraud or unknown                                  at risk: captured (OD-4 (a))
        chargeback_appeal  the same in phase pre_arbitration / arbitration              at risk: captured
        inquiry_open       the same in phase retrieval (no funds moved yet)             at risk: 0
        refund_pending     a current refund of the completing payment, pending          at risk: its amount
        accounting_hold    donation_reversals.hold IS NOT NULL (any PAY-15 hold)        at risk: captured - applied
        evaluation_pending the donation has current evidence whose fingerprint (payment_evidence_fp, 0034) is not the
                           one it was last evaluated on: accounting off / frozen, a failed evaluation (OD-7) or one
                           not yet run                                                  at risk: captured
      Columns (frozen for the payout path, Q2): donation_id, streamer_id, provider, reason, amount_at_risk_paise
      (charge-currency minor units), currency, provider_ref (NULL for the two donation-level reasons), since.
* payment_payout_blocks  the view over it (SELECT: hyperchat_readonly, hyperchat_ledger).
* payment_payout_gate()  SECURITY DEFINER, STABLE: one row per provider (provider, ok, reasons, as_of). Not ok while
      PAY-15 accounting is not 'active' (accounting_not_active), the last payment monitor run is missing, failed or
      older than 15 minutes, or the same of the reversal monitor's own runs (monitor_stale), an evaluation is pending
      for more than 10 minutes (evaluation_backlog), that provider has an unresolved integrity_mismatch or
      account_mismatch webhook event (coordinator refinement 2b under OD-5), or, for Stripe, until W8's reconciler
      exists (no_reconciler, OD-9). The first two are global: red on every provider's row. EXECUTE: readonly, ledger,
      paymonitor.
* payment_evidence_mismatch_resolutions  append-only (0034's guard); the owner alone INSERTs one per mismatch webhook
      event, with why it is harmless (20-500 chars) and who recorded it; readonly SELECT. A resolved event no longer
      closes the gate.
* payout_blocks_in_force(streamer, as_of)  SECURITY DEFINER, STABLE, EXECUTE owner only: the predicate the payout
      path's build calls (D:\\tmp\\hyperchat-payout-path\\DESIGN.md section 2). Rows (scope, donation_id, reason,
      since, detail <= 200 chars): scope 'creator', reason gate_closed, for each closed provider gate with a paid V2
      donation of the creator created up to as_of; scope 'donation' for each block row of such a donation. Empty
      means no block; NULL arguments raise (an error means blocked).
* payment_payout_clearances (append-only, 0034's payment_accounting_append_only) and
  payment_payout_clearance_issue(from, to, valid_for)  SECURITY DEFINER, EXECUTE hyperchat_ledger (and the owner's
      CLI): the OD-5 clearance, an ALLOW-list. Refuses (HC084) unless some provider's gate is ok; lists only paid V2
      donations created in (from, to] of a provider whose gate is ok and that have no block row, with the
      fingerprint and applied reversal each was cleared on; returns the file text and its SHA-256, both recorded.
  payment_payout_clearance_check(id, sha256)  SECURITY DEFINER, STABLE, EXECUTE readonly and ledger: ok only when the
      clearance exists, the digest is the recorded one, it is not past valid_until, every provider it covers still has
      an open gate, and no listed donation is now blocked, has changed evidence, a changed reversal or is no longer
      paid. A missing, edited or stale file therefore pays nothing; nothing relies on an operator remembering a file.
* payment_accounting_settle_failed(donation, sqlstate)  SECURITY DEFINER, EXECUTE hyperchat_app (OD-7): called by
      the API after it rolled back to its settle savepoint. Writes payment_reversal_failed (critical) only if the fact
      holds (accounting active, a V2 donation, its current fingerprint not evaluated), once per (donation, fp).
* payment_reversal_monitor(refund_threshold_inr_paise)  SECURITY DEFINER, EXECUTE hyperchat_paymonitor: run by
      app.paymonitor each run; writes the alerts below (both providers: OD-8 (a) parity without a receive re-render).
      Every alert carries context kind + key; once per key (the key names the fact); ids, codes and amounts only.
      Disputes, refunds and unattributed evidence received in the last 7 days only (the first run on a database
      with history does not replay it; payment-integrity-report lists everything).
* payment_reversal_monitor_runs  the reversal monitor's own run record (readonly SELECT; 30 days kept), so a failure of
      it closes the payout gate without failing the capture monitor's run (payment_launch_readiness, checkout).
  payment_reversal_monitor_failed(error)  SECURITY DEFINER, EXECUTE hyperchat_paymonitor: records a failed run and
      raises payment_payout_gate_closed (provider 'all', reasons monitor_stale) once per hour.
* system_alerts_kind_key_idx  the dedupe lookup.

Alert kinds (source payments_reversals; app.alerts.DB_ONLY_KINDS): payment_dispute_opened, payment_dispute_closed,
payment_dispute_funds_withdrawn, payment_refund_succeeded (OD-3 (a): error when full or at or above the threshold,
info otherwise), payment_refund_failed, payment_reversal_held, payment_reversal_failed, payment_accounting_backlog,
payment_evidence_unattributed, payment_refund_evidence_overdue (OD-S01-2), payment_payout_gate_closed (critical; the
reversal monitor raises it once per provider, reason set and UTC day while a gate stays closed, and at once when the
reasons change; a failed monitor run raises it once per hour).

Downgrade refuses while any clearance, mismatch resolution or alert of these kinds exists.
"""

from alembic import op

revision = "0084"
down_revision = "0083"
branch_labels = None
depends_on = None

RUNTIME = ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
           "hyperchat_readonly", "hyperchat_payrecovery", "hyperchat_paymonitor", "hyperchat_alertdelivery",
           "hyperchat_rates", "hyperchat_ledger", "hyperchat_invoice_scan")  # 0077's scanner role too
EVERYONE = ", ".join(RUNTIME) + ", PUBLIC"
SOURCE = "payments_reversals"
KINDS = ("payment_dispute_opened", "payment_dispute_closed", "payment_dispute_funds_withdrawn",
         "payment_refund_succeeded", "payment_refund_failed", "payment_reversal_held", "payment_reversal_failed",
         "payment_accounting_backlog", "payment_evidence_unattributed", "payment_refund_evidence_overdue",
         "payment_payout_gate_closed")
REASONS = ("chargeback_open", "chargeback_appeal", "inquiry_open", "refund_pending", "accounting_hold",
           "evaluation_pending")
GATE_REASONS = ("accounting_not_active", "monitor_stale", "evaluation_backlog", "integrity_mismatch",
                "account_mismatch", "no_reconciler")
MISMATCH_OUTCOMES = ("integrity_mismatch", "account_mismatch")  # payment_webhook_events.outcome (0029 / 0053)
MONITOR_FRESH_MINUTES = 15  # 0054's readiness rule
BACKLOG_MINUTES = 10
UNATTRIBUTED_MINUTES = 60
MAX_VALID = "7 days"
MAX_PERIOD = "93 days"

BLOCK_ROWS = "public.payment_payout_block_rows()"
GATE = "public.payment_payout_gate()"
ISSUE = "public.payment_payout_clearance_issue(timestamp with time zone, timestamp with time zone, interval)"
CHECK = "public.payment_payout_clearance_check(uuid, text)"
SETTLE_FAILED = "public.payment_accounting_settle_failed(uuid, text)"
MONITOR = "public.payment_reversal_monitor(bigint)"
MONITOR_FAILED = "public.payment_reversal_monitor_failed(text)"
IN_FORCE = "public.payout_blocks_in_force(uuid, timestamp with time zone)"
FUNCTIONS = (BLOCK_ROWS, GATE, ISSUE, CHECK, SETTLE_FAILED, MONITOR, MONITOR_FAILED, IN_FORCE)
LOOKBACK = "7 days"  # the monitor alerts evidence received in this window (older: payment-integrity-report)
SEC = "SECURITY DEFINER SET search_path = pg_catalog, pg_temp"
V2_PAID = ("d.payment_status = 'success' AND d.legacy_source_table IS NULL AND d.payment_account IS NOT NULL "
           "AND d.provider_order_id IS NOT NULL")


def _lit(values) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


def _alert(kind: str, key: str, severity: str, code: str, context: str, counter: str | None = None) -> str:
    """Insert one alert of `kind` unless one with the same key exists (the caller holds the run's advisory lock)."""
    count = f"\n                {counter} := {counter} + 1;" if counter else ""
    return f"""IF NOT EXISTS (SELECT 1 FROM public.system_alerts a
                           WHERE a.context ->> 'kind' = '{kind}' AND a.context ->> 'key' = {key}) THEN
                INSERT INTO public.system_alerts (source, severity, message, context)
                VALUES ('{SOURCE}', {severity}, {code},
                        pg_catalog.jsonb_strip_nulls({context}  -- kind and key are set last: never overwritten
                                                     || pg_catalog.jsonb_build_object('kind', '{kind}', 'key', {key})));{count}
            END IF;"""


BLOCK_ROWS_SQL = f"""
    CREATE FUNCTION {BLOCK_ROWS}
    RETURNS TABLE (donation_id uuid, streamer_id uuid, provider text, reason text, amount_at_risk_paise bigint,
                   currency text, provider_ref text, since timestamp with time zone)
    LANGUAGE sql STABLE {SEC} AS $$
        WITH paid AS (
            SELECT d.id, d.streamer_id, d.payment_provider::text AS provider, d.provider_payment_id,
                   d.currency::text AS currency, (d.amount * 100)::bigint AS captured
            FROM public.donations d
            WHERE {V2_PAID}),
        ev AS (  -- the donation's own evidence: its completing payment only (a duplicate capture is not its money)
            SELECT c.donation_id, c.kind, c.phase, c.status, c.amount_paise, c.provider_ref, c.received_at
            FROM public.payment_integrity_current c JOIN paid p ON p.id = c.donation_id
                                                                AND c.provider_payment_id = p.provider_payment_id)
        SELECT p.id, p.streamer_id, p.provider, x.reason, x.amount, p.currency, x.ref, x.since
        FROM paid p
        JOIN LATERAL (
            SELECT CASE WHEN e.phase = 'retrieval' THEN 'inquiry_open'
                        WHEN e.phase IN ('pre_arbitration', 'arbitration') THEN 'chargeback_appeal'
                        ELSE 'chargeback_open' END,
                   CASE WHEN e.phase = 'retrieval' THEN 0::bigint ELSE p.captured END, e.provider_ref, e.received_at
            FROM ev e
            WHERE e.donation_id = p.id AND e.kind = 'dispute' AND e.status IN ('open', 'under_review', 'action_required')
            UNION ALL
            SELECT 'refund_pending', LEAST(coalesce(e.amount_paise, p.captured), p.captured), e.provider_ref,
                   e.received_at
            FROM ev e WHERE e.donation_id = p.id AND e.kind = 'refund' AND e.status = 'pending'
            UNION ALL
            SELECT 'accounting_hold', GREATEST(p.captured - r.applied_reversed_paise, 0), NULL, r.evaluated_at
            FROM public.donation_reversals r WHERE r.donation_id = p.id AND r.hold IS NOT NULL
            UNION ALL
            SELECT 'evaluation_pending', p.captured, NULL,
                   (SELECT max(i.recorded_at) FROM public.payment_integrity_events i WHERE i.donation_id = p.id)
            WHERE EXISTS (SELECT 1 FROM public.payment_integrity_current c WHERE c.donation_id = p.id)
              AND NOT EXISTS (SELECT 1 FROM public.donation_accounting_evaluations a
                              WHERE a.donation_id = p.id AND a.evidence_fp = public.payment_evidence_fp(p.id))
        ) AS x(reason, amount, ref, since) ON true
    $$
"""

RESOLUTIONS_SQL = """
    CREATE TABLE public.payment_evidence_mismatch_resolutions (
        webhook_event_id uuid PRIMARY KEY REFERENCES public.payment_webhook_events (id),
        reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 20 AND 500),
        resolved_by text NOT NULL DEFAULT session_user,
        resolved_at timestamptz NOT NULL DEFAULT now()
    )
"""

IN_FORCE_SQL = f"""
    CREATE FUNCTION {IN_FORCE.replace("(uuid, timestamp with time zone)",
                                      "(p_streamer uuid, p_as_of timestamp with time zone)")}
    RETURNS TABLE (scope text, donation_id uuid, reason text, since timestamp with time zone, detail text)
    LANGUAGE plpgsql STABLE {SEC} AS $$
    BEGIN
        IF p_streamer IS NULL OR p_as_of IS NULL THEN
            RAISE EXCEPTION 'payout_blocks_in_force: a streamer and an as-of time are required'
                USING ERRCODE = 'invalid_parameter_value';
        END IF;
        RETURN QUERY
        -- a closed gate blocks the whole creator when it has a paid V2 donation of that provider up to as_of
        SELECT 'creator'::text, NULL::uuid, 'gate_closed'::text, g.as_of,
               pg_catalog.left(g.provider || ': ' || pg_catalog.array_to_string(g.reasons, ','), 200)
        FROM {GATE} g
        WHERE NOT g.ok
          AND EXISTS (SELECT 1 FROM public.donations d WHERE d.streamer_id = p_streamer
                        AND d.payment_provider::text = g.provider AND d.created_at <= p_as_of AND {V2_PAID})
        UNION ALL
        SELECT 'donation'::text, b.donation_id, b.reason, b.since,
               pg_catalog.left(b.provider || ' ' || coalesce(b.provider_ref, '-') || ' at risk '
                               || b.amount_at_risk_paise::text || ' ' || b.currency, 200)
        FROM {BLOCK_ROWS} b JOIN public.donations d ON d.id = b.donation_id
        WHERE b.streamer_id = p_streamer AND d.created_at <= p_as_of;
    END $$
"""

GATE_SQL = f"""
    CREATE FUNCTION {GATE}
    RETURNS TABLE (provider text, ok boolean, reasons text[], as_of timestamp with time zone)
    LANGUAGE plpgsql STABLE {SEC} AS $$
    DECLARE
        v_state text;
        v_last record;
        v_common text[] := '{{}}';
        v_backlog text[];
        v_mismatch text[];
        v_reasons text[];
        p text;
    BEGIN
        SELECT s.state INTO v_state FROM public.payment_accounting_state s;
        IF v_state IS DISTINCT FROM 'active' THEN
            v_common := v_common || 'accounting_not_active'::text;
        END IF;
        SELECT m.ok, m.finished_at INTO v_last FROM public.payment_monitor_runs m ORDER BY m.id DESC LIMIT 1;
        IF NOT FOUND OR NOT v_last.ok
           OR v_last.finished_at < pg_catalog.now() - interval '{MONITOR_FRESH_MINUTES} minutes' THEN
            v_common := v_common || 'monitor_stale'::text;  -- the alerting path is down: nothing can be trusted
        ELSE  -- the reversal monitor has its own run record (never payment_launch_readiness's: checkout is unchanged)
            SELECT m.ok, m.finished_at INTO v_last FROM public.payment_reversal_monitor_runs m ORDER BY m.id DESC LIMIT 1;
            IF NOT FOUND OR NOT v_last.ok
               OR v_last.finished_at < pg_catalog.now() - interval '{MONITOR_FRESH_MINUTES} minutes' THEN
                v_common := v_common || 'monitor_stale'::text;
            END IF;
        END IF;
        SELECT pg_catalog.array_agg(DISTINCT b.provider) INTO v_backlog FROM {BLOCK_ROWS} b
        WHERE b.reason = 'evaluation_pending' AND b.since < pg_catalog.now() - interval '{BACKLOG_MINUTES} minutes';
        -- signed evidence the receive path could not accept as this donation's (a wrong signer or an inconsistent
        -- body): its payout effect is unknown until the owner records why it is harmless (no lookback, no expiry)
        -- shortcut: a scan of payment_webhook_events per call; add a partial index on outcome if the gate gets slow
        SELECT pg_catalog.array_agg(DISTINCT e.provider || '/' || e.outcome) INTO v_mismatch
        FROM public.payment_webhook_events e
        WHERE e.outcome IN {_lit(MISMATCH_OUTCOMES)}
          AND NOT EXISTS (SELECT 1 FROM public.payment_evidence_mismatch_resolutions r WHERE r.webhook_event_id = e.id);
        FOREACH p IN ARRAY ARRAY['razorpay', 'stripe'] LOOP
            v_reasons := v_common;
            IF p = ANY (coalesce(v_backlog, '{{}}')) THEN
                v_reasons := v_reasons || 'evaluation_backlog'::text;
            END IF;
            IF p || '/integrity_mismatch' = ANY (coalesce(v_mismatch, '{{}}')) THEN
                v_reasons := v_reasons || 'integrity_mismatch'::text;
            END IF;
            IF p || '/account_mismatch' = ANY (coalesce(v_mismatch, '{{}}')) THEN
                v_reasons := v_reasons || 'account_mismatch'::text;
            END IF;
            IF p = 'stripe' THEN
                v_reasons := v_reasons || 'no_reconciler'::text;  -- W8 (OD-9) replaces this with its watermark
            END IF;
            provider := p;
            ok := pg_catalog.cardinality(v_reasons) = 0;
            reasons := v_reasons;
            as_of := pg_catalog.now();
            RETURN NEXT;
        END LOOP;
    END $$
"""

CLEARANCES_SQL = f"""
    CREATE TABLE public.payment_payout_clearances (
        id uuid PRIMARY KEY,
        issued_at timestamptz NOT NULL DEFAULT now(),
        valid_until timestamptz NOT NULL,
        period_from timestamptz NOT NULL,
        period_to timestamptz NOT NULL,
        providers text[] NOT NULL CHECK (providers <@ ARRAY['razorpay', 'stripe'] AND cardinality(providers) > 0),
        items jsonb NOT NULL CHECK (jsonb_typeof(items) = 'array'),
        row_count integer NOT NULL CHECK (row_count >= 0),
        sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{{64}}$'),
        database text NOT NULL,
        issued_by text NOT NULL DEFAULT session_user,
        CONSTRAINT payment_payout_clearances_window CHECK (
            valid_until > issued_at AND valid_until <= issued_at + interval '{MAX_VALID}' AND period_from < period_to
            AND period_to <= issued_at)
    )
"""

ISSUE_SQL = f"""
    CREATE FUNCTION {ISSUE.replace("(timestamp with time zone, timestamp with time zone, interval)",
                                   "(p_from timestamp with time zone, p_to timestamp with time zone, "
                                   "p_valid_for interval)")}
    RETURNS TABLE (clearance_id uuid, valid_until timestamp with time zone, row_count integer, sha256 text, csv text)
    LANGUAGE plpgsql {SEC} AS $$
    DECLARE
        v_open text[];
        v_id uuid := pg_catalog.gen_random_uuid();
        v_now timestamptz := pg_catalog.now();
        v_until timestamptz;
        v_items jsonb;
        v_body text;
        v_n integer;
        v_csv text;
        v_sha text;
    BEGIN
        IF p_from IS NULL OR p_to IS NULL OR p_from >= p_to OR p_to > v_now OR p_to - p_from > interval '{MAX_PERIOD}' THEN
            RAISE EXCEPTION 'a clearance period is from < to <= now, at most {MAX_PERIOD}' USING ERRCODE = '22023';
        END IF;
        IF p_valid_for IS NULL OR p_valid_for <= interval '0' OR p_valid_for > interval '{MAX_VALID}' THEN
            RAISE EXCEPTION 'a clearance is valid for more than 0 and at most {MAX_VALID}' USING ERRCODE = '22023';
        END IF;
        PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('hyperchat:payout-clearance', 0));
        SELECT pg_catalog.array_agg(g.provider ORDER BY g.provider) INTO v_open FROM {GATE} g WHERE g.ok;
        IF v_open IS NULL THEN
            RAISE EXCEPTION 'payout gate closed for every provider: nothing is cleared' USING ERRCODE = 'HC084';
        END IF;
        v_until := v_now + p_valid_for;
        WITH blocked AS (SELECT DISTINCT b.donation_id FROM {BLOCK_ROWS} b),
        cleared AS (
            SELECT d.id, d.streamer_id, d.payment_provider::text AS provider, d.currency::text AS currency,
                   (d.amount * 100)::bigint AS captured, coalesce(r.applied_reversed_paise, 0) AS reversed,
                   public.payment_evidence_fp(d.id) AS fp
            FROM public.donations d LEFT JOIN public.donation_reversals r ON r.donation_id = d.id
            WHERE {V2_PAID} AND d.created_at > p_from AND d.created_at <= p_to
              AND d.payment_provider::text = ANY (v_open)
              AND NOT EXISTS (SELECT 1 FROM blocked b WHERE b.donation_id = d.id))
        SELECT coalesce(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_array(c.id, c.fp, c.reversed)
                                             ORDER BY c.streamer_id, c.id), '[]'::jsonb),
               coalesce(pg_catalog.string_agg(pg_catalog.concat_ws(',', c.id, c.streamer_id, c.provider, c.currency,
                                                                   c.captured, c.reversed), E'\\n'
                                              ORDER BY c.streamer_id, c.id) || E'\\n', ''),
               pg_catalog.count(*)
          INTO v_items, v_body, v_n FROM cleared c;
        v_csv := '# hyperchat payout clearance ' || v_id || ' database ' || pg_catalog.current_database()
                 || ' issued ' || pg_catalog.to_char(v_now AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')
                 || ' valid_until ' || pg_catalog.to_char(v_until AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')
                 || ' providers ' || pg_catalog.array_to_string(v_open, ',') || E'\\n'
                 || E'donation_id,streamer_id,provider,currency,captured_minor,reversed_minor\\n' || v_body;
        v_sha := pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(v_csv, 'UTF8')), 'hex');
        INSERT INTO public.payment_payout_clearances (id, issued_at, valid_until, period_from, period_to, providers,
                                                      items, row_count, sha256, database)
        VALUES (v_id, v_now, v_until, p_from, p_to, v_open, v_items, v_n, v_sha, pg_catalog.current_database());
        RETURN QUERY SELECT v_id, v_until, v_n, v_sha, v_csv;
    END $$
"""

CHECK_SQL = f"""
    CREATE FUNCTION {CHECK.replace("(uuid, text)", "(p_id uuid, p_sha256 text)")}
    RETURNS TABLE (ok boolean, reasons text[])
    LANGUAGE plpgsql STABLE {SEC} AS $$
    DECLARE
        c record;
        v text[] := '{{}}';
    BEGIN
        SELECT * INTO c FROM public.payment_payout_clearances x WHERE x.id = p_id;
        IF NOT FOUND THEN
            RETURN QUERY SELECT false, ARRAY['unknown_clearance']::text[];
            RETURN;
        END IF;
        IF p_sha256 IS DISTINCT FROM c.sha256 THEN
            v := v || 'digest_mismatch'::text;
        END IF;
        IF pg_catalog.now() > c.valid_until THEN
            v := v || 'expired'::text;
        END IF;
        IF EXISTS (SELECT 1 FROM {GATE} g WHERE g.provider = ANY (c.providers) AND NOT g.ok) THEN
            v := v || 'gate_closed'::text;
        END IF;
        -- one pass over the listed donations (a STABLE function: no temporary table)
        v := v || ARRAY(
            WITH items AS (
                SELECT (x ->> 0)::uuid AS id, x ->> 1 AS fp, (x ->> 2)::bigint AS reversed
                FROM pg_catalog.jsonb_array_elements(c.items) AS x),
            blocked AS (SELECT DISTINCT b.donation_id FROM {BLOCK_ROWS} b),
            facts AS (
                SELECT bool_or(EXISTS (SELECT 1 FROM blocked b WHERE b.donation_id = i.id)) AS blocked,
                       bool_or(public.payment_evidence_fp(i.id) IS DISTINCT FROM i.fp) AS evidence,
                       bool_or(coalesce((SELECT r.applied_reversed_paise FROM public.donation_reversals r
                                         WHERE r.donation_id = i.id), 0) <> i.reversed) AS reversal,
                       bool_or(NOT EXISTS (SELECT 1 FROM public.donations d WHERE d.id = i.id AND {V2_PAID})) AS unpaid
                FROM items i)
            SELECT u.reason FROM facts f, LATERAL (VALUES (1, 'donation_blocked', f.blocked),
                                                         (2, 'evidence_changed', f.evidence),
                                                         (3, 'reversal_changed', f.reversal),
                                                         (4, 'donation_not_paid', f.unpaid)) AS u(n, reason, hit)
            WHERE u.hit ORDER BY u.n);
        RETURN QUERY SELECT pg_catalog.cardinality(v) = 0, v;
    END $$
"""

SETTLE_FAILED_SQL = f"""
    CREATE FUNCTION {SETTLE_FAILED.replace("(uuid, text)", "(p_donation uuid, p_sqlstate text)")}
    RETURNS boolean LANGUAGE plpgsql {SEC} AS $$
    DECLARE
        d record;
        v_fp text;
        v_key text;
        v_alerted integer := 0;
    BEGIN
        IF (SELECT s.state FROM public.payment_accounting_state s) IS DISTINCT FROM 'active' THEN
            RETURN false;  -- nothing is evaluated while off / frozen: the gate and the blocks already say so
        END IF;
        SELECT x.id, x.streamer_id, x.payment_provider::text AS provider INTO d FROM public.donations x
        WHERE x.id = p_donation AND x.legacy_source_table IS NULL AND x.payment_account IS NOT NULL
          AND x.provider_order_id IS NOT NULL;
        IF NOT FOUND THEN
            RETURN false;
        END IF;
        v_fp := public.payment_evidence_fp(p_donation);
        IF EXISTS (SELECT 1 FROM public.donation_accounting_evaluations e
                   WHERE e.donation_id = p_donation AND e.evidence_fp = v_fp) THEN
            RETURN false;  -- this evidence was evaluated: not a failure of it
        END IF;
        v_key := p_donation::text || ':' || v_fp;
        PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('hyperchat:reversal-alert:' || v_key, 0));
        {_alert("payment_reversal_failed", "v_key", "'critical'", "'evaluation_failed'",
                "pg_catalog.jsonb_build_object('donation_id', d.id::text, 'streamer_id', d.streamer_id::text, "
                "'provider', d.provider, 'sqlstate', CASE WHEN p_sqlstate ~ '^[0-9A-Z]{5}$' THEN p_sqlstate END)", "v_alerted")}
        RETURN v_alerted > 0;
    END $$
"""

_DISPUTE_CTX = ("pg_catalog.jsonb_build_object('provider', r.provider, 'provider_ref', r.provider_ref, "
                "'payment_id', r.provider_payment_id, 'donation_id', r.donation_id::text, "
                "'streamer_id', r.streamer_id::text, 'phase', r.phase, 'status', r.status, "
                "'amount_paise', r.amount_paise::text, 'currency', r.currency)")

MONITOR_SQL = f"""
    CREATE FUNCTION {MONITOR.replace("(bigint)", "(p_refund_threshold_inr_paise bigint)")}
    RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
    DECLARE
        r record;
        n_opened integer := 0;
        n_closed integer := 0;
        n_withdrawn integer := 0;
        n_refunded integer := 0;
        n_refund_failed integer := 0;
        n_held integer := 0;
        n_backlog integer := 0;
        n_unattributed integer := 0;
        n_overdue integer := 0;
        n_gate integer := 0;
        v_key text;
        v_hour text := pg_catalog.to_char(pg_catalog.date_trunc('hour', pg_catalog.now() AT TIME ZONE 'UTC'),
                                          'YYYY-MM-DD"T"HH24"Z"');
        v_day text := pg_catalog.to_char(pg_catalog.now() AT TIME ZONE 'UTC', 'YYYY-MM-DD');
    BEGIN
        IF p_refund_threshold_inr_paise IS NULL OR p_refund_threshold_inr_paise < 0 THEN
            RAISE EXCEPTION 'the refund alert threshold is a non-negative INR paise amount' USING ERRCODE = '22023';
        END IF;
        PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('hyperchat:reversal-monitor', 0));

        -- disputes and refunds (both providers): the current state of every reference
        -- payment_integrity_current has no provider column: the reference's own events carry it
        FOR r IN SELECT (SELECT w.provider FROM public.payment_integrity_events w
                         WHERE w.provider_ref = c.provider_ref LIMIT 1) AS provider, c.kind, c.provider_ref, c.provider_payment_id, c.donation_id, c.phase, c.status,
                        c.amount_paise, c.currency, d.streamer_id,
                        EXISTS (SELECT 1 FROM public.payment_integrity_events w
                                WHERE w.provider_ref = c.provider_ref AND (coalesce(w.bt_withdrawals, 0) > 0
                                      OR coalesce(w.amount_deducted_paise, 0) > 0)) AS withdrawn,
                        d.amount AS d_amount, d.amount_inr AS d_amount_inr,
                        (d.provider_payment_id IS NOT DISTINCT FROM c.provider_payment_id) AS own
                 FROM public.payment_integrity_current c LEFT JOIN public.donations d ON d.id = c.donation_id
                 WHERE c.received_at > pg_catalog.now() - interval '{LOOKBACK}'
        LOOP
            IF r.kind = 'dispute' THEN
                v_key := r.provider_ref;
                {_alert("payment_dispute_opened", "v_key",
                        "CASE WHEN r.phase = 'retrieval' THEN 'error' ELSE 'critical' END", "'dispute_opened'",
                        _DISPUTE_CTX, "n_opened")}
                IF r.status IN ('won', 'lost', 'closed') THEN
                    v_key := r.provider_ref || ':' || r.status;
                    {_alert("payment_dispute_closed", "v_key",
                            "CASE WHEN r.status = 'lost' THEN 'critical' ELSE 'error' END", "'dispute_' || r.status",
                            _DISPUTE_CTX, "n_closed")}
                END IF;
                IF r.withdrawn THEN
                    v_key := r.provider_ref;
                    {_alert("payment_dispute_funds_withdrawn", "v_key", "'critical'", "'funds_withdrawn'",
                            _DISPUTE_CTX, "n_withdrawn")}
                END IF;
            ELSIF r.status = 'processed' THEN
                v_key := r.provider_ref;
                -- OD-3 (a): error when full, or at or above the threshold in INR (pro rata of amount_inr); a refund
                -- that is not of a donation's own completing payment is always an error
                {_alert("payment_refund_succeeded", "v_key",
                        "CASE WHEN NOT r.own OR r.d_amount IS NULL OR r.d_amount <= 0 OR r.amount_paise IS NULL "
                        "OR r.amount_paise >= (r.d_amount * 100)::bigint "
                        "OR r.amount_paise * r.d_amount_inr / r.d_amount >= p_refund_threshold_inr_paise "
                        "THEN 'error' ELSE 'info' END", "'refund_succeeded'", _DISPUTE_CTX, "n_refunded")}
            ELSIF r.status = 'failed' AND EXISTS (
                    SELECT 1 FROM public.payment_integrity_events e
                    WHERE e.provider_ref = r.provider_ref AND e.kind = 'refund' AND e.status = 'processed') THEN
                v_key := r.provider_ref;
                {_alert("payment_refund_failed", "v_key", "'error'", "'refund_failed'", _DISPUTE_CTX,
                        "n_refund_failed")}
            END IF;
        END LOOP;

        -- PAY-15 holds: once per donation, hold and evidence
        FOR r IN SELECT dr.donation_id, dr.hold, d.streamer_id, d.payment_provider::text AS provider,
                        public.payment_evidence_fp(dr.donation_id) AS fp
                 FROM public.donation_reversals dr JOIN public.donations d ON d.id = dr.donation_id
                 WHERE dr.hold IS NOT NULL
        LOOP
            v_key := r.donation_id::text || ':' || r.hold || ':' || r.fp;
            {_alert("payment_reversal_held", "v_key", "'error'", "r.hold",
                    "pg_catalog.jsonb_build_object('donation_id', r.donation_id::text, 'streamer_id', "
                    "r.streamer_id::text, 'provider', r.provider, 'hold', r.hold)", "n_held")}
        END LOOP;

        -- OD-7: evaluations pending past the grace period (the sweep re-drives them); once per hour
        SELECT pg_catalog.count(DISTINCT b.donation_id) AS n, pg_catalog.min(b.since) AS oldest INTO r
        FROM {BLOCK_ROWS} b
        WHERE b.reason = 'evaluation_pending' AND b.since < pg_catalog.now() - interval '{BACKLOG_MINUTES} minutes';
        IF r.n > 0 THEN
            v_key := v_hour;
            {_alert("payment_accounting_backlog", "v_key", "'critical'", "'evaluation_backlog'",
                    "pg_catalog.jsonb_build_object('donations', r.n::text, 'oldest', r.oldest::text)", "n_backlog")}
        END IF;

        -- evidence no donation holds yet (Stripe, ahead of its completion) past an hour, and inconsistent evidence
        FOR r IN SELECT p.webhook_event_id AS id, p.kind, p.provider_ref, p.provider_payment_id
                 FROM public.payment_integrity_pending p
                 WHERE p.received_at < pg_catalog.now() - interval '{UNATTRIBUTED_MINUTES} minutes'
                   AND p.received_at > pg_catalog.now() - interval '{LOOKBACK}'
                   AND NOT EXISTS (SELECT 1 FROM public.payment_integrity_events e
                                   WHERE e.webhook_event_id = p.webhook_event_id)
                 UNION ALL
                 SELECT e.webhook_event_id, e.kind, e.provider_ref, e.provider_payment_id
                 FROM public.payment_integrity_events e
                 WHERE (e.match_type = 'none' OR NOT e.consistent)
                   AND e.recorded_at > pg_catalog.now() - interval '{LOOKBACK}'
        LOOP
            v_key := r.id::text;
            {_alert("payment_evidence_unattributed", "v_key",
                    "CASE WHEN r.kind = 'dispute' THEN 'critical' ELSE 'error' END", "'evidence_unattributed'",
                    "pg_catalog.jsonb_build_object('webhook_event_id', r.id::text, 'evidence_kind', r.kind, "
                    "'provider_ref', r.provider_ref, 'payment_id', r.provider_payment_id)", "n_unattributed")}
        END LOOP;

        -- OD-S01-2: an operator-confirmed refund still without signed evidence after 7 days
        FOR r IN SELECT q.alert_id, q.provider, q.payment_id, q.donation_id FROM public.payment_refund_queue q
                 WHERE q.evidence_overdue
        LOOP
            v_key := r.alert_id::text;
            {_alert("payment_refund_evidence_overdue", "v_key", "'error'", "'refund_evidence_overdue'",
                    "pg_catalog.jsonb_build_object('refund_alert_id', r.alert_id::text, 'provider', r.provider, "
                    "'payment_id', r.payment_id, 'donation_id', r.donation_id)", "n_overdue")}
        END LOOP;

        -- the payout gate (OD-4 / OD-5): a closed gate for a provider that has paid V2 donations; once per UTC day
        -- and per set of reasons (a changed reason set is a new key, so it alerts at once)
        FOR r IN SELECT g.provider, g.reasons FROM {GATE} g
                 WHERE NOT g.ok AND EXISTS (SELECT 1 FROM public.donations d
                                            WHERE d.payment_provider::text = g.provider AND {V2_PAID})
        LOOP
            v_key := r.provider || ':' || pg_catalog.array_to_string(r.reasons, ',') || ':' || v_day;
            {_alert("payment_payout_gate_closed", "v_key", "'critical'", "'payout_gate_closed'",
                    "pg_catalog.jsonb_build_object('provider', r.provider, 'reasons', "
                    "pg_catalog.array_to_string(r.reasons, ','))", "n_gate")}
        END LOOP;

        INSERT INTO public.payment_reversal_monitor_runs (ok) VALUES (true);
        DELETE FROM public.payment_reversal_monitor_runs WHERE finished_at < pg_catalog.now() - interval '30 days';
        RETURN pg_catalog.jsonb_build_object(
            'payment_dispute_opened', n_opened, 'payment_dispute_closed', n_closed,
            'payment_dispute_funds_withdrawn', n_withdrawn, 'payment_refund_succeeded', n_refunded,
            'payment_refund_failed', n_refund_failed, 'payment_reversal_held', n_held,
            'payment_accounting_backlog', n_backlog, 'payment_evidence_unattributed', n_unattributed,
            'payment_refund_evidence_overdue', n_overdue, 'payment_payout_gate_closed', n_gate);
    END $$
"""

RUNS_SQL = """
    CREATE TABLE public.payment_reversal_monitor_runs (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        finished_at timestamptz NOT NULL DEFAULT now(),
        ok boolean NOT NULL,
        error text CHECK (error ~ '^[a-z0-9_]{1,64}$'),
        CONSTRAINT payment_reversal_monitor_runs_error_iff_failed CHECK (ok = (error IS NULL))
    )
"""

MONITOR_FAILED_SQL = f"""
    CREATE FUNCTION {MONITOR_FAILED.replace("(text)", "(p_error text)")}
    RETURNS boolean LANGUAGE plpgsql {SEC} AS $$
    DECLARE
        v_error text := CASE WHEN p_error ~ '^[a-z0-9_]{{1,64}}$' THEN p_error ELSE 'reversal_monitor_error' END;
        v_key text := 'reversal_monitor:' || pg_catalog.to_char(
            pg_catalog.date_trunc('hour', pg_catalog.now() AT TIME ZONE 'UTC'), 'YYYY-MM-DD"T"HH24"Z"');
        v_alerted integer := 0;
    BEGIN
        -- a failed reversal monitor closes every payout gate (monitor_stale) and says so once per hour; it is never
        -- a failed payment_monitor_runs row, so payment_launch_readiness (checkout) is not affected
        INSERT INTO public.payment_reversal_monitor_runs (ok, error) VALUES (false, v_error);
        PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('hyperchat:reversal-monitor', 0));
        {_alert("payment_payout_gate_closed", "v_key", "'critical'", "'payout_gate_closed'",
                "pg_catalog.jsonb_build_object('provider', 'all', 'reasons', 'monitor_stale', 'error', v_error)",
                "v_alerted")}
        RETURN v_alerted > 0;
    END $$
"""


def upgrade() -> None:
    op.execute("CREATE INDEX system_alerts_kind_key_idx ON public.system_alerts "
               "((context ->> 'kind'), (context ->> 'key'))")  # no predicate: the lookups filter on ->> only
    op.execute(BLOCK_ROWS_SQL)
    op.execute(f"CREATE VIEW public.payment_payout_blocks AS SELECT * FROM {BLOCK_ROWS}")
    op.execute(RESOLUTIONS_SQL)
    for name, level, events in (("guard", "ROW", "UPDATE OR DELETE"), ("guard_truncate", "STATEMENT", "TRUNCATE")):
        op.execute(f"CREATE TRIGGER payment_evidence_mismatch_resolutions_{name} BEFORE {events} "
                   f"ON public.payment_evidence_mismatch_resolutions FOR EACH {level} "
                   "EXECUTE FUNCTION public.payment_accounting_append_only()")
    op.execute(GATE_SQL)
    op.execute(CLEARANCES_SQL)
    op.execute("CREATE TRIGGER payment_payout_clearances_guard BEFORE UPDATE OR DELETE "
               "ON public.payment_payout_clearances FOR EACH ROW "
               "EXECUTE FUNCTION public.payment_accounting_append_only()")
    op.execute("CREATE TRIGGER payment_payout_clearances_guard_truncate BEFORE TRUNCATE "
               "ON public.payment_payout_clearances FOR EACH STATEMENT "
               "EXECUTE FUNCTION public.payment_accounting_append_only()")
    op.execute(ISSUE_SQL)
    op.execute(CHECK_SQL)
    op.execute(SETTLE_FAILED_SQL)
    op.execute(RUNS_SQL)
    op.execute(MONITOR_SQL)
    op.execute(MONITOR_FAILED_SQL)
    op.execute(IN_FORCE_SQL)

    # ── privileges: 0007's default privileges gave app / worker DML and readonly SELECT on new relations ──
    for relation in ("payment_payout_blocks", "payment_payout_clearances", "payment_reversal_monitor_runs",
                     "payment_evidence_mismatch_resolutions"):
        op.execute(f"REVOKE ALL ON public.{relation} FROM {EVERYONE}")
    op.execute(f"REVOKE ALL ON SEQUENCE public.payment_reversal_monitor_runs_id_seq FROM {EVERYONE}")
    op.execute("GRANT SELECT ON public.payment_reversal_monitor_runs TO hyperchat_readonly")
    op.execute("GRANT SELECT ON public.payment_payout_blocks TO hyperchat_readonly, hyperchat_ledger")
    op.execute("GRANT SELECT ON public.payment_payout_clearances TO hyperchat_readonly")
    # the owner alone records a resolution (an audited INSERT; append-only), readonly sees them
    op.execute("GRANT SELECT ON public.payment_evidence_mismatch_resolutions TO hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(FUNCTIONS)} FROM {EVERYONE}")
    # the app reads the block rows only to find the evaluation backlog (python -m app.cli payment-accounting-sweep)
    op.execute(f"GRANT EXECUTE ON FUNCTION {BLOCK_ROWS} TO hyperchat_readonly, hyperchat_ledger, hyperchat_app")
    op.execute(f"GRANT EXECUTE ON FUNCTION {GATE} TO hyperchat_readonly, hyperchat_ledger, hyperchat_paymonitor")
    op.execute(f"GRANT EXECUTE ON FUNCTION {ISSUE} TO hyperchat_ledger")
    op.execute(f"GRANT EXECUTE ON FUNCTION {CHECK} TO hyperchat_readonly, hyperchat_ledger")
    op.execute(f"GRANT EXECUTE ON FUNCTION {SETTLE_FAILED} TO hyperchat_app")
    op.execute(f"GRANT EXECUTE ON FUNCTION {MONITOR}, {MONITOR_FAILED} TO hyperchat_paymonitor")
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_proc
                       WHERE oid IN ({', '.join(f"'{f}'::regprocedure" for f in FUNCTIONS)})
                         AND (proowner <> 'hyperchat_owner'::regrole OR NOT prosecdef
                              OR NOT proconfig @> ARRAY['search_path=pg_catalog, pg_temp']))
               OR EXISTS (SELECT 1 FROM pg_catalog.pg_class
                          WHERE oid IN ('public.payment_payout_blocks'::regclass,
                                        'public.payment_payout_clearances'::regclass,
                                        'public.payment_reversal_monitor_runs'::regclass,
                                        'public.payment_evidence_mismatch_resolutions'::regclass)
                            AND relowner <> 'hyperchat_owner'::regrole) THEN
                RAISE EXCEPTION '0084 stopped: a new object has the wrong owner, security or search path';
            END IF;
            IF has_table_privilege('hyperchat_app', 'public.payment_payout_clearances', 'SELECT')
               OR has_table_privilege('hyperchat_ledger', 'public.payment_payout_clearances', 'INSERT')
               OR has_function_privilege('hyperchat_app', '{ISSUE}', 'EXECUTE')
               OR has_function_privilege('hyperchat_paymonitor', '{SETTLE_FAILED}', 'EXECUTE')
               OR has_function_privilege('hyperchat_ledger', '{IN_FORCE}', 'EXECUTE')
               OR has_table_privilege('hyperchat_ledger', 'public.payment_evidence_mismatch_resolutions', 'INSERT')
               THEN
                RAISE EXCEPTION '0084 stopped: a runtime role holds a right beyond the design';
            END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.payment_payout_clearances)
               OR EXISTS (SELECT 1 FROM public.payment_evidence_mismatch_resolutions)
               OR EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.context ->> 'kind' IN {_lit(KINDS)}) THEN
                RAISE EXCEPTION 'downgrade of 0084 stopped: payout clearances, mismatch resolutions or reversal alerts exist (rollback of a '
                                'deployed migration is a restore)';
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {IN_FORCE}, {MONITOR_FAILED}, {MONITOR}, {SETTLE_FAILED}, {CHECK}, {ISSUE}")
    op.execute("DROP TABLE public.payment_reversal_monitor_runs, public.payment_payout_clearances")
    op.execute(f"DROP FUNCTION {GATE}")
    op.execute("DROP TABLE public.payment_evidence_mismatch_resolutions")
    op.execute("DROP VIEW public.payment_payout_blocks")
    op.execute(f"DROP FUNCTION {BLOCK_ROWS}")
    op.execute("DROP INDEX public.system_alerts_kind_key_idx")
