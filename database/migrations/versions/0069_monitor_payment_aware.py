"""The captured-payment monitor alerts a second, different captured payment on an already-paid order (F8, monitor
half; GP v1.2 refresh 02 §5, test T-GP-12; Stripe plan 07 §6; owner go 2026-12-04).

Revision ID: 0069   (granted by the coordinator 2026-12-04)
Revises: 0068   (the Partner commission-rate store; merges first)

0057 made razorpay_webhook_receive raise the captured_without_donation refund alert for a second, different captured
payment on a paid donation. The SEC-06 monitor still could not see that case: it suppressed a capture whenever the
ORDER's donation was paid, in two places:
* payment_monitor_alert (0054): `EXISTS (... provider_order_id = p_order_id AND payment_status = 'success')`;
* app.paymonitor's run: the captured list was filtered by "the order is paid" before the definer was even called.
So a second capture that never reached the receiver (a webhook outage, a lost delivery) was never alerted by anyone.

Now a capture is suppressed only when it IS the success payment of a donation (donations.provider_payment_id is
partial-UNIQUE, 0010): `EXISTS (... provider_payment_id = p_payment_id AND payment_status = 'success')`. The
already-alerted rule (once per payment id) and every other line are 0054's, rendered from the 0054 revision file
(CREATE OR REPLACE: same signature, owner and grants, so payment_launch_readiness's definer list is unchanged).
app.paymonitor makes the same comparison by payment id (the same PR).

Downgrade restores 0054's body byte for byte. It loses no data (alerts already written stay), so it is not refused.
"""

import importlib.util
import pathlib
import types

from alembic import op

revision = "0069"
down_revision = "0068"
branch_labels = None
depends_on = None


def _sibling(name: str) -> types.ModuleType:
    """An earlier migration module (the source of the body this one changes and its downgrade restores)."""
    (path,) = pathlib.Path(__file__).parent.glob(f"{name}_*.py")
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name}_for_0069", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _replace(sql: str) -> str:
    assert sql.count("\nCREATE FUNCTION ") == 1
    return sql.replace("\nCREATE FUNCTION ", "\nCREATE OR REPLACE FUNCTION ", 1)


ALERT_0054 = _replace(_sibling("0054").MONITOR_ALERT_SQL)
_SUPPRESS_0054 = ("    IF EXISTS (SELECT 1 FROM public.donations x WHERE x.provider_order_id = p_order_id "
                  "AND x.payment_status = 'success')\n")
_SUPPRESS_NEW = ("    -- this payment is the success payment of a donation (F8: never \"the order is paid\": a second,\n"
                 "    -- different capture on a paid order is alerted)\n"
                 "    IF EXISTS (SELECT 1 FROM public.donations x WHERE x.provider_payment_id = p_payment_id "
                 "AND x.payment_status = 'success')\n")
assert ALERT_0054.count(_SUPPRESS_0054) == 1
ALERT_NEW = ALERT_0054.replace(_SUPPRESS_0054, _SUPPRESS_NEW)


def upgrade() -> None:
    op.execute(ALERT_NEW)


def downgrade() -> None:
    op.execute(ALERT_0054)
