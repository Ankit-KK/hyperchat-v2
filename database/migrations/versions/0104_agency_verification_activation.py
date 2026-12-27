"""Partner Program G7: agency (payee) verification with revocation, and creator affiliation activation. Fail-closed: no
country is enabled (0103), so no agency can be verified; 0082's cross-creator identity verdict is 'unavailable' while its
policy is disabled (as shipped), so no affiliation can be activated.

Revision ID: 0104
Revises: 0103 (international agency support)

Lock order (every writer here): the agencies row FOR UPDATE, then 0074's per-agency advisory lock (0080's order for
every payability writer), then the affiliation row, then 0082's identity lock (kyc_identity_match_cases_open). No other
writer takes them in another order: 0082's record and resolve take only the identity lock, and 0074/0080's invoice
definers take only the agency locks, so none waits on a lock while holding one taken later in this order.

Agency verification (PDP v2.0 §3.3 step 6: legal / business identity and payment details before the first payable
invoice):
* agency_payee_verifications (0074, empty, no writer) becomes an append-only EVENT log: action 'verified' (with the
  structured fields) or 'revoked' (with a reason). The newest event decides (agency_verified), and only for the agency's
  current country. Payment details are stored MASKED ONLY: payout method, the last four characters of the account, the
  bank code (IFSC / SWIFT) and a bank-portal beneficiary reference. A full account number is never accepted (an unknown
  field refuses the call), never stored and never returned (PDP §5.2).
* hyperchat_app reads the masked columns (never the evidence) for the admin view.
* agency_verification_record(agency, actor, action, fields, evidence, reason) (SECURITY DEFINER, EXECUTE hyperchat_app):
  an active admin, step-up agency.verification.record on agency:{id} with {action}. 'verify' needs an agency that is
  active or 'restricted' (0080: closed not for cause, so it may still invoice what it earned, OD-P5) whose country row
  (0103) is enabled, every field that country requires (required_fields: {field: true} or
  {field: [allowed values]}) and non-empty evidence (document references, reviewer notes). 'revoke' needs a current
  verification and a reason; it immediately blocks approval (and payment).
* agency_invoice_decide is re-created from 0080's final body (DECIDE_SQL) with ONE change: approval asks
  agency_verified (the newest event, the agency's country) instead of "any verification row exists".
* agency_payout_availability (0103) is re-created: available needs the country AND a current verification; the reason
  'unverified' sits between 'country_not_enabled' and 'ok'.

Affiliation activation (CR-07..CR-11, Phase 0 doc 04 §3 check 3):
* agency_affiliations gains state 'active' (only from 'pending_identity'; only 'terminated' follows it), activated_at
  and activated_by (immutable once set); agency_affiliation_events gains 'activated'.
* agency_affiliation_was_active(affiliation, at) (0080's G7 seam, owner only) is redrawn: activated_at <= at and not
  terminated by then. It is what every 0080 hold lift checks per item, 'active_at_checkout' included.
* agency_affiliation_activate(affiliation, actor) (SECURITY DEFINER, EXECUTE hyperchat_app): an active admin, step-up
  agency.affiliation.activate on agency-affiliation:{id}. Refuses unless the affiliation is pending_identity, the agency
  is active, the application is approved and its creator is active, the creator's current KYC is approved with no open
  payout hold, and 0082's identity verdict is 'none'. 0082's requirement, in this one transaction: first
  kyc_identity_match_cases_open(the creator owner's user) (its lock is held to commit, so no fingerprint lands between
  the verdict and the activation), then agency_identity_verdict(signup), then activate only on 'none'. Any other verdict
  ('unavailable', 'ambiguous', 'match') is a RESULT, never an exception: nothing else is written and the caller
  commits, so the cases just opened stay for the owner's review (owner 2026-12-08: a match is held for manual review,
  no account, application or partnership is changed automatically). No agency ever sees a verdict or a case.
* No retroactive commission (PDP §3.2 item 7): accruals posted on hold before activation are never released by it; the
  eligibility writer (F3) counts only donations at or after activated_at.

Downgrade refuses while any verification event or activated affiliation exists.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0104"
down_revision = "0103"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"


def _load(name: str):
    path = pathlib.Path(__file__).parent / name
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem}_for_0104", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _previous_actions() -> tuple:
    """The step-up action list of the newest earlier migration that defines one, whatever the chain."""
    here = pathlib.Path(__file__)
    for path in sorted(here.parent.glob("[0-9]*_*.py"), reverse=True):
        if path.name[:4] >= revision[:4] or "ACTIONS = " not in path.read_text(encoding="utf-8"):
            continue
        return tuple(_load(path.name).ACTIONS)
    raise RuntimeError("no earlier step-up action list")


_INVOICING = _load("0074_agency_invoicing.py")
_HOLDS = _load("0080_agency_suspension_holds.py")  # the final decide body and the G7 seam this redraws
_COUNTRIES = _load("0103_agency_payout_countries.py")
# 0080's order for every payability writer: the agencies row, then 0074's per-agency advisory lock
_ADVISORY = f"PERFORM pg_advisory_xact_lock({_INVOICING.LOCK_SPACE}, hashtext(g.id::text));"
_ROLES = _load("../runtime_roles.py")  # the one list of database roles (L-R1)
RUNTIME = _ROLES.ALL_RUNTIME  # every runtime role
EVERYONE = _ROLES.everyone()
OLD_ACTIONS = _previous_actions()
VERIFY_ACTION, ACTIVATE_ACTION = "agency.verification.record", "agency.affiliation.activate"
ACTIONS = OLD_ACTIONS + (VERIFY_ACTION, ACTIVATE_ACTION)  # app.stepup.canonical.ACTIONS
RECORD = "public.agency_verification_record(uuid, uuid, text, jsonb, jsonb, text)"
ACTIVATE = "public.agency_affiliation_activate(uuid, uuid)"
APP_FUNCTIONS = (RECORD, ACTIVATE)
INTERNAL = ("public.agency_verified(uuid)", "public.agency_affiliation_activation_guard()")
FIELDS = ("legal_name", "organization_type", "registration_id", "tax_id_type", "tax_id", "registered_address",
          "payout_method", "account_last4", "bank_code", "beneficiary_ref")
# the admin view reads these as hyperchat_app; never the evidence (document references, reviewer notes)
APP_COLUMNS = ("id", "agency_id", "action", "country_code", "legal_name", "organization_type", "registration_id",
               "tax_id_type", "tax_id", "registered_address", "payout_method", "account_last4", "bank_code",
               "beneficiary_ref", "reason", "verified_by", "verified_at")
STATES = ("needs_admin_review", "pending_identity", "refused", "terminated")  # 0070
EVENTS = ("created", "cleared", "refused", "terminated")  # 0070
_Q = lambda xs: ", ".join(f"'{x}'" for x in xs)  # noqa: E731

_OLD_APPROVAL = "IF NOT EXISTS (SELECT 1 FROM public.agency_payee_verifications WHERE agency_id = i.agency_id) THEN"
_NEW_APPROVAL = "IF NOT public.agency_verified(i.agency_id) THEN"
assert _HOLDS.DECIDE_SQL.count(_OLD_APPROVAL) == 1, "0080's decide changed: re-derive 0104's"
DECIDE_SQL = _HOLDS.DECIDE_SQL.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION").replace(
    _OLD_APPROVAL, _NEW_APPROVAL)
OLD_DECIDE_SQL = _HOLDS.DECIDE_SQL.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
# 0080's G7 seam (owner only, every hold lift checks it per item), redrawn from the activation record; CREATE OR
# REPLACE keeps 0080's grants
assert _HOLDS.WAS_ACTIVE_SQL.count("CREATE FUNCTION public.agency_affiliation_was_active(") == 1
WAS_ACTIVE_SQL = f"""
    CREATE OR REPLACE FUNCTION public.agency_affiliation_was_active(p_affiliation uuid, p_at timestamptz)
    RETURNS boolean LANGUAGE sql STABLE {DEFINER} AS $$
        SELECT COALESCE((SELECT a.activated_at <= p_at AND (a.terminated_at IS NULL OR a.terminated_at > p_at)
                         FROM public.agency_affiliations a WHERE a.id = p_affiliation), false)
    $$
