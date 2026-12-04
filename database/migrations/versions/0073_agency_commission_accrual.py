"""Partner Program: agency commission accrual, shadow and fail-closed (register item "Commission accounting", coordinator
go 2026-12-04). Accrues; never invoices, pays or records a payment.

Revision ID: 0073  (provisional; the final number is set at PR time, after 0068-0071 land)
Revises: 0070 (termination: agency_commission_rate_at ends at the termination time)

Per donation, once the shared ledger (0067) has recognized it:
* the rate: agency_commission_rate_at(affiliation, the donation's checkout time) of the creator's one affiliation
  (0068/0070; NULL from termination on, OD-P5: accrual stops there and nothing accrued before is cancelled). While
  OD-P8 is open the ceiling is NULL, no rate can be set, and nothing accrues; tests seed rates as the owner.
* the clamp (OD-P8-3 option a): applied_bp = min(agency rate, the creator fee SNAPSHOTTED on the donation's
  gross_recognized row), never a fresh fee lookup. A 0 % creator accrues nothing (L-AGENCY-1 option a).
* the amount: the ledger's own pinned rounding rule ledger_rule_tds(gross, applied_bp) (round half away from zero of
  gross x bp / 10000, the arithmetic a commission needs), in minor units and INR paise separately, each capped at that
  donation's platform_allocation (rate = fee with a .5 fraction would otherwise exceed the platform share by 1).
* the posting: one ledger_entries row agency_commission_accrued / commission, source_version 0, agreement_id = the
  affiliation, rate_bp = applied_bp, under the poster's own advisory lock key (one poster per donation at a time).
  A sibling definer, NOT a replacement of the pinned 0067 posters (the ledger lane replaces those in 0072).
* agency_commission_accruals (append-only for every role): the partner-side record of the same accrual, with
  state 'accrued' or 'on_hold' judged at posting time (OD-P4 open): on hold while the agency is not active (suspended
  or closed) or the affiliation is not active (no affiliation is active until G7, the identity check, exists: every
  accrual is on hold today). Nothing releases a hold.

Commission reversal (coordinator 2026-12-04, register item "Refund reversals"): once per ledger reversal step (its
source_version, the PAY-15 event the ledger mirrored), exactly once, a component_reversal on component 'commission'
brings the commission net of reversals to the accrual rule replayed on what remains:
min(ledger_rule_tds(gross - reversed gross, applied_bp), platform - reversed platform), minor units and INR paise each.
Refunds, lost disputes and their reverts (a negative step) all follow the ledger, so L2 holds at every step. A zero
step is posted too: the version is the watermark. agreement_id and rate_bp are the accrual's.

Writes nothing (and says why) for: a donation PAY-15 holds ('held', as the ledger's poster); a donation whose PAY-15
reversal the ledger has not mirrored yet ('reversal_pending': never run ahead of the ledger; it resolves on the next
call once the ledger posts); a creator with more than one affiliation carrying a rate (unreachable today:
user_signups.streamer_id and agency_affiliations.signup_id are both UNIQUE; kept fail-closed); a donation not yet
recognized by the ledger. When 0072 (#257) lands, the reversal and platform reads switch to ledger_reversal_state.

Downgrade refuses (changing nothing) while any accrual or commission entry exists.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0073"
down_revision = "0070"  # TODO(coordinator): "0072" (the ledger reversal postings) once it exists
branch_labels = None
depends_on = None


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_0073", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_LEDGER = _load("0067_ledger_foundation.py")
LOCK_SPACE = _LEDGER.LOCK_SPACE  # the ledger poster's key space and key: never concurrent with ledger_post_donation
RUNTIME = _load("0070_agency_termination.py").RUNTIME
EVERYONE = ", ".join((*RUNTIME, "PUBLIC"))
POST = "public.agency_commission_post(uuid)"
PENDING = "public.agency_commission_post_pending(integer)"

TABLE_SQL = """
    CREATE TABLE public.agency_commission_accruals (
        donation_id uuid PRIMARY KEY,  -- no FK, as ledger_entries: L4 proves the donation
        affiliation_id uuid NOT NULL REFERENCES public.agency_affiliations(id) ON DELETE RESTRICT,
        agency_id uuid NOT NULL REFERENCES public.agencies(id) ON DELETE RESTRICT,
        streamer_id uuid NOT NULL,
        currency character(3) NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
        rate_bp integer NOT NULL CHECK (rate_bp BETWEEN 1 AND 10000),
        fee_bp integer NOT NULL CHECK (fee_bp BETWEEN 1 AND 10000),
        applied_bp integer NOT NULL CHECK (applied_bp = LEAST(rate_bp, fee_bp)),
        amount_minor bigint NOT NULL CHECK (amount_minor >= 0),
        amount_inr_paise bigint NOT NULL CHECK (amount_inr_paise >= 0),
        state text NOT NULL CHECK (state IN ('accrued', 'on_hold')),
        hold_reason text CHECK (hold_reason IN ('agency_suspended', 'agency_closed', 'affiliation_not_active')),
        ledger_entry_id bigint NOT NULL UNIQUE,  -- no FK: an RI trigger on ledger_entries is not ours to add
        posted_at timestamptz NOT NULL DEFAULT now(),
        CHECK ((state = 'on_hold') = (hold_reason IS NOT NULL))
    )
