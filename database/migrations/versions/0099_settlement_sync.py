"""A5: automated settlement synchronization, read-only Razorpay and Stripe (owner decision A5, 2026-12-13).

Revision ID: 0099
Revises: 0098  (ledger_fx_settlements; the settlement records it writes into are 0094's)

The sync process (python -m app.ledger.settlement_sync, its own unit and its own LOGIN role hyperchat_settle) reads
settlements through the providers' read-only APIs and writes them into 0094's tables as API batches, through the
definers here only. NOTHING HERE MOVES MONEY: no payment, refund, settlement, payout or transfer is initiated anywhere,
no ledger entry, payout rule or figure is written, and NO BANK RECEIPT IS EVER WRITTEN. A Stripe payout into the US
partner's bank does not establish HyperChat India funds control; that stays with A4's manual record (0094's owner-only
ledger_settlement_receipt_record, which hyperchat_settle cannot execute).

0094 changes (the batches table only): `source` takes 'razorpay_api' / 'stripe_api' besides 'file'. An API batch has no
importing admin and no step-up grant (imported_by, grant_id NULL exactly when source is not 'file'). A fetch is compared
with the settlement's CURRENT stored state, never with an older batch: when nothing differs it is `already_applied` and
writes nothing; a state that returns to an earlier value (a hold set, lifted and set again) is a new batch and the
newest state. Its sha256 is the digest of the rows, status and the newest batch before it, so that batch is unique too.

New tables (owner-owned, append-only by 0067's ledger_entries_append_only, hyperchat_readonly SELECT only):
* ledger_settlement_sync_runs           one row per run event: started (trigger, the manual request it consumed, the
                                        window start, the interval), then succeeded (the watermark) or failed (a code).
* ledger_settlement_sync_requests       an admin's manual sync request (step-up ledger.settlement.sync); consumed when a
                                        started run names it.
* ledger_settlement_discrepancies       what did not match, reported once per settlement, line, code and amounts:
                                        line_conflict (a re-fetch changed a stored line's money facts: the settlement
                                        is refused), total_mismatch (the provider's settlement total is not the sum of
                                        its lines), currency_mismatch, unmatched / unexplained (0094's match classes for
                                        a payment, refund or dispute line), and the client's refusals (unknown_type,
                                        no_lines, ...). Never a silent fix: each new one raises a settlement_discrepancy
                                        alert (once a day per settlement and code).

Definers (SECURITY DEFINER, search_path = pg_catalog, pg_temp, every object schema-qualified):
* hyperchat_settle   ledger_settlement_sync_start, _apply, _report, _finish, _check_stale. Nothing else: no table,
                     no sequence, no other function (the self-check below proves it over the whole schema).
* hyperchat_worker   ledger_settlement_sync_check_stale (the worker's hourly watch, as 0065's rates: a stopped sync
                     unit is noticed too).
* hyperchat_app      ledger_settlement_sync_request (step-up, a grant required even in draft: 0082's rule),
                     ledger_settlement_sync_overview, ledger_settlement_discrepancies_list.
* owner only         ledger_settlement_sync_alert, the one writer of this migration's alerts (source settlement_sync;
                     kinds settlement_sync_failed, settlement_sync_stale, settlement_discrepancy; DB_ONLY_KINDS).

The role list is the newest earlier migration's RUNTIME (0088's once this is rebased onto main; 0082's on #345's
current chain) plus hyperchat_settle. Downgrade refuses while a sync run, request or API batch exists.
"""

import importlib.util
import pathlib
import re

from alembic import op

revision = "0099"
down_revision = "0098"
branch_labels = None
depends_on = None

SP = "SET search_path = pg_catalog, pg_temp"
SEC = f"SECURITY DEFINER {SP}"
SETTLE = "hyperchat_settle"
LOCK = "pg_catalog.pg_advisory_xact_lock(1936025708, 0)"  # 0094's 'setl' lock: imports, receipts, sync applies
ALERT_SOURCE = "settlement_sync"
ALERT_KINDS = ("settlement_sync_failed", "settlement_sync_stale", "settlement_discrepancy")
ACTION = "ledger.settlement.sync"
RETRY_MINUTES = 30  # a failed run is retried after this long, not at once
STALE_HOURS = 24  # stale: no success for max(STALE_HOURS, 3 x the run interval)
# the discrepancy codes: the database's own, then every refusal of the clients and of the file parser
# (app.ledger.settlement_sync_clients, settlement_import): one missing here would be dropped without a trace
DB_CODES = ("line_conflict", "total_mismatch", "currency_mismatch", "unmatched", "unexplained", "bad_request", "bad_row",
            "duplicate_line", "utr_conflict")
CLIENT_CODES = ("no_lines", "unknown_type", "bad_row", "missing_column", "empty", "too_many_rows",
                "duplicate_column", "bad_encoding", "too_large", "payout_not_automatic")
CODES = DB_CODES + tuple(c for c in CLIENT_CODES if c not in DB_CODES)
STATUSES = ("created", "processed", "failed", "pending", "in_transit", "paid", "canceled")
RUNS, REQUESTS, DISCREPANCIES = ("ledger_settlement_sync_runs", "ledger_settlement_sync_requests",
                                 "ledger_settlement_discrepancies")
TABLES = (REQUESTS, RUNS, DISCREPANCIES)

