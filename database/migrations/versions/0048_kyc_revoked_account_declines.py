"""Security audit run-5 (owner decision 2026-11-29, "Declines still count"): a revoked Didit account can never
approve, but its declines and expiries still veto.

0045 made kyc_receive_webhook return 'account_revoked' for every receipt signed by a revoked account, so a genuine
Didit Declined or Kyc Expired on a revoked account's session was dropped. That contradicted the veto rule
(docs/kyc.md: a Declined or Kyc Expired on ANY of the user's sessions, revoked accounts included, vetoes every older
approval) and let a fraud decline that arrived after a revocation go unrecorded.

Now, after the signature check, a revoked account's receipt goes on only when its status is 'Declined' or
'Kyc Expired'. Every other status (an approval above all) still returns 'account_revoked' and records nothing. The
adverse receipt then takes the normal path (receipt row, its own account's session only, kyc_record_provider_status).
Approvals of revoked accounts were never counted by kyc_effective, and this does not change that.

Any account's secret may leak, a live one's as well as a revoked one's. A body's created_at is the provider time that
orders every status: a far-future Declined would veto every later approval of that user for years
(kyc_sessions.adverse_at), and a far-future Approved would outrank every later decline. So on every account, a
created_at more than 5 minutes ahead of now (the skew the signed timestamps already allow) is recorded as now. Within
those 5 minutes nothing changes, so near-now events from a provider clock slightly ahead of ours keep their order.

kyc_receive_webhook is re-created from 0045's text with three asserted swaps (one replaces 0045's refusal): bodies otherwise identical, same
owner, grants and search_path. No table data is read or written. Downgrade restores 0045's body; adverse receipts
recorded meanwhile stay recorded (the audit is append-only, and they veto as they would have).
"""

import importlib.util
import pathlib

from alembic import op

revision = "0048"
down_revision = "0047"
branch_labels = None
depends_on = None

ADVERSE = "('Declined', 'Kyc Expired')"
SKEW = "5 minutes"  # the clock skew the signed timestamps already accept (300 s); within it, order is kept


def _swap(sql: str, old: str, new: str) -> str:
    assert sql.count(old) == 1, f"source text changed: {old!r}"
    return sql.replace(old, new)


def original() -> str:
    """kyc_receive_webhook as 0045 created it."""
    path = pathlib.Path(__file__).with_name("0045_kyc_witness_suspension_account_revoke.py")
    spec = importlib.util.spec_from_file_location("_hyperchat_0045", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.functions()["kyc_receive_webhook"]


def function() -> str:
    sql = _swap(original(), "            s public.kyc_sessions%ROWTYPE;\n",
                "            s public.kyc_sessions%ROWTYPE; v_revoked boolean;\n")
    sql = _swap(sql,
                "            IF (v_account = 'primary' AND prim.revoked_at IS NOT NULL)\n"
                "               OR (v_account <> 'primary' AND extra.revoked_at IS NOT NULL) THEN\n"
                "                RETURN 'account_revoked';  -- 0045: a revoked account's receipts are never recorded\n"
                "            END IF;\n",
                "            v_revoked := (v_account = 'primary' AND prim.revoked_at IS NOT NULL)\n"
                "                         OR (v_account <> 'primary' AND extra.revoked_at IS NOT NULL);\n")
    return _swap(sql,
                 "            IF v_type NOT IN ('status.updated', 'data.updated') THEN\n",
                 "            IF v_revoked THEN  -- 0048: a revoked account never approves; its declines still veto\n"
                 f"                IF v_status IS NULL OR v_status NOT IN {ADVERSE} THEN\n"
                 "                    RETURN 'account_revoked';\n"
                 "                END IF;\n"
                 "            END IF;\n"
                 f"            IF v_at > clock_timestamp() + interval '{SKEW}' THEN  -- 0048: no far-future status\n"
                 "                v_at := clock_timestamp();\n"
                 "            END IF;\n"
                 "            IF v_type NOT IN ('status.updated', 'data.updated') THEN\n")


def upgrade() -> None:
    op.execute(function())


def downgrade() -> None:
    op.execute(original())