"""

POST_SQL = f"""
    CREATE FUNCTION {POST.replace('(uuid)', '(p_donation uuid)')} RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        d record;
        s record;
        a record;
        c record;
        r record;
        v_applied integer;
        v_k bigint;
        v_ki bigint;
        v_digest text;
        v_entry bigint;
        v_hold text;
        v_tk bigint;
        v_tki bigint;
        v_out text := 'unchanged';
    BEGIN
        IF p_donation IS NULL THEN
            RAISE EXCEPTION 'a donation is required' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        PERFORM pg_advisory_xact_lock({LOCK_SPACE}, hashtext(p_donation::text));  -- ledger_post_donation's own lock
        -- PAY-15's settled state in one statement: checkout time, the newest cumulative reversal, the current hold
        SELECT x.created_at, e.reversed_after_paise, pr.hold
            INTO d FROM public.donations x
            LEFT JOIN LATERAL (
                SELECT ce.reversed_after_paise FROM public.donation_credit_events ce
                WHERE ce.donation_id = x.id AND ce.reversed_after_paise IS NOT NULL
                ORDER BY ce.id DESC LIMIT 1) e ON true
            LEFT JOIN public.donation_reversals pr ON pr.donation_id = x.id
            WHERE x.id = p_donation;
        IF NOT FOUND THEN
            RETURN 'absent';
        END IF;
        -- the ledger's recognition and its cumulative reversal state (gross and platform, minor and INR)
        SELECT l.streamer_id, l.currency, l.provider, l.account, l.provider_payment_id, l.exchange_rate_id,
               l.exchange_rate_inr, l.fee_bp, l.amount_minor AS g, l.amount_inr_paise AS gi, p.amount_minor AS p,
               p.amount_inr_paise AS pi
            INTO s FROM public.ledger_entries l
            JOIN public.ledger_entries p ON p.donation_id = l.donation_id AND p.entry_kind = 'platform_allocation'
            WHERE l.donation_id = p_donation AND l.entry_kind = 'gross_recognized';
        IF NOT FOUND THEN
            RETURN 'not_recognized';  -- the ledger recognizes first (ledger_post_donation)
        END IF;
        IF d.hold IS NOT NULL THEN
            RETURN 'held';  -- frozen while PAY-15 holds it, as the ledger's poster
        END IF;
        SELECT max(l.source_version) FILTER (WHERE l.component = 'gross') AS v,
               COALESCE(sum(l.amount_minor) FILTER (WHERE l.component = 'gross'), 0)::bigint AS rg,
               COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.component = 'gross'), 0)::bigint AS rgi,
               COALESCE(sum(l.amount_minor) FILTER (WHERE l.component = 'platform'), 0)::bigint AS rp,
               COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.component = 'platform'), 0)::bigint AS rpi,
               max(l.source_version) FILTER (WHERE l.component = 'commission') AS kv,
               COALESCE(sum(l.amount_minor) FILTER (WHERE l.component = 'commission'), 0)::bigint AS rk,
               COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.component = 'commission'), 0)::bigint AS rki
            INTO r FROM public.ledger_entries l
            WHERE l.donation_id = p_donation AND l.entry_kind = 'component_reversal';
        IF LEAST(GREATEST(COALESCE(d.reversed_after_paise, 0), 0), s.g) <> r.rg THEN
            RETURN 'reversal_pending';  -- PAY-15 moved and the ledger has not mirrored it yet: never run ahead of it
        END IF;

        SELECT k.applied_bp AS bp, k.affiliation_id, k.amount_minor AS k, k.amount_inr_paise AS ki INTO c
            FROM public.agency_commission_accruals k WHERE k.donation_id = p_donation;
        IF NOT FOUND THEN
            SELECT count(*) OVER () AS n, x.* INTO a FROM (
                SELECT f.id, f.agency_id, f.state, g.status AS agency_status,
                       public.agency_commission_rate_at(f.id, d.created_at) AS rate_bp
                FROM public.agency_affiliations f
                JOIN public.user_signups u ON u.id = f.signup_id
                JOIN public.agencies g ON g.id = f.agency_id
                WHERE u.streamer_id = s.streamer_id AND f.state <> 'refused') x
                WHERE x.rate_bp IS NOT NULL
                LIMIT 1;
            IF NOT FOUND THEN
                RETURN 'no_rate';  -- no affiliation, no rate in force at checkout, or terminated before it (OD-P5)
            END IF;
            IF a.n > 1 THEN
                RETURN 'refused_ambiguous';  -- one creator, two agencies with a rate: never guess whose commission
            END IF;
            IF s.fee_bp = 0 THEN
                RETURN 'zero_fee';  -- L-AGENCY-1 (a): no platform share, no commission
            END IF;
            v_applied := LEAST(a.rate_bp, s.fee_bp);  -- OD-P8-3 (a): clamped to the SNAPSHOTTED fee
            v_k := LEAST(public.ledger_rule_tds(s.g, v_applied), s.p);
            v_ki := LEAST(public.ledger_rule_tds(s.gi, v_applied), s.pi);
            v_hold := CASE WHEN a.agency_status = 'suspended' THEN 'agency_suspended'
                           WHEN a.agency_status <> 'active' THEN 'agency_closed'
                           WHEN a.state <> 'active' THEN 'affiliation_not_active' END;  -- 'active' arrives with G7
            SELECT md5(string_agg(p.prosrc, '|' ORDER BY p.proname)) INTO v_digest FROM pg_catalog.pg_proc p
                WHERE p.pronamespace = 'public'::regnamespace AND p.proname IN ('ledger_rule_creator', 'ledger_rule_tds');
            INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, amount_minor,
                    amount_inr_paise, provider, account, provider_payment_id, exchange_rate_id, exchange_rate_inr,
                    source_version, agreement_id, rate_bp, rule_digest)
                VALUES (p_donation, s.streamer_id, 'agency_commission_accrued', 'commission', s.currency, v_k, v_ki,
                        s.provider, s.account, s.provider_payment_id, s.exchange_rate_id, s.exchange_rate_inr, 0, a.id,
                        v_applied, v_digest)
                RETURNING id INTO v_entry;
            INSERT INTO public.agency_commission_accruals (donation_id, affiliation_id, agency_id, streamer_id, currency,
                    rate_bp, fee_bp, applied_bp, amount_minor, amount_inr_paise, state, hold_reason, ledger_entry_id)
                VALUES (p_donation, a.id, a.agency_id, s.streamer_id, s.currency, a.rate_bp, s.fee_bp, v_applied, v_k,
                        v_ki, CASE WHEN v_hold IS NULL THEN 'accrued' ELSE 'on_hold' END, v_hold, v_entry);
            v_out := CASE WHEN v_hold IS NULL THEN 'accrued' ELSE 'on_hold' END;
            SELECT v_applied AS bp, a.id AS affiliation_id, v_k AS k, v_ki AS ki INTO c;
        END IF;

        -- commission reversal: one step per ledger reversal step (its source_version), exactly once; the cumulative
        -- target replays the accrual rule on what remains, min(rule(gross left, bp), platform left), minor and INR
        IF r.v IS NULL OR r.v IS NOT DISTINCT FROM r.kv THEN
            RETURN v_out;
        END IF;
        v_tk := c.k - LEAST(public.ledger_rule_tds(s.g - r.rg, c.bp), s.p - r.rp);
        v_tki := c.ki - LEAST(public.ledger_rule_tds(s.gi - r.rgi, c.bp), s.pi - r.rpi);
        IF v_digest IS NULL THEN
            SELECT md5(string_agg(p.prosrc, '|' ORDER BY p.proname)) INTO v_digest FROM pg_catalog.pg_proc p
                WHERE p.pronamespace = 'public'::regnamespace AND p.proname IN ('ledger_rule_creator', 'ledger_rule_tds');
        END IF;
        INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, amount_minor,
                amount_inr_paise, provider, account, provider_payment_id, exchange_rate_id, exchange_rate_inr,
                source_version, reversed_target_minor, agreement_id, rate_bp, rule_digest)
            VALUES (p_donation, s.streamer_id, 'component_reversal', 'commission', s.currency, v_tk - r.rk,
                    v_tki - r.rki, s.provider, s.account, s.provider_payment_id, s.exchange_rate_id, s.exchange_rate_inr,
                    r.v, r.rg, c.affiliation_id, c.bp, v_digest);  -- a zero step too: the watermark is the version
        RETURN CASE v_out WHEN 'unchanged' THEN 'reversed' ELSE v_out || '_reversed' END;
    END $$
