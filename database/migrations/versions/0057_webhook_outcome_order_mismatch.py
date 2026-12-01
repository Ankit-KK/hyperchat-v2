"""Every outcome the payment definers write is accepted by its CHECK (the receive definer's order_mismatch, recovery's
not_a_v2_checkout), and a second captured payment on a paid donation raises the refund alert (GP v1.2 Phase 0
refresh FU-1 and F8, owner 2026-12-01).

Revision ID: 0057
Revises: 0056

FU-1 (the bug): 0056's razorpay_webhook_receive writes outcome 'order_mismatch' when the signed order is not the
locked donation's provider_order_id (the order_lookup redirect), but payment_webhook_events_outcome_check still
allows only 0010's outcomes plus 0029's three integrity outcomes. The event INSERT raised check_violation and rolled
back the whole receive call: the event record and the captured_without_donation refund alert were lost, the route
answered an error and Razorpay redelivered indefinitely. Nothing was credited (fail-closed), but the attack went
unrecorded and unalerted. The CHECK now also allows 'order_mismatch'.

The outcome inventory (every value either definer can write, read from the 0056 bodies): razorpay_webhook_receive
writes completed, failed, already_paid, already_failed, ignored, no_order, unknown_order, account_mismatch,
amount_mismatch, currency_mismatch, payment_mismatch, payment_not_found (0010), integrity_recorded,
integrity_unknown_payment, integrity_mismatch (0029) and order_mismatch (0056): order_mismatch is the only one the
CHECK lacked. payment_recover_captured writes no webhook event; it writes payment_recovery_events (result recovered,
already_paid or refused, all allowed) with a refusal code that payment_recovery_events_refusal_check requires to match
^[a-z_]{1,40}$. Its code not_a_v2_checkout (0053, a donation that is not a V2 checkout) has a digit: that refusal
raised check_violation instead of writing its audited 'refused' row, the same defect found by the same test. The
CHECK now allows digits (^[a-z0-9_]{1,40}$), still lower-case identifier codes only. A test walks both definers'
live source and asserts every value is accepted (database/tests/test_migrations.py), so a value cannot drift again.

F8: a second, different captured payment for an already-paid donation (it credits nothing) was only logged by the
API. razorpay_webhook_receive (CREATE OR REPLACE) now raises the same deduplicated captured_without_donation refund
alert for it, in the receive transaction, as the mismatch outcomes do. Its outcome stays 'already_paid' (the
donation's state; nothing about it changes); the alert names the new payment id. A redelivery of the payment that
paid the donation is not a second capture and raises nothing. The body is 0056's with exactly that line changed.

Downgrade refuses while any webhook event carries 'order_mismatch' or any recovery refusal has a digit (as 0029's
downgrade does for its outcomes); otherwise it restores the 0056 receive body and the two earlier CHECKs.
"""

import importlib.util
import pathlib
import types

from alembic import op

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None

OUTCOMES_0029 = ("completed", "failed", "already_paid", "already_failed", "ignored", "no_order", "unknown_order",
                 "account_mismatch", "amount_mismatch", "currency_mismatch", "payment_mismatch", "payment_not_found",
                 "integrity_recorded", "integrity_unknown_payment", "integrity_mismatch")
NEW_OUTCOMES = ("order_mismatch",)
REFUSAL_0053, REFUSAL_0057 = "^[a-z_]{1,40}$", "^[a-z0-9_]{1,40}$"


def _sibling(name: str) -> types.ModuleType:
    """An earlier migration module (the source of the body this one changes and its downgrade restores)."""
    (path,) = pathlib.Path(__file__).parent.glob(f"{name}_*.py")
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name}_for_0057", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RECEIVE_0056 = _sibling("0056").RECEIVE_NEW
_CAPTURE_0056 = ("""
                    v_capture := v_type = 'payment.captured' AND v_check IN ('amount_mismatch', 'currency_mismatch', 'payment_mismatch', 'payment_not_found');
""")
_CAPTURE_0057 = ("""
                    -- and a second, different captured payment on an already-paid donation (0057, F8): it credits
                    -- nothing either (r is the row as locked, before any UPDATE above)
                    v_capture := v_type = 'payment.captured' AND (v_check IN ('amount_mismatch', 'currency_mismatch', 'payment_mismatch', 'payment_not_found')
                        OR (r.payment_status = 'success' AND r.provider_payment_id IS DISTINCT FROM v_payment));
""")
assert RECEIVE_0056.count(_CAPTURE_0056) == 1
RECEIVE_NEW = RECEIVE_0056.replace(_CAPTURE_0056, _CAPTURE_0057)


def _outcome_check(values) -> None:
    listed = ", ".join(f"'{v}'" for v in values)
    op.execute("ALTER TABLE public.payment_webhook_events DROP CONSTRAINT payment_webhook_events_outcome_check, "
               f"ADD CONSTRAINT payment_webhook_events_outcome_check CHECK (outcome IN ({listed}))")


def _refusal_check(pattern: str) -> None:
    op.execute("ALTER TABLE public.payment_recovery_events DROP CONSTRAINT payment_recovery_events_refusal_check, "
               f"ADD CONSTRAINT payment_recovery_events_refusal_check CHECK (refusal ~ '{pattern}')")


def upgrade() -> None:
    _outcome_check(OUTCOMES_0029 + NEW_OUTCOMES)
    _refusal_check(REFUSAL_0057)
    op.execute(RECEIVE_NEW)  # CREATE OR REPLACE: + the second-capture refund alert


def downgrade() -> None:
    op.execute(f"""
        DO $$
        DECLARE outcomes bigint; refusals bigint;
        BEGIN
            SELECT count(*) INTO outcomes FROM public.payment_webhook_events WHERE outcome = 'order_mismatch';
            SELECT count(*) INTO refusals FROM public.payment_recovery_events WHERE refusal !~ '{REFUSAL_0053}';
            IF outcomes > 0 OR refusals > 0 THEN
                RAISE EXCEPTION 'downgrade of 0057 stopped: % webhook event(s) with outcome order_mismatch and % '
                                'recovery refusal(s) with a digit would be lost (nothing was changed)', outcomes, refusals;
            END IF;
        END $$
    """)
    op.execute(RECEIVE_0056)  # restore the 0056 receive body
    _refusal_check(REFUSAL_0053)
    _outcome_check(OUTCOMES_0029)
