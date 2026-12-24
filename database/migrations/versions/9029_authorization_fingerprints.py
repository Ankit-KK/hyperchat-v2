"""Six existing functions come under the payment verifier's watch as they are (owner 2026-12-23, 0139).
Draft: deployment needs its own go.

Revision ID: 9029 (placeholder; 0139 is allocated and is taken at the merge, after 0138)
Revises: 9027 (0137) until 0138 is below it

The verifier (backend app.payments.verify, HEAD_DELTAS) takes an existing function under watch only at a migration that
does not change its text, and only if that migration's own text decides who may run it. 0140 changes these six, so this
one comes first: from here on verify holds the fingerprint of the text each has today.

It restates the rights they have, in the order in which they were given, so even the stored grants stay the same. Nobody
gets or loses a right; no function, owner, setting, table or row changes. The registration itself is in verify, so the
downgrade has nothing to do.
"""

import importlib.util
import pathlib

from alembic import op

revision = "9029"
down_revision = "9027"
branch_labels = None
depends_on = None

_spec = importlib.util.spec_from_file_location("_hyperchat_roles_for_9029",
                                               pathlib.Path(__file__).parent.parent / "runtime_roles.py")
_ROLES = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ROLES)

RIGHTS = {  # function -> who may run it besides its owner, as 0024, 0025 and 0114 left it
    "stepup_consume(uuid, uuid, uuid, text, text, text)": "hyperchat_app, hyperchat_auth, hyperchat_lifecycle",
    "stepup_session_aal(uuid)": "hyperchat_stepup, hyperchat_app, hyperchat_auth, hyperchat_lifecycle",
    "stepup_guard_challenges()": None,
    "stepup_approve_credential(text, text, text, text)": None,
    "admin_account_record(text, uuid, uuid, uuid, uuid, text[], text, text, boolean, boolean, integer)":
        "hyperchat_app, hyperchat_auth",
    "auth_guard_sessions()": None,
}


def upgrade() -> None:
    for function, roles in RIGHTS.items():
        op.execute(f"REVOKE ALL ON FUNCTION public.{function} FROM {_ROLES.everyone()}")
        if roles:
            op.execute(f"GRANT EXECUTE ON FUNCTION public.{function} TO {roles}")


def downgrade() -> None:
    pass
