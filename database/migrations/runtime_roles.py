"""The one list of database roles (L-R1). deploy/postgres/roles.sql must match it (database/tests/test_runtime_roles.py).

Every NEW migration takes its role lists from here, loading this file by path as migrations load each other; it never
hard-codes a list or takes another migration's. Adding a role is one PR: roles.sql, its INTRODUCED entry and the
migration that grants to it. Merged migrations keep their own lists and are never edited.
"""

OWNER = "hyperchat_owner"
MIGRATOR = "hyperchat_migrator"
# runtime role -> the first revision that grants to it. An existing entry never changes.
INTRODUCED = {
    "hyperchat_app": "0007", "hyperchat_worker": "0007", "hyperchat_readonly": "0007",
    "hyperchat_lifecycle": "0023", "hyperchat_auth": "0024", "hyperchat_stepup": "0025",
    "hyperchat_payrecovery": "0053", "hyperchat_paymonitor": "0054", "hyperchat_alertdelivery": "0054",
    "hyperchat_rates": "0065", "hyperchat_ledger": "0067", "hyperchat_invoice_scan": "0077",
    "hyperchat_ledger_poster": "0087",  # 0145: also ledger_fx_hold_alert(), the one fixed alert it can write
    "hyperchat_settle": "0099",
    "hyperchat_history": "0114",  # owns admin_closed_history and reads its columns (Q-87); nothing runs as it
}
NOLOGIN = {"hyperchat_ledger", "hyperchat_history"}  # runtime roles nobody connects as
ALL_RUNTIME = tuple(INTRODUCED)
# 0007's default privileges give these two DML on every new table: for revoking that, never "every runtime role".
DEFAULT_DML = ("hyperchat_app", "hyperchat_worker")


def runtime_at(revision: str) -> tuple[str, ...]:
    """The runtime roles that exist once `revision` has run (a 9xxx placeholder: all of them)."""
    return tuple(role for role, since in INTRODUCED.items() if since <= revision)


def everyone() -> str:
    """Every runtime role and PUBLIC, for `REVOKE ... FROM`."""
    return ", ".join((*ALL_RUNTIME, "PUBLIC"))
