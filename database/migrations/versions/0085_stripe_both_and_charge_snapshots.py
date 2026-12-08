"""Stripe reversals C (W4): OD-11 (a) H-BOTH and the owner's resolve-both; OD-1 for Stripe in the core.

Revision ID: 0085  (reserved for W4 C by the coordinator, 2026-12-06; the final number is set at merge)
Revises: 0084

Owner approval: register Section 0 (OD-1, OD-2, OD-11 (a)); coordinator answers C1-C5 (2026-12-08); W4 design D:\\tmp\\hyperchat-w4\\OD5-FAIL-CLOSED-DESIGN.md section 7
and the reversals plan 03 sections 4.2-4.3. Nothing here activates anything: Stripe stays disabled and Stripe
disputes stay refunds-only (0071's v_stripe), so no Stripe lost dispute is applied by an evaluation.

* H-BOTH (OD-11 (a)): a Stripe donation with both a counted refund and a counted lost dispute is held, because a
  dispute on a partly refunded charge may cover the whole charge or only the rest, so neither max(R, L) nor R + L is
  provable. It ranks after H-OVER-REFUND and before H-DISPUTE-MODE (app.payments.accounting.HOLDS). The hold
  vocabularies (donation_reversals, donation_credit_events, donation_accounting_core) gain it.
* donation_accounting_core (CREATE OR REPLACE, 0071's body rendered from its revision file, four marked edits):
  - H-BOTH is accepted only for a Stripe donation with both a counted refund and a counted lost dispute;
  - an H-BOTH hold on evidence the owner already resolved (ack_fp = the current fingerprint) is 'acknowledged': the
    resolved amount stays, as a keep's does for H-DISPUTE-MODE;
  - OD-1 for Stripe: a lost dispute in the donation's own currency is not a currency hold (Razorpay's D4 rule, any
    non-INR dispute holds, is unchanged);
  - a Stripe clear reversal is R or L, never both (that is H-BOTH); Razorpay keeps max(R, L).
* payment_accounting_resolve_both(donation, reversed, run)  SECURITY DEFINER, owner only (no runtime EXECUTE). The
  one release of H-BOTH: state active, dispute mode apply, an operator run of command resolve-both whose scope covers
  the donation (0035's F-11 check), a Stripe donation held H-BOTH on its current evidence, and `reversed` within
  [max(R, L), min(captured, R + L)] re-derived here from the current evidence (never trusted). Writes the reversal,
  one 'manual' history row naming the run, and the acknowledgement under 0035's marker; the donation's own writer
  moves the total. New evidence changes the fingerprint, so the next evaluation holds H-BOTH again, frozen at the
  resolved amount.
* payment_accounting_runs.command gains resolve-both.
* C1, reconciliation (coordinator 2026-12-08): payment_payout_block_rows (CREATE OR REPLACE, 0084's body) gains the
  7th reason reconciliation_mismatch (at risk: captured) for a paid V2 Stripe donation with an unresolved charge
  snapshot of its completing PaymentIntent that shows MORE refunded than its current succeeded plus pending refund
  evidence, or another currency. No grace period: it is derived from the data, so it holds while the monitor is
  down. A snapshot is released only by the owner's payment_evidence_mismatch_resolutions row for its webhook event
  (0084); a later unresolved snapshot blocks again. No snapshot: no comparison. Evidence above the snapshot is the
  verifier's I17 attention, never a block.
* payment_reversal_monitor (CREATE OR REPLACE, 0084's body) also writes payment_reconciliation_mismatch (critical)
  once per (PaymentIntent, amount_refunded), after the mismatching snapshot is an hour old.
* C4: stripe_webhook_receive records radar.early_fraud_warning.created as ignored and writes
  payment_early_fraud_warning (error) once per warning id, ids only: no block, no evidence, no money.
* OD-2, per-gateway dispute mode: payment_accounting_state gains stripe_dispute_mode (hold | apply, default hold; it
  stays hold: turning it to apply is a separate owner go). dispute_mode keeps its meaning for Razorpay. Every reader
  takes the donation's own gateway mode (a Stripe donation is one completed by a PaymentIntent, pi_...):
  - payment_evidence_fp (CREATE OR REPLACE): hashes the Stripe mode for a Stripe donation; a Razorpay fingerprint is
    byte-identical (a test pins it);
  - donation_accounting_core: a Stripe lost dispute is held as H-DISPUTE-MODE in Stripe mode hold (0071's
    refunds-only rule now follows the Stripe mode), and the evaluation row stores the Stripe mode;
  - payment_accounting_keep (0035's body): stores the donation's gateway mode;
  - payment_accounting_resolve_both needs the Stripe mode apply.
  If the global mode is apply at upgrade, every Stripe donation's fingerprint changes (the Stripe mode is hold), so
  those donations become evaluation_pending (payout-blocked) until the sweep re-evaluates them: fail-closed.
* payment_accounting_events gains from_stripe_mode / to_stripe_mode (existing rows: hold, the refunds-only rule they
  ran under); its moves CHECK includes them.
* payment_accounting_state_guard (CREATE OR REPLACE, 0034's body): W3 F-5, a mode may change in the same change as
  the state, but only when the old state is off or frozen (active stays locked for both gateways); one change moves
  one gateway's mode only (OD-2: each is authorized separately); the event row records both modes. The state row is
  shared, so moving Stripe to apply needs a freeze, which also pauses Razorpay evaluation (unfreeze, then sweep).
* payment_accounting_set_state (DROP + CREATE: no overload remains): a trailing p_stripe_mode DEFAULT NULL, so every
  existing five-argument call keeps its meaning. Owner only, lock_timeout 5 s, as before.
* stripe_charge_snapshots (new, append-only for every role: 0029's payment_evidence_guard; readonly SELECT; no runtime
  rights): the cumulative refund snapshot (amount_captured, amount_refunded, currency) of every signed
  `charge.refunded` event, with the donation its PaymentIntent completed at receive time (NULL if none). It is
  reconciliation input only, never a money input.
* stripe_charge_parse(p_raw bytea) -> jsonb: IMMUTABLE, owner, EXECUTE for nobody; the SQL twin of
  app.payments.stripe_integrity.parse_charge (NULL unless a well-formed charge.refunded with 0 <= refunded <=
  captured).
* stripe_webhook_receive (CREATE OR REPLACE, 0076's body plus one branch): `charge.refunded` binds the signer's
  environment as the refund branch does, takes the per-PaymentIntent key, records the snapshot (outcome
  integrity_recorded; never `integrity` for the API, so nothing is settled) or no_order / account_mismatch.

Downgrade refuses while any H-BOTH hold or history row, any resolve-both run or any charge snapshot exists, the
Stripe mode is not hold or any event changed it, or an alert of the two 0085 kinds exists; otherwise it restores 0071's
core byte for byte and the earlier vocabularies.
"""

