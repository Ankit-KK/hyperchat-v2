"""Stripe refund and dispute accounting, stage A (reversals plan 03; owner 2026-12-02 and go 2026-12-04).

Revision ID: 0071   (granted by the coordinator 2026-12-04)
Revises: 0070   (the Partner termination; merges first)

Stage A records every signed Stripe refund and dispute as PAY-15 evidence and lets PAY-15 reverse REFUNDS. Stripe
disputes are recorded and tracked, but a lost Stripe dispute is always HELD, never applied, whatever
payment_accounting_state.dispute_mode says (owner narrowing 2026-12-04, fail-closed until OD-1 / OD-L5 / OD-11 decide
the Stripe dispute rule). Stripe stays disabled: nothing here provisions a secret or changes checkout.

* stripe_integrity_parse(p_raw bytea) -> jsonb: IMMUTABLE, owner, EXECUTE for nobody. The field-for-field SQL port
  of app.payments.stripe_integrity.parse (a golden corpus checks both on the same bodies). Strict UTF-8 JSON that is
  also valid jsonb; integers only as JSON integer tokens (0058's rule). NULL unless the event is one of the eight
  refund / dispute types, data.object is that kind's object, and its id and payment_intent are well formed.
* payment_integrity_events gains provider ('razorpay' default, so every existing row and razorpay_webhook_receive's
  INSERT are unchanged), provider_status (Stripe's raw status), provider_charge_id and, for disputes, the counts of
  negative / positive balance-transaction entries. The single-provider CHECKs become provider-conditional: Razorpay's
  values exactly as before; Stripe's are permissive (prefix plus a generous charset: sandbox gate S-1, OD-10).
  A Stripe dispute's amount_deducted_paise is its amount when its own balance transactions show more withdrawals than
  reinstatements, 0 when they show none or as many, NULL when unreadable (per event; never a money input while
  Stripe disputes are held).
* payment_integrity_pending (new, append-only for every role, 0029's guard): signed Stripe evidence whose
  PaymentIntent is on no donation yet (an out-of-order delivery ahead of checkout.session.completed). The completion
  adopts it into payment_integrity_events in the same transaction, so evidence never depends on Stripe's retries.
  Runtime roles: nothing (readonly SELECT).
* payment_integrity_current (CREATE OR REPLACE; provider and provider_charge_id appended). Razorpay rows are ranked
  exactly as 0029 ranks them. Stripe rows use Stripe's lattice: refunds pending < succeeded < failed / canceled (a
  refund that fails after succeeding stops counting); disputes inquiry < chargeback < appeal < terminal. A Stripe row
  is `conflicting` (H-CONFLICT, held) when its status is unknown or when the top-ranked rows of its reference disagree
  on status, amount, currency or deduction.
* stripe_webhook_receive (CREATE OR REPLACE, 0058's body rendered from its revision file plus):
  - the refund / dispute branch: parse; bind the signer's environment; L-1; a per-PaymentIntent advisory key; the
    Stripe donation completed by that PaymentIntent (locked) -> evidence ('payment', integrity_recorded / _mismatch);
    none, and a captured_without_donation alert names it -> evidence ('none', integrity_unknown_payment); none ->
    pending evidence (integrity_pending). The result carries integrity = true, so the API's existing in-transaction
    settle (PaymentRepository._receive) evaluates it;
  - the completion takes the same per-PaymentIntent key and adopts that PaymentIntent's pending evidence.
* donation_accounting_core (CREATE OR REPLACE, 0034's body): a Stripe donation (completing payment a PaymentIntent)
  is refunds-only: a current lost dispute is held as H-DISPUTE-MODE in either dispute mode. Its totals events go
  through realtime_emit (T04 F-3), as payment_accounting_revert's do (0035's body). Search path keeps pg_temp (0043).
* payment_webhook_events_outcome_check gains integrity_pending.

Every Stripe fact and its UNCONFIRMED status: reversals plan 02 (docs.stripe.com, read 2026-12-01).
"""

import importlib.util
import pathlib
import types

from alembic import op

revision = "0071"
down_revision = "0070"
branch_labels = None
depends_on = None

EVERYONE = ("hyperchat_app, hyperchat_worker, hyperchat_auth, hyperchat_lifecycle, hyperchat_stepup, "
            "hyperchat_readonly, hyperchat_payrecovery, hyperchat_paymonitor, hyperchat_alertdelivery, "
            "hyperchat_rates, hyperchat_ledger, PUBLIC")  # every runtime role (0067 added ledger)
PARSE = "public.stripe_integrity_parse(bytea)"
EPOCH_MAX = 4102444800  # app.payments.stripe_integrity._EPOCH_MAX (2100-01-01)

# app.payments.stripe_integrity's tables (a unit test compares them)
REFUND_EVENTS = ("refund.created", "refund.updated", "refund.failed")
DISPUTE_EVENTS = ("charge.dispute.created", "charge.dispute.updated", "charge.dispute.closed",
                  "charge.dispute.funds_withdrawn", "charge.dispute.funds_reinstated")
REFUND_STATUS = {"pending": "pending", "requires_action": "pending", "succeeded": "processed",
                 "failed": "failed", "canceled": "failed"}
