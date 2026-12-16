"""Partner Program: agency suspension and reinstatement (OD-P4), the OD-P5 restricted portal, for-cause holds and the
owner's decisions and hold lifts (reserved 0080; owner approval 2026-12-05 OD-P4, OD-P5 and its follow-up answers
"Restricted portal" and "Owner-only DB records"; coordinator go and answers 2026-12-08).

Revision ID: 0080  (0080, final number at PR time)
Revises: 0079  (agency password reset, #299)

Nothing here pays, writes an eligibility row or cancels earned commission. Accrual is unchanged (the pinned poster and
agency_commission_rate_at are untouched): a suspended agency's commission is still recorded once, on hold
('agency_suspended'), and nothing accrues from a termination on.

Access, one rule for every way in:
* agency_portal_access(agency) -> 'full' (active or suspended) | 'restricted' (closed, its newest closure's cause is
  agency_request or admin_decision, and no agency-wide hold blocks it: OD-P5, the pre-termination balance and invoice
  submission only) | 'none' (closed for cause whatever is decided; closed with an agency-wide hold that is open, or
  whose newest decision is 'withheld' with no reinstatement of the agency after it; or closed with no readable closure
  record). Decisions and reinstatements are dated with clock_timestamp() after their locks. Sign-in, the session-insert trigger (0070, redrawn), session resolve and the password reset (0079,
  redrawn) all ask it after taking their lock, in a later statement (a fresh snapshot sees what committed meanwhile).

Suspension (OD-P4): agency_suspend / agency_reinstate (SECURITY DEFINER, EXECUTE hyperchat_app; an active admin, step-up
agency.suspend {cause} / agency.reinstate on agency:{id}, a reason; the agency row FOR UPDATE; audited in
agency_status_events as 'suspended' / 'reinstated'). A suspended agency keeps its portal and sessions; it cannot create
invitations (0064), upload or submit invoices (0074) and its invoices are not approved (0074). Reinstatement is refused
while an agency-wide for-cause hold is open.

For-cause holds (OD-P5): agency_for_cause_holds, on a whole agency or on one affiliation, opened by an admin's
for_cause suspension or closure (agency-wide) or for_cause termination of one partnership (that affiliation; 0070's
agency_affiliation_terminate, redrawn), by the owner at any time (an owner-only row, a note required; also on a closed
agency: an agency-wide hold then ends its restricted access until the owner releases it, and revokes its live portal
sessions), and by this
migration's backfill for every existing for_cause closure and termination. Holds are append-only; one is open until a
decision is recorded on it.
* agency_for_cause_decisions (owner-only, append-only): 'released' or 'withheld' with a note; the newest decision of a
  hold governs. 'withheld' keeps every accrual the hold covers, posted up to that decision, blocked (including rows
  recorded 'accrued' before the hold): never cancelled, and a later 'released' decision supersedes it. After any
  decision the agency may be reinstated and new commission is normal. A for-cause closure stays locked out whatever is
  decided.
* While an agency-wide hold is open: no invoice submission or approval and no reinstatement.

Hold lifts (OD-P4, OD-P5): only the owner, only through agency_commission_hold_lift(agency, basis, event, decision,
donations[], expected count, expected net, note), bound to explicit accruals with their count and net (minor units, one
currency) checked against the owner's expected figures; a difference refuses. Bases: 'reinstatement' (a reinstated
event, the agency active) lifts 'agency_suspended' holds; 'closure_not_for_cause' (access 'restricted') lifts
'agency_suspended' and 'agency_closed'; 'for_cause_decision' (a hold whose newest decision is 'released') lifts both.
'active_at_checkout' (no event, no decision; no open agency-wide hold and the agency active or 'restricted') lifts
only 'affiliation_not_active', the one basis that does: a donation checked out while the partnership was active but
posted after its termination (OD-P5 keeps pre-termination commission payable). Every item must also prove the
affiliation was active at the donation's checkout: agency_affiliation_was_active(), a seam that answers false until G7
(the identity check) adds an active state and its history, so EVERY lift is refused today. Accruals posted later need
another lift; agency_commission_held(agency) lists what is still blocked and why.

For the funds work (contract): agency_commission_block_reason(donation) -> NULL (nothing here blocks it) or the reason:
'unknown_accrual' | 'for_cause_hold' | 'withheld' | the hold_reason of an on_hold row not lifted
('agency_suspended' | 'agency_closed' | 'affiliation_not_active'); agency_funds_hold(agency) -> NULL | 'suspended' |
'for_cause_hold' (agency-wide state); agency_portal_access(agency). None replaces eligibility or the G7/G8 checks.
agency_invoice_balance (0074, redrawn) counts an accrual only when its block reason is NULL; a commission reversal is a
ledger row of the same donation and follows its accrual, whatever was held when it posted.

Redrawn, each restored exactly by the downgrade: agency_close, agency_affiliation_terminate, agency_session_agency_open
(0070), agency_invoice_balance, agency_invoice_submit (a restricted agency may submit; an open agency-wide hold refuses),
agency_invoice_decide (approval refused while an agency-wide hold is open or the balance no longer covers the
reservation: 'balance_insufficient'; the payee-verification line unchanged), agency_invoice_threshold_set (allowed for a
'restricted' agency) (0074), agency_password_reset_issue / _redeem (0079).

Downgrade refuses (changing nothing) while any suspension or reinstatement event, hold, decision or lift exists.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0080"
down_revision = "0079"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"
OWNER_FN = "SET search_path = pg_catalog, public, pg_temp"  # owner-only helpers and triggers (no runtime EXECUTE)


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
# Every writer that changes payability takes the agencies row, then 0074's per-agency advisory lock (the one
# agency_invoice_decide and _submit hold), in that order, before it writes (coordinator 2026-12-08).
_ADVISORY = f"PERFORM pg_advisory_xact_lock({_INVOICING.LOCK_SPACE}, hashtext(({{agency}})::text));"
_RESET = _load("0079_agency_password_reset.py")
RUNTIME = _RESET.RUNTIME
EVERYONE = ", ".join((*RUNTIME, "PUBLIC"))
OLD_ACTIONS = _previous_actions()
SUSPEND_ACTION, REINSTATE_ACTION = "agency.suspend", "agency.reinstate"
ACTIONS = OLD_ACTIONS + (SUSPEND_ACTION, REINSTATE_ACTION)  # app.stepup.canonical.ACTIONS
CLOSE_CAUSES = ("agency_request", "admin_decision", "for_cause")
TERMINATION_CAUSES = ("creator_request", "agency_request", "admin_decision", "for_cause", "agency_closed")  # 0070
_Q = lambda xs: ", ".join(f"'{x}'" for x in xs)  # noqa: E731

ACCESS = "public.agency_portal_access(uuid)"
FUNDS_HOLD = "public.agency_funds_hold(uuid)"
BLOCK_REASON = "public.agency_commission_block_reason(uuid)"
NET = "public.agency_commission_net_minor(uuid)"
HELD = "public.agency_commission_held(uuid)"
WAS_ACTIVE = "public.agency_affiliation_was_active(uuid, timestamptz)"
LIFT = "public.agency_commission_hold_lift(uuid, text, uuid, uuid, uuid[], integer, bigint, text)"
SUSPEND = "public.agency_suspend(uuid, uuid, text, text)"
REINSTATE = "public.agency_reinstate(uuid, uuid, text)"
HOLD_GUARD = "public.agency_for_cause_holds_guard()"
DECISION_GUARD = "public.agency_for_cause_decisions_guard()"
AUDIT_GUARD = "public.agency_owner_record_audit()"
ITEM_GUARD = "public.agency_commission_hold_lift_items_guard()"
HOLDS, DECISIONS = "agency_for_cause_holds", "agency_for_cause_decisions"
LIFTS, ITEMS = "agency_commission_hold_lifts", "agency_commission_hold_lift_items"
TABLES = (HOLDS, DECISIONS, LIFTS, ITEMS)
APP_FUNCTIONS = (SUSPEND, REINSTATE)
AUTH_FUNCTIONS = (ACCESS,)
OWNER_ONLY_FUNCTIONS = (FUNDS_HOLD, BLOCK_REASON, NET, HELD, WAS_ACTIVE, LIFT, HOLD_GUARD, DECISION_GUARD, AUDIT_GUARD,
                        ITEM_GUARD)

# An open hold: no decision recorded on it yet. {h} is the hold alias.
_UNDECIDED = f"NOT EXISTS (SELECT 1 FROM public.{DECISIONS} d WHERE d.hold_id = {{h}}.id)"
_OPEN_AGENCY_HOLD = (f"EXISTS (SELECT 1 FROM public.{HOLDS} h WHERE h.agency_id = {{agency}} AND h.affiliation_id IS NULL "
                     f"AND {_UNDECIDED.format(h='h')})")


def _replace(text: str, pairs) -> str:
    for old, new in pairs:
        assert text.count(old) == 1, old[:80]
        text = text.replace(old, new)
    return text


def _or_replace(sql: str) -> str:
    return _replace(sql, [("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")])


# ── 0070's three functions, verbatim (inline in its upgrade): restored by the downgrade ────────────────────────────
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
            -- 0080: the shared access rule, in its own statement (a closure or hold that committed meanwhile is seen)
            IF NOT FOUND OR public.agency_portal_access((SELECT agency_id FROM public.agency_accounts
                                                         WHERE id = NEW.account_id)) NOT IN ('full', 'restricted') THEN"""),
])

