"""Partner Program 11.16: termination requests (PDP v2.0 section 3.4: "Either agency or creator may request termination;
an authorized HyperChat admin decides and records effective time. Creator retains their HyperChat account, ownership,
donation records and normal ability to operate.").

Revision ID: 0120  (assigned by the owner 2026-12-21)
Revises: 0119  (the agency profile)

* agency_termination_requests: one request to end ONE partnership, from the agency (its owner account) or from the
  creator (the creator's owner), with an optional reason. At most one is open per partnership AND side, enforced by a
  partial unique index, so a side's answer never depends on whether the other side has asked (both may be open at once). A request alone changes nothing: no effect on accrual, rates, invoices, holds or payouts (the
  affiliation is not touched until an administrator approves).
* Append-only in the sense of the repository's records: no row is ever deleted or truncated, whoever asks, and a row's
  content never changes. A guard trigger lets a row move exactly once, from 'open' to 'withdrawn' (the requester),
  'approved' or 'refused' (an administrator, with a note) or 'closed' (the partnership ended another way first), and
  never again.
* agency_termination_request_create_agency(account, invitation, reason) and ..._create_creator(user, streamer, reason),
  _withdraw(request, account, user) and _decide(request, admin, decision, note) (SECURITY DEFINER, EXECUTE hyperchat_app
  only). The agency side names the partnership by the invitation that created it (the portal exposes no other handle);
  the creator side by its own creator, and only the creator's OWNER may ask (not a linked account, not an administrator).
  The agency's access must be 'full' (0080); a partnership that is refused or terminated cannot be asked about.
* Approval calls 0070's agency_affiliation_terminate in the SAME transaction with the cause agency_request or
  creator_request, taken from the STORED request's side (never from the caller; the grant must carry it), and moves the
  other side's open request to 'closed' through the trigger below. A request that was withdrawn, decided or closed
  meanwhile terminates nothing (the caller rolls back, so the grant stays unspent), so the effective time is the moment of approval and 0070's step-up (agency.affiliation.terminate on
  the partnership with {cause}) is the administrator's one passkey. 0070's definer is not redrawn. A refusal is its own
  step-up action, agency.termination_request.refuse, on agency-termination-request:{id}.
* If the partnership ends another way first (an administrator's termination, an agency closure, a refusal of an
  ambiguous match), a trigger on agency_affiliations closes the open request with it, in the same statement. Locks are
  taken in one order everywhere (0080's): the agency row (FOR SHARE), then 0074's per-agency advisory lock, then the
  partnership, then the request. Approving calls 0070's termination, which takes the same three first.

Downgrade refuses (changing nothing) while any request or step-up challenge for the new action exists.

Corrected in place on 2026-12-22 (REV-0120-DL; a deadlock found by CI on #374), before any persistent database applied
0120: the decision now takes 0074's per-agency advisory lock before the partnership row, as 0080's termination does.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0120"
down_revision = "0119"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem}_for_0120", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _previous_actions() -> tuple:
    """The step-up action list of the newest earlier migration that defines one, whatever the chain."""
    here = pathlib.Path(__file__)
    for path in sorted(here.parent.glob("[0-9]*_*.py"), reverse=True):
        if path.name[:4] >= revision[:4] or "ACTIONS = " not in path.read_text(encoding="utf-8"):
            continue
        return _load(path).ACTIONS
    raise RuntimeError("no earlier step-up action list")


_ROLES = _load(pathlib.Path(__file__).parent.parent / "runtime_roles.py")  # the one role register (L-R1)
RUNTIME = _ROLES.ALL_RUNTIME
EVERYONE = _ROLES.everyone()
REFUSE_ACTION = "agency.termination_request.refuse"
OLD_ACTIONS = _previous_actions()
ACTIONS = OLD_ACTIONS + (REFUSE_ACTION,)  # app.stepup.canonical.ACTIONS
REQUESTS = "agency_termination_requests"
INVOICING_LOCK_SPACE = _load(pathlib.Path(__file__).parent / "0074_agency_invoicing.py").LOCK_SPACE  # 0080 uses it too
CREATE_AGENCY = "public.agency_termination_request_create_agency(uuid, uuid, text)"
CREATE_CREATOR = "public.agency_termination_request_create_creator(uuid, uuid, text)"
WITHDRAW = "public.agency_termination_request_withdraw(uuid, uuid, uuid)"
DECIDE = "public.agency_termination_request_decide(uuid, uuid, text, text)"
APP_FUNCTIONS = (CREATE_AGENCY, CREATE_CREATOR, WITHDRAW, DECIDE)
GUARD, CLOSE_ON_END = "agency_termination_request_guard", "agency_termination_request_close_on_end"
INTERNAL_FUNCTIONS = (f"public.{GUARD}()", f"public.{CLOSE_ON_END}()")
_Q = lambda xs: ", ".join(f"'{x}'" for x in xs)  # noqa: E731

TABLE_SQL = f"""
    CREATE TABLE public.{REQUESTS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        affiliation_id uuid NOT NULL REFERENCES public.agency_affiliations(id) ON DELETE RESTRICT,
        side text NOT NULL CHECK (side IN ('agency', 'creator')),
        agency_account_id uuid REFERENCES public.agency_accounts(id) ON DELETE RESTRICT,
        creator_user_id uuid REFERENCES public.users(id) ON DELETE RESTRICT,
        reason text CHECK (char_length(reason) BETWEEN 1 AND 500 AND reason = btrim(reason)),
        created_at timestamptz NOT NULL DEFAULT now(),
        state text NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'withdrawn', 'approved', 'refused', 'closed')),
        closed_at timestamptz,
        closed_by_user_id uuid REFERENCES public.users(id) ON DELETE RESTRICT,
        decision_note text CHECK (char_length(decision_note) BETWEEN 1 AND 500 AND decision_note = btrim(decision_note)),
        CHECK ((side = 'agency') = (agency_account_id IS NOT NULL)),
        CHECK ((side = 'creator') = (creator_user_id IS NOT NULL)),
        CHECK ((state = 'open') = (closed_at IS NULL)),
        CHECK (CASE WHEN state IN ('approved', 'refused') THEN closed_by_user_id IS NOT NULL AND decision_note IS NOT NULL
                    ELSE closed_by_user_id IS NULL AND decision_note IS NULL END)
    );
    CREATE UNIQUE INDEX {REQUESTS}_one_open_per_side ON public.{REQUESTS} (affiliation_id, side) WHERE state = 'open';
    CREATE INDEX {REQUESTS}_affiliation_idx ON public.{REQUESTS} (affiliation_id, created_at DESC);
    CREATE INDEX {REQUESTS}_state_idx ON public.{REQUESTS} (state, created_at)
