"""GP-07: the creator's preferred payment gateway (Global Payments PDP v1.0 GP-07, v1.2 §3: "Creators may express a
preferred gateway, but this preference cannot override gateway eligibility"; binding revisions §3.3).

Revision ID: 9003  (placeholder, number at merge)
Revises: 0088

* streamers.preferred_gateway: NULL (no preference), 'razorpay' or 'stripe'. The creator sets it in the dashboard
  settings (the runtime roles' table-level UPDATE on streamers already covers a new column; no grant changes).
  It only REORDERS the gateways a donor is offered (app.payments.stripe.gateways): it never adds one, so India and an
  unknown country stay Razorpay only and Stripe is offered only while its own readiness holds. Nothing that
  authorizes a checkout or an attempt reads it.

No function, trigger or grant changes. Downgrade refuses while any creator has a preference (it would drop their
setting silently).
"""

from alembic import op

revision = "9003"
down_revision = "0088"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE public.streamers ADD COLUMN preferred_gateway text "
               "CONSTRAINT streamers_preferred_gateway_check CHECK (preferred_gateway IN ('razorpay', 'stripe'))")


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM public.streamers WHERE preferred_gateway IS NOT NULL) THEN
                RAISE EXCEPTION 'downgrade of 9003 stopped: a creator has a preferred gateway (clear it first)';
            END IF;
        END $$
    """)
    op.execute("ALTER TABLE public.streamers DROP COLUMN preferred_gateway")
