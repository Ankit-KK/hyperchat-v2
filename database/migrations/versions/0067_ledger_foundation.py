"""Shared earnings ledger L1: Razorpay-only shadow postings, OD-L1 rule, L-FEE-1 creator rates (owner 2026-12-02..04).

Revision ID: 0067
Revises: 0064

0067 is granted provisionally by the coordinator (MIGRATION-QUEUE): this merges strictly after 0065 and 0066.
down_revision is main's head at each rebase (0064 now; 0066 does not exist on main yet, and a revision chain to it
would not resolve).

Owner (2026-12-02): "begin the provider-neutral foundation in Razorpay-only shadow mode. No authoritative postings or
payout execution." Owner (2026-12-03, OD-L1, PDP v1.2 Amendment A1): the V1-equivalent per-donation rule in exact
integer minor units with deterministic half-away-from-zero rounding; default platform fee 11 % of gross; snapshotted
per-creator fee and TDS rates, never applied retroactively; cumulative reversals, a full refund reversing every
component; waivers and adjustments separate from donation entries; shadow-only and Razorpay-only. Owner (2026-12-04,
L-FEE-1, PDP v1.2 Amendment A2): only authorized administrators set a creator's rate, never the creator or a linked
account (enforced in the database); effective-dated and prospective only; an immutable audit record of the previous
rate, the new rate, the admin, the reason and the effective time; refunds reverse the original snapshot.

Design: 02-SHARED-LEDGER (29 November) as refreshed by GP v1.2 Phase 0 07 (a real scoped verifier delta; definers
with search_path = pg_catalog, pg_temp). New objects only: nothing of PAY-15 is created, replaced, locked or granted.

* THE RULE (OD-L1)      ledger_rule_creator(gross, fee_bp, tds_bp) = round_half_away_from_zero(gross * (10000 -
                        fee_bp - tds_bp) / 10000) and ledger_rule_tds(gross, tds_bp) = round_half_away_from_zero(gross
                        * tds_bp / 10000), in exact integer arithmetic (div() on non-negative numerators); the platform
                        gets the remainder, gross - creator - tds. These two pinned functions are the only place money
                        is rounded. The rule applies separately to the payment currency's minor units and to the INR
                        paise of amount_inr (PAY-15's checkout-time conversion at the snapshotted ECB rate): V1's
                        currency-first rounding followed by conversion is NOT reproduced for foreign donations.
* REVERSALS             cumulative: for PAY-15's cumulative reversal R, each component's remaining entitlement is the
                        rule applied to (gross - R) at the donation's snapshotted rates, and its cumulative reversal is
                        its original minus that remainder. R = gross reverses every component exactly; no second
                        rounding rule exists. INR uses PAY-15's own reversed figure (app.payments.figures.REVERSED_INR).
                        With TDS = 0 every allocation and every reversal stays inside its slice (proved exhaustively
                        for small amounts in the tests); with TDS > 0 the complement can leave a slice, so the writer
                        refuses that posting ('refused_rule_bounds', nothing written) until the owner decides the
                        TDS reversal rule (L-TDS-1). TDS is 0 for every creator by default.
* ledger_creator_rates  the rate store AND its audit log (L-FEE-1): one append-only row per change (every role, the
                        owner too), holding the new rate, the previous rate in force at that moment (its row id, or
                        NULL with the 1100 / 0 default), the admin's id and email as they were, the reason, the
                        effective time and the claimed step-up grant (NULL on draft's legacy path). No role is granted
                        INSERT, and a guard admits an insert only from inside ledger_creator_rate_set (a transaction-
                        local marker the definer sets), never with an effective_from before now, and only after the
                        creator's newest rate (a schedule is never rewritten): the owner's direct INSERT is refused too.
                        Shipped EMPTY, no V1 rate migrated (L-FEE-2): every donation snapshots fee_bp 1100, tds_bp 0
                        until an admin sets a rate. The rate in force is the newest row with effective_from <=
                        donations.created_at (checkout time, never posting time; the guard makes every new rate start
                        after now, so it never reaches an existing donation).
* ledger_creator_rate_set(streamer, fee_bp, effective_from, reason, actor)
                        SECURITY DEFINER, EXECUTE hyperchat_app only (an admin route; none is bound yet). An active
                        admin (users.role = 'admin', is_active) or 'not_authorized': a creator owner, a linked or any
                        other account, an inactive admin. fee_bp 0..10000; TDS is written as 0 (L-TDS-1 open); a reason
                        of 10-500 characters; effective_from NULL (now) or not in the past. Then the step-up action
                        creator.fee_rate.set on target creator:<id> with params {fee_bp, effective_from (UTC ISO or
                        null), reason} claimed at this write (the action CHECK widened as 0062-0064 did; required once
                        stepup_enforcement is active), then one row. Serialised per creator on an advisory lock.
* ledger_entries        append-only (every role, the owner too). Per donation: gross_recognized, platform_allocation,
                        creator_entitlement and tds_withheld (posted even at 0), each carrying the snapshot (fee_bp,
                        tds_bp, rate_id; NULL rate_id = the default); then component_reversal rows (gross, creator,
                        tds, platform) per PAY-15 reversal change. source_version: 0 for recognition, else the
                        donation_credit_events id it mirrors (every change of applied_reversed_paise writes one in the
                        same transaction, and PAY-15 locks the donation, so per donation the ids rise in commit order).
                        CHECKs: mode = 'shadow', provider = 'razorpay', account = 'primary'. Agency commission rows are
                        designed in (agreement_id, rate_bp) but no writer posts them (Partner, G8). No payout, waiver
                        or adjustment kind exists (L-WAIVE-1, L-ADJ-1: a later migration, separate entries). No FK to
                        donations, deliberately: an FK insert takes FOR KEY SHARE on the donation, which conflicts with
                        PAY-15 core's FOR UPDATE; the L4 check proves every row's donation exists and matches.
* ledger_post_donation(donation)
                        SECURITY DEFINER, EXECUTE hyperchat_ledger only. Reads PAY-15's settled state in ONE statement
                        (the donation, its newest donation_credit_events row carrying the cumulative reversal, and the
                        donation_reversals hold) and takes no PAY-15 lock: no FOR UPDATE / SHARE, no write to any
                        PAY-15 table. Serialises per donation on a transaction advisory lock in its own key space.
                        Imported donations are never posted (L6, PAY15-D8); Stripe, unpaid and ambiguous ones are out
                        of scope. Nothing new is posted while PAY-15 holds the donation. Returns what it did.
* ledger_post_pending(max)
                        SECURITY DEFINER, EXECUTE hyperchat_ledger only: walks the donations not yet recognized or
                        whose unheld PAY-15 reversal differs from the ledger's (oldest first) and stops after max
                        postings; a refused donation is skipped, never retried in a loop.
* hyperchat_ledger      (deploy/postgres/roles.sql) NOLOGIN, NOINHERIT: in shadow mode nothing logs in as it (a later,
                        deploy-scoped item gives a real poster process LOGIN, its OS user and pg_ident). EXECUTE on the
                        two writers and USAGE on schema public; no table access, no membership either way.
                        hyperchat_readonly may SELECT both tables (the L1-L6 checker); no other role, and no
                        creator-facing role, holds anything (CR-02: gross only on creator surfaces).

A self-check refuses unless the grants are exactly that and the rates table is empty. Downgrade refuses while any
ledger entry or rate row exists.
"""

