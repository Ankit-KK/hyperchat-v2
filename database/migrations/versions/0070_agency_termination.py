"""Partner Program: partnership termination mechanics (owner go 2026-12-04). Invoice effects are left to owner decision
OD-P5 (no invoice exists yet); suspension accrual is OD-P4 and untouched.

Revision ID: 0070
Revises: 0068  (TODO(coordinator): 0069 once the Stripe I1 monitor fix exists; rebase then)

* agency_affiliations gains the state 'terminated' with terminated_at, terminated_by (an admin), termination_cause and
  an optional note. The cause is a closed set: creator_request | agency_request | admin_decision (ordinary ends),
  for_cause (fraud or breach: OD-P5's option (c) treats it differently, so the record carries it now) and
  agency_closed (set only by agency_close). A terminated affiliation is final: a trigger refuses every change to it,
  whoever writes.
* agency_affiliation_events gains the action 'terminated'.
* agency_affiliation_terminate(affiliation, actor, cause, note) (SECURITY DEFINER, EXECUTE hyperchat_app): an active
  admin and a step-up grant agency.affiliation.terminate on agency-affiliation:{id} with {cause}; an affiliation in
  review, awaiting its identity check or (later) active becomes terminated now; a refused or terminated one is refused.
* agency_close(agency, actor, cause, note) (SECURITY DEFINER, EXECUTE hyperchat_app): an active admin and a step-up
  grant agency.close on agency:{id} with {cause} (agency_request | admin_decision | for_cause). One transaction that
  locks the agency's open invitations and then the agency row (FOR UPDATE; the same order a redemption takes, so the
  two never deadlock) before changing anything: the agency becomes closed, every open affiliation is terminated (cause
  agency_closed; the closure's own cause is on its audit row), every open creator invitation and owner invitation is
  revoked and every live portal session of its owner is revoked. A concurrent redemption or owner-invite acceptance
  already takes the agency row FOR SHARE (0063, 0064) and so waits, then sees it closed; a sign-in inserts its session
  under a new trigger that takes the same lock and refuses a closed agency. agency_status_events keeps the audit
  (who, when, cause, why, what was cut); no runtime role writes it. A closed agency is final: a trigger refuses any
  status change away from 'closed'.
* No commission accrual, hold or invoice effect: accrual does not exist yet, and suspension accrual (OD-P4) and the
  effect on submitted invoices (OD-P5) are open owner decisions.
* agency_commission_rate_at(affiliation, at) answers NULL from the termination time on: a rate in force before keeps
  its history, nothing is in force after. agency_commission_rate_set already refuses a terminated affiliation.

Downgrade refuses (changing nothing) while any affiliation is terminated or any closure is recorded.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0070"
down_revision = "0068"  # TODO(coordinator): "0069" once the Stripe I1 monitor fix exists
branch_labels = None
depends_on = None


def _previous():
    path = pathlib.Path(__file__).with_name("0068_agency_commission_rates.py")
    spec = importlib.util.spec_from_file_location("_hyperchat_0068_for_0070", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


OLD_ACTIONS = _previous().ACTIONS
ACTIONS = OLD_ACTIONS + ("agency.affiliation.terminate", "agency.close")  # app.stepup.canonical.ACTIONS
DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"
RUNTIME = _previous().RUNTIME  # every runtime role, as 0068 lists them
EVERYONE = ", ".join((*RUNTIME, "PUBLIC"))
TERMINATE = "public.agency_affiliation_terminate(uuid, uuid, text, text)"
CLOSE = "public.agency_close(uuid, uuid, text, text)"
FINAL = (("agency_affiliations_final", "agency_affiliations", "agency_affiliation_final"),  # (trigger, table, fn)
         ("agencies_closed_final", "agencies", "agency_closed_final"),
         ("agency_sessions_agency_open", "agency_sessions", "agency_session_agency_open"))
CAUSES = ("creator_request", "agency_request", "admin_decision", "for_cause", "agency_closed")
CLOSE_CAUSES = ("agency_request", "admin_decision", "for_cause")
RATE_AT = """
    CREATE OR REPLACE FUNCTION public.agency_commission_rate_at(p_affiliation uuid, p_at timestamptz) RETURNS integer
    LANGUAGE sql STABLE {definer} AS $$
        SELECT r.rate_bp FROM public.agency_commission_rates r
        {join}
        WHERE r.affiliation_id = p_affiliation AND r.effective_from <= p_at {cond}
        ORDER BY r.effective_from DESC LIMIT 1
    $$
