"""Partner Program: agency commission margins (reserved 0081; owner approval 2026-12-05 OD-P8-1 "Confirm the overall 11%
hard commission ceiling", OD-P8-2 loss-making rates only with explicit owner approval, margins shown to admins, the
break-even calculated from validated costs and never hardcoded, OD-P8-3 renegotiation; coordinator answers 2026-12-08).

Revision ID: 0081  (0081, final number at PR time)
Revises: 0080  (agency suspension and holds, #303)

Nothing here accrues, pays or rewrites a rate. The pinned commission poster, agency_commission_rate_at and every ledger
object are untouched (the ledger is only read). Existing rates are never rewritten.

* Ceiling (OD-P8-1): agency_commission_policy.ceiling_bp becomes 1100 and a CHECK keeps it at or below 1100 (the owner may
  lower it). The upgrade stops, changing nothing, unless the row is 0068's untouched seed (ceiling NULL); the downgrade
  restores that row and drops the CHECK.
* Cost inputs (owner-only, append-only): agency_margin_cost_inputs, per (provider, currency) and component 'gateway' |
  'fx' | 'settlement' | 'other', cost_bp the FULL effective cost (taxes and any fixed fee included, rounded up), with
  evidence. The newest row per (provider, currency, component) governs. A pair is complete when all four components
  have a row (0 only when recorded). Pairs in use: any pair with a cost row, and any pair with ledger postings. No pair:
  'no_cost_inputs'; any pair in use incomplete: 'cost_inputs_incomplete'; otherwise the WORST pair (the highest total)
  is the cost of every new rate. No cost row ships here: every rate is refused until the owner records them.
* Margin (calculated, never hardcoded): break_even_bp = the creator's fee at the rate's start (0068's share function)
  minus the worst pair's cost; margin_bp = break_even_bp - rate_bp. Both may be negative. Every new rate gets an
  append-only agency_commission_rate_margins record (fee, cost, the pair and its cost rows, break-even, margin, the loss
  approval used).
* Loss-making rates (OD-P8-2): margin_bp < 0 needs the affiliation's NEWEST agency_commission_loss_approvals row (owner
  only, append-only; a row approving nothing withdraws an unused one): rate_bp <= max_rate_bp and margin_bp >=
  min_margin_bp (the worst margin the owner accepts), not used by another rate (one approval, one rate). Otherwise
  'loss_not_approved'.
* agency_commission_rate_set (0068, redrawn; the only existing function redrawn): also accepts the affiliation state
  'active' (PR 285 adds it); after its existing checks it takes the margin lock, reads the costs and applies the rules
  above. A cost insert and an approval take the same lock and are dated with clock_timestamp() after it.
* Admin views (SECURITY DEFINER, EXECUTE hyperchat_app; admin routes only, nothing reaches the agency portal or a
  creator): agency_commission_margins(agency) per partnership and currency: donations, gross, platform share,
  commission (held part separately), the estimated cost (labelled estimated until settlement data exists) and the
  margin, in that currency and in INR from the recorded INR amounts; donations on a pair without complete costs are
  counted as cost unknown, never costed at 0, and left out of the margin. agency_commission_margin_warnings(): the
  renegotiation warnings (OD-P8-3): the creator's fee now below the rate in force, and the margin now below zero (or
  below the approved minimum) at current costs. 0088's monitor raises the alert from it; no alert kind is added here.

Downgrade refuses (changing nothing) while any cost input, loss approval or margin record exists.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0081"
down_revision = "0080"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"
OWNER_FN = "SET search_path = pg_catalog, public, pg_temp"


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_0081", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RUNTIME = _load("0080_agency_suspension_holds.py").RUNTIME
EVERYONE = ", ".join((*RUNTIME, "PUBLIC"))
HARD_CEILING_BP = 1100  # OD-P8-1: the 11 % hard ceiling (owner 2026-12-05, settled)
MARGIN_LOCK = "pg_advisory_xact_lock(1835102830, 0)"  # ASCII 'marn': costs, approvals and rate_set; no other user
COSTS, APPROVALS, MARGINS = ("agency_margin_cost_inputs", "agency_commission_loss_approvals",
                             "agency_commission_rate_margins")
TABLES = (COSTS, APPROVALS, MARGINS)
SET = "public.agency_commission_rate_set(uuid, uuid, integer, bigint, text)"
PAIR_COST = "public.agency_margin_pair_cost(text, text)"
WORST = "public.agency_margin_worst_cost()"
MARGIN_VIEW = "public.agency_commission_margins(uuid)"
WARNINGS = "public.agency_commission_margin_warnings()"
COST_GUARD = "public.agency_margin_cost_inputs_guard()"
APPROVAL_GUARD = "public.agency_commission_loss_approvals_guard()"
APP_FUNCTIONS = (MARGIN_VIEW, WARNINGS)
OWNER_ONLY_FUNCTIONS = (PAIR_COST, WORST, COST_GUARD, APPROVAL_GUARD)
_Q = lambda xs: ", ".join(f"'{x}'" for x in xs)  # noqa: E731


def _replace(text: str, pairs) -> str:
    for old, new in pairs:
        assert text.count(old) == 1, old[:80]
        text = text.replace(old, new)
    return text


# 0068's agency_commission_rate_set, verbatim (inline in its upgrade): restored by the downgrade.
OLD_SET = f"""
        CREATE FUNCTION public.agency_commission_rate_set(p_affiliation uuid, p_actor uuid, p_rate_bp integer,
                                                          p_effective_from bigint, p_reason text)
        RETURNS TABLE (o_result text, o_rate_id uuid) LANGUAGE plpgsql {DEFINER} AS $$
        DECLARE a public.agency_affiliations%ROWTYPE; reason text := btrim(p_reason); eff timestamptz;
                ceiling integer; share integer; prev public.agency_commission_rates%ROWTYPE; new_id uuid;
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
                RETURN QUERY SELECT 'not_authorized'::text, NULL::uuid; RETURN;
            END IF;
            IF nullif(reason, '') IS NULL OR char_length(reason) > 500 THEN
                RETURN QUERY SELECT 'reason_required'::text, NULL::uuid; RETURN;
            END IF;
            IF p_rate_bp IS NULL OR p_rate_bp NOT BETWEEN 1 AND 10000 OR p_effective_from IS NULL THEN
                RETURN QUERY SELECT 'bad_request'::text, NULL::uuid; RETURN;
            END IF;
            SELECT * INTO a FROM public.agency_affiliations WHERE id = p_affiliation FOR UPDATE;
            IF NOT FOUND THEN
                RETURN QUERY SELECT 'not_found'::text, NULL::uuid; RETURN;
            ELSIF a.state NOT IN ('needs_admin_review', 'pending_identity') THEN
                RETURN QUERY SELECT 'not_eligible'::text, NULL::uuid; RETURN;
            END IF;
            eff := to_timestamp(p_effective_from);
            SELECT * INTO prev FROM public.agency_commission_rates WHERE affiliation_id = a.id
            ORDER BY effective_from DESC LIMIT 1;
            IF eff <= now() OR eff > now() + interval '366 days'
               OR (prev.id IS NOT NULL AND eff <= prev.effective_from) THEN
                RETURN QUERY SELECT 'not_prospective'::text, NULL::uuid; RETURN;
            END IF;
            SELECT ceiling_bp INTO ceiling FROM public.agency_commission_policy;
            IF ceiling IS NULL THEN  -- OD-P8 open: fail closed
                RETURN QUERY SELECT 'no_ceiling'::text, NULL::uuid; RETURN;
            ELSIF p_rate_bp > ceiling THEN
                RETURN QUERY SELECT 'above_ceiling'::text, NULL::uuid; RETURN;
            END IF;
            share := public.agency_creator_platform_share_bp(a.id, eff);
            IF share IS NULL THEN  -- per-creator platform fees not available: fail closed
                RETURN QUERY SELECT 'platform_share_unknown'::text, NULL::uuid; RETURN;
            ELSIF share = 0 THEN  -- L-AGENCY-1: never on a 0 % creator
                RETURN QUERY SELECT 'zero_fee_creator'::text, NULL::uuid; RETURN;
            ELSIF p_rate_bp > share THEN  -- L-AGENCY-1: within the creator's platform share
                RETURN QUERY SELECT 'above_platform_fee'::text, NULL::uuid; RETURN;
            END IF;
            PERFORM public.stepup_authorize('agency.commission.set', 'agency-affiliation:' || a.id,
                jsonb_build_object('rate_bp', p_rate_bp, 'effective_from', p_effective_from),
                'agency_commission_rates.set');
            INSERT INTO public.agency_commission_rates (affiliation_id, agency_id, rate_bp, previous_rate_bp,
                                                        effective_from, set_by, reason)
            VALUES (a.id, a.agency_id, p_rate_bp, prev.rate_bp, eff, p_actor, reason) RETURNING id INTO new_id;
            RETURN QUERY SELECT 'set'::text, new_id;
        END $$
    """

NEW_SET = _replace(OLD_SET, [
    ("                ceiling integer; share integer; prev public.agency_commission_rates%ROWTYPE; new_id uuid;",
     "                ceiling integer; share integer; prev public.agency_commission_rates%ROWTYPE; new_id uuid;\n"
     "                w record; be integer; mg integer; ap public.agency_commission_loss_approvals%ROWTYPE;"),
    ("            ELSIF a.state NOT IN ('needs_admin_review', 'pending_identity') THEN",
     "            ELSIF a.state NOT IN ('needs_admin_review', 'pending_identity', 'active') THEN  -- 0081: 'active' (PR 285)"),
    ("""            PERFORM public.stepup_authorize('agency.commission.set', 'agency-affiliation:' || a.id,""",
     f"""            -- 0081 (OD-P8-2): the margin from validated costs, under the lock cost inputs and approvals take
            PERFORM {MARGIN_LOCK};
            SELECT * INTO w FROM public.agency_margin_worst_cost();
            IF w.o_result <> 'ok' THEN
                RETURN QUERY SELECT w.o_result, NULL::uuid; RETURN;  -- no_cost_inputs | cost_inputs_incomplete
            END IF;
            be := share - w.o_cost_bp;
            mg := be - p_rate_bp;
            IF mg < 0 THEN  -- loss-making: only the affiliation's newest owner approval, unused, within its bounds
                SELECT * INTO ap FROM public.{APPROVALS} WHERE affiliation_id = a.id
                ORDER BY created_at DESC, id DESC LIMIT 1;
                IF ap.id IS NULL OR ap.max_rate_bp IS NULL OR p_rate_bp > ap.max_rate_bp OR mg < ap.min_margin_bp
                   OR EXISTS (SELECT 1 FROM public.{MARGINS} m WHERE m.loss_approval_id = ap.id) THEN
                    RETURN QUERY SELECT 'loss_not_approved'::text, NULL::uuid; RETURN;
                END IF;
            END IF;
            PERFORM public.stepup_authorize('agency.commission.set', 'agency-affiliation:' || a.id,"""),
    ("""            VALUES (a.id, a.agency_id, p_rate_bp, prev.rate_bp, eff, p_actor, reason) RETURNING id INTO new_id;""",
     f"""            VALUES (a.id, a.agency_id, p_rate_bp, prev.rate_bp, eff, p_actor, reason) RETURNING id INTO new_id;
            INSERT INTO public.{MARGINS} (rate_id, affiliation_id, fee_bp, cost_bp, cost_provider, cost_currency,
                                          cost_input_ids, break_even_bp, margin_bp, loss_approval_id)
            VALUES (new_id, a.id, share, w.o_cost_bp, w.o_provider, w.o_currency, w.o_input_ids, be, mg,
                    CASE WHEN mg < 0 THEN ap.id END);"""),
])

TABLES_SQL = f"""
    CREATE TABLE public.{COSTS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        provider text NOT NULL CHECK (provider IN ('razorpay', 'stripe')),
        currency character(3) NOT NULL CHECK (currency ~ '^[A-Z]{{3}}$'),
        component text NOT NULL CHECK (component IN ('gateway', 'fx', 'settlement', 'other')),
        cost_bp integer NOT NULL CHECK (cost_bp BETWEEN 0 AND 10000),
        evidence text NOT NULL CHECK (char_length(btrim(evidence)) BETWEEN 1 AND 2000),
        recorded_by text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX {COSTS}_pair_idx ON public.{COSTS} (provider, currency, component, created_at);
    CREATE TABLE public.{APPROVALS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        affiliation_id uuid NOT NULL REFERENCES public.agency_affiliations(id) ON DELETE RESTRICT,
        max_rate_bp integer CHECK (max_rate_bp BETWEEN 1 AND {HARD_CEILING_BP}),
        min_margin_bp integer CHECK (min_margin_bp BETWEEN -10000 AND 0),
        note text NOT NULL CHECK (char_length(btrim(note)) BETWEEN 1 AND 1000),
        recorded_by text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        CHECK ((max_rate_bp IS NULL) = (min_margin_bp IS NULL))  -- both NULL: approves nothing (a withdrawal)
    );
    CREATE INDEX {APPROVALS}_affiliation_idx ON public.{APPROVALS} (affiliation_id, created_at);
    CREATE TABLE public.{MARGINS} (
        rate_id uuid PRIMARY KEY REFERENCES public.agency_commission_rates(id) ON DELETE RESTRICT,
        affiliation_id uuid NOT NULL REFERENCES public.agency_affiliations(id) ON DELETE RESTRICT,
        fee_bp integer NOT NULL,
        cost_bp integer NOT NULL,
        cost_provider text NOT NULL,
        cost_currency character(3) NOT NULL,
        cost_input_ids uuid[] NOT NULL,
        break_even_bp integer NOT NULL,
        margin_bp integer NOT NULL,
        loss_approval_id uuid UNIQUE REFERENCES public.{APPROVALS}(id) ON DELETE RESTRICT,  -- one approval, one rate
        created_at timestamptz NOT NULL DEFAULT now(),
        CHECK (break_even_bp = fee_bp - cost_bp),
        CHECK ((margin_bp < 0) = (loss_approval_id IS NOT NULL))
    )
"""

# Owner records: audit fields are the database's own, dated after the margin lock (as 0080's decisions).
COST_GUARD_SQL = f"""
    CREATE FUNCTION {COST_GUARD} RETURNS trigger LANGUAGE plpgsql {OWNER_FN} AS $$
    BEGIN
        NEW.recorded_by := session_user;
        NEW.evidence := btrim(NEW.evidence);
        PERFORM {MARGIN_LOCK};  -- a rate being set reads the costs after this one, or before it entirely
        NEW.created_at := clock_timestamp();
        RETURN NEW;
    END $$
"""
APPROVAL_GUARD_SQL = f"""
    CREATE FUNCTION {APPROVAL_GUARD} RETURNS trigger LANGUAGE plpgsql {OWNER_FN} AS $$
    BEGIN
        NEW.recorded_by := session_user;
        NEW.note := btrim(NEW.note);
        PERFORM 1 FROM public.agency_affiliations WHERE id = NEW.affiliation_id FOR UPDATE;  -- rate_set's order
        PERFORM {MARGIN_LOCK};
        NEW.created_at := clock_timestamp();
        RETURN NEW;
    END $$
"""

# The newest cost per component of one pair; NULL cost unless all four components are recorded.
PAIR_COST_SQL = f"""
    CREATE FUNCTION public.agency_margin_pair_cost(p_provider text, p_currency text)
    RETURNS TABLE (o_cost_bp integer, o_input_ids uuid[]) LANGUAGE sql STABLE {DEFINER} AS $$
        WITH newest AS (
            SELECT DISTINCT ON (c.component) c.id, c.cost_bp FROM public.{COSTS} c
            WHERE c.provider = p_provider AND c.currency = p_currency
            ORDER BY c.component, c.created_at DESC, c.id DESC
        )
        SELECT CASE WHEN count(*) = 4 THEN sum(cost_bp)::integer END,
               CASE WHEN count(*) = 4 THEN array_agg(id ORDER BY id) END
        FROM newest
    $$
"""

# Pairs in use: every pair with a cost row or with ledger postings (the ledger is only read).
WORST_SQL = f"""
    CREATE FUNCTION public.agency_margin_worst_cost()
    RETURNS TABLE (o_result text, o_provider text, o_currency text, o_cost_bp integer, o_input_ids uuid[])
    LANGUAGE sql STABLE {DEFINER} AS $$
        -- shortcut: the in-use pairs scan the ledger's recognitions (small in shadow mode); index them if it grows
        WITH p AS (
            SELECT provider, currency::text AS currency FROM public.{COSTS}
            UNION SELECT provider, currency::text FROM public.ledger_entries WHERE entry_kind = 'gross_recognized'
        ), x AS (
            SELECT p.provider, p.currency, c.o_cost_bp AS cost_bp, c.o_input_ids AS ids
            FROM p CROSS JOIN LATERAL public.agency_margin_pair_cost(p.provider, p.currency) c
        ), s AS (
            SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM x) THEN 'no_cost_inputs'
                        WHEN EXISTS (SELECT 1 FROM x WHERE cost_bp IS NULL) THEN 'cost_inputs_incomplete'
                        ELSE 'ok' END AS res
        )
        SELECT s.res, w.provider, w.currency, w.cost_bp, w.ids
        FROM s LEFT JOIN LATERAL (SELECT * FROM x WHERE s.res = 'ok'
                                  ORDER BY x.cost_bp DESC, x.provider, x.currency LIMIT 1) w ON true
    $$
"""

# Per partnership and currency, from the posted accruals and the ledger (read only). Cost is an estimate: the pair's
# current complete cost on the gross as recognized, before any refund (no evidence that a provider returns its fee on
# a refund), rounded up; platform and commission are net of reversals. A pair without complete costs is counted, never
# costed. Held commission is 0080's rule: agency_commission_block_reason() is not NULL (lifts and decisions included).
MARGIN_VIEW_SQL = f"""
    CREATE FUNCTION public.agency_commission_margins(p_agency uuid)
    RETURNS TABLE (agency_id uuid, affiliation_id uuid, currency text, donations bigint, cost_unknown bigint,
                   gross_minor bigint, platform_minor bigint, commission_minor bigint, commission_held_minor bigint,
                   cost_minor bigint, margin_minor bigint, gross_inr_paise bigint, platform_inr_paise bigint,
                   commission_inr_paise bigint, commission_held_inr_paise bigint, cost_inr_paise bigint,
                   margin_inr_paise bigint)
    LANGUAGE sql STABLE {DEFINER} AS $$
        WITH d AS (
            SELECT a.agency_id, a.affiliation_id, a.currency::text AS currency,
                   public.agency_commission_block_reason(a.donation_id) AS blocked,
                   (SELECT l.provider FROM public.ledger_entries l WHERE l.donation_id = a.donation_id
                    AND l.entry_kind = 'gross_recognized' LIMIT 1) AS provider,
                   v.g, v.gi, v.gr, v.gri, v.p, v.pi, a.amount_minor - v.kr AS k, a.amount_inr_paise - v.kri AS ki
            FROM public.agency_commission_accruals a
            CROSS JOIN LATERAL (
                SELECT COALESCE(sum(CASE WHEN l.entry_kind = 'gross_recognized' THEN l.amount_minor
                                         WHEN l.entry_kind = 'component_reversal' AND l.component = 'gross'
                                         THEN -l.amount_minor END), 0)::bigint AS g,
                       COALESCE(sum(CASE WHEN l.entry_kind = 'gross_recognized' THEN l.amount_inr_paise
                                         WHEN l.entry_kind = 'component_reversal' AND l.component = 'gross'
                                         THEN -l.amount_inr_paise END), 0)::bigint AS gi,
                       COALESCE(sum(l.amount_minor) FILTER (WHERE l.entry_kind = 'gross_recognized'), 0)::bigint AS gr,
                       COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.entry_kind = 'gross_recognized'),
                                0)::bigint AS gri,
                       COALESCE(sum(CASE WHEN l.entry_kind = 'platform_allocation' THEN l.amount_minor
                                         WHEN l.entry_kind = 'component_reversal' AND l.component = 'platform'
                                         THEN -l.amount_minor END), 0)::bigint AS p,
                       COALESCE(sum(CASE WHEN l.entry_kind = 'platform_allocation' THEN l.amount_inr_paise
                                         WHEN l.entry_kind = 'component_reversal' AND l.component = 'platform'
                                         THEN -l.amount_inr_paise END), 0)::bigint AS pi,
                       COALESCE(sum(l.amount_minor) FILTER (WHERE l.entry_kind = 'component_reversal'
                                                            AND l.component = 'commission'), 0)::bigint AS kr,
                       COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.entry_kind = 'component_reversal'
                                                                AND l.component = 'commission'), 0)::bigint AS kri
                FROM public.ledger_entries l WHERE l.donation_id = a.donation_id) v
            WHERE p_agency IS NULL OR a.agency_id = p_agency
        ), c AS (
            SELECT d.*, x.o_cost_bp AS cost_bp FROM d
            LEFT JOIN LATERAL public.agency_margin_pair_cost(d.provider, d.currency) x ON true
        )
        SELECT c.agency_id, c.affiliation_id, c.currency, count(*), count(*) FILTER (WHERE c.cost_bp IS NULL),
               sum(c.g)::bigint, sum(c.p)::bigint, sum(c.k)::bigint,
               COALESCE(sum(c.k) FILTER (WHERE c.blocked IS NOT NULL), 0)::bigint,
               COALESCE(sum(ceil(c.gr::numeric * c.cost_bp / 10000)) FILTER (WHERE c.cost_bp IS NOT NULL), 0)::bigint,
               COALESCE(sum(c.p - c.k - ceil(c.gr::numeric * c.cost_bp / 10000))
                        FILTER (WHERE c.cost_bp IS NOT NULL), 0)::bigint,
               sum(c.gi)::bigint, sum(c.pi)::bigint, sum(c.ki)::bigint,
               COALESCE(sum(c.ki) FILTER (WHERE c.blocked IS NOT NULL), 0)::bigint,
               COALESCE(sum(ceil(c.gri::numeric * c.cost_bp / 10000)) FILTER (WHERE c.cost_bp IS NOT NULL), 0)::bigint,
               COALESCE(sum(c.pi - c.ki - ceil(c.gri::numeric * c.cost_bp / 10000))
                        FILTER (WHERE c.cost_bp IS NOT NULL), 0)::bigint
        FROM c GROUP BY c.agency_id, c.affiliation_id, c.currency
        ORDER BY c.agency_id, c.affiliation_id, c.currency
    $$
