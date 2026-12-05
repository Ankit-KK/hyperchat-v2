"""Shared ledger W5: payout architecture, SHADOW ONLY: provider-specific eligibility and reserve rules (OD-L2), negative
carry-forward with a per-creator manual-review threshold (OD-L3), audited adjustments, fee waivers and write-offs
(L-ADJ-1, L-WAIVE-1), and the shadow payout-instruction record (owner approval 2026-12-05, register Section 0).

Revision ID: 0075  (allocated by the coordinator 2026-12-05; W1 moves to 0076)
Revises: 0074

NOTHING HERE PAYS, SETTLES OR CUTS OVER (P-8). The instruction state CHECK admits only 'draft' (approved, exported,
executed and failed do not exist), mode is 'shadow', the only executing role is the NOLOGIN hyperchat_ledger, and
no runtime role, route or step-up action is added. The four 0072 seams (ledger_holdback_apply, ledger_carry_forward,
ledger_adjustment_post, ledger_settlement_record) are not touched and keep refusing every call. Advances stay off.

Decisions (register Section 0.2) and where they live:
* OD-L2   no blanket holdback: ledger_payout_rules, per provider and effective-dated, is the data (payable,
          requires_funds_control, holdback_days, reserve_bp, reserve_days). No rule in force = not eligible. Seeds:
          razorpay payable with no holdback and no reserve (PROVISIONAL: the existing approved Supabase arrangement is
          unseen until G5; set it there as a new row); stripe NOT payable and requiring funds control (no funds-control
          evidence exists: fail-closed until controlled funds, settlement evidence and financial validation).
* OD-L3   ledger_review_thresholds (effective-dated, INR paise), seeded 500000 = INR 5,000 per creator. An outstanding
          negative balance strictly above it is 'manual_review', at or below it 'carried_forward'; the full amount is
          kept either way (not a cap, never written off). No threshold in force = manual review.
* write-off  only through ledger_shadow_adjustment_record, which only the database owner may execute (the operator
          acting on the owner's recorded approval: approval_ref is required), never above the outstanding balance.
* L-ADJ-1 / L-WAIVE-1  ledger_adjustments: append-only creator-level INR entries with evidence (reference and
          SHA-256) and the acting admin: 'adjustment' (signed; a deduction larger than the balance carries forward),
          'fee_waiver' (> 0, all waivers capped at the creator's net platform share minus net agency commission, so
          HyperChat's share never goes below the commission: L-AGENCY-1) and 'write_off' (> 0).
* OD-7    ledger_payout_shadow_build catches any evaluation error in a sub-block, so the evidence (a 'blocked' row)
          and a critical alert commit; every block reason prevents an instruction for that creator in that run.
* L-TDS-2 tds_inr_paise CHECK (= 0) on the instruction: preparation only, no TDS calculation.
* L-AGENCY-1  a creator whose snapshotted fee is above 11 % (1100 bp) is blocked ('fee_above_ceiling').

Objects (owner-owned; append-only through 0067's ledger_entries_append_only, unchanged; hyperchat_readonly SELECT):
* ledger_payout_rules, ledger_review_thresholds  owner INSERT only (configuration is data, audited by recorded_by).
* ledger_adjustments            written only inside ledger_shadow_adjustment_record (a transaction-local marker the
                                function sets, as 0067's rate store): the owner's direct INSERT is refused too.
* ledger_payout_instructions    one evaluation per creator and as_of: instructed | nothing_payable | carried_forward |
                                manual_review | blocked, with every figure and the rules in force (evidence).
* ledger_payout_instruction_voids  owner INSERT: a shadow period rollback; a voided instruction stops counting.
* ledger_payout_figures(streamer, as_of)  owner-only, one statement: per donation, eligible when its provider's rule
          in force at as_of is payable, needs no funds control and donations.created_at + holdback_days <= as_of;
          balance = eligible net creator share - reserve (reserve_bp of each eligible donation still inside
          holdback + reserve_days) + adjustments - earlier unvoided instructions. OD-4 (a): a donation with a PAY-15
          hold or an open dispute (F-OPEN) is not eligible; its net creator share is reported as held, and it
          counts again once the hold clears.
* ledger_payout_shadow_build(streamer, as_of)  SECURITY DEFINER, EXECUTE hyperchat_ledger only. Blocks the whole
          evaluation on: PAY-15 accounting not 'active', creator not 'active', an open KYC payout hold, a PAY-15
          reversal the ledger has not mirrored, a fee above 11 %, or any error. A block writes a 'blocked' row and,
          once per creator and reason per day, a critical system_alerts row of kind ledger_payout_blocked (0065's
          pattern: system_alert_record is untouched). A held amount (OD-4 (a)) does not block: the rest is evaluated
          and the same critical alert is raised with the reason pay15_hold.
* ledger_shadow_adjustment_record(...)  owner-only (see above).

Downgrade refuses while any adjustment, instruction, void or non-seed rule / threshold exists.
"""

