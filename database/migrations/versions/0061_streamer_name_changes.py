"""T19 creator display-name edits (owner decision D-M2a, 2026-10-29): streamer_name_changes, the audit trail of every
display-name change made through the dashboard, and the history behind its limit of 3 changes per rolling 30 days.

Revision ID: 0061
Revises: 0060 (T37, granted before this head)

One row per APPLIED change (an unchanged name writes none): the creator, the old and new name, the acting user (an
audit id, no foreign key, as 0039) and how they acted ('owner' or 'admin'), stamped by the database clock. The API's
role (hyperchat_app) writes it in the same transaction as the streamers UPDATE, under the creator's row lock, and
counts the creator's rows of the last 30 days first (the index below). The rows are append-only for every runtime
role: 0007's default privileges gave app and worker full DML, so the API keeps SELECT and INSERT only and the worker
nothing; readonly keeps 0007's SELECT. A creator's rows go with the creator (ON DELETE CASCADE, as 0020's
creator_status_events), so deleting a synthetic creator needs no extra cleanup.

No payment object changes: PAY-15 registers this head as no_payment_delta.
Downgrade refuses while any row exists (the history would be lost and the limit reset).
"""

from alembic import op

revision = "0061"
down_revision = "0060"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE public.streamer_name_changes (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            streamer_id uuid NOT NULL REFERENCES public.streamers(id) ON DELETE CASCADE,
            old_name text NOT NULL,
            new_name text NOT NULL CHECK (char_length(new_name) BETWEEN 1 AND 100),
            actor_user_id uuid NOT NULL,
            actor_via text NOT NULL CHECK (actor_via IN ('owner', 'admin')),
            created_at timestamptz NOT NULL DEFAULT now(),
            CHECK (new_name <> old_name)
        )
    """)
    op.execute("CREATE INDEX streamer_name_changes_streamer_idx "
               "ON public.streamer_name_changes (streamer_id, created_at)")
    op.execute("REVOKE ALL ON public.streamer_name_changes FROM hyperchat_app, hyperchat_worker")
    op.execute("GRANT SELECT, INSERT ON public.streamer_name_changes TO hyperchat_app")


def downgrade() -> None:
    op.execute("""
        DO $$
        DECLARE n bigint;
        BEGIN
            SELECT count(*) INTO n FROM public.streamer_name_changes;
            IF n > 0 THEN
                RAISE EXCEPTION 'downgrade of 0061 stopped: % display-name change record(s) would be lost (nothing '
                                'was changed); the operational rollback is the previous release', n;
            END IF;
        END $$
    """)
    op.execute("DROP TABLE public.streamer_name_changes")
