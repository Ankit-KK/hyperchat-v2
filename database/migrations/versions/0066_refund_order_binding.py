"""A signed refund or dispute is filed under a donation only when its order is that donation's, and a runtime
order_lookup row must name the donation that holds its order (Strix finding, owner go 2026-12-03).

Revision ID: 0066
Revises: 0065

The finding, confirmed against 0057's razorpay_webhook_receive (the body on main):
(a) the refund / dispute branch resolves the donation by the signed payment id, else through order_lookup (else the
    one donation holding the order), locks it and checks only the signing account. It never compares the signed
    order id with the locked donation's provider_order_id (the capture branch has done so since 0056). So evidence
    for a payment no donation holds could be filed under another donation: payment_integrity_events with that
    donation_id, which PAY-15 accounting reads.
(b) hyperchat_app holds INSERT on order_lookup (0056) and nothing tied a row to a donation that holds its order: a
    stolen API credential could insert (order_Y -> donation D) for an order no donation holds, and a signed refund
    for order_Y's payment then matched D by order.
Refunds were never lost (Strix's claim): the payment-id match comes first and reversals key on it.

1. razorpay_webhook_receive (CREATE OR REPLACE, new pin): after the row lock and the account check, a refund or
   dispute whose signed order id differs from the locked donation's provider_order_id is recorded as order_mismatch
   (0056's outcome, allowed by 0057's CHECK) and files NO integrity evidence: no payment_integrity_events row, so
   nothing reaches accounting. The webhook event row keeps the donation it was matched to, as the capture branch's
   order_mismatch does (the audit record of what was attempted). Matched by order, the donation must hold exactly the
   signed order; matched by payment id, a donation without a provider_order_id (imported history) is not compared
   (the payment id binds it), and an event that carries no order id is not compared. The body is 0057's with that
   one branch added.
2. order_lookup_insert_guard (BEFORE INSERT on order_lookup, runtime roles only, as 0056's delete guard): the row's
   donation must exist and hold razorpay_order_id as its provider_order_id and order_id as its order_id. Checkout
   (payments/repository.py create_donation, Razorpay and Stripe) inserts the donation first and the lookup row with
   the same values in one transaction, so it always passes. Owner and ETL rows are unaffected (keyed on current_user).

Downgrade refuses while a refund or dispute event carries order_mismatch (0066's evidence); otherwise it drops the
guard and restores 0057's receive body.
"""

import importlib.util
import pathlib
import types

from alembic import op

revision = "0066"
down_revision = "0065"
branch_labels = None
depends_on = None

RUNTIME = ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
           "hyperchat_readonly", "hyperchat_payrecovery", "hyperchat_paymonitor", "hyperchat_alertdelivery",
           "hyperchat_rates")
EVERYONE = ", ".join(RUNTIME) + ", PUBLIC"


def _sibling(name: str) -> types.ModuleType:
    """An earlier migration module (the source of the body this one changes and its downgrade restores)."""
    (path,) = pathlib.Path(__file__).parent.glob(f"{name}_*.py")
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name}_for_0066", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RECEIVE_0057 = _sibling("0057").RECEIVE_NEW
# the refund / dispute event types: the branch's own list, read from the body (the downgrade's evidence)
_BRANCH = "            IF v_type IN ("
assert RECEIVE_0057.count(_BRANCH) == 1
_types = RECEIVE_0057[RECEIVE_0057.index(_BRANCH) + len(_BRANCH):]
INTEGRITY_TYPES = tuple(t.strip().strip("'") for t in _types[:_types.index(")")].split(","))
assert "refund.created" in INTEGRITY_TYPES and "payment.dispute.created" in INTEGRITY_TYPES

_ACCOUNT = """
                    IF v_found AND NOT coalesce(r.account = ANY (v_signers), false) THEN  -- no account: never ours
                        v_outcome := 'account_mismatch';
                        v_event_donation := r.id;
                    ELSE
"""
_ORDER = """
                    IF v_found AND NOT coalesce(r.account = ANY (v_signers), false) THEN  -- no account: never ours
                        v_outcome := 'account_mismatch';
                        v_event_donation := r.id;
                    ELSIF v_found AND (v_p ->> 'order_id') IS NOT NULL
                          AND (v_match = 'order' OR r.provider_order_id IS NOT NULL)
                          AND r.provider_order_id IS DISTINCT FROM (v_p ->> 'order_id') THEN
                        -- 0066: the signed order is not this donation's; no evidence is filed under it
                        v_outcome := 'order_mismatch';
                        v_event_donation := r.id;
                    ELSE
"""
assert RECEIVE_0057.count(_ACCOUNT) == 1
RECEIVE_NEW = RECEIVE_0057.replace(_ACCOUNT, _ORDER)

_RUNTIME_LIST = ", ".join(f"'{r}'" for r in RUNTIME)
INSERT_GUARD = f"""
    CREATE FUNCTION public.order_lookup_insert_guard() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        -- a runtime order_lookup row names the donation that holds its order (checkout inserts both together), so a
        -- signed event for an order no donation holds cannot be routed to another donation (0066)
        IF current_user::text IN ({_RUNTIME_LIST})
           AND NOT EXISTS (SELECT 1 FROM public.donations d WHERE d.id = NEW.donation_id
                           AND d.provider_order_id = NEW.razorpay_order_id AND d.order_id = NEW.order_id) THEN
            RAISE EXCEPTION 'an order_lookup row must name the donation that holds its order'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END $$
"""


def upgrade() -> None:
    op.execute(RECEIVE_NEW)  # CREATE OR REPLACE: owner, search path and ACL stay 0053's
    op.execute(INSERT_GUARD)
    op.execute(f"REVOKE ALL ON FUNCTION public.order_lookup_insert_guard() FROM {EVERYONE}")
    op.execute("CREATE TRIGGER order_lookup_insert_guard BEFORE INSERT ON public.order_lookup "
               "FOR EACH ROW EXECUTE FUNCTION public.order_lookup_insert_guard()")


def downgrade() -> None:
    types_sql = ", ".join(f"'{t}'" for t in INTEGRITY_TYPES)
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.payment_webhook_events WHERE outcome = 'order_mismatch'
                       AND event_type IN ({types_sql})) THEN
                RAISE EXCEPTION '0066 downgrade refused: refund or dispute events carry order_mismatch (0066 evidence); '
                                'nothing was changed' USING ERRCODE = 'object_in_use';
            END IF;
        END $$
    """)
    op.execute("DROP TRIGGER order_lookup_insert_guard ON public.order_lookup")
    op.execute("DROP FUNCTION public.order_lookup_insert_guard()")
    op.execute(RECEIVE_0057)  # 0057's exact body