from alembic import op

revision = "0067"
down_revision = "0064"
branch_labels = None
depends_on = None

EVERYONE = ("hyperchat_app, hyperchat_worker, hyperchat_auth, hyperchat_lifecycle, hyperchat_stepup, "
            "hyperchat_readonly, hyperchat_payrecovery, hyperchat_paymonitor, hyperchat_alertdelivery, "
            "hyperchat_ledger, PUBLIC")
POST = "public.ledger_post_donation(uuid)"
PENDING = "public.ledger_post_pending(integer)"
RULES = ("public.ledger_rule_creator(bigint, integer, integer)", "public.ledger_rule_tds(bigint, integer)")
GUARD = "public.ledger_entries_append_only()"
RATE_GUARD = "public.ledger_creator_rates_guard()"
SET_RATE = "public.ledger_creator_rate_set(uuid, integer, timestamp with time zone, text, uuid)"
RATE_ACTION = "creator.fee_rate.set"  # app.stepup.canonical.ACTIONS
RATE_WRITER = "hyperchat.ledger_rate_writer"  # the transaction-local marker only ledger_creator_rate_set sets
TABLES = ("ledger_entries", "ledger_creator_rates")
DEFAULT_FEE_BP, DEFAULT_TDS_BP = 1100, 0  # OD-L1: the default platform fee stays 11 % of gross; TDS 0 (L-TDS-1 open)
LOCK_SPACE = 1818582885  # pg_advisory_xact_lock(int, int) key space of the ledger poster (ASCII 'ledg'); no other user


def _previous_actions() -> tuple:
    """The step-up action list of the newest earlier migration that defines one (0064 today), whatever the chain."""
    import importlib.util
    import pathlib
    here = pathlib.Path(__file__)
    for path in sorted(here.parent.glob("[0-9]*_*.py"), reverse=True):
        if path.name[:4] >= revision[:4] or "ACTIONS = " not in path.read_text(encoding="utf-8"):
            continue
        spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.name[:4]}_for_{revision}", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return tuple(module.ACTIONS)
    raise RuntimeError("no earlier step-up action list")


OLD_ACTIONS = _previous_actions()
ACTIONS = OLD_ACTIONS + (RATE_ACTION,)


def _action_check(actions, valid: bool = True) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    quoted = ", ".join(f"'{a}'" for a in actions)
    op.execute(f"ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({quoted})){'' if valid else ' NOT VALID'}")