"""

PENDING_SQL = f"""
    CREATE FUNCTION {PENDING.replace('(integer)', '(p_max integer)')} RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        r record;
        v_out text;
        v_posted integer := 0;
        v_counts jsonb := '{{}}'::jsonb;
    BEGIN
        IF p_max IS NULL OR p_max < 1 OR p_max > 1000 THEN
            RAISE EXCEPTION 'max is between 1 and 1000' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        -- shortcut: rescans every recognized, unaccrued donation of an affiliated creator per call (held and
        -- no-rate ones too); fine at shadow volume, a watermark when commission runs at launch volume
        FOR r IN
            SELECT l.donation_id FROM public.ledger_entries l
            WHERE l.entry_kind = 'gross_recognized'
              AND CASE WHEN EXISTS (SELECT 1 FROM public.agency_commission_accruals c
                                    WHERE c.donation_id = l.donation_id)
                  -- accrued: a ledger reversal step the commission has not mirrored yet
                  THEN EXISTS (SELECT 1 FROM public.ledger_entries g
                               WHERE g.donation_id = l.donation_id AND g.entry_kind = 'component_reversal'
                                 AND g.component = 'gross'
                                 AND NOT EXISTS (SELECT 1 FROM public.ledger_entries k
                                                 WHERE k.donation_id = g.donation_id
                                                   AND k.entry_kind = 'component_reversal'
                                                   AND k.component = 'commission'
                                                   AND k.source_version >= g.source_version))
                  -- not accrued: a creator with an affiliation
                  ELSE EXISTS (SELECT 1 FROM public.agency_affiliations f JOIN public.user_signups u ON u.id = f.signup_id
                               WHERE u.streamer_id = l.streamer_id AND f.state <> 'refused') END
            ORDER BY l.id
        LOOP
            v_out := public.agency_commission_post(r.donation_id);
            v_counts := jsonb_set(v_counts, ARRAY[v_out], to_jsonb(COALESCE((v_counts ->> v_out)::integer, 0) + 1));
            IF v_out IN ('accrued', 'on_hold', 'reversed', 'accrued_reversed', 'on_hold_reversed') THEN
                v_posted := v_posted + 1;
                EXIT WHEN v_posted >= p_max;
            END IF;
        END LOOP;
        RETURN v_counts;
    END $$
