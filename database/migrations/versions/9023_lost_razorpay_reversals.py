"""Q92-G4 (Q-106 build, placeholder 9023): a Razorpay refund or dispute whose webhook never arrives is found, blocks its
donation's payout and is alerted.

Revision ID: 9023
Revises: 0128

Before: only Stripe had a reconciler (0088, 0128). A Razorpay refund or dispute whose event was lost was seen by no
monitor, alert or payout block; the creator's share of money that had gone back stayed payable (Q92-G4).

Now (design Q92-MONITOR-AND-OWNER-RECORD r2, section 1). app.paymonitor lists Razorpay's refunds and disputes: the new
ones every run, and once a day again those of the last 50 (refunds) and 180 (disputes) days, because the lists select by
creation time and a refund can change later. payment_razorpay_reconciler_record stores what was listed:
* stripe_reconciler_findings, _last_seen and _resolutions serve both providers (the names stay). Their id rules also
  accept Razorpay's; a finding gains provider, phase, account and live/test mode, last_seen gains phase.
* A listed object agrees when the current signed evidence of its id (payment_integrity_current, not conflicting) has
  the same status, phase, currency and EXACTLY the same amount. Anything else is a finding, also a status Razorpay
  invents later (the evidence tables cannot hold it).
* A finding stands while it has no owner resolution, it is still what Razorpay showed last, and the current evidence
  neither agrees nor was created by Razorpay after that listing. The last part is needed because older objects are
  listed once a day only: a later signed event would otherwise look like a difference until the next listing. It uses
  the event's own time, so a late resend of an OLDER event ends nothing.
* razorpay_reconciler_runs: each listing's span and the contiguous watermark (as 0088 keeps Stripe's), or a complete
  "again" listing, or a failure. It is separate from payment_monitor_runs on purpose: a failed refund listing closes the
  Razorpay PAYOUT gate (reconciler_gap), never Razorpay checkout.
Changed, with the rest of each body as before: payment_payout_block_rows (reconciler_unmatched also for a Razorpay
donation), payment_payout_gate (reconciler_gap for Razorpay) and payment_reconciler_record (Stripe: alerts its own
provider's findings only, and stores the key's mode). It writes no evidence, donation or ledger row. The downgrade
refuses while a Razorpay finding, listing or run exists.
"""

import importlib.util
import pathlib
import types

from alembic import op

revision = "9023"
down_revision = "0128"
branch_labels = None
depends_on = None


def _sibling(name: str) -> types.ModuleType:
    (path,) = pathlib.Path(__file__).parent.glob(f"{name}_*.py")
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name}_for_9023", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _once(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, old[:80]
    return text.replace(old, new, 1)


_M84, _M88, _M97, _M128 = _sibling("0084"), _sibling("0088"), _sibling("0097"), _sibling("0128")
EVERYONE = _M128.EVERYONE
SEC, INVALID = _M88.SEC, _M88.INVALID
RECORD, BLOCK_ROWS, GATE = _M88.RECORD, _M88.BLOCK_ROWS, _M84.GATE
RZ_RECORD = ("public.payment_razorpay_reconciler_record(jsonb,timestamp with time zone,timestamp with time zone,text)")
RZ_COVERAGE = "public.payment_razorpay_coverage()"
FINDINGS, LAST_SEEN, RUNS = ("stripe_reconciler_findings", "stripe_reconciler_last_seen", "razorpay_reconciler_runs")
GAP_MINUTES = _M88.COVERAGE_GAP_MINUTES  # the new listing's watermark must reach within this of now
AGAIN_HOURS = 48  # the daily listing of older objects
# the bodies this revision replaces, as registered at heads 0128 and 0088 (app.payments.verify HEAD_DELTAS)
PINS_BEFORE = {"payment_reconciler_record": "3ce3edc48159aa51e67db37ebf9828d7",
               "payment_payout_block_rows": "aa83a4bdbe16c10131a5f59b15ccb8fd",
               "payment_payout_gate": "af11c166bb52a129b42396a87b7064eb"}