RATES_SQL = """
    CREATE TABLE public.ledger_creator_rates (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        streamer_id uuid NOT NULL REFERENCES public.streamers(id) ON DELETE RESTRICT,
        fee_bp integer NOT NULL CHECK (fee_bp BETWEEN 0 AND 10000),
        tds_bp integer NOT NULL CHECK (tds_bp BETWEEN 0 AND 10000),
        effective_from timestamptz NOT NULL,
        previous_rate_id bigint REFERENCES public.ledger_creator_rates(id) ON DELETE RESTRICT,
        previous_fee_bp integer NOT NULL CHECK (previous_fee_bp BETWEEN 0 AND 10000),
        previous_tds_bp integer NOT NULL CHECK (previous_tds_bp BETWEEN 0 AND 10000),
        actor_user_id uuid NOT NULL,  -- no FK: the audit keeps the admin's identity even if the account goes
        actor_email text NOT NULL CHECK (char_length(actor_email) BETWEEN 3 AND 320),
        reason text NOT NULL CHECK (char_length(reason) BETWEEN 10 AND 500 AND reason = btrim(reason)),
        stepup_grant_id uuid,  -- the claimed step-up grant; NULL only on draft enforcement's legacy path
        recorded_by text NOT NULL DEFAULT session_user,
        recorded_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT ledger_creator_rates_total CHECK (fee_bp + tds_bp <= 10000),
        CONSTRAINT ledger_creator_rates_changes CHECK ((fee_bp, tds_bp) IS DISTINCT FROM (previous_fee_bp, previous_tds_bp)),
        CONSTRAINT ledger_creator_rates_once UNIQUE (streamer_id, effective_from)
    )
"""

TABLE_SQL = """
    CREATE TABLE public.ledger_entries (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        donation_id uuid NOT NULL,
        streamer_id uuid NOT NULL,
        entry_kind text NOT NULL CHECK (entry_kind IN ('gross_recognized', 'platform_allocation', 'creator_entitlement',
                                                       'tds_withheld', 'agency_commission_accrued',
                                                       'component_reversal')),
        component text NOT NULL CHECK (component IN ('gross', 'platform', 'creator', 'tds', 'commission')),
        currency character(3) NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
        amount_minor bigint NOT NULL,
        amount_inr_paise bigint NOT NULL,
        provider text NOT NULL CHECK (provider = 'razorpay'),
        account text NOT NULL CHECK (account = 'primary'),
        -- copied, not validated: donations has no format CHECK, and a stricter one here could stall the poster;
        -- PAY-15 validates ids on its input paths and L4 proves each copy equals its donation's
        provider_payment_id text NOT NULL CHECK (provider_payment_id <> ''),
        exchange_rate_id bigint,
        exchange_rate_inr numeric(14,6),
        source_version bigint NOT NULL,
        reversed_target_minor bigint,
        fee_bp integer CHECK (fee_bp BETWEEN 0 AND 10000),
        tds_bp integer CHECK (tds_bp BETWEEN 0 AND 10000),
        rate_id bigint,
        agreement_id uuid,
        rate_bp integer CHECK (rate_bp BETWEEN 0 AND 10000),
        rule_digest text NOT NULL CHECK (rule_digest ~ '^[0-9a-f]{32}$'),
        mode text NOT NULL DEFAULT 'shadow' CHECK (mode = 'shadow'),
        posted_at timestamptz NOT NULL DEFAULT now(),
        posted_by text NOT NULL DEFAULT session_user,
        txid bigint NOT NULL DEFAULT txid_current(),
        CONSTRAINT ledger_entries_kind_component CHECK (
            (entry_kind = 'gross_recognized' AND component = 'gross')
            OR (entry_kind = 'platform_allocation' AND component = 'platform')
            OR (entry_kind = 'creator_entitlement' AND component = 'creator')
            OR (entry_kind = 'tds_withheld' AND component = 'tds')
            OR (entry_kind = 'agency_commission_accrued' AND component = 'commission')
            OR entry_kind = 'component_reversal'),
        -- recognition is non-negative and posted once (source 0); a reversal mirrors one PAY-15 event (id > 0)
        CONSTRAINT ledger_entries_recognition CHECK (
            entry_kind = 'component_reversal'
            OR (amount_minor >= 0 AND amount_inr_paise >= 0 AND source_version = 0 AND reversed_target_minor IS NULL)),
        CONSTRAINT ledger_entries_reversal CHECK (
            entry_kind <> 'component_reversal' OR (source_version > 0 AND reversed_target_minor >= 0)),
        -- the OD-L1 rate snapshot rides on the four allocation rows, and only there
        CONSTRAINT ledger_entries_snapshot CHECK (
            (entry_kind IN ('gross_recognized', 'platform_allocation', 'creator_entitlement', 'tds_withheld'))
            = (fee_bp IS NOT NULL AND tds_bp IS NOT NULL)
            AND (fee_bp IS NULL OR fee_bp + tds_bp <= 10000)
            AND (rate_id IS NULL OR fee_bp IS NOT NULL)),
        -- commission carries its agreement snapshot (Partner PDP: the agreement in force at checkout); nothing else does
        CONSTRAINT ledger_entries_commission CHECK (
            (component = 'commission') = (agreement_id IS NOT NULL AND rate_bp IS NOT NULL)),
        CONSTRAINT ledger_entries_rate CHECK ((exchange_rate_id IS NULL OR exchange_rate_inr IS NOT NULL)
                                              AND (exchange_rate_inr IS NULL OR exchange_rate_inr > 0)),
        CONSTRAINT ledger_entries_once UNIQUE (donation_id, entry_kind, component, source_version)
    )
"""

