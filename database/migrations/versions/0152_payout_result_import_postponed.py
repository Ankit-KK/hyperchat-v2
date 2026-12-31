"""Reserved number without a change: the payout result import stays postponed (owner decision Q-138, 2026-12-22).

Revision ID: 0152
Revises: 0151

Empty on purpose, both ways. Only the version row moves: no schema, data, permission, financial or configuration change.

* This number was planned for the import of payout results. That import is NOT implemented. It stays postponed until its
  requirements are settled (Q-26) and approved, and then takes the next available migration number, not this one.
* Nothing may read this revision as "payouts are confirmed": an exported payout still is not a confirmed one.
* No existing financial safeguard changes, and no later migration depends on anything from here.
"""

revision = "0152"
down_revision = "0151"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