"""

# After the grants: exactly SELECT on agency_status_events for app and readonly, EXECUTE on the two definers for app
# only, the trigger functions for no one; any other privilege of a runtime role or PUBLIC stops the migration.
SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; p text; f text; bad text[] := '{{}}';
    BEGIN
        FOREACH g IN ARRAY ARRAY[{", ".join(f"'{r}'" for r in RUNTIME)}, 'public'] LOOP
            FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                IF has_table_privilege(g, 'public.agency_status_events', p)
                   <> (g IN ('hyperchat_app', 'hyperchat_readonly') AND p = 'SELECT') THEN
                    bad := bad || format('%s %s on agency_status_events', g, p);
                END IF;
            END LOOP;
            FOREACH f IN ARRAY ARRAY['{TERMINATE}', '{CLOSE}', {", ".join(f"'public.{fn}()'" for _, _, fn in FINAL)}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = 'hyperchat_app' AND f IN ('{TERMINATE}', '{CLOSE}')) THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0070 stopped: unexpected privileges: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def _quoted(values) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _action_check(actions, valid: bool = True) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    op.execute(f"ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({_quoted(actions)})){'' if valid else ' NOT VALID'}")


def upgrade() -> None:
    causes, close_causes = _quoted(CAUSES), _quoted(CLOSE_CAUSES)
    op.execute(f"""
        ALTER TABLE public.agency_affiliations
            ADD COLUMN terminated_at timestamptz,
            ADD COLUMN terminated_by uuid REFERENCES public.users(id) ON DELETE RESTRICT,
            ADD COLUMN termination_cause text CHECK (termination_cause IN ({causes})),
            ADD COLUMN termination_note text CHECK (char_length(termination_note) <= 500),
            DROP CONSTRAINT agency_affiliations_state_check,
            ADD CONSTRAINT agency_affiliations_state_check
                CHECK (state IN ('needs_admin_review', 'pending_identity', 'refused', 'terminated')),
            ADD CONSTRAINT agency_affiliations_terminated_complete
                CHECK ((state = 'terminated') = (terminated_at IS NOT NULL AND terminated_by IS NOT NULL
                                                 AND termination_cause IS NOT NULL))
    """)
    op.execute("""
        ALTER TABLE public.agency_affiliation_events
            DROP CONSTRAINT agency_affiliation_events_action_check,
            ADD CONSTRAINT agency_affiliation_events_action_check
                CHECK (action IN ('created', 'cleared', 'refused', 'terminated'))
    """)
    # Final states: whoever writes (a definer included), a terminated affiliation never changes and a closed agency
    # never reopens. Owned by the migration role, not SECURITY DEFINER: they only read OLD/NEW.
    op.execute("""
        CREATE FUNCTION public.agency_affiliation_final() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.state = 'terminated' AND NEW IS DISTINCT FROM OLD THEN
                RAISE EXCEPTION 'a terminated agency affiliation is final' USING ERRCODE = 'insufficient_privilege';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE FUNCTION public.agency_closed_final() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.status = 'closed' AND NEW.status IS DISTINCT FROM 'closed' THEN
                RAISE EXCEPTION 'a closed agency cannot be reopened' USING ERRCODE = 'insufficient_privilege';
            END IF;
            RETURN NEW;
        END $$
    """)
    # A sign-in (hyperchat_auth inserts the session) waits for a closure in progress and never lands after it. Definer:
    # FOR SHARE needs UPDATE on agencies, which hyperchat_auth does not have.
    op.execute(f"""
        CREATE FUNCTION public.agency_session_agency_open() RETURNS trigger LANGUAGE plpgsql {DEFINER} AS $$
        BEGIN
            PERFORM 1 FROM public.agency_accounts a JOIN public.agencies g ON g.id = a.agency_id
            WHERE a.id = NEW.account_id AND g.status <> 'closed' FOR SHARE OF g;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'agency closed' USING ERRCODE = 'insufficient_privilege';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("CREATE TRIGGER agency_affiliations_final BEFORE UPDATE ON public.agency_affiliations "
               "FOR EACH ROW EXECUTE FUNCTION public.agency_affiliation_final()")
    op.execute("CREATE TRIGGER agencies_closed_final BEFORE UPDATE ON public.agencies "
               "FOR EACH ROW EXECUTE FUNCTION public.agency_closed_final()")
    op.execute("CREATE TRIGGER agency_sessions_agency_open BEFORE INSERT ON public.agency_sessions "
               "FOR EACH ROW EXECUTE FUNCTION public.agency_session_agency_open()")
    op.execute(f"""
        CREATE FUNCTION public.agency_affiliation_terminate(p_affiliation uuid, p_actor uuid, p_cause text,
                                                            p_note text)
        RETURNS text LANGUAGE plpgsql {DEFINER} AS $$
        DECLARE a public.agency_affiliations%ROWTYPE; note text := nullif(btrim(p_note), '');
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
                RETURN 'not_authorized';
            END IF;
            IF p_cause IS NULL OR p_cause NOT IN ({causes}) OR p_cause = 'agency_closed' OR char_length(note) > 500 THEN
                RETURN 'bad_request';
            END IF;
            SELECT * INTO a FROM public.agency_affiliations WHERE id = p_affiliation FOR UPDATE;
            IF NOT FOUND THEN
                RETURN 'not_found';
            ELSIF a.state IN ('refused', 'terminated') THEN
                RETURN 'not_terminable';
            END IF;
            PERFORM public.stepup_authorize('agency.affiliation.terminate', 'agency-affiliation:' || a.id,
                jsonb_build_object('cause', p_cause), 'agency_affiliations.terminate');
            UPDATE public.agency_affiliations SET state = 'terminated', terminated_at = now(), terminated_by = p_actor,
                termination_cause = p_cause, termination_note = note, decided_by = p_actor, decided_at = now()
            WHERE id = a.id;
            INSERT INTO public.agency_affiliation_events (affiliation_id, action, actor_user_id, note)
            VALUES (a.id, 'terminated', p_actor, p_cause || coalesce(': ' || note, ''));
            RETURN 'terminated';
        END $$
    """)
    op.execute(f"""
        CREATE TABLE public.agency_status_events (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            agency_id uuid NOT NULL REFERENCES public.agencies(id) ON DELETE RESTRICT,
            action text NOT NULL CHECK (action IN ('closed')),
            cause text NOT NULL CHECK (cause IN ({close_causes})),
            previous_status text NOT NULL,
            actor_user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
            note text NOT NULL CHECK (char_length(btrim(note)) BETWEEN 1 AND 500),
            affiliations_terminated integer NOT NULL,
            invitations_revoked integer NOT NULL,
            sessions_revoked integer NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute(f"""
        CREATE FUNCTION public.agency_close(p_agency uuid, p_actor uuid, p_cause text, p_note text) RETURNS text
        LANGUAGE plpgsql {DEFINER} AS $$
        DECLARE g public.agencies%ROWTYPE; note text := btrim(p_note); n_aff integer; n_inv integer; n_own integer;
                n_ses integer;
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
                RETURN 'not_authorized';
            END IF;
            IF p_cause IS NULL OR p_cause NOT IN ({close_causes}) THEN
                RETURN 'bad_request';
            ELSIF nullif(note, '') IS NULL OR char_length(note) > 500 THEN
                RETURN 'reason_required';
            END IF;
            -- Lock order as in agency_invitation_redeem / agency_owner_invite_accept (the invitation, then the agency
            -- FOR SHARE): the open invitations first, then the agency row, so a racing redemption either finishes
            -- before (and its affiliation is terminated below) or finds its invitation revoked; never a deadlock.
            PERFORM 1 FROM public.agency_invitations WHERE agency_id = p_agency AND redeemed_at IS NULL
                AND revoked_at IS NULL ORDER BY id FOR UPDATE;
            PERFORM 1 FROM public.agency_owner_invites WHERE agency_id = p_agency AND accepted_at IS NULL
                AND revoked_at IS NULL ORDER BY id FOR UPDATE;
            SELECT * INTO g FROM public.agencies WHERE id = p_agency FOR UPDATE;
            IF NOT FOUND THEN
                RETURN 'not_found';
            ELSIF g.status = 'closed' THEN
                RETURN 'already_closed';
            END IF;
            PERFORM public.stepup_authorize('agency.close', 'agency:' || g.id, jsonb_build_object('cause', p_cause),
                                            'agencies.close');
            UPDATE public.agencies SET status = 'closed' WHERE id = g.id;
            WITH t AS (
                UPDATE public.agency_affiliations SET state = 'terminated', terminated_at = now(), terminated_by = p_actor,
                    termination_cause = 'agency_closed', termination_note = note, decided_by = p_actor, decided_at = now()
                WHERE agency_id = g.id AND state IN ('needs_admin_review', 'pending_identity')
                RETURNING id
            ), e AS (
                INSERT INTO public.agency_affiliation_events (affiliation_id, action, actor_user_id, note)
                SELECT id, 'terminated', p_actor, 'agency_closed (' || p_cause || ')' FROM t RETURNING 1
            )
            SELECT count(*) INTO n_aff FROM e;
            UPDATE public.agency_invitations SET revoked_at = now()
            WHERE agency_id = g.id AND redeemed_at IS NULL AND revoked_at IS NULL;
            GET DIAGNOSTICS n_inv = ROW_COUNT;
            UPDATE public.agency_owner_invites SET revoked_at = now()
            WHERE agency_id = g.id AND accepted_at IS NULL AND revoked_at IS NULL;
            GET DIAGNOSTICS n_own = ROW_COUNT;
            UPDATE public.agency_sessions s SET revoked_at = now()
            FROM public.agency_accounts a
            WHERE a.id = s.account_id AND a.agency_id = g.id AND s.revoked_at IS NULL;
            GET DIAGNOSTICS n_ses = ROW_COUNT;
            INSERT INTO public.agency_status_events (agency_id, action, cause, previous_status, actor_user_id, note,
                                                     affiliations_terminated, invitations_revoked, sessions_revoked)
            VALUES (g.id, 'closed', p_cause, g.status, p_actor, note, n_aff, n_inv + n_own, n_ses);
            RETURN 'closed';
        END $$
    """)
    op.execute(RATE_AT.format(definer=DEFINER, join="JOIN public.agency_affiliations a ON a.id = r.affiliation_id",
                              cond="AND (a.terminated_at IS NULL OR p_at < a.terminated_at)"))
    _action_check(ACTIONS)
    op.execute(f"REVOKE ALL ON public.agency_status_events FROM {EVERYONE}")
    op.execute("GRANT SELECT ON public.agency_status_events TO hyperchat_app, hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {TERMINATE}, {CLOSE} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {TERMINATE}, {CLOSE} TO hyperchat_app")
    fns = ", ".join(f"public.{fn}()" for _, _, fn in FINAL)
    op.execute(f"REVOKE ALL ON FUNCTION {fns} FROM {EVERYONE}")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute("""
        DO $$
        DECLARE n bigint;
        BEGIN
            SELECT (SELECT count(*) FROM public.agency_affiliations WHERE state = 'terminated')
                 + (SELECT count(*) FROM public.agency_status_events) INTO n;
            IF n > 0 THEN
                RAISE EXCEPTION 'downgrade of 0070 stopped: % terminated affiliation(s) or closure(s) '
                                '(nothing was changed); the operational rollback is a restore', n;
            END IF;
        END $$
    """)
    _action_check(OLD_ACTIONS, valid=False)
    op.execute(RATE_AT.format(definer=DEFINER, join="", cond=""))
    op.execute(f"DROP FUNCTION {TERMINATE}")
    op.execute(f"DROP FUNCTION {CLOSE}")
    for trigger, table, fn in FINAL:
        op.execute(f"DROP TRIGGER {trigger} ON public.{table}")
        op.execute(f"DROP FUNCTION public.{fn}()")
    op.execute("DROP TABLE public.agency_status_events")
    op.execute("""
        ALTER TABLE public.agency_affiliation_events
            DROP CONSTRAINT agency_affiliation_events_action_check,
            ADD CONSTRAINT agency_affiliation_events_action_check CHECK (action IN ('created', 'cleared', 'refused'))
    """)
    op.execute("""
        ALTER TABLE public.agency_affiliations
            DROP CONSTRAINT agency_affiliations_terminated_complete,
            DROP CONSTRAINT agency_affiliations_state_check,
            ADD CONSTRAINT agency_affiliations_state_check
                CHECK (state IN ('needs_admin_review', 'pending_identity', 'refused')),
            DROP COLUMN termination_note,
            DROP COLUMN termination_cause,
            DROP COLUMN terminated_by,
            DROP COLUMN terminated_at
    """)
