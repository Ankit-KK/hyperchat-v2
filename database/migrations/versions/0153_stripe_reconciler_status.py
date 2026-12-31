"""Migration 0153: the Stripe reconciler compares a refund's or dispute's STATUS with the current signed evidence of the
same id, and judges a finding by what Stripe shows now.

Revision ID: 0153
Revises: 0152

What it does:
* stripe_reconciler_last_seen (new): per refund or dispute id, the state Stripe showed at its latest listing (status,
  amount, currency, payment, when). Written only by payment_reconciler_record; readonly SELECT. Not evidence.
* A listed object agrees when the current evidence of its id (payment_integrity_current, provider stripe, not
  conflicting) is exactly the listed state (Stripe's status mapped as 0071 maps signed events), in the same currency
  and with an amount at least the listed one (amount rule unchanged). Anything else is a finding: another status (also
  an older one, and won against lost), no evidence, and a status 0071 does not know (fail closed).
* A finding stands while it has no owner resolution, the current evidence does not agree with it, and it is still
  what Stripe showed last (no last-seen row: it stands). So a finding ends when Stripe and the evidence agree again,
  and comes back if Stripe shows that state again later.
* A finding is alerted once each time it stands, also when it ended between two runs. After the upgrade a finding
  from before 0153 may be alerted once more.
Changed, with the rest of each body exactly as at 0088: payment_reconciler_record and payment_payout_block_rows
(reconciler_unmatched). The downgrade refuses while a last-seen row exists (it is the record that ends findings);
otherwise it restores 0088's bodies.
"""

import importlib.util
import pathlib
import types

from alembic import op

revision = "0153"
down_revision = "0152"
branch_labels = None
depends_on = None


def _sibling(name: str) -> types.ModuleType:
    (path,) = pathlib.Path(__file__).parent.glob(f"{name}_*.py")
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name}_for_0153", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _once(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, old[:80]
    return text.replace(old, new, 1)


_M71, _M88, _M97, _M150 = _sibling("0071"), _sibling("0088"), _sibling("0097"), _sibling("0150")
RECORD = _M88.RECORD
BLOCK_ROWS = _M88.BLOCK_ROWS
# the bodies this revision replaces, as registered at heads 0088 and 0150 (app.payments.verify HEAD_DELTAS)
PINS_BEFORE = {"payment_reconciler_record": "2627169aad48fd26c7841c19c3072f5c",
               "payment_payout_block_rows": "5991ae2d378a70a2f7f5c333a9dd821c"}


def _mapped(kind: str, status: str) -> tuple[str, str]:
    """Stripe's raw status as 0071 records a signed event: (phase, status); NULL status for one 0071 does not know."""
    refund = " ".join(f"WHEN '{k}' THEN '{v}'" for k, v in _M71.REFUND_STATUS.items())
    phase = " ".join(f"WHEN '{k}' THEN '{v[0]}'" for k, v in _M71.DISPUTE_STATUS.items())
    dispute = " ".join(f"WHEN '{k}' THEN '{v[1]}'" for k, v in _M71.DISPUTE_STATUS.items())
    return (f"(CASE WHEN {kind} = 'dispute' THEN CASE {status} {phase} END END)",
            f"(CASE WHEN {kind} = 'refund' THEN CASE {status} {refund} END "
            f"WHEN {kind} = 'dispute' THEN CASE {status} {dispute} END END)")


def _agrees(kind: str, ref: str, status: str, amount: str, currency: str) -> str:
    """The current signed evidence of `ref` is exactly this state; never for a status 0071 does not know."""
    phase, mapped = _mapped(kind, status)
    return f"""({mapped} IS NOT NULL AND EXISTS (
                  SELECT 1 FROM public.payment_integrity_current c
                  WHERE c.provider_ref = {ref} AND c.kind = {kind} AND NOT c.conflicting
                    AND c.phase IS NOT DISTINCT FROM {phase} AND c.status = {mapped}
                    AND c.currency = {currency} AND c.amount_paise >= {amount}
                    -- the view has no provider column (0071 kept 0029's select list): Stripe's evidence alone
                    AND NOT EXISTS (SELECT 1 FROM public.payment_integrity_events pe
                                    WHERE pe.provider_ref = c.provider_ref AND pe.provider IS DISTINCT FROM 'stripe')))"""


