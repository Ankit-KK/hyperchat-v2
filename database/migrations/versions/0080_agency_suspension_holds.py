"""Partner Program: agency suspension and reinstatement, OD-P4 hold releases, OD-P5 restricted portal and for-cause
holds (reserved 0080; owner approval 2026-12-05 OD-P4, OD-P5 and its follow-up answers: "Restricted portal" for a
closure not for cause, "Owner-only DB records" for for-cause decisions; coordinator go 2026-12-08).

Revision ID: 0080  (0080, final number at PR time)
Revises: 0079  (agency password reset, #299)

Nothing here pays, writes an eligibility row or cancels earned commission. Accrual is unchanged: 0073 keeps recording a
suspended agency's commission once, on hold ('agency_suspended'), and accrues nothing from a termination on.

One access rule, used everywhere an agency identity is let in:
* agency_portal_access(agency) -> 'full' (active or suspended) | 'restricted' (closed, and its newest closure's cause is
  agency_request or admin_decision: OD-P5, the pre-termination balance and invoice submission only) | 'none' (closed
  for cause, or closed with no closure record). Sign-in (the API), the session-insert trigger (0070, re-rendered), session
  resolve (the API) and the password reset (0079, issue and redeem re-rendered) all ask it, each after taking its lock,
  in a later statement (a fresh snapshot sees a closure that committed while it waited).

Suspension (OD-P4):
* agency_suspend(agency, actor, cause, note) and agency_reinstate(agency, actor, note) (SECURITY DEFINER, EXECUTE
  hyperchat_app): an active admin, step-up agency.suspend {cause} / agency.reinstate on agency:{id}, a reason; the
  agency row FOR UPDATE; audited in agency_status_events (actions 'suspended', 'reinstated'). A suspended agency keeps
  its portal and its sessions, cannot submit invoices (0074) and its invoices are not approved (0074). Reinstatement is
  refused while a for-cause hold is open.

For-cause holds (OD-P5):
* agency_for_cause_holds: opened by a suspension or a closure with cause 'for_cause' (one open hold per agency; the
  status event that opened it). While open: no invoice submission and no approval, and no reinstatement.
* agency_for_cause_decisions: the owner's audited decision on a hold, 'released' or 'withheld', with a note; written
  only by the database owner (no runtime role), append-only; recorded_by is the session user, created_at the insert time.
  A decision closes the hold. 'withheld' keeps every accrual of the agency posted up to the decision out of every
  balance for good (never deleted, never cancelled: the records stay).

Hold releases (OD-P4, OD-P5):
* agency_commission_hold_releases: owner-only, append-only, per agency, validated on insert (the agency row FOR SHARE):
  'reinstatement' (a reinstated event of the agency, the agency active now) lifts 'agency_suspended' holds;
  'closure_not_for_cause' (the agency's access is 'restricted') lifts 'agency_suspended' and 'agency_closed' holds;
  'for_cause_decision' (a 'released' decision on a hold of the agency) lifts both. None is accepted while a for-cause
  hold is open. A release covers the agency's held accruals posted up to its own time. 'affiliation_not_active' is never
  lifted by any release: a pre-activation accrual stays held whatever is recorded here.
* agency_commission_countable(donation) -> boolean: the accrual is 'accrued' or its hold is lifted, and no 'withheld'
  decision covers it. agency_invoice_balance (0074, re-rendered) counts exactly these (still only with an eligibility
  row, which F3 writes after its own activation and funds checks).
* agency_funds_hold(agency) -> NULL | 'suspended' | 'for_cause_hold', for the eligibility writer and the payout path.

Re-rendered: agency_close (0070: a for_cause closure opens a hold), agency_session_agency_open (0070), agency_invoice_balance,
agency_invoice_submit (a restricted agency may submit; an open hold refuses), agency_invoice_decide (an open hold refuses
approval) (0074), agency_password_reset_issue / _redeem (0079). The downgrade restores each exactly.

Downgrade refuses (changing nothing) while any suspension or reinstatement event, hold, decision or release exists.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0080"
down_revision = "0079"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_0080", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _previous_actions() -> tuple:
    """The step-up action list of the newest earlier migration that defines one, whatever the chain."""
    here = pathlib.Path(__file__)
    for path in sorted(here.parent.glob("[0-9]*_*.py"), reverse=True):
        if path.name[:4] >= revision[:4] or "ACTIONS = " not in path.read_text(encoding="utf-8"):
            continue
        return _load(path.name).ACTIONS
    raise RuntimeError("no earlier step-up action list")


_INVOICING = _load("0074_agency_invoicing.py")
_RESET = _load("0079_agency_password_reset.py")
RUNTIME = _RESET.RUNTIME
EVERYONE = ", ".join((*RUNTIME, "PUBLIC"))
OLD_ACTIONS = _previous_actions()
SUSPEND_ACTION, REINSTATE_ACTION = "agency.suspend", "agency.reinstate"
ACTIONS = OLD_ACTIONS + (SUSPEND_ACTION, REINSTATE_ACTION)  # app.stepup.canonical.ACTIONS
CLOSE_CAUSES = ("agency_request", "admin_decision", "for_cause")
_Q = lambda xs: ", ".join(f"'{x}'" for x in xs)  # noqa: E731

ACCESS = "public.agency_portal_access(uuid)"
FUNDS_HOLD = "public.agency_funds_hold(uuid)"
COUNTABLE = "public.agency_commission_countable(uuid)"
SUSPEND = "public.agency_suspend(uuid, uuid, text, text)"
REINSTATE = "public.agency_reinstate(uuid, uuid, text)"
RELEASE_GUARD = "public.agency_commission_hold_releases_guard()"
DECISION_GUARD = "public.agency_for_cause_decisions_guard()"
HOLDS, DECISIONS, RELEASES = "agency_for_cause_holds", "agency_for_cause_decisions", "agency_commission_hold_releases"
TABLES = (HOLDS, DECISIONS, RELEASES)
APP_FUNCTIONS = (SUSPEND, REINSTATE)
AUTH_FUNCTIONS = (ACCESS,)
OWNER_ONLY_FUNCTIONS = (FUNDS_HOLD, COUNTABLE, RELEASE_GUARD, DECISION_GUARD)

# ── the open-hold predicate (one place) ─────────────────────────────────────────────────────────────────────────────
_OPEN_HOLD = (f"EXISTS (SELECT 1 FROM public.{HOLDS} h WHERE h.agency_id = {{agency}} AND NOT EXISTS "
              f"(SELECT 1 FROM public.{DECISIONS} d WHERE d.hold_id = h.id))")


def _replace(text: str, pairs) -> str:
    for old, new in pairs:
        assert text.count(old) == 1, old[:80]
        text = text.replace(old, new)
    return text


def _or_replace(sql: str) -> str:
    return _replace(sql, [("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")])


# ── 0070's two functions, verbatim (inline in its upgrade): restored by the downgrade ──────────────────────────────
OLD_SESSION_OPEN = f"""
        CREATE FUNCTION public.agency_session_agency_open() RETURNS trigger LANGUAGE plpgsql {DEFINER} AS $$
        BEGIN
            PERFORM 1 FROM public.agency_accounts a JOIN public.agencies g ON g.id = a.agency_id
            WHERE a.id = NEW.account_id AND g.status <> 'closed' FOR SHARE OF g;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'agency closed' USING ERRCODE = 'insufficient_privilege';
            END IF;
            RETURN NEW;
        END $$
    """
NEW_SESSION_OPEN = _replace(OLD_SESSION_OPEN, [
    ("""            WHERE a.id = NEW.account_id AND g.status <> 'closed' FOR SHARE OF g;
            IF NOT FOUND THEN""",
     """            WHERE a.id = NEW.account_id FOR SHARE OF g;
            -- 0080: the shared access rule, in its own statement (a closure that committed while this waited is seen)
            IF NOT FOUND OR public.agency_portal_access((SELECT agency_id FROM public.agency_accounts
                                                         WHERE id = NEW.account_id)) NOT IN ('full', 'restricted') THEN"""),
])

OLD_CLOSE = f"""
        CREATE FUNCTION public.agency_close(p_agency uuid, p_actor uuid, p_cause text, p_note text) RETURNS text
        LANGUAGE plpgsql {DEFINER} AS $$
        DECLARE g public.agencies%ROWTYPE; note text := btrim(p_note); n_aff integer; n_inv integer; n_own integer;
                n_ses integer;
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
                RETURN 'not_authorized';
            END IF;
            IF p_cause IS NULL OR p_cause NOT IN ({_Q(CLOSE_CAUSES)}) THEN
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
                WHERE agency_id = g.id AND state NOT IN ('refused', 'terminated')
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
    """
NEW_CLOSE = _replace(OLD_CLOSE, [
    ("n_ses integer;\n        BEGIN", "n_ses integer; ev uuid;\n        BEGIN"),
    ("""            VALUES (g.id, 'closed', p_cause, g.status, p_actor, note, n_aff, n_inv + n_own, n_ses);
            RETURN 'closed';""",
     f"""            VALUES (g.id, 'closed', p_cause, g.status, p_actor, note, n_aff, n_inv + n_own, n_ses)
            RETURNING id INTO ev;
            -- 0080 (OD-P5): a closure for cause holds the unpaid amounts pending the owner's audited decision
            IF p_cause = 'for_cause' AND NOT {_OPEN_HOLD.format(agency='g.id')} THEN
                INSERT INTO public.{HOLDS} (agency_id, status_event_id) VALUES (g.id, ev);
            END IF;
            RETURN 'closed';"""),
])

# ── 0074's invoicing functions: derived from its own SQL; the downgrade re-runs that SQL ───────────────────────────
NEW_BALANCE = _replace(_INVOICING.BALANCE_SQL, [
    ("WHERE a.agency_id = p_agency AND a.state = 'accrued'",
     "WHERE a.agency_id = p_agency AND public.agency_commission_countable(a.donation_id)  -- 0080: releases, withheld"),
])
NEW_SUBMIT = _replace(_INVOICING.SUBMIT_SQL, [
    ("""        IF g.status <> 'active' THEN  -- suspension and closure block new invoices (PDP §3.3, D6)
            RETURN QUERY SELECT 'agency_inactive'::text, NULL::uuid, NULL::bigint; RETURN;
        END IF;""",
     """        -- suspension blocks new invoices (PDP §3.3); a closure too, except the OD-P5 restricted portal (0080)
        IF g.status <> 'active' AND public.agency_portal_access(g.id) IS DISTINCT FROM 'restricted' THEN
            RETURN QUERY SELECT 'agency_inactive'::text, NULL::uuid, NULL::bigint; RETURN;
        ELSIF public.agency_funds_hold(g.id) = 'for_cause_hold' THEN  -- OD-P5: held pending the owner's decision
            RETURN QUERY SELECT 'for_cause_hold'::text, NULL::uuid, NULL::bigint; RETURN;
        END IF;"""),
])
NEW_DECIDE = _replace(_INVOICING.DECIDE_SQL, [
    ("""            ELSIF g.status = 'suspended' THEN  -- payments held pending review (PDP §3.3)
                RETURN QUERY SELECT 'agency_suspended'::text, i.state; RETURN;
            END IF;""",
     """            ELSIF g.status = 'suspended' THEN  -- payments held pending review (PDP §3.3)
                RETURN QUERY SELECT 'agency_suspended'::text, i.state; RETURN;
            ELSIF public.agency_funds_hold(i.agency_id) = 'for_cause_hold' THEN  -- OD-P5 (0080)
                RETURN QUERY SELECT 'for_cause_hold'::text, i.state; RETURN;
            END IF;"""),
])

# ── 0079's reset: the shared rule instead of "not closed" ────────────────────────────────────────────────────────
NEW_RESET_ISSUE = _replace(_RESET.ISSUE_SQL, [
    ("""            IF NOT FOUND OR NOT EXISTS (SELECT 1 FROM public.agency_accounts a JOIN public.agencies g
                                        ON g.id = a.agency_id WHERE a.id = acct AND g.status <> 'closed') THEN""",
     """            IF NOT FOUND OR public.agency_portal_access((SELECT agency_id FROM public.agency_accounts
                                                         WHERE id = acct)) NOT IN ('full', 'restricted') THEN"""),
])
NEW_RESET_REDEEM = _replace(_RESET.REDEEM_SQL, [
    ("""            WHERE a.id = acct AND g.status <> 'closed' FOR SHARE OF g;
            IF NOT FOUND THEN""",
     """            WHERE a.id = acct FOR SHARE OF g;
            -- 0080: the shared access rule, after the lock (a for-cause closure committed meanwhile is seen)
            IF NOT FOUND OR public.agency_portal_access((SELECT agency_id FROM public.agency_accounts
                                                         WHERE id = acct)) NOT IN ('full', 'restricted') THEN"""),
])

ACCESS_SQL = f"""
    CREATE FUNCTION public.agency_portal_access(p_agency uuid) RETURNS text LANGUAGE sql STABLE {DEFINER} AS $$
        SELECT CASE WHEN g.status IN ('active', 'suspended') THEN 'full'
                    WHEN (SELECT e.cause FROM public.agency_status_events e
                          WHERE e.agency_id = g.id AND e.action = 'closed'
                          ORDER BY e.created_at DESC, e.id DESC LIMIT 1) IN ('agency_request', 'admin_decision')
                         THEN 'restricted'
                    ELSE 'none' END  -- closed for cause, or closed with no closure record: fail closed
        FROM public.agencies g WHERE g.id = p_agency
    $$
