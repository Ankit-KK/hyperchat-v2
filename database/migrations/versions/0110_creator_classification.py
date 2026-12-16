"""An administrator marks creators real or test, for public statistics only (Q-65; owner approval 2026-12-15; design
SEC1-DESIGN-test-creator-marker-20261215).

Revision ID: 0110
Revises: 0108  (temporary: 0109 takes its place between them; the real parent is set when this PR's turn comes)

* creator_classification_events: one row per creator and change: which value over which, who, the passkey approval, why
  and when. The newest row (highest id) is the creator's value; no row means not classified. No default, no backfill and
  no column on streamers (hyperchat_app may update that table, and its rows are locked by new donations). Append-only
  for every role, the owner too.
* creator_classify(creators, actor, classification, reason) (SECURITY DEFINER, EXECUTE hyperchat_app): 1 to 100
  creators, named one by one. Step-up creator.classify {classification, creators: how many} on creators:{SHA-256 of the
  ids, sorted and joined by ','}, so an approval fits exactly that list and that value. The grant is required whatever
  stepup_enforcement says (0082's rule) and is the actor's own. All or nothing: a creator that does not exist, or that
  has this value already, refuses the whole list.

Read by app.public.repository and the admin creator list alone: checkout, fees, the ledger, commission, KYC, activation
and payouts never read it. Not to be used before gate P-8.

Downgrade refuses (changing nothing) while any event exists: it would erase an administrator's recorded decision.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0110"
down_revision = "0108"
branch_labels = None
depends_on = None


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem[:13]}_for_0110", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _previous_actions() -> tuple:
    """The step-up action list of the newest earlier migration that defines one, whatever the chain."""
    here = pathlib.Path(__file__)
    for path in sorted(here.parent.glob("[0-9]*_*.py"), reverse=True):
        if path.name[:4] >= revision[:4] or "ACTIONS = " not in path.read_text(encoding="utf-8"):
            continue
        return tuple(_load(path).ACTIONS)
    raise RuntimeError("no earlier step-up action list")


ROLES = _load(pathlib.Path(__file__).resolve().parents[1] / "runtime_roles.py")
OLD_ACTIONS = _previous_actions()
ACTION = "creator.classify"
ACTIONS = OLD_ACTIONS + (ACTION,)  # app.stepup.canonical.ACTIONS
EVENTS = "public.creator_classification_events"
CLASSIFY = "public.creator_classify(uuid[], uuid, text, text)"

TABLE_SQL = f"""
    CREATE TABLE {EVENTS} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,  -- the order of the changes
        streamer_id uuid NOT NULL REFERENCES public.streamers(id) ON DELETE RESTRICT,
        previous text CHECK (previous IN ('real', 'test')),  -- NULL: it was not classified
        classification text NOT NULL CHECK (classification IN ('real', 'test')),
        actor_user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
        grant_id uuid NOT NULL,  -- the passkey approval; the creators of one list share it
        reason text NOT NULL CHECK (char_length(btrim(reason)) BETWEEN 1 AND 500),
        created_at timestamptz NOT NULL DEFAULT now(),
        CHECK (previous IS DISTINCT FROM classification),
        UNIQUE (grant_id, streamer_id)
    );
    CREATE INDEX creator_classification_events_streamer_idx ON {EVENTS} (streamer_id, id DESC)
"""

CLASSIFY_SQL = f"""
    CREATE FUNCTION public.creator_classify(p_creators uuid[], p_actor uuid, p_classification text, p_reason text)
    RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE v_reason text := btrim(p_reason); v_n integer := cardinality(p_creators); v_list text; v_grant uuid;
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
            RETURN 'not_authorized';
        END IF;
        IF p_classification IS NULL OR p_classification NOT IN ('real', 'test')
           OR v_n IS NULL OR v_n NOT BETWEEN 1 AND 100
           OR v_n <> (SELECT count(DISTINCT c) FROM unnest(p_creators) c) THEN  -- a NULL or a repeated creator
            RETURN 'bad_request';
        ELSIF nullif(v_reason, '') IS NULL OR char_length(v_reason) > 500 THEN
            RETURN 'reason_required';
        END IF;
        PERFORM pg_advisory_xact_lock(hashtextextended('creator_classify', 0));  -- one change of these values at a time
        IF v_n <> (SELECT count(*) FROM public.streamers WHERE id = ANY (p_creators)) THEN
            RETURN 'not_found';
        ELSIF EXISTS (SELECT 1 FROM (SELECT DISTINCT ON (e.streamer_id) e.classification FROM {EVENTS} e
                                     WHERE e.streamer_id = ANY (p_creators) ORDER BY e.streamer_id, e.id DESC) newest
                      WHERE newest.classification = p_classification) THEN
            RETURN 'unchanged';
        END IF;
        SELECT encode(sha256(convert_to(string_agg(c::text, ',' ORDER BY c), 'UTF8')), 'hex') INTO v_list
        FROM unnest(p_creators) c;
        v_grant := public.stepup_authorize('{ACTION}', 'creators:' || v_list,
                                           jsonb_build_object('classification', p_classification, 'creators', v_n),
                                           'creators.classify');
        IF v_grant IS NULL THEN  -- draft, and no grant was presented: refused here all the same
            RETURN 'step_up_required';
        ELSIF NOT EXISTS (SELECT 1 FROM public.stepup_grants s WHERE s.id = v_grant AND s.user_id = p_actor) THEN
            RETURN 'not_authorized';  -- another administrator's approval; the caller rolls back
        END IF;
        INSERT INTO {EVENTS} (streamer_id, previous, classification, actor_user_id, grant_id, reason)
        SELECT c, (SELECT e.classification FROM {EVENTS} e WHERE e.streamer_id = c ORDER BY e.id DESC LIMIT 1),
               p_classification, p_actor, v_grant, v_reason
        FROM unnest(p_creators) c;
        RETURN 'classified';
    END $$
"""


def _action_check(actions, valid: bool = True) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    quoted = ", ".join(f"'{a}'" for a in actions)
    op.execute(f"ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({quoted})){'' if valid else ' NOT VALID'}")


def upgrade() -> None:
    op.execute(TABLE_SQL)
    op.execute(f"CREATE TRIGGER creator_classification_events_append_only BEFORE UPDATE OR DELETE ON {EVENTS} "
               "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(f"CREATE TRIGGER creator_classification_events_append_only_truncate BEFORE TRUNCATE ON {EVENTS} "
               "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(CLASSIFY_SQL)
    _action_check(ACTIONS)
    # 0007's default privileges gave the runtime roles DML: revoke, then grant exactly
    op.execute(f"REVOKE ALL ON {EVENTS} FROM {ROLES.everyone()}")
    op.execute(f"REVOKE ALL ON SEQUENCE {EVENTS}_id_seq FROM {ROLES.everyone()}")
    op.execute(f"GRANT SELECT ON {EVENTS} TO hyperchat_app, hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {CLASSIFY} FROM {ROLES.everyone()}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {CLASSIFY} TO hyperchat_app")


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {EVENTS}) THEN
                RAISE EXCEPTION 'downgrade of 0110 stopped: creator classifications are recorded (nothing was changed); '
                                'the operational rollback is a restore';
            END IF;
        END $$
    """)
    _action_check(OLD_ACTIONS, valid=False)
    op.execute(f"DROP FUNCTION {CLASSIFY}")
    op.execute(f"DROP TABLE {EVENTS}")