from alembic import op

revision = "0075"
down_revision = "0074"
branch_labels = None
depends_on = None

EVERYONE = ("hyperchat_app, hyperchat_worker, hyperchat_auth, hyperchat_lifecycle, hyperchat_stepup, "
            "hyperchat_readonly, hyperchat_payrecovery, hyperchat_paymonitor, hyperchat_alertdelivery, "
            "hyperchat_rates, hyperchat_ledger, PUBLIC")
TABLES = ("ledger_payout_rules", "ledger_review_thresholds", "ledger_adjustments", "ledger_payout_instructions",
          "ledger_payout_instruction_voids")
FIGURES = "public.ledger_payout_figures(uuid, timestamp with time zone)"
BUILD = "public.ledger_payout_shadow_build(uuid, timestamp with time zone)"
ADJUST = "public.ledger_shadow_adjustment_record(uuid, text, bigint, text, text, text, uuid, text)"
GUARD = "public.ledger_adjustments_guard()"
FUNCTIONS = (FIGURES, BUILD, ADJUST, GUARD)
ADJUST_WRITER = "hyperchat.ledger_adjustment_writer"  # the transaction-local marker only the adjustment function sets
LOCK_SPACE = 1885436271  # pg_advisory_xact_lock(int, int) key space of payout evaluation (ASCII 'payo'); no other user
FEE_CEILING_BP = 1100  # L-AGENCY-1: the overall 11 % ceiling
ALERT_KIND = "ledger_payout_blocked"  # app.alerts.DB_ONLY_KINDS
SEED_RULE_REASON = {
    "razorpay": "seed 0075: provisional, no blanket holdback (OD-L2); set the approved arrangement at G5",
    "stripe": "seed 0075: not payable until controlled funds, settlement evidence and financial validation (OD-L2)",
}
SEED_THRESHOLD_REASON = "seed 0075: INR 5,000 per creator, provisional manual-review threshold (OD-L3)"
BLOCKS = ("accounting_not_active", "creator_not_active", "kyc_payout_hold", "ledger_behind", "fee_above_ceiling",
          "evaluation_failed")
HELD_REASON = "pay15_hold"  # OD-4 (a): an alert reason only; a held donation is withheld, never a whole-creator block

