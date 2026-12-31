"""Migration 0157: Razorpay's refunds and disputes are reconciled as Stripe's are, and the owner can record a refund or
dispute from what the provider shows.

Revision ID: 0157
Revises: 0156

app.paymonitor lists Razorpay's refunds and disputes: the new ones every run, and once a day again those of the last 50
(refunds) and 180 (disputes) days, because the lists select by creation time and a refund can change later.
payment_razorpay_reconciler_record stores what was listed:
* stripe_reconciler_findings, _last_seen and _resolutions serve both providers (the names stay). Their id rules also
  accept Razorpay's; a finding gains provider, phase, account and live/test mode, last_seen gains phase.
* A listed object agrees when the current signed evidence of its id (payment_integrity_current, not conflicting) has
  the same payment, belongs to that payment's donation, and has the same status, phase, currency, EXACTLY the same
  amount and, for a dispute, the same deduction (none is not 0: the
  deduction is what a lost dispute takes from the creator). Anything else is a finding, also a status Razorpay invents
  later (the evidence tables cannot hold it).
* A finding stands while it has no owner resolution, it is still what Razorpay showed last, and the current evidence
  neither agrees nor was created by Razorpay after that listing. The last part is needed because older objects are
  listed once a day only: a later signed event would otherwise look like a difference until the next listing. It uses
  the event's own time, so a late resend of an OLDER event ends nothing.
* razorpay_reconciler_runs: each listing's span and the contiguous watermark (as 0088 keeps Stripe's), or a complete
  "again" listing, or a failure. It is separate from payment_monitor_runs on purpose: a failed refund listing closes the
  Razorpay PAYOUT gate (reconciler_gap), never Razorpay checkout.
Changed, with the rest of each body as before: payment_payout_block_rows (reconciler_unmatched also for a Razorpay
donation), payment_payout_gate (reconciler_gap for Razorpay) and payment_reconciler_record (Stripe: alerts its own
provider's findings only, stores the key's mode and a dispute's deduction, and compares that deduction too). None of
these writes evidence, a donation or a ledger row.

The owner's record:
* payment_owner_reversal_records: append-only, written only by payment_owner_reversal_record. "At time T the provider's
  API showed this state." The signed table stays signed only.
* payment_evidence_rows: both sources, with `counts` (the row takes part in the current state) and `held` (the order of
  a signed event and the owner's record cannot be proven). Without an owner record every signed event counts, as before.
  With one: the signed events the provider made after T count; with none of those, the latest record does. A signed event
  in T's second, or without a time, that says something else holds the reference.
* payment_integrity_current reads the rows that count; `conflicting` is also true for a held reference. Same columns.
* payment_owner_reversal_record: only for refunds and disputes with an open finding, only by the recorded owner account
  (0090) with a passkey bound to the donation and the hash of the complete evidence, in draft step-up too. Two sources
  must agree: the state stored is copied from the monitor's finding and latest listing (another process, another role),
  never from the caller, whose own reading of the provider is only compared with it.
* payment_payout_block_rows (evaluation_pending's time) and payment_reversal_monitor read the owner's records too.
* payment_evidence_fp (0150) took a donation's references from the signed messages only; it takes the owner's records'
  references too, else a reversal that no message reported leaves the fingerprint as it was.
* stripe_reconciler_resolutions no longer ends a finding while the provider's latest listing still shows its state: the
  money has moved, and only evidence may say so.
* payment_full_check_marks (owner only, append-only): a mark, set after a restore, makes both coverage functions ignore
  every earlier run, so both gates stay closed until every refund and dispute has been listed again from the first paid
  payment. The restored database cannot know what happened after its backup.
The downgrade refuses while a Razorpay finding, listing or run, an owner record or a mark exists.
"""

import importlib.util
import pathlib
import re
import types

from alembic import op

revision = "0157"
down_revision = "0156"
branch_labels = None
depends_on = None


def _sibling(name: str) -> types.ModuleType:
    (path,) = pathlib.Path(__file__).parent.glob(f"{name}_*.py")
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name}_for_0157", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _once(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, old[:80]
    return text.replace(old, new, 1)


def _previous_actions() -> tuple:
    """The step-up action list of the newest earlier migration that defines one, whatever the chain (0099's rule)."""
    for path in sorted(pathlib.Path(__file__).parent.glob("[0-9]*_*.py"), reverse=True):
        if path.name[:4] < revision and re.search(r"^ACTIONS = ", path.read_text(encoding="utf-8"), re.M):
            return tuple(_sibling(path.name[:4]).ACTIONS)
    raise RuntimeError("no earlier step-up action list")


_M84, _M88, _M97, _M128 = _sibling("0084"), _sibling("0088"), _sibling("0097"), _sibling("0153")
_M71, _M85, _M90, _M113 = _M128._M71, _sibling("0085"), _sibling("0090"), _sibling("0113")
EVERYONE = _M128.EVERYONE
SEC, INVALID = _M88.SEC, _M88.INVALID
RECORD, BLOCK_ROWS, GATE = _M88.RECORD, _M88.BLOCK_ROWS, _M84.GATE
RZ_RECORD = ("public.payment_razorpay_reconciler_record(jsonb,timestamp with time zone,timestamp with time zone,text)")
RZ_COVERAGE = "public.payment_razorpay_coverage()"
FINDINGS, LAST_SEEN, RUNS = ("stripe_reconciler_findings", "stripe_reconciler_last_seen", "razorpay_reconciler_runs")
RECORDS, ROWS = "payment_owner_reversal_records", "payment_evidence_rows"
OWNER_RECORD = "public.payment_owner_reversal_record(uuid,jsonb,timestamp with time zone,text,text)"
MONITOR = "public.payment_reversal_monitor(bigint)"
MARKS = "payment_full_check_marks"
COVERAGE = _M88.COVERAGE
OLD_ACTIONS = _previous_actions()
ACTION = "payment.reversal.record"
ACTIONS = OLD_ACTIONS + (ACTION,)  # app.stepup.canonical.ACTIONS
GAP_MINUTES = _M88.COVERAGE_GAP_MINUTES  # the new listing's watermark must reach within this of now
AGAIN_HOURS = 48  # the daily listing of older objects
# the bodies this revision replaces, as registered at heads 0153, 0088 and 0085 (app.payments.verify HEAD_DELTAS)
PINS_BEFORE = {"payment_reconciler_record": "6d7921dc4c107b50e9d1a061dbf29f15",
               "payment_payout_block_rows": "ff017d3b0d1115c88594e8ae660f1b67",
               "payment_payout_gate": "af11c166bb52a129b42396a87b7064eb",
               "payment_reversal_monitor": "9d9e84d6585e248f7da05dd7f3bf9cdd",
               "payment_stripe_coverage": "57840401b6da46409aaa81b7f96f7da7",
               "payment_evidence_fp": "1caa9aa70ab95d1857ffd5764bb2aa3f"}