GUARD_SQL = """
    CREATE FUNCTION public.ledger_entries_append_only() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        RAISE EXCEPTION 'ledger entries are append-only: a correction is a new entry' USING ERRCODE = 'insufficient_privilege';
    END $$
"""

RATE_GUARD_SQL = """
    CREATE FUNCTION public.ledger_creator_rates_guard() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        -- L-FEE-1: only the admin definer writes a rate (its transaction-local marker), for the owner too
        IF current_setting('hyperchat.ledger_rate_writer', true) IS DISTINCT FROM 'ledger_creator_rate_set' THEN
            RAISE EXCEPTION 'a creator rate is set only through ledger_creator_rate_set (an admin, step-up, audited)'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        -- prospective only: never before now, and never before the creator's newest rate (no schedule is rewritten)
        IF NEW.effective_from < now() THEN
            RAISE EXCEPTION 'a creator rate takes effect now or later, never retroactively' USING ERRCODE = 'check_violation';
        END IF;
        IF EXISTS (SELECT 1 FROM public.ledger_creator_rates r
                   WHERE r.streamer_id = NEW.streamer_id AND r.effective_from >= NEW.effective_from) THEN
            RAISE EXCEPTION 'a creator rate takes effect after the creator''s newest rate' USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END $$
"""

SET_RATE_SQL = f"""
    CREATE FUNCTION public.ledger_creator_rate_set(p_streamer uuid, p_fee_bp integer, p_effective_from timestamptz, p_reason text, p_actor uuid)
    RETURNS TABLE (o_result text, o_rate_id bigint) LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        v_email text;
        v_reason text := btrim(p_reason);
        v_from timestamptz := COALESCE(p_effective_from, now());
        v_prev record;
        v_grant uuid;
        v_id bigint;
    BEGIN
        SELECT u.email::text INTO v_email FROM public.users u WHERE u.id = p_actor AND u.role = 'admin' AND u.is_active;
        IF NOT FOUND THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::bigint; RETURN;  -- creators, linked accounts, anyone else
        END IF;
        IF p_fee_bp IS NULL OR p_fee_bp < 0 OR p_fee_bp > 10000 THEN
            RETURN QUERY SELECT 'invalid_rate'::text, NULL::bigint; RETURN;
        END IF;
        IF v_reason IS NULL OR char_length(v_reason) NOT BETWEEN 10 AND 500 THEN
            RETURN QUERY SELECT 'reason_required'::text, NULL::bigint; RETURN;
        END IF;
        IF v_from < now() THEN
            RETURN QUERY SELECT 'effective_in_past'::text, NULL::bigint; RETURN;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM public.streamers s WHERE s.id = p_streamer) THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::bigint; RETURN;
        END IF;
        PERFORM pg_advisory_xact_lock({LOCK_SPACE}, hashtext('rate:' || p_streamer::text));  -- one change per creator at a time
        SELECT r.id, r.fee_bp, r.tds_bp, r.effective_from INTO v_prev FROM public.ledger_creator_rates r
            WHERE r.streamer_id = p_streamer ORDER BY r.effective_from DESC, r.id DESC LIMIT 1;
        IF FOUND AND v_prev.effective_from >= v_from THEN
            RETURN QUERY SELECT 'not_after_latest'::text, NULL::bigint; RETURN;
        END IF;
        IF COALESCE(v_prev.fee_bp, {DEFAULT_FEE_BP}) = p_fee_bp AND COALESCE(v_prev.tds_bp, {DEFAULT_TDS_BP}) = {DEFAULT_TDS_BP} THEN
            RETURN QUERY SELECT 'unchanged'::text, NULL::bigint; RETURN;
        END IF;
        v_grant := public.stepup_authorize('{RATE_ACTION}', 'creator:' || p_streamer,
            jsonb_build_object('fee_bp', p_fee_bp, 'reason', v_reason, 'effective_from',
                               CASE WHEN p_effective_from IS NULL THEN NULL
                                    ELSE to_char(p_effective_from AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"') END),
            'ledger_creator_rates.set');
        PERFORM set_config('{RATE_WRITER}', 'ledger_creator_rate_set', true);
        INSERT INTO public.ledger_creator_rates (streamer_id, fee_bp, tds_bp, effective_from, previous_rate_id,
                previous_fee_bp, previous_tds_bp, actor_user_id, actor_email, reason, stepup_grant_id)
            VALUES (p_streamer, p_fee_bp, {DEFAULT_TDS_BP}, v_from, v_prev.id, COALESCE(v_prev.fee_bp, {DEFAULT_FEE_BP}),
                    COALESCE(v_prev.tds_bp, {DEFAULT_TDS_BP}), p_actor, v_email, v_reason, v_grant)
            RETURNING id INTO v_id;
        PERFORM set_config('{RATE_WRITER}', '', true);
        RETURN QUERY SELECT 'set'::text, v_id;
    END $$
"""

