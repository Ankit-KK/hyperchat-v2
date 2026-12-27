"""Partner Program: an administrator marks an agency real or test, for public statistics only (OBS-2; owner approval
2026-12-15; design OBS-DESIGN-test-agency-marker-20261215).

Revision ID: 0108
Revises: 0107  (alert delivery reliability)

* agencies.classification: NULL (not classified), 'real' or 'test'. No default and no backfill: every existing and new
  agency is unclassified until an administrator says otherwise, and the public figures count only 'real' (a forgotten
  choice makes a figure too low, never too high).
* agency_classification_events: who set which value over which, why and when. Append-only for every role, the owner too.
* agency_classify(agency, actor, classification, reason) (SECURITY DEFINER, EXECUTE hyperchat_app): an active admin,
  step-up agency.classify {classification} on agency:{id}, a reason; the value and its event are one transaction. The
  passkey grant is required whatever stepup_enforcement says (0082's rule), is the actor's own, and is recorded. In
  any agency status (a closed test agency can still be marked), and both ways.

Read by app.public.repository and the admin agency list alone. Commission, accruals, invoices, holds, affiliations and
payout eligibility never read it, so agency_classify takes the agencies row only, not 0080's payability lock.

Downgrade refuses (changing nothing) while any event exists: it would erase an administrator's recorded decision.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0108"
down_revision = "0107"
branch_labels = None
depends_on = None


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem[:13]}_for_0108", path)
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
ACTION = "agency.classify"
ACTIONS = OLD_ACTIONS + (ACTION,)  # app.stepup.canonical.ACTIONS
EVENTS = "public.agency_classification_events"
CLASSIFY = "public.agency_classify(uuid, uuid, text, text)"

TABLE_SQL = f"""
    CREATE TABLE {EVENTS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        agency_id uuid NOT NULL REFERENCES public.agencies(id) ON DELETE RESTRICT,
        previous text CHECK (previous IN ('real', 'test')),  -- NULL: it was not classified
        classification text NOT NULL CHECK (classification IN ('real', 'test')),
        actor_user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
        grant_id uuid NOT NULL,  -- the passkey approval
        reason text NOT NULL CHECK (char_length(btrim(reason)) BETWEEN 1 AND 500),
        created_at timestamptz NOT NULL DEFAULT now(),
        CHECK (previous IS DISTINCT FROM classification)
    );
    CREATE INDEX agency_classification_events_agency_idx ON {EVENTS} (agency_id, created_at)
"""

CLASSIFY_SQL = f"""
    CREATE FUNCTION public.agency_classify(p_agency uuid, p_actor uuid, p_classification text, p_reason text)
    RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
    DECLARE g public.agencies%ROWTYPE; reason text := btrim(p_reason); v_grant uuid;
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
            RETURN 'not_authorized';
        END IF;
        IF p_classification IS NULL OR p_classification NOT IN ('real', 'test') THEN
            RETURN 'bad_request';
        ELSIF nullif(reason, '') IS NULL OR char_length(reason) > 500 THEN
            RETURN 'reason_required';
        END IF;
        SELECT * INTO g FROM public.agencies WHERE id = p_agency FOR UPDATE;
        IF NOT FOUND THEN
            RETURN 'not_found';
        ELSIF g.classification = p_classification THEN
            RETURN 'unchanged';
        END IF;
        v_grant := public.stepup_authorize('{ACTION}', 'agency:' || g.id,
                                           jsonb_build_object('classification', p_classification), 'agencies.classify');
        IF v_grant IS NULL THEN  -- draft, and no grant was presented: refused here all the same
            RETURN 'step_up_required';
        ELSIF NOT EXISTS (SELECT 1 FROM public.stepup_grants s WHERE s.id = v_grant AND s.user_id = p_actor) THEN
            RETURN 'not_authorized';  -- another administrator's approval; the caller rolls back
        END IF;
        UPDATE public.agencies SET classification = p_classification WHERE id = g.id;
        INSERT INTO {EVENTS} (agency_id, previous, classification, actor_user_id, grant_id, reason)
        VALUES (g.id, g.classification, p_classification, p_actor, v_grant, reason);
        RETURN 'classified';
    END $$
"""


def _action_check(actions, valid: bool = True) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    quoted = ", ".join(f"'{a}'" for a in actions)
    op.execute(f"ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({quoted})){'' if valid else ' NOT VALID'}")


def upgrade() -> None:
    op.execute("ALTER TABLE public.agencies ADD COLUMN classification text "
               "CONSTRAINT agencies_classification_check CHECK (classification IN ('real', 'test'))")
    op.execute(TABLE_SQL)
    op.execute(f"CREATE TRIGGER agency_classification_events_append_only BEFORE UPDATE OR DELETE ON {EVENTS} "
               "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(f"CREATE TRIGGER agency_classification_events_append_only_truncate BEFORE TRUNCATE ON {EVENTS} "
               "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(CLASSIFY_SQL)
    _action_check(ACTIONS)
    op.execute(f"REVOKE ALL ON {EVENTS} FROM {ROLES.everyone()}")
    op.execute(f"GRANT SELECT ON {EVENTS} TO hyperchat_app, hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {CLASSIFY} FROM {ROLES.everyone()}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {CLASSIFY} TO hyperchat_app")


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {EVENTS}) THEN
                RAISE EXCEPTION 'downgrade of 0108 stopped: agency classifications are recorded (nothing was changed); '
                                'the operational rollback is a restore';
            END IF;
        END $$
    """)
    _action_check(OLD_ACTIONS, valid=False)
    op.execute(f"DROP FUNCTION {CLASSIFY}")
    op.execute(f"DROP TABLE {EVENTS}")
    op.execute("ALTER TABLE public.agencies DROP COLUMN classification")