RZ_REF = "^(rfnd|disp)_[A-Za-z0-9]{1,40}$"
RZ_PAYMENT = "^pay_[A-Za-z0-9]{1,40}$"
STRIPE_REF, PI_PATTERN = _M128._M71.STRIPE_REF, _M128._M71.PI_PATTERN
V2_RAZORPAY_PAID = _M84.V2_PAID + " AND d.payment_provider = 'razorpay'"


def _rz_state(c: str, kind: str, ref: str, status: str, phase: str, amount: str, currency: str) -> str:
    """Current evidence row `c` is exactly this Razorpay state."""
    return (f"{c}.provider_ref = {ref} AND {c}.kind = {kind} AND NOT {c}.conflicting AND {c}.status = {status} "
            f"AND {c}.phase IS NOT DISTINCT FROM {phase} AND {c}.currency = {currency} AND {c}.amount_paise = {amount}")


def _rz_unmatched(f: str) -> str:
    """Razorpay finding `f` stands (the module docstring's rule). Its ids belong to Razorpay alone (0071's checks)."""
    same = _rz_state("c", f"{f}.kind", f"{f}.provider_ref", f"{f}.provider_status", f"{f}.phase", f"{f}.amount",
                     f"{f}.currency")
    return f"""NOT EXISTS (SELECT 1 FROM public.stripe_reconciler_resolutions sr WHERE sr.finding_id = {f}.id)
                  AND NOT EXISTS (SELECT 1 FROM public.{LAST_SEEN} ls
                                  WHERE ls.provider_ref = {f}.provider_ref
                                  AND (ls.provider_status, ls.phase, ls.amount, ls.currency)
                                      IS DISTINCT FROM ({f}.provider_status, {f}.phase, {f}.amount, {f}.currency))
                  AND NOT EXISTS (SELECT 1 FROM public.payment_integrity_current c WHERE {same})
                  AND NOT EXISTS (SELECT 1 FROM public.payment_integrity_current c
                                  JOIN public.{LAST_SEEN} ls ON ls.provider_ref = c.provider_ref
                                  WHERE c.provider_ref = {f}.provider_ref AND NOT c.conflicting
                                    AND c.provider_event_at > ls.seen_at)"""


RECORD_BEFORE = _M128.RECORD_NEW
RECORD_NEW = _once(RECORD_BEFORE, """provider_status,
                                                           amount, currency)
            VALUES (v_kind, v_ref, v_pi, v_status, v_amount, v_currency) ON CONFLICT DO NOTHING;""",
                   """provider_status,
                                                           amount, currency, mode)
            VALUES (v_kind, v_ref, v_pi, v_status, v_amount, v_currency, e ->> 'mode') ON CONFLICT DO NOTHING;""")
RECORD_NEW = _once(RECORD_NEW, "WHERE f.first_seen_at < v_last AND", "WHERE f.provider = 'stripe' AND f.first_seen_at < v_last AND")
BLOCK_ROWS_BEFORE = _M128.BLOCK_ROWS_NEW
BLOCK_ROWS_NEW = _once(BLOCK_ROWS_BEFORE, """        ) AS x(reason, amount, ref, since) ON true""", f"""            UNION ALL
            -- Q92-G4: the same for Razorpay
            SELECT 'reconciler_unmatched', p.captured, NULL, min(rz.first_seen_at)
            FROM public.{FINDINGS} rz
            WHERE p.provider = 'razorpay' AND rz.provider_payment_id = p.provider_payment_id AND {_rz_unmatched("rz")}
            HAVING count(*) > 0
        ) AS x(reason, amount, ref, since) ON true""")