"""
OLD_WAS_ACTIVE_SQL = _HOLDS.WAS_ACTIVE_SQL.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")

VERIFICATION_SQL = f"""
    ALTER TABLE public.agency_payee_verifications
        ALTER COLUMN verified_at SET DEFAULT clock_timestamp(),
        ADD COLUMN action text NOT NULL DEFAULT 'verified' CHECK (action IN ('verified', 'revoked')),
        ADD COLUMN country_code text CHECK (country_code ~ '^[A-Z]{{2}}$'),
        ADD COLUMN legal_name text CHECK (char_length(btrim(legal_name)) BETWEEN 1 AND 200),
        ADD COLUMN organization_type text CHECK (char_length(btrim(organization_type)) BETWEEN 1 AND 64),
        ADD COLUMN registration_id text CHECK (char_length(btrim(registration_id)) BETWEEN 1 AND 64),
        ADD COLUMN tax_id_type text CHECK (tax_id_type ~ '^[A-Z0-9_]{{2,16}}$'),
        ADD COLUMN tax_id text CHECK (char_length(btrim(tax_id)) BETWEEN 1 AND 64),
        ADD COLUMN registered_address text CHECK (char_length(btrim(registered_address)) BETWEEN 1 AND 500),
        ADD COLUMN payout_method text CHECK (payout_method IN ('bank_transfer', 'wire')),
        ADD COLUMN account_last4 text CHECK (account_last4 ~ '^[0-9A-Z]{{4}}$'),
        ADD COLUMN bank_code text CHECK (bank_code ~ '^[A-Z0-9]{{4,11}}$'),
        ADD COLUMN beneficiary_ref text CHECK (char_length(btrim(beneficiary_ref)) BETWEEN 1 AND 64),
        ADD COLUMN reason text CHECK (char_length(btrim(reason)) BETWEEN 1 AND 500),
        ADD CONSTRAINT agency_payee_verifications_verified_complete
            CHECK (action <> 'verified' OR (country_code IS NOT NULL AND legal_name IS NOT NULL
                   AND registered_address IS NOT NULL AND payout_method IS NOT NULL AND account_last4 IS NOT NULL
                   AND bank_code IS NOT NULL)),
        ADD CONSTRAINT agency_payee_verifications_revoked_reason CHECK (action <> 'revoked' OR reason IS NOT NULL);
    CREATE INDEX agency_payee_verifications_agency_idx ON public.agency_payee_verifications (agency_id, verified_at, id);
    CREATE FUNCTION public.agency_verified(p_agency uuid) RETURNS boolean LANGUAGE sql STABLE
    SET search_path = pg_catalog, pg_temp AS $$
        SELECT COALESCE((SELECT v.action = 'verified' AND v.country_code = g.country_code
                         FROM public.agency_payee_verifications v
                         WHERE v.agency_id = g.id ORDER BY v.verified_at DESC, v.id DESC LIMIT 1), false)
        FROM public.agencies g WHERE g.id = p_agency
    $$