"""

FUNDS_HOLD_SQL = f"""
    CREATE FUNCTION public.agency_funds_hold(p_agency uuid) RETURNS text LANGUAGE sql STABLE {DEFINER} AS $$
        SELECT CASE WHEN {_OPEN_HOLD.format(agency='g.id')} THEN 'for_cause_hold'
                    WHEN g.status = 'suspended' THEN 'suspended' END
        FROM public.agencies g WHERE g.id = p_agency
    $$
"""

COUNTABLE_SQL = f"""
    CREATE FUNCTION public.agency_commission_countable(p_donation uuid) RETURNS boolean LANGUAGE sql STABLE {DEFINER}
    AS $$
        SELECT COALESCE((
            SELECT (a.state = 'accrued'
                    OR EXISTS (SELECT 1 FROM public.{RELEASES} r
                               WHERE r.agency_id = a.agency_id AND r.created_at >= a.posted_at
                                 AND (a.hold_reason = 'agency_suspended'
                                      OR (a.hold_reason = 'agency_closed' AND r.basis <> 'reinstatement'))))
                   AND NOT EXISTS (SELECT 1 FROM public.{DECISIONS} d JOIN public.{HOLDS} h ON h.id = d.hold_id
                                   WHERE h.agency_id = a.agency_id AND d.decision = 'withheld'
                                     AND d.created_at >= a.posted_at)
            FROM public.agency_commission_accruals a WHERE a.donation_id = p_donation), false)
    $$