# ── OD-L1 (owner 2026-12-03, Amendment A1): the only place money is rounded. Half away from zero on a non-negative
# numerator n over d: div(2n + d, 2d). Exact numeric, never a rounded division.
CREATOR_RULE_SQL = """
    CREATE FUNCTION public.ledger_rule_creator(p_gross_minor bigint, p_fee_bp integer, p_tds_bp integer) RETURNS bigint LANGUAGE plpgsql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF p_gross_minor IS NULL OR p_gross_minor < 0 OR p_fee_bp IS NULL OR p_tds_bp IS NULL OR p_fee_bp < 0
           OR p_tds_bp < 0 OR p_fee_bp + p_tds_bp > 10000 THEN
            RAISE EXCEPTION 'creator rule: invalid amount or rates' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        RETURN div(2 * p_gross_minor::numeric * (10000 - p_fee_bp - p_tds_bp) + 10000, 20000)::bigint;
    END $$
"""
TDS_RULE_SQL = """
    CREATE FUNCTION public.ledger_rule_tds(p_gross_minor bigint, p_tds_bp integer) RETURNS bigint LANGUAGE plpgsql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF p_gross_minor IS NULL OR p_gross_minor < 0 OR p_tds_bp IS NULL OR p_tds_bp < 0 OR p_tds_bp > 10000 THEN
            RAISE EXCEPTION 'tds rule: invalid amount or rate' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        RETURN div(2 * p_gross_minor::numeric * p_tds_bp + 10000, 20000)::bigint;
    END $$
"""

