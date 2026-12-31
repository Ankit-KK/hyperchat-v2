"""One entry more in both lists of missing payment safeguards (9158, recovery lock draft). Deployment needs its own go.

Revision ID: 9158
Revises: 0140

Creator payouts and agency payments open only when every safeguard they need is installed (0123). `financial_recovery_lock`,
the safeguard for the time after a database restore, joins both lists. The migration that brings it takes its entry out.

* payout_safeguards_missing: 0123's six entries and this one.
* agency_payment_safeguards_missing: 0138's text with this one added to the fixed entries. Its two checks stay as they are.

Both sides were closed before and stay closed. No table, column, right, role, trigger or stored row changes. The downgrade
restores both texts; the other entries still close both sides.
"""

import importlib.util
import pathlib

from alembic import op

revision = "9158"
down_revision = "0140"
branch_labels = None
depends_on = None

ENTRY = "financial_recovery_lock"


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_9158", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _with_entry(sql: str) -> str:
    end = "']::text[]"  # of the fixed entries
    assert sql.count(end) == 1 and ENTRY not in sql
    return sql.replace(end, f"', '{ENTRY}']::text[]")


OLD_SQL = {
    "payout_safeguards_missing": _load("0123_ledger_held_funds.py").MISSING_SQL.replace(
        "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1),
    "agency_payment_safeguards_missing": _load("0138_agency_payment_safeguards.py").NEW_SQL[
        "agency_payment_safeguards_missing"],
}
NEW_SQL = {name: _with_entry(sql) for name, sql in OLD_SQL.items()}


def upgrade() -> None:
    for sql in NEW_SQL.values():
        op.execute(sql)


def downgrade() -> None:
    for sql in OLD_SQL.values():
        op.execute(sql)