START = "public.ledger_settlement_sync_start(text, integer, integer, integer)"
APPLY = "public.ledger_settlement_sync_apply(uuid, text, text, text, text, bigint, jsonb)"
REPORT = "public.ledger_settlement_sync_report(uuid, text, text)"
FINISH = "public.ledger_settlement_sync_finish(uuid, boolean, text, timestamp with time zone, integer)"
STALE = "public.ledger_settlement_sync_check_stale()"
REQUEST = "public.ledger_settlement_sync_request(text)"
OVERVIEW = "public.ledger_settlement_sync_overview()"
DISCREPANCIES_LIST = "public.ledger_settlement_discrepancies_list(text)"
ALERT = "public.ledger_settlement_sync_alert(text, text, jsonb)"
SETTLE_FUNCTIONS = (START, APPLY, REPORT, FINISH, STALE)
WORKER_FUNCTIONS = (STALE,)
APP_FUNCTIONS = (REQUEST, OVERVIEW, DISCREPANCIES_LIST)
FUNCTIONS = SETTLE_FUNCTIONS + (REQUEST, OVERVIEW, DISCREPANCIES_LIST, ALERT)
_Q = lambda xs: ", ".join(f"'{x}'" for x in xs)  # noqa: E731


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_0099", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _newest(attr: str):
    """`attr` of the newest earlier migration that defines it, whatever the chain (0094's _previous_actions rule)."""
    here = pathlib.Path(__file__)
    pattern = re.compile(rf"^{attr} = ", re.M)
    for path in sorted(here.parent.glob("[0-9]*_*.py"), reverse=True):
        if path.name[:4] >= revision[:4] or not pattern.search(path.read_text(encoding="utf-8")):
            continue
        return getattr(_load(path.name), attr)
    raise RuntimeError(f"no earlier {attr}")


RUNTIME = tuple(_newest("RUNTIME"))
assert SETTLE not in RUNTIME
ROLES = RUNTIME + (SETTLE,)
EVERYONE = ", ".join(ROLES) + ", PUBLIC"
OLD_ACTIONS = tuple(_newest("ACTIONS"))
ACTIONS = OLD_ACTIONS + (ACTION,)  # app.stepup.canonical.ACTIONS

TABLES_SQL = f"""
    ALTER TABLE public.ledger_settlement_batches DROP CONSTRAINT ledger_settlement_batches_source_check;
    ALTER TABLE public.ledger_settlement_batches ADD CONSTRAINT ledger_settlement_batches_source_check
        CHECK (source IN ('file', 'razorpay_api', 'stripe_api') AND (source = 'file' OR source = provider || '_api'));
    ALTER TABLE public.ledger_settlement_batches ALTER COLUMN imported_by DROP NOT NULL,
                                                 ALTER COLUMN grant_id DROP NOT NULL;
    ALTER TABLE public.ledger_settlement_batches ADD CONSTRAINT ledger_settlement_batches_actor_check
        CHECK (CASE WHEN source = 'file' THEN imported_by IS NOT NULL AND grant_id IS NOT NULL
                    ELSE imported_by IS NULL AND grant_id IS NULL END);
    CREATE TABLE public.{REQUESTS} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        provider text NOT NULL CHECK (provider IN ('razorpay', 'stripe')),
        requested_by uuid NOT NULL,
        grant_id uuid NOT NULL,
        requested_at timestamptz NOT NULL DEFAULT clock_timestamp()
    );
    CREATE TABLE public.{RUNS} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        run_id uuid NOT NULL,
        provider text NOT NULL CHECK (provider IN ('razorpay', 'stripe')),
        event text NOT NULL CHECK (event IN ('started', 'succeeded', 'failed')),
        trigger text CHECK (trigger IN ('schedule', 'manual')),
        request_id bigint UNIQUE REFERENCES public.{REQUESTS} (id),
        interval_hours integer CHECK (interval_hours BETWEEN 1 AND 168),
        fetch_from timestamptz,
        fetched_to timestamptz,
        settlements integer CHECK (settlements >= 0),
        error_code text CHECK (error_code ~ '^[a-z0-9_]{{1,64}}$'),
        at timestamptz NOT NULL DEFAULT clock_timestamp(),
        UNIQUE (run_id, event),
        CHECK (event <> 'started' OR (trigger IS NOT NULL AND fetch_from IS NOT NULL AND interval_hours IS NOT NULL
                                      AND (trigger = 'manual') = (request_id IS NOT NULL))),
        CHECK (event = 'started' OR (trigger IS NULL AND request_id IS NULL AND fetch_from IS NULL)),
        CHECK (event <> 'succeeded' OR (fetched_to IS NOT NULL AND error_code IS NULL)),
        CHECK (event <> 'failed' OR (fetched_to IS NULL AND error_code IS NOT NULL))
    );
    CREATE INDEX {RUNS}_provider_idx ON public.{RUNS} (provider, event, id DESC);
    CREATE TABLE public.{DISCREPANCIES} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        provider text NOT NULL CHECK (provider IN ('razorpay', 'stripe')),
        settlement_ref text NOT NULL CHECK (settlement_ref ~ '^[A-Za-z0-9_]{{1,80}}$'),
        line_ref text CHECK (line_ref ~ '^[A-Za-z0-9_]{{1,80}}$'),
        code text NOT NULL CHECK (code IN ({_Q(CODES)})),
        reported_minor bigint,
        computed_minor bigint,
        run_id uuid,
        batch_id bigint REFERENCES public.ledger_settlement_batches (id),
        detected_at timestamptz NOT NULL DEFAULT clock_timestamp()
    );
    CREATE UNIQUE INDEX {DISCREPANCIES}_once_idx ON public.{DISCREPANCIES}
        (provider, settlement_ref, COALESCE(line_ref, ''), code, COALESCE(reported_minor, 0), COALESCE(computed_minor, 0));
"""

