"""Shared ledger item 5, PR 1: settlement records, SHADOW EVIDENCE ONLY (coordinator-approved design r2, 2026-12-09).

Revision ID: 9006  (placeholder; the coordinator renumbers at merge)
Revises: 0083

A settlement record is a gateway's own report of what it paid out and for which payments: a Razorpay settlement
(`setl_...`) made of reconciliation rows, a Stripe payout (`po_...`) made of balance transactions. PR 1 holds the evidence
model and its two writers that need no worker: the FILE import (the historical, independent-check and recovery path) and
the owner's entry of BANK RECEIPTS. The API sync workers (Razorpay, Stripe) are later PRs on the same tables.

NOTHING HERE MOVES MONEY OR POSTS. No ledger_entries row is written (the settlement FX adjustment is ledger item 6), no
payout rule, threshold, instruction or figure changes (0075 untouched), no payout is executed, 0072's refusing seam
ledger_settlement_record keeps refusing, and NO PAYOUT FUNCTION READS THESE TABLES: a settlement, a receipt or a
reconciliation never authorizes a creator or agency payout (only 0075's ledger_payout_rules decide eligibility). A Stripe
donation stays in ledger_fx_unsettled (its payout blocked, L-FX-1) until item 6 posts its adjustment.

Provider-reported facts and the bank receipt are SEPARATE records, never merged:
* ledger_settlement_batches      one row per evidence batch: today a FILE (SHA-256 unique, size, label, format, amount unit,
                                 mapping state 'provisional', row count, period, who, step-up grant). The raw file is NOT
                                 stored (it can carry donor-identifying fields): the owner keeps the original off-database,
                                 encrypted, named by its SHA-256 (docs/ledger-settlements.md). The API PRs add source values.
* ledger_settlements             one per provider settlement / payout (provider_ref).
* ledger_settlement_states       the settlement's MUTABLE facts, append-only, newest governs: provider status, UTR.
* ledger_settlement_lines        one per transaction, IMMUTABLE money facts only (kind, payment id, currency, gross, fee, tax,
                                 net, FX facts). A line that disagrees with the stored one is a conflict: the whole batch is
                                 refused. net = gross - fee - tax.
* ledger_settlement_line_states  the line's MUTABLE facts, append-only, newest governs: settled, on_hold, provider status,
                                 available_on, settled_at. A line is READY to compare only when the provider says it is
                                 settled (Razorpay: settled and not on hold) or available (Stripe); otherwise it reads
                                 'pending' and nothing is compared (fail closed: unknown is pending).
* ledger_settlement_matches      append-only, newest per line governs: a line linked to its posted donation by
                                 (provider, provider_payment_id), the ledger's expected INR (for a Stripe non-INR donation
                                 its 0083 provisional amount), the settled INR (only when the line itself is INR) and the
                                 difference. Classes: exact, fx_difference, unexplained, needs_fx_evidence, pending,
                                 unmatched, not_compared.
* ledger_settlement_receipts     the BANK RECEIPT, a separate record: provider, stage (Razorpay bank_credit; Stripe
                                 partner_received at the US partner's bank, hyperchat_control), the settlement it claims
                                 to cover, bank reference, amount, value date, last four of the account, and how it arrived
                                 (owner entry now, statement import later). Append-only; a correction supersedes a row.
* ledger_settlement_reconciliations  append-only, newest per key governs: provider-reported net (today the SUM OF THE STORED
                                 LINES, basis 'line_sum': only as complete as what was imported; the API PRs add the
                                 provider's reported total, basis 'reported_total') against the receipts of a stage:
                                 matched, short, over, no_receipt, late, unexpected_receipt, accounted, withdrawn,
                                 unreconcilable. A status for review: it has no payout effect. A missing receipt reads
                                 'late' after ledger_settlement_policy.receipt_grace_days (default 3).
* ledger_settlement_policy       the one owner-set row (receipt_grace_days).

Objects (owner-owned; the append-only tables use 0067's ledger_entries_append_only, the owner too; hyperchat_readonly SELECT):
* ledger_settlement_import / _preview / _batches_list      hyperchat_app only. Import needs step-up
      ledger.settlement.import on settlement-file:{sha256} (the actor is the grant's user, an active admin, a grant is
      required even in draft: 0082's rule); the same SHA-256 answers already_imported; the preview writes nothing at all.
* ledger_settlement_receipt_record / _receipts_list / _reconciliations_list   hyperchat_app only. Recording a receipt needs
      step-up ledger.settlement.receipt on settlement-receipt:{provider}:{stage}.
* ledger_settlement_row_ok, _validate, _diff, _ready, _classify, _rematch, _reconcile, _status   owner-only.

No new database role in this PR (the sync worker's hyperchat_settle comes with the Razorpay PR). The step-up action CHECK
gains the two actions (0082's pattern). A self-check refuses unless the grants are exactly these. Downgrade refuses while
any batch or receipt exists.
"""

import importlib.util
import pathlib

from alembic import op

revision = "9006"
down_revision = "0083"
branch_labels = None
depends_on = None

OWNER_FN = "SET search_path = pg_catalog, public, pg_temp"
DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_9006", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _previous_actions() -> tuple:
    """The step-up action list of the newest earlier migration that defines one, whatever the chain."""
    here = pathlib.Path(__file__)
    for path in sorted(here.parent.glob("[0-9]*_*.py"), reverse=True):
        if path.name[:4] >= revision[:4] or "ACTIONS = " not in path.read_text(encoding="utf-8"):
            continue
        return _load(path.name).ACTIONS
    raise RuntimeError("no earlier step-up action list")


EVERYONE = _load("0083_ledger_stripe_postings.py").EVERYONE  # every runtime role at the base head, and PUBLIC
OLD_ACTIONS = _previous_actions()
ACTION = "ledger.settlement.import"
RECEIPT_ACTION = "ledger.settlement.receipt"
ACTIONS = OLD_ACTIONS + (ACTION, RECEIPT_ACTION)  # app.stepup.canonical.ACTIONS
LOCK = "pg_advisory_xact_lock(1936025708, 0)"  # ASCII 'setl': imports, receipts, rematches; no other user
BATCHES, SETTLEMENTS, STATES, LINES, LINE_STATES, MATCHES, RECEIPTS, RECONCILIATIONS, POLICY = (
    "ledger_settlement_batches", "ledger_settlements", "ledger_settlement_states", "ledger_settlement_lines",
    "ledger_settlement_line_states", "ledger_settlement_matches", "ledger_settlement_receipts",
    "ledger_settlement_reconciliations", "ledger_settlement_policy")
APPEND_ONLY = (BATCHES, SETTLEMENTS, STATES, LINES, LINE_STATES, MATCHES, RECEIPTS, RECONCILIATIONS)
TABLES = APPEND_ONLY + (POLICY,)
IMPORT = "public.ledger_settlement_import(text, text, text, bigint, text, text, jsonb)"
PREVIEW = "public.ledger_settlement_preview(uuid, text, text, jsonb)"
BATCHES_LIST = "public.ledger_settlement_batches_list()"
RECEIPT = ("public.ledger_settlement_receipt_record(text, text, text, text, text, bigint, date, text, text, bigint)")
RECEIPTS_LIST = "public.ledger_settlement_receipts_list()"
RECONCILIATIONS_LIST = "public.ledger_settlement_reconciliations_list(text, boolean)"
ROW_OK = "public.ledger_settlement_row_ok(jsonb)"
VALIDATE = "public.ledger_settlement_validate(text, jsonb)"
DIFF = "public.ledger_settlement_diff(text, jsonb)"
READY = "public.ledger_settlement_ready(text, boolean, boolean, text)"
CLASSIFY = "public.ledger_settlement_classify(text, text, text, text, bigint, boolean)"
REMATCH = "public.ledger_settlement_rematch(bigint, bigint[])"
RECONCILE = "public.ledger_settlement_reconcile(text, text)"
STATUS = "public.ledger_settlement_status(uuid, timestamp with time zone)"
APP_FUNCTIONS = (IMPORT, PREVIEW, BATCHES_LIST, RECEIPT, RECEIPTS_LIST, RECONCILIATIONS_LIST)
OWNER_ONLY_FUNCTIONS = (ROW_OK, VALIDATE, DIFF, READY, CLASSIFY, REMATCH, RECONCILE, STATUS)
FUNCTIONS = APP_FUNCTIONS + OWNER_ONLY_FUNCTIONS
_Q = lambda xs: ", ".join(f"'{x}'" for x in xs)  # noqa: E731
CLASSES = ("exact", "fx_difference", "unexplained", "needs_fx_evidence", "pending", "unmatched", "not_compared")
RECON_CLASSES = ("matched", "short", "over", "no_receipt", "late", "unexpected_receipt", "accounted", "withdrawn",
                 "unreconcilable")
