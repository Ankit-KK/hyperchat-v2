"""Partner Program G2: the funds-control eligibility writer (partner-invoicing D1). Fail-closed: the switch is off (no
row), and the funds-control evidence is a SEAM returning NULL until W9 (settlement ingestion) re-renders it, so nothing
becomes invoice-eligible. It writes records only: no code path here sends money.

Revision ID: 9004  (placeholder, number at merge)
Revises: 9002 (agency verification and affiliation activation), on the Partner stack 0078-0082

* agency_finance_switches: owner-only, append-only decision records for 'eligibility' and 'payments' (F4); the newest
  row per switch is in force; NO ROW = OFF. agency_finance_switch_on(switch) reads it (internal).
* agency_funds_control_evidence(donation) -> jsonb: the SEAM (0072's pattern). NULL = funds not confirmed. W9 re-renders
  it with bank-reconciled settlement evidence (Razorpay settlement id + UTR, Stripe transfer id), whatever
  ledger_payout_rules.requires_funds_control says.
* agency_commission_eligibility_post(donation) (SECURITY DEFINER, EXECUTE the poster role only): writes ONE
  agency_commission_eligibility row (0074, unchanged) when ALL hold, otherwise returns the first reason and writes
  nothing:
    the eligibility switch is on ('disabled') / an accrual exists ('no_accrual') / 0080 blocks nothing:
    agency_commission_block_reason(donation) IS NULL ('blocked:<reason>': a hold not lifted, a for-cause hold, a
    withheld decision) / the agency's funds are not held: agency_funds_hold IS NULL ('funds_held:<hold>', OD-P4) /
    the partnership was active AT CHECKOUT: agency_affiliation_was_active(affiliation, donations.created_at), for
    EVERY accrual, 'accrued' ones included ('not_active_at_checkout'). 0073 judges the hold when it POSTS, so a
    donation checked out before the activation but posted after it is stored 'accrued' with no hold and 0080's block
    reason is NULL for it: only this check keeps it out (never retroactive, PDP §3.2 item 7) / the agency is
    verified (9002, 'agency_unverified') / the ledger recognized the gross ('not_recognized'), PAY-15 holds nothing
    ('held'), no open dispute ('disputed', 0075's F-OPEN), no PAY-15 reversal the ledger has not mirrored
    ('reversal_pending') and no ledger reversal the commission has not mirrored ('commission_reversal_pending') / the
    0075 payout rule in force for the provider is payable ('no_rule', 'not_payable') and its holdback has passed
    ('holdback') / funds-control evidence exists ('funds_unconfirmed').
  The row's evidence: the funds-control evidence, the payout rule id, the holdback end, the verification event and the
  activation time. Rows stay append-only; a later reversal lowers the 0074/0080 balance, never deletes eligibility
  (OD-L3).
* agency_commission_eligibility_post_pending(max, after) -> jsonb {"counts", "last"}: ONE PAGE. It visits at most `max`
  accruals with no eligibility row and ledger_entry_id > after (NULL: from the start), in ledger_entry_id order (held
  ones too: a lifted hold makes one eligible), and returns the counts and the last id visited, or "last": NULL when
  the page was not full (done). Each page is one transaction, so the locks one transaction holds stay bounded by
  `max`, and a permanently ineligible accrual never starves a later one. {"counts": {"disabled": 1}, "last": NULL} at
  once while the switch is off. The CLI loops over pages.

Locks, in this order:
* the agencies row FOR SHARE (as 0074's submission): it waits for a suspension or closure, but not for 0073's accrual
  insert, whose foreign key takes FOR KEY SHARE on the same row while the poster holds its per-donation locks;
* 0074's per-agency advisory lock (0080's order for every payability writer: an eligibility row moves the balance);
* the ledger poster's per-donation lock (0067), only TRIED (pg_try_advisory_xact_lock): when the poster or another
  batch holds it, the result is 'busy', nothing is written and the next pass retries. Two batches walking in different
  orders (ledger_post_pending by created_at, this one by ledger_entry_id) therefore never wait on each other.
The payout rule in force and the holdback are read with clock_timestamp() after the locks, so a rule committed while
the writer waited is seen.

The poster role is ONE constant: hyperchat_ledger, the role 0073's posters run as, until the poster's LOGIN role
(hyperchat_ledger_poster, PR 279's 0087, not yet in this chain) is; then only POSTER_ROLE changes (and, as 0087 does,
only the pending walker is granted to it).

Downgrade refuses while any switch row exists.
"""