OLD_TERMINATE = f"""
        CREATE FUNCTION public.agency_affiliation_terminate(p_affiliation uuid, p_actor uuid, p_cause text,
                                                            p_note text)
        RETURNS text LANGUAGE plpgsql {DEFINER} AS $$
        DECLARE a public.agency_affiliations%ROWTYPE; note text := nullif(btrim(p_note), '');
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
                RETURN 'not_authorized';
            END IF;
            IF p_cause IS NULL OR p_cause NOT IN ({_Q(TERMINATION_CAUSES)}) OR p_cause = 'agency_closed' OR char_length(note) > 500 THEN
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
    """
NEW_TERMINATE = _replace(OLD_TERMINATE, [
    ("""            SELECT * INTO a FROM public.agency_affiliations WHERE id = p_affiliation FOR UPDATE;""",
     f"""            -- 0080: the agency row first (FOR SHARE), as agency_close orders its locks, so a for-cause hold
            -- inserted below never deadlocks against a closure terminating this partnership
            PERFORM 1 FROM public.agencies WHERE id = (SELECT agency_id FROM public.agency_affiliations
                                                       WHERE id = p_affiliation) FOR SHARE;
            {_ADVISORY.format(agency='(SELECT agency_id FROM public.agency_affiliations WHERE id = p_affiliation)')}
            SELECT * INTO a FROM public.agency_affiliations WHERE id = p_affiliation FOR UPDATE;"""),
    ("""            VALUES (a.id, 'terminated', p_actor, p_cause || coalesce(': ' || note, ''));
            RETURN 'terminated';""",
     f"""            VALUES (a.id, 'terminated', p_actor, p_cause || coalesce(': ' || note, ''));
            IF p_cause = 'for_cause' THEN  -- 0080 (OD-P5): this partnership's unpaid amounts wait for the owner
                INSERT INTO public.{HOLDS} (agency_id, affiliation_id, opened_by, note)
                VALUES (a.agency_id, a.id, 'termination', note);
            END IF;
            RETURN 'terminated';"""),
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
    ("""            ELSIF g.status = 'closed' THEN
                RETURN 'already_closed';
            END IF;""",
     f"""            ELSIF g.status = 'closed' THEN
                RETURN 'already_closed';
            END IF;
            {_ADVISORY.format(agency='g.id')}"""),
    ("""            VALUES (g.id, 'closed', p_cause, g.status, p_actor, note, n_aff, n_inv + n_own, n_ses);
            RETURN 'closed';""",
     f"""            VALUES (g.id, 'closed', p_cause, g.status, p_actor, note, n_aff, n_inv + n_own, n_ses)
            RETURNING id INTO ev;
            -- 0080 (OD-P5): a closure for cause holds the unpaid amounts pending the owner's audited decision
            IF p_cause = 'for_cause' AND NOT {_OPEN_AGENCY_HOLD.format(agency='g.id')} THEN
                INSERT INTO public.{HOLDS} (agency_id, opened_by, status_event_id) VALUES (g.id, 'closure', ev);
            END IF;
            RETURN 'closed';"""),
])

