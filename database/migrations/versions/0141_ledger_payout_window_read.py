"""Payout batches: one narrow read of the window's end and of "are you the recorded approver".
Draft: deployment needs its own go.

Revision ID: 0141 (allocated by the owner 2026-12-23)
Revises: 0124 (temporary, no release order is chosen; the final parent is set at the merge)

No table, role, trigger, table right, stored row or other function changes.

* ledger_admin_payout_windows(actor, batches): new, STABLE, read only, EXECUTE hyperchat_app only, at most 100 batches.
  Nothing is read unless p_actor is an active administrator with a session that is live at that moment, which it asks
  0122's admin_session_present (its limits are described there); above READ COMMITTED it is an error.
      approver_recorded   an approver is in force now
      you_are_approver    p_actor is that approver
      batches             per batch: id, and, until it is rejected, expired or exported (then both are null):
          window_ends_at      the start of the window plus its length under the rule in force now
          window_has_passed   approve, manifest or export would refuse the batch for its age now
  The window and the approver come from 0090's own expressions, and the start is 0097's: the build, and after the
  manifest the manifest. A policy recorded later can still move the end of an open batch.
* window_has_passed is information only. It is not the state "expired": that is an event the payout run records. It
  changes no batch, releases no money and authorizes nothing; every payout function checks the window itself again.
* It never returns who the approver is, nor any other part of the policy. hyperchat_app still cannot read that table.

The API stops returning account ids of the administrators who acted (docs/operations/payout-identities.md). The ids stay
in the append-only payout records, which this migration does not touch.

The downgrade drops the function; nothing is stored. An API that calls it must be taken back first.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0141"
down_revision = "0124"
branch_labels = None
depends_on = None


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem[:12]}_for_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_HERE = pathlib.Path(__file__).parent
_BATCHES = _load(_HERE / "0090_ledger_payout_batches.py")
_ROLES = _load(_HERE.parent / "runtime_roles.py")
# only READ COMMITTED sees a session ended since the transaction began (owner 2026-12-23)
READ_AT_READ_COMMITTED = """IF current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'an administrator read runs at READ COMMITTED only' USING ERRCODE = 'invalid_transaction_state';
        END IF;"""
EVERYONE = _ROLES.everyone()
ROLES_SQL = ", ".join(f"'{r}'" for r in (*_ROLES.ALL_RUNTIME, "public"))
READER = "public.ledger_admin_payout_windows(uuid, bigint[])"
BATCHES_MAX = 100  # one page of the batch list

READER_SQL = f"""
    CREATE FUNCTION public.ledger_admin_payout_windows(p_actor uuid, p_batches bigint[])
    RETURNS TABLE (o_result text, o_data jsonb)
    LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        {READ_AT_READ_COMMITTED}
        IF NOT public.admin_session_present(p_actor) THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::jsonb; RETURN;
        END IF;
        IF p_batches IS NULL OR cardinality(p_batches) > {BATCHES_MAX} THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::jsonb; RETURN;
        END IF;
        RETURN QUERY
            WITH rule AS (SELECT ({_BATCHES.POLICY_NOW}) AS approver, {_BATCHES.WINDOW} AS length),
            batch AS (
                SELECT b.id,
                       COALESCE((SELECT m.recorded_at FROM public.ledger_payout_batch_events m
                                 WHERE m.batch_id = b.id AND m.event = 'manifested'), b.built_at) AS starts,
                       EXISTS (SELECT 1 FROM public.ledger_payout_batch_events e WHERE e.batch_id = b.id
                               AND e.event IN ('rejected', 'expired', 'exported')) AS ended
                FROM public.ledger_payout_batches b WHERE b.id = ANY (p_batches))
            SELECT 'ok'::text, jsonb_build_object(
                'approver_recorded', rule.approver IS NOT NULL,
                'you_are_approver', COALESCE(rule.approver = p_actor, false),
                'batches', COALESCE((
                    SELECT jsonb_agg(jsonb_build_object(
                        'id', batch.id,
                        'window_ends_at', CASE WHEN NOT batch.ended THEN batch.starts + rule.length END,
                        -- written as the payout functions write it, so both agree to the microsecond
                        'window_has_passed', CASE WHEN NOT batch.ended THEN batch.starts < now() - rule.length END)
                        ORDER BY batch.id) FROM batch), '[]'::jsonb))
            FROM rule;
    END $$
"""

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE
        g text;
        bad text[] := ARRAY[]::text[];
    BEGIN
        FOREACH g IN ARRAY ARRAY[{ROLES_SQL}] LOOP
            IF has_function_privilege(g, '{READER}', 'EXECUTE') <> (g = 'hyperchat_app') THEN
                bad := bad || format('%s EXECUTE %s', g, '{READER}');
            END IF;
        END LOOP;
        IF has_table_privilege('hyperchat_app', 'public.ledger_payout_approval_policy', 'SELECT, INSERT, UPDATE, DELETE') THEN
            bad := bad || 'hyperchat_app on public.ledger_payout_approval_policy'::text;
        END IF;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0141 stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    op.execute(READER_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION {READER} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {READER} TO hyperchat_app")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {READER}")