DISPUTE_STATUS = {
    "warning_needs_response": ("retrieval", "action_required"),
    "warning_under_review": ("retrieval", "under_review"),
    "warning_closed": ("retrieval", "closed"),
    "prevented": ("retrieval", "closed"),
    "needs_response": ("chargeback", "action_required"),
    "under_review": ("chargeback", "under_review"),
    "won": ("chargeback", "won"),
    "lost": ("chargeback", "lost"),
    "appeal_needs_response": ("pre_arbitration", "action_required"),
    "appeal_under_review": ("pre_arbitration", "under_review"),
}
REF_PATTERN = {"refund": "^(re|pyr)_[A-Za-z0-9_]{1,250}$", "dispute": "^(du|dp)_[A-Za-z0-9_]{1,250}$"}
PI_PATTERN = "^pi_[A-Za-z0-9_]{1,250}$"
CHARGE_PATTERN = "^(ch|py)_[A-Za-z0-9_]{1,250}$"


def _lit(values) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


def _str(e: str) -> str:
    """The JSON string at `e`, or NULL (0058)."""
    return f"(CASE WHEN pg_catalog.json_typeof({e}) = 'string' THEN ({e}) #>> '{{}}' END)"


def _int(e: str) -> str:
    """The JSON integer token at `e` as numeric, or NULL (5.0, 1e2 and strings are not integers), as 0053 / 0058."""
    t = f"pg_catalog.btrim(({e})::text)"
    return (f"(CASE WHEN pg_catalog.json_typeof({e}) = 'number' AND {t} ~ '^-?(0|[1-9][0-9]{{0,17}})$' "
            f"THEN {t}::numeric END)")


def _match(e: str, pattern: str) -> str:
    """The JSON string at `e` when it matches `pattern` in full, else NULL. PostgreSQL's ARE `$` matches only at the
    end of the string (no trailing-newline exception), so it is the strict anchor here."""
    return f"(CASE WHEN {_str(e)} ~ '{pattern}' THEN {_str(e)} END)"


def _cases(mapping: dict, pick=lambda v: v) -> str:
    return " ".join(f"WHEN '{k}' THEN '{pick(v)}'" for k, v in mapping.items())


O = "v_obj"
PARSE_SQL = f"""
    CREATE FUNCTION {PARSE.replace('(bytea)', '(p_raw bytea)')} RETURNS jsonb
    LANGUAGE plpgsql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        b json; {O} json; v_type text; v_kind text; v_ref text; v_pi text; v_raw text; v_status text; v_phase text;
        v_known boolean; v_amount numeric; v_currency text; v_bt json; e json; v_amt numeric; v_neg integer;
        v_pos integer; v_due numeric; v_at numeric;
    BEGIN
        IF p_raw IS NULL THEN
            RETURN NULL;
        END IF;
        BEGIN  -- strict UTF-8 JSON, valid as jsonb too (no NUL, no unpaired surrogate, numbers in range)
            b := pg_catalog.convert_from(p_raw, 'UTF8')::json;
            PERFORM b::jsonb;
        EXCEPTION WHEN data_exception OR program_limit_exceeded THEN
            RETURN NULL;
        END;
        IF pg_catalog.json_typeof(b) IS DISTINCT FROM 'object' THEN
            RETURN NULL;
        END IF;
        v_type := {_str("b -> 'type'")};
        v_kind := CASE WHEN v_type IN {_lit(REFUND_EVENTS)} THEN 'refund'
                       WHEN v_type IN {_lit(DISPUTE_EVENTS)} THEN 'dispute' END;
        IF v_kind IS NULL THEN
            RETURN NULL;
        END IF;
        {O} := b -> 'data' -> 'object';
        IF pg_catalog.json_typeof({O}) IS DISTINCT FROM 'object' OR {_str(f"{O} -> 'object'")} IS DISTINCT FROM v_kind THEN
            RETURN NULL;
        END IF;
        v_ref := CASE v_kind WHEN 'refund' THEN {_match(f"{O} -> 'id'", REF_PATTERN['refund'])}
                             ELSE {_match(f"{O} -> 'id'", REF_PATTERN['dispute'])} END;
        v_pi := {_match(f"{O} -> 'payment_intent'", PI_PATTERN)};
        IF v_ref IS NULL OR v_pi IS NULL THEN
            RETURN NULL;
        END IF;
        v_raw := {_match(f"{O} -> 'status'", '^[a-z_]{1,40}$')};
        IF v_kind = 'refund' THEN
            v_known := v_raw IN {_lit(REFUND_STATUS)};
            v_status := CASE v_raw {_cases(REFUND_STATUS)} ELSE 'pending' END;
        ELSE
            v_known := v_raw IN {_lit(DISPUTE_STATUS)};
            v_phase := CASE v_raw {_cases(DISPUTE_STATUS, lambda v: v[0])} ELSE 'chargeback' END;
            v_status := CASE v_raw {_cases(DISPUTE_STATUS, lambda v: v[1])} ELSE 'open' END;
            -- the SIGN of each balance-transaction amount only (settlement currency, never a money input)
            v_bt := {O} -> 'balance_transactions';
            IF pg_catalog.json_typeof(v_bt) = 'array' THEN
                v_neg := 0;
                v_pos := 0;
                FOR e IN SELECT x FROM pg_catalog.json_array_elements(v_bt) AS x LOOP
                    v_amt := CASE WHEN pg_catalog.json_typeof(e) = 'object' THEN {_int("e -> 'amount'")} END;
                    IF v_amt IS NULL OR v_amt = 0 THEN
                        v_neg := NULL;
                        v_pos := NULL;
                        EXIT;
                    ELSIF v_amt < 0 THEN
                        v_neg := v_neg + 1;
                    ELSE
                        v_pos := v_pos + 1;
                    END IF;
                END LOOP;
            END IF;
            v_due := {_int(f"{O} -> 'evidence_details' -> 'due_by'")};
            IF pg_catalog.json_typeof({O} -> 'evidence_details') IS DISTINCT FROM 'object'
               OR NOT coalesce(v_due > 0 AND v_due < {EPOCH_MAX}, false) THEN
                v_due := NULL;
            END IF;
        END IF;
        v_amount := {_int(f"{O} -> 'amount'")};
        IF v_amount < 0 THEN
            v_amount := NULL;
        END IF;
        v_currency := pg_catalog.upper({_match(f"{O} -> 'currency'", '^[a-z]{3}$')});
        v_at := {_int("b -> 'created'")};
        IF NOT coalesce(v_at > 0 AND v_at < {EPOCH_MAX}, false) THEN
            v_at := NULL;
        END IF;
        RETURN pg_catalog.jsonb_build_object(
            'kind', v_kind, 'event_type', v_type, 'provider_ref', v_ref, 'payment_id', v_pi,
            'charge_id', {_match(f"{O} -> 'charge'", CHARGE_PATTERN)},
            'provider_status', v_raw, 'status', v_status, 'phase', v_phase,
            'amount', v_amount, 'currency', v_currency, 'bt_withdrawals', v_neg, 'bt_reinstatements', v_pos,
            'reason_code', {_match(f"{O} -> 'reason'", '^[A-Za-z0-9_.:-]{1,100}$')},
            'respond_by', v_due, 'provider_event_at', v_at,
            'complete', coalesce(v_known, false) AND v_amount IS NOT NULL AND v_currency IS NOT NULL
                        AND (v_kind = 'refund' OR v_neg IS NOT NULL));
    END $$
"""