"""

GUARD_SQL = f"""
    CREATE FUNCTION public.{GUARD}() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP IN ('DELETE', 'TRUNCATE') THEN
            RAISE EXCEPTION 'termination requests are never deleted' USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF OLD.state <> 'open' OR NEW.state = 'open' OR NEW.id <> OLD.id OR NEW.affiliation_id <> OLD.affiliation_id
           OR NEW.side <> OLD.side OR NEW.agency_account_id IS DISTINCT FROM OLD.agency_account_id
           OR NEW.creator_user_id IS DISTINCT FROM OLD.creator_user_id OR NEW.reason IS DISTINCT FROM OLD.reason
           OR NEW.created_at <> OLD.created_at THEN
            RAISE EXCEPTION 'a termination request moves once, from open to its outcome, and is never rewritten'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END $$
"""

CLOSE_SQL = f"""
    CREATE FUNCTION public.{CLOSE_ON_END}() RETURNS trigger LANGUAGE plpgsql {DEFINER} AS $$
    BEGIN
        UPDATE public.{REQUESTS} SET state = 'closed', closed_at = now() WHERE affiliation_id = NEW.id AND state = 'open';
        RETURN NULL;
    END $$
"""

# Both create functions end the same way: the partnership is read FOR SHARE (a termination waits for the insert and
# then closes the new request through the trigger), a refused or terminated one is not requestable, and the one open
# request per partnership is the unique index's.
CREATE_AGENCY_SQL = f"""
    CREATE FUNCTION public.agency_termination_request_create_agency(p_account uuid, p_invitation uuid, p_reason text)
    RETURNS TABLE (o_result text, o_request_id uuid, o_created_at timestamptz) LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE acct public.agency_accounts%ROWTYPE; aff_id uuid; st text; rid uuid; rat timestamptz;
            why text := nullif(btrim(p_reason), '');
    BEGIN
        SELECT * INTO acct FROM public.agency_accounts WHERE id = p_account;
        IF NOT FOUND OR NOT acct.is_active THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::uuid, NULL::timestamptz; RETURN;
        END IF;
        IF char_length(why) > 500 THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::uuid, NULL::timestamptz; RETURN;
        END IF;
        SELECT f.id INTO aff_id FROM public.agency_affiliations f
        JOIN public.agency_invitations i ON i.id = f.invitation_id
        WHERE i.id = p_invitation AND i.agency_id = acct.agency_id AND f.agency_id = acct.agency_id;
        IF NOT FOUND THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::uuid, NULL::timestamptz; RETURN;
        END IF;
        PERFORM 1 FROM public.agencies WHERE id = acct.agency_id FOR SHARE;
        IF public.agency_portal_access(acct.agency_id) IS DISTINCT FROM 'full' THEN
            RETURN QUERY SELECT 'not_full'::text, NULL::uuid, NULL::timestamptz; RETURN;
        END IF;
        SELECT f.state INTO st FROM public.agency_affiliations f WHERE f.id = aff_id FOR SHARE;
        IF st IN ('refused', 'terminated') THEN
            RETURN QUERY SELECT 'not_requestable'::text, NULL::uuid, NULL::timestamptz; RETURN;
        END IF;
        BEGIN
            INSERT INTO public.{REQUESTS} (affiliation_id, side, agency_account_id, reason)
            VALUES (aff_id, 'agency', p_account, why) RETURNING id, created_at INTO rid, rat;
        EXCEPTION WHEN unique_violation THEN
            RETURN QUERY SELECT 'already_open'::text, NULL::uuid, NULL::timestamptz; RETURN;
        END;
        RETURN QUERY SELECT 'requested'::text, rid, rat;
    END $$