POST_SQL = f"""
    CREATE FUNCTION public.ledger_post_donation(p_donation uuid) RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        d record;
        s record;
        c record;
        v_digest text;
        v_fee integer := {DEFAULT_FEE_BP};
        v_tds integer := {DEFAULT_TDS_BP};
        v_rate bigint;
        v_g bigint;
        v_gi bigint;
        v_c bigint;
        v_ci bigint;
        v_t bigint;
        v_ti bigint;
        v_r bigint;
        v_ri bigint;
        v_rc bigint;
        v_rci bigint;
        v_rt bigint;
        v_rti bigint;
        v_out text := 'unchanged';
    BEGIN
        IF p_donation IS NULL THEN
            RAISE EXCEPTION 'a donation is required' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        -- one poster per donation at a time, in the ledger's own key space: no PAY-15 lock is ever taken
        PERFORM pg_advisory_xact_lock({LOCK_SPACE}, hashtext(p_donation::text));
        -- PAY-15's settled state in ONE statement (one snapshot): the donation, its newest event carrying the
        -- cumulative reversal (source_version) and its current hold
        SELECT x.id, x.streamer_id, x.payment_status, x.payment_provider, x.payment_account, x.provider_order_id,
               x.provider_payment_id, x.legacy_source_table, x.currency, x.amount, x.amount_inr, x.exchange_rate_id,
               x.exchange_rate_inr, x.created_at, e.id AS event_id, e.reversed_after_paise, pr.hold
            INTO d
            FROM public.donations x
            LEFT JOIN LATERAL (
                SELECT ce.id, ce.reversed_after_paise FROM public.donation_credit_events ce
                WHERE ce.donation_id = x.id AND ce.reversed_after_paise IS NOT NULL
                ORDER BY ce.id DESC LIMIT 1) e ON true
            LEFT JOIN public.donation_reversals pr ON pr.donation_id = x.id  -- the hold is PAY-15 state, not an event
            WHERE x.id = p_donation;
        IF NOT FOUND THEN
            RETURN 'absent';
        END IF;
        IF d.legacy_source_table IS NOT NULL THEN
            RETURN 'imported';  -- L6 / PAY15-D8: an imported donation's history is the cutover opening balance
        END IF;
        IF d.payment_status <> 'success' THEN
            RETURN 'not_paid';
        END IF;
        IF d.payment_provider <> 'razorpay' OR d.payment_account IS DISTINCT FROM 'primary'
           OR d.provider_order_id IS NULL OR COALESCE(d.provider_payment_id, '') = '' THEN
            RETURN 'out_of_scope';  -- Razorpay-only shadow; ambiguous provenance is never posted
        END IF;
        v_g := (d.amount * 100)::bigint;  -- exact: every supported currency has 2 decimals (donations_amount_positive)
        v_gi := (d.amount_inr * 100)::bigint;  -- numeric(12,2)
        SELECT md5(string_agg(p.prosrc, '|' ORDER BY p.proname)) INTO v_digest FROM pg_catalog.pg_proc p
            WHERE p.pronamespace = 'public'::regnamespace AND p.proname IN ('ledger_rule_creator', 'ledger_rule_tds');

        SELECT l.fee_bp, l.tds_bp, l.amount_minor, l.amount_inr_paise INTO s FROM public.ledger_entries l
            WHERE l.donation_id = d.id AND l.entry_kind = 'gross_recognized';
        IF NOT FOUND THEN
            -- the rate in force at checkout (created_at, never posting time); none recorded = the OD-L1 default
            SELECT r.id, r.fee_bp, r.tds_bp INTO v_rate, v_fee, v_tds FROM public.ledger_creator_rates r
                WHERE r.streamer_id = d.streamer_id AND r.effective_from <= d.created_at
                ORDER BY r.effective_from DESC, r.id DESC LIMIT 1;
            IF NOT FOUND THEN
                v_rate := NULL;
                v_fee := {DEFAULT_FEE_BP};
                v_tds := {DEFAULT_TDS_BP};
            END IF;
            v_c := public.ledger_rule_creator(v_g, v_fee, v_tds);
            v_t := public.ledger_rule_tds(v_g, v_tds);
            v_ci := public.ledger_rule_creator(v_gi, v_fee, v_tds);
            v_ti := public.ledger_rule_tds(v_gi, v_tds);
            IF v_c + v_t > v_g OR v_ci + v_ti > v_gi THEN
                RETURN 'refused_rule_bounds';  -- only reachable with TDS > 0 (L-TDS-1): nothing written
            END IF;
            INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, amount_minor,
                    amount_inr_paise, provider, account, provider_payment_id, exchange_rate_id, exchange_rate_inr,
                    source_version, fee_bp, tds_bp, rate_id, rule_digest)
                SELECT d.id, d.streamer_id, k.kind, k.component, d.currency, k.minor, k.inr, d.payment_provider,
                       d.payment_account, d.provider_payment_id, d.exchange_rate_id, d.exchange_rate_inr, 0, v_fee,
                       v_tds, v_rate, v_digest
                FROM (VALUES ('gross_recognized', 'gross', v_g, v_gi),
                             ('creator_entitlement', 'creator', v_c, v_ci),
                             ('tds_withheld', 'tds', v_t, v_ti),
                             ('platform_allocation', 'platform', v_g - v_c - v_t, v_gi - v_ci - v_ti))
                     AS k(kind, component, minor, inr);
            v_out := 'recognized';
            SELECT v_fee AS fee_bp, v_tds AS tds_bp, v_g AS amount_minor, v_gi AS amount_inr_paise INTO s;
        END IF;

        IF d.event_id IS NULL THEN
            RETURN v_out;  -- PAY-15 never changed this donation's reversal
        END IF;
        IF d.hold IS NOT NULL THEN
            RETURN CASE v_out WHEN 'unchanged' THEN 'held' ELSE v_out END;  -- frozen while PAY-15 holds it: post nothing new
        END IF;
        SELECT COALESCE(sum(l.amount_minor) FILTER (WHERE l.component = 'gross'), 0) AS g,
               COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.component = 'gross'), 0) AS gi,
               COALESCE(sum(l.amount_minor) FILTER (WHERE l.component = 'creator'), 0) AS c,
               COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.component = 'creator'), 0) AS ci,
               COALESCE(sum(l.amount_minor) FILTER (WHERE l.component = 'tds'), 0) AS t,
               COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.component = 'tds'), 0) AS ti,
               COALESCE(sum(l.amount_minor) FILTER (WHERE l.component = 'platform'), 0) AS p,
               COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.component = 'platform'), 0) AS pi
            INTO c FROM public.ledger_entries l
            WHERE l.donation_id = d.id AND l.entry_kind = 'component_reversal';
        v_r := LEAST(GREATEST(d.reversed_after_paise, 0), s.amount_minor);  -- PAY-15 bounds it to captured already
        IF v_r = c.g THEN
            RETURN v_out;
        END IF;
        -- PAY-15's own INR figure (app.payments.figures.REVERSED_INR, in paise): floor, pro rata of amount_inr
        v_ri := div(s.amount_inr_paise::numeric * v_r, s.amount_minor)::bigint;
        -- cumulative targets: the original allocation minus the approved rule on what remains, at the SNAPSHOTTED
        -- rates of the recognition rows (never the rates table again), so R = gross reverses every component
        SELECT a.amount_minor, a.amount_inr_paise INTO v_c, v_ci FROM public.ledger_entries a
            WHERE a.donation_id = d.id AND a.entry_kind = 'creator_entitlement';
        SELECT a.amount_minor, a.amount_inr_paise INTO v_t, v_ti FROM public.ledger_entries a
            WHERE a.donation_id = d.id AND a.entry_kind = 'tds_withheld';
        v_rc := v_c - public.ledger_rule_creator(s.amount_minor - v_r, s.fee_bp, s.tds_bp);
        v_rt := v_t - public.ledger_rule_tds(s.amount_minor - v_r, s.tds_bp);
        v_rci := v_ci - public.ledger_rule_creator(s.amount_inr_paise - v_ri, s.fee_bp, s.tds_bp);
        v_rti := v_ti - public.ledger_rule_tds(s.amount_inr_paise - v_ri, s.tds_bp);
        IF NOT (v_rc BETWEEN 0 AND v_c AND v_rt BETWEEN 0 AND v_t
                AND v_r - v_rc - v_rt BETWEEN 0 AND s.amount_minor - v_c - v_t
                AND v_rci BETWEEN 0 AND v_ci AND v_rti BETWEEN 0 AND v_ti
                AND v_ri - v_rci - v_rti BETWEEN 0 AND s.amount_inr_paise - v_ci - v_ti) THEN
            RETURN CASE v_out WHEN 'unchanged' THEN 'refused_rule_bounds' ELSE v_out END;  -- TDS > 0 only (L-TDS-1)
        END IF;
        INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, amount_minor,
                amount_inr_paise, provider, account, provider_payment_id, exchange_rate_id, exchange_rate_inr,
                source_version, reversed_target_minor, rule_digest)
            SELECT d.id, d.streamer_id, 'component_reversal', k.component, d.currency, k.minor, k.inr,
                   d.payment_provider, d.payment_account, d.provider_payment_id, d.exchange_rate_id,
                   d.exchange_rate_inr, d.event_id, v_r, v_digest
            FROM (VALUES ('gross', v_r - c.g, v_ri - c.gi),
                         ('creator', v_rc - c.c, v_rci - c.ci),
                         ('tds', v_rt - c.t, v_rti - c.ti),
                         ('platform', (v_r - v_rc - v_rt) - c.p, (v_ri - v_rci - v_rti) - c.pi))
                 AS k(component, minor, inr);
        RETURN CASE v_out WHEN 'recognized' THEN 'recognized_reversed' ELSE 'reversed' END;
    END $$
"""