import importlib.util
import pathlib
import types

from alembic import op

revision = "0085"
down_revision = "0084"
branch_labels = None
depends_on = None

EVERYONE = ("hyperchat_app, hyperchat_worker, hyperchat_auth, hyperchat_lifecycle, hyperchat_stepup, "
            "hyperchat_readonly, hyperchat_payrecovery, hyperchat_paymonitor, hyperchat_alertdelivery, "
            "hyperchat_rates, hyperchat_ledger, hyperchat_invoice_scan, PUBLIC")
RESOLVE_BOTH = "public.payment_accounting_resolve_both(uuid, bigint, bigint)"
CHARGE_PARSE = "public.stripe_charge_parse(bytea)"
REFUSE = "USING ERRCODE = 'insufficient_privilege'"
INVALID = "USING ERRCODE = 'invalid_parameter_value'"


def _sibling(name: str) -> types.ModuleType:
    (path,) = pathlib.Path(__file__).parent.glob(f"{name}_*.py")
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name}_for_stripe_rev_c", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _once(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, old[:80]
    return text.replace(old, new, 1)


_M34, _M35, _M71, _M76 = (_sibling(n) for n in ("0034", "0035", "0071", "0076"))
_SP_0034 = "SET search_path = pg_catalog, public AS $$"
_SP_0043 = "SET search_path = pg_catalog, public, pg_temp AS $$"  # 0043: pg_temp last in every payment definer
_m35, _s35 = _M35._render_0034()


def _replace_0034(name: str) -> str:
    (sql,) = [x for x in _s35 if f"CREATE FUNCTION public.{name}(" in x]
    return _once(sql, f"CREATE FUNCTION public.{name}(", f"CREATE OR REPLACE FUNCTION public.{name}(")


STRIPE_DONATION = "coalesce(d.provider_payment_id ~ '^pi_', false)"  # 0071's v_stripe
_STRIPE_MODE = """
            IF coalesce(d.provider_payment_id ~ '^pi_', false) THEN  -- OD-2: a Stripe donation's own gateway mode
                SELECT s.stripe_dispute_mode INTO v_mode FROM public.payment_accounting_state s;
            END IF;"""

GUARD_BEFORE = _replace_0034("payment_accounting_state_guard")
GUARD_NEW = _once(GUARD_BEFORE, "IF (NEW.state, NEW.dispute_mode) IS NOT DISTINCT FROM (OLD.state, OLD.dispute_mode) THEN",
                  "IF (NEW.state, NEW.dispute_mode, NEW.stripe_dispute_mode)\n"
                  "               IS NOT DISTINCT FROM (OLD.state, OLD.dispute_mode, OLD.stripe_dispute_mode) THEN")
GUARD_NEW = _once(GUARD_NEW, f"""            IF NEW.dispute_mode IS DISTINCT FROM OLD.dispute_mode
               AND (NEW.state IS DISTINCT FROM OLD.state OR OLD.state = 'active') THEN
                RAISE EXCEPTION 'the dispute mode changes on its own, only while off or frozen' {INVALID};
            END IF;""", f"""            -- W3 F-5 (W4 C): a mode may change with the state, only out of off or frozen; active stays locked
            IF (NEW.dispute_mode IS DISTINCT FROM OLD.dispute_mode
                OR NEW.stripe_dispute_mode IS DISTINCT FROM OLD.stripe_dispute_mode) AND OLD.state = 'active' THEN
                RAISE EXCEPTION 'a dispute mode changes only while the state is off or frozen' {INVALID};
            END IF;
            IF NEW.dispute_mode IS DISTINCT FROM OLD.dispute_mode
               AND NEW.stripe_dispute_mode IS DISTINCT FROM OLD.stripe_dispute_mode THEN
                RAISE EXCEPTION 'one gateway dispute mode per change (OD-2: each is authorized separately)' {INVALID};
            END IF;""")