# ── 0074's invoicing functions: derived from its own SQL; the downgrade re-runs that SQL ───────────────────────────
NEW_BALANCE = _replace(_INVOICING.BALANCE_SQL, [
    ("WHERE a.agency_id = p_agency AND a.state = 'accrued'",
     "WHERE a.agency_id = p_agency AND public.agency_commission_block_reason(a.donation_id) IS NULL  -- 0080"),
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
            ELSIF COALESCE((SELECT x.available_minor FROM public.agency_invoice_balance(i.agency_id) x
                            WHERE x.currency = i.currency), 0) < 0 THEN
                -- 0080: a hold, a withheld decision or a refund after submission left this reservation uncovered
                -- (the invoice is already inside reserved_minor: available >= 0 means it is covered)
                RETURN QUERY SELECT 'balance_insufficient'::text, i.state; RETURN;
            END IF;"""),
])
DECIDE_SQL = NEW_DECIDE  # the final decide SQL, for the next migration that redraws it (PR 285)
NEW_SET = _replace(_INVOICING.SET_SQL, [
    ("""        ELSIF g.status = 'closed' THEN
            RETURN QUERY SELECT 'agency_closed'::text, NULL::uuid; RETURN;""",
     """        ELSIF g.status = 'closed' AND public.agency_portal_access(g.id) IS DISTINCT FROM 'restricted' THEN
            -- 0080 (OD-P5): a closure not for cause may still invoice what it earned; for cause never
            RETURN QUERY SELECT 'agency_closed'::text, NULL::uuid; RETURN;"""),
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
            -- 0080: the shared access rule, after the lock (a for-cause closure or hold committed meanwhile is seen)
            IF NOT FOUND OR public.agency_portal_access((SELECT agency_id FROM public.agency_accounts
                                                         WHERE id = acct)) NOT IN ('full', 'restricted') THEN"""),
])

