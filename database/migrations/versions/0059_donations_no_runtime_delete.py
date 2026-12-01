"""No runtime role deletes a donation: closes the cascade bypass of 0056's order_lookup guard (owner 2026-12-01).

Revision ID: 0059
Revises: 0058

The bypass: order_lookup.donation_id is ON DELETE CASCADE (0004). The cascade runs as the table owner, so 0056's
order_lookup_delete_guard (keyed on current_user) lets it through. A stolen runtime credential could delete a PENDING
donation (0053's guard refuses only a paid one), which removes its order_lookup row, then insert a new donation and a
new order_lookup row for the same Razorpay order or Stripe Checkout Session and so re-bind the signed payment to a
donation it chose (another creator, donor name or message). Both gateways resolve through order_lookup.

The fix removes the first step at its root: REVOKE DELETE and TRUNCATE ON public.donations from every runtime role
and PUBLIC. Before this migration only hyperchat_app and hyperchat_worker held DELETE (0007's grants); no runtime role
held TRUNCATE. No application, worker, ETL, cleanup or deploy code deletes a donation: every such DELETE in the
repository is a test or smoke cleanup that runs as the owner. 0053's donations_authenticity_guard and 0031's
donations_credit_delete_guard stay as defence in depth (they still bind a role the owner grants DELETE to).

The other tables whose FK cascades from donations (ON DELETE CASCADE): telegram_callback_mapping,
discord_callback_mapping, donation_transcripts and moderator_notifications. None has a delete guard and app and worker
hold DELETE on each directly, so a cascade from donations reached nothing a runtime role could not already delete; with
no runtime DELETE on donations no cascade from it starts as a runtime role at all. The RESTRICT children
(payment_webhook_events, payment_integrity_events, payment_recovery_events, donation_reversals) never cascade.
order_lookup is the only guarded cascade child. Nothing cascades INTO donations (streamers RESTRICT, exchange_rates NO
ACTION; streamers_moderators SET NULL only clears approved_by_moderator_id).

0007's default privileges are unchanged (they apply to tables created later, not to donations). The daily cleanup
(app.maintenance) deletes order_lookup rows older than 30 days, never donations, and is unaffected.

A self-check refuses unless no runtime role and not PUBLIC holds DELETE or TRUNCATE on donations, by effective right
(has_table_privilege, so through any membership too) and by ACL entry (any non-owner grantee). Downgrade restores the
exact previous grants: DELETE to hyperchat_app and hyperchat_worker.
"""

from alembic import op

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None

EVERYONE = ("hyperchat_app, hyperchat_worker, hyperchat_auth, hyperchat_lifecycle, hyperchat_stepup, "
            "hyperchat_readonly, hyperchat_payrecovery, hyperchat_paymonitor, hyperchat_alertdelivery, PUBLIC")


def upgrade() -> None:
    op.execute(f"REVOKE DELETE, TRUNCATE ON public.donations FROM {EVERYONE}")
    op.execute("""
        DO $$
        DECLARE r text; p text;
        BEGIN
            FOREACH r IN ARRAY ARRAY['hyperchat_app', 'hyperchat_worker', 'hyperchat_auth', 'hyperchat_lifecycle',
                                     'hyperchat_stepup', 'hyperchat_readonly', 'hyperchat_payrecovery',
                                     'hyperchat_paymonitor', 'hyperchat_alertdelivery', 'public'] LOOP
                FOREACH p IN ARRAY ARRAY['DELETE', 'TRUNCATE'] LOOP
                    IF has_table_privilege(r, 'public.donations', p) THEN
                        RAISE EXCEPTION '0059 stopped: % has % on public.donations', r, p;
                    END IF;
                END LOOP;
            END LOOP;
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_class c, pg_catalog.aclexplode(c.relacl) a
                       WHERE c.oid = 'public.donations'::regclass AND a.grantee <> c.relowner
                         AND a.privilege_type IN ('DELETE', 'TRUNCATE')) THEN
                RAISE EXCEPTION '0059 stopped: a role other than the owner holds DELETE or TRUNCATE on public.donations';
            END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute("GRANT DELETE ON public.donations TO hyperchat_app, hyperchat_worker")  # 0007's grants, exactly