"""

CREATE_CREATOR_SQL = f"""
    CREATE FUNCTION public.agency_termination_request_create_creator(p_user uuid, p_streamer uuid, p_reason text)
    RETURNS TABLE (o_result text, o_request_id uuid, o_created_at timestamptz) LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE aff_id uuid; st text; rid uuid; rat timestamptz; why text := nullif(btrim(p_reason), '');
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.users u JOIN public.streamers s ON s.user_id = u.id
                       WHERE u.id = p_user AND u.is_active AND s.id = p_streamer) THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::uuid, NULL::timestamptz; RETURN;
        END IF;
        IF char_length(why) > 500 THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::uuid, NULL::timestamptz; RETURN;
        END IF;
        SELECT f.id INTO aff_id FROM public.user_signups g JOIN public.agency_affiliations f ON f.signup_id = g.id
        WHERE g.streamer_id = p_streamer;
        IF NOT FOUND THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::uuid, NULL::timestamptz; RETURN;
        END IF;
        SELECT f.state INTO st FROM public.agency_affiliations f WHERE f.id = aff_id FOR SHARE;
        IF st IN ('refused', 'terminated') THEN
            RETURN QUERY SELECT 'not_requestable'::text, NULL::uuid, NULL::timestamptz; RETURN;
        END IF;
        BEGIN
            INSERT INTO public.{REQUESTS} (affiliation_id, side, creator_user_id, reason)
            VALUES (aff_id, 'creator', p_user, why) RETURNING id, created_at INTO rid, rat;
        EXCEPTION WHEN unique_violation THEN
            RETURN QUERY SELECT 'already_open'::text, NULL::uuid, NULL::timestamptz; RETURN;
        END;
        RETURN QUERY SELECT 'requested'::text, rid, rat;
    END $$