ALERT_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_sync_alert(p_kind text, p_code text, p_context jsonb)
    RETURNS boolean LANGUAGE plpgsql {SEC} AS $$
    BEGIN
        IF p_kind NOT IN ({_Q(ALERT_KINDS)}) OR p_code !~ '^[a-z0-9_]{{1,64}}$' THEN
            RAISE EXCEPTION 'ledger_settlement_sync_alert: a sync kind and a reason code'
                USING ERRCODE = 'invalid_parameter_value';
        END IF;
        PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('hyperchat:settlement-sync-alert', 0));
        IF EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.source = '{ALERT_SOURCE}' AND a.message = p_code
                   AND a.context = pg_catalog.jsonb_build_object('kind', p_kind) || COALESCE(p_context, '{{}}'::jsonb)
                   AND a.created_at > pg_catalog.now() - interval '1 day') THEN
            RETURN false;  -- once a day per kind, code and context (provider, settlement): a stuck one does not flood
        END IF;
        INSERT INTO public.system_alerts (source, severity, message, context)
        VALUES ('{ALERT_SOURCE}', 'error', p_code,
                pg_catalog.jsonb_build_object('kind', p_kind) || COALESCE(p_context, '{{}}'::jsonb));
        RETURN true;
    END $$
"""

START_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_sync_start(p_provider text, p_interval_hours integer,
                                                        p_lookback_days integer, p_overlap_days integer)
    RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_req bigint; v_success timestamptz; v_started timestamptz; v_mark timestamptz; v_from timestamptz;
            v_run uuid := pg_catalog.gen_random_uuid();
    BEGIN
        IF p_provider IS NULL OR p_provider NOT IN ('razorpay', 'stripe') OR p_interval_hours IS NULL
           OR p_interval_hours NOT BETWEEN 1 AND 168 OR p_lookback_days IS NULL OR p_lookback_days NOT BETWEEN 1 AND 90
           OR p_overlap_days IS NULL OR p_overlap_days NOT BETWEEN 0 AND 30 THEN
            RETURN pg_catalog.jsonb_build_object('result', 'bad_request');
        END IF;
        PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('hyperchat:settlement-sync:' || p_provider, 0));
        SELECT q.id INTO v_req FROM public.{REQUESTS} q
        WHERE q.provider = p_provider AND NOT EXISTS (SELECT 1 FROM public.{RUNS} r WHERE r.request_id = q.id)
        ORDER BY q.id LIMIT 1;
        SELECT max(r.at) FILTER (WHERE r.event = 'succeeded'), max(r.at) FILTER (WHERE r.event = 'started')
          INTO v_success, v_started FROM public.{RUNS} r WHERE r.provider = p_provider;
        IF v_req IS NULL AND (v_success > pg_catalog.clock_timestamp() - pg_catalog.make_interval(hours => p_interval_hours)
                              OR v_started > pg_catalog.clock_timestamp() - interval '{RETRY_MINUTES} minutes') THEN
            RETURN pg_catalog.jsonb_build_object('result', 'not_due');
        END IF;
        SELECT r.fetched_to INTO v_mark FROM public.{RUNS} r
        WHERE r.provider = p_provider AND r.event = 'succeeded' ORDER BY r.id DESC LIMIT 1;
        v_from := COALESCE(v_mark - pg_catalog.make_interval(days => p_overlap_days),
                           pg_catalog.clock_timestamp() - pg_catalog.make_interval(days => p_lookback_days));
        INSERT INTO public.{RUNS} (run_id, provider, event, trigger, request_id, interval_hours, fetch_from)
        VALUES (v_run, p_provider, 'started', CASE WHEN v_req IS NULL THEN 'schedule' ELSE 'manual' END, v_req,
                p_interval_hours, v_from);
        RETURN pg_catalog.jsonb_build_object('result', 'started', 'run_id', v_run,
                                             'fetch_from', pg_catalog.to_char(v_from AT TIME ZONE 'UTC',
                                                                              'YYYY-MM-DD"T"HH24:MI:SS"+00:00"'),
                                             'trigger', CASE WHEN v_req IS NULL THEN 'schedule' ELSE 'manual' END);
    END $$
"""

# the open run of p_run (started, not finished), or NULL
_OPEN = f"""
        SELECT r.provider INTO v_provider FROM public.{RUNS} r
        WHERE r.run_id = p_run AND r.event = 'started'
          AND NOT EXISTS (SELECT 1 FROM public.{RUNS} f WHERE f.run_id = p_run AND f.event <> 'started');
"""

# a discrepancy (once) and its alert; v_new counts the new rows
_FLAG = f"""
        INSERT INTO public.{DISCREPANCIES} (provider, settlement_ref, line_ref, code, reported_minor, computed_minor,
                                            run_id, batch_id)
        VALUES (v_provider, p_ref, NULL, v_code, v_reported, v_computed, p_run, v_batch) ON CONFLICT DO NOTHING;
        IF FOUND THEN
            v_new := v_new + 1;
            PERFORM public.ledger_settlement_sync_alert('settlement_discrepancy', v_code,
                pg_catalog.jsonb_build_object('provider', v_provider, 'settlement_ref', p_ref));
        END IF;
"""