TABLES_SQL = f"""
    CREATE TABLE public.{HOLDS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        agency_id uuid NOT NULL REFERENCES public.agencies(id) ON DELETE RESTRICT,
        affiliation_id uuid REFERENCES public.agency_affiliations(id) ON DELETE RESTRICT,  -- NULL: the whole agency
        opened_by text NOT NULL CHECK (opened_by IN ('suspension', 'closure', 'termination', 'owner', 'backfill')),
        status_event_id uuid REFERENCES public.agency_status_events(id) ON DELETE RESTRICT,
        note text CHECK (char_length(note) <= 1000),
        recorded_by text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        CHECK (opened_by <> 'owner' OR COALESCE(char_length(btrim(note)), 0) >= 1),
        CHECK ((opened_by IN ('suspension', 'closure')) <= (status_event_id IS NOT NULL AND affiliation_id IS NULL)),
        CHECK ((opened_by = 'termination') <= (affiliation_id IS NOT NULL))
    );
    CREATE TABLE public.{DECISIONS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        hold_id uuid NOT NULL REFERENCES public.{HOLDS}(id) ON DELETE RESTRICT,
        decision text NOT NULL CHECK (decision IN ('released', 'withheld')),
        note text NOT NULL CHECK (char_length(btrim(note)) BETWEEN 1 AND 1000),
        recorded_by text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE TABLE public.{LIFTS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        agency_id uuid NOT NULL REFERENCES public.agencies(id) ON DELETE RESTRICT,
        basis text NOT NULL CHECK (basis IN ('reinstatement', 'closure_not_for_cause', 'for_cause_decision',
                                            'active_at_checkout')),
        status_event_id uuid REFERENCES public.agency_status_events(id) ON DELETE RESTRICT,
        decision_id uuid REFERENCES public.{DECISIONS}(id) ON DELETE RESTRICT,
        currency character(3) NOT NULL CHECK (currency ~ '^[A-Z]{{3}}$'),
        accrual_count integer NOT NULL CHECK (accrual_count >= 1),
        net_minor bigint NOT NULL,
        note text NOT NULL CHECK (char_length(btrim(note)) BETWEEN 1 AND 1000),
        recorded_by text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        CHECK ((basis = 'for_cause_decision') = (decision_id IS NOT NULL)),
        CHECK ((basis IN ('for_cause_decision', 'active_at_checkout')) = (status_event_id IS NULL))
    );
    CREATE TABLE public.{ITEMS} (
        donation_id uuid PRIMARY KEY,  -- an accrual is lifted at most once
        lift_id uuid NOT NULL REFERENCES public.{LIFTS}(id) ON DELETE RESTRICT,
        net_minor bigint NOT NULL
    );
    CREATE INDEX {HOLDS}_agency_idx ON public.{HOLDS} (agency_id);
    CREATE INDEX {DECISIONS}_hold_idx ON public.{DECISIONS} (hold_id, created_at);
    CREATE INDEX {ITEMS}_lift_idx ON public.{ITEMS} (lift_id)
"""

ACCESS_SQL = f"""
    CREATE FUNCTION public.agency_portal_access(p_agency uuid) RETURNS text LANGUAGE sql STABLE {DEFINER} AS $$
        SELECT CASE WHEN g.status IN ('active', 'suspended') THEN 'full'
                    WHEN (SELECT e.cause FROM public.agency_status_events e
                          WHERE e.agency_id = g.id AND e.action = 'closed'
                          ORDER BY e.created_at DESC, e.id DESC LIMIT 1) IN ('agency_request', 'admin_decision')
                         -- an agency-wide hold locks it out while open, or while its newest decision is 'withheld'
                         -- and no reinstatement of the agency came after that decision
                         AND NOT EXISTS (
                             SELECT 1 FROM public.{HOLDS} h
                             LEFT JOIN LATERAL (SELECT d.decision, d.created_at FROM public.{DECISIONS} d
                                                WHERE d.hold_id = h.id ORDER BY d.created_at DESC, d.id DESC
                                                LIMIT 1) last ON true
                             WHERE h.agency_id = g.id AND h.affiliation_id IS NULL
                               AND (last.decision IS NULL
                                    OR (last.decision = 'withheld' AND NOT EXISTS (
                                        SELECT 1 FROM public.agency_status_events r WHERE r.agency_id = g.id
                                        AND r.action = 'reinstated' AND r.created_at > last.created_at))))
                         THEN 'restricted'
                    ELSE 'none' END  -- for cause, a blocking hold, or no readable closure record: fail closed
        FROM public.agencies g WHERE g.id = p_agency
    $$
"""