GUARD_NEW = _once(GUARD_NEW, """            INSERT INTO public.payment_accounting_events (from_state, to_state, from_mode, to_mode, operator, reason,
                                                          ref, db_user)""",
                  """            INSERT INTO public.payment_accounting_events (from_state, to_state, from_mode, to_mode, operator, reason,
                                                          ref, db_user, from_stripe_mode, to_stripe_mode)""")
GUARD_NEW = _once(GUARD_NEW, "btrim(NEW.change_reason), NEW.change_ref, session_user);",
                  "btrim(NEW.change_reason), NEW.change_ref, session_user, OLD.stripe_dispute_mode,\n"
                  "                        NEW.stripe_dispute_mode);")

SET_STATE_OLD = "public.payment_accounting_set_state(text, text, text, text, text)"
SET_STATE = "public.payment_accounting_set_state(text, text, text, text, text, text)"
SET_STATE_BEFORE = _once(_replace_0034("payment_accounting_set_state").replace(
    "CREATE OR REPLACE FUNCTION", "CREATE FUNCTION", 1),
    "SET search_path = pg_catalog, public SET lock_timeout", "SET search_path = pg_catalog, public, pg_temp SET lock_timeout")
SET_STATE_SQL = """
    CREATE FUNCTION public.payment_accounting_set_state(p_state text, p_mode text, p_operator text, p_reason text,
                                                        p_ref text, p_stripe_mode text DEFAULT NULL)
    RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
    SET lock_timeout = '5s' AS $$
    DECLARE cur record;
    BEGIN
        SELECT state, dispute_mode, stripe_dispute_mode INTO cur FROM public.payment_accounting_state FOR UPDATE;
        IF (COALESCE(p_state, cur.state), COALESCE(p_mode, cur.dispute_mode),
            COALESCE(p_stripe_mode, cur.stripe_dispute_mode))
           IS NOT DISTINCT FROM (cur.state, cur.dispute_mode, cur.stripe_dispute_mode) THEN
            RETURN 'unchanged';
        END IF;
        UPDATE public.payment_accounting_state
            SET state = COALESCE(p_state, cur.state), dispute_mode = COALESCE(p_mode, cur.dispute_mode),
                stripe_dispute_mode = COALESCE(p_stripe_mode, cur.stripe_dispute_mode),
                change_operator = p_operator, change_reason = p_reason, change_ref = p_ref;
        RETURN COALESCE(p_state, cur.state);
    END $$
"""

FP_BEFORE = _once(_replace_0034("payment_evidence_fp"), _SP_0034, _SP_0043)
FP_NEW = _once(FP_BEFORE, "                (SELECT s.dispute_mode FROM public.payment_accounting_state s),",
               "                (SELECT CASE WHEN EXISTS (SELECT 1 FROM public.donations y WHERE y.id = p_donation\n"
               "                                                AND y.provider_payment_id ~ '^pi_')\n"
               "                             THEN s.stripe_dispute_mode ELSE s.dispute_mode END  -- OD-2\n"
               "                   FROM public.payment_accounting_state s),")

KEEP_BEFORE = _once(_M35._hardened(_m35, _s35, "payment_accounting_keep"), _SP_0034, _SP_0043)
KEEP_NEW = _once(KEEP_BEFORE, _M34.LOCK_DONATION_V2, _M34.LOCK_DONATION_V2 + _STRIPE_MODE)

HOLDS_BEFORE = _M34.HOLDS
HOLDS = HOLDS_BEFORE[:-1] + ", 'H-BOTH')"
COMMANDS_BEFORE = "('reconcile', 'resolve-keep', 'resolve-apply', 'revert')"
COMMANDS = "('reconcile', 'resolve-keep', 'resolve-apply', 'revert', 'resolve-both')"

# the completing payment's counted evidence (the core's own attribution: donation and completing payment)
_COUNTED = """FROM public.payment_integrity_current c
                    WHERE c.donation_id = d.id AND c.provider_payment_id = d.provider_payment_id"""
_HAS_REFUND = f"""EXISTS (SELECT 1 {_COUNTED}
                      AND c.kind = 'refund' AND c.status = 'processed' AND COALESCE(c.amount_paise, 0) > 0)"""
_HAS_LOSS = f"""EXISTS (SELECT 1 {_COUNTED}
                      AND c.kind = 'dispute' AND c.status = 'lost' AND COALESCE(c.amount_deducted_paise, 0) > 0)"""

# ── the core: 0071's body, four marked edits ──
CORE_BEFORE = _M71.CORE_NEW
CORE_NEW = _once(CORE_BEFORE, "            v_stripe := coalesce(d.provider_payment_id ~ '^pi_', false);",
                 "            v_stripe := coalesce(d.provider_payment_id ~ '^pi_', false);" + _STRIPE_MODE)
CORE_NEW = _once(CORE_NEW, "IF p_hold = 'H-DISPUTE-MODE' AND (NOT (v_mode = 'hold' OR v_stripe) OR NOT v_lost_dispute) THEN",
                 "IF p_hold = 'H-DISPUTE-MODE' AND (v_mode <> 'hold' OR NOT v_lost_dispute) THEN")
CORE_NEW = _once(CORE_NEW, "IF (v_mode = 'hold' OR v_stripe) AND v_lost_dispute THEN",
                 "IF v_mode = 'hold' AND v_lost_dispute THEN  -- the donation's gateway mode (OD-2)")