# the fetched rows whose state differs from the newest stored state of their line
_CHANGED_LINES = """FROM pg_catalog.jsonb_array_elements(p_rows) x (e)
        JOIN public.ledger_settlement_lines l ON l.settlement_id = v_sid AND l.line_ref = x.e ->> 'line_ref'
        WHERE (x.e ->> 'settled' IS NOT NULL OR x.e ->> 'on_hold' IS NOT NULL OR x.e ->> 'provider_status' IS NOT NULL
               OR x.e ->> 'available_on' IS NOT NULL OR x.e ->> 'settled_at' IS NOT NULL)
          AND NOT EXISTS (SELECT 1 FROM (SELECT t.settled, t.on_hold, t.provider_status, t.available_on, t.settled_at
                                         FROM public.ledger_settlement_line_states t WHERE t.line_id = l.id
                                         ORDER BY t.id DESC LIMIT 1) n
                          WHERE (n.settled, n.on_hold, n.provider_status, n.available_on, n.settled_at)
                                IS NOT DISTINCT FROM ((x.e ->> 'settled')::boolean, (x.e ->> 'on_hold')::boolean,
                                                      x.e ->> 'provider_status', (x.e ->> 'available_on')::timestamptz,
                                                      (x.e ->> 'settled_at')::timestamptz))"""

# the provider's own settlement total against the sum of the stored lines (once per pair of amounts)
_TOTAL = f"""SELECT CASE WHEN min(l.currency) = max(l.currency) AND min(l.currency) = p_currency THEN sum(l.net_minor) END
          INTO v_computed FROM public.ledger_settlement_lines l WHERE l.settlement_id = v_sid;
        v_reported := p_reported;
        IF v_computed IS NULL THEN
            v_code := 'currency_mismatch'; v_reported := NULL;
            {_FLAG}
        ELSIF v_computed <> p_reported THEN
            v_code := 'total_mismatch';
            {_FLAG}
        END IF;"""