KINDS = ("payment", "refund", "dispute", "adjustment", "fee", "transfer", "payout")
STATUSES = ("created", "processed", "failed", "pending", "in_transit", "paid", "canceled")
STAGES = ("bank_credit", "partner_received", "hyperchat_control")
SUBST = {"@OWNER_FN@": OWNER_FN, "@DEFINER@": DEFINER, "@LOCK@": LOCK, "@ACTION@": ACTION,
         "@RECEIPT_ACTION@": RECEIPT_ACTION, "@BATCHES@": BATCHES, "@SETTLEMENTS@": SETTLEMENTS, "@STATES@": STATES,
         "@LINES@": LINES, "@LINE_STATES@": LINE_STATES, "@MATCHES@": MATCHES, "@RECEIPTS@": RECEIPTS,
         "@RECONCILIATIONS@": RECONCILIATIONS, "@POLICY@": POLICY, "@KINDS@": _Q(KINDS), "@CLASSES@": _Q(CLASSES),
         "@RECON_CLASSES@": _Q(RECON_CLASSES), "@STATUSES@": _Q(STATUSES), "@STAGES@": _Q(STAGES)}


def _sql(text: str, late: tuple = ()) -> str:
    """The statement with its @TOKEN@s replaced; `late` names tokens a caller fills in afterwards."""
    for token, value in SUBST.items():
        text = text.replace(token, value)
    left = {w for w in text.replace("@>", "").split("@")[1::2]} - set(late)
    assert not left, f"unreplaced tokens: {left}"
    return text


PAIR = ("((provider = 'razorpay' AND stage = 'bank_credit') OR "
        "(provider = 'stripe' AND stage IN ('partner_received', 'hyperchat_control')))")

TABLES_SQL = _sql("""
    CREATE TABLE public.@BATCHES@ (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        source text NOT NULL DEFAULT 'file' CHECK (source = 'file'),  -- the API PRs widen this
        provider text NOT NULL CHECK (provider IN ('razorpay', 'stripe')),
        label text NOT NULL CHECK (char_length(label) BETWEEN 1 AND 255 AND label !~ '[/\\\\]'),
        sha256 text NOT NULL UNIQUE CHECK (sha256 ~ '^[0-9a-f]{64}$'),
        size_bytes bigint NOT NULL CHECK (size_bytes BETWEEN 1 AND 10485760),
        format_version text NOT NULL CHECK (format_version ~ '^[a-z0-9-]{3,40}$'),
        amount_unit text NOT NULL CHECK (amount_unit IN ('minor', 'major')),
        mapping text NOT NULL DEFAULT 'provisional' CHECK (mapping IN ('provisional', 'frozen')),
        row_count integer NOT NULL CHECK (row_count BETWEEN 1 AND 50000),
        period_from date,
        period_to date,
        imported_by uuid NOT NULL,
        grant_id uuid NOT NULL,
        imported_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        CHECK ((period_from IS NULL) = (period_to IS NULL) AND (period_from IS NULL OR period_from <= period_to))
    );
    CREATE TABLE public.@SETTLEMENTS@ (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        provider text NOT NULL CHECK (provider IN ('razorpay', 'stripe')),
        provider_ref text NOT NULL CHECK (provider_ref ~ '^[A-Za-z0-9_]{1,80}$'),
        first_batch_id bigint NOT NULL REFERENCES public.@BATCHES@ (id),
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        UNIQUE (provider, provider_ref)
    );
    CREATE TABLE public.@STATES@ (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        settlement_id bigint NOT NULL REFERENCES public.@SETTLEMENTS@ (id),
        batch_id bigint NOT NULL REFERENCES public.@BATCHES@ (id),
        status text CHECK (status IN (@STATUSES@)),
        utr text CHECK (utr IS NULL OR utr ~ '^[A-Za-z0-9_-]{1,64}$'),
        observed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        CHECK (status IS NOT NULL OR utr IS NOT NULL)
    );
    CREATE INDEX @STATES@_settlement_idx ON public.@STATES@ (settlement_id, id DESC);
    CREATE TABLE public.@LINES@ (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        settlement_id bigint NOT NULL REFERENCES public.@SETTLEMENTS@ (id),
        batch_id bigint NOT NULL REFERENCES public.@BATCHES@ (id),
        line_ref text NOT NULL CHECK (line_ref ~ '^[A-Za-z0-9_]{1,80}$'),
        kind text NOT NULL CHECK (kind IN (@KINDS@)),
        provider_payment_id text CHECK (provider_payment_id IS NULL OR provider_payment_id ~ '^[A-Za-z0-9_]{1,80}$'),
        currency character(3) NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
        gross_minor bigint NOT NULL CHECK (gross_minor BETWEEN -9999999999999 AND 9999999999999),
        fee_minor bigint NOT NULL CHECK (fee_minor BETWEEN -9999999999999 AND 9999999999999),
        tax_minor bigint NOT NULL CHECK (tax_minor BETWEEN -9999999999999 AND 9999999999999),
        net_minor bigint NOT NULL CHECK (net_minor BETWEEN -9999999999999 AND 9999999999999),
        customer_facing_minor bigint,
        customer_facing_currency character(3) CHECK (customer_facing_currency ~ '^[A-Z]{3}$'),
        exchange_rate numeric(18,8) CHECK (exchange_rate IS NULL OR exchange_rate > 0),
        occurred_at timestamptz,
        UNIQUE (settlement_id, line_ref),
        CHECK (net_minor = gross_minor - fee_minor - tax_minor),
        CHECK ((customer_facing_minor IS NULL) = (customer_facing_currency IS NULL)),
        CHECK (kind <> 'payment' OR (gross_minor > 0 AND fee_minor >= 0 AND tax_minor >= 0
                                     AND provider_payment_id IS NOT NULL)),
        CHECK (kind <> 'refund' OR gross_minor < 0)
    );
    CREATE INDEX @LINES@_payment_idx ON public.@LINES@ (provider_payment_id) WHERE provider_payment_id IS NOT NULL;
    CREATE TABLE public.@LINE_STATES@ (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        line_id bigint NOT NULL REFERENCES public.@LINES@ (id),
        batch_id bigint NOT NULL REFERENCES public.@BATCHES@ (id),
        settled boolean,
        on_hold boolean,
        provider_status text CHECK (provider_status IS NULL OR provider_status ~ '^[a-z_]{1,32}$'),
        available_on timestamptz,
        settled_at timestamptz,
        observed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        CHECK (settled IS NOT NULL OR on_hold IS NOT NULL OR provider_status IS NOT NULL OR available_on IS NOT NULL
               OR settled_at IS NOT NULL)
    );
    CREATE INDEX @LINE_STATES@_line_idx ON public.@LINE_STATES@ (line_id, id DESC);
    CREATE TABLE public.@MATCHES@ (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        line_id bigint NOT NULL REFERENCES public.@LINES@ (id),
        class text NOT NULL CHECK (class IN (@CLASSES@)),
        donation_id uuid,
        ledger_entry_id bigint,  -- no FK, as 0083's FX record: ledger_entries are append-only and checker L8 proves the link
        expected_inr_paise bigint,
        settled_inr_paise bigint,
        diff_paise bigint,
        matched_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        matched_by text NOT NULL DEFAULT session_user,
        CHECK ((donation_id IS NULL) = (ledger_entry_id IS NULL)),
        CHECK (diff_paise IS NOT DISTINCT FROM (settled_inr_paise - expected_inr_paise)),
        CHECK (class <> 'exact' OR (diff_paise = 0 AND ledger_entry_id IS NOT NULL)),
        CHECK (class NOT IN ('fx_difference', 'unexplained') OR (diff_paise <> 0 AND ledger_entry_id IS NOT NULL)),
        CHECK (class NOT IN ('needs_fx_evidence', 'pending') OR (settled_inr_paise IS NULL
                                                                 AND ledger_entry_id IS NOT NULL)),
        CHECK (class <> 'unmatched' OR (ledger_entry_id IS NULL AND settled_inr_paise IS NULL))
    );
    CREATE INDEX @MATCHES@_line_idx ON public.@MATCHES@ (line_id, id DESC);
    CREATE TABLE public.@RECEIPTS@ (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        provider text NOT NULL CHECK (provider IN ('razorpay', 'stripe')),
        stage text NOT NULL CHECK (stage IN (@STAGES@)),
        settlement_ref text CHECK (settlement_ref IS NULL OR settlement_ref ~ '^[A-Za-z0-9_]{1,80}$'),
        reference text CHECK (reference IS NULL OR reference ~ '^[A-Za-z0-9_/.-]{1,64}$'),
        currency character(3) NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
        amount_minor bigint NOT NULL CHECK (amount_minor BETWEEN 0 AND 9999999999999),
        received_on date NOT NULL CHECK (received_on >= DATE '2020-01-01'),
        bank_last4 text CHECK (bank_last4 IS NULL OR bank_last4 ~ '^[0-9]{4}$'),
        source text NOT NULL CHECK (source IN ('owner_entry', 'statement_import')),
        note text CHECK (note IS NULL OR char_length(note) <= 500),
        supersedes_id bigint UNIQUE REFERENCES public.@RECEIPTS@ (id),
        entered_by uuid NOT NULL,
        grant_id uuid NOT NULL,
        entered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        CHECK (""" + PAIR + """),
        CHECK (amount_minor > 0 OR supersedes_id IS NOT NULL)  -- zero only withdraws an earlier receipt
    );
    CREATE INDEX @RECEIPTS@_ref_idx ON public.@RECEIPTS@ (provider, stage, settlement_ref);
    CREATE TABLE public.@RECONCILIATIONS@ (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        provider text NOT NULL CHECK (provider IN ('razorpay', 'stripe')),
        stage text NOT NULL CHECK (stage IN (@STAGES@)),
        settlement_ref text,
        receipt_id bigint REFERENCES public.@RECEIPTS@ (id),
        basis text NOT NULL CHECK (basis IN ('line_sum', 'reported_total')),
        currency character(3),
        provider_net_minor bigint,
        receipt_total_minor bigint,
        diff_minor bigint,
        class text NOT NULL CHECK (class IN (@RECON_CLASSES@)),
        receipts_count integer NOT NULL DEFAULT 0,
        computed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        CHECK (""" + PAIR + """),
        CHECK (class = 'unreconcilable' OR diff_minor IS NOT DISTINCT FROM (receipt_total_minor - provider_net_minor)),
        CHECK (class <> 'unreconcilable' OR diff_minor IS NULL),  -- a difference across currencies is nothing
        CHECK (class <> 'matched' OR diff_minor = 0),
        CHECK (class <> 'short' OR diff_minor < 0),
        CHECK (class <> 'over' OR diff_minor > 0),
        CHECK ((receipt_id IS NOT NULL) = (class IN ('unexpected_receipt', 'accounted', 'withdrawn')))
    );
    CREATE INDEX @RECONCILIATIONS@_key_idx ON public.@RECONCILIATIONS@ (provider, stage, settlement_ref, id DESC);
    CREATE TABLE public.@POLICY@ (
        singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
        receipt_grace_days integer NOT NULL DEFAULT 3 CHECK (receipt_grace_days BETWEEN 0 AND 60),
        updated_at timestamptz NOT NULL DEFAULT now()
    );
    INSERT INTO public.@POLICY@ DEFAULT VALUES;
""")