CORE_NEW = _once(CORE_NEW, f"IF p_hold IS NOT NULL AND p_hold NOT IN {HOLDS_BEFORE} THEN",
                 f"IF p_hold IS NOT NULL AND p_hold NOT IN {HOLDS} THEN")
CORE_NEW = _once(CORE_NEW, f"""                RAISE EXCEPTION 'H-DISPUTE-MODE holds only a current lost dispute in dispute mode hold' {INVALID};
            END IF;
""", f"""                RAISE EXCEPTION 'H-DISPUTE-MODE holds only a current lost dispute in dispute mode hold' {INVALID};
            END IF;
            -- OD-11 (a) (W4 C): H-BOTH holds only a Stripe donation with a counted refund AND a counted lost dispute
            IF p_hold = 'H-BOTH' AND NOT (v_stripe AND {_HAS_REFUND}
                                          AND {_HAS_LOSS}) THEN
                RAISE EXCEPTION 'H-BOTH holds only a Stripe donation with both a counted refund and a counted lost '
                                'dispute (OD-11)' {INVALID};
            END IF;
""")
CORE_NEW = _once(CORE_NEW, "IF p_hold = 'H-DISPUTE-MODE' AND v_ack IS NOT NULL AND v_ack = v_fp THEN",
                 "IF p_hold IN ('H-DISPUTE-MODE', 'H-BOTH') AND v_ack IS NOT NULL AND v_ack = v_fp THEN  "
                 "-- keep / resolve-both")
CORE_NEW = _once(CORE_NEW, "OR c.currency IS DISTINCT FROM 'INR' OR d.currency <> 'INR')",
                 "OR (NOT v_stripe AND (c.currency IS DISTINCT FROM 'INR' OR d.currency <> 'INR'))\n"
                 "                                    -- OD-1 (W4 C): a Stripe loss counts in the charge currency\n"
                 "                                    OR (v_stripe AND c.currency IS DISTINCT FROM d.currency))")
CORE_NEW = _once(CORE_NEW, "OR p_reversed <> GREATEST(v_refunds, v_lost) THEN",
                 "OR (v_stripe AND v_refunds > 0 AND v_lost > 0)  -- OD-11 (a): Stripe R or L, never both (H-BOTH)\n"
                 "                   OR p_reversed <> (CASE WHEN v_stripe THEN v_refunds + v_lost "
                 "ELSE GREATEST(v_refunds, v_lost) END) THEN")

# ── stripe_charge_snapshots: the charge.refunded branch (reconciliation only) ──
_lit, _str, _int, _match = _M71._lit, _M71._str, _M71._int, _M71._match
EPOCH_MAX, CHARGE_PATTERN, PI_PATTERN = _M71.EPOCH_MAX, _M71.CHARGE_PATTERN, _M71.PI_PATTERN
O = "v_obj"
CHARGE_PARSE_SQL = f"""
    CREATE FUNCTION {CHARGE_PARSE.replace('(bytea)', '(p_raw bytea)')} RETURNS jsonb
    LANGUAGE plpgsql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        b json; {O} json; v_charge text; v_pi text; v_captured numeric; v_refunded numeric; v_currency text;
        v_at numeric;
    BEGIN
        IF p_raw IS NULL THEN
            RETURN NULL;
        END IF;
        BEGIN  -- strict UTF-8 JSON, valid as jsonb too (0071's rule)
            b := pg_catalog.convert_from(p_raw, 'UTF8')::json;
            PERFORM b::jsonb;
        EXCEPTION WHEN data_exception OR program_limit_exceeded THEN
            RETURN NULL;
        END;
        IF pg_catalog.json_typeof(b) IS DISTINCT FROM 'object' OR {_str("b -> 'type'")} IS DISTINCT FROM 'charge.refunded' THEN
            RETURN NULL;
        END IF;
        {O} := b -> 'data' -> 'object';
        IF pg_catalog.json_typeof({O}) IS DISTINCT FROM 'object' OR {_str(f"{O} -> 'object'")} IS DISTINCT FROM 'charge' THEN
            RETURN NULL;
        END IF;
        v_charge := {_match(f"{O} -> 'id'", CHARGE_PATTERN)};
        v_pi := {_match(f"{O} -> 'payment_intent'", PI_PATTERN)};
        v_captured := {_int(f"{O} -> 'amount_captured'")};
        v_refunded := {_int(f"{O} -> 'amount_refunded'")};
        v_currency := pg_catalog.upper({_match(f"{O} -> 'currency'", '^[a-z]{3}$')});
        IF v_charge IS NULL OR v_pi IS NULL OR v_currency IS NULL OR v_captured IS NULL OR v_refunded IS NULL
           OR v_refunded < 0 OR v_refunded > v_captured THEN
            RETURN NULL;
        END IF;
        v_at := {_int("b -> 'created'")};
        IF NOT coalesce(v_at > 0 AND v_at < {EPOCH_MAX}, false) THEN
            v_at := NULL;
        END IF;
        RETURN pg_catalog.jsonb_build_object('charge_id', v_charge, 'payment_id', v_pi, 'amount_captured', v_captured,
                                             'amount_refunded', v_refunded, 'currency', v_currency,
                                             'provider_event_at', v_at);
    END $$
"""
SNAPSHOTS_SQL = f"""
    CREATE TABLE public.stripe_charge_snapshots (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        webhook_event_id uuid NOT NULL UNIQUE REFERENCES public.payment_webhook_events(id) ON DELETE RESTRICT,
        donation_id uuid REFERENCES public.donations(id) ON DELETE RESTRICT,
        provider_charge_id text NOT NULL CHECK (provider_charge_id ~ '{CHARGE_PATTERN}'),
        provider_payment_id text NOT NULL CHECK (provider_payment_id ~ '{PI_PATTERN}'),
        amount_captured bigint NOT NULL CHECK (amount_captured >= 0),
        amount_refunded bigint NOT NULL CHECK (amount_refunded >= 0),
        currency text NOT NULL CHECK (currency ~ '^[A-Z]{{3}}$'),
        provider_event_at timestamptz,
        received_at timestamptz NOT NULL,
        recorded_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT stripe_charge_snapshots_refunded CHECK (amount_refunded <= amount_captured)
    )
"""
_SNAP_BRANCH = f"""            ELSIF v_type = 'charge.refunded' THEN
                -- W4 C: the charge's cumulative refund snapshot (reconciliation only; never settled, never money)
                v_snap := public.stripe_charge_parse(p_raw);
                IF v_snap IS NULL THEN
                    v_outcome := 'no_order';
                ELSIF pg_catalog.cardinality(v_signers) = 0 THEN
                    v_outcome := 'account_mismatch';  -- livemode is not the signing secret's environment, or Connect
                ELSE
                    v_intent := v_snap ->> 'payment_id';
                    {_M71._PI_KEY.format('v_intent')}  -- one order with the completion
                    SELECT dn.id INTO v_event_donation FROM public.donations dn
                    WHERE dn.provider_payment_id = v_intent AND dn.payment_provider = 'stripe';
                    v_outcome := 'integrity_recorded';
                END IF;
                v_result := v_outcome;
            ELSIF v_type NOT IN"""