"""

RECORD_SQL = f"""
    CREATE FUNCTION public.agency_verification_record(p_agency uuid, p_actor uuid, p_action text, p_fields jsonb,
                                                      p_evidence jsonb, p_reason text)
    RETURNS TABLE (o_result text, o_verification_id uuid) LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE g public.agencies%ROWTYPE; c record; k text; v jsonb; reason text := nullif(btrim(p_reason), '');
            f jsonb := COALESCE(p_fields, '{{}}'::jsonb); new_id uuid;
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::uuid; RETURN;
        END IF;
        IF p_action IS NULL OR p_action NOT IN ('verify', 'revoke') OR char_length(reason) > 500
           OR jsonb_typeof(f) <> 'object' OR p_evidence IS NULL OR jsonb_typeof(p_evidence) <> 'object'
           OR p_evidence = '{{}}'::jsonb OR octet_length(p_evidence::text) > 4096
           OR EXISTS (SELECT 1 FROM jsonb_each(f) e
                      WHERE e.key NOT IN ({_Q(FIELDS)}) OR jsonb_typeof(e.value) <> 'string') THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::uuid; RETURN;  -- never a full account number or a stray key
        END IF;
        SELECT * INTO g FROM public.agencies WHERE id = p_agency FOR UPDATE;
        IF NOT FOUND THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::uuid; RETURN;
        END IF;
        -- then 0074's lock, which agency_invoice_decide holds while it reads agency_verified: a revocation and an
        -- approval never interleave
        {_ADVISORY}
        IF p_action = 'revoke' THEN
            IF reason IS NULL THEN
                RETURN QUERY SELECT 'reason_required'::text, NULL::uuid; RETURN;
            ELSIF NOT public.agency_verified(g.id) THEN
                RETURN QUERY SELECT 'not_verified'::text, NULL::uuid; RETURN;
            END IF;
            PERFORM public.stepup_authorize('{VERIFY_ACTION}', 'agency:' || g.id,
                jsonb_build_object('action', p_action), 'agency_payee_verifications.record');
            INSERT INTO public.agency_payee_verifications (agency_id, evidence, verified_by, action, reason)
            VALUES (g.id, p_evidence, p_actor, 'revoked', reason) RETURNING id INTO new_id;
            RETURN QUERY SELECT 'revoked'::text, new_id; RETURN;
        END IF;
        IF g.status <> 'active' AND public.agency_portal_access(g.id) IS DISTINCT FROM 'restricted' THEN
            RETURN QUERY SELECT 'agency_inactive'::text, NULL::uuid; RETURN;  -- suspended, or closed for cause
        END IF;
        SELECT x.payouts_enabled, x.required_fields INTO c FROM public.agency_payout_countries x
        WHERE x.country_code = g.country_code ORDER BY x.created_at DESC, x.id DESC LIMIT 1;
        IF NOT COALESCE(c.payouts_enabled, false) THEN  -- 0103: no enabled country, no verification
            RETURN QUERY SELECT 'country_not_enabled'::text, NULL::uuid; RETURN;
        END IF;
        FOR k, v IN SELECT e.key, e.value FROM jsonb_each(c.required_fields) e LOOP
            IF k NOT IN ({_Q(FIELDS)}) OR jsonb_typeof(v) NOT IN ('boolean', 'array') THEN
                RETURN QUERY SELECT 'country_misconfigured'::text, NULL::uuid; RETURN;
            ELSIF nullif(btrim(f ->> k), '') IS NULL
                  OR (jsonb_typeof(v) = 'array' AND NOT v ? (f ->> k)) THEN
                RETURN QUERY SELECT 'missing_required_field'::text, NULL::uuid; RETURN;
            END IF;
        END LOOP;
        BEGIN
            INSERT INTO public.agency_payee_verifications (agency_id, evidence, verified_by, action, country_code,
                    legal_name, organization_type, registration_id, tax_id_type, tax_id, registered_address,
                    payout_method, account_last4, bank_code, beneficiary_ref, reason)
            VALUES (g.id, p_evidence, p_actor, 'verified', g.country_code, btrim(f ->> 'legal_name'),
                    btrim(f ->> 'organization_type'), btrim(f ->> 'registration_id'), f ->> 'tax_id_type',
                    btrim(f ->> 'tax_id'), btrim(f ->> 'registered_address'), f ->> 'payout_method',
                    f ->> 'account_last4', f ->> 'bank_code', btrim(f ->> 'beneficiary_ref'), reason)
            RETURNING id INTO new_id;
        EXCEPTION WHEN check_violation OR not_null_violation THEN  -- a malformed or missing field: nothing written
            RETURN QUERY SELECT 'bad_request'::text, NULL::uuid; RETURN;
        END;
        PERFORM public.stepup_authorize('{VERIFY_ACTION}', 'agency:' || g.id,
            jsonb_build_object('action', p_action), 'agency_payee_verifications.record');
        RETURN QUERY SELECT 'verified'::text, new_id;
    END $$