"""

# After the grants: SELECT on the accruals for readonly only, EXECUTE on the two posters for hyperchat_ledger only;
# any other privilege of a runtime role or PUBLIC stops the migration.
SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; p text; f text; bad text[] := '{{}}';
    BEGIN
        FOREACH g IN ARRAY ARRAY[{", ".join(f"'{r}'" for r in RUNTIME)}, 'public'] LOOP
            FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                IF has_table_privilege(g, 'public.agency_commission_accruals', p)
                   <> (g = 'hyperchat_readonly' AND p = 'SELECT') THEN
                    bad := bad || format('%s %s on agency_commission_accruals', g, p);
                END IF;
            END LOOP;
            FOREACH f IN ARRAY ARRAY['{POST}', '{PENDING}'] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = 'hyperchat_ledger') THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0073 stopped: unexpected privileges: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    op.execute(TABLE_SQL)
    op.execute("CREATE INDEX agency_commission_accruals_agency_idx ON public.agency_commission_accruals "
               "(agency_id, posted_at)")
    # append-only for every role, the owner too: the ledger's own guard function (0067), unchanged
    op.execute("CREATE TRIGGER agency_commission_accruals_append_only BEFORE UPDATE OR DELETE "
               "ON public.agency_commission_accruals FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute("CREATE TRIGGER agency_commission_accruals_append_only_truncate BEFORE TRUNCATE "
               "ON public.agency_commission_accruals FOR EACH STATEMENT "
               "EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(POST_SQL)
    op.execute(PENDING_SQL)
    op.execute(f"REVOKE ALL ON public.agency_commission_accruals FROM {EVERYONE}")
    op.execute("GRANT SELECT ON public.agency_commission_accruals TO hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {POST}, {PENDING} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {POST}, {PENDING} TO hyperchat_ledger")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.agency_commission_accruals)
               OR EXISTS (SELECT 1 FROM public.ledger_entries WHERE component = 'commission') THEN
                RAISE EXCEPTION 'commission downgrade refused: accruals exist (rollback of posted commission is a '
                                'restore)';
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {PENDING}, {POST}")
    op.execute("DROP TABLE public.agency_commission_accruals")