APPLY_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_sync_apply(p_run uuid, p_ref text, p_status text, p_utr text,
                                                        p_currency text, p_reported bigint, p_rows jsonb)
    RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_provider text; v_check text; v_sha text; v_batch bigint; v_diff record; v_sid bigint; v_n integer;
            v_new integer := 0; v_code text; v_reported bigint; v_computed bigint; v_lines integer; v_line record;
    BEGIN
        {_OPEN}
        IF v_provider IS NULL THEN
            RETURN pg_catalog.jsonb_build_object('result', 'bad_run');
        END IF;
        IF p_ref IS NULL OR p_ref !~ '^[A-Za-z0-9_]{{1,80}}$' OR (p_status IS NOT NULL AND p_status NOT IN ({_Q(STATUSES)}))
           OR (p_utr IS NOT NULL AND p_utr !~ '^[A-Za-z0-9_-]{{1,64}}$') OR p_currency IS NULL
           OR p_currency !~ '^[A-Z]{{3}}$' OR p_reported IS NULL OR p_reported NOT BETWEEN -9999999999999 AND 9999999999999 THEN
            RETURN pg_catalog.jsonb_build_object('result', 'bad_request');
        END IF;
        v_check := public.ledger_settlement_validate(v_provider, p_rows);
        IF v_check = 'ok' AND EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements(p_rows) x (e)
                                      WHERE x.e ->> 'settlement_ref' IS DISTINCT FROM p_ref) THEN
            v_check := 'bad_request';  -- every row belongs to this settlement
        END IF;
        PERFORM {LOCK};
        IF v_check <> 'ok' THEN  -- refused whole; reported, never fixed
            v_code := pg_catalog.split_part(v_check, ':', 1);
            {_FLAG}
            RETURN pg_catalog.jsonb_build_object('result', 'refused', 'code', v_code);
        END IF;
        SELECT * INTO v_diff FROM public.ledger_settlement_diff(v_provider, p_rows);
        IF v_diff.o_conflicts > 0 THEN  -- a stored line's money facts changed: refused whole, reported, never overwritten
            v_code := 'line_conflict'; v_computed := v_diff.o_conflicts;
            {_FLAG}
            RETURN pg_catalog.jsonb_build_object('result', 'conflict', 'conflicts', v_diff.o_conflicts);
        END IF;
        SELECT s.id INTO v_sid FROM public.ledger_settlements s WHERE s.provider = v_provider AND s.provider_ref = p_ref;
        SELECT max(b.id) INTO v_batch FROM public.ledger_settlement_batches b
        WHERE b.source = v_provider || '_api' AND b.label = 'api:' || p_ref;
        IF v_batch IS NOT NULL AND v_diff.o_new = 0
           AND (p_status IS NULL OR p_status IS NOT DISTINCT FROM (
                SELECT t.status FROM public.ledger_settlement_states t WHERE t.settlement_id = v_sid
                AND t.status IS NOT NULL ORDER BY t.id DESC LIMIT 1))
           AND (COALESCE(p_utr, (SELECT max(x.e ->> 'utr') FROM pg_catalog.jsonb_array_elements(p_rows) x (e))) IS NULL
                OR EXISTS (SELECT 1 FROM public.ledger_settlement_states t WHERE t.settlement_id = v_sid
                           AND t.utr IS NOT NULL))
           AND NOT EXISTS (SELECT 1 {_CHANGED_LINES}) THEN  -- what is stored now already says this: no new batch
            {_TOTAL}
            RETURN pg_catalog.jsonb_build_object('result', 'already_applied', 'batch_id', v_batch,
                                                 'discrepancies_new', v_new);
        END IF;
        -- sha256 is unique: the newest batch before this one tells a returning state from its first time
        v_sha := pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
            v_provider || ':' || p_ref || ':' || COALESCE(p_status, '') || ':' || COALESCE(p_utr, '') || ':'
            || COALESCE((SELECT max(b.id) FROM public.ledger_settlement_batches b), 0) || ':' || p_rows::text,
            'UTF8')), 'hex');
        v_n := pg_catalog.jsonb_array_length(p_rows);
        INSERT INTO public.ledger_settlement_batches (source, provider, label, sha256, size_bytes, format_version,
                                                      amount_unit, row_count, period_from, period_to)
        SELECT v_provider || '_api', v_provider, 'api:' || p_ref, v_sha, pg_catalog.octet_length(p_rows::text),
               v_provider || '-api-1', 'minor', v_n,
               min((x.e ->> 'occurred_at')::timestamptz AT TIME ZONE 'UTC')::date,
               max((x.e ->> 'occurred_at')::timestamptz AT TIME ZONE 'UTC')::date
        FROM pg_catalog.jsonb_array_elements(p_rows) x (e)
        RETURNING id INTO v_batch;
        INSERT INTO public.ledger_settlements (provider, provider_ref, first_batch_id) VALUES (v_provider, p_ref, v_batch)
        ON CONFLICT (provider, provider_ref) DO NOTHING;
        SELECT s.id INTO v_sid FROM public.ledger_settlements s WHERE s.provider = v_provider AND s.provider_ref = p_ref;
        -- the UTR is recorded once, when first seen; the status whenever it changes (newest governs)
        INSERT INTO public.ledger_settlement_states (settlement_id, batch_id, utr)
        SELECT v_sid, v_batch, u.utr
        FROM (SELECT COALESCE(p_utr, max(x.e ->> 'utr')) AS utr FROM pg_catalog.jsonb_array_elements(p_rows) x (e)) u
        WHERE u.utr IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM public.ledger_settlement_states t WHERE t.settlement_id = v_sid
                          AND t.utr IS NOT NULL);
        IF p_status IS NOT NULL AND p_status IS DISTINCT FROM (
               SELECT t.status FROM public.ledger_settlement_states t WHERE t.settlement_id = v_sid
               AND t.status IS NOT NULL ORDER BY t.id DESC LIMIT 1) THEN
            INSERT INTO public.ledger_settlement_states (settlement_id, batch_id, status) VALUES (v_sid, v_batch, p_status);
        END IF;
        INSERT INTO public.ledger_settlement_lines (settlement_id, batch_id, line_ref, kind, provider_payment_id, currency,
                                                    gross_minor, fee_minor, tax_minor, net_minor, customer_facing_minor,
                                                    customer_facing_currency, exchange_rate, occurred_at)
        SELECT v_sid, v_batch, x.e ->> 'line_ref', x.e ->> 'kind', x.e ->> 'provider_payment_id', x.e ->> 'currency',
               (x.e ->> 'gross_minor')::bigint, (x.e ->> 'fee_minor')::bigint, (x.e ->> 'tax_minor')::bigint,
               (x.e ->> 'net_minor')::bigint, (x.e ->> 'customer_facing_minor')::bigint,
               x.e ->> 'customer_facing_currency', (x.e ->> 'exchange_rate')::numeric(18,8),
               (x.e ->> 'occurred_at')::timestamptz
        FROM pg_catalog.jsonb_array_elements(p_rows) x (e)
        ON CONFLICT (settlement_id, line_ref) DO NOTHING;  -- an identical line (conflicts were refused above)
        GET DIAGNOSTICS v_lines = ROW_COUNT;
        INSERT INTO public.ledger_settlement_line_states (line_id, batch_id, settled, on_hold, provider_status,
                                                          available_on, settled_at)
        SELECT l.id, v_batch, (x.e ->> 'settled')::boolean, (x.e ->> 'on_hold')::boolean, x.e ->> 'provider_status',
               (x.e ->> 'available_on')::timestamptz, (x.e ->> 'settled_at')::timestamptz
        {_CHANGED_LINES};
        PERFORM public.ledger_settlement_rematch(v_batch, ARRAY[v_sid]);
        PERFORM public.ledger_settlement_reconcile(v_provider, p_ref);
        -- a compared line that matches no posted donation, or differs without an FX explanation: reported
        FOR v_line IN
            SELECT l.line_ref, m.class, m.expected_inr_paise, m.settled_inr_paise
            FROM public.ledger_settlement_lines l
            JOIN LATERAL (SELECT m2.* FROM public.ledger_settlement_matches m2 WHERE m2.line_id = l.id
                          ORDER BY m2.id DESC LIMIT 1) m ON true
            WHERE l.settlement_id = v_sid AND m.class IN ('unmatched', 'unexplained')
        LOOP
            INSERT INTO public.{DISCREPANCIES} (provider, settlement_ref, line_ref, code, reported_minor,
                                                computed_minor, run_id, batch_id)
            VALUES (v_provider, p_ref, v_line.line_ref, v_line.class, v_line.settled_inr_paise, v_line.expected_inr_paise, p_run, v_batch)
            ON CONFLICT DO NOTHING;
            IF FOUND THEN
                v_new := v_new + 1;
                PERFORM public.ledger_settlement_sync_alert('settlement_discrepancy', v_line.class,
                    pg_catalog.jsonb_build_object('provider', v_provider, 'settlement_ref', p_ref));
            END IF;
        END LOOP;
        {_TOTAL}
        RETURN pg_catalog.jsonb_build_object('result', 'applied', 'batch_id', v_batch, 'lines_new', v_lines,
                                             'lines_existing', v_n - v_lines, 'discrepancies_new', v_new);
    END $$
