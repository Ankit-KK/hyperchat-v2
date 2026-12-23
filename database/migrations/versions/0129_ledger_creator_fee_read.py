"""Creator fee: one read with the fee in force, since when, and the changes scheduled after it (for #418).

Revision ID: 0129 (allocated by the owner 2026-12-20, round 13)
Revises: 0121

No table, role, trigger, grant on a table or stored row changes; 0102's two functions are not touched.

* ledger_admin_creator_fee(actor, streamer): new, in 0093's and 0102's style (STABLE, read only, EXECUTE hyperchat_app
  only). Nothing is read unless p_actor is an active administrator with a session that is not revoked and whose idle
  and absolute expiry both lie ahead by the clock, not by the start of the transaction; above READ COMMITTED it is an
  error. The check is in the function, so a direct call is held to it too.
  Everything is read at one database time, returned as `as_of`:
      current      the rate the poster would take for a donation made at as_of (0067: the newest row with
                   effective_from <= the time, effective_from DESC then id DESC). No such row = the OD-L1 default,
                   returned as current_source 'default' with current_effective_from and current_rate_id null: the
                   default has no recorded start, and none is invented.
      scheduled    the rows with effective_from > as_of, soonest first, at most 50, with scheduled_total counting all.
      changes_active  always false here, with changes_active_reason 'l_fee_2_not_recorded': owner condition L-FEE-2
                   (V1's custom rates verified before any rate is set on live data) has no database record, so a screen
                   shows the fee but offers no change. Only a later migration with such a record can make it true. It
                   does not refuse anything: ledger_creator_rate_set (0102) keeps its own passkey rule.
  It returns neither the admin's email nor the grant id, only whether a grant was recorded, as 0102 does.

The downgrade drops the reader; nothing is stored.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0129"
down_revision = "0121"
branch_labels = None
depends_on = None


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem[:12]}_for_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_HERE = pathlib.Path(__file__).parent
_LEDGER = _load(_HERE / "0067_ledger_foundation.py")
_ROLES = _load(_HERE.parent / "runtime_roles.py")
# p_actor (owner 2026-12-23): an active administrator with a session that is live now, not when the transaction began; and
# only READ COMMITTED sees a session ended since then
SIGNED_IN = """EXISTS (SELECT 1 FROM public.sessions live JOIN public.users person ON person.id = live.user_id
                       WHERE person.id = p_actor AND person.role = 'admin' AND person.is_active
                         AND live.revoked_at IS NULL AND live.idle_expires_at > clock_timestamp()
                         AND live.absolute_expires_at > clock_timestamp())"""
READ_AT_READ_COMMITTED = """IF current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'an administrator read runs at READ COMMITTED only' USING ERRCODE = 'invalid_transaction_state';
        END IF;"""
EVERYONE = _ROLES.everyone()
ROLES_SQL = ", ".join(f"'{r}'" for r in (*_ROLES.ALL_RUNTIME, "public"))
READER = "public.ledger_admin_creator_fee(uuid, uuid)"
SCHEDULED_MAX = 50

READER_SQL = f"""
    CREATE FUNCTION public.ledger_admin_creator_fee(p_actor uuid, p_streamer uuid)
    RETURNS TABLE (o_result text, o_data jsonb)
    LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        v_at timestamptz := now();  -- one time for the current fee and the schedule
        c record;
    BEGIN
        {READ_AT_READ_COMMITTED}
        IF NOT {SIGNED_IN} THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::jsonb; RETURN;
        END IF;
        IF p_streamer IS NULL THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::jsonb; RETURN;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM public.streamers s WHERE s.id = p_streamer) THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::jsonb; RETURN;
        END IF;
        -- 0067's poster rule, at v_at instead of a donation's created_at
        SELECT r.id, r.fee_bp, r.effective_from INTO c FROM public.ledger_creator_rates r
            WHERE r.streamer_id = p_streamer AND r.effective_from <= v_at
            ORDER BY r.effective_from DESC, r.id DESC LIMIT 1;
        RETURN QUERY SELECT 'ok'::text, jsonb_build_object(
            'mode', 'shadow', 'streamer_id', p_streamer, 'as_of', v_at,
            'default_fee_bp', {_LEDGER.DEFAULT_FEE_BP},
            'current_fee_bp', CASE WHEN c.id IS NULL THEN {_LEDGER.DEFAULT_FEE_BP} ELSE c.fee_bp END,
            'current_source', CASE WHEN c.id IS NULL THEN 'default' ELSE 'rate' END,
            'current_effective_from', c.effective_from,
            'current_rate_id', c.id,
            'scheduled_total', (SELECT count(*) FROM public.ledger_creator_rates r
                                 WHERE r.streamer_id = p_streamer AND r.effective_from > v_at),
            'scheduled', COALESCE((
                SELECT jsonb_agg(to_jsonb(x) ORDER BY x.effective_from, x.id)
                  FROM (SELECT r.id, r.fee_bp, r.effective_from, r.previous_fee_bp,
                               r.stepup_grant_id IS NOT NULL AS has_grant, r.recorded_at
                          FROM public.ledger_creator_rates r
                         WHERE r.streamer_id = p_streamer AND r.effective_from > v_at
                         ORDER BY r.effective_from, r.id LIMIT {SCHEDULED_MAX}) x), '[]'::jsonb),
            'changes_active', false,
            'changes_active_reason', 'l_fee_2_not_recorded');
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
        IF has_table_privilege('hyperchat_app', 'public.ledger_creator_rates', 'SELECT, INSERT, UPDATE, DELETE') THEN
            bad := bad || 'hyperchat_app on public.ledger_creator_rates'::text;
        END IF;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0129 stopped: %', array_to_string(bad, '; ');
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