# ── validation: a file is accepted whole or not at all ─────────────────────────────────────────────────────────────
ROW_OK_SQL = _sql("""
    CREATE FUNCTION public.ledger_settlement_row_ok(e jsonb) RETURNS boolean
    LANGUAGE plpgsql STABLE @OWNER_FN@ AS $$
    DECLARE k text; g bigint; f bigint; t bigint; n bigint;
    BEGIN
        IF jsonb_typeof(e) IS DISTINCT FROM 'object' THEN RETURN false; END IF;
        IF EXISTS (SELECT 1 FROM jsonb_object_keys(e) x
                   WHERE x NOT IN ('settlement_ref', 'utr', 'line_ref', 'kind', 'provider_payment_id', 'currency',
                                   'gross_minor', 'fee_minor', 'tax_minor', 'net_minor', 'customer_facing_minor',
                                   'customer_facing_currency', 'exchange_rate', 'occurred_at', 'settled', 'on_hold',
                                   'provider_status', 'available_on', 'settled_at')) THEN
            RETURN false;  -- a column the parser does not whitelist is never stored
        END IF;
        IF NOT COALESCE(jsonb_typeof(e -> 'settlement_ref') = 'string' AND (e ->> 'settlement_ref') ~ '^[A-Za-z0-9_]{1,80}$'
                        AND jsonb_typeof(e -> 'line_ref') = 'string' AND (e ->> 'line_ref') ~ '^[A-Za-z0-9_]{1,80}$'
                        AND jsonb_typeof(e -> 'kind') = 'string' AND (e ->> 'kind') IN (@KINDS@)
                        AND jsonb_typeof(e -> 'currency') = 'string' AND (e ->> 'currency') ~ '^[A-Z]{3}$', false) THEN
            RETURN false;
        END IF;
        FOREACH k IN ARRAY ARRAY['gross_minor', 'fee_minor', 'tax_minor', 'net_minor'] LOOP
            IF NOT COALESCE(jsonb_typeof(e -> k) = 'number' AND (e ->> k) ~ '^-?[0-9]{1,13}$', false) THEN
                RETURN false;
            END IF;
        END LOOP;
        IF NOT COALESCE(COALESCE(jsonb_typeof(e -> 'utr'), 'null') = 'null'
                        OR (jsonb_typeof(e -> 'utr') = 'string' AND (e ->> 'utr') ~ '^[A-Za-z0-9_-]{1,64}$'), false)
           OR NOT COALESCE(COALESCE(jsonb_typeof(e -> 'provider_payment_id'), 'null') = 'null'
                           OR (jsonb_typeof(e -> 'provider_payment_id') = 'string'
                               AND (e ->> 'provider_payment_id') ~ '^[A-Za-z0-9_]{1,80}$'), false)
           OR NOT COALESCE(COALESCE(jsonb_typeof(e -> 'provider_status'), 'null') = 'null'
                           OR (jsonb_typeof(e -> 'provider_status') = 'string'
                               AND (e ->> 'provider_status') ~ '^[a-z_]{1,32}$'), false) THEN
            RETURN false;
        END IF;
        FOREACH k IN ARRAY ARRAY['settled', 'on_hold'] LOOP
            IF NOT COALESCE(COALESCE(jsonb_typeof(e -> k), 'null') IN ('null', 'boolean'), false) THEN
                RETURN false;
            END IF;
        END LOOP;
        IF (COALESCE(jsonb_typeof(e -> 'customer_facing_minor'), 'null') = 'null')
           <> (COALESCE(jsonb_typeof(e -> 'customer_facing_currency'), 'null') = 'null') THEN
            RETURN false;  -- the customer-facing amount and its currency come together
        END IF;
        IF COALESCE(jsonb_typeof(e -> 'customer_facing_minor'), 'null') <> 'null'
           AND NOT COALESCE(jsonb_typeof(e -> 'customer_facing_minor') = 'number'
                            AND (e ->> 'customer_facing_minor') ~ '^-?[0-9]{1,13}$'
                            AND jsonb_typeof(e -> 'customer_facing_currency') = 'string'
                            AND (e ->> 'customer_facing_currency') ~ '^[A-Z]{3}$', false) THEN
            RETURN false;
        END IF;
        IF COALESCE(jsonb_typeof(e -> 'exchange_rate'), 'null') <> 'null'
           AND NOT COALESCE(jsonb_typeof(e -> 'exchange_rate') IN ('string', 'number')
                            AND (e ->> 'exchange_rate') ~ '^[0-9]{1,10}([.][0-9]{1,8})?$'
                            AND (e ->> 'exchange_rate')::numeric > 0, false) THEN
            RETURN false;
        END IF;
        FOREACH k IN ARRAY ARRAY['occurred_at', 'available_on', 'settled_at'] LOOP
            IF COALESCE(jsonb_typeof(e -> k), 'null') <> 'null' THEN
                IF NOT COALESCE(jsonb_typeof(e -> k) = 'string' AND (e ->> k) ~
                       '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]{1,6})?(Z|[+-][0-9]{2}:[0-9]{2})$',
                       false) THEN
                    RETURN false;
                END IF;
                PERFORM (e ->> k)::timestamptz;  -- a real date; an impossible one raises into the handler
            END IF;
        END LOOP;
        g := (e ->> 'gross_minor')::bigint; f := (e ->> 'fee_minor')::bigint; t := (e ->> 'tax_minor')::bigint;
        n := (e ->> 'net_minor')::bigint;
        IF n <> g - f - t THEN RETURN false; END IF;
        IF (e ->> 'kind') = 'payment' AND NOT (g > 0 AND f >= 0 AND t >= 0
                                               AND COALESCE(jsonb_typeof(e -> 'provider_payment_id'), 'null') = 'string')
        THEN
            RETURN false;
        END IF;
        IF (e ->> 'kind') = 'refund' AND NOT g < 0 THEN RETURN false; END IF;
        RETURN true;
    EXCEPTION WHEN others THEN
        RETURN false;
    END $$
""")