TABLES_SQL = f"""
    CREATE TABLE public.ledger_payout_rules (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        provider text NOT NULL CHECK (provider IN ('razorpay', 'stripe')),
        payable boolean NOT NULL,
        requires_funds_control boolean NOT NULL,
        holdback_days integer NOT NULL CHECK (holdback_days BETWEEN 0 AND 366),
        reserve_bp integer NOT NULL CHECK (reserve_bp BETWEEN 0 AND 10000),
        reserve_days integer NOT NULL CHECK (reserve_days BETWEEN 0 AND 366),
        effective_from timestamptz NOT NULL,
        reason text NOT NULL CHECK (char_length(reason) BETWEEN 10 AND 500 AND reason = btrim(reason)),
        recorded_by text NOT NULL DEFAULT session_user,
        recorded_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT ledger_payout_rules_once UNIQUE (provider, effective_from)
    );
    CREATE TABLE public.ledger_review_thresholds (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        threshold_inr_paise bigint NOT NULL CHECK (threshold_inr_paise >= 0),
        effective_from timestamptz NOT NULL UNIQUE,
        reason text NOT NULL CHECK (char_length(reason) BETWEEN 10 AND 500 AND reason = btrim(reason)),
        recorded_by text NOT NULL DEFAULT session_user,
        recorded_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE TABLE public.ledger_adjustments (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        streamer_id uuid NOT NULL REFERENCES public.streamers(id) ON DELETE RESTRICT,
        kind text NOT NULL CHECK (kind IN ('adjustment', 'fee_waiver', 'write_off')),
        amount_inr_paise bigint NOT NULL,
        reason text NOT NULL CHECK (char_length(reason) BETWEEN 10 AND 500 AND reason = btrim(reason)),
        evidence_ref text NOT NULL CHECK (char_length(evidence_ref) BETWEEN 1 AND 500),
        evidence_sha256 text NOT NULL CHECK (evidence_sha256 ~ '^[0-9a-f]{{64}}$'),
        actor_user_id uuid NOT NULL,  -- no FK: the audit keeps the admin's identity even if the account goes
        actor_email text NOT NULL CHECK (char_length(actor_email) BETWEEN 3 AND 320),
        approval_ref text CHECK (char_length(approval_ref) BETWEEN 1 AND 500),
        mode text NOT NULL DEFAULT 'shadow' CHECK (mode = 'shadow'),
        recorded_by text NOT NULL DEFAULT session_user,
        recorded_at timestamptz NOT NULL DEFAULT now(),
        txid bigint NOT NULL DEFAULT txid_current(),
        CONSTRAINT ledger_adjustments_sign CHECK (
            CASE kind WHEN 'adjustment' THEN amount_inr_paise <> 0 ELSE amount_inr_paise > 0 END),
        CONSTRAINT ledger_adjustments_write_off_approved CHECK ((kind = 'write_off') = (approval_ref IS NOT NULL))
    );
    CREATE TABLE public.ledger_payout_instructions (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        streamer_id uuid NOT NULL REFERENCES public.streamers(id) ON DELETE RESTRICT,
        as_of timestamptz NOT NULL,
        outcome text NOT NULL CHECK (outcome IN ('instructed', 'nothing_payable', 'carried_forward', 'manual_review',
                                                 'blocked')),
        state text NOT NULL DEFAULT 'draft' CHECK (state = 'draft'),  -- P-8: nothing is approved, exported or executed
        mode text NOT NULL DEFAULT 'shadow' CHECK (mode = 'shadow'),
        currency character(3) NOT NULL DEFAULT 'INR' CHECK (currency = 'INR'),
        amount_inr_paise bigint NOT NULL DEFAULT 0 CHECK (amount_inr_paise >= 0),
        eligible_net_inr_paise bigint,
        reserved_inr_paise bigint,
        held_inr_paise bigint,  -- OD-4 (a): withheld for a PAY-15 hold or an open dispute; outside the balance
        adjustments_inr_paise bigint,
        instructed_before_inr_paise bigint,
        balance_inr_paise bigint,
        carried_forward_inr_paise bigint NOT NULL DEFAULT 0 CHECK (carried_forward_inr_paise >= 0),
        tds_inr_paise bigint NOT NULL DEFAULT 0 CHECK (tds_inr_paise = 0),  -- L-TDS-2: preparation only
        review_threshold_inr_paise bigint,
        rules jsonb,
        block_reason text CHECK (block_reason IN ({", ".join(f"'{b}'" for b in BLOCKS)})),
        block_detail text CHECK (char_length(block_detail) BETWEEN 1 AND 200),
        recorded_by text NOT NULL DEFAULT session_user,
        recorded_at timestamptz NOT NULL DEFAULT now(),
        txid bigint NOT NULL DEFAULT txid_current(),
        CONSTRAINT ledger_payout_instructions_blocked CHECK (
            (outcome = 'blocked') = (block_reason IS NOT NULL)
            AND (outcome = 'blocked') = (balance_inr_paise IS NULL)
            AND (block_detail IS NULL OR outcome = 'blocked')),
        -- the outcome is the balance's sign; the full negative balance is carried, never capped
        CONSTRAINT ledger_payout_instructions_figures CHECK (
            outcome = 'blocked'
            OR (eligible_net_inr_paise IS NOT NULL AND reserved_inr_paise IS NOT NULL
                AND held_inr_paise IS NOT NULL AND held_inr_paise >= 0
                AND adjustments_inr_paise IS NOT NULL AND instructed_before_inr_paise IS NOT NULL
                AND balance_inr_paise = eligible_net_inr_paise - reserved_inr_paise + adjustments_inr_paise
                                        - instructed_before_inr_paise
                AND amount_inr_paise = GREATEST(balance_inr_paise, 0)
                AND carried_forward_inr_paise = GREATEST(-balance_inr_paise, 0)
                AND (outcome = 'instructed') = (balance_inr_paise > 0)
                AND (outcome = 'nothing_payable') = (balance_inr_paise = 0)
                AND (outcome IN ('carried_forward', 'manual_review')) = (balance_inr_paise < 0))),
        CONSTRAINT ledger_payout_instructions_paid_nothing CHECK (outcome <> 'blocked' OR amount_inr_paise = 0)
    );
    -- one evaluation per creator and period; a blocked attempt may repeat (each keeps its evidence)
    CREATE UNIQUE INDEX ledger_payout_instructions_once ON public.ledger_payout_instructions (streamer_id, as_of)
        WHERE outcome <> 'blocked';
    CREATE TABLE public.ledger_payout_instruction_voids (
        instruction_id bigint PRIMARY KEY REFERENCES public.ledger_payout_instructions(id) ON DELETE RESTRICT,
        reason text NOT NULL CHECK (char_length(reason) BETWEEN 10 AND 500 AND reason = btrim(reason)),
        recorded_by text NOT NULL DEFAULT session_user,
        recorded_at timestamptz NOT NULL DEFAULT now()
    )
"""

