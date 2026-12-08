"""Stripe reversals C (W4): OD-11 (a) H-BOTH and the owner's resolve-both; OD-1 for Stripe in the core.

Revision ID: 0085  (reserved for W4 C by the coordinator, 2026-12-06; the final number is set at merge)
Revises: 0084

Owner approval: register Section 0 (OD-1, OD-11 (a)); W4 design D:\\tmp\\hyperchat-w4\\OD5-FAIL-CLOSED-DESIGN.md section 7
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

Downgrade refuses while any H-BOTH hold or history row, any resolve-both run or any charge snapshot exists; otherwise it restores 0071's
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
CORE_NEW = _once(CORE_BEFORE, f"IF p_hold IS NOT NULL AND p_hold NOT IN {HOLDS_BEFORE} THEN",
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

# shortcut: resolve-both applies a dispute amount, so it needs dispute mode apply (03 section 4.3); a per-provider
# Stripe mode (OD-2) would replace this one condition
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
        SELECT s.state, s.dispute_mode INTO v_state, v_mode FROM public.payment_accounting_state s FOR SHARE;  -- L-1
        IF v_state IS DISTINCT FROM 'active' THEN
            RAISE EXCEPTION 'resolve-both needs the accounting state active' {REFUSE};
        END IF;
        IF NOT ({RESOLVE_MODE}) THEN
            RAISE EXCEPTION 'resolve-both applies a dispute amount: dispute mode apply is required' {REFUSE};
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
               "stripe_webhook_receive": "b5b88f5c0f6383d63d0fef7ee7507d10"}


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
               OR EXISTS (SELECT 1 FROM public.stripe_charge_snapshots) THEN
                RAISE EXCEPTION 'downgrade of 0085 stopped: an H-BOTH hold, its history, a resolve-both run or a '
                                'charge snapshot exists '
                                '(rollback of a deployed migration is a restore)';
            END IF;
        END $$
    """)
    op.execute(RECEIVE_BEFORE)
    op.execute("DROP TABLE public.stripe_charge_snapshots")
    op.execute(f"DROP FUNCTION {CHARGE_PARSE}")
    op.execute(f"DROP FUNCTION {RESOLVE_BOTH}")
    op.execute(CORE_BEFORE)
    _vocabularies(HOLDS_BEFORE, COMMANDS_BEFORE)