VALIDATE_SQL = _sql("""
    CREATE FUNCTION public.ledger_settlement_validate(p_provider text, p_rows jsonb) RETURNS text
    LANGUAGE plpgsql STABLE @OWNER_FN@ AS $$
    DECLARE v_bad bigint; v_dup text;
    BEGIN
        IF p_provider IS NULL OR p_provider NOT IN ('razorpay', 'stripe') OR p_rows IS NULL
           OR jsonb_typeof(p_rows) <> 'array' OR jsonb_array_length(p_rows) NOT BETWEEN 1 AND 50000 THEN
            RETURN 'bad_request';
        END IF;
        SELECT min(x.ord) INTO v_bad FROM jsonb_array_elements(p_rows) WITH ORDINALITY x (e, ord)
        WHERE NOT public.ledger_settlement_row_ok(x.e);
        IF v_bad IS NOT NULL THEN
            RETURN 'bad_row:' || v_bad;
        END IF;
        SELECT x.e ->> 'line_ref' INTO v_dup FROM jsonb_array_elements(p_rows) x (e)
        GROUP BY x.e ->> 'settlement_ref', x.e ->> 'line_ref' HAVING count(*) > 1 LIMIT 1;
        IF FOUND THEN
            RETURN 'duplicate_line';
        END IF;
        IF EXISTS (SELECT 1 FROM jsonb_array_elements(p_rows) x (e) WHERE x.e ->> 'utr' IS NOT NULL
                   GROUP BY x.e ->> 'settlement_ref' HAVING count(DISTINCT x.e ->> 'utr') > 1) THEN
            RETURN 'utr_conflict';
        END IF;
        RETURN 'ok';
    END $$
""")

DIFF_SQL = _sql("""
    CREATE FUNCTION public.ledger_settlement_diff(p_provider text, p_rows jsonb)
    RETURNS TABLE (o_new integer, o_existing integer, o_conflicts integer)
    LANGUAGE sql STABLE @OWNER_FN@ AS $$
        WITH j AS (
            SELECT r.e, l.id AS lid,
                   (SELECT t.utr FROM public.@STATES@ t WHERE t.settlement_id = s.id AND t.utr IS NOT NULL
                    ORDER BY t.id DESC LIMIT 1) AS s_utr,
                   (l.id IS NOT NULL
                    AND l.kind = r.e ->> 'kind'
                    AND l.provider_payment_id IS NOT DISTINCT FROM r.e ->> 'provider_payment_id'
                    AND l.currency::text = r.e ->> 'currency'
                    AND l.gross_minor = (r.e ->> 'gross_minor')::bigint
                    AND l.fee_minor = (r.e ->> 'fee_minor')::bigint
                    AND l.tax_minor = (r.e ->> 'tax_minor')::bigint
                    AND l.net_minor = (r.e ->> 'net_minor')::bigint
                    AND l.customer_facing_minor IS NOT DISTINCT FROM (r.e ->> 'customer_facing_minor')::bigint
                    AND l.customer_facing_currency::text IS NOT DISTINCT FROM r.e ->> 'customer_facing_currency'
                    AND l.exchange_rate IS NOT DISTINCT FROM (r.e ->> 'exchange_rate')::numeric(18,8)
                    AND l.occurred_at IS NOT DISTINCT FROM (r.e ->> 'occurred_at')::timestamptz) AS same
            FROM jsonb_array_elements(p_rows) r (e)
            LEFT JOIN public.@SETTLEMENTS@ s ON s.provider = p_provider AND s.provider_ref = r.e ->> 'settlement_ref'
            LEFT JOIN public.@LINES@ l ON l.settlement_id = s.id AND l.line_ref = r.e ->> 'line_ref'
        )
        SELECT (count(*) FILTER (WHERE lid IS NULL))::integer,
               (count(*) FILTER (WHERE lid IS NOT NULL AND same))::integer,
               (count(*) FILTER (WHERE (lid IS NOT NULL AND NOT same)
                                 OR (s_utr IS NOT NULL AND e ->> 'utr' IS NOT NULL AND s_utr <> e ->> 'utr')))::integer
        FROM j
    $$
""")

READY_SQL = _sql("""
    CREATE FUNCTION public.ledger_settlement_ready(p_provider text, p_settled boolean, p_on_hold boolean, p_status text)
    RETURNS boolean LANGUAGE sql IMMUTABLE @OWNER_FN@ AS $$
        -- unknown is NOT ready: a line is compared only when the provider says it is settled (Razorpay, not on hold)
        -- or available (Stripe)
        SELECT CASE p_provider WHEN 'razorpay' THEN COALESCE(p_settled, false) AND NOT COALESCE(p_on_hold, false)
                               WHEN 'stripe' THEN COALESCE(p_status = 'available', false)
                               ELSE false END
    $$
""")

CLASSIFY_SQL = _sql("""
    CREATE FUNCTION public.ledger_settlement_classify(p_provider text, p_kind text, p_payment_id text, p_currency text,
                                                      p_gross bigint, p_ready boolean)
    RETURNS TABLE (o_class text, o_donation uuid, o_entry bigint, o_expected bigint, o_settled bigint, o_diff bigint)
    LANGUAGE plpgsql STABLE @OWNER_FN@ AS $$
    DECLARE g record;
    BEGIN
        IF p_kind NOT IN ('payment', 'refund', 'dispute') THEN
            RETURN QUERY SELECT 'not_compared'::text, NULL::uuid, NULL::bigint, NULL::bigint, NULL::bigint, NULL::bigint;
            RETURN;
        END IF;
        SELECT l.id, l.donation_id, l.amount_inr_paise, l.currency INTO g FROM public.ledger_entries l
        WHERE p_payment_id IS NOT NULL AND l.provider = p_provider AND l.provider_payment_id = p_payment_id
          AND l.entry_kind = 'gross_recognized'
        ORDER BY l.id LIMIT 1;
        IF NOT FOUND THEN
            RETURN QUERY SELECT 'unmatched'::text, NULL::uuid, NULL::bigint, NULL::bigint, NULL::bigint, NULL::bigint;
            RETURN;
        END IF;
        IF p_kind <> 'payment' THEN  -- a refund or dispute line is linked to its donation; the total is compared in status
            RETURN QUERY SELECT 'not_compared'::text, g.donation_id, g.id, NULL::bigint, NULL::bigint, NULL::bigint;
            RETURN;
        END IF;
        IF NOT COALESCE(p_ready, false) THEN  -- not settled / available yet: nothing is compared
            RETURN QUERY SELECT 'pending'::text, g.donation_id, g.id, g.amount_inr_paise, NULL::bigint, NULL::bigint;
            RETURN;
        END IF;
        IF p_currency <> 'INR' THEN  -- the INR value of a foreign-currency line is unknown (G4): never guessed
            RETURN QUERY SELECT 'needs_fx_evidence'::text, g.donation_id, g.id, g.amount_inr_paise, NULL::bigint,
                                NULL::bigint;
            RETURN;
        END IF;
        RETURN QUERY SELECT CASE WHEN p_gross = g.amount_inr_paise THEN 'exact'
                                 WHEN g.currency <> 'INR' THEN 'fx_difference' ELSE 'unexplained' END::text,
                            g.donation_id, g.id, g.amount_inr_paise, p_gross, p_gross - g.amount_inr_paise;
    END $$
""")