GATE_BEFORE = _M88.GATE_NEW
_STRIPE_GAP = f"IF p = 'stripe' AND (SELECT c.gap FROM {_M88.COVERAGE} c) THEN"
GATE_NEW = _once(GATE_BEFORE, _STRIPE_GAP, f"""IF p = 'razorpay' AND (SELECT c.gap FROM {RZ_COVERAGE} c) THEN  -- Q92-G4
                v_reasons := v_reasons || 'reconciler_gap'::text;
            END IF;
            {_STRIPE_GAP}""")

RUNS_SQL = f"""
    CREATE TABLE public.{RUNS} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        finished_at timestamptz NOT NULL DEFAULT now(),
        ok boolean NOT NULL,
        error text CHECK (error ~ '^[a-z0-9_]{{1,64}}$'),
        again boolean NOT NULL DEFAULT false,
        listed integer NOT NULL CHECK (listed >= 0),
        covered_from timestamptz,
        covered_through timestamptz,
        watermark timestamptz,
        CONSTRAINT razorpay_reconciler_runs_error_iff_failed CHECK (ok = (error IS NULL)),
        CONSTRAINT razorpay_reconciler_runs_coverage CHECK (CASE WHEN ok AND NOT again
            THEN covered_from IS NOT NULL AND covered_through IS NOT NULL AND covered_from < covered_through
                 AND watermark IS NOT NULL
            ELSE covered_from IS NULL AND covered_through IS NULL AND watermark IS NULL END)
    )
"""
COVERAGE_SQL = f"""
CREATE FUNCTION {RZ_COVERAGE.replace("()", "(OUT anchor timestamp with time zone, OUT watermark timestamp with time zone, "
                                            "OUT again_at timestamp with time zone, OUT gap boolean)")}
LANGUAGE sql STABLE {SEC} AS $$
    -- the first paid V2 Razorpay donation anchors the coverage: nothing before it can need reconciling
    WITH a AS (SELECT min(d.created_at) AS anchor FROM public.donations d WHERE {V2_RAZORPAY_PAID}),
         w AS (SELECT (SELECT m.watermark FROM public.{RUNS} m WHERE m.ok AND NOT m.again
                       ORDER BY m.id DESC LIMIT 1) AS watermark,
                      (SELECT m.finished_at FROM public.{RUNS} m WHERE m.ok AND m.again
                       ORDER BY m.id DESC LIMIT 1) AS again_at)
    SELECT a.anchor, coalesce(w.watermark, a.anchor), w.again_at,
           a.anchor IS NOT NULL
           AND (coalesce(w.watermark, a.anchor) < now() - interval '{GAP_MINUTES} minutes'
                OR coalesce(w.again_at, a.anchor) < now() - interval '{AGAIN_HOURS} hours')
    FROM a CROSS JOIN w
$$
"""
RZ_RECORD_SQL = f"""
CREATE FUNCTION public.payment_razorpay_reconciler_record(p_items jsonb, p_covered_from timestamp with time zone,
    p_covered_through timestamp with time zone, p_error text)
RETURNS integer LANGUAGE plpgsql {SEC} AS $$
DECLARE
    e jsonb;
    r record;
    v_kind text; v_ref text; v_payment text; v_status text; v_phase text; v_amount bigint; v_currency text;
    v_alerted integer := 0;
    v_last timestamptz;
    v_mark timestamptz;
    v_through timestamptz;
    v_now timestamptz := now();
    v_run bigint;
    v_again boolean := p_covered_from IS NULL AND p_covered_through IS NULL;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:razorpay-reconciler', 0));
    IF p_error IS NOT NULL THEN  -- a failed or incomplete listing covers nothing
        INSERT INTO public.{RUNS} (ok, error, listed) VALUES (false, p_error, 0) RETURNING id INTO v_run;
        IF NOT EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.source = 'payments_monitor'
                       AND a.created_at > v_now - interval '1 hour' AND a.message = p_error
                       AND a.context ->> 'kind' = 'payment_monitor_failed') THEN
            INSERT INTO public.system_alerts (source, severity, message, context)
            VALUES ('payments_monitor', 'error', p_error,
                    jsonb_build_object('kind', 'payment_monitor_failed', 'run_id', 'reconciler:' || v_run::text));
        END IF;
        RETURN 0;
    END IF;
    v_through := LEAST(p_covered_through, v_now);
    IF p_items IS NULL OR jsonb_typeof(p_items) <> 'array' OR jsonb_array_length(p_items) > 10000
       OR (NOT v_again AND NOT coalesce(p_covered_from < v_through, false)) THEN
        RAISE EXCEPTION 'payment_razorpay_reconciler_record: an array of listed objects and the span listed' {INVALID};
    END IF;
    FOR e IN SELECT x FROM jsonb_array_elements(p_items) AS x LOOP
        v_kind := e ->> 'kind';
        v_ref := e ->> 'provider_ref';
        v_payment := e ->> 'payment_id';
        v_status := e ->> 'status';
        v_phase := e ->> 'phase';
        v_currency := e ->> 'currency';
        v_amount := CASE WHEN jsonb_typeof(e -> 'amount') = 'number' AND (e ->> 'amount') ~ '^(0|[1-9][0-9]{{0,15}})$'
                         THEN (e ->> 'amount')::bigint END;
        IF NOT coalesce(v_kind IN ('refund', 'dispute') AND v_ref ~ '{RZ_REF}' AND v_payment ~ '{RZ_PAYMENT}'
                        AND v_status ~ '^[a-z_]{{1,40}}$' AND v_currency ~ '^[A-Z]{{3}}$' AND v_amount IS NOT NULL
                        AND (v_kind = 'dispute') = (v_ref ~ '^disp_') AND (v_kind = 'dispute' OR v_phase IS NULL)
                        AND e ->> 'account' = 'primary' AND e ->> 'mode' IN ('test', 'live'), false) THEN
            RAISE EXCEPTION 'payment_razorpay_reconciler_record: a malformed item' {INVALID};
        END IF;
        INSERT INTO public.{LAST_SEEN} AS ls
            (provider_ref, kind, provider_payment_id, provider_status, phase, amount, currency)
        VALUES (v_ref, v_kind, v_payment, v_status, v_phase, v_amount, v_currency)
        ON CONFLICT (provider_ref) DO UPDATE SET provider_status = EXCLUDED.provider_status, phase = EXCLUDED.phase,
            amount = EXCLUDED.amount, currency = EXCLUDED.currency, seen_at = now();
        -- a listed state the current signed evidence is in is no finding (a finding is never evidence)
        IF NOT EXISTS (SELECT 1 FROM public.payment_integrity_current c
                       WHERE {_rz_state("c", "v_kind", "v_ref", "v_status", "v_phase", "v_amount", "v_currency")}) THEN
            INSERT INTO public.{FINDINGS} (provider, kind, provider_ref, provider_payment_id, provider_status, phase,
                                           amount, currency, account, mode)
            VALUES ('razorpay', v_kind, v_ref, v_payment, v_status, v_phase, v_amount, v_currency,
                    e ->> 'account', e ->> 'mode') ON CONFLICT DO NOTHING;
        END IF;
    END LOOP;
    SELECT max(m.finished_at) INTO v_last FROM public.{RUNS} m WHERE m.ok;
    IF NOT v_again THEN
        SELECT c.watermark INTO v_mark FROM {RZ_COVERAGE} c;
        -- contiguous: the span starts at or before the watermark (with no Razorpay payment yet, any span starts it)
        v_mark := CASE WHEN v_mark IS NULL OR p_covered_from <= v_mark
                       THEN GREATEST(coalesce(v_mark, v_through), v_through) ELSE v_mark END;
    END IF;
    INSERT INTO public.{RUNS} (ok, again, listed, covered_from, covered_through, watermark)
    VALUES (true, v_again, jsonb_array_length(p_items), p_covered_from,
            CASE WHEN NOT v_again THEN v_through END, v_mark);
    -- 30 days kept, but never the latest watermark or the latest complete "again" listing
    DELETE FROM public.{RUNS} m WHERE m.finished_at < v_now - interval '30 days'
        AND m.id <> ALL (ARRAY(SELECT max(x.id) FROM public.{RUNS} x WHERE x.ok GROUP BY x.again));
    IF v_again THEN  -- the same monitor run listed the new ones moments ago: the next run alerts
        RETURN 0;
    END IF;
    -- alert a finding still standing at the next run (a webhook may only be minutes late; the block is immediate), and
    -- only for a paid V2 donation: the account may hold payments that are not HyperChat V2's
    FOR r IN SELECT f.*, d.id AS donation_id
             FROM public.{FINDINGS} f JOIN public.donations d ON d.provider_payment_id = f.provider_payment_id
             WHERE f.provider = 'razorpay' AND f.first_seen_at <= v_last AND f.first_seen_at < v_now
               AND {V2_RAZORPAY_PAID} AND {_rz_unmatched("f")}
               AND NOT EXISTS (SELECT 1 FROM public.system_alerts a
                               WHERE a.context ->> 'kind' = 'stripe_reconciliation_unmatched'
                                 AND a.context ->> 'key' = f.id::text)
    LOOP
        INSERT INTO public.system_alerts (source, severity, message, context)
        VALUES ('{_M84.SOURCE}', 'critical', 'reconciliation_unmatched',
                jsonb_build_object('provider', 'razorpay', 'finding_id', r.id::text,
                    'evidence_kind', r.kind, 'provider_ref', r.provider_ref, 'payment_id', r.provider_payment_id,
                    'provider_status', r.provider_status, 'amount', r.amount, 'currency', r.currency,
                    'donation_id', r.donation_id::text, 'kind', 'stripe_reconciliation_unmatched', 'key', r.id::text));
        v_alerted := v_alerted + 1;
    END LOOP;
    RETURN v_alerted;
END $$
"""
_REF_CHECKS = {  # constraint suffix: (before, after); the columns' own checks of 0088 and 0128, for both tables
    "provider_ref_check": (f"provider_ref ~ '{STRIPE_REF}'", f"provider_ref ~ '{STRIPE_REF}' OR provider_ref ~ '{RZ_REF}'"),
    "provider_payment_id_check": (f"provider_payment_id ~ '{PI_PATTERN}'",
                                  f"provider_payment_id ~ '{PI_PATTERN}' OR provider_payment_id ~ '{RZ_PAYMENT}'"),
    "kind_ref": ("(kind = 'dispute') = (provider_ref ~ '^(du|dp)_')",
                 "(kind = 'dispute') = (provider_ref ~ '^(du|dp|disp)_') "
                 "AND (provider_ref ~ '^(rfnd|disp)_') = (provider_payment_id ~ '^pay_')"),
}