"""

AFFILIATION_SQL = f"""
    ALTER TABLE public.agency_affiliations
        ADD COLUMN activated_at timestamptz,
        ADD COLUMN activated_by uuid REFERENCES public.users(id) ON DELETE RESTRICT,
        DROP CONSTRAINT agency_affiliations_state_check,
        ADD CONSTRAINT agency_affiliations_state_check CHECK (state IN ({_Q(STATES + ('active',))})),
        ADD CONSTRAINT agency_affiliations_activated_complete
            CHECK (state <> 'active' OR (activated_at IS NOT NULL AND activated_by IS NOT NULL));
    ALTER TABLE public.agency_affiliation_events
        DROP CONSTRAINT agency_affiliation_events_action_check,
        ADD CONSTRAINT agency_affiliation_events_action_check CHECK (action IN ({_Q(EVENTS + ('activated',))}));
    -- whoever writes (a definer included): 'active' only from 'pending_identity', only 'terminated' after it, and
    -- the activation record never changes
    CREATE FUNCTION public.agency_affiliation_activation_guard() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF TG_OP = 'INSERT' THEN
            IF NEW.state = 'active' OR NEW.activated_at IS NOT NULL OR NEW.activated_by IS NOT NULL THEN
                RAISE EXCEPTION 'an agency affiliation is activated only from pending_identity'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            RETURN NEW;
        END IF;
        IF NEW.state = 'active' AND OLD.state <> 'active' AND OLD.state <> 'pending_identity' THEN
            RAISE EXCEPTION 'an agency affiliation is activated only from pending_identity'
                USING ERRCODE = 'insufficient_privilege';
        ELSIF OLD.state = 'active' AND NEW.state NOT IN ('active', 'terminated') THEN
            RAISE EXCEPTION 'an active agency affiliation only ends by termination' USING ERRCODE = 'insufficient_privilege';
        ELSIF (OLD.activated_at IS NOT NULL OR NEW.state <> 'active')
              AND (NEW.activated_at, NEW.activated_by) IS DISTINCT FROM (OLD.activated_at, OLD.activated_by) THEN
            RAISE EXCEPTION 'an agency affiliation''s activation is never changed' USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END $$;
    CREATE TRIGGER agency_affiliation_activation_guard BEFORE INSERT OR UPDATE ON public.agency_affiliations
        FOR EACH ROW EXECUTE FUNCTION public.agency_affiliation_activation_guard()