import importlib.util
import pathlib

from alembic import op

revision = "9004"
down_revision = "9002"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_9004", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RUNTIME = _load("9001_agency_payout_countries.py").RUNTIME
LEDGER_LOCK = _load("0067_ledger_foundation.py").LOCK_SPACE  # ledger_post_donation's key space: one poster per donation
AGENCY_LOCK = _load("0074_agency_invoicing.py").LOCK_SPACE  # 0074's per-agency reservation lock
EVERYONE = ", ".join((*RUNTIME, "PUBLIC"))
POSTER_ROLE = "hyperchat_ledger"  # the ONE role that runs the writer (coordinator Q3; see the docstring)
SWITCHES = ("eligibility", "payments")
POST = "public.agency_commission_eligibility_post(uuid)"
PENDING = "public.agency_commission_eligibility_post_pending(integer, bigint)"
POSTER_FUNCTIONS = (POST, PENDING)
INTERNAL = ("public.agency_finance_switch_on(text)", "public.agency_funds_control_evidence(uuid)")
WRITER = "agency_commission_eligibility_post"
_Q = lambda xs: ", ".join(f"'{x}'" for x in xs)  # noqa: E731

TABLE_SQL = f"""
    CREATE TABLE public.agency_finance_switches (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        switch text NOT NULL CHECK (switch IN ({_Q(SWITCHES)})),
        enabled boolean NOT NULL,
        evidence jsonb NOT NULL CHECK (jsonb_typeof(evidence) = 'object' AND evidence <> '{{}}'::jsonb),
        reason text NOT NULL CHECK (char_length(btrim(reason)) BETWEEN 1 AND 500),
        recorded_by text NOT NULL DEFAULT session_user CHECK (char_length(btrim(recorded_by)) BETWEEN 1 AND 100),
        created_at timestamptz NOT NULL DEFAULT clock_timestamp()
    );
    CREATE INDEX agency_finance_switches_idx ON public.agency_finance_switches (switch, created_at);
    CREATE FUNCTION public.agency_finance_switch_on(p_switch text) RETURNS boolean LANGUAGE sql STABLE
    SET search_path = pg_catalog, pg_temp AS $$
        SELECT COALESCE((SELECT s.enabled FROM public.agency_finance_switches s WHERE s.switch = p_switch
                         ORDER BY s.created_at DESC, s.id DESC LIMIT 1), false)
    $$;
    -- SEAM (G2, coordinator Q2): W9 re-renders this with bank-reconciled settlement evidence; NULL = not confirmed
    CREATE FUNCTION public.agency_funds_control_evidence(p_donation uuid) RETURNS jsonb LANGUAGE sql STABLE
    SET search_path = pg_catalog, pg_temp AS $$ SELECT NULL::jsonb $$
"""

