"""Q92-G6 (Q-106 build, migration 0128): the Stripe reconciler compares a refund's or dispute's STATUS with the current
signed evidence of the same id, not only its id and amount.

Revision ID: 9022 (placeholder: the number and parent are set when this PR's turn comes)
Revises: 0101  (temporary: the head of this branch; 0128 follows 0127 on main)

Before: a finding (stripe_reconciler_findings, 0088) stood while no signed event of the same id had an amount at least
the listed one in the same currency, whatever its status. A refund that failed after it succeeded, with the failure's
event lost, was therefore "covered" by the earlier succeeded event: no finding, no payout block, the creator's share
of money that came back stayed paid (Q92-G6). The same held for a final state whose event was lost after the opening
one arrived (a pending refund listed as succeeded, an open dispute listed as lost).

Now a listed object, and a finding, is settled only by the CURRENT evidence of its id (payment_integrity_current,
provider stripe, not conflicting, the same currency, an amount at least the listed one) when that evidence is
  * the listed state itself (Stripe's status mapped exactly as 0071 maps the signed events), or
  * a later state in 0071's Stripe lattice (refunds pending < succeeded < failed / canceled; disputes inquiry <
    chargeback < appeal < terminal): the listing was taken before a change the signed events already show.
Anything else is a finding: another state of the same rank (won against lost), an earlier one, no evidence, and any
status 0071 does not know (fail closed). A finding still blocks only its own donation's payout and is alerted once at
the next run (0088, unchanged).

Changed, with the rest of each body exactly as at 0088: payment_reconciler_record (the listed-object test and the
standing-finding test) and payment_payout_block_rows (reconciler_unmatched). No table, grant, role or other function
changes; findings and owner resolutions are read as before. The downgrade restores 0088's bodies.
"""

import importlib.util
import pathlib
import types

from alembic import op

revision = "9022"
down_revision = "0101"
branch_labels = None
depends_on = None


def _sibling(name: str) -> types.ModuleType:
    (path,) = pathlib.Path(__file__).parent.glob(f"{name}_*.py")
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name}_for_9022", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _once(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, old[:80]
    return text.replace(old, new, 1)


_M71, _M88 = _sibling("0071"), _sibling("0088")
RECORD = _M88.RECORD
BLOCK_ROWS = _M88.BLOCK_ROWS
# the bodies this revision replaces, as registered at head 0088 (app.payments.verify HEAD_DELTAS "0088")
PINS_BEFORE = {"payment_reconciler_record": "2627169aad48fd26c7841c19c3072f5c",
               "payment_payout_block_rows": "4f371dd7fe8a03f61d1cf232468d4202"}


def _mapped(kind: str, status: str) -> tuple[str, str]:
    """Stripe's raw status as 0071 records a signed event: (phase, status); NULL status for one 0071 does not know."""
    refund = " ".join(f"WHEN '{k}' THEN '{v}'" for k, v in _M71.REFUND_STATUS.items())
    phase = " ".join(f"WHEN '{k}' THEN '{v[0]}'" for k, v in _M71.DISPUTE_STATUS.items())
    dispute = " ".join(f"WHEN '{k}' THEN '{v[1]}'" for k, v in _M71.DISPUTE_STATUS.items())
    return (f"(CASE WHEN {kind} = 'dispute' THEN CASE {status} {phase} END END)",
            f"(CASE WHEN {kind} = 'refund' THEN CASE {status} {refund} END "
            f"WHEN {kind} = 'dispute' THEN CASE {status} {dispute} END END)")


def _rank(kind: str, phase: str, status: str) -> str:
    """0071's Stripe lattice (payment_integrity_current's phase_rank, status_rank for a known Stripe state)."""
    return (f"ROW(CASE WHEN {kind} = 'refund' THEN 0 WHEN {status} IN ('won', 'lost', 'closed') THEN 3 "
            f"WHEN {phase} = 'pre_arbitration' THEN 2 WHEN {phase} = 'chargeback' THEN 1 ELSE 0 END, "
            f"CASE WHEN {kind} = 'refund' THEN CASE {status} WHEN 'pending' THEN 0 WHEN 'processed' THEN 1 ELSE 2 END "
            f"ELSE CASE {status} WHEN 'action_required' THEN 0 WHEN 'under_review' THEN 1 ELSE 2 END END)")