RZ_REF = "^(rfnd|disp)_[A-Za-z0-9]{1,40}$"
RZ_PAYMENT = "^pay_[A-Za-z0-9]{1,40}$"
STRIPE_REF, PI_PATTERN = _M71.STRIPE_REF, _M71.PI_PATTERN
V2_RAZORPAY_PAID = _M84.V2_PAID + " AND d.payment_provider = 'razorpay'"


def _of_payment(c: str, payment: str) -> str:
    """Current evidence row `c` is of this payment and belongs to that payment's donation."""
    return (f"{c}.provider_payment_id = {payment} AND EXISTS (SELECT 1 FROM public.donations kd "
            f"WHERE kd.id = {c}.donation_id AND kd.provider_payment_id = {c}.provider_payment_id)")


def _rz_state(c: str, payment: str, kind: str, ref: str, status: str, phase: str, amount: str, currency: str,
              deducted: str) -> str:
    """Current evidence row `c` is exactly this Razorpay state, and of this payment and its donation."""
    return (f"{_of_payment(c, payment)} AND {c}.provider_ref = {ref} AND {c}.kind = {kind} "
            f"AND NOT {c}.conflicting AND {c}.status = {status} "
            f"AND {c}.phase IS NOT DISTINCT FROM {phase} AND {c}.currency = {currency} AND {c}.amount_paise = {amount} "
            f"AND {c}.amount_deducted_paise IS NOT DISTINCT FROM {deducted}")  # a refund has none on either side


def _released(f: str) -> str:
    """No owner release (stripe_reconciler_resolutions) ends finding `f`: one counts only while the provider's latest
    listing says nothing about its id. Each use also asks that a listing, if there is one, shows exactly f's state."""
    return f"""(NOT EXISTS (SELECT 1 FROM public.stripe_reconciler_resolutions sr WHERE sr.finding_id = {f}.id)
                   OR EXISTS (SELECT 1 FROM public.{LAST_SEEN} sl WHERE sl.provider_ref = {f}.provider_ref))"""


def _listed_deducted(f: str) -> str:
    """The deduction the provider's latest listing showed for finding `f`'s id."""
    return f"(SELECT sd.deducted FROM public.{LAST_SEEN} sd WHERE sd.provider_ref = {f}.provider_ref)"


def _same_deduction(agrees: str, listed: str) -> str:
    """0153's rule, and the listed deduction. None listed says nothing: a dispute last listed before this revision has
    none stored, and Stripe lists nothing older than 180 days again. That cannot overpay: a Stripe deduction is the
    whole dispute amount or 0, a lost dispute with 0 or none is held (accounting.evaluate, H-NO-DEDUCTION), and a
    withdrawal reversed after a win changes the status, which is still compared."""
    return _once(agrees, "AND NOT c.conflicting", "AND NOT c.conflicting\n                    AND c.amount_deducted_paise "
                 f"IS NOT DISTINCT FROM coalesce({listed}, c.amount_deducted_paise)")


def _stripe_unmatched(f: str) -> str:
    """0153's rule with those two changes."""
    return _once(_same_deduction(_M128._unmatched(f), _listed_deducted(f)),
                 f"NOT EXISTS (SELECT 1 FROM public.stripe_reconciler_resolutions sr WHERE sr.finding_id = {f}.id)",
                 _released(f))


def _rz_unmatched(f: str) -> str:
    """Razorpay finding `f` stands (the module docstring's rule). Its ids belong to Razorpay alone (0071's checks)."""
    same = _rz_state("c", f"{f}.provider_payment_id", f"{f}.kind", f"{f}.provider_ref", f"{f}.provider_status",
                     f"{f}.phase", f"{f}.amount", f"{f}.currency", _listed_deducted(f))
    return f"""{_released(f)}
                  AND NOT EXISTS (SELECT 1 FROM public.{LAST_SEEN} ls
                                  WHERE ls.provider_ref = {f}.provider_ref
                                  AND (ls.provider_status, ls.phase, ls.amount, ls.currency)
                                      IS DISTINCT FROM ({f}.provider_status, {f}.phase, {f}.amount, {f}.currency))
                  AND NOT EXISTS (SELECT 1 FROM public.payment_integrity_current c WHERE {same})
                  AND NOT EXISTS (SELECT 1 FROM public.payment_integrity_current c
                                  JOIN public.{LAST_SEEN} ls ON ls.provider_ref = c.provider_ref
                                  WHERE {_of_payment("c", f"{f}.provider_payment_id")}
                                    AND c.provider_ref = {f}.provider_ref AND NOT c.conflicting
                                    AND c.provider_event_at > ls.seen_at)"""