REMATCH_SQL = _sql("""
    CREATE FUNCTION public.ledger_settlement_rematch(p_batch bigint, p_settlements bigint[]) RETURNS integer
    LANGUAGE plpgsql @OWNER_FN@ AS $$
    DECLARE v integer;
    BEGIN
        PERFORM @LOCK@;
        WITH cur AS (SELECT DISTINCT ON (m.line_id) m.* FROM public.@MATCHES@ m ORDER BY m.line_id, m.id DESC),
        todo AS (
            SELECT l.id AS line_id, c.*
            FROM public.@LINES@ l
            JOIN public.@SETTLEMENTS@ s ON s.id = l.settlement_id
            LEFT JOIN LATERAL (SELECT t.settled, t.on_hold, t.provider_status FROM public.@LINE_STATES@ t
                               WHERE t.line_id = l.id ORDER BY t.id DESC LIMIT 1) st ON true
            CROSS JOIN LATERAL public.ledger_settlement_classify(
                s.provider, l.kind, l.provider_payment_id, l.currency::text, l.gross_minor,
                public.ledger_settlement_ready(s.provider, st.settled, st.on_hold, st.provider_status)) c
            LEFT JOIN cur ON cur.line_id = l.id
            WHERE (p_batch IS NULL AND p_settlements IS NULL OR l.batch_id = p_batch OR l.settlement_id = ANY(p_settlements))
              AND (cur.id IS NULL
                   OR (cur.class, cur.donation_id, cur.ledger_entry_id, cur.expected_inr_paise, cur.settled_inr_paise)
                      IS DISTINCT FROM (c.o_class, c.o_donation, c.o_entry, c.o_expected, c.o_settled))
        )
        INSERT INTO public.@MATCHES@ (line_id, class, donation_id, ledger_entry_id, expected_inr_paise, settled_inr_paise,
                                      diff_paise)
        SELECT t.line_id, t.o_class, t.o_donation, t.o_entry, t.o_expected, t.o_settled, t.o_diff FROM todo t;
        GET DIAGNOSTICS v = ROW_COUNT;
        RETURN v;
    END $$
""")

RECONCILE_SQL = _sql("""
    CREATE FUNCTION public.ledger_settlement_reconcile(p_provider text, p_ref text) RETURNS integer
    LANGUAGE plpgsql @OWNER_FN@ AS $$
    DECLARE r record; v_prev record; v_total bigint; v_n integer; v_cmin text; v_cmax text; v_class text; v_diff bigint;
            v_grace integer; v_written integer := 0; v_desired text; v_net bigint; v_cur text;
    BEGIN
        SELECT receipt_grace_days INTO v_grace FROM public.@POLICY@;
        -- the provider-reported net of each settlement (today the sum of its stored lines) against each stage's receipts
        FOR r IN
            SELECT s.provider_ref, st.stage, min(l.currency::text) AS cmin, max(l.currency::text) AS cmax,
                   sum(l.net_minor) AS provider_net,
                   COALESCE(max(l.occurred_at), min(b.imported_at)) AS last_at
            FROM public.@SETTLEMENTS@ s
            JOIN public.@LINES@ l ON l.settlement_id = s.id
            JOIN public.@BATCHES@ b ON b.id = s.first_batch_id
            CROSS JOIN (VALUES ('razorpay', 'bank_credit'), ('stripe', 'partner_received'),
                               ('stripe', 'hyperchat_control')) st (provider, stage)
            WHERE s.provider = p_provider AND st.provider = p_provider AND (p_ref IS NULL OR s.provider_ref = p_ref)
            GROUP BY s.provider_ref, st.stage
        LOOP
            SELECT sum(c.amount_minor), count(*), min(c.currency::text), max(c.currency::text)
              INTO v_total, v_n, v_cmin, v_cmax
            FROM public.@RECEIPTS@ c
            WHERE c.provider = p_provider AND c.stage = r.stage AND c.settlement_ref = r.provider_ref
              AND c.amount_minor > 0 AND NOT EXISTS (SELECT 1 FROM public.@RECEIPTS@ x WHERE x.supersedes_id = c.id);
            v_diff := NULL;
            v_net := CASE WHEN r.cmin <> r.cmax THEN NULL ELSE r.provider_net END;  -- a sum across currencies is nothing
            v_cur := CASE WHEN r.cmin <> r.cmax THEN NULL ELSE r.cmin END;
            IF r.cmin <> r.cmax OR (v_n > 0 AND (v_cmin <> v_cmax OR v_cmin <> r.cmin)) THEN
                v_class := 'unreconcilable';  -- more than one currency, or a receipt in another currency: no comparison
                v_total := CASE WHEN v_n > 0 THEN v_total END;
            ELSIF v_n = 0 THEN
                v_total := NULL;
                v_class := CASE WHEN r.last_at + make_interval(days => v_grace) < clock_timestamp() THEN 'late'
                                ELSE 'no_receipt' END;
            ELSE
                v_diff := v_total - v_net;
                v_class := CASE WHEN v_diff = 0 THEN 'matched' WHEN v_diff < 0 THEN 'short' ELSE 'over' END;
            END IF;
            SELECT * INTO v_prev FROM public.@RECONCILIATIONS@ q
            WHERE q.provider = p_provider AND q.stage = r.stage AND q.settlement_ref = r.provider_ref
              AND q.receipt_id IS NULL ORDER BY q.id DESC LIMIT 1;
            IF NOT FOUND OR (v_prev.class, v_prev.provider_net_minor, v_prev.receipt_total_minor)
                            IS DISTINCT FROM (v_class, v_net, v_total) THEN
                INSERT INTO public.@RECONCILIATIONS@ (provider, stage, settlement_ref, basis, currency, provider_net_minor,
                                                      receipt_total_minor, diff_minor, class, receipts_count)
                VALUES (p_provider, r.stage, r.provider_ref, 'line_sum', v_cur, v_net, v_total, v_diff,
                        v_class, COALESCE(v_n, 0));
                v_written := v_written + 1;
            END IF;
        END LOOP;
        -- a receipt: unexpected while no settlement of that reference exists, accounted once one does, withdrawn if replaced
        FOR r IN
            SELECT c.id, c.stage, c.settlement_ref, c.currency, c.amount_minor,
                   EXISTS (SELECT 1 FROM public.@RECEIPTS@ x WHERE x.supersedes_id = c.id) OR c.amount_minor = 0 AS gone,
                   EXISTS (SELECT 1 FROM public.@SETTLEMENTS@ s WHERE s.provider = c.provider
                           AND s.provider_ref = c.settlement_ref) AS has_settlement
            FROM public.@RECEIPTS@ c
            WHERE c.provider = p_provider AND (p_ref IS NULL OR c.settlement_ref IS NOT DISTINCT FROM p_ref
                                               OR c.settlement_ref IS NULL)
        LOOP
            v_desired := CASE WHEN r.gone THEN 'withdrawn' WHEN r.has_settlement THEN 'accounted'
                              ELSE 'unexpected_receipt' END;
            SELECT * INTO v_prev FROM public.@RECONCILIATIONS@ q WHERE q.receipt_id = r.id ORDER BY q.id DESC LIMIT 1;
            IF (NOT FOUND AND v_desired = 'unexpected_receipt') OR (FOUND AND v_prev.class <> v_desired) THEN
                INSERT INTO public.@RECONCILIATIONS@ (provider, stage, settlement_ref, receipt_id, basis, currency,
                                                      receipt_total_minor, class, receipts_count)
                VALUES (p_provider, r.stage, r.settlement_ref, r.id, 'line_sum', r.currency,
                        CASE WHEN v_desired = 'withdrawn' THEN NULL ELSE r.amount_minor END, v_desired, 1);
                v_written := v_written + 1;
            END IF;
        END LOOP;
        RETURN v_written;
    END $$
""")