"""

SUSPEND_SQL = f"""
    CREATE FUNCTION public.agency_suspend(p_agency uuid, p_actor uuid, p_cause text, p_note text) RETURNS text
    LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE g public.agencies%ROWTYPE; note text := btrim(p_note); ev uuid;
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
            RETURN 'not_authorized';
        END IF;
        IF p_cause IS NULL OR p_cause NOT IN ({_Q(CLOSE_CAUSES)}) THEN
            RETURN 'bad_request';
        ELSIF nullif(note, '') IS NULL OR char_length(note) > 500 THEN
            RETURN 'reason_required';
        END IF;
        SELECT * INTO g FROM public.agencies WHERE id = p_agency FOR UPDATE;
        IF NOT FOUND THEN
            RETURN 'not_found';
        ELSIF g.status <> 'active' THEN
            RETURN 'not_active';
        END IF;
        PERFORM public.stepup_authorize('{SUSPEND_ACTION}', 'agency:' || g.id, jsonb_build_object('cause', p_cause),
                                        'agencies.suspend');
        UPDATE public.agencies SET status = 'suspended' WHERE id = g.id;
        INSERT INTO public.agency_status_events (agency_id, action, cause, previous_status, actor_user_id, note,
                                                 affiliations_terminated, invitations_revoked, sessions_revoked)
        VALUES (g.id, 'suspended', p_cause, g.status, p_actor, note, 0, 0, 0) RETURNING id INTO ev;
        IF p_cause = 'for_cause' AND NOT {_OPEN_HOLD.format(agency='g.id')} THEN
            INSERT INTO public.{HOLDS} (agency_id, status_event_id) VALUES (g.id, ev);
        END IF;
        RETURN 'suspended';
    END $$