def _settled(kind: str, ref: str, status: str, amount: str, currency: str) -> str:
    """The current signed evidence of `ref` is the listed state, or a later one; never for an unknown status."""
    phase, mapped = _mapped(kind, status)
    return f"""({mapped} IS NOT NULL AND EXISTS (
                  SELECT 1 FROM public.payment_integrity_current c
                  WHERE c.provider = 'stripe' AND c.provider_ref = {ref} AND c.kind = {kind} AND NOT c.conflicting
                    AND c.currency = {currency} AND c.amount_paise >= {amount}
                    AND ((c.phase IS NOT DISTINCT FROM {phase} AND c.status = {mapped})
                         OR {_rank("c.kind", "c.phase", "c.status")} > {_rank(kind, phase, mapped)})))"""


def _unmatched(f: str) -> str:
    """Finding `f` stands: no owner resolution, and the current evidence of its id has not reached its state."""
    return f"""NOT EXISTS (SELECT 1 FROM public.stripe_reconciler_resolutions sr WHERE sr.finding_id = {f}.id)
                  AND NOT {_settled(f"{f}.kind", f"{f}.provider_ref", f"{f}.provider_status", f"{f}.amount",
                                    f"{f}.currency")}"""


_LISTED_0088 = """IF NOT EXISTS (SELECT 1 FROM public.payment_integrity_events se WHERE se.provider = 'stripe'
                       AND se.provider_ref = v_ref AND se.amount_paise >= v_amount AND se.currency = v_currency) THEN"""
RECORD_BEFORE = _once(_M88.RECORD_SQL, "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
RECORD_NEW = _once(RECORD_BEFORE, _LISTED_0088,
                   f"""IF NOT {_settled("v_kind", "v_ref", "v_status", "v_amount", "v_currency")} THEN""")
RECORD_NEW = _once(RECORD_NEW, "a listed fact signed evidence already covers is no finding",
                   "a listed state the current signed evidence has reached is no finding (Q92-G6)")
RECORD_NEW = _once(RECORD_NEW, _M88._unmatched("f"), _unmatched("f"))
BLOCK_ROWS_BEFORE = _M88.BLOCK_ROWS_NEW
BLOCK_ROWS_NEW = _once(BLOCK_ROWS_BEFORE, _M88._unmatched("rf"), _unmatched("rf"))
BLOCK_ROWS_NEW = _once(BLOCK_ROWS_NEW, "-- W8 (D1): the reconciler listed a refund or dispute no signed evidence of the "
                       "same id covers", "-- W8 (D1), Q92-G6: the reconciler listed a refund or dispute state the "
                       "current signed evidence of its id has not reached")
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
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_proc WHERE oid IN ('{RECORD}'::regprocedure, '{BLOCK_ROWS}'::regprocedure)
                         AND (proowner <> 'hyperchat_owner'::regrole OR NOT prosecdef
                              OR NOT proconfig @> ARRAY['search_path=pg_catalog, pg_temp'])) THEN
                RAISE EXCEPTION '{label}: a replaced definer has the wrong owner, security or search path';
            END IF;
        END $$
    """)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    _pins_are(PINS_BEFORE, "9022 stopped")
    op.execute(RECORD_NEW)
    op.execute(BLOCK_ROWS_NEW)
    _definers_intact("9022 stopped")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(RECORD_BEFORE)
    op.execute(BLOCK_ROWS_BEFORE)
    _pins_are(PINS_BEFORE, "downgrade of 9022 stopped")
    _definers_intact("downgrade of 9022 stopped")
