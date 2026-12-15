"""A revoked agency session is final: no update of it is accepted any more (owner 2026-12-16, Q-82). Draft: deployment
needs its own go.

Revision ID: 0115
Revises: 0114  (TEMPORARY down_revision 0099: 0100-0114 are not on main yet; the real parent is set once, at its turn)

0063's trigger kept revoked_at of a revoked session, but still let its idle expiry and last-seen time move (the creator
sessions' trigger, 0024, does not). From here any UPDATE of a revoked session is refused, for every role and whatever
the statement's own conditions are. The trigger sees the newest committed row, so a request that waited for a
revocation is refused too. Deleting rows (an account's removal, a later retention job) stays as it was.

Only the body of agency_sessions_guard changes: same owner, no grant, no data. The downgrade puts 0063's body back.
"""

from alembic import op

revision = "0115"
down_revision = "0099"  # TEMPORARY: 0114 at its turn (see above)
branch_labels = None
depends_on = None

REVOKED_0063 = "(OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at)"
REVOKED = "OLD.revoked_at IS NOT NULL"


def _guard(revoked: str) -> str:
    return f"""
        CREATE OR REPLACE FUNCTION public.agency_sessions_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.id <> OLD.id OR NEW.account_id <> OLD.account_id OR NEW.token_hash <> OLD.token_hash
               OR NEW.csrf_token_hash <> OLD.csrf_token_hash OR NEW.created_at <> OLD.created_at
               OR NEW.absolute_expires_at <> OLD.absolute_expires_at
               OR {revoked}
               OR (OLD.revoked_at IS NULL AND NEW.revoked_at IS NULL AND OLD.idle_expires_at <= now()) THEN
                RAISE EXCEPTION 'an agency session can only slide while live, or be revoked once'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            RETURN NEW;
        END $$
    """


def upgrade() -> None:
    op.execute(_guard(REVOKED))


def downgrade() -> None:
    op.execute(_guard(REVOKED_0063))