FUNDS_HOLD_SQL = f"""
    CREATE FUNCTION public.agency_funds_hold(p_agency uuid) RETURNS text LANGUAGE sql STABLE {DEFINER} AS $$
        SELECT CASE WHEN {_OPEN_AGENCY_HOLD.format(agency='g.id')} THEN 'for_cause_hold'
                    WHEN g.status = 'suspended' THEN 'suspended' END
        FROM public.agencies g WHERE g.id = p_agency
    $$
"""

NET_SQL = f"""
    CREATE FUNCTION public.agency_commission_net_minor(p_donation uuid) RETURNS bigint LANGUAGE sql STABLE {DEFINER} AS $$
        SELECT (a.amount_minor - COALESCE((SELECT sum(l.amount_minor) FROM public.ledger_entries l
                                           WHERE l.donation_id = a.donation_id AND l.entry_kind = 'component_reversal'
                                             AND l.component = 'commission'), 0))::bigint
        FROM public.agency_commission_accruals a WHERE a.donation_id = p_donation
    $$
"""

# G7 seam: no affiliation can be active before the identity check exists (0064/0070 have no 'active' state or
# history), so nothing proves an affiliation was active and every hold lift is refused. G7 (F2) redraws this.
WAS_ACTIVE_SQL = f"""
    CREATE FUNCTION public.agency_affiliation_was_active(p_affiliation uuid, p_at timestamptz) RETURNS boolean
    LANGUAGE sql STABLE {DEFINER} AS $$
        SELECT false
    $$
"""

BLOCK_REASON_SQL = f"""
    CREATE FUNCTION public.agency_commission_block_reason(p_donation uuid) RETURNS text LANGUAGE plpgsql STABLE
    {DEFINER} AS $$
    DECLARE a public.agency_commission_accruals%ROWTYPE;
    BEGIN
        SELECT * INTO a FROM public.agency_commission_accruals WHERE donation_id = p_donation;
        IF NOT FOUND THEN
            RETURN 'unknown_accrual';
        END IF;
        -- a hold on the whole agency or on this accrual's partnership: open, or its newest decision withheld it
        IF EXISTS (SELECT 1 FROM public.{HOLDS} h WHERE h.agency_id = a.agency_id
                   AND (h.affiliation_id IS NULL OR h.affiliation_id = a.affiliation_id)
                   AND {_UNDECIDED.format(h='h')}) THEN
            RETURN 'for_cause_hold';
        END IF;
        IF EXISTS (SELECT 1 FROM public.{HOLDS} h
                   CROSS JOIN LATERAL (SELECT d.decision, d.created_at FROM public.{DECISIONS} d WHERE d.hold_id = h.id
                                       ORDER BY d.created_at DESC, d.id DESC LIMIT 1) last
                   WHERE h.agency_id = a.agency_id AND (h.affiliation_id IS NULL OR h.affiliation_id = a.affiliation_id)
                     AND last.decision = 'withheld' AND a.posted_at <= last.created_at) THEN
            RETURN 'withheld';
        END IF;
        IF a.state = 'on_hold' AND NOT EXISTS (SELECT 1 FROM public.{ITEMS} i WHERE i.donation_id = a.donation_id) THEN
            RETURN a.hold_reason;
        END IF;
        RETURN NULL;
    END $$
"""

HELD_SQL = f"""
    CREATE FUNCTION public.agency_commission_held(p_agency uuid)
    RETURNS TABLE (donation_id uuid, affiliation_id uuid, currency text, net_minor bigint, reason text, posted_at timestamptz)
    LANGUAGE sql STABLE {DEFINER} AS $$
        SELECT a.donation_id, a.affiliation_id, a.currency::text, public.agency_commission_net_minor(a.donation_id),
               r.reason, a.posted_at
        FROM public.agency_commission_accruals a
        CROSS JOIN LATERAL (SELECT public.agency_commission_block_reason(a.donation_id) AS reason) r
        WHERE a.agency_id = p_agency AND r.reason IS NOT NULL
        ORDER BY a.posted_at, a.donation_id
    $$
"""