# ── the earlier bodies this revision changes and its downgrade restores (rendered from their own revision files) ──

def _sibling(name: str) -> types.ModuleType:
    (path,) = pathlib.Path(__file__).parent.glob(f"{name}_*.py")
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name}_for_stripe_rev_a", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _statements(module) -> list[str]:
    statements: list[str] = []
    module.op = types.SimpleNamespace(execute=statements.append)
    module.upgrade()
    return statements


def _once(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, old[:80]
    return text.replace(old, new, 1)


_M29, _M34, _M35, _M57, _M58 = (_sibling(n) for n in ("0029", "0034", "0035", "0057", "0058"))
_S29, _S34 = _statements(_M29), _statements(_M34)
(VIEW_0029,) = [s for s in _S29 if "CREATE VIEW public.payment_integrity_current" in s]
VIEW_0029 = _once(VIEW_0029, "CREATE VIEW public.payment_integrity_current",
                  "CREATE OR REPLACE VIEW public.payment_integrity_current")
(CORE_0034,) = [s for s in _S34 if "CREATE FUNCTION public.donation_accounting_core(" in s]
CORE_0034 = _once(CORE_0034, "CREATE FUNCTION public.donation_accounting_core(",
                  "CREATE OR REPLACE FUNCTION public.donation_accounting_core(")
_m35, _s35 = _M35._render_0034()
REVERT_0035 = _M35._hardened(_m35, _s35, "payment_accounting_revert")
RECEIVE_0058 = _once(_M58.RECEIVE_SQL, "CREATE FUNCTION public.stripe_webhook_receive(",
                     "CREATE OR REPLACE FUNCTION public.stripe_webhook_receive(")
OUTCOMES_BEFORE = _M57.OUTCOMES_0029 + _M57.NEW_OUTCOMES
OUTCOMES = OUTCOMES_BEFORE + ("integrity_pending",)

# 0043: the PAY-15 definers' search path ends in pg_temp; a CREATE OR REPLACE re-states it (never drops pg_temp)
_SP_0034 = "SET search_path = pg_catalog, public AS $$"
_SP_0043 = "SET search_path = pg_catalog, public, pg_temp AS $$"
CORE_BEFORE = _once(CORE_0034, _SP_0034, _SP_0043)
REVERT_BEFORE = _once(REVERT_0035, _SP_0034, _SP_0043)

# ── T04 F-3: the owner operations' totals events through realtime_emit (0054's writer), not a direct INSERT ──
_EMIT_WRITER = """
                PERFORM public.realtime_emit(d.streamer_id, 'goal-progress', NULL, '{}'::jsonb);
                PERFORM public.realtime_emit(d.streamer_id, 'leaderboard-updated', NULL, '{}'::jsonb);"""

# ── the core: a Stripe donation is refunds-only (a current lost dispute is held in either dispute mode) ──
CORE_NEW = _once(CORE_BEFORE, "            v_outcome text;\n        BEGIN",
                 "            v_outcome text;\n            v_stripe boolean;\n        BEGIN")
CORE_NEW = _once(CORE_NEW, "            v_captured := (d.amount * 100)::bigint;",
                 "            v_captured := (d.amount * 100)::bigint;\n"
                 "            -- the completing payment is a Stripe PaymentIntent (only stripe_webhook_receive sets one):\n"
                 "            -- refunds-only until the owner decides the Stripe dispute rule (OD-1 / OD-L5 / OD-11)\n"
                 "            v_stripe := coalesce(d.provider_payment_id ~ '^pi_', false);")
CORE_NEW = _once(CORE_NEW, "IF p_hold = 'H-DISPUTE-MODE' AND (v_mode <> 'hold' OR NOT v_lost_dispute) THEN",
                 "IF p_hold = 'H-DISPUTE-MODE' AND (NOT (v_mode = 'hold' OR v_stripe) OR NOT v_lost_dispute) THEN")
CORE_NEW = _once(CORE_NEW, "IF v_mode = 'hold' AND v_lost_dispute THEN",
                 "IF (v_mode = 'hold' OR v_stripe) AND v_lost_dispute THEN")
CORE_NEW = _once(CORE_NEW, _M34.EMIT_TOTALS_CHANGED, _EMIT_WRITER)
REVERT_NEW = _once(REVERT_BEFORE, _M34.EMIT_TOTALS_CHANGED, _EMIT_WRITER)

# ── evidence: provider-conditional CHECKs (Razorpay's exactly as 0029; Stripe's permissive: gate S-1) ──
RAZORPAY_EVENTS = _M29.EVENT_TYPES
STRIPE_EVENTS = REFUND_EVENTS + DISPUTE_EVENTS
STRIPE_REF = "^(re|pyr|du|dp)_[A-Za-z0-9_]{1,250}$"
CHECKS = {  # name -> (0029's expression, this revision's)
    "payment_integrity_events_account_check": (
        "account = 'primary'",
        "(provider = 'razorpay' AND account = 'primary') OR (provider = 'stripe' AND account = 'stripe')"),
    "payment_integrity_events_event_type_check": (
        f"event_type IN {_lit(RAZORPAY_EVENTS)}",
        f"(provider = 'razorpay' AND event_type IN {_lit(RAZORPAY_EVENTS)}) "
        f"OR (provider = 'stripe' AND event_type IN {_lit(STRIPE_EVENTS)})"),
    "payment_integrity_events_provider_ref_check": (
        "provider_ref ~ '^(disp|rfnd)_[A-Za-z0-9]{1,40}$'",
        "(provider = 'razorpay' AND provider_ref ~ '^(disp|rfnd)_[A-Za-z0-9]{1,40}$') "
        f"OR (provider = 'stripe' AND provider_ref ~ '{STRIPE_REF}')"),
    "payment_integrity_events_provider_payment_id_check": (
        "provider_payment_id ~ '^pay_[A-Za-z0-9]{1,40}$'",
        "(provider = 'razorpay' AND provider_payment_id ~ '^pay_[A-Za-z0-9]{1,40}$') "
        f"OR (provider = 'stripe' AND provider_payment_id ~ '{PI_PATTERN}')"),
    "payment_integrity_events_provider_order_id_check": (
        "provider_order_id ~ '^order_[A-Za-z0-9]{1,40}$'",
        "(provider = 'razorpay' AND provider_order_id ~ '^order_[A-Za-z0-9]{1,40}$') "
        "OR (provider = 'stripe' AND provider_order_id IS NULL)"),
    "payment_integrity_kind_ref": (
        "(kind = 'dispute') = (provider_ref ~ '^disp_') AND (kind = 'dispute') = (event_type ~ '^payment\\.dispute\\.')",
        "(provider = 'razorpay' AND (kind = 'dispute') = (provider_ref ~ '^disp_') "
        "AND (kind = 'dispute') = (event_type ~ '^payment\\.dispute\\.')) "
        "OR (provider = 'stripe' AND (kind = 'dispute') = (provider_ref ~ '^(du|dp)_') "
        "AND (kind = 'dispute') = (event_type ~ '^charge\\.dispute\\.'))"),
}
STRIPE_ONLY = """
    ALTER TABLE public.payment_integrity_events
        ADD COLUMN provider text NOT NULL DEFAULT 'razorpay',
        ADD COLUMN provider_status text,
        ADD COLUMN provider_charge_id text,
        ADD COLUMN bt_withdrawals smallint,
        ADD COLUMN bt_reinstatements smallint,
        ADD CONSTRAINT payment_integrity_events_provider_check CHECK (provider IN ('razorpay', 'stripe')),
        ADD CONSTRAINT payment_integrity_stripe_fields CHECK (
            provider = 'stripe'
            OR (provider = 'razorpay' AND provider_status IS NULL AND provider_charge_id IS NULL
                AND bt_withdrawals IS NULL AND bt_reinstatements IS NULL)),
        ADD CONSTRAINT payment_integrity_provider_status CHECK (provider_status ~ '^[a-z_]{1,40}$'),
        ADD CONSTRAINT payment_integrity_charge CHECK (provider_charge_id ~ '%(charge)s'),
        ADD CONSTRAINT payment_integrity_bt CHECK (
            (bt_withdrawals IS NULL) = (bt_reinstatements IS NULL) AND bt_withdrawals >= 0 AND bt_reinstatements >= 0
            AND (kind = 'dispute' OR bt_withdrawals IS NULL))
""" % {"charge": CHARGE_PATTERN}
_STRIPE_CONSTRAINTS = ("payment_integrity_events_provider_check", "payment_integrity_stripe_fields",
                       "payment_integrity_provider_status", "payment_integrity_charge", "payment_integrity_bt")

PENDING = f"""
    CREATE TABLE public.payment_integrity_pending (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        webhook_event_id uuid NOT NULL UNIQUE REFERENCES public.payment_webhook_events(id) ON DELETE RESTRICT,
        kind text NOT NULL CHECK (kind IN ('dispute', 'refund')),
        event_type text NOT NULL CHECK (event_type IN {_lit(STRIPE_EVENTS)}),
        provider_ref text NOT NULL CHECK (provider_ref ~ '{STRIPE_REF}'),
        provider_payment_id text NOT NULL CHECK (provider_payment_id ~ '{PI_PATTERN}'),
        provider_charge_id text CHECK (provider_charge_id ~ '{CHARGE_PATTERN}'),
        provider_status text CHECK (provider_status ~ '^[a-z_]{{1,40}}$'),  -- NULL: unreadable (held when adopted)
        phase text CHECK (phase IN ('fraud', 'retrieval', 'chargeback', 'pre_arbitration', 'arbitration')),
        status text NOT NULL CHECK (status IN ('open', 'under_review', 'action_required', 'won', 'lost', 'closed',
                                               'pending', 'processed', 'failed')),
        amount_paise bigint CHECK (amount_paise >= 0),
        currency text CHECK (currency ~ '^[A-Z]{{3}}$'),
        amount_deducted_paise bigint CHECK (amount_deducted_paise >= 0),
        bt_withdrawals smallint CHECK (bt_withdrawals >= 0),
        bt_reinstatements smallint CHECK (bt_reinstatements >= 0),
        reason_code text CHECK (char_length(reason_code) <= 100),
        respond_by timestamptz,
        provider_event_at timestamptz,
        complete boolean NOT NULL,
        received_at timestamptz NOT NULL,
        recorded_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT payment_integrity_pending_kind CHECK (
            (kind = 'dispute') = (provider_ref ~ '^(du|dp)_') AND (kind = 'dispute') = (event_type ~ '^charge\\.dispute\\.')
            AND (kind = 'dispute' OR (phase IS NULL AND bt_withdrawals IS NULL AND amount_deducted_paise IS NULL))
            AND (bt_withdrawals IS NULL) = (bt_reinstatements IS NULL))
    )
"""

# ── the current state: Razorpay rows as 0029 ranks them; Stripe rows by Stripe's lattice (plan 03 §2.2) ──
_KNOWN_REFUND = _lit(REFUND_STATUS)
_KNOWN_DISPUTE = _lit(DISPUTE_STATUS)
VIEW_NEW = _once(VIEW_0029, """                   CASE e.phase WHEN 'arbitration' THEN 3 WHEN 'pre_arbitration' THEN 2 WHEN 'chargeback' THEN 1
                                ELSE 0 END AS phase_rank,
                   CASE e.status WHEN 'open' THEN 0 WHEN 'pending' THEN 0
                                 WHEN 'under_review' THEN 1 WHEN 'action_required' THEN 1 WHEN 'failed' THEN 1
                                 ELSE 2 END AS status_rank""", f"""                   CASE WHEN e.provider = 'stripe' AND NOT coalesce(
                                 (e.kind = 'refund' AND e.provider_status IN {_KNOWN_REFUND})
                                 OR (e.kind = 'dispute' AND e.provider_status IN {_KNOWN_DISPUTE}), false) THEN 4
                        WHEN e.provider = 'stripe' AND e.kind = 'refund' THEN 0
                        WHEN e.provider = 'stripe' THEN
                            CASE WHEN e.status IN ('won', 'lost', 'closed') THEN 3 WHEN e.phase = 'pre_arbitration' THEN 2
                                 WHEN e.phase = 'chargeback' THEN 1 ELSE 0 END
                        ELSE CASE e.phase WHEN 'arbitration' THEN 3 WHEN 'pre_arbitration' THEN 2
                                          WHEN 'chargeback' THEN 1 ELSE 0 END END AS phase_rank,
                   CASE WHEN e.provider = 'stripe' AND e.kind = 'refund' THEN
                            CASE e.status WHEN 'pending' THEN 0 WHEN 'processed' THEN 1 ELSE 2 END
                        WHEN e.provider = 'stripe' THEN
                            CASE e.status WHEN 'action_required' THEN 0 WHEN 'under_review' THEN 1 ELSE 2 END
                        ELSE CASE e.status WHEN 'open' THEN 0 WHEN 'pending' THEN 0
                                           WHEN 'under_review' THEN 1 WHEN 'action_required' THEN 1 WHEN 'failed' THEN 1
                                           ELSE 2 END END AS status_rank""")
VIEW_NEW = _once(VIEW_NEW, "min(status) OVER same_rank <> max(status) OVER same_rank AS conflicting",
                 """(min(status) OVER same_rank <> max(status) OVER same_rank
                    OR (provider = 'stripe' AND (phase_rank = 4
                        OR min(coalesce(amount_paise, -1)) OVER same_rank <> max(coalesce(amount_paise, -1)) OVER same_rank
                        OR min(coalesce(currency, '')) OVER same_rank <> max(coalesce(currency, '')) OVER same_rank
                        OR min(coalesce(amount_deducted_paise, -1)) OVER same_rank
                           <> max(coalesce(amount_deducted_paise, -1)) OVER same_rank))) AS conflicting""")

# ── stripe_webhook_receive: the refund / dispute branch, pending evidence and its adoption ──
_EVIDENCE_COLUMNS = ("webhook_event_id, donation_id, match_type, account, kind, event_type, provider_ref, "
                     "provider_payment_id, provider_order_id, phase, status, amount_paise, currency, "
                     "amount_deducted_paise, reason_code, respond_by, provider_event_at, consistent, received_at, "
                     "provider, provider_status, provider_charge_id, bt_withdrawals, bt_reinstatements")
_PENDING_COLUMNS = ("webhook_event_id, kind, event_type, provider_ref, provider_payment_id, provider_charge_id, "
                    "provider_status, phase, status, amount_paise, currency, amount_deducted_paise, bt_withdrawals, "
                    "bt_reinstatements, reason_code, respond_by, provider_event_at, complete, received_at")
_DEDUCTED = ("CASE WHEN v_p ->> 'kind' = 'dispute' THEN CASE WHEN (v_p ->> 'bt_withdrawals') IS NULL THEN NULL "
             "WHEN (v_p ->> 'bt_withdrawals')::int > (v_p ->> 'bt_reinstatements')::int "
             "THEN (v_p ->> 'amount')::bigint ELSE 0 END END")
_PARSED = ("v_p ->> 'kind', v_p ->> 'event_type', v_p ->> 'provider_ref', v_p ->> 'payment_id', NULL, v_p ->> 'phase', "
           "v_p ->> 'status', (v_p ->> 'amount')::bigint, v_p ->> 'currency', " + _DEDUCTED + ", "
           "v_p ->> 'reason_code', pg_catalog.to_timestamp((v_p ->> 'respond_by')::double precision), "
           "pg_catalog.to_timestamp((v_p ->> 'provider_event_at')::double precision)")
_DONATION = """SELECT dn.id, dn.streamer_id, dn.order_id, dn.provider_order_id, dn.amount,
                           dn.currency::text AS currency, dn.payment_status, dn.provider_payment_id, dn.payment_provider,
                           dn.payment_account AS account, dn.legacy_source_table IS NOT NULL AS imported,
                           EXISTS (SELECT 1 FROM public.banned_donors bd WHERE bd.streamer_id = dn.streamer_id
                                   AND bd.is_active = true AND bd.donor_name_lower = pg_catalog.lower(dn.donor_name))
                               AS banned
                        INTO r FROM public.donations dn WHERE dn.id = v_id FOR UPDATE OF dn;"""
_PI_KEY = "PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('hyperchat:stripe-pi:' || {}, 0));"

_BRANCH = f"""            IF v_type IN {_lit(STRIPE_EVENTS)} THEN
                -- reversals stage A: a refund / dispute of a Stripe PaymentIntent (evidence; PAY-15 evaluates it)
                v_p := public.stripe_integrity_parse(p_raw);
                IF v_p IS NULL THEN
                    v_outcome := 'no_order';
                ELSIF pg_catalog.cardinality(v_signers) = 0 THEN
                    v_outcome := 'account_mismatch';  -- livemode is not the signing secret's environment, or Connect
                ELSE
                    v_intent := v_p ->> 'payment_id';
                    PERFORM public.payment_accounting_lock_state();  -- L-1: the state before the donation
                    {_PI_KEY.format('v_intent')}  -- one order with the completion
                    v_id := NULL;
                    SELECT dn.id INTO v_id FROM public.donations dn
                    WHERE dn.provider_payment_id = v_intent AND dn.payment_provider = 'stripe';
                    {_DONATION}
                    v_found := FOUND;
                    v_event_donation := CASE WHEN v_found THEN r.id END;
                    IF v_found AND (r.imported OR NOT coalesce(r.account = ANY (v_signers), false)) THEN
                        v_outcome := 'account_mismatch';
                    ELSIF v_found THEN
                        v_account := r.account;
                        v_match := 'payment';
                        v_integrity := true;
                        v_ok := coalesce((v_p ->> 'complete')::boolean AND r.payment_status = 'success'
                                         AND (v_p ->> 'currency') = r.currency
                                         AND (v_p ->> 'amount')::numeric <= r.amount * 100, false);
                        v_outcome := CASE WHEN v_ok THEN 'integrity_recorded' ELSE 'integrity_mismatch' END;
                    ELSIF EXISTS (SELECT 1 FROM public.system_alerts a
                                  WHERE a.context ->> 'kind' = 'captured_without_donation'
                                    AND a.context ->> 'payment_id' = v_intent) THEN
                        -- a refund / dispute of an uncredited capture (0058's refund alert names it): no donation
                        v_match := 'none';
                        v_integrity := true;
                        v_ok := coalesce((v_p ->> 'complete')::boolean, false);
                        v_outcome := 'integrity_unknown_payment';
                    ELSE
                        -- ahead of its checkout.session.completed: kept, adopted when the completion commits
                        v_pending := true;
                        v_outcome := 'integrity_pending';
                    END IF;
                END IF;
                v_result := v_outcome;
            ELSIF v_type NOT IN"""

_ADOPT = f"""                        v_result := 'completed';
                        -- reversals stage A: evidence of this PaymentIntent that arrived before its completion
                        INSERT INTO public.payment_integrity_events ({_EVIDENCE_COLUMNS})
                        SELECT p.webhook_event_id, r.id, 'payment', r.account, p.kind, p.event_type, p.provider_ref,
                               p.provider_payment_id, NULL, p.phase, p.status, p.amount_paise, p.currency,
                               p.amount_deducted_paise, p.reason_code, p.respond_by, p.provider_event_at,
                               coalesce(p.complete AND p.currency = r.currency AND p.amount_paise <= r.amount * 100,
                                        false),
                               p.received_at, 'stripe', p.provider_status, p.provider_charge_id, p.bt_withdrawals,
                               p.bt_reinstatements
                        FROM public.payment_integrity_pending p
                        WHERE p.provider_payment_id = v_intent
                          AND NOT EXISTS (SELECT 1 FROM public.payment_integrity_events e
                                          WHERE e.webhook_event_id = p.webhook_event_id)
                        ORDER BY p.received_at, p.id;  -- the API settles after every completion (repository)"""

_RECORD = f"""                RAISE EXCEPTION 'duplicate webhook event' USING ERRCODE = 'HC057';
            END IF;
            IF v_integrity AND v_p IS NOT NULL THEN
                INSERT INTO public.payment_integrity_events ({_EVIDENCE_COLUMNS})
                VALUES (v_event, v_event_donation, v_match, v_account, {_PARSED}, v_ok,
                        coalesce(p_received_at, pg_catalog.now()), 'stripe', v_p ->> 'provider_status',
                        v_p ->> 'charge_id', (v_p ->> 'bt_withdrawals')::smallint,
                        (v_p ->> 'bt_reinstatements')::smallint);
            ELSIF v_pending THEN
                INSERT INTO public.payment_integrity_pending ({_PENDING_COLUMNS})
                VALUES (v_event, v_p ->> 'kind', v_p ->> 'event_type', v_p ->> 'provider_ref', v_p ->> 'payment_id',
                        v_p ->> 'charge_id', v_p ->> 'provider_status', v_p ->> 'phase', v_p ->> 'status',
                        (v_p ->> 'amount')::bigint, v_p ->> 'currency', {_DEDUCTED},
                        (v_p ->> 'bt_withdrawals')::smallint, (v_p ->> 'bt_reinstatements')::smallint,
                        v_p ->> 'reason_code', pg_catalog.to_timestamp((v_p ->> 'respond_by')::double precision),
                        pg_catalog.to_timestamp((v_p ->> 'provider_event_at')::double precision),
                        coalesce((v_p ->> 'complete')::boolean, false), coalesce(p_received_at, pg_catalog.now()));
            END IF;
"""

RECEIVE_NEW = _once(RECEIVE_0058, "v_capture boolean := false; v_alerted boolean := false; v_paid_with text; v_completion boolean;",
                    "v_capture boolean := false; v_alerted boolean := false; v_paid_with text; v_completion boolean;\n"
                    "        v_p jsonb; v_integrity boolean := false; v_pending boolean := false; v_match text; "
                    "v_ok boolean;")
RECEIVE_NEW = _once(RECEIVE_NEW, "            IF v_type NOT IN", _BRANCH)
RECEIVE_NEW = _once(RECEIVE_NEW, """                PERFORM public.payment_accounting_lock_state();  -- L-1: the state before the donation
                SELECT o.donation_id INTO v_id FROM public.order_lookup o WHERE o.razorpay_order_id = v_session;""",
                    f"""                PERFORM public.payment_accounting_lock_state();  -- L-1: the state before the donation
                IF v_intent IS NOT NULL THEN  -- the refund / dispute branch's key: pending evidence is adopted below
                    {_PI_KEY.format('v_intent')}
                END IF;
                SELECT o.donation_id INTO v_id FROM public.order_lookup o WHERE o.razorpay_order_id = v_session;""")
RECEIVE_NEW = _once(RECEIVE_NEW, "                        v_result := 'completed';", _ADOPT)
RECEIVE_NEW = _once(RECEIVE_NEW, """                RAISE EXCEPTION 'duplicate webhook event' USING ERRCODE = 'HC057';
            END IF;
""", _RECORD)
RECEIVE_NEW = _once(RECEIVE_NEW, "'paid_with', v_paid_with, 'integrity', false,",
                    "'paid_with', v_paid_with, 'integrity', v_integrity,\n"
                    "            'match_type', CASE WHEN v_integrity THEN v_match END,\n"
                    "            'evidence_status', CASE WHEN v_integrity AND v_p IS NOT NULL THEN v_p ->> 'status' END,"
                    "\n            'pending', v_pending,")

RECEIVE = "public.stripe_webhook_receive(bytea, text, timestamp with time zone, jsonb)"
CORE = "public.donation_accounting_core(uuid, bigint, text, text[], text[], text, bigint)"
REVERT = "public.payment_accounting_revert(uuid, bigint)"


def _dollar(sql: str) -> str:
    """`sql` as a dollar-quoted literal whose tag occurs nowhere in it."""
    assert "$view$" not in sql
    return f"$view${sql}$view$"


def _outcome_check(values) -> None:
    op.execute("ALTER TABLE public.payment_webhook_events DROP CONSTRAINT payment_webhook_events_outcome_check, "
               f"ADD CONSTRAINT payment_webhook_events_outcome_check CHECK (outcome IN {_lit(values)})")


def _checks(index: int) -> None:
    for name, spec in CHECKS.items():
        op.execute(f"ALTER TABLE public.payment_integrity_events DROP CONSTRAINT {name}, "
                   f"ADD CONSTRAINT {name} CHECK ({spec[index]})")


def upgrade() -> None:
    op.execute(PARSE_SQL)
    op.execute(STRIPE_ONLY)
    _checks(1)
    op.execute(PENDING)
    op.execute("CREATE INDEX payment_integrity_pending_payment_idx "
               "ON public.payment_integrity_pending (provider_payment_id)")
    op.execute("CREATE TRIGGER payment_integrity_pending_guard BEFORE UPDATE OR DELETE "
               "ON public.payment_integrity_pending FOR EACH ROW EXECUTE FUNCTION public.payment_evidence_guard()")
    op.execute("CREATE TRIGGER payment_integrity_pending_guard_truncate BEFORE TRUNCATE "
               "ON public.payment_integrity_pending FOR EACH STATEMENT EXECUTE FUNCTION public.payment_evidence_guard()")
    op.execute("CREATE INDEX payment_integrity_payment_idx ON public.payment_integrity_events (provider_payment_id)")
    _outcome_check(OUTCOMES)
    op.execute(VIEW_NEW)
    op.execute(CORE_NEW)
    op.execute(REVERT_NEW)
    op.execute(RECEIVE_NEW)

    # ── privileges: 0007's default privileges gave app and worker DML and readonly SELECT on the new table ──
    op.execute(f"REVOKE ALL ON public.payment_integrity_pending FROM {EVERYONE}")
    op.execute("GRANT SELECT ON public.payment_integrity_pending TO hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {PARSE} FROM {EVERYONE}")
    op.execute(f"""
        DO $$
        DECLARE r text; p text;
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_class WHERE oid = 'public.payment_integrity_pending'::regclass
                       AND relowner <> 'hyperchat_owner'::regrole)
               OR EXISTS (SELECT 1 FROM pg_catalog.pg_proc WHERE oid IN ('{PARSE}'::regprocedure,
                              '{RECEIVE}'::regprocedure, '{CORE}'::regprocedure, '{REVERT}'::regprocedure)
                          AND (proowner <> 'hyperchat_owner'::regrole
                               OR NOT (proconfig @> ARRAY['search_path=pg_catalog, pg_temp']
                                       OR proconfig @> ARRAY['search_path=pg_catalog, public, pg_temp']))) THEN
                RAISE EXCEPTION 'stripe reversals A stopped: a new or changed object has the wrong owner or search path';
            END IF;
            FOREACH r IN ARRAY ARRAY['hyperchat_app', 'hyperchat_worker', 'hyperchat_auth', 'hyperchat_lifecycle',
                                     'hyperchat_stepup', 'hyperchat_payrecovery', 'hyperchat_paymonitor',
                                     'hyperchat_alertdelivery', 'hyperchat_rates', 'hyperchat_ledger', 'public'] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES',
                                         'TRIGGER'] LOOP
                    IF has_table_privilege(r, 'public.payment_integrity_pending', p)
                       OR (p <> 'SELECT' AND has_table_privilege(r, 'public.payment_integrity_events', p)) THEN
                        RAISE EXCEPTION 'stripe reversals A stopped: % has % on Stripe evidence', r, p;
                    END IF;
                END LOOP;
                IF has_function_privilege(r, '{PARSE}', 'EXECUTE')
                   OR has_function_privilege(r, '{RECEIVE}', 'EXECUTE') <> (r = 'hyperchat_app') THEN
                    RAISE EXCEPTION 'stripe reversals A stopped: % holds a function right beyond the design', r;
                END IF;
            END LOOP;
        END $$
    """)


def downgrade() -> None:
    op.execute("""
        DO $$
        DECLARE evidence bigint; pending bigint; outcomes bigint; reversals bigint;
        BEGIN
            SELECT count(*) INTO evidence FROM public.payment_integrity_events WHERE provider = 'stripe';
            SELECT count(*) INTO pending FROM public.payment_integrity_pending;
            SELECT count(*) INTO outcomes FROM public.payment_webhook_events WHERE outcome = 'integrity_pending';
            SELECT count(*) INTO reversals FROM public.donation_reversals r JOIN public.donations d ON d.id = r.donation_id
            WHERE d.payment_provider = 'stripe';
            IF evidence > 0 OR pending > 0 OR outcomes > 0 OR reversals > 0 THEN
                RAISE EXCEPTION 'downgrade of stripe reversals A stopped: % Stripe evidence row(s), % pending row(s), '
                                '% integrity_pending event(s), % Stripe reversal state row(s) would be lost or '
                                'unreadable (nothing was changed)', evidence, pending, outcomes, reversals;
            END IF;
        END $$
    """)
    op.execute(RECEIVE_0058)
    op.execute(REVERT_BEFORE)
    op.execute(CORE_BEFORE)
    # the view's `e.*` binds the new columns, so it is dropped and re-created from 0029's text, with exactly the
    # grants it holds now (read from its ACL, replayed after the CREATE)
    op.execute("DROP TABLE public.payment_integrity_pending")  # empty (checked above): its triggers go with it
    op.execute("DROP INDEX public.payment_integrity_payment_idx")
    _checks(0)  # 0029's CHECKs first: none of them names a column dropped below
    # 0029's `e.*` expanded to 0029's columns when it ran; re-created at a later head it would also bind 0033's
    # snapshot column and block 0033's own downgrade, so it is spelled out as it was expanded then
    view_0029 = _once(VIEW_0029.replace("CREATE OR REPLACE VIEW", "CREATE VIEW", 1), "SELECT e.*,",
                      "SELECT e.id, e.webhook_event_id, e.donation_id, e.match_type, e.account, e.kind, "
                      "e.event_type, e.provider_ref, e.provider_payment_id, e.provider_order_id, e.phase, e.status, "
                      "e.amount_paise, e.currency, e.amount_deducted_paise, e.reason_code, e.respond_by, "
                      "e.provider_event_at, e.consistent, e.received_at, e.recorded_at,")
    drop_columns = ("ALTER TABLE public.payment_integrity_events " +
                    ", ".join(f"DROP CONSTRAINT {c}" for c in _STRIPE_CONSTRAINTS) +
                    ", DROP COLUMN bt_reinstatements, DROP COLUMN bt_withdrawals, DROP COLUMN provider_charge_id, "
                    "DROP COLUMN provider_status, DROP COLUMN provider")
    op.execute(f"""
        DO $mig$
        DECLARE g record; v_grants text[] := '{{}}';
        BEGIN
            FOR g IN SELECT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_catalog.quote_ident(a.grantee::regrole::text)
                            END AS who, a.privilege_type AS what
                     FROM pg_catalog.pg_class c, pg_catalog.aclexplode(c.relacl) a
                     WHERE c.oid = 'public.payment_integrity_current'::regclass
                       AND a.grantee <> c.relowner LOOP
                v_grants := v_grants || pg_catalog.format('GRANT %s ON public.payment_integrity_current TO %s',
                                                          g.what, g.who);
            END LOOP;
            DROP VIEW public.payment_integrity_current;
            -- the columns go while no view binds them; 0029's text then binds exactly 0029's columns
            EXECUTE {_dollar(drop_columns)};
            EXECUTE {_dollar(view_0029)};
            EXECUTE 'REVOKE ALL ON public.payment_integrity_current FROM PUBLIC, hyperchat_app, hyperchat_worker, '
                    'hyperchat_readonly';
            FOR i IN 1 .. coalesce(pg_catalog.array_length(v_grants, 1), 0) LOOP
                EXECUTE v_grants[i];
            END LOOP;
        END $mig$
    """)
    _outcome_check(OUTCOMES_BEFORE)
    op.execute(f"DROP FUNCTION {PARSE}")