"""

REPORT_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_sync_report(p_run uuid, p_ref text, p_code text)
    RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_provider text; v_code text := p_code; v_new integer := 0; v_reported bigint; v_computed bigint;
            v_batch bigint;
    BEGIN
        {_OPEN}
        IF v_provider IS NULL THEN
            RETURN pg_catalog.jsonb_build_object('result', 'bad_run');
        ELSIF p_ref IS NULL OR p_ref !~ '^[A-Za-z0-9_]{{1,80}}$' OR p_code IS NULL OR p_code NOT IN ({_Q(CLIENT_CODES)}) THEN
            RETURN pg_catalog.jsonb_build_object('result', 'bad_request');
        END IF;
        {_FLAG}
        RETURN pg_catalog.jsonb_build_object('result', 'refused', 'code', p_code);
    END $$
"""

FINISH_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_sync_finish(p_run uuid, p_ok boolean, p_code text, p_fetched_to timestamptz,
                                                         p_settlements integer)
    RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_provider text;
    BEGIN
        {_OPEN}
        IF v_provider IS NULL THEN
            RETURN pg_catalog.jsonb_build_object('result', 'bad_run');
        ELSIF p_ok IS NULL OR p_settlements IS NULL OR p_settlements < 0
              OR (p_ok AND (p_code IS NOT NULL OR p_fetched_to IS NULL
                            OR p_fetched_to > pg_catalog.clock_timestamp() + interval '5 minutes'))
              OR (NOT p_ok AND (p_fetched_to IS NOT NULL OR p_code IS NULL OR p_code !~ '^[a-z0-9_]{{1,64}}$')) THEN
            RETURN pg_catalog.jsonb_build_object('result', 'bad_request');
        END IF;
        INSERT INTO public.{RUNS} (run_id, provider, event, fetched_to, settlements, error_code)
        VALUES (p_run, v_provider, CASE WHEN p_ok THEN 'succeeded' ELSE 'failed' END, p_fetched_to, p_settlements,
                p_code);
        IF NOT p_ok THEN
            PERFORM public.ledger_settlement_sync_alert('settlement_sync_failed', p_code,
                                                        pg_catalog.jsonb_build_object('provider', v_provider));
        END IF;
        RETURN pg_catalog.jsonb_build_object('result', 'finished');
    END $$
"""

STALE_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_sync_check_stale() RETURNS integer LANGUAGE plpgsql {SEC} AS $$
    DECLARE r record; v_written integer := 0;
    BEGIN
        -- only a provider that has ever started a run is configured; one with no success within its window is stale
        FOR r IN
            SELECT p.provider, max(x.at) FILTER (WHERE x.event = 'succeeded') AS ok_at,
                   min(x.at) FILTER (WHERE x.event = 'started') AS first_at,
                   (SELECT s.interval_hours FROM public.{RUNS} s WHERE s.provider = p.provider AND s.event = 'started'
                    ORDER BY s.id DESC LIMIT 1) AS hours
            FROM (VALUES ('razorpay'), ('stripe')) p (provider)
            JOIN public.{RUNS} x ON x.provider = p.provider
            GROUP BY p.provider
        LOOP
            IF COALESCE(r.ok_at, r.first_at) < pg_catalog.clock_timestamp()
                   - pg_catalog.make_interval(hours => GREATEST({STALE_HOURS}, 3 * r.hours)) THEN
                IF public.ledger_settlement_sync_alert('settlement_sync_stale',
                       CASE WHEN r.ok_at IS NULL THEN 'never_succeeded' ELSE 'not_current' END,
                       pg_catalog.jsonb_build_object('provider', r.provider)) THEN
                    v_written := v_written + 1;
                END IF;
            END IF;
        END LOOP;
        RETURN v_written;
    END $$
"""