LIFT_SQL = f"""
    CREATE FUNCTION public.agency_commission_hold_lift(p_agency uuid, p_basis text, p_status_event uuid,
            p_decision uuid, p_donations uuid[], p_expected_count integer, p_expected_net_minor bigint, p_note text)
    RETURNS uuid LANGUAGE plpgsql {OWNER_FN} AS $$
    DECLARE g public.agencies%ROWTYPE; n integer; total bigint; cur text[]; lift uuid; ok boolean;
    BEGIN
        SELECT * INTO g FROM public.agencies WHERE id = p_agency FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'hold lift refused: no such agency' USING ERRCODE = 'check_violation';
        END IF;
        {_ADVISORY.format(agency='p_agency')}
        IF {_OPEN_AGENCY_HOLD.format(agency='g.id')} THEN
            RAISE EXCEPTION 'hold lift refused: an agency-wide for-cause hold is open' USING ERRCODE = 'check_violation';
        END IF;
        ok := CASE p_basis
            WHEN 'reinstatement' THEN g.status = 'active' AND EXISTS (SELECT 1 FROM public.agency_status_events e
                WHERE e.id = p_status_event AND e.agency_id = g.id AND e.action = 'reinstated')
            WHEN 'closure_not_for_cause' THEN public.agency_portal_access(g.id) = 'restricted'
                AND EXISTS (SELECT 1 FROM public.agency_status_events e WHERE e.id = p_status_event
                            AND e.agency_id = g.id AND e.action = 'closed' AND e.cause <> 'for_cause')
            WHEN 'for_cause_decision' THEN EXISTS (
                SELECT 1 FROM public.{DECISIONS} d JOIN public.{HOLDS} h ON h.id = d.hold_id
                WHERE d.id = p_decision AND h.agency_id = g.id AND d.decision = 'released'
                  AND NOT EXISTS (SELECT 1 FROM public.{DECISIONS} later WHERE later.hold_id = h.id
                                  AND (later.created_at, later.id) > (d.created_at, d.id)))
            WHEN 'active_at_checkout' THEN p_status_event IS NULL AND p_decision IS NULL
                AND (g.status = 'active' OR public.agency_portal_access(g.id) = 'restricted')
            ELSE false END;
        IF NOT COALESCE(ok, false) THEN
            RAISE EXCEPTION 'hold lift refused: its basis (%) does not hold for this agency', p_basis
                USING ERRCODE = 'check_violation';
        END IF;
        SELECT count(DISTINCT a.donation_id), sum(public.agency_commission_net_minor(a.donation_id)),
               array_agg(DISTINCT a.currency::text)
        INTO n, total, cur
        FROM public.agency_commission_accruals a WHERE a.donation_id = ANY(p_donations) AND a.agency_id = g.id;
        IF n <> COALESCE(cardinality(ARRAY(SELECT DISTINCT unnest(p_donations))), 0) OR n <> p_expected_count
           OR total IS DISTINCT FROM p_expected_net_minor OR COALESCE(cardinality(cur), 0) <> 1 THEN
            RAISE EXCEPTION 'hold lift refused: expected % accrual(s) netting %, found % netting % in % currencies',
                p_expected_count, p_expected_net_minor, n, total, COALESCE(cardinality(cur), 0)
                USING ERRCODE = 'check_violation';
        END IF;
        INSERT INTO public.{LIFTS} (agency_id, basis, status_event_id, decision_id, currency, accrual_count, net_minor, note)
        VALUES (g.id, p_basis, p_status_event, p_decision, cur[1], n, total, p_note) RETURNING id INTO lift;
        INSERT INTO public.{ITEMS} (donation_id, lift_id, net_minor)
        SELECT DISTINCT d, lift, public.agency_commission_net_minor(d) FROM unnest(p_donations) d;
        RETURN lift;
    END $$
"""

# Every item, however it is inserted: an on_hold accrual of the lift's agency whose reason the basis covers, no open
# hold on its partnership, and an affiliation proven active at the donation's checkout (the G7 seam: refused today).
ITEM_GUARD_SQL = f"""
    CREATE FUNCTION {ITEM_GUARD} RETURNS trigger LANGUAGE plpgsql {OWNER_FN} AS $$
    DECLARE a public.agency_commission_accruals%ROWTYPE; l public.{LIFTS}%ROWTYPE; covered boolean;
    BEGIN
        SELECT * INTO l FROM public.{LIFTS} WHERE id = NEW.lift_id;
        SELECT * INTO a FROM public.agency_commission_accruals WHERE donation_id = NEW.donation_id;
        -- only 'active_at_checkout' lifts 'affiliation_not_active', and it lifts nothing else
        covered := CASE WHEN l.basis = 'active_at_checkout' THEN a.hold_reason = 'affiliation_not_active'
                        ELSE a.hold_reason = 'agency_suspended'
                             OR (a.hold_reason = 'agency_closed' AND l.basis <> 'reinstatement') END;
        IF a.donation_id IS NULL OR a.agency_id <> l.agency_id OR a.state <> 'on_hold' THEN
            RAISE EXCEPTION 'hold lift refused: % is not a held accrual of this agency', NEW.donation_id
                USING ERRCODE = 'check_violation';
        ELSIF NOT COALESCE(covered, false) THEN
            RAISE EXCEPTION 'hold lift refused: % is held for %, which basis % never lifts', NEW.donation_id,
                a.hold_reason, l.basis USING ERRCODE = 'check_violation';
        ELSIF EXISTS (SELECT 1 FROM public.{HOLDS} h WHERE h.affiliation_id = a.affiliation_id
                      AND {_UNDECIDED.format(h='h')}) THEN
            RAISE EXCEPTION 'hold lift refused: a for-cause hold on the partnership of % is open', NEW.donation_id
                USING ERRCODE = 'check_violation';
        ELSIF NOT public.agency_affiliation_was_active(a.affiliation_id,
                                                       (SELECT created_at FROM public.donations WHERE id = a.donation_id))
        THEN
            RAISE EXCEPTION 'hold lift refused: the affiliation of % was not proven active at checkout (G7)',
                NEW.donation_id USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END $$
"""