def _unmatched(f: str) -> str:
    """Finding `f` stands: no owner resolution, the current evidence does not agree with it, and Stripe's latest listing
    of its id still shows it (none recorded: it stands)."""
    return f"""NOT EXISTS (SELECT 1 FROM public.stripe_reconciler_resolutions sr WHERE sr.finding_id = {f}.id)
                  AND NOT EXISTS (SELECT 1 FROM public.stripe_reconciler_last_seen ls
                                  WHERE ls.provider_ref = {f}.provider_ref
                                  AND (ls.provider_status, ls.amount, ls.currency)
                                      IS DISTINCT FROM ({f}.provider_status, {f}.amount, {f}.currency))
                  AND NOT {_agrees(f"{f}.kind", f"{f}.provider_ref", f"{f}.provider_status", f"{f}.amount",
                                   f"{f}.currency")}"""


def _ended_since_told(f: str) -> str:
    """Signed evidence that agrees with finding `f` was recorded after its last alert: it ended, maybe between two runs.
    shortcut: a late event that never became current counts too (one alert too many), and one whose transaction began
    before the alerting run's and committed after its read does not; record the end as evidence lands if either matters"""
    phase, mapped = _mapped(f"{f}.kind", f"{f}.provider_status")
    return f"""EXISTS (SELECT 1 FROM public.payment_integrity_events e
                  WHERE e.provider = 'stripe' AND e.provider_ref = {f}.provider_ref AND e.kind = {f}.kind
                    AND e.phase IS NOT DISTINCT FROM {phase} AND e.status = {mapped}
                    AND e.currency = {f}.currency AND e.amount_paise >= {f}.amount
                    AND e.recorded_at > (SELECT max(a.created_at) FROM public.system_alerts a
                                         WHERE a.context ->> 'kind' = 'stripe_reconciliation_unmatched'
                                           AND a.context ->> 'key' = {f}.id::text))"""


_LISTED_0088 = """IF NOT EXISTS (SELECT 1 FROM public.payment_integrity_events se WHERE se.provider = 'stripe'
                       AND se.provider_ref = v_ref AND se.amount_paise >= v_amount AND se.currency = v_currency) THEN"""