POST_SQL = f"""
    CREATE FUNCTION {POST.replace('(uuid)', '(p_donation uuid)')} RETURNS text LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE k public.agency_commission_accruals%ROWTYPE; g public.agencies%ROWTYPE; d record; f record; s record;
            r record; v_kv bigint; v_until timestamptz; v_ver uuid; v_funds jsonb; v_block text; v_hold text;
    BEGIN
        IF p_donation IS NULL THEN
            RAISE EXCEPTION 'a donation is required' USING ERRCODE = 'invalid_parameter_value';
        ELSIF NOT public.agency_finance_switch_on('eligibility') THEN
            RETURN 'disabled';
        END IF;
        SELECT * INTO k FROM public.agency_commission_accruals WHERE donation_id = p_donation;
        IF NOT FOUND THEN
            RETURN 'no_accrual';
        END IF;
        -- the lock order (module docstring): the agencies row FOR SHARE, 0074's lock, then the poster's lock, tried
        SELECT * INTO g FROM public.agencies WHERE id = k.agency_id FOR SHARE;
        PERFORM pg_advisory_xact_lock({AGENCY_LOCK}, hashtext(g.id::text));
        IF NOT pg_try_advisory_xact_lock({LEDGER_LOCK}, hashtext(p_donation::text)) THEN
            RETURN 'busy';  -- the poster or another batch holds this donation: nothing written, the next pass retries
        END IF;
        IF EXISTS (SELECT 1 FROM public.agency_commission_eligibility WHERE donation_id = p_donation) THEN
            RETURN 'already_eligible';
        END IF;
        v_block := public.agency_commission_block_reason(p_donation);  -- 0080: holds, for-cause, withheld
        IF v_block IS NOT NULL THEN
            RETURN 'blocked:' || v_block;
        END IF;
        v_hold := public.agency_funds_hold(g.id);  -- OD-P4: a suspension holds eligibility, also for 'accrued' rows
        IF v_hold IS NOT NULL THEN
            RETURN 'funds_held:' || v_hold;
        END IF;
        SELECT x.created_at, pr.hold, COALESCE(pr.flags, '{{}}') AS flags, e.reversed_after_paise INTO d
            FROM public.donations x
            LEFT JOIN public.donation_reversals pr ON pr.donation_id = x.id
            LEFT JOIN LATERAL (
                SELECT ce.reversed_after_paise FROM public.donation_credit_events ce
                WHERE ce.donation_id = x.id AND ce.reversed_after_paise IS NOT NULL
                ORDER BY ce.id DESC LIMIT 1) e ON true
            WHERE x.id = p_donation;
        IF NOT FOUND THEN
            RETURN 'absent';
        END IF;
        -- EVERY accrual, 'accrued' ones too: 0073 judged the partnership when it posted, not at checkout
        IF NOT public.agency_affiliation_was_active(k.affiliation_id, d.created_at) THEN
            RETURN 'not_active_at_checkout';  -- never retroactive (PDP §3.2 item 7)
        ELSIF NOT public.agency_verified(g.id) THEN
            RETURN 'agency_unverified';
        END IF;
        SELECT l.provider, t.o_gross_minor AS g, t.o_reversed_minor AS rg, NULLIF(t.o_source_version, 0) AS v INTO s
            FROM public.ledger_entries l CROSS JOIN public.ledger_reversal_state(p_donation) t
            WHERE l.donation_id = p_donation AND l.entry_kind = 'gross_recognized';
        IF NOT FOUND THEN
            RETURN 'not_recognized';
        ELSIF d.hold IS NOT NULL THEN
            RETURN 'held';
        ELSIF 'F-OPEN' = ANY (d.flags) THEN
            RETURN 'disputed';
        ELSIF LEAST(GREATEST(COALESCE(d.reversed_after_paise, 0), 0), s.g) <> s.rg THEN
            RETURN 'reversal_pending';  -- PAY-15 moved and the ledger has not mirrored it (0073's test)
        END IF;
        SELECT max(l.source_version) INTO v_kv FROM public.ledger_entries l
            WHERE l.donation_id = p_donation AND l.entry_kind = 'component_reversal' AND l.component = 'commission';
        IF s.v IS NOT NULL AND s.v IS DISTINCT FROM v_kv THEN
            RETURN 'commission_reversal_pending';  -- the commission has not followed the ledger's newest step
        END IF;
        SELECT x.id, x.payable, x.holdback_days INTO r FROM public.ledger_payout_rules x
            WHERE x.provider = s.provider AND x.effective_from <= clock_timestamp()  -- after the locks
            ORDER BY x.effective_from DESC, x.id DESC LIMIT 1;
        IF NOT FOUND THEN
            RETURN 'no_rule';
        ELSIF NOT r.payable THEN
            RETURN 'not_payable';
        END IF;
        v_until := d.created_at + make_interval(days => r.holdback_days);
        IF v_until > clock_timestamp() THEN
            RETURN 'holdback';
        END IF;
        v_funds := public.agency_funds_control_evidence(p_donation);
        IF v_funds IS NULL OR jsonb_typeof(v_funds) <> 'object' OR v_funds = '{{}}'::jsonb THEN
            RETURN 'funds_unconfirmed';  -- G2: bank-reconciled settlement, never assumed
        END IF;
        SELECT v.id INTO v_ver FROM public.agency_payee_verifications v WHERE v.agency_id = g.id
            ORDER BY v.verified_at DESC, v.id DESC LIMIT 1;
        SELECT a.activated_at INTO f FROM public.agency_affiliations a WHERE a.id = k.affiliation_id;
        INSERT INTO public.agency_commission_eligibility (donation_id, evidence, recorded_by)
        VALUES (p_donation, jsonb_build_object('funds_control', v_funds, 'payout_rule_id', r.id,
                                               'holdback_until', v_until, 'verification_id', v_ver,
                                               'activated_at', f.activated_at), '{WRITER}');
        RETURN 'eligible';
    END $$
"""