"""

ACTIVATE_SQL = f"""
    CREATE FUNCTION public.agency_affiliation_activate(p_affiliation uuid, p_actor uuid)
    RETURNS TABLE (o_result text, o_state text) LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE f public.agency_affiliations%ROWTYPE; g public.agencies%ROWTYPE; s record; verdict text;
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::text; RETURN;
        END IF;
        SELECT * INTO f FROM public.agency_affiliations WHERE id = p_affiliation;
        IF NOT FOUND THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::text; RETURN;
        END IF;
        -- the lock order (module docstring): the agencies row, 0074's lock, the affiliation, then 0082's identity lock
        SELECT * INTO g FROM public.agencies WHERE id = f.agency_id FOR UPDATE;
        {_ADVISORY}
        SELECT * INTO f FROM public.agency_affiliations WHERE id = p_affiliation FOR UPDATE;
        IF f.state <> 'pending_identity' THEN
            RETURN QUERY SELECT 'invalid_state'::text, f.state; RETURN;
        ELSIF g.status <> 'active' THEN
            RETURN QUERY SELECT 'agency_inactive'::text, f.state; RETURN;
        END IF;
        SELECT u.review_status, st.status AS creator_status, st.user_id INTO s
            FROM public.user_signups u LEFT JOIN public.streamers st ON st.id = u.streamer_id
            WHERE u.id = f.signup_id;
        IF s.review_status IS DISTINCT FROM 'approved' OR s.creator_status IS DISTINCT FROM 'active'
           OR s.user_id IS NULL THEN
            RETURN QUERY SELECT 'creator_not_onboarded'::text, f.state; RETURN;
        ELSIF NOT public.user_kyc_approved(s.user_id, (SELECT c.environment FROM public.kyc_provider_config c)) THEN
            RETURN QUERY SELECT 'kyc_not_approved'::text, f.state; RETURN;
        ELSIF EXISTS (SELECT 1 FROM public.kyc_payout_holds h WHERE h.user_id = s.user_id AND h.cleared_at IS NULL) THEN
            RETURN QUERY SELECT 'kyc_payout_hold'::text, f.state; RETURN;
        END IF;
        -- 0082, in this transaction: open any missing case (its lock is held to commit), read the verdict live, and
        -- activate only on 'none'. Anything else is a RESULT, never an exception: nothing else is written and the
        -- caller commits, so the opened cases stay for the owner's review.
        PERFORM public.kyc_identity_match_cases_open(s.user_id);
        verdict := public.agency_identity_verdict(f.signup_id);
        IF verdict IS DISTINCT FROM 'none' THEN
            RETURN QUERY SELECT CASE verdict WHEN 'ambiguous' THEN 'identity_ambiguous'
                                             WHEN 'match' THEN 'identity_match'
                                             ELSE 'identity_check_unavailable' END, f.state;
            RETURN;
        END IF;
        PERFORM public.stepup_authorize('{ACTIVATE_ACTION}', 'agency-affiliation:' || f.id,
            jsonb_build_object('action', 'activate'), 'agency_affiliations.activate');
        -- dated after every lock (not now(), the transaction's start): a wait never back-dates the activation
        UPDATE public.agency_affiliations SET state = 'active', activated_at = clock_timestamp(), activated_by = p_actor
        WHERE id = f.id;
        INSERT INTO public.agency_affiliation_events (affiliation_id, action, actor_user_id)
        VALUES (f.id, 'activated', p_actor);
        RETURN QUERY SELECT 'activated'::text, 'active'::text;
    END $$
"""

AVAILABILITY_SQL = f"""
    CREATE OR REPLACE FUNCTION public.agency_payout_availability(p_agency uuid)
    RETURNS TABLE (o_available boolean, o_reason text, o_currencies text[]) LANGUAGE sql STABLE {DEFINER} AS $$
        SELECT COALESCE(c.payouts_enabled, false) AND public.agency_verified(g.id),
               CASE WHEN g.id IS NULL THEN 'not_found' WHEN NOT COALESCE(c.payouts_enabled, false)
                    THEN 'country_not_enabled' WHEN NOT public.agency_verified(g.id) THEN 'unverified' ELSE 'ok' END,
               CASE WHEN c.payouts_enabled THEN c.currencies ELSE '{{}}'::text[] END
        FROM (SELECT 1) one
        LEFT JOIN public.agencies g ON g.id = p_agency
        LEFT JOIN LATERAL (SELECT x.payouts_enabled, x.currencies FROM public.agency_payout_countries x
                           WHERE x.country_code = g.country_code ORDER BY x.created_at DESC, x.id DESC LIMIT 1) c ON true
    $$
"""

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; f text; bad text[] := '{{}}';
    BEGIN
        FOREACH g IN ARRAY ARRAY[{_Q(RUNTIME)}, 'public'] LOOP
            FOREACH f IN ARRAY ARRAY[{_Q(APP_FUNCTIONS + INTERNAL)}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = 'hyperchat_app' AND f IN ({_Q(APP_FUNCTIONS)})) THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
            IF has_table_privilege(g, 'public.agency_payee_verifications', 'SELECT') <> (g = 'hyperchat_readonly')
               OR has_table_privilege(g, 'public.agency_payee_verifications', 'INSERT')
               OR has_column_privilege(g, 'public.agency_payee_verifications', 'evidence', 'SELECT')
                  <> (g = 'hyperchat_readonly')
               OR has_column_privilege(g, 'public.agency_payee_verifications', 'account_last4', 'SELECT')
                  <> (g IN ('hyperchat_readonly', 'hyperchat_app')) THEN
                bad := bad || format('%s on agency_payee_verifications', g);
            END IF;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0104 stopped: unexpected privileges: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def _action_check(actions, valid: bool = True) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    op.execute(f"ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({_Q(actions)})){'' if valid else ' NOT VALID'}")


def upgrade() -> None:
    op.execute(VERIFICATION_SQL)
    op.execute(RECORD_SQL)
    op.execute(AFFILIATION_SQL)
    op.execute(ACTIVATE_SQL)
    op.execute(DECIDE_SQL)
    op.execute(WAS_ACTIVE_SQL)
    op.execute(AVAILABILITY_SQL)
    _action_check(ACTIONS)
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(APP_FUNCTIONS + INTERNAL)} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(APP_FUNCTIONS)} TO hyperchat_app")
    op.execute(f"GRANT SELECT ({', '.join(APP_COLUMNS)}) ON public.agency_payee_verifications TO hyperchat_app")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute("""
        DO $$
        DECLARE n bigint;
        BEGIN
            SELECT (SELECT count(*) FROM public.agency_payee_verifications)
                 + (SELECT count(*) FROM public.agency_affiliations WHERE activated_at IS NOT NULL) INTO n;
            IF n > 0 THEN
                RAISE EXCEPTION 'downgrade of 0104 stopped: % verification or activation row(s) (nothing was changed); '
                                'the operational rollback is a restore', n;
            END IF;
        END $$
    """)
    _action_check(OLD_ACTIONS, valid=False)
    op.execute(f"REVOKE SELECT ({', '.join(APP_COLUMNS)}) ON public.agency_payee_verifications FROM hyperchat_app")
    op.execute(_COUNTRIES.AVAILABILITY_SQL.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION"))
    op.execute(OLD_DECIDE_SQL)
    op.execute(OLD_WAS_ACTIVE_SQL)
    op.execute(f"DROP FUNCTION {ACTIVATE}, {RECORD}")
    op.execute("DROP TRIGGER agency_affiliation_activation_guard ON public.agency_affiliations")
    op.execute("DROP FUNCTION public.agency_affiliation_activation_guard()")
    op.execute(f"""
        ALTER TABLE public.agency_affiliation_events
            DROP CONSTRAINT agency_affiliation_events_action_check,
            ADD CONSTRAINT agency_affiliation_events_action_check CHECK (action IN ({_Q(EVENTS)}));
        ALTER TABLE public.agency_affiliations
            DROP CONSTRAINT agency_affiliations_activated_complete,
            DROP CONSTRAINT agency_affiliations_state_check,
            ADD CONSTRAINT agency_affiliations_state_check CHECK (state IN ({_Q(STATES)})),
            DROP COLUMN activated_by, DROP COLUMN activated_at
    """)
    op.execute("DROP FUNCTION public.agency_verified(uuid)")
    op.execute("DROP INDEX public.agency_payee_verifications_agency_idx")
    op.execute("""
        ALTER TABLE public.agency_payee_verifications
            ALTER COLUMN verified_at SET DEFAULT now(),
            DROP CONSTRAINT agency_payee_verifications_revoked_reason,
            DROP CONSTRAINT agency_payee_verifications_verified_complete,
            DROP COLUMN reason, DROP COLUMN beneficiary_ref, DROP COLUMN bank_code, DROP COLUMN account_last4,
            DROP COLUMN payout_method, DROP COLUMN registered_address, DROP COLUMN tax_id, DROP COLUMN tax_id_type,
            DROP COLUMN registration_id, DROP COLUMN organization_type, DROP COLUMN legal_name, DROP COLUMN country_code,
            DROP COLUMN action
    """)
