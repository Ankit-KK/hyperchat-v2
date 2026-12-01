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
(has_table_privilege, so through any membership too) and by ACL entry (any non-owner grantee).

The same class without a DELETE (coordinator review): donations.provider_order_id was not unique (0004 indexes it
only), and the app may delete an order_lookup row once it is older than 30 days (0056, the cleanup). So for an old
still-pending Razorpay order: delete its lookup row, insert a new donation with the same provider_order_id, insert a
lookup row pointing at it, and a late capture of that order (Razorpay orders do not expire by default) resolves through
order_lookup to the new donation, whose provider_order_id passes 0056's check. Two objects close it:
* donations_provider_order_v2_key: a partial UNIQUE index on provider_order_id over V2 rows (legacy_source_table IS
  NULL). Legacy rows are left out: the cutover import loads them with triggers off but indexes on, and the
  reconciliation tolerates legacy duplicate groups (etl/reconcile.py), so an all-rows index could abort the cutover.
  The upgrade refuses, changing nothing, while V2 rows already share a provider_order_id (it reports the count).
* donations_order_claim_guard (BEFORE INSERT, keyed on current_user like 0053 / 0056): a runtime role may not insert
  a donation whose provider_order_id any other donation, imported ones included, already holds. A runtime UPDATE of
  provider_order_id is already refused (0032's fixed checkout provenance), so INSERT is the only runtime way to claim
  an order. The receive and recovery definers write as the owner and are exempt; the index still binds them.
Stripe was not open: its receive also binds the signed client_reference_id to donations.order_id, which is UNIQUE.

Downgrade drops the trigger, its function and the index, and restores the exact previous grants: DELETE to
hyperchat_app and hyperchat_worker.
"""

from alembic import op

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None

EVERYONE = ("hyperchat_app, hyperchat_worker, hyperchat_auth, hyperchat_lifecycle, hyperchat_stepup, "
            "hyperchat_readonly, hyperchat_payrecovery, hyperchat_paymonitor, hyperchat_alertdelivery, PUBLIC")

CLAIM_GUARD = r"""
    CREATE FUNCTION public.donations_order_claim_guard() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        -- one payment order or session, one donation: a runtime role cannot claim an order another donation holds
        -- (an old pending order whose lookup row the cleanup may delete, or an imported one)
        IF current_user::text IN ('hyperchat_app', 'hyperchat_worker', 'hyperchat_auth', 'hyperchat_lifecycle', 'hyperchat_stepup', 'hyperchat_readonly')
           AND NEW.provider_order_id IS NOT NULL
           AND EXISTS (SELECT 1 FROM public.donations d WHERE d.provider_order_id = NEW.provider_order_id) THEN
            RAISE EXCEPTION 'this payment order already belongs to a donation'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END $$
"""


def upgrade() -> None:
    op.execute("""
        DO $$
        DECLARE n bigint;
        BEGIN
            SELECT count(*) INTO n FROM (SELECT provider_order_id FROM public.donations
                                         WHERE provider_order_id IS NOT NULL AND legacy_source_table IS NULL
                                         GROUP BY 1 HAVING count(*) > 1) x;
            IF n > 0 THEN
                RAISE EXCEPTION '0059 stopped: % provider_order_id value(s) held by more than one V2 donation (nothing '
                                'was changed; review them before the unique index)', n;
            END IF;
        END $$
    """)
    op.execute("CREATE UNIQUE INDEX donations_provider_order_v2_key ON public.donations (provider_order_id) "
               "WHERE provider_order_id IS NOT NULL AND legacy_source_table IS NULL")
    op.execute(CLAIM_GUARD)
    op.execute(f"REVOKE ALL ON FUNCTION public.donations_order_claim_guard() FROM {EVERYONE}")
    op.execute("CREATE TRIGGER donations_order_claim_guard BEFORE INSERT ON public.donations "
               "FOR EACH ROW EXECUTE FUNCTION public.donations_order_claim_guard()")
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
                IF has_function_privilege(r, 'public.donations_order_claim_guard()', 'EXECUTE') THEN
                    RAISE EXCEPTION '0059 stopped: % may execute donations_order_claim_guard', r;
                END IF;
            END LOOP;
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_proc WHERE oid = 'public.donations_order_claim_guard()'::regprocedure
                       AND proowner <> 'hyperchat_owner'::regrole) THEN
                RAISE EXCEPTION '0059 stopped: donations_order_claim_guard is not owned by hyperchat_owner';
            END IF;
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_class c, pg_catalog.aclexplode(c.relacl) a
                       WHERE c.oid = 'public.donations'::regclass AND a.grantee <> c.relowner
                         AND a.privilege_type IN ('DELETE', 'TRUNCATE')) THEN
                RAISE EXCEPTION '0059 stopped: a role other than the owner holds DELETE or TRUNCATE on public.donations';
            END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute("GRANT DELETE ON public.donations TO hyperchat_app, hyperchat_worker")  # 0007's grants, exactly
    op.execute("DROP TRIGGER donations_order_claim_guard ON public.donations")
    op.execute("DROP FUNCTION public.donations_order_claim_guard()")
    op.execute("DROP INDEX public.donations_provider_order_v2_key")