IMPORT_SQL = _sql("""
    CREATE FUNCTION public.ledger_settlement_import(p_provider text, p_label text, p_sha256 text, p_size bigint,
                                                    p_format text, p_unit text, p_rows jsonb)
    RETURNS jsonb LANGUAGE plpgsql @DEFINER@ AS $$
    DECLARE v_check text; v_batch bigint; v_grant uuid; v_actor uuid; v_n integer; v_new integer; v_diff record;
            v_from date; v_to date; v_ids bigint[]; v_lines bigint[]; v_ref text; v_recon integer := 0;
    BEGIN
        IF p_label IS NULL OR char_length(p_label) NOT BETWEEN 1 AND 255 OR p_label ~ '[/\\\\]'
           OR p_sha256 IS NULL OR p_sha256 !~ '^[0-9a-f]{64}$' OR p_size IS NULL OR p_size NOT BETWEEN 1 AND 10485760
           OR p_format IS NULL OR p_format !~ '^[a-z0-9-]{3,40}$' OR p_unit IS NULL OR p_unit NOT IN ('minor', 'major') THEN
            RETURN jsonb_build_object('result', 'bad_request');
        END IF;
        v_check := public.ledger_settlement_validate(p_provider, p_rows);
        IF v_check <> 'ok' THEN
            RETURN jsonb_strip_nulls(jsonb_build_object('result', split_part(v_check, ':', 1),
                                                        'detail', nullif(split_part(v_check, ':', 2), '')));
        END IF;
        v_n := jsonb_array_length(p_rows);
        PERFORM @LOCK@;
        SELECT f.id INTO v_batch FROM public.@BATCHES@ f WHERE f.sha256 = p_sha256;
        IF FOUND THEN  -- before the step-up: nothing is spent on a file already stored
            RETURN jsonb_build_object('result', 'already_imported', 'batch_id', v_batch);
        END IF;
        SELECT * INTO v_diff FROM public.ledger_settlement_diff(p_provider, p_rows);
        IF v_diff.o_conflicts > 0 THEN
            RETURN jsonb_build_object('result', 'conflict', 'conflicts', v_diff.o_conflicts);
        END IF;
        -- a grant is required whatever stepup_enforcement says (0082's rule): NULL is a refusal here
        v_grant := public.stepup_authorize('@ACTION@', 'settlement-file:' || p_sha256,
                                           jsonb_build_object('provider', p_provider, 'rows', v_n::text,
                                                              'sha256', p_sha256),
                                           '@BATCHES@.import');
        IF v_grant IS NULL THEN
            RETURN jsonb_build_object('result', 'step_up_required');
        END IF;
        SELECT g.user_id INTO v_actor FROM public.stepup_grants g WHERE g.id = v_grant;
        IF NOT EXISTS (SELECT 1 FROM public.users u WHERE u.id = v_actor AND u.is_active AND u.role = 'admin') THEN
            RETURN jsonb_build_object('result', 'not_authorized');  -- the caller rolls back: the grant stays unspent
        END IF;
        SELECT min((x.e ->> 'occurred_at')::timestamptz AT TIME ZONE 'UTC')::date,
               max((x.e ->> 'occurred_at')::timestamptz AT TIME ZONE 'UTC')::date INTO v_from, v_to
        FROM jsonb_array_elements(p_rows) x (e);
        INSERT INTO public.@BATCHES@ (provider, label, sha256, size_bytes, format_version, amount_unit, row_count,
                                      period_from, period_to, imported_by, grant_id)
        VALUES (p_provider, p_label, p_sha256, p_size, p_format, p_unit, v_n, v_from, v_to, v_actor, v_grant)
        RETURNING id INTO v_batch;
        INSERT INTO public.@SETTLEMENTS@ (provider, provider_ref, first_batch_id)
        SELECT DISTINCT p_provider, x.e ->> 'settlement_ref', v_batch FROM jsonb_array_elements(p_rows) x (e)
        ON CONFLICT (provider, provider_ref) DO NOTHING;
        INSERT INTO public.@STATES@ (settlement_id, batch_id, utr)  -- a UTR is recorded once, when first seen
        SELECT s.id, v_batch, q.utr
        FROM (SELECT x.e ->> 'settlement_ref' AS ref, max(x.e ->> 'utr') AS utr
              FROM jsonb_array_elements(p_rows) x (e) GROUP BY 1) q
        JOIN public.@SETTLEMENTS@ s ON s.provider = p_provider AND s.provider_ref = q.ref
        WHERE q.utr IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM public.@STATES@ t WHERE t.settlement_id = s.id AND t.utr IS NOT NULL);
        INSERT INTO public.@LINES@ (settlement_id, batch_id, line_ref, kind, provider_payment_id, currency, gross_minor,
                                    fee_minor, tax_minor, net_minor, customer_facing_minor, customer_facing_currency,
                                    exchange_rate, occurred_at)
        SELECT s.id, v_batch, x.e ->> 'line_ref', x.e ->> 'kind', x.e ->> 'provider_payment_id', x.e ->> 'currency',
               (x.e ->> 'gross_minor')::bigint, (x.e ->> 'fee_minor')::bigint, (x.e ->> 'tax_minor')::bigint,
               (x.e ->> 'net_minor')::bigint, (x.e ->> 'customer_facing_minor')::bigint,
               x.e ->> 'customer_facing_currency', (x.e ->> 'exchange_rate')::numeric(18,8),
               (x.e ->> 'occurred_at')::timestamptz
        FROM jsonb_array_elements(p_rows) x (e)
        JOIN public.@SETTLEMENTS@ s ON s.provider = p_provider AND s.provider_ref = x.e ->> 'settlement_ref'
        ON CONFLICT (settlement_id, line_ref) DO NOTHING;  -- an identical overlap (conflicts were refused above)
        INSERT INTO public.@LINE_STATES@ (line_id, batch_id, settled, on_hold, provider_status, available_on, settled_at)
        SELECT l.id, v_batch, (x.e ->> 'settled')::boolean, (x.e ->> 'on_hold')::boolean, x.e ->> 'provider_status',
               (x.e ->> 'available_on')::timestamptz, (x.e ->> 'settled_at')::timestamptz
        FROM jsonb_array_elements(p_rows) x (e)
        JOIN public.@SETTLEMENTS@ s ON s.provider = p_provider AND s.provider_ref = x.e ->> 'settlement_ref'
        JOIN public.@LINES@ l ON l.settlement_id = s.id AND l.line_ref = x.e ->> 'line_ref'
        WHERE (x.e ->> 'settled' IS NOT NULL OR x.e ->> 'on_hold' IS NOT NULL OR x.e ->> 'provider_status' IS NOT NULL
               OR x.e ->> 'available_on' IS NOT NULL OR x.e ->> 'settled_at' IS NOT NULL)
          AND NOT EXISTS (SELECT 1 FROM (SELECT t.settled, t.on_hold, t.provider_status, t.available_on, t.settled_at
                                         FROM public.@LINE_STATES@ t WHERE t.line_id = l.id
                                         ORDER BY t.id DESC LIMIT 1) n
                          WHERE (n.settled, n.on_hold, n.provider_status, n.available_on, n.settled_at)
                                IS NOT DISTINCT FROM ((x.e ->> 'settled')::boolean, (x.e ->> 'on_hold')::boolean,
                                                      x.e ->> 'provider_status', (x.e ->> 'available_on')::timestamptz,
                                                      (x.e ->> 'settled_at')::timestamptz));
        SELECT array_agg(DISTINCT s.id) INTO v_ids FROM public.@SETTLEMENTS@ s
        WHERE s.provider = p_provider AND s.provider_ref IN (SELECT x.e ->> 'settlement_ref'
                                                             FROM jsonb_array_elements(p_rows) x (e));
        SELECT array_agg(l.id) INTO v_lines
        FROM jsonb_array_elements(p_rows) x (e)
        JOIN public.@SETTLEMENTS@ s ON s.provider = p_provider AND s.provider_ref = x.e ->> 'settlement_ref'
        JOIN public.@LINES@ l ON l.settlement_id = s.id AND l.line_ref = x.e ->> 'line_ref';
        PERFORM public.ledger_settlement_rematch(v_batch, v_ids);
        FOR v_ref IN SELECT DISTINCT x.e ->> 'settlement_ref' FROM jsonb_array_elements(p_rows) x (e) LOOP
            v_recon := v_recon + public.ledger_settlement_reconcile(p_provider, v_ref);
        END LOOP;
        SELECT count(*) INTO v_new FROM public.@LINES@ WHERE batch_id = v_batch;
        RETURN jsonb_build_object(
            'result', 'imported', 'batch_id', v_batch, 'lines_new', v_new, 'lines_existing', v_n - v_new,
            'reconciliations_written', v_recon,
            'classes', COALESCE((SELECT jsonb_object_agg(q.class, q.n)
                                 FROM (SELECT m.class, count(*) AS n
                                       FROM (SELECT DISTINCT ON (m2.line_id) m2.* FROM public.@MATCHES@ m2
                                             WHERE m2.line_id = ANY(v_lines) ORDER BY m2.line_id, m2.id DESC) m
                                       GROUP BY m.class) q), '{}'::jsonb));
    END $$
""")