"""

WITHDRAW_SQL = f"""
    CREATE FUNCTION public.agency_termination_request_withdraw(p_request uuid, p_account uuid, p_user uuid)
    RETURNS text LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE r public.{REQUESTS}%ROWTYPE; aff public.agency_affiliations%ROWTYPE;
    BEGIN
        IF (p_account IS NULL) = (p_user IS NULL) THEN
            RETURN 'bad_request';
        END IF;
        SELECT * INTO r FROM public.{REQUESTS} WHERE id = p_request;
        IF NOT FOUND THEN
            RETURN 'not_found';
        END IF;
        SELECT * INTO aff FROM public.agency_affiliations WHERE id = r.affiliation_id;
        IF p_account IS NOT NULL THEN
            IF r.side <> 'agency' OR NOT EXISTS (SELECT 1 FROM public.agency_accounts a WHERE a.id = p_account
                                                 AND a.is_active AND a.agency_id = aff.agency_id) THEN
                RETURN 'not_found';  -- another agency's, or the creator's: no difference to the asker
            END IF;
            PERFORM 1 FROM public.agencies WHERE id = aff.agency_id FOR SHARE;
            IF public.agency_portal_access(aff.agency_id) IS DISTINCT FROM 'full' THEN
                RETURN 'not_full';
            END IF;
        ELSIF r.side <> 'creator' OR NOT EXISTS (
                SELECT 1 FROM public.users u JOIN public.streamers s ON s.user_id = u.id
                JOIN public.user_signups g ON g.streamer_id = s.id
                WHERE u.id = p_user AND u.is_active AND g.id = aff.signup_id) THEN
            RETURN 'not_found';
        END IF;
        SELECT * INTO r FROM public.{REQUESTS} WHERE id = p_request FOR UPDATE;
        IF r.state <> 'open' THEN
            RETURN 'not_open';
        END IF;
        UPDATE public.{REQUESTS} SET state = 'withdrawn', closed_at = now() WHERE id = r.id;
        RETURN 'withdrawn';
    END $$
"""

DECIDE_SQL = f"""
    CREATE FUNCTION public.agency_termination_request_decide(p_request uuid, p_actor uuid, p_decision text,
                                                             p_note text)
    RETURNS text LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE r public.{REQUESTS}%ROWTYPE; note text := btrim(p_note); cause text; res text;
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
            RETURN 'not_authorized';
        END IF;
        IF p_decision IS NULL OR p_decision NOT IN ('approve', 'refuse') THEN
            RETURN 'bad_request';
        END IF;
        IF nullif(note, '') IS NULL OR char_length(note) > 500 THEN
            RETURN 'reason_required';
        END IF;
        SELECT * INTO r FROM public.{REQUESTS} WHERE id = p_request;
        IF NOT FOUND THEN
            RETURN 'not_found';
        END IF;
        -- 0080's order (agency_affiliation_terminate, agency_close, 0104's activation take it too): the agency row,
        -- then the per-agency advisory lock of 0074's key space, then the partnership, then the request last (the
        -- trigger of a termination by another path takes the same order); a closure holds the agency row FOR UPDATE.
        -- Without the advisory lock here, a direct termination (lock, then the partnership row) and this decision (the
        -- partnership row, then the lock inside the termination it calls) wait for each other: a deadlock.
        PERFORM 1 FROM public.agencies g JOIN public.agency_affiliations f ON f.agency_id = g.id
        WHERE f.id = r.affiliation_id FOR SHARE OF g;
        PERFORM pg_advisory_xact_lock({INVOICING_LOCK_SPACE},
                                      hashtext((SELECT f.agency_id FROM public.agency_affiliations f
                                                WHERE f.id = r.affiliation_id)::text));
        PERFORM 1 FROM public.agency_affiliations WHERE id = r.affiliation_id FOR UPDATE;
        SELECT * INTO r FROM public.{REQUESTS} WHERE id = p_request FOR UPDATE;
        IF r.state <> 'open' THEN
            RETURN 'not_open';
        END IF;
        IF p_decision = 'refuse' THEN
            PERFORM public.stepup_authorize('{REFUSE_ACTION}', 'agency-termination-request:' || r.id,
                                            '{{}}'::jsonb, 'agency_termination_requests.refuse');
            UPDATE public.{REQUESTS} SET state = 'refused', closed_at = now(), closed_by_user_id = p_actor,
                decision_note = note WHERE id = r.id;
            RETURN 'refused';
        END IF;
        cause := CASE r.side WHEN 'agency' THEN 'agency_request' ELSE 'creator_request' END;
        UPDATE public.{REQUESTS} SET state = 'approved', closed_at = now(), closed_by_user_id = p_actor,
            decision_note = note WHERE id = r.id;
        res := public.agency_affiliation_terminate(r.affiliation_id, p_actor, cause, note);
        IF res IS DISTINCT FROM 'terminated' THEN
            RAISE EXCEPTION 'the termination was refused (%)', res USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        RETURN 'approved';
    END $$