"""

# OD-P8-3: one definer for both renegotiation warnings (0088's monitor raises the alert from it).
WARNINGS_SQL = f"""
    CREATE FUNCTION public.agency_commission_margin_warnings()
    RETURNS TABLE (agency_id uuid, affiliation_id uuid, warning text, rate_bp integer, fee_bp integer,
                   cost_bp integer, margin_bp integer)
    LANGUAGE sql STABLE {DEFINER} AS $$
        WITH r AS (
            SELECT f.agency_id, f.id AS affiliation_id, cur.id AS rate_id, cur.rate_bp,
                   public.agency_creator_platform_share_bp(f.id, now()) AS fee_bp
            FROM public.agency_affiliations f
            CROSS JOIN LATERAL (SELECT x.id, x.rate_bp FROM public.agency_commission_rates x
                                WHERE x.affiliation_id = f.id AND x.effective_from <= now()
                                ORDER BY x.effective_from DESC LIMIT 1) cur
            WHERE f.state NOT IN ('refused', 'terminated')
        ), w AS (SELECT * FROM public.agency_margin_worst_cost()),
        m AS (
            SELECT r.*, CASE WHEN w.o_result = 'ok' THEN w.o_cost_bp END AS cost_bp,
                   CASE WHEN w.o_result = 'ok' THEN r.fee_bp - w.o_cost_bp - r.rate_bp END AS margin_bp,
                   ap.min_margin_bp
            FROM r CROSS JOIN w
            LEFT JOIN public.{MARGINS} mg ON mg.rate_id = r.rate_id
            LEFT JOIN public.{APPROVALS} ap ON ap.id = mg.loss_approval_id
        )
        SELECT agency_id, affiliation_id, 'fee_below_rate', rate_bp, fee_bp, cost_bp, margin_bp FROM m
        WHERE fee_bp < rate_bp
        UNION ALL
        SELECT agency_id, affiliation_id, 'margin_below_approved', rate_bp, fee_bp, cost_bp, margin_bp FROM m
        WHERE margin_bp < COALESCE(min_margin_bp, 0)
        UNION ALL  -- never silent: a margin that cannot be calculated (a pair in use incomplete) is a warning too
        SELECT agency_id, affiliation_id, 'margin_unknown', rate_bp, fee_bp, cost_bp, margin_bp FROM m
        WHERE margin_bp IS NULL
        ORDER BY 1, 2, 3
    $$