PENDING_SQL = """
    CREATE FUNCTION public.ledger_post_pending(p_max integer) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        r record;
        v_out text;
        v_posted integer := 0;
        v_counts jsonb := '{}'::jsonb;
    BEGIN
        IF p_max IS NULL OR p_max < 1 OR p_max > 1000 THEN
            RAISE EXCEPTION 'max is between 1 and 1000' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        -- shortcut: a scan of every paid V2 Razorpay donation per call; fine at shadow volume, an index or a
        -- watermark when the poster runs continuously at launch volume
        FOR r IN
            SELECT x.id FROM public.donations x
            LEFT JOIN LATERAL (
                SELECT ce.reversed_after_paise FROM public.donation_credit_events ce
                WHERE ce.donation_id = x.id AND ce.reversed_after_paise IS NOT NULL
                ORDER BY ce.id DESC LIMIT 1) e ON true
            LEFT JOIN public.donation_reversals pr ON pr.donation_id = x.id
            WHERE x.payment_status = 'success' AND x.legacy_source_table IS NULL AND x.payment_provider = 'razorpay'
              AND x.payment_account = 'primary' AND x.provider_order_id IS NOT NULL AND x.provider_payment_id <> ''
              AND (NOT EXISTS (SELECT 1 FROM public.ledger_entries l
                               WHERE l.donation_id = x.id AND l.entry_kind = 'gross_recognized')
                   OR (pr.hold IS NULL AND e.reversed_after_paise IS NOT NULL
                       AND LEAST(e.reversed_after_paise, (x.amount * 100)::bigint) <> (
                           SELECT COALESCE(sum(l.amount_minor), 0) FROM public.ledger_entries l
                           WHERE l.donation_id = x.id AND l.entry_kind = 'component_reversal'
                             AND l.component = 'gross')))
            ORDER BY x.created_at, x.id
        LOOP
            v_out := public.ledger_post_donation(r.id);
            v_counts := jsonb_set(v_counts, ARRAY[v_out], to_jsonb(COALESCE((v_counts ->> v_out)::integer, 0) + 1));
            IF v_out IN ('recognized', 'reversed', 'recognized_reversed') THEN
                v_posted := v_posted + 1;
                EXIT WHEN v_posted >= p_max;  -- a refused donation is counted and skipped, never a stall
            END IF;
        END LOOP;
        RETURN v_counts;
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
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hyperchat_ledger' AND NOT rolcanlogin AND NOT rolinherit
                       AND NOT rolsuper
                       AND NOT rolcreaterole AND NOT rolcreatedb AND NOT rolreplication AND NOT rolbypassrls) THEN
            RAISE EXCEPTION 'ledger migration stopped: run deploy/postgres/roles.sql (hyperchat_ledger, NOLOGIN NOINHERIT) first';
        END IF;
        IF EXISTS (SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid IN (m.roleid, m.member)
                   WHERE r.rolname = 'hyperchat_ledger') THEN
            bad := bad || 'hyperchat_ledger has a role membership'::text;
        END IF;
        IF EXISTS (SELECT 1 FROM public.ledger_creator_rates) THEN
            bad := bad || 'ledger_creator_rates is not empty (no rate policy is activated here)'::text;
        END IF;
        FOREACH g IN ARRAY ARRAY['hyperchat_app', 'hyperchat_worker', 'hyperchat_auth', 'hyperchat_lifecycle',
                                 'hyperchat_stepup', 'hyperchat_readonly', 'hyperchat_payrecovery',
                                 'hyperchat_paymonitor', 'hyperchat_alertdelivery', 'hyperchat_ledger', 'public'] LOOP
            FOREACH t IN ARRAY ARRAY['ledger_entries', 'ledger_creator_rates'] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                    IF has_table_privilege(g, 'public.' || t, p) <> (g = 'hyperchat_readonly' AND p = 'SELECT') THEN
                        bad := bad || format('%s %s on %s', g, p, t);
                    END IF;
                END LOOP;
                IF has_sequence_privilege(g, 'public.' || t || '_id_seq', 'USAGE')
                   OR has_sequence_privilege(g, 'public.' || t || '_id_seq', 'UPDATE') THEN
                    bad := bad || format('%s on %s_id_seq', g, t);
                END IF;
            END LOOP;
            FOREACH f IN ARRAY ARRAY['{POST}', '{PENDING}', '{RULES[0]}', '{RULES[1]}', '{GUARD}', '{RATE_GUARD}',
                                     '{SET_RATE}'] LOOP
                IF has_function_privilege(g, f, 'EXECUTE')
                   <> ((g = 'hyperchat_ledger' AND f IN ('{POST}', '{PENDING}'))
                       OR (g = 'hyperchat_app' AND f = '{SET_RATE}')) THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF NOT has_schema_privilege('hyperchat_ledger', 'public', 'USAGE') THEN
            bad := bad || 'hyperchat_ledger lacks USAGE on schema public'::text;
        END IF;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION 'ledger migration stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    op.execute(RATES_SQL)
    op.execute(TABLE_SQL)
    op.execute(GUARD_SQL)
    op.execute(RATE_GUARD_SQL)
    for table in TABLES:  # append-only for every role, the owner too
        op.execute(f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON public.{table} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {table}_append_only_truncate BEFORE TRUNCATE ON public.{table} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute("CREATE TRIGGER ledger_creator_rates_guard BEFORE INSERT ON public.ledger_creator_rates "
               "FOR EACH ROW EXECUTE FUNCTION public.ledger_creator_rates_guard()")
    for sql in (CREATOR_RULE_SQL, TDS_RULE_SQL, POST_SQL, PENDING_SQL, SET_RATE_SQL):
        op.execute(sql)
    _action_check(ACTIONS)

    # privileges: 0007's default privileges gave the runtime roles DML (and the sequences); revoke, then grant exactly
    for table in TABLES:
        op.execute(f"REVOKE ALL ON public.{table} FROM {EVERYONE}")
        op.execute(f"REVOKE ALL ON SEQUENCE public.{table}_id_seq FROM {EVERYONE}")
        op.execute(f"GRANT SELECT ON public.{table} TO hyperchat_readonly")  # the L1-L6 checker and the audit trail
    op.execute(f"REVOKE ALL ON FUNCTION {POST}, {PENDING}, {', '.join(RULES)}, {GUARD}, {RATE_GUARD}, {SET_RATE} "
               f"FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {POST}, {PENDING} TO hyperchat_ledger")
    op.execute(f"GRANT EXECUTE ON FUNCTION {SET_RATE} TO hyperchat_app")  # the admin route; the definer checks the admin
    op.execute("GRANT USAGE ON SCHEMA public TO hyperchat_ledger")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.ledger_entries) OR EXISTS (SELECT 1 FROM public.ledger_creator_rates) THEN
                RAISE EXCEPTION 'ledger downgrade refused: ledger entries or creator rates exist (rollback of a '
                                'deployed ledger is a restore)';
            END IF;
        END $$
    """)
    _action_check(OLD_ACTIONS, valid=False)  # challenges already issued for the action stay as audit history
    op.execute(f"DROP FUNCTION {PENDING}, {POST}, {SET_RATE}, {', '.join(RULES)}")
    op.execute("DROP TABLE public.ledger_entries")
    op.execute("DROP TABLE public.ledger_creator_rates")
    op.execute(f"DROP FUNCTION {GUARD}, {RATE_GUARD}")
    op.execute("REVOKE USAGE ON SCHEMA public FROM hyperchat_ledger")
