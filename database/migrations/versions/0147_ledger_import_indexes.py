"""Two indexes on ledger_entries: a settlement file no longer reads the whole ledger for every line.

Revision ID: 0147 (draft approved by the owner 2026-12-26; its place in the order is not decided)
Revises: 0124

* ledger_entries_payment_idx (provider, provider_payment_id, id) for the recognition of a payment, the one row the
  settlement matching looks up per line (0094's ledger_settlement_classify, 0122's rematch and preview). Not unique, on
  purpose: the matching takes the first row, and a unique index could stop the poster.
* ledger_entries_streamer_idx (streamer_id) for what is asked per creator: the payout figures and the account holds.

No function, right, row or amount changes. A normal build, inside the migration's transaction: ledger reads continue and
ledger writes (the poster's, never a payment confirmation) wait until it is done. If it fails, or cannot get its lock within
env.py's 10 seconds, nothing of it stays. The downgrade drops both.
"""

from alembic import op

revision = "0147"
down_revision = "0124"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX ledger_entries_payment_idx ON public.ledger_entries (provider, provider_payment_id, id) "
               "WHERE entry_kind = 'gross_recognized'")
    op.execute("CREATE INDEX ledger_entries_streamer_idx ON public.ledger_entries (streamer_id)")


def downgrade() -> None:
    op.execute("DROP INDEX public.ledger_entries_payment_idx, public.ledger_entries_streamer_idx")
