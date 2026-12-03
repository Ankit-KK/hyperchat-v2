"""Partner Program (agencies) G02: agency owner accounts, invitations and sessions, isolated from every other identity
(owner 2026-12-02, PDP v2.1 CR-07..CR-11: "a distinct agency role and permission namespace and a separate
partners.hyperchat.space origin and session").

Revision ID: 0063  (granted by the coordinator, 2026-12-02)
Revises: 0062

Agency identities are a separate domain, not users rows: nothing that authenticates a creator, a donor, an admin or a
ClipWave key reads these tables, and nothing here reads theirs for authentication. A person who is both a creator and
an agency owner has two accounts (OD-P3's recommendation holds by construction).

* agency_accounts: one owner account per agency in V1 (agency_id UNIQUE, role 'owner'). Email unique (lower-case).
  Created only by agency_owner_invite_accept; no runtime role inserts one directly.
* agency_owner_invites: an admin's invitation for the agency's owner (token SHA-256 only, 7 days, single use), bound
  to the approved application's contact address. Issued only by agency_owner_invite_issue (SECURITY DEFINER, EXECUTE
  hyperchat_app): an active admin, the step-up action agency.owner.invite on agency:<id> with {email}, an active
  agency without an owner yet; earlier open invitations of the agency are revoked.
* agency_owner_invite_accept(token_hash, password_hash) (SECURITY DEFINER, EXECUTE hyperchat_auth): locks the open,
  unexpired invitation, refuses when the agency is not active, already has an owner or the address has an agency
  account, then creates the account and marks the invitation accepted.
* agency_sessions: the agency portal's sessions (token and CSRF hashes only). hyperchat_auth inserts them and reads,
  slides and revokes them; a session of an inactive account or a closed agency never resolves (the API's query).

Privileges: hyperchat_auth SELECT on agency_accounts, agency_sessions and agencies (never the invitations), INSERT / UPDATE on
agency_sessions, UPDATE (password_hash, last_login_at) on agency_accounts; hyperchat_app SELECT on the non-secret
columns of agency_accounts and agency_owner_invites (the admin view); every other role nothing (readonly: the
non-secret columns as hyperchat_app).

Downgrade refuses (changing nothing) while any agency account or owner invitation exists.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0063"
down_revision = "0062"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"
EVERYONE = ("hyperchat_app, hyperchat_worker, hyperchat_auth, hyperchat_lifecycle, hyperchat_readonly, "
            "hyperchat_stepup, hyperchat_payrecovery, hyperchat_paymonitor, hyperchat_alertdelivery, PUBLIC")
TABLES = ("agency_sessions", "agency_owner_invites", "agency_accounts")
ISSUE = "public.agency_owner_invite_issue(uuid, uuid, text, integer)"
ACCEPT = "public.agency_owner_invite_accept(text, text)"
WITHDRAW = "public.agency_owner_invite_withdraw(uuid, uuid)"
ACCOUNT_PUBLIC = ("id", "agency_id", "email", "role", "is_active", "created_at", "last_login_at")
INVITE_PUBLIC = ("id", "agency_id", "email", "invited_by", "created_at", "expires_at", "accepted_at", "revoked_at",
                 "account_id")


def _previous():
    path = pathlib.Path(__file__).with_name("0062_agency_applications.py")
    spec = importlib.util.spec_from_file_location("_hyperchat_0062_for_0063", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


OLD_ACTIONS = _previous().ACTIONS
ACTIONS = OLD_ACTIONS + ("agency.owner.invite",)  # app.stepup.canonical.ACTIONS


def _action_check(actions, valid: bool = True) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    quoted = ", ".join(f"'{a}'" for a in actions)
    op.execute(f"ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({quoted})){'' if valid else ' NOT VALID'}")


def upgrade() -> None:
    op.execute("""
        CREATE TABLE public.agency_accounts (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            agency_id uuid NOT NULL UNIQUE REFERENCES public.agencies(id) ON DELETE RESTRICT,
            email text NOT NULL UNIQUE CHECK (email = lower(btrim(email)) AND char_length(email) BETWEEN 3 AND 254),
            password_hash text NOT NULL CHECK (char_length(password_hash) BETWEEN 20 AND 500),
            role text NOT NULL DEFAULT 'owner' CHECK (role = 'owner'),
            is_active boolean NOT NULL DEFAULT true,
            created_at timestamptz NOT NULL DEFAULT now(),
            password_changed_at timestamptz NOT NULL DEFAULT now(),
            last_login_at timestamptz
        )
    """)
    op.execute("""
        CREATE TABLE public.agency_owner_invites (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            agency_id uuid NOT NULL REFERENCES public.agencies(id) ON DELETE RESTRICT,
            email text NOT NULL CHECK (email = lower(btrim(email)) AND char_length(email) BETWEEN 3 AND 254),
            token_hash text NOT NULL UNIQUE CHECK (token_hash ~ '^[0-9a-f]{64}$'),
            invited_by uuid REFERENCES public.users(id) ON DELETE SET NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            expires_at timestamptz NOT NULL,
            accepted_at timestamptz,
            revoked_at timestamptz,
            account_id uuid REFERENCES public.agency_accounts(id) ON DELETE RESTRICT,
            CHECK ((accepted_at IS NULL) = (account_id IS NULL)),
            CHECK (accepted_at IS NULL OR revoked_at IS NULL),
            CHECK (expires_at > created_at AND expires_at <= created_at + interval '14 days')
        )
    """)
    op.execute("CREATE UNIQUE INDEX agency_owner_invites_one_open ON public.agency_owner_invites (agency_id) "
               "WHERE accepted_at IS NULL AND revoked_at IS NULL")
    op.execute("""
        CREATE TABLE public.agency_sessions (
            id uuid PRIMARY KEY,
            account_id uuid NOT NULL REFERENCES public.agency_accounts(id) ON DELETE CASCADE,
            token_hash text NOT NULL UNIQUE CHECK (token_hash ~ '^[0-9a-f]{64}$'),
            csrf_token_hash text NOT NULL CHECK (csrf_token_hash ~ '^[0-9a-f]{64}$'),
            ua_hash text CHECK (ua_hash ~ '^[0-9a-f]{64}$'),
            ip_address inet,
            created_at timestamptz NOT NULL DEFAULT now(),
            last_seen_at timestamptz NOT NULL DEFAULT now(),
            idle_expires_at timestamptz NOT NULL,
            absolute_expires_at timestamptz NOT NULL,
            revoked_at timestamptz,
            CHECK (idle_expires_at <= absolute_expires_at)
        )
    """)
    op.execute("CREATE INDEX agency_sessions_account_idx ON public.agency_sessions (account_id) WHERE revoked_at IS NULL")
    # A session never outlives its absolute expiry, never changes owner or token, and a revoked one stays revoked.
    op.execute("""
        CREATE FUNCTION public.agency_sessions_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.id <> OLD.id OR NEW.account_id <> OLD.account_id OR NEW.token_hash <> OLD.token_hash
               OR NEW.csrf_token_hash <> OLD.csrf_token_hash OR NEW.created_at <> OLD.created_at
               OR NEW.absolute_expires_at <> OLD.absolute_expires_at
               OR (OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at)
               OR (OLD.revoked_at IS NULL AND NEW.revoked_at IS NULL AND OLD.idle_expires_at <= now()) THEN
                RAISE EXCEPTION 'an agency session can only slide while live, or be revoked once'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("CREATE TRIGGER agency_sessions_guard BEFORE UPDATE ON public.agency_sessions "
               "FOR EACH ROW EXECUTE FUNCTION public.agency_sessions_guard()")

    op.execute(f"""
        CREATE FUNCTION public.agency_owner_invite_issue(p_agency uuid, p_actor uuid, p_token_hash text,
                                                         p_ttl_days integer)
        RETURNS TABLE (o_result text, o_invite_id uuid, o_email text, o_expires_at timestamptz, o_replaced integer)
        LANGUAGE plpgsql {DEFINER} AS $$
        DECLARE ag public.agencies%ROWTYPE; addr text; new_id uuid; expires timestamptz; n integer;
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
                RETURN QUERY SELECT 'not_authorized'::text, NULL::uuid, NULL::text, NULL::timestamptz, 0; RETURN;
            END IF;
            IF p_ttl_days IS NULL OR p_ttl_days NOT BETWEEN 1 AND 14 THEN
                RETURN QUERY SELECT 'bad_ttl'::text, NULL::uuid, NULL::text, NULL::timestamptz, 0; RETURN;
            END IF;
            SELECT * INTO ag FROM public.agencies WHERE id = p_agency FOR UPDATE;
            IF NOT FOUND THEN
                RETURN QUERY SELECT 'not_found'::text, NULL::uuid, NULL::text, NULL::timestamptz, 0; RETURN;
            ELSIF ag.status <> 'active' THEN
                RETURN QUERY SELECT 'agency_not_active'::text, NULL::uuid, NULL::text, NULL::timestamptz, 0; RETURN;
            ELSIF EXISTS (SELECT 1 FROM public.agency_accounts WHERE agency_id = ag.id) THEN
                RETURN QUERY SELECT 'owner_exists'::text, NULL::uuid, NULL::text, NULL::timestamptz, 0; RETURN;
            END IF;
            SELECT contact_email INTO addr FROM public.agency_applications WHERE agency_id = ag.id;
            IF EXISTS (SELECT 1 FROM public.agency_accounts WHERE email = addr) THEN
                RETURN QUERY SELECT 'account_exists'::text, NULL::uuid, NULL::text, NULL::timestamptz, 0; RETURN;
            END IF;
            PERFORM public.stepup_authorize('agency.owner.invite', 'agency:' || ag.id,
                                            jsonb_build_object('email', addr), 'agency_owner_invites.issue');
            UPDATE public.agency_owner_invites SET revoked_at = now()
            WHERE agency_id = ag.id AND accepted_at IS NULL AND revoked_at IS NULL;
            GET DIAGNOSTICS n = ROW_COUNT;
            INSERT INTO public.agency_owner_invites (agency_id, email, token_hash, invited_by, expires_at)
            VALUES (ag.id, addr, p_token_hash, p_actor, now() + make_interval(days => p_ttl_days))
            RETURNING id, expires_at INTO new_id, expires;
            RETURN QUERY SELECT 'issued'::text, new_id, addr, expires, n;
        END $$
    """)
    op.execute(f"""
        CREATE FUNCTION public.agency_owner_invite_accept(p_token_hash text, p_password_hash text)
        RETURNS TABLE (o_result text, o_account_id uuid) LANGUAGE plpgsql {DEFINER} AS $$
        DECLARE inv public.agency_owner_invites%ROWTYPE; acct uuid;
        BEGIN
            SELECT * INTO inv FROM public.agency_owner_invites WHERE token_hash = p_token_hash FOR UPDATE;
            IF NOT FOUND OR inv.accepted_at IS NOT NULL OR inv.revoked_at IS NOT NULL OR inv.expires_at <= now() THEN
                RETURN QUERY SELECT 'bad_token'::text, NULL::uuid; RETURN;
            END IF;
            PERFORM 1 FROM public.agencies WHERE id = inv.agency_id AND status = 'active' FOR SHARE;
            IF NOT FOUND THEN
                RETURN QUERY SELECT 'agency_not_active'::text, NULL::uuid; RETURN;
            END IF;
            IF EXISTS (SELECT 1 FROM public.agency_accounts WHERE agency_id = inv.agency_id OR email = inv.email) THEN
                RETURN QUERY SELECT 'account_exists'::text, NULL::uuid; RETURN;
            END IF;
            INSERT INTO public.agency_accounts (agency_id, email, password_hash)
            VALUES (inv.agency_id, inv.email, p_password_hash) RETURNING id INTO acct;
            UPDATE public.agency_owner_invites SET accepted_at = now(), account_id = acct WHERE id = inv.id;
            RETURN QUERY SELECT 'accepted'::text, acct;
        END $$
    """)
    # The admin route revokes a link whose delivery it could not confirm (as app.auth.service does for invitations):
    # only an active admin, and only an open link that admin issued (coordinator review of #244).
    op.execute(f"""
        CREATE FUNCTION public.agency_owner_invite_withdraw(p_invite uuid, p_actor uuid) RETURNS boolean
        LANGUAGE plpgsql {DEFINER} AS $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
                RETURN false;
            END IF;
            UPDATE public.agency_owner_invites SET revoked_at = now()
            WHERE id = p_invite AND invited_by = p_actor AND accepted_at IS NULL AND revoked_at IS NULL;
            RETURN FOUND;
        END $$
    """)
    _action_check(ACTIONS)

    # ── privileges: 0007's default privileges gave app and worker full DML on the new tables; take it back ──────
    all_tables = ", ".join("public." + t for t in TABLES)
    op.execute(f"REVOKE ALL ON {all_tables} FROM hyperchat_app, hyperchat_worker, hyperchat_readonly")
    # auth reads accounts and sessions to sign in; it reaches owner invitations only through the accept definer
    op.execute("GRANT SELECT ON public.agency_accounts, public.agency_sessions, public.agencies TO hyperchat_auth")
    op.execute("GRANT INSERT, UPDATE ON public.agency_sessions TO hyperchat_auth")
    op.execute("GRANT UPDATE (password_hash, password_changed_at, last_login_at) ON public.agency_accounts "
               "TO hyperchat_auth")
    for role in ("hyperchat_app", "hyperchat_readonly"):
        op.execute(f"GRANT SELECT ({', '.join(ACCOUNT_PUBLIC)}) ON public.agency_accounts TO {role}")
        op.execute(f"GRANT SELECT ({', '.join(INVITE_PUBLIC)}) ON public.agency_owner_invites TO {role}")
    op.execute(f"REVOKE ALL ON FUNCTION {ISSUE}, {ACCEPT}, {WITHDRAW}, public.agency_sessions_guard() FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {ISSUE}, {WITHDRAW} TO hyperchat_app")
    op.execute(f"GRANT EXECUTE ON FUNCTION {ACCEPT} TO hyperchat_auth")


def downgrade() -> None:
    op.execute("""
        DO $$
        DECLARE n bigint;
        BEGIN
            SELECT (SELECT count(*) FROM public.agency_accounts) + (SELECT count(*) FROM public.agency_owner_invites)
            INTO n;
            IF n > 0 THEN
                RAISE EXCEPTION 'downgrade of 0063 stopped: % account(s) or invitation(s) '
                                'exist (nothing was changed); the operational rollback is a restore', n;
            END IF;
        END $$
    """)
    _action_check(OLD_ACTIONS, valid=False)
    op.execute("REVOKE SELECT ON public.agencies FROM hyperchat_auth")  # granted above for the session query
    op.execute(f"DROP FUNCTION {ISSUE}")
    op.execute(f"DROP FUNCTION {ACCEPT}")
    op.execute(f"DROP FUNCTION {WITHDRAW}")
    for table in TABLES:
        op.execute(f"DROP TABLE public.{table}")
    op.execute("DROP FUNCTION public.agency_sessions_guard()")