def _ref_checks(which: int) -> None:
    for table in (FINDINGS, LAST_SEEN):
        for suffix, rules in _REF_CHECKS.items():
            op.execute(f"ALTER TABLE public.{table} DROP CONSTRAINT {table}_{suffix}, "
                       f"ADD CONSTRAINT {table}_{suffix} CHECK ({rules[which]})")


def _definers_intact(label: str, functions: tuple) -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_proc
                       WHERE oid IN ({", ".join(f"'{f}'::regprocedure" for f in functions)})
                         AND (proowner <> 'hyperchat_owner'::regrole OR NOT prosecdef
                              OR NOT proconfig @> ARRAY['search_path=pg_catalog, pg_temp'])) THEN
                RAISE EXCEPTION '{label}: a definer has the wrong owner, security or search path';
            END IF;
        END $$
    """)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    _M128._pins_are(PINS_BEFORE, "9023 stopped")
    op.execute(f"ALTER TABLE public.{FINDINGS} "
               "ADD COLUMN provider text NOT NULL DEFAULT 'stripe' CHECK (provider IN ('razorpay', 'stripe')), "
               "ADD COLUMN phase text CHECK (phase ~ '^[a-z_]{1,40}$'), "
               "ADD COLUMN account text NOT NULL DEFAULT 'stripe' CHECK (account IN ('primary', 'stripe')), "
               "ADD COLUMN mode text CHECK (mode IN ('test', 'live')), "
               f"ADD CONSTRAINT {FINDINGS}_provider_ids CHECK ((provider = 'razorpay') = (provider_payment_id ~ '^pay_') "
               "AND (provider = 'razorpay') = (account = 'primary') AND (provider = 'stripe' OR mode IS NOT NULL)), "
               f"DROP CONSTRAINT {FINDINGS}_fact, "
               f"ADD CONSTRAINT {FINDINGS}_fact UNIQUE NULLS NOT DISTINCT "
               "(provider_ref, provider_status, phase, amount, currency)")
    op.execute(f"ALTER TABLE public.{LAST_SEEN} ADD COLUMN phase text CHECK (phase ~ '^[a-z_]{{1,40}}$')")
    _ref_checks(1)
    op.execute(RUNS_SQL)
    op.execute(f"REVOKE ALL ON public.{RUNS} FROM {EVERYONE}")
    op.execute(f"GRANT SELECT ON public.{RUNS} TO hyperchat_readonly")
    # 0097 L2: the payout gate reads this table, so every write of it takes the payout lock shared
    op.execute(f"CREATE TRIGGER {RUNS}_payout_fence AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.{RUNS} "
               f"FOR EACH STATEMENT EXECUTE FUNCTION {_M97.FENCE_FN}")
    op.execute(COVERAGE_SQL)
    op.execute(RZ_RECORD_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION {RZ_COVERAGE}, {RZ_RECORD} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {RZ_COVERAGE}, {RZ_RECORD} TO hyperchat_paymonitor")
    op.execute(f"GRANT EXECUTE ON FUNCTION {RZ_COVERAGE} TO hyperchat_readonly")
    op.execute(RECORD_NEW)
    op.execute(BLOCK_ROWS_NEW)
    op.execute(GATE_NEW)
    _definers_intact("9023 stopped", (RECORD, BLOCK_ROWS, GATE, RZ_COVERAGE, RZ_RECORD))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM public.{RUNS})
               OR EXISTS (SELECT 1 FROM public.{FINDINGS} WHERE provider = 'razorpay' OR mode IS NOT NULL)
               OR EXISTS (SELECT 1 FROM public.{LAST_SEEN} WHERE provider_payment_id ~ '^pay_') THEN
                RAISE EXCEPTION 'downgrade of 9023 stopped: Razorpay listings are recorded (nothing was changed)';
            END IF;
        END $$
    """)
    op.execute(GATE_BEFORE)
    op.execute(BLOCK_ROWS_BEFORE)
    op.execute(RECORD_BEFORE)
    op.execute(f"DROP FUNCTION {RZ_RECORD}, {RZ_COVERAGE}")
    op.execute(f"DROP TABLE public.{RUNS}")
    _ref_checks(0)
    op.execute(f"ALTER TABLE public.{LAST_SEEN} DROP COLUMN phase")
    op.execute(f"ALTER TABLE public.{FINDINGS} DROP CONSTRAINT {FINDINGS}_fact, "
               f"DROP CONSTRAINT {FINDINGS}_provider_ids, DROP COLUMN provider, DROP COLUMN phase, DROP COLUMN account, "
               f"DROP COLUMN mode, ADD CONSTRAINT {FINDINGS}_fact UNIQUE (provider_ref, provider_status, amount, currency)")
    _M128._pins_are(PINS_BEFORE, "downgrade of 9023 stopped")
    _definers_intact("downgrade of 9023 stopped", (RECORD, BLOCK_ROWS, GATE))