"""

REINSTATE_SQL = f"""
    CREATE FUNCTION public.agency_reinstate(p_agency uuid, p_actor uuid, p_note text) RETURNS text
    LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE g public.agencies%ROWTYPE; note text := btrim(p_note);
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
            RETURN 'not_authorized';
        END IF;
        IF nullif(note, '') IS NULL OR char_length(note) > 500 THEN
            RETURN 'reason_required';
        END IF;
        SELECT * INTO g FROM public.agencies WHERE id = p_agency FOR UPDATE;
        IF NOT FOUND THEN
            RETURN 'not_found';
        ELSIF g.status <> 'suspended' THEN
            RETURN 'not_suspended';
        END IF;
        IF public.agency_funds_hold(g.id) = 'for_cause_hold' THEN  -- OD-P5: only the owner's decision lifts it
            RETURN 'for_cause_hold';
        END IF;
        PERFORM public.stepup_authorize('{REINSTATE_ACTION}', 'agency:' || g.id, '{{}}'::jsonb, 'agencies.reinstate');
        UPDATE public.agencies SET status = 'active' WHERE id = g.id;
        INSERT INTO public.agency_status_events (agency_id, action, cause, previous_status, actor_user_id, note,
                                                 affiliations_terminated, invitations_revoked, sessions_revoked)
        VALUES (g.id, 'reinstated', 'admin_decision', g.status, p_actor, note, 0, 0, 0);
        RETURN 'reinstated';
    END $$