RECORD_BEFORE = _once(_M88.RECORD_SQL, "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
RECORD_NEW = _once(RECORD_BEFORE, _LISTED_0088, f"""INSERT INTO public.stripe_reconciler_last_seen AS ls
            (provider_ref, kind, provider_payment_id, provider_status, amount, currency)
        VALUES (v_ref, v_kind, v_pi, v_status, v_amount, v_currency)
        ON CONFLICT (provider_ref) DO UPDATE SET provider_status = EXCLUDED.provider_status,
            amount = EXCLUDED.amount, currency = EXCLUDED.currency, seen_at = now();
        IF NOT {_agrees("v_kind", "v_ref", "v_status", "v_amount", "v_currency")} THEN""")
RECORD_NEW = _once(RECORD_NEW, "a listed fact signed evidence already covers is no finding",
                   "Stripe's latest state; a listed state the current signed evidence is in is no finding (Q92-G6)")
RECORD_NEW = _once(RECORD_NEW, _M88._unmatched("f"), _unmatched("f"))
# a finding is alerted once each time it stands: `alerted` holds the ids already told, and drops one that no longer
# stands or has ended since it was told. A finding from before 0153 has no entry, so it may be alerted once more.
RECORD_NEW = _once(RECORD_NEW, """AND NOT EXISTS (SELECT 1 FROM public.system_alerts a
                               WHERE a.context ->> 'kind' = 'stripe_reconciliation_unmatched'
                                 AND a.context ->> 'key' = f.id::text)""",
                   """AND NOT EXISTS (SELECT 1 FROM public.stripe_reconciler_last_seen ls
                               WHERE ls.provider_ref = f.provider_ref AND f.id = ANY (ls.alerted))
               AND (EXISTS (SELECT 1 FROM public.stripe_reconciler_last_seen ls WHERE ls.provider_ref = f.provider_ref)
                    OR NOT EXISTS (SELECT 1 FROM public.system_alerts a
                                   WHERE a.context ->> 'kind' = 'stripe_reconciliation_unmatched'
                                     AND a.context ->> 'key' = f.id::text))""")
RECORD_NEW = _once(RECORD_NEW, "v_alerted := v_alerted + 1;", """UPDATE public.stripe_reconciler_last_seen
        SET alerted = array_append(alerted, r.id) WHERE provider_ref = r.provider_ref;
        v_alerted := v_alerted + 1;""")
RECORD_NEW = _once(RECORD_NEW, "-- alert a finding still unmatched", f"""UPDATE public.stripe_reconciler_last_seen held
    SET alerted = ARRAY(SELECT f.id FROM public.stripe_reconciler_findings f
                        WHERE f.id = ANY (held.alerted) AND {_unmatched("f")}
                          AND NOT {_ended_since_told("f")})
    WHERE EXISTS (SELECT 1 FROM public.stripe_reconciler_findings f
                  WHERE f.id = ANY (held.alerted) AND (NOT ({_unmatched("f")}) OR {_ended_since_told("f")}));
    -- alert a finding still unmatched""")
BLOCK_ROWS_BEFORE = _M150.BLOCK_ROWS_SQL
BLOCK_ROWS_NEW = _once(BLOCK_ROWS_BEFORE, _M88._unmatched("rf"), _unmatched("rf"))
BLOCK_ROWS_NEW = _once(BLOCK_ROWS_NEW,
                       "-- W8 (D1): the reconciler listed a refund or dispute no signed evidence of the same id covers",
                       "-- W8 (D1), Q92-G6: Stripe shows a refund or dispute state the current signed evidence of its "
                       "id is not in")
LAST_SEEN_SQL = f"""
    CREATE TABLE public.stripe_reconciler_last_seen (
        provider_ref text PRIMARY KEY CHECK (provider_ref ~ '{_M71.STRIPE_REF}'),
        kind text NOT NULL CHECK (kind IN ('refund', 'dispute')),
        provider_payment_id text NOT NULL CHECK (provider_payment_id ~ '{_M71.PI_PATTERN}'),
        provider_status text NOT NULL CHECK (provider_status ~ '^[a-z_]{{1,40}}$'),
        amount bigint NOT NULL CHECK (amount >= 0),
        currency text NOT NULL CHECK (currency ~ '^[A-Z]{{3}}$'),
        seen_at timestamptz NOT NULL DEFAULT now(),
        alerted uuid[] NOT NULL DEFAULT '{{}}',
        CONSTRAINT stripe_reconciler_last_seen_kind_ref CHECK ((kind = 'dispute') = (provider_ref ~ '^(du|dp)_'))
    )
"""
_ROLES_SPEC = importlib.util.spec_from_file_location(
    "_hyperchat_runtime_roles_for_0153", pathlib.Path(__file__).parent.parent / "runtime_roles.py")
_ROLES = importlib.util.module_from_spec(_ROLES_SPEC)
_ROLES_SPEC.loader.exec_module(_ROLES)
EVERYONE = _ROLES.everyone()  # every runtime role of today, as 0101: 0007's default privileges cover them all
assert BLOCK_ROWS_NEW.lstrip().startswith("CREATE OR REPLACE FUNCTION")


def _pins_are(pins: dict, label: str) -> None:
    checks = " OR ".join(f"(SELECT md5(prosrc) FROM pg_catalog.pg_proc WHERE proname = '{n}' "
                         f"AND pronamespace = 'public'::regnamespace) IS DISTINCT FROM '{m}'" for n, m in pins.items())
    op.execute(f"""
        DO $$
        BEGIN
            IF {checks} THEN
                RAISE EXCEPTION '{label}: a body this revision replaces is not the one it expects';
            END IF;
        END $$
    """)


def _definers_intact(label: str) -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_proc
                       WHERE oid IN ('{RECORD}'::regprocedure, '{BLOCK_ROWS}'::regprocedure)
                         AND (proowner <> 'hyperchat_owner'::regrole OR NOT prosecdef
                              OR NOT proconfig @> ARRAY['search_path=pg_catalog, pg_temp'])) THEN
                RAISE EXCEPTION '{label}: a replaced definer has the wrong owner, security or search path';
            END IF;
        END $$
    """)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    _pins_are(PINS_BEFORE, "0153 stopped")
    op.execute(LAST_SEEN_SQL)
    op.execute(f"REVOKE ALL ON public.stripe_reconciler_last_seen FROM {EVERYONE}")
    op.execute("GRANT SELECT ON public.stripe_reconciler_last_seen TO hyperchat_readonly")
    # 0097 L2: the payout block reads this table now, so every write of it takes the payout lock shared
    op.execute("CREATE TRIGGER stripe_reconciler_last_seen_payout_fence AFTER INSERT OR UPDATE OR DELETE OR "
               f"TRUNCATE ON public.stripe_reconciler_last_seen FOR EACH STATEMENT EXECUTE FUNCTION {_M97.FENCE_FN}")
    op.execute(RECORD_NEW)
    op.execute(BLOCK_ROWS_NEW)
    _definers_intact("0153 stopped")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM public.stripe_reconciler_last_seen) THEN
                RAISE EXCEPTION 'downgrade of 0153 stopped: Stripe listings are recorded (nothing was changed)';
            END IF;
        END $$
    """)
    op.execute(RECORD_BEFORE)
    op.execute(BLOCK_ROWS_BEFORE)
    op.execute("DROP TABLE public.stripe_reconciler_last_seen")
    _pins_are(PINS_BEFORE, "downgrade of 0153 stopped")
    _definers_intact("downgrade of 0153 stopped")