"""

# After the grants: exactly SELECT on the table for app and readonly, EXECUTE on the four definers for app only, the two
# trigger functions for no one. Any other privilege of a runtime role or PUBLIC stops the migration.
SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; p text; f text; bad text[] := '{{}}';
    BEGIN
        FOREACH g IN ARRAY ARRAY[{_Q(RUNTIME)}, 'public'] LOOP
            FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                IF has_table_privilege(g, 'public.{REQUESTS}', p)
                   <> (g IN ('hyperchat_app', 'hyperchat_readonly') AND p = 'SELECT') THEN
                    bad := bad || format('%s %s on {REQUESTS}', g, p);
                END IF;
            END LOOP;
            FOREACH f IN ARRAY ARRAY[{_Q(APP_FUNCTIONS + INTERNAL_FUNCTIONS)}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = 'hyperchat_app' AND f IN ({_Q(APP_FUNCTIONS)})) THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0120 stopped: unexpected privileges: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def _action_check(actions) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    op.execute(f"ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({_Q(actions)}))")


def upgrade() -> None:
    op.execute(TABLE_SQL)
    op.execute(GUARD_SQL)
    op.execute(f"CREATE TRIGGER {REQUESTS}_guard BEFORE UPDATE OR DELETE ON public.{REQUESTS} "
               f"FOR EACH ROW EXECUTE FUNCTION public.{GUARD}()")
    op.execute(f"CREATE TRIGGER {REQUESTS}_guard_truncate BEFORE TRUNCATE ON public.{REQUESTS} "
               f"FOR EACH STATEMENT EXECUTE FUNCTION public.{GUARD}()")
    # 0117's guard: the administrator a decision names is the one who gave the passkey (a decision is an update)
    op.execute(f"CREATE TRIGGER stepup_actor_guard AFTER UPDATE OF closed_by_user_id ON public.{REQUESTS} "
               "FOR EACH ROW EXECUTE FUNCTION public.stepup_actor_guard('closed_by_user_id')")
    op.execute(CLOSE_SQL)
    op.execute(f"CREATE TRIGGER {CLOSE_ON_END} AFTER UPDATE OF state ON public.agency_affiliations "
               "FOR EACH ROW WHEN (NEW.state IN ('terminated', 'refused') AND OLD.state IS DISTINCT FROM NEW.state) "
               f"EXECUTE FUNCTION public.{CLOSE_ON_END}()")
    for sql in (CREATE_AGENCY_SQL, CREATE_CREATOR_SQL, WITHDRAW_SQL, DECIDE_SQL):
        op.execute(sql)
    _action_check(ACTIONS)
    op.execute(f"REVOKE ALL ON public.{REQUESTS} FROM {EVERYONE}")
    op.execute(f"GRANT SELECT ON public.{REQUESTS} TO hyperchat_app, hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(APP_FUNCTIONS + INTERNAL_FUNCTIONS)} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(APP_FUNCTIONS)} TO hyperchat_app")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        DECLARE n bigint;
        BEGIN
            SELECT count(*) INTO n FROM public.{REQUESTS};
            IF n > 0 THEN
                RAISE EXCEPTION 'downgrade of 0120 stopped: % termination request(s) exist (nothing was changed); '
                                'the operational rollback is a restore', n;
            END IF;
            IF EXISTS (SELECT 1 FROM public.stepup_challenges WHERE action = '{REFUSE_ACTION}') THEN
                RAISE EXCEPTION 'downgrade of 0120 stopped: step-up challenges for {REFUSE_ACTION} exist';
            END IF;
        END $$
    """)
    _action_check(OLD_ACTIONS)
    op.execute(f"DROP TRIGGER {CLOSE_ON_END} ON public.agency_affiliations")
    op.execute(f"DROP FUNCTION public.{CLOSE_ON_END}()")
    op.execute(f"DROP FUNCTION {DECIDE}, {WITHDRAW}, {CREATE_CREATOR}, {CREATE_AGENCY}")
    op.execute(f"DROP TABLE public.{REQUESTS}")  # its triggers go with it
    op.execute(f"DROP FUNCTION public.{GUARD}()")