"""

# After the grants: SELECT on the three tables for app and readonly; EXECUTE on the two admin views for app only; the
# other functions for no runtime role; nothing else for any runtime role or PUBLIC.
SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; p text; t text; f text; bad text[] := '{{}}';
    BEGIN
        FOREACH g IN ARRAY ARRAY[{_Q(RUNTIME)}, 'public'] LOOP
            FOREACH t IN ARRAY ARRAY[{_Q(TABLES)}] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                    IF has_table_privilege(g, 'public.' || t, p)
                       <> (p = 'SELECT' AND g IN ('hyperchat_app', 'hyperchat_readonly')) THEN
                        bad := bad || format('%s %s on %s', g, p, t);
                    END IF;
                END LOOP;
            END LOOP;
            FOREACH f IN ARRAY ARRAY[{_Q(APP_FUNCTIONS + OWNER_ONLY_FUNCTIONS)}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = 'hyperchat_app' AND f IN ({_Q(APP_FUNCTIONS)})) THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0081 stopped: unexpected privileges: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    # The ceiling: only over 0068's untouched seed; the previous row is kept on the CHECK for the downgrade.
    op.execute(f"""
        DO $$
        DECLARE pol public.agency_commission_policy%ROWTYPE; n integer;
        BEGIN
            SELECT count(*) INTO n FROM public.agency_commission_policy;
            SELECT * INTO pol FROM public.agency_commission_policy;
            IF n <> 1 OR pol.ceiling_bp IS NOT NULL THEN
                RAISE EXCEPTION '0081 stopped: agency_commission_policy is not 0068''s seed (rows %, ceiling %); '
                                'nothing was changed', n, pol.ceiling_bp;
            END IF;
            UPDATE public.agency_commission_policy SET ceiling_bp = {HARD_CEILING_BP}, changed_at = now(),
                change_note = 'OD-P8-1 (owner 2026-12-05): the 11 % hard ceiling';
            ALTER TABLE public.agency_commission_policy ADD CONSTRAINT agency_commission_policy_hard_ceiling
                CHECK (ceiling_bp <= {HARD_CEILING_BP});
            EXECUTE format('COMMENT ON CONSTRAINT agency_commission_policy_hard_ceiling ON '
                           'public.agency_commission_policy IS %L', json_build_object(
                               'changed_at', pol.changed_at, 'change_note', pol.change_note)::text);
        END $$
    """)
    op.execute(TABLES_SQL)
    for t in TABLES:  # append-only for every role, the owner too (0067's guard)
        op.execute(f"CREATE TRIGGER {t}_append_only BEFORE UPDATE OR DELETE ON public.{t} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {t}_append_only_truncate BEFORE TRUNCATE ON public.{t} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    for sql in (COST_GUARD_SQL, APPROVAL_GUARD_SQL, PAIR_COST_SQL, WORST_SQL, MARGIN_VIEW_SQL, WARNINGS_SQL):
        op.execute(sql)
    op.execute(f"CREATE TRIGGER {COSTS}_audit BEFORE INSERT ON public.{COSTS} FOR EACH ROW EXECUTE FUNCTION {COST_GUARD}")
    op.execute(f"CREATE TRIGGER {APPROVALS}_audit BEFORE INSERT ON public.{APPROVALS} "
               f"FOR EACH ROW EXECUTE FUNCTION {APPROVAL_GUARD}")
    op.execute(_replace(NEW_SET, [("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")]))

    op.execute(f"REVOKE ALL ON {', '.join('public.' + t for t in TABLES)} FROM {EVERYONE}")
    op.execute(f"GRANT SELECT ON {', '.join('public.' + t for t in TABLES)} TO hyperchat_app, hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(APP_FUNCTIONS + OWNER_ONLY_FUNCTIONS)} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(APP_FUNCTIONS)} TO hyperchat_app")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        DECLARE n bigint; prev json;
        BEGIN
            SELECT (SELECT count(*) FROM public.{COSTS}) + (SELECT count(*) FROM public.{APPROVALS})
                 + (SELECT count(*) FROM public.{MARGINS}) INTO n;
            IF n > 0 THEN
                RAISE EXCEPTION 'downgrade of 0081 stopped: % cost input, loss approval or margin record(s) '
                                '(nothing was changed); the operational rollback is a restore', n;
            END IF;
            SELECT obj_description(oid, 'pg_constraint')::json INTO prev FROM pg_constraint
            WHERE conname = 'agency_commission_policy_hard_ceiling';
            ALTER TABLE public.agency_commission_policy DROP CONSTRAINT agency_commission_policy_hard_ceiling;
            UPDATE public.agency_commission_policy SET ceiling_bp = NULL,
                changed_at = (prev->>'changed_at')::timestamptz, change_note = prev->>'change_note';
        END $$
    """)
    op.execute(_replace(OLD_SET, [("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")]))
    op.execute(f"DROP FUNCTION {MARGIN_VIEW}, {WARNINGS}, {WORST}, {PAIR_COST}")
    for t in reversed(TABLES):
        op.execute(f"DROP TABLE public.{t}")
    op.execute(f"DROP FUNCTION {COST_GUARD}, {APPROVAL_GUARD}")