_SNAP_RECORD = """                        coalesce((v_p ->> 'complete')::boolean, false), coalesce(p_received_at, pg_catalog.now()));
            END IF;
            IF v_snap IS NOT NULL AND v_outcome = 'integrity_recorded' THEN
                INSERT INTO public.stripe_charge_snapshots (webhook_event_id, donation_id, provider_charge_id,
                        provider_payment_id, amount_captured, amount_refunded, currency, provider_event_at, received_at)
                VALUES (v_event, v_event_donation, v_snap ->> 'charge_id', v_snap ->> 'payment_id',
                        (v_snap ->> 'amount_captured')::bigint, (v_snap ->> 'amount_refunded')::bigint,
                        v_snap ->> 'currency',
                        pg_catalog.to_timestamp((v_snap ->> 'provider_event_at')::double precision),
                        coalesce(p_received_at, pg_catalog.now()));
            END IF;
"""
RECEIVE_BEFORE = _M76.STRIPE_NEW  # 0076 (W1) re-rendered 0071's receive last
RECEIVE_NEW = _once(RECEIVE_BEFORE, "v_pending boolean := false; v_match text; v_ok boolean;",
                    "v_pending boolean := false; v_match text; v_ok boolean;\n        v_snap jsonb;")
RECEIVE_NEW = _once(RECEIVE_NEW, "            ELSIF v_type NOT IN", _SNAP_BRANCH)
RECEIVE_NEW = _once(RECEIVE_NEW, """                        coalesce((v_p ->> 'complete')::boolean, false), coalesce(p_received_at, pg_catalog.now()));
            END IF;
""", _SNAP_RECORD)

_M84 = _sibling("0084")
SOURCE = _M84.SOURCE
KINDS = ("payment_reconciliation_mismatch", "payment_early_fraud_warning")
RECON_MINUTES = 60  # the alert's grace for arrival order; the block has none
_REFUND_EVIDENCE = """(SELECT COALESCE(sum(c.amount_paise), 0) FROM public.payment_integrity_current c
                               WHERE c.donation_id = {d}.id AND c.provider_payment_id = {d}.provider_payment_id
                                 AND c.kind = 'refund' AND c.status IN ('processed', 'pending'))"""


def _recon_mismatch(d: str) -> str:
    """An unresolved snapshot of donation `d`'s completing PaymentIntent that shows more refunded than its succeeded
    plus pending refund evidence, or another currency (C1)."""
    return f"""sn.provider_payment_id = {d}.provider_payment_id
                  AND NOT EXISTS (SELECT 1 FROM public.payment_evidence_mismatch_resolutions mr
                                  WHERE mr.webhook_event_id = sn.webhook_event_id)
                  AND (sn.currency <> {d}.currency OR sn.amount_refunded > {_REFUND_EVIDENCE.format(d=d)})"""