PREVIEW_SQL = _sql("""
    CREATE FUNCTION public.ledger_settlement_preview(p_actor uuid, p_provider text, p_sha256 text, p_rows jsonb)
    RETURNS jsonb LANGUAGE plpgsql STABLE @DEFINER@ AS $$
    DECLARE v_check text; v_diff record;
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.users u WHERE u.id = p_actor AND u.is_active AND u.role = 'admin') THEN
            RETURN jsonb_build_object('result', 'not_authorized');
        ELSIF p_sha256 IS NULL OR p_sha256 !~ '^[0-9a-f]{64}$' THEN
            RETURN jsonb_build_object('result', 'bad_request');
        END IF;
        v_check := public.ledger_settlement_validate(p_provider, p_rows);
        IF v_check <> 'ok' THEN
            RETURN jsonb_strip_nulls(jsonb_build_object('result', split_part(v_check, ':', 1),
                                                        'detail', nullif(split_part(v_check, ':', 2), '')));
        END IF;
        IF EXISTS (SELECT 1 FROM public.@BATCHES@ f WHERE f.sha256 = p_sha256) THEN
            RETURN jsonb_build_object('result', 'already_imported');
        END IF;
        SELECT * INTO v_diff FROM public.ledger_settlement_diff(p_provider, p_rows);
        RETURN jsonb_build_object(
            'result', 'preview', 'writes', false, 'lines_new', v_diff.o_new, 'lines_existing', v_diff.o_existing,
            'conflicts', v_diff.o_conflicts,
            'classes', COALESCE((SELECT jsonb_object_agg(q.c, q.n)
                                 FROM (SELECT c.o_class AS c, count(*) AS n
                                       FROM jsonb_array_elements(p_rows) x (e)
                                       CROSS JOIN LATERAL public.ledger_settlement_classify(
                                           p_provider, x.e ->> 'kind', x.e ->> 'provider_payment_id', x.e ->> 'currency',
                                           (x.e ->> 'gross_minor')::bigint,
                                           public.ledger_settlement_ready(p_provider, (x.e ->> 'settled')::boolean,
                                                                          (x.e ->> 'on_hold')::boolean,
                                                                          x.e ->> 'provider_status')) c
                                       GROUP BY c.o_class) q), '{}'::jsonb));
    END $$
""")

BATCHES_LIST_SQL = _sql("""
    CREATE FUNCTION public.ledger_settlement_batches_list()
    RETURNS TABLE (o_id bigint, o_source text, o_provider text, o_label text, o_sha256 text, o_size_bytes bigint,
                   o_format text, o_unit text, o_mapping text, o_rows integer, o_period_from date, o_period_to date,
                   o_imported_at timestamptz)
    LANGUAGE sql STABLE @DEFINER@ AS $$
        SELECT f.id, f.source, f.provider, f.label, f.sha256, f.size_bytes, f.format_version, f.amount_unit, f.mapping,
               f.row_count, f.period_from, f.period_to, f.imported_at
        FROM public.@BATCHES@ f ORDER BY f.id DESC LIMIT 1000
    $$
""")

RECEIPT_SQL = _sql("""
    CREATE FUNCTION public.ledger_settlement_receipt_record(
        p_provider text, p_stage text, p_settlement_ref text, p_reference text, p_currency text, p_amount bigint,
        p_received_on date, p_last4 text, p_note text, p_supersedes bigint)
    RETURNS jsonb LANGUAGE plpgsql @DEFINER@ AS $$
    DECLARE v_note text := nullif(btrim(p_note), ''); v_prev record; v_grant uuid; v_actor uuid; v_id bigint;
            v_recon integer;
    BEGIN
        IF p_provider IS NULL OR p_stage IS NULL
           OR NOT ((p_provider = 'razorpay' AND p_stage = 'bank_credit')
                   OR (p_provider = 'stripe' AND p_stage IN ('partner_received', 'hyperchat_control')))
           OR p_currency IS NULL OR p_currency !~ '^[A-Z]{3}$'
           OR p_amount IS NULL OR p_amount NOT BETWEEN 0 AND 9999999999999
           OR p_received_on IS NULL OR p_received_on > current_date + 1 OR p_received_on < DATE '2020-01-01'
           OR (p_settlement_ref IS NOT NULL AND p_settlement_ref !~ '^[A-Za-z0-9_]{1,80}$')
           OR (p_reference IS NOT NULL AND p_reference !~ '^[A-Za-z0-9_/.-]{1,64}$')
           OR (p_last4 IS NOT NULL AND p_last4 !~ '^[0-9]{4}$')
           OR (v_note IS NOT NULL AND char_length(v_note) > 500)
           OR (p_amount = 0 AND p_supersedes IS NULL) THEN
            RETURN jsonb_build_object('result', 'bad_request');
        END IF;
        PERFORM @LOCK@;
        IF p_supersedes IS NOT NULL THEN
            SELECT * INTO v_prev FROM public.@RECEIPTS@ WHERE id = p_supersedes;
            IF NOT FOUND THEN
                RETURN jsonb_build_object('result', 'not_found');
            ELSIF v_prev.provider <> p_provider OR v_prev.stage <> p_stage THEN
                RETURN jsonb_build_object('result', 'bad_request');
            ELSIF EXISTS (SELECT 1 FROM public.@RECEIPTS@ WHERE supersedes_id = p_supersedes) THEN
                RETURN jsonb_build_object('result', 'already_superseded');
            END IF;
        END IF;
        IF p_reference IS NOT NULL AND p_amount > 0 AND EXISTS (
               SELECT 1 FROM public.@RECEIPTS@ c WHERE c.provider = p_provider AND c.stage = p_stage
               AND c.reference = p_reference AND c.amount_minor > 0 AND c.id IS DISTINCT FROM p_supersedes
               AND NOT EXISTS (SELECT 1 FROM public.@RECEIPTS@ x WHERE x.supersedes_id = c.id)) THEN
            RETURN jsonb_build_object('result', 'duplicate_reference');  -- one bank reference, one receipt
        END IF;
        v_grant := public.stepup_authorize('@RECEIPT_ACTION@', 'settlement-receipt:' || p_provider || ':' || p_stage,
                                           jsonb_build_object('provider', p_provider, 'stage', p_stage,
                                                              'settlement_ref', COALESCE(p_settlement_ref, ''),
                                                              'reference', COALESCE(p_reference, ''),
                                                              'currency', p_currency, 'amount_minor', p_amount::text,
                                                              'received_on', p_received_on::text,
                                                              'last4', COALESCE(p_last4, ''),
                                                              'note', COALESCE(v_note, ''),
                                                              'supersedes', COALESCE(p_supersedes::text, '')),
                                           '@RECEIPTS@.record');
        IF v_grant IS NULL THEN
            RETURN jsonb_build_object('result', 'step_up_required');
        END IF;
        SELECT g.user_id INTO v_actor FROM public.stepup_grants g WHERE g.id = v_grant;
        IF NOT EXISTS (SELECT 1 FROM public.users u WHERE u.id = v_actor AND u.is_active AND u.role = 'admin') THEN
            RETURN jsonb_build_object('result', 'not_authorized');
        END IF;
        INSERT INTO public.@RECEIPTS@ (provider, stage, settlement_ref, reference, currency, amount_minor, received_on,
                                       bank_last4, source, note, supersedes_id, entered_by, grant_id)
        VALUES (p_provider, p_stage, p_settlement_ref, p_reference, p_currency, p_amount, p_received_on, p_last4,
                'owner_entry', v_note, p_supersedes, v_actor, v_grant)
        RETURNING id INTO v_id;
        v_recon := public.ledger_settlement_reconcile(p_provider, p_settlement_ref);
        RETURN jsonb_build_object('result', 'recorded', 'receipt_id', v_id, 'reconciliations_written', v_recon);
    END $$
""")

