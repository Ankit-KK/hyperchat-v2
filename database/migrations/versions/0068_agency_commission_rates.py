"""Partner Program: the admin-negotiated agency commission-rate store, fail-closed (owner go 2026-12-04; CR-12..CR-14,
CR-22, CR-23: commission comes from HyperChat's platform share at a per-creator, admin-negotiated rate under a
finance-validated ceiling, G8).

Revision ID: 0068  (granted by the coordinator, provisional, 2026-12-04)
Revises: 0067 (the shared ledger L1, whose per-creator fee store L-FEE-1 this reads)

Nothing here accrues, posts or pays commission (that is the ledger lane). This revision only stores the negotiated rate
of one affiliation (one agency, one creator), the way L-FEE-1 (PDP v1.2 Amendment A2) stores a creator's platform fee:
admin-only with step-up, effective-dated and prospective only, never edited, every change an immutable record holding
the previous rate, the new rate, the administrator, the reason and the effective time.

Fail-closed while decisions are open:
* agency_commission_policy: a single row holding the ceiling (basis points). It starts NULL: OD-P8 (the ceiling) is
  undecided, and with no ceiling every rate is refused ('no_ceiling'). No runtime role writes it; the owner sets it
  once the decision exists.
* agency_creator_platform_share_bp(affiliation, at): the creator's applicable platform fee in basis points, read from the
  shared ledger's per-creator fee store (L-FEE-1, 0067: ledger_creator_rates; no rate recorded = the 11 % default) by
  the same rule its poster uses: the fee in force AT the commission rate's effective_from (effective-dated, so a fee
  change after that time never validates or invalidates it retroactively). An affiliation whose creator does not exist
  yet (the application not approved) has no fee: refused ('platform_share_unknown').
* The proposed ceiling rule (owner, 12-04, pending OD-P8-1..3): commission_bp <= min(ceiling_bp, creator fee_bp);
  refused codes no_ceiling (ceiling NULL), above_ceiling, zero_fee_creator (fee 0 %, L-AGENCY-1 (a)) and
  above_platform_fee. A later fee CUT below a configured rate is not refused here (OD-P8-3): accrual clamps per
  donation to min(rate, snapshotted fee) in the ledger lane; agency_commission_rate_at returns the configured rate
  UNCLAMPED.
* A rate is refused for a refused affiliation; only an affiliation in review or awaiting its identity check (or later
  active) may carry one.

Objects:
* agency_commission_rates: (affiliation, effective_from) unique; rate_bp 1..10000; previous_rate_bp; set_by; reason.
  No runtime role writes it; a trigger refuses every UPDATE, whoever runs it.
* agency_commission_rate_set(affiliation, actor, rate_bp, effective_from_epoch, reason) (SECURITY DEFINER, EXECUTE
  hyperchat_app): an active admin and a reason, then the checks above, then the step-up action agency.commission.set on
  agency-affiliation:<id> with {rate_bp, effective_from} (epoch seconds) claimed at the write. effective_from must be
  in the future (at most 366 days ahead) and later than the affiliation's latest rate: prospective only.
* agency_commission_rate_at(affiliation, at): the rate in force at a time, or NULL (owner only; for the ledger lane).

Downgrade refuses (changing nothing) while any rate exists or a ceiling is configured.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0068"
down_revision = "0067"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"
RUNTIME = ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_readonly",
           "hyperchat_stepup", "hyperchat_payrecovery", "hyperchat_paymonitor", "hyperchat_alertdelivery",
           "hyperchat_rates", "hyperchat_ledger")  # every runtime role (roles.sql), 0065's and 0067's included
EVERYONE = ", ".join((*RUNTIME, "PUBLIC"))
TABLES = ("agency_commission_rates", "agency_commission_policy")
SET = "public.agency_commission_rate_set(uuid, uuid, integer, bigint, text)"
INTERNAL = ("public.agency_creator_platform_share_bp(uuid, timestamptz)", "public.agency_commission_rate_at(uuid, timestamptz)",
            "public.agency_commission_rates_immutable()")


def _previous():
    path = pathlib.Path(__file__).with_name("0067_ledger_foundation.py")
    spec = importlib.util.spec_from_file_location("_hyperchat_0067_for_0068", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


OLD_ACTIONS = _previous().ACTIONS
DEFAULT_FEE_BP = _previous().DEFAULT_FEE_BP  # the OD-L1 default platform fee (11 %), as 0067 defines it
ACTIONS = OLD_ACTIONS + ("agency.commission.set",)  # app.stepup.canonical.ACTIONS


def _action_check(actions, valid: bool = True) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    quoted = ", ".join(f"'{a}'" for a in actions)
    op.execute(f"ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({quoted})){'' if valid else ' NOT VALID'}")


# After the grants: exactly SELECT on both tables for app and readonly, EXECUTE on the setter for app only, nothing
# else for any runtime role or PUBLIC (0007's default privileges would otherwise leak DML to new roles).
SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; p text; t text; f text; bad text[] := '{{}}';
    BEGIN
        FOREACH g IN ARRAY ARRAY[{", ".join(f"'{r}'" for r in RUNTIME)}, 'public'] LOOP
            FOREACH t IN ARRAY ARRAY[{", ".join(f"'{t}'" for t in TABLES)}] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                    IF has_table_privilege(g, 'public.' || t, p)
                       <> (g IN ('hyperchat_app', 'hyperchat_readonly') AND p = 'SELECT') THEN
                        bad := bad || format('%s %s on %s', g, p, t);
                    END IF;
                END LOOP;
            END LOOP;
            FOREACH f IN ARRAY ARRAY['{SET}', {", ".join(f"'{fn}'" for fn in INTERNAL)}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = 'hyperchat_app' AND f = '{SET}') THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0068 stopped: unexpected privileges: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    op.execute("""
        CREATE TABLE public.agency_commission_policy (
            id boolean PRIMARY KEY DEFAULT true CHECK (id),
            ceiling_bp integer CHECK (ceiling_bp BETWEEN 1 AND 10000),
            changed_at timestamptz NOT NULL DEFAULT now(),
            change_note text CHECK (char_length(change_note) <= 500)
        )
    """)
    op.execute("INSERT INTO public.agency_commission_policy (ceiling_bp, change_note) "
               "VALUES (NULL, 'OD-P8 open: no ceiling, every rate refused')")
    op.execute("""
        CREATE TABLE public.agency_commission_rates (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            affiliation_id uuid NOT NULL REFERENCES public.agency_affiliations(id) ON DELETE RESTRICT,
            agency_id uuid NOT NULL REFERENCES public.agencies(id) ON DELETE RESTRICT,
            rate_bp integer NOT NULL CHECK (rate_bp BETWEEN 1 AND 10000),
            previous_rate_bp integer CHECK (previous_rate_bp BETWEEN 1 AND 10000),
            effective_from timestamptz NOT NULL,
            set_by uuid NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
            reason text NOT NULL CHECK (char_length(btrim(reason)) BETWEEN 1 AND 500),
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (affiliation_id, effective_from),
            CHECK (effective_from > created_at)
        )
    """)
    op.execute("""
        CREATE FUNCTION public.agency_commission_rates_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'an agency commission rate is never changed or removed: set a new one, effective later'
                USING ERRCODE = 'insufficient_privilege';
        END $$
    """)
    # the audit record of a money-relevant setting: no UPDATE, DELETE or TRUNCATE for any role, the owner included
    op.execute("CREATE TRIGGER agency_commission_rates_immutable BEFORE UPDATE OR DELETE "
               "ON public.agency_commission_rates FOR EACH ROW EXECUTE FUNCTION public.agency_commission_rates_immutable()")
    op.execute("CREATE TRIGGER agency_commission_rates_immutable_truncate BEFORE TRUNCATE "
               "ON public.agency_commission_rates FOR EACH STATEMENT "
               "EXECUTE FUNCTION public.agency_commission_rates_immutable()")

    # L-AGENCY-1: the creator's fee from the ledger's fee store, in force at the commission's start (see above).
    op.execute(f"""
        CREATE FUNCTION public.agency_creator_platform_share_bp(p_affiliation uuid, p_at timestamptz)
        RETURNS integer LANGUAGE sql STABLE {DEFINER} AS $$
            SELECT COALESCE((SELECT r.fee_bp FROM public.ledger_creator_rates r
                             WHERE r.streamer_id = s.streamer_id AND r.effective_from <= p_at
                             ORDER BY r.effective_from DESC, r.id DESC LIMIT 1), {DEFAULT_FEE_BP})
            FROM public.agency_affiliations f JOIN public.user_signups s ON s.id = f.signup_id
            WHERE f.id = p_affiliation AND s.streamer_id IS NOT NULL
        $$
    """)
    op.execute(f"""
        CREATE FUNCTION public.agency_commission_rate_at(p_affiliation uuid, p_at timestamptz) RETURNS integer
        LANGUAGE sql STABLE {DEFINER} AS $$
            SELECT rate_bp FROM public.agency_commission_rates
            WHERE affiliation_id = p_affiliation AND effective_from <= p_at
            ORDER BY effective_from DESC LIMIT 1
        $$
    """)
    op.execute(f"""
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
    """)
    _action_check(ACTIONS)

    # ── privileges: 0007's default privileges gave app and worker full DML on the new tables; take it back ──────
    all_tables = ", ".join("public." + t for t in TABLES)
    op.execute(f"REVOKE ALL ON {all_tables} FROM hyperchat_app, hyperchat_worker, hyperchat_readonly")
    op.execute(f"GRANT SELECT ON {all_tables} TO hyperchat_app, hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {SET}, {', '.join(INTERNAL)} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {SET} TO hyperchat_app")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute("""
        DO $$
        DECLARE n bigint; c integer;
        BEGIN
            SELECT count(*) INTO n FROM public.agency_commission_rates;
            SELECT ceiling_bp INTO c FROM public.agency_commission_policy;
            IF n > 0 OR c IS NOT NULL THEN
                RAISE EXCEPTION 'downgrade of 0068 stopped: % rate(s), ceiling % '
                                '(nothing was changed); the operational rollback is a restore', n, c;
            END IF;
        END $$
    """)
    _action_check(OLD_ACTIONS, valid=False)
    op.execute(f"DROP FUNCTION {SET}")
    op.execute("DROP TABLE public.agency_commission_rates")
    op.execute("DROP TABLE public.agency_commission_policy")
    for fn in INTERNAL:
        op.execute(f"DROP FUNCTION {fn}")
