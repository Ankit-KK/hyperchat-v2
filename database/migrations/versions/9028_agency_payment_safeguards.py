"""An agency invoice that ever had a payment keeps its amount, and a void needs the payments switch (SR-A2-1, SR-A2-4;
owner 2026-12-23, 0138). Draft: deployment needs its own go.

Revision ID: 9028 (placeholder; 0138 is allocated and is taken at the merge, after 0137)
Revises: 9027 (0137)

A void says that a payment RECORD is wrong. It does not say that the money came back. Until now a voided invoice could
be invalidated, which freed its amount to be invoiced and paid a second time.

* agency_invoice_decide refuses to invalidate an invoice that has any payment record, live or voided
  ('payment_recorded'), and no passkey, reason or administrator changes the answer.
* agency_invoices_guard refuses the same change for every writer, the owner too.
* agency_invoices_payable no longer lists such an invoice: a payout reading that list would pay it again. After a
  void the only next payment record is a correction, as before (0106).
* agency_invoice_payment_void refuses while the 'payments' switch record is off ('payments_disabled'), as the payment
  and the correction already do. Nothing here turns the switch on.
* agency_payment_safeguards_missing: 0137's list without `voided_payment_kept` while this safeguard is complete: the four
  texts above, the trigger that runs the guard and the two that keep payment records. A missing or changed text, a
  missing or switched-off trigger (its name, table and state are looked at, nothing else) and an unknown answer keep the
  entry. The other entries stay, so agency payments stay closed. A later migration that replaces one of the four texts
  renews this list too, or the entry comes back.

The amount stays reserved, so the agency's available balance does not grow. Not solved here: money that really came
back. That needs stored evidence, its own approval and a reconciliation (tracker SR-A2-1b); until then such an invoice
stays approved.

The decision and the void are 0137's texts with one addition each: who may ask, the passkey calls, the locks and the audit
events are theirs. No table, column, right, role or stored row changes. The upgrade stops if an invoice with a payment
record is already invalidated: its amount is free again and somebody has to look at it first. The downgrade restores
the texts and so reopens both defects.
"""

import hashlib
import importlib.util
import pathlib

from alembic import op

revision = "9028"
down_revision = "9027"
branch_labels = None
depends_on = None


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_9028", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _before(sql: str, anchor: str, addition: str) -> str:
    assert sql.count(anchor) == 1, anchor
    return sql.replace(anchor, addition + anchor)


SESSIONS, PAYMENTS = _load("9027_administrator_sessions.py"), _load("0106_agency_invoice_payments.py")
OLD_SQL = {
    "agency_invoice_decide": SESSIONS.NEW_SQL["agency_invoice_decide"],
    "agency_invoice_payment_void": SESSIONS.NEW_SQL["agency_invoice_payment_void"],
    "agency_invoices_guard": PAYMENTS.GUARD_SQL,
    "agency_invoices_payable": PAYMENTS.PAYABLE_SQL.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1),
    "agency_payment_safeguards_missing": SESSIONS.LIST_SQL,
}
NEW_SQL = {
    "agency_invoice_decide": _before(
        OLD_SQL["agency_invoice_decide"], "        IF target = 'under_review' AND i.document_state <> 'clean' THEN",
        """        IF target = 'invalidated' AND EXISTS (
                SELECT 1 FROM public.agency_invoice_payments p WHERE p.invoice_id = i.id) THEN  -- voided or not
            RETURN QUERY SELECT 'payment_recorded'::text, i.state; RETURN;
        END IF;
"""),
    "agency_invoice_payment_void": _before(
        OLD_SQL["agency_invoice_payment_void"], "        IF i.state <> 'paid' THEN",
        """        IF NOT public.agency_finance_switch_on('payments') THEN
            RETURN QUERY SELECT 'payments_disabled'::text, NULL::uuid; RETURN;
        END IF;
"""),
    "agency_invoices_guard": _before(
        OLD_SQL["agency_invoices_guard"], "        -- 'paid' only with a live payment record;",
        """        -- a void never says that the money came back: the amount is never free again (SR-A2-1)
        IF NEW.state = 'invalidated' AND OLD.state = 'approved' AND EXISTS (
                SELECT 1 FROM public.agency_invoice_payments p WHERE p.invoice_id = NEW.id) THEN
            RAISE EXCEPTION 'an agency invoice that had a payment is never invalidated'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
"""),
    "agency_invoices_payable": _before(
        OLD_SQL["agency_invoices_payable"], "          AND COALESCE((SELECT b.available_minor",
        """          AND NOT EXISTS (SELECT 1 FROM public.agency_invoice_payments p WHERE p.invoice_id = i.id)
"""),
}


def _md5(name: str) -> str:
    sql = NEW_SQL[name]
    return hashlib.md5(sql[sql.index("$$") + 2:sql.rindex("$$")].encode()).hexdigest()


# What is there is counted: a missing or unknown part is not, so the entry stays.
_COMPLETE = f"""(SELECT count(*) FROM (VALUES
                ('public.agency_invoice_decide(uuid, uuid, text, text)', '{_md5("agency_invoice_decide")}'),
                ('public.agency_invoice_payment_void(uuid, uuid, text)', '{_md5("agency_invoice_payment_void")}'),
                ('public.agency_invoices_guard()', '{_md5("agency_invoices_guard")}'),
                ('public.agency_invoices_payable(timestamptz)', '{_md5("agency_invoices_payable")}')) AS f(name, body)
             JOIN pg_proc p ON p.oid = to_regprocedure(f.name) WHERE md5(p.prosrc) = f.body)
            + (SELECT count(*) FROM (VALUES
                ('public.agency_invoices', 'agency_invoices_guard'),
                ('public.agency_invoice_payments', 'agency_invoice_payments_append_only'),
                ('public.agency_invoice_payments', 'agency_invoice_payments_append_only_truncate')) AS t(rel, name)
               JOIN pg_trigger g ON g.tgrelid = to_regclass(t.rel) AND g.tgname = t.name WHERE g.tgenabled IN ('O', 'A'))
            = 7"""
_REST = OLD_SQL["agency_payment_safeguards_missing"]
assert _REST.count("'voided_payment_kept', ") == 1
NEW_SQL["agency_payment_safeguards_missing"] = _before(_REST.replace("'voided_payment_kept', ", ""), "\n    $$\n", f"""
        || CASE WHEN {_COMPLETE}
        THEN ARRAY[]::text[] ELSE ARRAY['voided_payment_kept'] END""")


def upgrade() -> None:
    op.execute("""
        DO $$
        DECLARE n bigint;
        BEGIN
            SELECT count(*) INTO n FROM public.agency_invoices i WHERE i.state = 'invalidated'
                AND EXISTS (SELECT 1 FROM public.agency_invoice_payments p WHERE p.invoice_id = i.id);
            IF n > 0 THEN
                RAISE EXCEPTION '0138 stopped: % invalidated agency invoice(s) had a payment (nothing was changed); '
                                'check first whether the same commission was invoiced again', n;
            END IF;
        END $$
    """)
    for sql in NEW_SQL.values():
        op.execute(sql)


def downgrade() -> None:
    for sql in OLD_SQL.values():
        op.execute(sql)