# Owner records: the audit fields are the database's own, whoever inserts (no backdating, no other name).
AUDIT_GUARD_SQL = f"""
    CREATE FUNCTION {AUDIT_GUARD} RETURNS trigger LANGUAGE plpgsql {OWNER_FN} AS $$
    BEGIN
        NEW.recorded_by := session_user;
        NEW.created_at := now();
        NEW.note := btrim(NEW.note);
        RETURN NEW;
    END $$
"""

DECISION_GUARD_SQL = f"""
    CREATE FUNCTION {DECISION_GUARD} RETURNS trigger LANGUAGE plpgsql {OWNER_FN} AS $$
    DECLARE ag uuid;
    BEGIN
        NEW.recorded_by := session_user;
        NEW.note := btrim(NEW.note);
        SELECT agency_id INTO ag FROM public.{HOLDS} WHERE id = NEW.hold_id;
        PERFORM 1 FROM public.agencies WHERE id = ag FOR SHARE;
        {_ADVISORY.format(agency='ag')}
        -- the real time, taken after both locks: an accrual posted while this decision waited is before it, and
        -- decisions (and reinstatements, dated the same way) order as they committed
        NEW.created_at := clock_timestamp();
        RETURN NEW;
    END $$
"""

# A hold: audit fields, the partnership belongs to the agency, the agency row FOR UPDATE (a sign-in, reset or
# submission holding it FOR SHARE is waited for and then sees the hold); an agency-wide hold on a closed agency
# ends its restricted portal and revokes its live sessions.
HOLD_GUARD_SQL = f"""
    CREATE FUNCTION {HOLD_GUARD} RETURNS trigger LANGUAGE plpgsql {OWNER_FN} AS $$
    DECLARE st text;
    BEGIN
        NEW.recorded_by := session_user;
        NEW.created_at := now();
        NEW.note := nullif(btrim(NEW.note), '');
        IF NEW.affiliation_id IS NULL THEN  -- an agency-wide hold changes access: the row FOR UPDATE
            SELECT status INTO st FROM public.agencies WHERE id = NEW.agency_id FOR UPDATE;
        ELSE
            SELECT status INTO st FROM public.agencies WHERE id = NEW.agency_id FOR SHARE;
        END IF;
        {_ADVISORY.format(agency='NEW.agency_id')}
        IF NEW.affiliation_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM public.agency_affiliations
                                                         WHERE id = NEW.affiliation_id AND agency_id = NEW.agency_id) THEN
            RAISE EXCEPTION 'for-cause hold refused: the partnership is not this agency''s' USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.affiliation_id IS NULL AND st = 'closed' THEN
            UPDATE public.agency_sessions s SET revoked_at = now() FROM public.agency_accounts c
            WHERE c.id = s.account_id AND c.agency_id = NEW.agency_id AND s.revoked_at IS NULL;
        END IF;
        RETURN NEW;
    END $$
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
        {_ADVISORY.format(agency='g.id')}
        PERFORM public.stepup_authorize('{SUSPEND_ACTION}', 'agency:' || g.id, jsonb_build_object('cause', p_cause),
                                        'agencies.suspend');
        UPDATE public.agencies SET status = 'suspended' WHERE id = g.id;
        INSERT INTO public.agency_status_events (agency_id, action, cause, previous_status, actor_user_id, note,
                                                 affiliations_terminated, invitations_revoked, sessions_revoked)
        VALUES (g.id, 'suspended', p_cause, g.status, p_actor, note, 0, 0, 0) RETURNING id INTO ev;
        IF p_cause = 'for_cause' AND NOT {_OPEN_AGENCY_HOLD.format(agency='g.id')} THEN
            INSERT INTO public.{HOLDS} (agency_id, opened_by, status_event_id) VALUES (g.id, 'suspension', ev);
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
        {_ADVISORY.format(agency='g.id')}
        IF public.agency_funds_hold(g.id) = 'for_cause_hold' THEN  -- OD-P5: only the owner's decision closes it
            RETURN 'for_cause_hold';
        END IF;
        PERFORM public.stepup_authorize('{REINSTATE_ACTION}', 'agency:' || g.id, '{{}}'::jsonb, 'agencies.reinstate');
        UPDATE public.agencies SET status = 'active' WHERE id = g.id;
        INSERT INTO public.agency_status_events (agency_id, action, cause, previous_status, actor_user_id, note,
                                                 affiliations_terminated, invitations_revoked, sessions_revoked,
                                                 created_at)
        VALUES (g.id, 'reinstated', 'admin_decision', g.status, p_actor, note, 0, 0, 0, clock_timestamp());
        -- (dated after its locks, as decisions are: agency_portal_access compares the two)
        RETURN 'reinstated';
    END $$
"""