"""

TABLES_SQL = f"""
    CREATE TABLE public.{HOLDS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        agency_id uuid NOT NULL REFERENCES public.agencies(id) ON DELETE RESTRICT,
        status_event_id uuid NOT NULL UNIQUE REFERENCES public.agency_status_events(id) ON DELETE RESTRICT,
        created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE TABLE public.{DECISIONS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        hold_id uuid NOT NULL UNIQUE REFERENCES public.{HOLDS}(id) ON DELETE RESTRICT,
        decision text NOT NULL CHECK (decision IN ('released', 'withheld')),
        note text NOT NULL CHECK (char_length(btrim(note)) BETWEEN 1 AND 1000),
        recorded_by text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE TABLE public.{RELEASES} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        agency_id uuid NOT NULL REFERENCES public.agencies(id) ON DELETE RESTRICT,
        basis text NOT NULL CHECK (basis IN ('reinstatement', 'closure_not_for_cause', 'for_cause_decision')),
        status_event_id uuid REFERENCES public.agency_status_events(id) ON DELETE RESTRICT,
        decision_id uuid REFERENCES public.{DECISIONS}(id) ON DELETE RESTRICT,
        note text NOT NULL CHECK (char_length(btrim(note)) BETWEEN 1 AND 1000),
        recorded_by text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        CHECK ((basis = 'for_cause_decision') = (decision_id IS NOT NULL)),
        CHECK ((basis = 'for_cause_decision') = (status_event_id IS NULL))
    );
    CREATE INDEX {HOLDS}_agency_idx ON public.{HOLDS} (agency_id);
    CREATE INDEX {RELEASES}_agency_idx ON public.{RELEASES} (agency_id, created_at)
"""

# Owner-only records: whoever inserts, the audit fields are the database's own (no backdating, no other name).
DECISION_GUARD_SQL = f"""
    CREATE FUNCTION {DECISION_GUARD} RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp
    AS $$
    BEGIN
        NEW.recorded_by := session_user;
        NEW.created_at := now();
        NEW.note := btrim(NEW.note);
        RETURN NEW;
    END $$
"""

RELEASE_GUARD_SQL = f"""
    CREATE FUNCTION {RELEASE_GUARD} RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp
    AS $$
    DECLARE ok boolean;
    BEGIN
        NEW.recorded_by := session_user;
        NEW.created_at := now();
        NEW.note := btrim(NEW.note);
        PERFORM 1 FROM public.agencies WHERE id = NEW.agency_id FOR SHARE;  -- a suspension or closure is waited for
        IF NOT FOUND THEN
            RAISE EXCEPTION 'hold release refused: no such agency' USING ERRCODE = 'check_violation';
        END IF;
        IF public.agency_funds_hold(NEW.agency_id) = 'for_cause_hold' THEN
            RAISE EXCEPTION 'hold release refused: a for-cause hold is open (only the owner''s decision closes it)'
                USING ERRCODE = 'check_violation';
        END IF;
        ok := CASE NEW.basis
            WHEN 'reinstatement' THEN
                EXISTS (SELECT 1 FROM public.agency_status_events e WHERE e.id = NEW.status_event_id
                        AND e.agency_id = NEW.agency_id AND e.action = 'reinstated')
                AND (SELECT status FROM public.agencies WHERE id = NEW.agency_id) = 'active'
            WHEN 'closure_not_for_cause' THEN
                EXISTS (SELECT 1 FROM public.agency_status_events e WHERE e.id = NEW.status_event_id
                        AND e.agency_id = NEW.agency_id AND e.action = 'closed' AND e.cause <> 'for_cause')
                AND public.agency_portal_access(NEW.agency_id) = 'restricted'
            WHEN 'for_cause_decision' THEN
                EXISTS (SELECT 1 FROM public.{DECISIONS} d JOIN public.{HOLDS} h ON h.id = d.hold_id
                        WHERE d.id = NEW.decision_id AND h.agency_id = NEW.agency_id AND d.decision = 'released')
            ELSE false END;
        IF NOT ok THEN
            RAISE EXCEPTION 'hold release refused: its basis (%) does not hold for this agency', NEW.basis
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END $$
"""

# After the grants: SELECT on the three tables for app and readonly; EXECUTE on suspend / reinstate for app only and on
# the access rule for auth only; the other functions for no runtime role; nothing else for any runtime role or PUBLIC.
SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; p text; t text; f text; bad text[] := '{{}}';
    BEGIN
        FOREACH g IN ARRAY ARRAY[{_Q(RUNTIME)}, 'public'] LOOP
            FOREACH t IN ARRAY ARRAY[{_Q(TABLES)}] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                    IF has_table_privilege(g, 'public.' || t, p)
                       <> (p = 'SELECT' AND g IN ('hyperchat_app', 'hyperchat_readonly')) THEN
                        bad := bad || format('%s %s on %s', g, p, t);
                    END IF;
                END LOOP;
            END LOOP;
            FOREACH f IN ARRAY ARRAY[{_Q(APP_FUNCTIONS + AUTH_FUNCTIONS + OWNER_ONLY_FUNCTIONS)}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE')
                   <> ((g = 'hyperchat_app' AND f IN ({_Q(APP_FUNCTIONS)}))
                       OR (g = 'hyperchat_auth' AND f IN ({_Q(AUTH_FUNCTIONS)}))) THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0080 stopped: unexpected privileges: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def _action_check(actions, valid: bool = True) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    op.execute(f"ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({_Q(actions)})){'' if valid else ' NOT VALID'}")


def _status_actions(actions) -> None:
    op.execute(f"ALTER TABLE public.agency_status_events DROP CONSTRAINT agency_status_events_action_check, "
               f"ADD CONSTRAINT agency_status_events_action_check CHECK (action IN ({_Q(actions)}))")


def upgrade() -> None:
    _status_actions(("closed", "suspended", "reinstated"))
    op.execute(TABLES_SQL)
    for t in TABLES:  # append-only for every role, the owner too (0067's guard, as 0074's markers)
        op.execute(f"CREATE TRIGGER {t}_append_only BEFORE UPDATE OR DELETE ON public.{t} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {t}_append_only_truncate BEFORE TRUNCATE ON public.{t} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(ACCESS_SQL)
    op.execute(FUNDS_HOLD_SQL)
    op.execute(COUNTABLE_SQL)
    op.execute(DECISION_GUARD_SQL)
    op.execute(RELEASE_GUARD_SQL)
    op.execute(f"CREATE TRIGGER {DECISIONS}_audit BEFORE INSERT ON public.{DECISIONS} "
               f"FOR EACH ROW EXECUTE FUNCTION {DECISION_GUARD}")
    op.execute(f"CREATE TRIGGER {RELEASES}_guard BEFORE INSERT ON public.{RELEASES} "
               f"FOR EACH ROW EXECUTE FUNCTION {RELEASE_GUARD}")
    op.execute(SUSPEND_SQL)
    op.execute(REINSTATE_SQL)
    for sql in (NEW_SESSION_OPEN, NEW_CLOSE, NEW_BALANCE, NEW_SUBMIT, NEW_DECIDE, NEW_RESET_ISSUE, NEW_RESET_REDEEM):
        op.execute(_or_replace(sql))
    _action_check(ACTIONS)

    op.execute(f"REVOKE ALL ON {', '.join('public.' + t for t in TABLES)} FROM {EVERYONE}")
    op.execute(f"GRANT SELECT ON {', '.join('public.' + t for t in TABLES)} TO hyperchat_app, hyperchat_readonly")
    fns = ", ".join(APP_FUNCTIONS + AUTH_FUNCTIONS + OWNER_ONLY_FUNCTIONS)
    op.execute(f"REVOKE ALL ON FUNCTION {fns} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(APP_FUNCTIONS)} TO hyperchat_app")
    op.execute(f"GRANT EXECUTE ON FUNCTION {ACCESS} TO hyperchat_auth")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        DECLARE n bigint;
        BEGIN
            SELECT (SELECT count(*) FROM public.agency_status_events WHERE action <> 'closed')
                 + (SELECT count(*) FROM public.{HOLDS}) + (SELECT count(*) FROM public.{DECISIONS})
                 + (SELECT count(*) FROM public.{RELEASES}) INTO n;
            IF n > 0 THEN
                RAISE EXCEPTION 'downgrade of 0080 stopped: % suspension, reinstatement, hold, decision or release '
                                'record(s) (nothing was changed); the operational rollback is a restore', n;
            END IF;
        END $$
    """)
    _action_check(OLD_ACTIONS, valid=False)
    for sql in (OLD_SESSION_OPEN, OLD_CLOSE, _INVOICING.BALANCE_SQL, _INVOICING.SUBMIT_SQL, _INVOICING.DECIDE_SQL,
                _RESET.ISSUE_SQL, _RESET.REDEEM_SQL):
        op.execute(_or_replace(sql))
    op.execute(f"DROP FUNCTION {SUSPEND}, {REINSTATE}")
    for t in reversed(TABLES):
        op.execute(f"DROP TABLE public.{t}")
    op.execute(f"DROP FUNCTION {RELEASE_GUARD}, {DECISION_GUARD}, {COUNTABLE}, {FUNDS_HOLD}, {ACCESS}")
    _status_actions(("closed",))