SEED_SQL = f"""
    INSERT INTO public.ledger_payout_rules (provider, payable, requires_funds_control, holdback_days, reserve_bp,
            reserve_days, effective_from, reason, recorded_by)
        VALUES ('razorpay', true, false, 0, 0, 0, '-infinity', '{SEED_RULE_REASON["razorpay"]}', 'migration 0075'),
               ('stripe', false, true, 0, 0, 0, '-infinity', '{SEED_RULE_REASON["stripe"]}', 'migration 0075');
    INSERT INTO public.ledger_review_thresholds (threshold_inr_paise, effective_from, reason, recorded_by)
        VALUES (500000, '-infinity', '{SEED_THRESHOLD_REASON}', 'migration 0075')
"""

GUARD_SQL = f"""
    CREATE FUNCTION public.ledger_adjustments_guard() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        -- L-ADJ-1: only the audited function writes an adjustment (its transaction-local marker), the owner too
        IF current_setting('{ADJUST_WRITER}', true) IS DISTINCT FROM 'ledger_shadow_adjustment_record' THEN
            RAISE EXCEPTION 'a ledger adjustment is recorded only through ledger_shadow_adjustment_record'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END $$
"""

# One statement, one snapshot. shortcut: scans the creator's ledger rows per call (no streamer index on
# ledger_entries); fine at shadow volume, an index when payouts run at launch volume.
FIGURES_SQL = """
    CREATE FUNCTION public.ledger_payout_figures(p_streamer uuid, p_as_of timestamptz)
    RETURNS TABLE (o_eligible_net bigint, o_reserved bigint, o_adjustments bigint, o_instructed_before bigint,
                   o_balance bigint, o_retained_platform bigint, o_waived bigint, o_max_fee_bp integer, o_rules jsonb,
                   o_held bigint)
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        WITH rules AS (
            SELECT DISTINCT ON (r.provider) r.id, r.provider, r.payable, r.requires_funds_control, r.holdback_days,
                   r.reserve_bp, r.reserve_days
            FROM public.ledger_payout_rules r WHERE r.effective_from <= p_as_of
            ORDER BY r.provider, r.effective_from DESC, r.id DESC),
        d AS (
            -- a component_reversal row holds the reversed amount (0067): net = recognized - reversed
            SELECT l.donation_id, min(l.provider) AS provider, max(l.fee_bp) AS fee_bp,
                   COALESCE(sum(CASE WHEN l.entry_kind = 'component_reversal' THEN -l.amount_inr_paise
                                     ELSE l.amount_inr_paise END) FILTER (WHERE l.component = 'creator'), 0)::bigint
                       AS creator,
                   COALESCE(sum(CASE WHEN l.entry_kind = 'component_reversal' THEN -l.amount_inr_paise
                                     ELSE l.amount_inr_paise END * CASE l.component WHEN 'platform' THEN 1 ELSE -1 END)
                            FILTER (WHERE l.component IN ('platform', 'commission')), 0)::bigint AS retained
            FROM public.ledger_entries l
            WHERE l.streamer_id = p_streamer AND l.posted_at <= p_as_of
            GROUP BY l.donation_id
            HAVING count(*) FILTER (WHERE l.entry_kind = 'gross_recognized') = 1),
        b AS (
            SELECT d.creator, d.retained, d.fee_bp,
                   COALESCE(r.payable AND NOT r.requires_funds_control
                            AND x.created_at + make_interval(days => r.holdback_days) <= p_as_of, false) AS due,
                   -- OD-4 (a): a PAY-15 hold or an open dispute withholds this donation only
                   EXISTS (SELECT 1 FROM public.donation_reversals pr WHERE pr.donation_id = d.donation_id
                           AND (pr.hold IS NOT NULL OR 'F-OPEN' = ANY (pr.flags))) AS held,
                   COALESCE(x.created_at + make_interval(days => r.holdback_days + r.reserve_days) > p_as_of
                            AND r.reserve_bp > 0, false) AS reserving,
                   r.reserve_bp
            FROM d JOIN public.donations x ON x.id = d.donation_id
            LEFT JOIN rules r ON r.provider = d.provider),
        e AS (SELECT b.*, b.due AND NOT b.held AS eligible FROM b),
        f AS (
            SELECT COALESCE(sum(e.creator) FILTER (WHERE e.eligible), 0)::bigint AS eligible_net,
                   -- the ledger's own half-away-from-zero rounding; CASE, not FILTER: never called without a rule
                   COALESCE(sum(CASE WHEN e.eligible AND e.reserving THEN public.ledger_rule_tds(e.creator, e.reserve_bp)
                                     ELSE 0 END), 0)::bigint AS reserved,
                   COALESCE(sum(e.retained), 0)::bigint AS retained, max(e.fee_bp) AS max_fee,
                   COALESCE(sum(e.creator) FILTER (WHERE e.due AND e.held), 0)::bigint AS held
            FROM e),
        a AS (
            SELECT COALESCE(sum(j.amount_inr_paise), 0)::bigint AS adjustments,
                   COALESCE(sum(j.amount_inr_paise) FILTER (WHERE j.kind = 'fee_waiver'), 0)::bigint AS waived
            FROM public.ledger_adjustments j WHERE j.streamer_id = p_streamer AND j.recorded_at <= p_as_of),
        i AS (
            SELECT COALESCE(sum(p.amount_inr_paise), 0)::bigint AS instructed
            FROM public.ledger_payout_instructions p
            WHERE p.streamer_id = p_streamer AND p.outcome = 'instructed' AND p.as_of < p_as_of
              AND NOT EXISTS (SELECT 1 FROM public.ledger_payout_instruction_voids v WHERE v.instruction_id = p.id))
        SELECT f.eligible_net, f.reserved, a.adjustments, i.instructed,
               f.eligible_net - f.reserved + a.adjustments - i.instructed, f.retained, a.waived, f.max_fee,
               (SELECT COALESCE(jsonb_object_agg(r.provider, r.id), '{}'::jsonb) FROM rules r), f.held
        FROM f, a, i
    $$
"""