RECEIPTS_LIST_SQL = _sql("""
    CREATE FUNCTION public.ledger_settlement_receipts_list()
    RETURNS TABLE (o_id bigint, o_provider text, o_stage text, o_settlement_ref text, o_reference text, o_currency text,
                   o_amount_minor bigint, o_received_on date, o_last4 text, o_source text, o_note text,
                   o_supersedes_id bigint, o_current boolean, o_entered_at timestamptz)
    LANGUAGE sql STABLE @DEFINER@ AS $$
        SELECT c.id, c.provider, c.stage, c.settlement_ref, c.reference, c.currency::text, c.amount_minor, c.received_on,
               c.bank_last4, c.source, c.note, c.supersedes_id,
               (c.amount_minor > 0 AND NOT EXISTS (SELECT 1 FROM public.@RECEIPTS@ x WHERE x.supersedes_id = c.id)),
               c.entered_at
        FROM public.@RECEIPTS@ c ORDER BY c.id DESC LIMIT 1000
    $$
""")

RECONCILIATIONS_LIST_SQL = _sql("""
    CREATE FUNCTION public.ledger_settlement_reconciliations_list(p_provider text, p_open_only boolean)
    RETURNS TABLE (o_provider text, o_stage text, o_settlement_ref text, o_receipt_id bigint, o_basis text,
                   o_currency text, o_provider_net_minor bigint, o_receipt_total_minor bigint, o_diff_minor bigint,
                   o_class text, o_receipts integer, o_computed_at timestamptz)
    LANGUAGE sql STABLE @DEFINER@ AS $$
        SELECT q.provider, q.stage, q.settlement_ref, q.receipt_id, q.basis, q.currency::text, q.provider_net_minor,
               q.receipt_total_minor, q.diff_minor, q.class, q.receipts_count, q.computed_at
        FROM (SELECT DISTINCT ON (r.provider, r.stage, COALESCE(r.settlement_ref, ''), COALESCE(r.receipt_id, 0)) r.*
              FROM public.@RECONCILIATIONS@ r WHERE p_provider IS NULL OR r.provider = p_provider
              ORDER BY r.provider, r.stage, COALESCE(r.settlement_ref, ''), COALESCE(r.receipt_id, 0), r.id DESC) q
        WHERE NOT COALESCE(p_open_only, false) OR q.class NOT IN ('matched', 'accounted', 'withdrawn')
        ORDER BY q.computed_at DESC, q.settlement_ref LIMIT 1000
    $$
""")

STATUS_SQL = _sql("""
    CREATE FUNCTION public.ledger_settlement_status(p_streamer uuid, p_as_of timestamptz)
    RETURNS TABLE (o_metric text, o_count bigint)
    LANGUAGE sql STABLE @OWNER_FN@ AS $$
        WITH cur AS (SELECT DISTINCT ON (m.line_id) m.* FROM public.@MATCHES@ m
                     WHERE m.matched_at <= p_as_of ORDER BY m.line_id, m.id DESC),
        mine AS (SELECT cur.class, cur.donation_id FROM cur
                 JOIN public.@LINES@ l ON l.id = cur.line_id AND l.kind = 'payment'
                 JOIN public.ledger_entries g ON g.id = cur.ledger_entry_id
                 WHERE g.streamer_id = p_streamer AND g.posted_at <= p_as_of)
        SELECT m.class, count(*) FROM mine m GROUP BY m.class
        UNION ALL
        SELECT 'donations_without_settlement_line', count(*) FROM public.ledger_entries g
        WHERE g.streamer_id = p_streamer AND g.entry_kind = 'gross_recognized' AND g.posted_at <= p_as_of
          AND NOT EXISTS (SELECT 1 FROM mine m WHERE m.donation_id = g.donation_id)
        UNION ALL
        SELECT 'fx_unsettled_without_evidence', count(*) FROM public.ledger_fx_unsettled(p_streamer, p_as_of) u
        WHERE NOT EXISTS (SELECT 1 FROM mine m WHERE m.donation_id = u.o_donation_id
                          AND m.class IN ('exact', 'fx_difference'))
    $$
""")

SELF_CHECK_SQL = _sql("""
    DO $$
    DECLARE g text; p text; f text; t text; bad text[] := '{}';
    BEGIN
        FOREACH g IN ARRAY ARRAY[@ROLES@] LOOP
            FOREACH t IN ARRAY ARRAY[@TABLE_NAMES@] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                    IF has_table_privilege(g, 'public.' || t, p) <> (g = 'hyperchat_readonly' AND p = 'SELECT') THEN
                        bad := bad || format('%s %s on %s', g, p, t);
                    END IF;
                END LOOP;
            END LOOP;
            FOREACH f IN ARRAY ARRAY[@FUNCTIONS@] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = 'hyperchat_app' AND f IN (@APP_FUNCTIONS@)) THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '9006 stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
""", late=("ROLES", "TABLE_NAMES", "FUNCTIONS", "APP_FUNCTIONS"))


def _self_check() -> str:
    roles = [r for r in EVERYONE.split(", ") if r != "PUBLIC"] + ["public"]
    if "hyperchat_ledger" not in roles:
        roles.append("hyperchat_ledger")
    return (SELF_CHECK_SQL.replace("@ROLES@", _Q(roles)).replace("@TABLE_NAMES@", _Q(TABLES))
            .replace("@FUNCTIONS@", _Q(FUNCTIONS)).replace("@APP_FUNCTIONS@", _Q(APP_FUNCTIONS)))


def _action_check(actions) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    op.execute(f"ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({_Q(actions)}))")


def upgrade() -> None:
    _action_check(ACTIONS)
    op.execute(TABLES_SQL)
    for t in APPEND_ONLY:
        op.execute(f"CREATE TRIGGER {t}_append_only BEFORE UPDATE OR DELETE ON public.{t} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {t}_append_only_truncate BEFORE TRUNCATE ON public.{t} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    for sql in (ROW_OK_SQL, VALIDATE_SQL, DIFF_SQL, READY_SQL, CLASSIFY_SQL, REMATCH_SQL, RECONCILE_SQL, IMPORT_SQL,
                PREVIEW_SQL, BATCHES_LIST_SQL, RECEIPT_SQL, RECEIPTS_LIST_SQL, RECONCILIATIONS_LIST_SQL, STATUS_SQL):
        op.execute(sql)
    for t in TABLES:  # 0007's default privileges gave the runtime roles DML: revoke, then grant exactly
        op.execute(f"REVOKE ALL ON public.{t} FROM {EVERYONE}")
        op.execute(f"GRANT SELECT ON public.{t} TO hyperchat_readonly")
        if t != POLICY:
            op.execute(f"REVOKE ALL ON SEQUENCE public.{t}_id_seq FROM {EVERYONE}")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(FUNCTIONS)} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(APP_FUNCTIONS)} TO hyperchat_app")
    op.execute(_self_check())


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.{BATCHES}) OR EXISTS (SELECT 1 FROM public.{RECEIPTS}) THEN
                RAISE EXCEPTION 'downgrade of 9006 refused: settlement records exist (rollback of a deployed ledger is a restore)';
            END IF;
            IF EXISTS (SELECT 1 FROM public.stepup_challenges WHERE action IN ('{ACTION}', '{RECEIPT_ACTION}')) THEN
                RAISE EXCEPTION 'downgrade of 9006 stopped: step-up challenges for settlement records exist';
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {', '.join(FUNCTIONS)}")
    for t in reversed(TABLES):
        op.execute(f"DROP TABLE public.{t}")
    _action_check(OLD_ACTIONS)