PENDING_SQL = f"""
    CREATE FUNCTION {PENDING.replace('(integer, bigint)', '(p_max integer, p_after bigint)')} RETURNS jsonb
    LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE r record; v_out text; v_visited integer := 0; v_last bigint; v_counts jsonb := '{{}}'::jsonb;
    BEGIN
        IF p_max IS NULL OR p_max < 1 OR p_max > 1000 THEN
            RAISE EXCEPTION 'max is between 1 and 1000' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        IF NOT public.agency_finance_switch_on('eligibility') THEN
            RETURN jsonb_build_object('counts', jsonb_build_object('disabled', 1), 'last', NULL);
        END IF;
        -- one page: at most p_max VISITED (not written), so the locks of this transaction stay bounded
        FOR r IN
            SELECT k.donation_id, k.ledger_entry_id FROM public.agency_commission_accruals k
            WHERE k.ledger_entry_id > COALESCE(p_after, -1)
              AND NOT EXISTS (SELECT 1 FROM public.agency_commission_eligibility e WHERE e.donation_id = k.donation_id)
            ORDER BY k.ledger_entry_id
            LIMIT p_max
        LOOP
            v_out := public.agency_commission_eligibility_post(r.donation_id);
            v_counts := jsonb_set(v_counts, ARRAY[v_out], to_jsonb(COALESCE((v_counts ->> v_out)::integer, 0) + 1));
            v_visited := v_visited + 1;
            v_last := r.ledger_entry_id;
        END LOOP;
        RETURN jsonb_build_object('counts', v_counts, 'last', CASE WHEN v_visited = p_max THEN v_last END);
    END $$
"""

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; p text; f text; bad text[] := '{{}}';
    BEGIN
        FOREACH g IN ARRAY ARRAY[{_Q(RUNTIME)}, 'public'] LOOP
            FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                IF has_table_privilege(g, 'public.agency_finance_switches', p)
                   <> (g = 'hyperchat_readonly' AND p = 'SELECT') THEN
                    bad := bad || format('%s %s on agency_finance_switches', g, p);
                END IF;
            END LOOP;
            FOREACH f IN ARRAY ARRAY[{_Q(POSTER_FUNCTIONS + INTERNAL)}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = '{POSTER_ROLE}' AND f IN ({_Q(POSTER_FUNCTIONS)})) THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '9004 stopped: unexpected privileges: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    op.execute(TABLE_SQL)
    op.execute("CREATE TRIGGER agency_finance_switches_append_only BEFORE UPDATE OR DELETE ON "
               "public.agency_finance_switches FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute("CREATE TRIGGER agency_finance_switches_append_only_truncate BEFORE TRUNCATE ON "
               "public.agency_finance_switches FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(POST_SQL)
    op.execute(PENDING_SQL)
    op.execute(f"REVOKE ALL ON public.agency_finance_switches FROM {EVERYONE}")
    op.execute("GRANT SELECT ON public.agency_finance_switches TO hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(POSTER_FUNCTIONS + INTERNAL)} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(POSTER_FUNCTIONS)} TO {POSTER_ROLE}")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.agency_finance_switches) THEN
                RAISE EXCEPTION 'downgrade of 9004 stopped: % finance switch record(s) (nothing was changed); '
                                'the operational rollback is a restore', (SELECT count(*) FROM public.agency_finance_switches);
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {PENDING}, {POST}")
    op.execute("DROP TABLE public.agency_finance_switches")
    op.execute(f"DROP FUNCTION {', '.join(INTERNAL)}")