def _rz_ended_since_told(f: str) -> str:
    """0153's rule for Razorpay: evidence in finding `f`'s state was recorded after its last alert, so it ended, maybe
    between two runs. Signed events and the owner's records both count.
    shortcut: as 0153's, a row that never became current counts too (one alert too many), and one whose transaction began
    before the alerting run's and committed after its read does not"""
    return f"""EXISTS (SELECT 1 FROM public.{ROWS} e
                  WHERE e.provider = 'razorpay' AND e.provider_ref = {f}.provider_ref AND e.kind = {f}.kind
                    AND e.status = {f}.provider_status AND e.phase IS NOT DISTINCT FROM {f}.phase
                    AND e.currency = {f}.currency AND e.amount_paise = {f}.amount
                    AND e.amount_deducted_paise IS NOT DISTINCT FROM {_listed_deducted(f)}
                    AND e.recorded_at > (SELECT max(a.created_at) FROM public.system_alerts a
                                         WHERE a.context ->> 'kind' = 'stripe_reconciliation_unmatched'
                                           AND a.context ->> 'key' = {f}.id::text))"""


RECORD_BEFORE = _M128.RECORD_NEW
RECORD_NEW = _once(RECORD_BEFORE, """provider_status,
                                                           amount, currency)
            VALUES (v_kind, v_ref, v_pi, v_status, v_amount, v_currency) ON CONFLICT DO NOTHING;""",
                   """provider_status,
                                                           amount, currency, mode)
            VALUES (v_kind, v_ref, v_pi, v_status, v_amount, v_currency, e ->> 'mode') ON CONFLICT DO NOTHING;""")
RECORD_NEW = _once(RECORD_NEW, """(provider_ref, kind, provider_payment_id, provider_status, amount, currency)
        VALUES (v_ref, v_kind, v_pi, v_status, v_amount, v_currency)
        ON CONFLICT (provider_ref) DO UPDATE SET provider_status = EXCLUDED.provider_status,
""", """(provider_ref, kind, provider_payment_id, provider_status, amount, currency, mode, deducted)
        VALUES (v_ref, v_kind, v_pi, v_status, v_amount, v_currency, e ->> 'mode', (e ->> 'deducted')::bigint)
        ON CONFLICT (provider_ref) DO UPDATE SET provider_status = EXCLUDED.provider_status,
            mode = EXCLUDED.mode, deducted = EXCLUDED.deducted,
""")
_LISTED_AGREES = _M128._agrees("v_kind", "v_ref", "v_status", "v_amount", "v_currency")
RECORD_NEW = _once(RECORD_NEW, _LISTED_AGREES, _same_deduction(_LISTED_AGREES, "(e ->> 'deducted')::bigint"))
# all three uses: the alert loop and the two that drop ids already told (else a deduction alone alerts on every run)
assert RECORD_NEW.count(_M128._unmatched("f")) == 3
RECORD_NEW = RECORD_NEW.replace(_M128._unmatched("f"), _stripe_unmatched("f"))
RECORD_NEW = _once(RECORD_NEW, "WHERE f.first_seen_at < v_last AND", "WHERE f.provider = 'stripe' AND f.first_seen_at < v_last AND")
BLOCK_ROWS_BEFORE = _M128.BLOCK_ROWS_NEW
BLOCK_ROWS_NEW = _once(BLOCK_ROWS_BEFORE, _M128._unmatched("rf"), _stripe_unmatched("rf"))
BLOCK_ROWS_NEW = _once(BLOCK_ROWS_NEW, "(SELECT max(i.recorded_at) FROM public.payment_integrity_events i",
                       f"(SELECT max(i.recorded_at) FROM public.{ROWS} i")
BLOCK_ROWS_NEW = _once(BLOCK_ROWS_NEW, """        ) AS x(reason, amount, ref, since) ON true""", f"""            UNION ALL
            -- Q92-G4: the same for Razorpay
            SELECT 'reconciler_unmatched', p.captured, NULL, min(rz.first_seen_at)
            FROM public.{FINDINGS} rz
            WHERE p.provider = 'razorpay' AND rz.provider_payment_id = p.provider_payment_id AND {_rz_unmatched("rz")}
            HAVING count(*) > 0
        ) AS x(reason, amount, ref, since) ON true""")
# 0150's text, built from 0085's so that a downgrade does not load 0150's chain again; PINS_BEFORE is its md5
FP_BEFORE = _once(_M85.FP_NEW, "FROM public.payment_integrity_current c WHERE c.donation_id = p_donation", """\
FROM (SELECT DISTINCT e.provider_ref FROM public.payment_integrity_events e
                          WHERE e.donation_id = p_donation) r
                   JOIN LATERAL (SELECT * FROM public.payment_integrity_current v
                                  WHERE v.provider_ref = r.provider_ref OFFSET 0) c ON true
                   WHERE c.donation_id = p_donation""")