REQUEST_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_sync_request(p_provider text) RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_grant uuid; v_actor uuid; v_ids bigint[];
    BEGIN
        IF p_provider IS NULL OR p_provider NOT IN ('razorpay', 'stripe', 'all') THEN
            RETURN pg_catalog.jsonb_build_object('result', 'bad_request');
        END IF;
        IF NOT EXISTS (SELECT 1 FROM (VALUES ('razorpay'), ('stripe')) p (provider)
                       WHERE p_provider IN (p.provider, 'all')
                         AND NOT EXISTS (SELECT 1 FROM public.{REQUESTS} q WHERE q.provider = p.provider
                                         AND NOT EXISTS (SELECT 1 FROM public.{RUNS} r WHERE r.request_id = q.id))) THEN
            RETURN pg_catalog.jsonb_build_object('result', 'already_requested');  -- before the step-up: nothing spent
        END IF;
        -- a grant is required whatever stepup_enforcement says (0082's rule): NULL is a refusal here
        v_grant := public.stepup_authorize('{ACTION}', 'settlement-sync:' || p_provider,
                                           pg_catalog.jsonb_build_object('provider', p_provider), '{REQUESTS}.request');
        IF v_grant IS NULL THEN
            RETURN pg_catalog.jsonb_build_object('result', 'step_up_required');
        END IF;
        SELECT g.user_id INTO v_actor FROM public.stepup_grants g WHERE g.id = v_grant;
        IF NOT EXISTS (SELECT 1 FROM public.users u WHERE u.id = v_actor AND u.is_active AND u.role = 'admin') THEN
            RETURN pg_catalog.jsonb_build_object('result', 'not_authorized');  -- the caller rolls back
        END IF;
        WITH ins AS (
            INSERT INTO public.{REQUESTS} (provider, requested_by, grant_id)
            SELECT p.provider, v_actor, v_grant FROM (VALUES ('razorpay'), ('stripe')) p (provider)
            WHERE p_provider IN (p.provider, 'all')
              AND NOT EXISTS (SELECT 1 FROM public.{REQUESTS} q WHERE q.provider = p.provider
                              AND NOT EXISTS (SELECT 1 FROM public.{RUNS} r WHERE r.request_id = q.id))
            RETURNING id)
        SELECT pg_catalog.array_agg(id ORDER BY id) INTO v_ids FROM ins;
        RETURN pg_catalog.jsonb_build_object('result', 'requested', 'request_ids', pg_catalog.to_jsonb(v_ids));
    END $$
"""

OVERVIEW_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_sync_overview()
    RETURNS TABLE (o_provider text, o_last_success_at timestamptz, o_watermark timestamptz, o_last_run_at timestamptz,
                   o_last_outcome text, o_last_error text, o_stale boolean, o_request_pending boolean,
                   o_discrepancies_30d bigint)
    LANGUAGE sql STABLE {SEC} AS $$
        SELECT p.provider,
               (SELECT max(r.at) FROM public.{RUNS} r WHERE r.provider = p.provider AND r.event = 'succeeded'),
               (SELECT r.fetched_to FROM public.{RUNS} r WHERE r.provider = p.provider AND r.event = 'succeeded'
                ORDER BY r.id DESC LIMIT 1),
               (SELECT max(r.at) FROM public.{RUNS} r WHERE r.provider = p.provider AND r.event = 'started'),
               (SELECT r.event FROM public.{RUNS} r WHERE r.provider = p.provider ORDER BY r.id DESC LIMIT 1),
               (SELECT r.error_code FROM public.{RUNS} r WHERE r.provider = p.provider AND r.event = 'failed'
                ORDER BY r.id DESC LIMIT 1),
               EXISTS (SELECT 1 FROM public.{RUNS} r WHERE r.provider = p.provider)
                 AND COALESCE((SELECT max(r.at) FROM public.{RUNS} r WHERE r.provider = p.provider
                               AND r.event = 'succeeded'), '-infinity'::timestamptz)
                     < pg_catalog.clock_timestamp() - pg_catalog.make_interval(hours => GREATEST({STALE_HOURS}, 3 *
                         COALESCE((SELECT r.interval_hours FROM public.{RUNS} r WHERE r.provider = p.provider
                                   AND r.event = 'started' ORDER BY r.id DESC LIMIT 1), 6))),
               EXISTS (SELECT 1 FROM public.{REQUESTS} q WHERE q.provider = p.provider
                       AND NOT EXISTS (SELECT 1 FROM public.{RUNS} r WHERE r.request_id = q.id)),
               (SELECT count(*) FROM public.{DISCREPANCIES} d WHERE d.provider = p.provider
                AND d.detected_at > pg_catalog.clock_timestamp() - interval '30 days')
        FROM (VALUES ('razorpay'), ('stripe')) p (provider) ORDER BY p.provider
    $$
"""

DISCREPANCIES_LIST_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_discrepancies_list(p_provider text)
    RETURNS TABLE (o_id bigint, o_provider text, o_settlement_ref text, o_line_ref text, o_code text,
                   o_reported_minor bigint, o_computed_minor bigint, o_detected_at timestamptz)
    LANGUAGE sql STABLE {SEC} AS $$
        SELECT d.id, d.provider, d.settlement_ref, d.line_ref, d.code, d.reported_minor, d.computed_minor, d.detected_at
        FROM public.{DISCREPANCIES} d WHERE p_provider IS NULL OR d.provider = p_provider
        ORDER BY d.id DESC LIMIT 1000
    $$
"""

# hyperchat_settle can do nothing but its five writers: no table, sequence or other function in the schema
SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; p text; t text; f record; bad text[] := '{{}}';
    BEGIN
        FOREACH g IN ARRAY ARRAY[{_Q(ROLES + ('public',))}] LOOP
            FOREACH t IN ARRAY ARRAY[{_Q(TABLES)}] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                    IF pg_catalog.has_table_privilege(g, 'public.' || t, p) <> (g = 'hyperchat_readonly' AND p = 'SELECT') THEN
                        bad := bad || pg_catalog.format('%s %s on %s', g, p, t);
                    END IF;
                END LOOP;
            END LOOP;
            FOR f IN SELECT unnest(ARRAY[{_Q(FUNCTIONS)}]) AS sig LOOP
                IF pg_catalog.has_function_privilege(g, f.sig, 'EXECUTE')
                   <> ((g = '{SETTLE}' AND f.sig IN ({_Q(SETTLE_FUNCTIONS)}))
                       OR (g = 'hyperchat_worker' AND f.sig IN ({_Q(WORKER_FUNCTIONS)}))
                       OR (g = 'hyperchat_app' AND f.sig IN ({_Q(APP_FUNCTIONS)}))) THEN
                    bad := bad || pg_catalog.format('%s EXECUTE %s', g, f.sig);
                END IF;
            END LOOP;
        END LOOP;
        FOR f IN SELECT c.oid::regclass::text AS name FROM pg_catalog.pg_class c
                 WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'v', 'm', 'p', 'f', 'S')
                   AND (pg_catalog.has_table_privilege('{SETTLE}', c.oid, 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
                        OR (c.relkind = 'S' AND pg_catalog.has_sequence_privilege('{SETTLE}', c.oid, 'USAGE, SELECT, UPDATE')))
        LOOP
            bad := bad || pg_catalog.format('{SETTLE} has a privilege on %s', f.name);
        END LOOP;
        FOR f IN SELECT p.oid::regprocedure::text AS sig FROM pg_catalog.pg_proc p
                 WHERE p.pronamespace = 'public'::regnamespace AND pg_catalog.has_function_privilege('{SETTLE}', p.oid, 'EXECUTE')
                   AND p.oid NOT IN ({", ".join(f"'{s}'::regprocedure" for s in SETTLE_FUNCTIONS)})
                   AND p.prorettype <> 'pg_catalog.trigger'::pg_catalog.regtype  -- callable only as a trigger
                   AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend d  -- an extension's own functions (pgcrypto)
                                   WHERE d.classid = 'pg_catalog.pg_proc'::regclass AND d.objid = p.oid
                                     AND d.deptype = 'e')
        LOOP
            bad := bad || pg_catalog.format('{SETTLE} may EXECUTE %s', f.sig);
        END LOOP;
        IF pg_catalog.cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0099 stopped: %', pg_catalog.array_to_string(bad, '; ');
        END IF;
    END $$
"""


def _action_check(actions) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    op.execute(f"ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({_Q(actions)}))")


def upgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{SETTLE}') THEN
                RAISE EXCEPTION '0099 stopped: role {SETTLE} is missing (run deploy/postgres/roles.sql first)';
            END IF;
        END $$
    """)
    _action_check(ACTIONS)
    op.execute(TABLES_SQL)
    for t in TABLES:
        op.execute(f"CREATE TRIGGER {t}_append_only BEFORE UPDATE OR DELETE ON public.{t} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {t}_append_only_truncate BEFORE TRUNCATE ON public.{t} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    for sql in (ALERT_SQL, START_SQL, APPLY_SQL, REPORT_SQL, FINISH_SQL, STALE_SQL, REQUEST_SQL, OVERVIEW_SQL,
                DISCREPANCIES_LIST_SQL):
        op.execute(sql)
    for t in TABLES:  # 0007's default privileges gave the runtime roles DML: revoke, then grant exactly
        op.execute(f"REVOKE ALL ON public.{t} FROM {EVERYONE}")
        op.execute(f"REVOKE ALL ON SEQUENCE public.{t}_id_seq FROM {EVERYONE}")
        op.execute(f"GRANT SELECT ON public.{t} TO hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(FUNCTIONS)} FROM {EVERYONE}")
    op.execute(f"GRANT USAGE ON SCHEMA public TO {SETTLE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(SETTLE_FUNCTIONS)} TO {SETTLE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(WORKER_FUNCTIONS)} TO hyperchat_worker")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(APP_FUNCTIONS)} TO hyperchat_app")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.{RUNS}) OR EXISTS (SELECT 1 FROM public.{REQUESTS})
               OR EXISTS (SELECT 1 FROM public.ledger_settlement_batches WHERE source <> 'file') THEN
                RAISE EXCEPTION 'downgrade of 0099 refused: settlement sync records exist (rollback of a deployed ledger is a restore)';
            END IF;
            IF EXISTS (SELECT 1 FROM public.stepup_challenges WHERE action = '{ACTION}') THEN
                RAISE EXCEPTION 'downgrade of 0099 stopped: step-up challenges for settlement syncs exist';
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {', '.join(FUNCTIONS)}")
    for t in reversed(TABLES):
        op.execute(f"DROP TABLE public.{t}")
    op.execute(f"REVOKE USAGE ON SCHEMA public FROM {SETTLE}")
    op.execute("ALTER TABLE public.ledger_settlement_batches DROP CONSTRAINT ledger_settlement_batches_actor_check")
    op.execute("ALTER TABLE public.ledger_settlement_batches ALTER COLUMN imported_by SET NOT NULL, "
               "ALTER COLUMN grant_id SET NOT NULL")
    op.execute("ALTER TABLE public.ledger_settlement_batches DROP CONSTRAINT ledger_settlement_batches_source_check")
    op.execute("ALTER TABLE public.ledger_settlement_batches ADD CONSTRAINT ledger_settlement_batches_source_check "
               "CHECK (source = 'file')")
    _action_check(OLD_ACTIONS)