# Q2.4: every for-cause closure and termination recorded before 0080 gets its hold (open until the owner decides).
BACKFILL_SQL = f"""
    INSERT INTO public.{HOLDS} (agency_id, opened_by, status_event_id, note)
    SELECT DISTINCT ON (e.agency_id) e.agency_id, 'backfill', e.id, 'backfill (0080): closed for cause before 0080'
    FROM public.agency_status_events e WHERE e.action = 'closed' AND e.cause = 'for_cause'
    ORDER BY e.agency_id, e.created_at DESC;
    INSERT INTO public.{HOLDS} (agency_id, affiliation_id, opened_by, note)
    SELECT f.agency_id, f.id, 'backfill', 'backfill (0080): partnership terminated for cause before 0080'
    FROM public.agency_affiliations f WHERE f.state = 'terminated' AND f.termination_cause = 'for_cause'
"""

# After the grants: SELECT on the four tables for app and readonly; EXECUTE on suspend / reinstate for app only and on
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
    for sql in (ACCESS_SQL, FUNDS_HOLD_SQL, NET_SQL, WAS_ACTIVE_SQL, BLOCK_REASON_SQL, HELD_SQL, LIFT_SQL, ITEM_GUARD_SQL,
                AUDIT_GUARD_SQL, HOLD_GUARD_SQL, DECISION_GUARD_SQL, SUSPEND_SQL, REINSTATE_SQL):
        op.execute(sql)
    op.execute(f"CREATE TRIGGER {HOLDS}_guard BEFORE INSERT ON public.{HOLDS} FOR EACH ROW EXECUTE FUNCTION {HOLD_GUARD}")
    op.execute(f"CREATE TRIGGER {DECISIONS}_audit BEFORE INSERT ON public.{DECISIONS} "
               f"FOR EACH ROW EXECUTE FUNCTION {DECISION_GUARD}")
    op.execute(f"CREATE TRIGGER {LIFTS}_audit BEFORE INSERT ON public.{LIFTS} FOR EACH ROW EXECUTE FUNCTION {AUDIT_GUARD}")
    op.execute(f"CREATE TRIGGER {ITEMS}_guard BEFORE INSERT ON public.{ITEMS} FOR EACH ROW EXECUTE FUNCTION {ITEM_GUARD}")
    for sql in (NEW_SESSION_OPEN, NEW_TERMINATE, NEW_CLOSE, NEW_BALANCE, NEW_SUBMIT, NEW_DECIDE, NEW_SET,
                NEW_RESET_ISSUE, NEW_RESET_REDEEM):
        op.execute(_or_replace(sql))
    op.execute(BACKFILL_SQL)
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
                 + (SELECT count(*) FROM public.{LIFTS}) INTO n;
            IF n > 0 THEN
                RAISE EXCEPTION 'downgrade of 0080 stopped: % suspension, reinstatement, hold, decision or lift '
                                'record(s) (nothing was changed); the operational rollback is a restore', n;
            END IF;
        END $$
    """)
    _action_check(OLD_ACTIONS, valid=False)
    for sql in (OLD_SESSION_OPEN, OLD_TERMINATE, OLD_CLOSE, _INVOICING.BALANCE_SQL, _INVOICING.SUBMIT_SQL,
                _INVOICING.DECIDE_SQL, _INVOICING.SET_SQL, _RESET.ISSUE_SQL, _RESET.REDEEM_SQL):
        op.execute(_or_replace(sql))
    op.execute(f"DROP FUNCTION {SUSPEND}, {REINSTATE}, {LIFT}, {HELD}, {BLOCK_REASON}")
    for t in reversed(TABLES):
        op.execute(f"DROP TABLE public.{t}")
    op.execute(f"DROP FUNCTION {HOLD_GUARD}, {DECISION_GUARD}, {AUDIT_GUARD}, {ITEM_GUARD}, {WAS_ACTIVE}, {NET}, {FUNDS_HOLD}, {ACCESS}")
    _status_actions(("closed",))