# 0150's text with the owner's records as a second source of references, each read by its own index on donation_id;
# which rows count stays the view's rule. Built from 0085's text: loading 0150 here would load its whole chain
FP_NEW = _once(_M85.FP_NEW, "FROM public.payment_integrity_current c WHERE c.donation_id = p_donation", f"""\
FROM (SELECT e.provider_ref FROM public.payment_integrity_events e WHERE e.donation_id = p_donation
                          UNION
                          SELECT w.provider_ref FROM public.{RECORDS} w WHERE w.donation_id = p_donation) r
                   JOIN LATERAL (SELECT * FROM public.payment_integrity_current v
                                  WHERE v.provider_ref = r.provider_ref OFFSET 0) c ON true
                   WHERE c.donation_id = p_donation""")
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
_MARKED = f"m.finished_at > coalesce((SELECT max(k.marked_at) FROM public.{MARKS} k), '-infinity')"  # none: every run
STRIPE_COVERAGE_BEFORE = _once(_M88.COVERAGE_SQL, "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
STRIPE_COVERAGE_NEW = _once(STRIPE_COVERAGE_BEFORE, "AND m.watermark IS NOT NULL ORDER BY",
                            f"AND m.watermark IS NOT NULL\n                 AND {_MARKED} ORDER BY")
MARKS_SQL = f"""
    CREATE TABLE public.{MARKS} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        marked_at timestamptz NOT NULL DEFAULT now(),
        marked_by text NOT NULL DEFAULT session_user,
        reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 10 AND 500)
    )
"""
COVERAGE_SQL = f"""
CREATE FUNCTION {RZ_COVERAGE.replace("()", "(OUT anchor timestamp with time zone, OUT watermark timestamp with time zone, "
                                            "OUT again_at timestamp with time zone, OUT gap boolean)")}
LANGUAGE sql STABLE {SEC} AS $$
    -- the first paid V2 Razorpay donation anchors the coverage: nothing before it can need reconciling
    WITH a AS (SELECT min(d.created_at) AS anchor FROM public.donations d WHERE {V2_RAZORPAY_PAID}),
         w AS (SELECT (SELECT m.watermark FROM public.{RUNS} m WHERE m.ok AND NOT m.again
                         AND {_MARKED}
                       ORDER BY m.id DESC LIMIT 1) AS watermark,
                      (SELECT m.finished_at FROM public.{RUNS} m WHERE m.ok AND m.again
                         AND {_MARKED}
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
    v_deducted bigint;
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
        v_deducted := (e ->> 'deducted')::bigint;  -- a dispute's; NULL when the provider did not say
        IF NOT coalesce(v_kind IN ('refund', 'dispute') AND v_ref ~ '{RZ_REF}' AND v_payment ~ '{RZ_PAYMENT}'
                        AND v_status ~ '^[a-z_]{{1,40}}$' AND v_currency ~ '^[A-Z]{{3}}$' AND v_amount IS NOT NULL
                        AND (v_kind = 'dispute') = (v_ref ~ '^disp_') AND (v_kind = 'dispute' OR v_phase IS NULL)
                        AND e ->> 'account' = 'primary' AND e ->> 'mode' IN ('test', 'live'), false) THEN
            RAISE EXCEPTION 'payment_razorpay_reconciler_record: a malformed item' {INVALID};
        END IF;
        INSERT INTO public.{LAST_SEEN} AS ls
            (provider_ref, kind, provider_payment_id, provider_status, phase, amount, currency, mode, deducted)
        VALUES (v_ref, v_kind, v_payment, v_status, v_phase, v_amount, v_currency, e ->> 'mode', v_deducted)
        ON CONFLICT (provider_ref) DO UPDATE SET provider_status = EXCLUDED.provider_status, phase = EXCLUDED.phase,
            amount = EXCLUDED.amount, currency = EXCLUDED.currency, mode = EXCLUDED.mode, deducted = EXCLUDED.deducted,
            seen_at = now();
        -- a listed state the current evidence is in is no finding (a finding is never evidence)
        IF NOT EXISTS (SELECT 1 FROM public.payment_integrity_current c
                       WHERE {_rz_state("c", "v_payment", "v_kind", "v_ref", "v_status", "v_phase", "v_amount", "v_currency", "v_deducted")}) THEN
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
    -- 0153's way: `alerted` holds the ids already told and drops one that no longer stands or has ended since. Only
    -- Razorpay's: this rule would end a Stripe finding that Stripe's still counts
    UPDATE public.{LAST_SEEN} held
    SET alerted = ARRAY(SELECT f.id FROM public.{FINDINGS} f
                        WHERE f.id = ANY (held.alerted) AND {_rz_unmatched("f")}
                          AND NOT {_rz_ended_since_told("f")})
    WHERE EXISTS (SELECT 1 FROM public.{FINDINGS} f
                  WHERE f.id = ANY (held.alerted) AND f.provider = 'razorpay'
                    AND (NOT ({_rz_unmatched("f")}) OR {_rz_ended_since_told("f")}));
    IF v_again THEN  -- the same monitor run listed the new ones moments ago: the next run alerts
        RETURN 0;
    END IF;
    -- alert a finding still standing at the next run (a webhook may only be minutes late; the block is immediate), and
    -- only for a paid V2 donation: the account may hold payments that are not HyperChat V2's
    FOR r IN SELECT f.*, d.id AS donation_id
             FROM public.{FINDINGS} f JOIN public.donations d ON d.provider_payment_id = f.provider_payment_id
             WHERE f.provider = 'razorpay' AND f.first_seen_at <= v_last AND f.first_seen_at < v_now
               AND {V2_RAZORPAY_PAID} AND {_rz_unmatched("f")}
               AND NOT EXISTS (SELECT 1 FROM public.{LAST_SEEN} ls
                               WHERE ls.provider_ref = f.provider_ref AND f.id = ANY (ls.alerted))
    LOOP
        INSERT INTO public.system_alerts (source, severity, message, context)
        VALUES ('{_M84.SOURCE}', 'critical', 'reconciliation_unmatched',
                jsonb_build_object('provider', 'razorpay', 'finding_id', r.id::text,
                    'evidence_kind', r.kind, 'provider_ref', r.provider_ref, 'payment_id', r.provider_payment_id,
                    'provider_status', r.provider_status, 'amount', r.amount, 'currency', r.currency,
                    'donation_id', r.donation_id::text, 'kind', 'stripe_reconciliation_unmatched', 'key', r.id::text));
        UPDATE public.{LAST_SEEN} SET alerted = array_append(alerted, r.id) WHERE provider_ref = r.provider_ref;
        v_alerted := v_alerted + 1;
    END LOOP;
    RETURN v_alerted;
END $$
"""
# ── Q92-G5: the owner's record ──
RECORDS_SQL = f"""
    CREATE TABLE public.{RECORDS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        donation_id uuid NOT NULL REFERENCES public.donations (id) ON DELETE RESTRICT,
        finding_id uuid NOT NULL REFERENCES public.{FINDINGS} (id) ON DELETE RESTRICT,
        provider text NOT NULL CHECK (provider IN ('razorpay', 'stripe')),
        account text NOT NULL,
        mode text NOT NULL CHECK (mode IN ('test', 'live')),
        kind text NOT NULL,
        provider_ref text NOT NULL,
        provider_payment_id text NOT NULL,
        provider_status text NOT NULL,  -- the provider's own word; phase and status are its meaning (0029, 0071)
        phase text CHECK (phase IN ('fraud', 'retrieval', 'chargeback', 'pre_arbitration', 'arbitration')),
        status text NOT NULL,
        amount_paise bigint NOT NULL CHECK (amount_paise >= 0),
        currency text NOT NULL CHECK (currency ~ '^[A-Z]{{3}}$'),
        amount_deducted_paise bigint CHECK (amount_deducted_paise >= 0),
        shown_at timestamptz NOT NULL CHECK (extract(epoch FROM shown_at) % 1 = 0),  -- T: the provider's clock, seconds
        evidence_sha256 text NOT NULL CHECK (evidence_sha256 ~ '^[0-9a-f]{{64}}$'),
        actor_user_id uuid NOT NULL,  -- the step-up grant's user (no FK: the record keeps the identity)
        grant_id uuid NOT NULL,  -- one grant may record several references of one payment
        reason text NOT NULL CHECK (char_length(btrim(reason)) BETWEEN 20 AND 500),
        recorded_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT {RECORDS}_provider_ids CHECK (CASE provider
            WHEN 'razorpay' THEN account = 'primary' AND provider_ref ~ '{RZ_REF}' AND provider_payment_id ~ '{RZ_PAYMENT}'
            ELSE account = 'stripe' AND provider_ref ~ '{STRIPE_REF}' AND provider_payment_id ~ '{PI_PATTERN}' END),
        CONSTRAINT {RECORDS}_state CHECK (CASE kind
            WHEN 'refund' THEN provider_ref ~ '^(rfnd|re|pyr)_' AND status IN ('pending', 'processed', 'failed')
                AND phase IS NULL AND amount_deducted_paise IS NULL
            WHEN 'dispute' THEN provider_ref ~ '^(disp|du|dp)_'
                AND status IN ('open', 'under_review', 'action_required', 'won', 'lost', 'closed')
                AND phase IS NOT NULL AND amount_deducted_paise IS NOT NULL
            ELSE false END),
        CONSTRAINT {RECORDS}_once UNIQUE NULLS NOT DISTINCT
            (provider_ref, provider_status, phase, amount_paise, currency, amount_deducted_paise, shown_at)
    )
"""


def _said(r: str) -> str:
    """What evidence row `r` says about its reference (provider_status is NULL on every Razorpay row, 0071)."""
    return (f"ROW({r}.provider_payment_id, {r}.kind, {r}.phase, {r}.status, {r}.provider_status, {r}.amount_paise, "
            f"{r}.currency, {r}.amount_deducted_paise)")


_WORD = "CASE WHEN r.provider = 'stripe' THEN r.provider_status END"  # an owner record's status word as evidence has it
ROWS_SQL = f"""
    CREATE VIEW public.{ROWS} AS
    WITH latest AS (  -- the owner's latest record of each reference
        SELECT DISTINCT ON (r.provider_ref) r.id, r.provider_ref, r.provider_payment_id, r.kind, r.phase, r.status,
               {_WORD} AS provider_status, r.amount_paise, r.currency, r.amount_deducted_paise, r.shown_at
        FROM public.{RECORDS} r ORDER BY r.provider_ref, r.shown_at DESC, r.recorded_at DESC, r.id DESC
    ), dated AS (
        SELECT o.*, EXISTS (SELECT 1 FROM public.payment_integrity_events s
                            WHERE s.provider_ref = o.provider_ref AND s.provider_event_at > o.shown_at) AS superseded
        FROM latest o
    ), owned AS (
        SELECT o.*, EXISTS (SELECT 1 FROM public.payment_integrity_events s
                            WHERE s.provider_ref = o.provider_ref
                              AND (s.provider_event_at IS NULL
                                   OR (s.provider_event_at = o.shown_at AND NOT o.superseded))
                              AND {_said("s")} IS DISTINCT FROM {_said("o")}) AS held
        FROM dated o
    )
    SELECT e.id, e.donation_id, e.match_type, e.account, e.kind, e.provider_ref, e.provider_payment_id,
           e.provider_order_id, e.phase, e.status, e.amount_paise, e.currency, e.amount_deducted_paise, e.reason_code,
           e.respond_by, e.provider_event_at, e.consistent, e.received_at, e.recorded_at, e.provider, e.provider_status,
           e.bt_withdrawals, false AS owner_record,
           (o.id IS NULL OR coalesce(e.provider_event_at > o.shown_at, false)) AS counts,
           coalesce(o.held, false) AS held
    FROM public.payment_integrity_events e LEFT JOIN owned o ON o.provider_ref = e.provider_ref
    UNION ALL
    SELECT r.id, r.donation_id, 'payment', r.account, r.kind, r.provider_ref, r.provider_payment_id, NULL, r.phase,
           r.status, r.amount_paise, r.currency, r.amount_deducted_paise, NULL, NULL, r.shown_at, true, r.recorded_at,
           r.recorded_at, r.provider, {_WORD}, NULL, true, (r.id = o.id AND NOT o.superseded), o.held
    FROM public.{RECORDS} r JOIN owned o ON o.provider_ref = r.provider_ref
"""
VIEW_BEFORE = _M71.VIEW_NEW
VIEW_NEW = _once(VIEW_BEFORE, "FROM public.payment_integrity_events e", f"FROM public.{ROWS} e WHERE e.counts")
VIEW_NEW = _once(VIEW_NEW, "(min(status) OVER same_rank <> max(status) OVER same_rank",
                 "(held OR min(status) OVER same_rank <> max(status) OVER same_rank")
MONITOR_BEFORE = _M85.MONITOR_NEW
assert MONITOR_BEFORE.count("FROM public.payment_integrity_events w") == 2  # the provider; whether funds were withdrawn
MONITOR_NEW = MONITOR_BEFORE.replace("FROM public.payment_integrity_events w", f"FROM public.{ROWS} w")
_WAS_PROCESSED = """SELECT 1 FROM public.{} e
                    WHERE e.provider_ref = r.provider_ref AND e.kind = 'refund'"""
MONITOR_NEW = _once(MONITOR_NEW, _WAS_PROCESSED.format("payment_integrity_events"), _WAS_PROCESSED.format(ROWS))


def _line(o: str, keys: tuple) -> str:
    """One line of the evidence digest (app.payments.lost_reversals.digest): the values, '-' when absent."""
    return " || '|' || ".join(f"coalesce({o} ->> '{k}', '-')" for k in keys)


def _number(o: str, k: str) -> str:
    return f"(jsonb_typeof({o} -> '{k}') = 'number' AND ({o} ->> '{k}') ~ '^(0|[1-9][0-9]{{0,15}})$')"


_HEAD = _line("p_evidence", ("provider", "account", "mode", "payment_id", "order_id", "amount", "currency", "refunded"))
_ITEM = _line("j.v", ("kind", "provider_ref", "status", "phase", "amount", "currency", "deducted"))
_S_PHASE, _S_STATUS = _M128._mapped("v_kind", "v_word")
# owner 2026-12-23, the text of 0155: the first at the start of a function that writes on a passkey approval, the second
# directly before its first write, after every other lock and check. The session is the approval's own. The two share
# locks conflict with every revocation, role change and deactivation, and the check is a statement of its own, so it
# reads what was committed while they were waited for; clock_timestamp(): an expiry during such a wait counts too.
READ_COMMITTED = """IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'an action approved with a passkey runs at READ COMMITTED only'
            USING ERRCODE = 'invalid_transaction_state';
    END IF;"""
SAME_SESSION = """PERFORM 1 FROM public.users u WHERE u.id = v_actor FOR SHARE;
                PERFORM 1 FROM public.sessions live WHERE live.id = v_session FOR SHARE;
                IF NOT EXISTS (SELECT 1 FROM public.users u JOIN public.sessions live ON live.user_id = u.id
                               WHERE u.id = v_actor AND live.id = v_session AND u.role = 'admin' AND u.is_active
                                 AND live.revoked_at IS NULL AND live.idle_expires_at > pg_catalog.clock_timestamp()
                                 AND live.absolute_expires_at > pg_catalog.clock_timestamp()) THEN
                    o_result := 'not_authorized'; RETURN;
                END IF;"""
STANDS = f"(CASE f.provider WHEN 'stripe' THEN ({_stripe_unmatched('f')}) ELSE ({_rz_unmatched('f')}) END)"
# every refusal after the grant: the caller rolls back, which returns the grant unspent and removes the records
OWNER_RECORD_SQL = f"""
CREATE FUNCTION public.payment_owner_reversal_record(p_donation uuid, p_evidence jsonb,
    p_shown_at timestamp with time zone, p_digest text, p_reason text, OUT o_result text, OUT o_recorded integer)
LANGUAGE plpgsql {SEC} AS $$
DECLARE
    d record;
    v_f record;
    x jsonb;
    v_reason text := btrim(p_reason, ' ');
    v_mode text := p_evidence ->> 'mode';
    v_grant uuid; v_actor uuid; v_session uuid; v_owner uuid;
    v_stripe boolean; v_items integer; v_processed numeric := 0; v_refs text[] := ARRAY[]::text[];
    v_kind text; v_ref text; v_word text; v_phase text; v_status text; v_amount bigint; v_deducted bigint;
BEGIN
    {READ_COMMITTED}
    o_recorded := 0;
    IF p_donation IS NULL OR p_shown_at IS NULL OR coalesce(p_digest, '') !~ '^[0-9a-f]{{64}}$'
       OR coalesce(v_mode, '') NOT IN ('test', 'live')
       OR NOT coalesce(jsonb_typeof(p_evidence -> 'items') = 'array' AND {_number("p_evidence", "amount")}
                       AND {_number("p_evidence", "refunded")}, false) THEN
        o_result := 'bad_request'; RETURN;
    END IF;
    IF coalesce(char_length(v_reason), 0) NOT BETWEEN 20 AND 500 OR v_reason ~ '[[:cntrl:]]' THEN
        o_result := 'reason_required'; RETURN;
    END IF;
    v_items := jsonb_array_length(p_evidence -> 'items');
    IF v_items NOT BETWEEN 1 AND 500 OR p_digest IS DISTINCT FROM (
            SELECT encode(sha256(convert_to({_HEAD} || string_agg(E'\\n' || {_ITEM}, ''
                                                ORDER BY (j.v ->> 'provider_ref') COLLATE "C"), 'UTF8')), 'hex')
            FROM jsonb_array_elements(p_evidence -> 'items') AS j(v)) THEN
        o_result := 'bad_request'; RETURN;
    END IF;
    PERFORM public.payment_accounting_lock_state();  -- lock order L-1: the accounting state, then the donation
    SELECT dn.id, dn.payment_provider::text AS provider, dn.payment_account AS account, dn.provider_payment_id AS payment,
           dn.provider_order_id AS order_id, dn.currency::text AS currency, (dn.amount * 100)::bigint AS captured,
           ({_M84.V2_PAID.replace("d.", "dn.")}) AS paid
        INTO d FROM public.donations dn WHERE dn.id = p_donation FOR UPDATE;
    IF NOT FOUND THEN
        o_result := 'not_found'; RETURN;
    ELSIF d.paid IS NOT TRUE OR d.payment IS NULL THEN
        o_result := 'not_paid'; RETURN;
    END IF;
    v_grant := public.stepup_authorize('{ACTION}', 'donation:' || p_donation, jsonb_build_object(
        'evidence', p_digest, 'payment', d.payment, 'reason', v_reason, 'references', v_items), '{RECORDS}.insert');
    IF v_grant IS NULL THEN  -- draft enforcement, no grant: never for money
        o_result := 'step_up_required'; RETURN;
    END IF;
    SELECT g.user_id, g.session_id INTO v_actor, v_session FROM public.stepup_grants g WHERE g.id = v_grant;
    v_owner := ({_M90.POLICY_NOW});
    IF v_owner IS NULL THEN
        o_result := 'owner_unset'; RETURN;
    ELSIF NOT EXISTS (SELECT 1 FROM public.users u WHERE u.id = v_owner AND u.is_active AND u.role = 'admin') THEN
        o_result := 'owner_inactive'; RETURN;
    ELSIF v_actor IS DISTINCT FROM v_owner THEN
        o_result := 'not_owner'; RETURN;
    END IF;
    v_stripe := d.provider = 'stripe';
    IF (p_evidence ->> 'provider', p_evidence ->> 'account', p_evidence ->> 'payment_id', p_evidence ->> 'order_id',
        (p_evidence ->> 'amount')::bigint, p_evidence ->> 'currency')
       IS DISTINCT FROM (d.provider, d.account, d.payment, d.order_id, d.captured, d.currency) THEN
        o_result := 'payment_mismatch'; RETURN;
    END IF;
    IF p_shown_at <> to_timestamp(floor(extract(epoch FROM p_shown_at))::double precision)
       OR p_shown_at NOT BETWEEN now() - interval '10 minutes' AND now() + interval '1 minute' THEN
        o_result := 'provider_time'; RETURN;
    END IF;
    FOR x IN SELECT i FROM jsonb_array_elements(p_evidence -> 'items') AS i LOOP
        v_kind := x ->> 'kind';
        v_ref := x ->> 'provider_ref';
        v_word := x ->> 'status';
        v_amount := CASE WHEN {_number("x", "amount")} THEN (x ->> 'amount')::bigint END;
        v_deducted := CASE WHEN {_number("x", "deducted")} THEN (x ->> 'deducted')::bigint END;
        IF v_stripe THEN
            v_phase := {_S_PHASE};
            v_status := {_S_STATUS};
        ELSE
            v_phase := x ->> 'phase';
            v_status := CASE WHEN v_kind = 'refund' AND v_word IN ('pending', 'processed', 'failed') THEN v_word
                             WHEN v_kind = 'dispute' AND v_word IN ('open', 'under_review', 'action_required', 'won',
                                                                    'lost', 'closed')
                                  AND v_phase IN ('fraud', 'retrieval', 'chargeback', 'pre_arbitration', 'arbitration')
                                  THEN v_word END;
        END IF;
        IF v_ref IS NULL OR v_ref = ANY (v_refs) OR v_status IS NULL OR v_amount IS NULL OR (x ->> 'currency') IS NULL
           OR (v_kind = 'dispute') <> (v_deducted IS NOT NULL) THEN
            o_result := 'not_understood'; RETURN;  -- a state the ledger has no meaning for stays blocked
        END IF;
        v_refs := v_refs || v_ref;
        IF v_kind = 'refund' AND v_status = 'processed' THEN
            v_processed := v_processed + v_amount;
        END IF;
        SELECT q.id, q.provider, q.account, q.kind, q.provider_status, q.phase, q.amount, q.currency, s.mode, s.deducted,
               coalesce(q.mode, s.mode) AS found_mode
            INTO v_f FROM public.{FINDINGS} q JOIN public.{LAST_SEEN} s ON s.provider_ref = q.provider_ref
            WHERE q.id = (SELECT f.id FROM public.{FINDINGS} f WHERE f.provider_ref = v_ref
                          AND f.provider_payment_id = d.payment AND f.provider = d.provider AND {STANDS} LIMIT 1);
        IF FOUND THEN
            -- the second source: the monitor's own listing says exactly what the API says now
            IF (v_f.kind, v_f.provider_status, v_f.phase, v_f.amount, v_f.currency, v_f.account, v_f.mode, v_f.found_mode,
                v_f.deducted)
               IS DISTINCT FROM (v_kind, v_word, CASE WHEN NOT v_stripe THEN v_phase END, v_amount, x ->> 'currency',
                                 d.account, v_mode, v_mode, v_deducted) THEN
                o_result := 'finding_differs'; RETURN;
            END IF;
            IF o_recorded = 0 THEN  -- the first write; the locks are kept for the rest
                {SAME_SESSION}
            END IF;
            INSERT INTO public.{RECORDS} (donation_id, finding_id, provider, account, mode, kind, provider_ref,
                provider_payment_id, provider_status, phase, status, amount_paise, currency, amount_deducted_paise,
                shown_at, evidence_sha256, actor_user_id, grant_id, reason)
            VALUES (d.id, v_f.id, v_f.provider, v_f.account, v_f.mode, v_f.kind, v_ref, d.payment, v_f.provider_status,
                    v_phase, v_status, v_f.amount, v_f.currency, v_f.deducted, p_shown_at, p_digest, v_actor, v_grant,
                    v_reason);
            o_recorded := o_recorded + 1;
        ELSIF NOT EXISTS (SELECT 1 FROM public.payment_integrity_current c
                          WHERE c.provider_ref = v_ref AND c.kind = v_kind AND c.provider_payment_id = d.payment
                            AND c.donation_id = d.id AND NOT c.conflicting
                            AND c.phase IS NOT DISTINCT FROM v_phase AND c.status = v_status
                            AND c.amount_paise = v_amount AND c.currency = x ->> 'currency'
                            AND c.amount_deducted_paise IS NOT DISTINCT FROM v_deducted) THEN
            o_result := 'finding_missing'; RETURN;  -- the monitor has not listed this state yet: after its next run
        END IF;
    END LOOP;
    IF v_processed <> (p_evidence ->> 'refunded')::numeric OR v_processed > d.captured THEN
        o_result := 'refund_total'; RETURN;
    ELSIF o_recorded = 0 THEN
        o_result := 'nothing_to_record'; RETURN;
    ELSIF EXISTS (SELECT 1 FROM public.{FINDINGS} f
                  WHERE f.provider_payment_id = d.payment AND f.provider = d.provider AND {STANDS}) THEN
        o_result := 'still_open'; RETURN;  -- another finding of this payment, or a record that is not the current state
    END IF;
    o_result := 'recorded';
END $$
"""
_REF_CHECKS = {  # constraint suffix: (before, after); the columns' own checks of 0088 and 0153, for both tables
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


def _append_only(table: str) -> None:
    for name, level, events in (("guard", "ROW", "UPDATE OR DELETE"), ("guard_truncate", "STATEMENT", "TRUNCATE")):
        op.execute(f"CREATE TRIGGER {table}_{name} BEFORE {events} ON public.{table} FOR EACH {level} "
                   "EXECUTE FUNCTION public.payment_evidence_guard()")


def _fenced(table: str) -> None:
    """0097 L2: the payout block or gate reads this table, so every write of it takes the payout lock shared."""
    op.execute(f"CREATE TRIGGER {table}_payout_fence AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.{table} "
               f"FOR EACH STATEMENT EXECUTE FUNCTION {_M97.FENCE_FN}")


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
    _M128._pins_are(PINS_BEFORE, "0157 stopped")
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
    op.execute(f"ALTER TABLE public.{LAST_SEEN} ADD COLUMN phase text CHECK (phase ~ '^[a-z_]{{1,40}}$'), "
               "ADD COLUMN mode text CHECK (mode IN ('test', 'live')), "
               "ADD COLUMN deducted bigint CHECK (deducted >= 0)")  # a dispute's deduction, as listed
    _ref_checks(1)
    op.execute(RUNS_SQL)
    op.execute(f"REVOKE ALL ON public.{RUNS} FROM {EVERYONE}")
    op.execute(f"GRANT SELECT ON public.{RUNS} TO hyperchat_readonly")
    _fenced(RUNS)
    op.execute(MARKS_SQL)
    op.execute(f"REVOKE ALL ON public.{MARKS} FROM {EVERYONE}")
    _append_only(MARKS)
    _fenced(MARKS)
    op.execute(STRIPE_COVERAGE_NEW)
    # ── Q92-G5 ──
    _M113._action_check(ACTIONS)
    op.execute(RECORDS_SQL)
    op.execute(f"CREATE INDEX {RECORDS}_donation_idx ON public.{RECORDS} (donation_id)")
    _append_only(RECORDS)
    _fenced(RECORDS)
    op.execute(ROWS_SQL)
    op.execute(f"REVOKE ALL ON public.{RECORDS}, public.{ROWS} FROM {EVERYONE}")
    op.execute(f"GRANT SELECT ON public.{RECORDS} TO hyperchat_app, hyperchat_readonly")
    op.execute(f"GRANT SELECT ON public.{LAST_SEEN} TO hyperchat_app")  # the owner's review: what the monitor listed
    op.execute(VIEW_NEW)
    op.execute(COVERAGE_SQL)
    op.execute(RZ_RECORD_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION {RZ_COVERAGE}, {RZ_RECORD} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {RZ_COVERAGE}, {RZ_RECORD} TO hyperchat_paymonitor")
    op.execute(f"GRANT EXECUTE ON FUNCTION {RZ_COVERAGE} TO hyperchat_readonly")
    op.execute(RECORD_NEW)
    op.execute(FP_NEW)
    op.execute(BLOCK_ROWS_NEW)
    op.execute(GATE_NEW)
    op.execute(MONITOR_NEW)
    op.execute(OWNER_RECORD_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION {OWNER_RECORD} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {OWNER_RECORD} TO hyperchat_app")
    _definers_intact("0157 stopped", (RECORD, BLOCK_ROWS, GATE, RZ_COVERAGE, RZ_RECORD, MONITOR, OWNER_RECORD, COVERAGE))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM public.{RECORDS}) THEN
                RAISE EXCEPTION 'downgrade of 0157 stopped: owner records exist (nothing was changed)';
            END IF;
            IF EXISTS (SELECT 1 FROM public.{MARKS}) THEN
                RAISE EXCEPTION 'downgrade of 0157 stopped: a full check was marked (nothing was changed)';
            END IF;
            IF EXISTS (SELECT 1 FROM public.{RUNS})
               OR EXISTS (SELECT 1 FROM public.{FINDINGS} WHERE provider = 'razorpay' OR mode IS NOT NULL)
               OR EXISTS (SELECT 1 FROM public.{LAST_SEEN} WHERE provider_payment_id ~ '^pay_') THEN
                RAISE EXCEPTION 'downgrade of 0157 stopped: Razorpay listings are recorded (nothing was changed)';
            END IF;
        END $$
    """)
    op.execute(STRIPE_COVERAGE_BEFORE)
    op.execute(f"DROP FUNCTION {OWNER_RECORD}")
    op.execute(MONITOR_BEFORE)
    op.execute(GATE_BEFORE)
    op.execute(BLOCK_ROWS_BEFORE)
    op.execute(RECORD_BEFORE)
    op.execute(FP_BEFORE)
    op.execute(f"REVOKE SELECT ON public.{LAST_SEEN} FROM hyperchat_app")
    op.execute(VIEW_BEFORE)
    op.execute(f"DROP VIEW public.{ROWS}")
    op.execute(f"DROP TABLE public.{RECORDS}")
    _M113._action_check(OLD_ACTIONS, valid=False)  # challenges already issued for the action stay as history
    op.execute(f"DROP FUNCTION {RZ_RECORD}, {RZ_COVERAGE}")
    op.execute(f"DROP TABLE public.{MARKS}")
    op.execute(f"DROP TABLE public.{RUNS}")
    _ref_checks(0)
    op.execute(f"ALTER TABLE public.{LAST_SEEN} DROP COLUMN phase, DROP COLUMN mode, DROP COLUMN deducted")
    op.execute(f"ALTER TABLE public.{FINDINGS} DROP CONSTRAINT {FINDINGS}_fact, "
               f"DROP CONSTRAINT {FINDINGS}_provider_ids, DROP COLUMN provider, DROP COLUMN phase, DROP COLUMN account, "
               f"DROP COLUMN mode, ADD CONSTRAINT {FINDINGS}_fact UNIQUE (provider_ref, provider_status, amount, currency)")
    _M128._pins_are(PINS_BEFORE, "downgrade of 0157 stopped")
    _definers_intact("downgrade of 0157 stopped", (RECORD, BLOCK_ROWS, GATE, MONITOR, COVERAGE))