BUILD_SQL = f"""
    CREATE FUNCTION public.ledger_payout_shadow_build(p_streamer uuid, p_as_of timestamptz)
    RETURNS TABLE (o_outcome text, o_instruction_id bigint)
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        v_status text;
        v_user uuid;
        f record;
        t record;
        v_block text;
        v_detail text;
        v_outcome text;
        v_id bigint;
        v_held bigint := 0;
    BEGIN
        IF p_streamer IS NULL OR p_as_of IS NULL OR p_as_of > now() THEN
            RAISE EXCEPTION 'a creator and an as_of not in the future are required' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        SELECT s.status, s.user_id INTO v_status, v_user FROM public.streamers s WHERE s.id = p_streamer;
        IF NOT FOUND THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::bigint; RETURN;
        END IF;
        PERFORM pg_advisory_xact_lock({LOCK_SPACE}, hashtext(p_streamer::text));  -- one evaluation per creator at a time
        IF EXISTS (SELECT 1 FROM public.ledger_payout_instructions p
                   WHERE p.streamer_id = p_streamer AND p.outcome <> 'blocked' AND p.as_of >= p_as_of) THEN
            RETURN QUERY SELECT 'not_after_latest'::text, NULL::bigint; RETURN;  -- periods only move forward
        END IF;
        BEGIN  -- OD-7: an error here is caught, so the blocked evidence and the alert below still commit
            IF (SELECT a.state FROM public.payment_accounting_state a) IS DISTINCT FROM 'active' THEN
                v_block := 'accounting_not_active';  -- reversals are unknown while PAY-15 accounting is off or frozen
            ELSIF v_status <> 'active' THEN
                v_block := 'creator_not_active';
            ELSIF EXISTS (SELECT 1 FROM public.kyc_payout_holds h WHERE h.user_id = v_user AND h.cleared_at IS NULL) THEN
                v_block := 'kyc_payout_hold';
            ELSIF EXISTS (
                    SELECT 1 FROM public.donations x
                    JOIN LATERAL (SELECT ce.reversed_after_paise FROM public.donation_credit_events ce
                                  WHERE ce.donation_id = x.id AND ce.reversed_after_paise IS NOT NULL
                                  ORDER BY ce.id DESC LIMIT 1) e ON true
                    WHERE x.streamer_id = p_streamer
                      AND EXISTS (SELECT 1 FROM public.ledger_entries g WHERE g.donation_id = x.id
                                  AND g.entry_kind = 'gross_recognized')
                      AND LEAST(GREATEST(e.reversed_after_paise, 0), (x.amount * 100)::bigint) <> (
                          SELECT COALESCE(sum(l.amount_minor), 0) FROM public.ledger_entries l
                          WHERE l.donation_id = x.id AND l.entry_kind = 'component_reversal'
                            AND l.component = 'gross')) THEN
                v_block := 'ledger_behind';  -- a PAY-15 reversal not yet posted: the creator's figure would be too high
            ELSE
                SELECT * INTO f FROM public.ledger_payout_figures(p_streamer, p_as_of);
                v_held := f.o_held;
                IF f.o_max_fee_bp > {FEE_CEILING_BP} THEN
                    v_block := 'fee_above_ceiling';  -- L-AGENCY-1: the 11 % hard ceiling
                ELSE
                    SELECT r.threshold_inr_paise INTO t FROM public.ledger_review_thresholds r
                        WHERE r.effective_from <= p_as_of ORDER BY r.effective_from DESC, r.id DESC LIMIT 1;
                    v_outcome := CASE WHEN f.o_balance > 0 THEN 'instructed'
                                      WHEN f.o_balance = 0 THEN 'nothing_payable'
                                      -- OD-L3: review strictly above the threshold; none in force = review
                                      WHEN t.threshold_inr_paise IS NULL OR -f.o_balance > t.threshold_inr_paise
                                          THEN 'manual_review'
                                      ELSE 'carried_forward' END;
                    INSERT INTO public.ledger_payout_instructions (streamer_id, as_of, outcome, amount_inr_paise,
                            eligible_net_inr_paise, reserved_inr_paise, held_inr_paise, adjustments_inr_paise,
                            instructed_before_inr_paise, balance_inr_paise, carried_forward_inr_paise,
                            review_threshold_inr_paise, rules)
                        VALUES (p_streamer, p_as_of, v_outcome, GREATEST(f.o_balance, 0), f.o_eligible_net,
                                f.o_reserved, f.o_held, f.o_adjustments, f.o_instructed_before, f.o_balance,
                                GREATEST(-f.o_balance, 0), t.threshold_inr_paise, f.o_rules)
                        RETURNING id INTO v_id;
                END IF;
            END IF;
        EXCEPTION WHEN OTHERS THEN
            v_block := 'evaluation_failed';
            v_detail := SQLSTATE;
        END;
        IF v_block IS NULL AND v_held > 0 THEN
            v_block := '{HELD_REASON}';  -- OD-4 (a): instructed without the held amount, which stays visible
        ELSIF v_block IS NULL THEN
            RETURN QUERY SELECT v_outcome, v_id; RETURN;
        ELSE
            INSERT INTO public.ledger_payout_instructions (streamer_id, as_of, outcome, block_reason, block_detail)
                VALUES (p_streamer, p_as_of, 'blocked', v_block, v_detail) RETURNING id INTO v_id;
            v_outcome := 'blocked';
        END IF;
        IF NOT EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.context ->> 'kind' = '{ALERT_KIND}'
                       AND a.context ->> 'streamer_id' = p_streamer::text AND a.message = v_block
                       AND a.created_at > now() - interval '1 day') THEN  -- once per creator and reason per day
            INSERT INTO public.system_alerts (source, severity, message, context)
                VALUES ('ledger', 'critical', v_block,
                        jsonb_strip_nulls(jsonb_build_object('kind', '{ALERT_KIND}', 'streamer_id', p_streamer::text,
                                                             'instruction_id', v_id::text, 'detail', v_detail,
                                                             'held_inr_paise', NULLIF(v_held, 0)::text)));
        END IF;
        RETURN QUERY SELECT v_outcome, v_id;
    END $$
"""

