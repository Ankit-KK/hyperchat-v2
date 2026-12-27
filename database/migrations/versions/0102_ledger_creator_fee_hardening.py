"""Creator fee: the database itself requires the passkey grant, and admins can read the rate history (row 7.12).

Revision ID: 0102 (assigned by the owner 2026-12-15)
Revises: 0101

No table, role or trigger; no stored row is read into a new one, changed or removed. A donation keeps the rate its
ledger entries were posted with, and the rate rule is not touched, so past and future calculations stay as they are.

* ledger_creator_rate_set(streamer, fee_bp, effective_from, reason, actor): 0067's text with two additions (same
  signature, result columns and ACL). First, the passkey grant. While step-up enforcement is 'draft',
  stepup_authorize returns NULL for a transaction that presented no grant, and 0067 then stored the rate with no
  approval. Now:
      no grant                         -> 'step_up_required', nothing is written (0090's rule)
      a grant of another administrator -> 'not_authorized', nothing is written (the actor is an argument here)
  stepup_authorize already binds the grant to exactly this creator, fee, start and reason, and takes only one that was
  consumed in this transaction and not claimed yet, so a grant is spent once. The earlier refusals keep their order and
  need no grant. The caller rolls back on every answer but 'set'.
  Second, the owner's limit on scheduling (2026-12-16, Q-85): a start more than 366 days after now() answers
  'effective_too_far', before any grant is needed; exactly 366 days is allowed. A schedule is never rewritten, so a
  mistyped year would block the creator's fee for good. The limit is 8784 hours, not '366 days': adding days to a
  timestamptz follows the session's time zone and moves by an hour across a clock change. Only a new change is
  checked: a start stored earlier stays, however far away it is.
* ledger_admin_creator_rates(actor, streamer, limit, offset): new, in 0093's style (STABLE, read only, an active admin
  or nothing is read, EXECUTE hyperchat_app only). The creator's rates, newest start first, with the default and the fee
  in force now. It returns neither the admin's email nor the grant id, only whether a grant was recorded: rates stored
  before this revision may have none, and they stay as they are. hyperchat_app still has no SELECT on the table.

The downgrade restores 0067's function text and drops the reader. It reopens the draft gap in the database.

Owner condition L-FEE-2 is unchanged: V1's custom rates are verified before any rate is set on live data.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0102"
down_revision = "0101"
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
ADMIN = _load(_HERE / "0093_ledger_admin_reads.py").ADMIN
EVERYONE = _ROLES.everyone()
ROLES_SQL = ", ".join(f"'{r}'" for r in (*_ROLES.ALL_RUNTIME, "public"))
RATE_SET = "public.ledger_creator_rate_set(uuid, integer, timestamp with time zone, text, uuid)"
HISTORY = "public.ledger_admin_creator_rates(uuid, uuid, integer, integer)"


def _once(sql: str, old: str, new: str) -> str:
    assert sql.count(old) == 1, old
    return sql.replace(old, new)


OLD_SET_SQL = _once(_LEDGER.SET_RATE_SQL, "CREATE FUNCTION ", "CREATE OR REPLACE FUNCTION ")
MAX_AHEAD = "interval '8784 hours'"  # 366 days of 24 hours, in every session time zone
_PAST = "            RETURN QUERY SELECT 'effective_in_past'::text, NULL::bigint; RETURN;\n        END IF;\n"
_ANCHOR = "            'ledger_creator_rates.set');\n"
SET_SQL = _once(_once(OLD_SET_SQL, _PAST, _PAST + f"""\
        IF v_from > now() + {MAX_AHEAD} THEN
            RETURN QUERY SELECT 'effective_too_far'::text, NULL::bigint; RETURN;
        END IF;
"""), _ANCHOR, _ANCHOR + """\
        IF v_grant IS NULL THEN  -- draft's legacy path: a fee needs its own approval in every state
            RETURN QUERY SELECT 'step_up_required'::text, NULL::bigint; RETURN;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM public.stepup_grants g WHERE g.id = v_grant AND g.user_id = p_actor) THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::bigint; RETURN;
        END IF;
""")

HISTORY_SQL = f"""
    CREATE FUNCTION public.ledger_admin_creator_rates(p_actor uuid, p_streamer uuid, p_limit integer, p_offset integer)
    RETURNS TABLE (o_result text, o_data jsonb)
    LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF NOT {ADMIN} THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::jsonb; RETURN;
        END IF;
        IF p_streamer IS NULL OR p_limit IS NULL OR p_limit < 1 OR p_limit > 200
           OR p_offset IS NULL OR p_offset < 0 OR p_offset > 100000 THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::jsonb; RETURN;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM public.streamers s WHERE s.id = p_streamer) THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::jsonb; RETURN;
        END IF;
        RETURN QUERY SELECT 'ok'::text, jsonb_build_object(
            'mode', 'shadow', 'streamer_id', p_streamer, 'limit', p_limit, 'offset', p_offset,
            'total', (SELECT count(*) FROM public.ledger_creator_rates r WHERE r.streamer_id = p_streamer),
            'default_fee_bp', {_LEDGER.DEFAULT_FEE_BP},
            'current_fee_bp', COALESCE((SELECT r.fee_bp FROM public.ledger_creator_rates r
                                         WHERE r.streamer_id = p_streamer AND r.effective_from <= now()
                                         ORDER BY r.effective_from DESC, r.id DESC LIMIT 1), {_LEDGER.DEFAULT_FEE_BP}),
            'rates', COALESCE((
                SELECT jsonb_agg(to_jsonb(x) ORDER BY x.effective_from DESC, x.id DESC)
                  FROM (SELECT r.id, r.fee_bp, r.tds_bp, r.effective_from, r.previous_fee_bp, r.actor_user_id, r.reason,
                               r.stepup_grant_id IS NOT NULL AS has_grant, r.recorded_at
                          FROM public.ledger_creator_rates r WHERE r.streamer_id = p_streamer
                         ORDER BY r.effective_from DESC, r.id DESC LIMIT p_limit OFFSET p_offset) x), '[]'::jsonb));
    END $$
"""

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE
        g text;
        f text;
        bad text[] := ARRAY[]::text[];
    BEGIN
        FOREACH g IN ARRAY ARRAY[{ROLES_SQL}] LOOP
            FOREACH f IN ARRAY ARRAY['{RATE_SET}', '{HISTORY}'] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = 'hyperchat_app') THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF has_table_privilege('hyperchat_app', 'public.ledger_creator_rates', 'SELECT, INSERT, UPDATE, DELETE') THEN
            bad := bad || 'hyperchat_app on public.ledger_creator_rates'::text;
        END IF;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0102 stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    op.execute(SET_SQL)
    op.execute(HISTORY_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION {HISTORY} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {HISTORY} TO hyperchat_app")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {HISTORY}")
    op.execute(OLD_SET_SQL)