BLOCK_ROWS_BEFORE = _once(_M84.BLOCK_ROWS_SQL, "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
BLOCK_ROWS_NEW = _once(BLOCK_ROWS_BEFORE, """        ) AS x(reason, amount, ref, since) ON true""",
                       f"""            UNION ALL
            -- W4 C (C1): a charge snapshot shows more refunded than the evidence (a missed refund webhook)
            SELECT 'reconciliation_mismatch', p.captured, NULL, min(sn.recorded_at)
            FROM public.stripe_charge_snapshots sn
            WHERE p.provider = 'stripe' AND {_recon_mismatch("p")}
            HAVING count(*) > 0
        ) AS x(reason, amount, ref, since) ON true""")
MONITOR_BEFORE = _once(_M84.MONITOR_SQL, "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
MONITOR_NEW = _once(MONITOR_BEFORE, """        INSERT INTO public.payment_reversal_monitor_runs (ok) VALUES (true);""",
                    f"""        -- W4 C (C1): a mismatching charge snapshot an hour old; the payout block itself has no grace
        FOR r IN SELECT DISTINCT sn.provider_payment_id, sn.amount_refunded, sn.currency, d.id AS donation_id
                 FROM public.stripe_charge_snapshots sn JOIN public.donations d
                      ON d.provider_payment_id = sn.provider_payment_id AND d.payment_provider = 'stripe'
                 WHERE {_M84.V2_PAID} AND {_recon_mismatch("d")}
                   AND sn.recorded_at < pg_catalog.now() - interval '{RECON_MINUTES} minutes'
        LOOP
            v_key := r.provider_payment_id || '/' || r.amount_refunded::text;
            {_M84._alert("payment_reconciliation_mismatch", "v_key", "'critical'", "'reconciliation_mismatch'",
                         "pg_catalog.jsonb_build_object('provider', 'stripe', 'payment_id', r.provider_payment_id, "
                         "'donation_id', r.donation_id::text, 'snapshot_refunded', r.amount_refunded, "
                         "'snapshot_currency', r.currency)")}
        END LOOP;

        INSERT INTO public.payment_reversal_monitor_runs (ok) VALUES (true);""")

# ── C4: the early fraud warning branch ──
EFW_PATTERN = "^issfr_[A-Za-z0-9_]{1,250}$"
_EFW_BRANCH = f"""            ELSIF v_type = 'radar.early_fraud_warning.created' THEN
                -- W4 C (C4): an operator alert only (no block, no evidence, no money); recorded as ignored
                IF pg_catalog.cardinality(v_signers) = 0 THEN
                    v_outcome := 'account_mismatch';
                ELSE
                    v_outcome := 'ignored';
                    v_efw := {_match("b -> 'data' -> 'object' -> 'id'", EFW_PATTERN)};
                    IF v_efw IS NOT NULL THEN
                        v_intent := {_match("b -> 'data' -> 'object' -> 'payment_intent'", PI_PATTERN)};
                        PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('hyperchat:efw:' || v_efw, 0));
                        {_M84._alert("payment_early_fraud_warning", "v_efw", "'error'", "'early_fraud_warning'",
                                     "pg_catalog.jsonb_build_object('provider', 'stripe', 'warning_id', v_efw, "
                                     "'payment_id', v_intent, 'charge_id', "
                                     + _match("b -> 'data' -> 'object' -> 'charge'", CHARGE_PATTERN)
                                     + ", 'donation_id', (SELECT dn.id::text FROM public.donations dn "
                                     "WHERE dn.provider_payment_id = v_intent AND dn.payment_provider = 'stripe'))")}
                    END IF;
                END IF;
                v_result := v_outcome;
"""

RECEIVE_NEW = _once(RECEIVE_NEW, "v_snap jsonb;", "v_snap jsonb; v_efw text;")
RECEIVE_NEW = _once(RECEIVE_NEW, "            ELSIF v_type NOT IN", _EFW_BRANCH + "            ELSIF v_type NOT IN")

# resolve-both applies a dispute amount, so it needs the Stripe dispute mode apply (03 section 4.3, OD-2)
RESOLVE_MODE = "v_mode = 'apply'"

RESOLVE_BOTH_SQL = f"""
    CREATE FUNCTION public.payment_accounting_resolve_both(p_donation uuid, p_reversed bigint, p_run bigint)
    RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
    DECLARE
        d record;
        r record;
        v_state text;
        v_mode text;
        v_fp text;
        v_captured bigint;
        v_refunds bigint;
        v_lost bigint;
    BEGIN
        SELECT s.state, s.stripe_dispute_mode INTO v_state, v_mode FROM public.payment_accounting_state s
            FOR SHARE;  -- L-1
        IF v_state IS DISTINCT FROM 'active' THEN
            RAISE EXCEPTION 'resolve-both needs the accounting state active' {REFUSE};
        END IF;
        IF NOT ({RESOLVE_MODE}) THEN
            RAISE EXCEPTION 'resolve-both applies a dispute amount: the Stripe dispute mode apply is required' {REFUSE};
        END IF;
        {_M35._scoped_check(_M34, 'resolve-both')}
        {_M34.LOCK_DONATION_V2}
        IF NOT coalesce(d.provider_payment_id ~ '^pi_', false) THEN
            RAISE EXCEPTION 'resolve-both is for Stripe donations only (OD-11)' {REFUSE};
        END IF;
        SELECT * INTO r FROM public.donation_reversals x WHERE x.donation_id = p_donation;
        IF NOT FOUND OR r.hold IS DISTINCT FROM 'H-BOTH' THEN
            RAISE EXCEPTION 'resolve-both releases only an H-BOTH hold' {REFUSE};
        END IF;
        v_fp := public.payment_evidence_fp(p_donation);
        IF NOT EXISTS (SELECT 1 FROM public.donation_accounting_evaluations e
                       WHERE e.donation_id = p_donation AND e.evidence_fp = v_fp) THEN
            RAISE EXCEPTION 'the H-BOTH hold was not evaluated on the current evidence: evaluate it first' {INVALID};
        END IF;
        v_captured := (d.amount * 100)::bigint;
        SELECT COALESCE(sum(c.amount_paise) FILTER (WHERE c.kind = 'refund' AND c.status = 'processed'
                                                     AND c.currency = d.currency), 0),
               COALESCE(sum(c.amount_deducted_paise) FILTER (WHERE c.kind = 'dispute' AND c.status = 'lost'
                                                              AND c.currency = d.currency), 0)
            INTO v_refunds, v_lost
            {_COUNTED};
        IF v_refunds = 0 OR v_lost = 0 THEN
            RAISE EXCEPTION 'resolve-both needs both a counted refund and a counted lost dispute' {INVALID};
        END IF;
        IF p_reversed IS NULL OR p_reversed < GREATEST(v_refunds, v_lost)
           OR p_reversed > LEAST(v_captured, v_refunds + v_lost) THEN
            RAISE EXCEPTION 'resolve-both: the reversal must lie in [max(R, L), min(captured, R + L)] = [%, %]',
                GREATEST(v_refunds, v_lost), LEAST(v_captured, v_refunds + v_lost) {INVALID};
        END IF;
        UPDATE public.donation_reversals SET applied_reversed_paise = p_reversed, hold = NULL, evaluated_at = now()
            WHERE donation_id = p_donation;
        {_M34._ledger("'manual'", 'd.credited_inr', 'r.applied_reversed_paise', 'p_reversed', 'r.hold', 'NULL',
                      'NULL', 'p_run')}
        {_M35.ACK_MARK}
        INSERT INTO public.donation_accounting_evaluations AS e (donation_id, evidence_fp, evaluated_at, state,
                                                                 dispute_mode, outcome, ack_fp, ack_run)
            VALUES (p_donation, v_fp, now(), v_state, v_mode, 'resolved-both', v_fp, p_run)
            ON CONFLICT (donation_id) DO UPDATE SET evidence_fp = EXCLUDED.evidence_fp, evaluated_at = now(),
                state = EXCLUDED.state, dispute_mode = EXCLUDED.dispute_mode, outcome = 'resolved-both',
                ack_fp = EXCLUDED.ack_fp, ack_run = EXCLUDED.ack_run;
        {_M35.ACK_UNMARK}
        IF p_reversed <> r.applied_reversed_paise THEN
            UPDATE public.donations SET updated_at = now() WHERE id = d.id;  -- the one writer moves the credit
            {_M71._EMIT_WRITER}
        END IF;
        RETURN 'resolved';
    END $$
"""


def _vocabularies(holds: str, commands: str) -> None:
    op.execute("ALTER TABLE public.donation_reversals DROP CONSTRAINT donation_reversals_hold_check, "
               f"ADD CONSTRAINT donation_reversals_hold_check CHECK (hold IN {holds})")
    op.execute("ALTER TABLE public.donation_credit_events DROP CONSTRAINT donation_credit_events_holds, "
               "ADD CONSTRAINT donation_credit_events_holds CHECK ("
               f"(hold_before IS NULL OR hold_before IN {holds}) AND (hold_after IS NULL OR hold_after IN {holds}))")
    op.execute("ALTER TABLE public.payment_accounting_runs DROP CONSTRAINT payment_accounting_runs_command_check, "
               f"ADD CONSTRAINT payment_accounting_runs_command_check CHECK (command IN {commands})")


# the bodies this revision replaces, as registered at head 0084 (app.payments.verify HEAD_DELTAS 0071 / 0076)
PINS_BEFORE = {"donation_accounting_core": "344c080272fd6ffda754413dcfc4579a",
               "stripe_webhook_receive": "b5b88f5c0f6383d63d0fef7ee7507d10",
               "payment_accounting_keep": "5a046a34f622f154a382a7a2506fc9fc",
               "payment_evidence_fp": "5b2e29e7a92e9074a40ea9559791b5d1",
               "payment_accounting_set_state": "168bbcbe25cb0a5fcc6f15bfd720dde1",
               "payment_accounting_state_guard": "d248d1851c140236c3035244075d191f",
               "payment_payout_block_rows": "7854f12f2ab207cfc243783977bd247e",  # 0084
               "payment_reversal_monitor": "3537378eae081b7cb8d7980de6fe9f55"}


def upgrade() -> None:
    checks = " OR ".join(f"(SELECT md5(prosrc) FROM pg_catalog.pg_proc WHERE proname = '{n}' "
                         f"AND pronamespace = 'public'::regnamespace) IS DISTINCT FROM '{m}'"
                         for n, m in PINS_BEFORE.items())
    op.execute(f"""
        DO $$
        BEGIN
            IF {checks} THEN
                RAISE EXCEPTION '0085 stopped: the core or the Stripe receive is not the body registered at 0084 '
                                '(another revision re-created it; render from that one)';
            END IF;
        END $$
    """)
    _vocabularies(HOLDS, COMMANDS)
    # OD-2: the Stripe mode (columns before the bodies that read them)
    op.execute("ALTER TABLE public.payment_accounting_state ADD COLUMN stripe_dispute_mode text NOT NULL "
               "DEFAULT 'hold' CONSTRAINT payment_accounting_state_stripe_mode CHECK (stripe_dispute_mode IN ('hold', 'apply'))")
    op.execute("ALTER TABLE public.payment_accounting_events "
               "ADD COLUMN from_stripe_mode text NOT NULL DEFAULT 'hold', "
               "ADD COLUMN to_stripe_mode text NOT NULL DEFAULT 'hold', "
               "ADD CONSTRAINT payment_accounting_events_stripe_modes CHECK "
               "(from_stripe_mode IN ('hold', 'apply') AND to_stripe_mode IN ('hold', 'apply')), "
               "DROP CONSTRAINT payment_accounting_events_moves, "
               "ADD CONSTRAINT payment_accounting_events_moves CHECK ((from_state, from_mode, from_stripe_mode) "
               "IS DISTINCT FROM (to_state, to_mode, to_stripe_mode))")
    op.execute(GUARD_NEW)
    op.execute(f"DROP FUNCTION {SET_STATE_OLD}")
    op.execute(SET_STATE_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION {SET_STATE} FROM {EVERYONE}")
    op.execute(FP_NEW)
    op.execute(KEEP_NEW)
    op.execute(CORE_NEW)
    op.execute(RESOLVE_BOTH_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION {RESOLVE_BOTH} FROM {EVERYONE}")
    op.execute(CHARGE_PARSE_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION {CHARGE_PARSE} FROM {EVERYONE}")
    op.execute(SNAPSHOTS_SQL)
    op.execute("CREATE INDEX stripe_charge_snapshots_payment_idx ON public.stripe_charge_snapshots (provider_payment_id)")
    for name, level, events in (("guard", "ROW", "UPDATE OR DELETE"), ("guard_truncate", "STATEMENT", "TRUNCATE")):
        op.execute(f"CREATE TRIGGER stripe_charge_snapshots_{name} BEFORE {events} ON public.stripe_charge_snapshots "
                   f"FOR EACH {level} EXECUTE FUNCTION public.payment_evidence_guard()")
    op.execute(f"REVOKE ALL ON public.stripe_charge_snapshots FROM {EVERYONE}")
    op.execute("GRANT SELECT ON public.stripe_charge_snapshots TO hyperchat_readonly")
    op.execute(RECEIVE_NEW)
    op.execute(BLOCK_ROWS_NEW)  # C1: after the snapshot table it reads
    op.execute(MONITOR_NEW)
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_proc
                       WHERE oid = '{RESOLVE_BOTH}'::regprocedure
                         AND (proowner <> 'hyperchat_owner'::regrole OR NOT prosecdef
                              OR NOT proconfig @> ARRAY['search_path=pg_catalog, public, pg_temp'])) THEN
                RAISE EXCEPTION '0085 stopped: resolve-both has the wrong owner, security or search path';
            END IF;
            IF has_function_privilege('hyperchat_app', '{RESOLVE_BOTH}', 'EXECUTE')
               OR has_function_privilege('hyperchat_ledger', '{RESOLVE_BOTH}', 'EXECUTE') THEN
                RAISE EXCEPTION '0085 stopped: a runtime role can execute resolve-both';
            END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.donation_reversals WHERE hold = 'H-BOTH')
               OR EXISTS (SELECT 1 FROM public.donation_credit_events
                          WHERE hold_before = 'H-BOTH' OR hold_after = 'H-BOTH')
               OR EXISTS (SELECT 1 FROM public.payment_accounting_runs WHERE command = 'resolve-both')
               OR EXISTS (SELECT 1 FROM public.stripe_charge_snapshots)
               OR EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.context ->> 'kind' IN ('payment_reconciliation_mismatch', 'payment_early_fraud_warning'))
               OR (SELECT stripe_dispute_mode <> 'hold' FROM public.payment_accounting_state)
               OR EXISTS (SELECT 1 FROM public.payment_accounting_events
                          WHERE (from_stripe_mode, to_stripe_mode) <> ('hold', 'hold')) THEN
                RAISE EXCEPTION 'downgrade of 0085 stopped: an H-BOTH hold, its history, a resolve-both run, a '
                                'charge snapshot or a Stripe mode change exists '
                                '(rollback of a deployed migration is a restore)';
            END IF;
        END $$
    """)
    op.execute(RECEIVE_BEFORE)
    op.execute(MONITOR_BEFORE)
    op.execute(BLOCK_ROWS_BEFORE)
    op.execute("DROP TABLE public.stripe_charge_snapshots")
    op.execute(f"DROP FUNCTION {CHARGE_PARSE}")
    op.execute(f"DROP FUNCTION {RESOLVE_BOTH}")
    op.execute(CORE_BEFORE)
    op.execute(KEEP_BEFORE)
    op.execute(FP_BEFORE)
    op.execute(f"DROP FUNCTION {SET_STATE}")
    op.execute(SET_STATE_BEFORE)
    op.execute(f"REVOKE ALL ON FUNCTION {SET_STATE_OLD} FROM {EVERYONE}")
    op.execute(GUARD_BEFORE)
    op.execute("ALTER TABLE public.payment_accounting_events DROP CONSTRAINT payment_accounting_events_moves, "
               "DROP CONSTRAINT payment_accounting_events_stripe_modes, "
               "DROP COLUMN from_stripe_mode, DROP COLUMN to_stripe_mode, "
               "ADD CONSTRAINT payment_accounting_events_moves CHECK ((from_state, from_mode) IS DISTINCT FROM "
               "(to_state, to_mode))")
    op.execute("ALTER TABLE public.payment_accounting_state DROP COLUMN stripe_dispute_mode")
    _vocabularies(HOLDS_BEFORE, COMMANDS_BEFORE)