ADJUST_SQL = f"""
    CREATE FUNCTION public.ledger_shadow_adjustment_record(p_streamer uuid, p_kind text, p_amount_inr_paise bigint,
            p_reason text, p_evidence_ref text, p_evidence_sha256 text, p_actor uuid, p_approval_ref text)
    RETURNS TABLE (o_result text, o_adjustment_id bigint)
    LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        v_email text;
        v_reason text := btrim(p_reason);
        f record;
        v_id bigint;
    BEGIN
        SELECT u.email::text INTO v_email FROM public.users u WHERE u.id = p_actor AND u.role = 'admin' AND u.is_active;
        IF NOT FOUND THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::bigint; RETURN;
        END IF;
        IF p_kind IS NULL OR p_kind NOT IN ('adjustment', 'fee_waiver', 'write_off') OR p_amount_inr_paise IS NULL
           OR p_amount_inr_paise = 0 OR (p_kind <> 'adjustment' AND p_amount_inr_paise < 0) THEN
            RETURN QUERY SELECT 'invalid_amount'::text, NULL::bigint; RETURN;
        END IF;
        IF v_reason IS NULL OR char_length(v_reason) NOT BETWEEN 10 AND 500 THEN
            RETURN QUERY SELECT 'reason_required'::text, NULL::bigint; RETURN;
        END IF;
        IF COALESCE(char_length(p_evidence_ref), 0) NOT BETWEEN 1 AND 500
           OR COALESCE(p_evidence_sha256, '') !~ '^[0-9a-f]{{64}}$' THEN
            RETURN QUERY SELECT 'evidence_required'::text, NULL::bigint; RETURN;
        END IF;
        IF (p_kind = 'write_off') <> (COALESCE(char_length(p_approval_ref), 0) BETWEEN 1 AND 500) THEN
            RETURN QUERY SELECT 'approval_required'::text, NULL::bigint; RETURN;  -- only a write-off carries one
        END IF;
        IF NOT EXISTS (SELECT 1 FROM public.streamers s WHERE s.id = p_streamer) THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::bigint; RETURN;
        END IF;
        PERFORM pg_advisory_xact_lock({LOCK_SPACE}, hashtext(p_streamer::text));  -- serialised with the evaluation
        SELECT * INTO f FROM public.ledger_payout_figures(p_streamer, now());
        IF p_kind = 'write_off' AND p_amount_inr_paise > GREATEST(-f.o_balance, 0) THEN
            RETURN QUERY SELECT 'above_outstanding'::text, NULL::bigint; RETURN;  -- OD-L3: only an outstanding balance
        END IF;
        IF p_kind = 'fee_waiver' AND f.o_waived + p_amount_inr_paise > f.o_retained_platform THEN
            RETURN QUERY SELECT 'above_platform_share'::text, NULL::bigint; RETURN;  -- never below the commission
        END IF;
        PERFORM set_config('{ADJUST_WRITER}', 'ledger_shadow_adjustment_record', true);
        INSERT INTO public.ledger_adjustments (streamer_id, kind, amount_inr_paise, reason, evidence_ref,
                evidence_sha256, actor_user_id, actor_email, approval_ref)
            VALUES (p_streamer, p_kind, p_amount_inr_paise, v_reason, p_evidence_ref, p_evidence_sha256, p_actor,
                    v_email, CASE WHEN p_kind = 'write_off' THEN p_approval_ref END)
            RETURNING id INTO v_id;
        PERFORM set_config('{ADJUST_WRITER}', '', true);
        RETURN QUERY SELECT 'recorded'::text, v_id;
    END $$
"""

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE
        g text;
        p text;
        f text;
        t text;
        bad text[] := '{{}}';
    BEGIN
        FOREACH g IN ARRAY ARRAY['hyperchat_app', 'hyperchat_worker', 'hyperchat_auth', 'hyperchat_lifecycle',
                                 'hyperchat_stepup', 'hyperchat_readonly', 'hyperchat_payrecovery',
                                 'hyperchat_paymonitor', 'hyperchat_alertdelivery', 'hyperchat_rates', 'hyperchat_ledger',
                                 'public'] LOOP
            FOREACH t IN ARRAY ARRAY[{", ".join(f"'{t}'" for t in TABLES)}] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                    IF has_table_privilege(g, 'public.' || t, p) <> (g = 'hyperchat_readonly' AND p = 'SELECT') THEN
                        bad := bad || format('%s %s on %s', g, p, t);
                    END IF;
                END LOOP;
                IF t <> 'ledger_payout_instruction_voids'
                   AND (has_sequence_privilege(g, 'public.' || t || '_id_seq', 'USAGE')
                        OR has_sequence_privilege(g, 'public.' || t || '_id_seq', 'UPDATE')) THEN
                    bad := bad || format('%s on %s_id_seq', g, t);
                END IF;
            END LOOP;
            FOREACH f IN ARRAY ARRAY['{FIGURES}', '{BUILD}', '{ADJUST}', '{GUARD}'] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = 'hyperchat_ledger' AND f = '{BUILD}') THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION 'ledger payout migration stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    op.execute(TABLES_SQL)
    op.execute(SEED_SQL)
    op.execute(GUARD_SQL)
    for table in TABLES:  # append-only for every role, the owner too (0067's guard, unchanged)
        op.execute(f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON public.{table} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {table}_append_only_truncate BEFORE TRUNCATE ON public.{table} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute("CREATE TRIGGER ledger_adjustments_guard BEFORE INSERT ON public.ledger_adjustments "
               "FOR EACH ROW EXECUTE FUNCTION public.ledger_adjustments_guard()")
    for sql in (FIGURES_SQL, BUILD_SQL, ADJUST_SQL):
        op.execute(sql)
    # privileges: 0007's default privileges gave the runtime roles DML (and the sequences); revoke, then grant exactly
    for table in TABLES:
        op.execute(f"REVOKE ALL ON public.{table} FROM {EVERYONE}")
        op.execute(f"GRANT SELECT ON public.{table} TO hyperchat_readonly")
    for table in ("ledger_payout_rules", "ledger_review_thresholds", "ledger_adjustments",
                  "ledger_payout_instructions"):
        op.execute(f"REVOKE ALL ON SEQUENCE public.{table}_id_seq FROM {EVERYONE}")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(FUNCTIONS)} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {BUILD} TO hyperchat_ledger")  # NOLOGIN: nothing runs it live
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    seeds = ", ".join(f"'{r}'" for r in (*SEED_RULE_REASON.values(), SEED_THRESHOLD_REASON))
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.ledger_adjustments) OR EXISTS (SELECT 1 FROM public.ledger_payout_instructions)
               OR EXISTS (SELECT 1 FROM public.ledger_payout_instruction_voids)
               OR EXISTS (SELECT 1 FROM public.ledger_payout_rules WHERE reason NOT IN ({seeds}))
               OR EXISTS (SELECT 1 FROM public.ledger_review_thresholds WHERE reason NOT IN ({seeds})) THEN
                RAISE EXCEPTION 'downgrade of 0075 stopped: payout rules, thresholds, adjustments or shadow instructions '
                                'exist (rollback of a deployed ledger is a restore)';
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {BUILD}, {ADJUST}, {FIGURES}")
    op.execute("DROP TABLE public.ledger_payout_instruction_voids, public.ledger_payout_instructions, "
               "public.ledger_adjustments, public.ledger_review_thresholds, public.ledger_payout_rules")
    op.execute(f"DROP FUNCTION {GUARD}")
