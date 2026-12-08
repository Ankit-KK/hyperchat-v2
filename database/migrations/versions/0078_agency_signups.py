"""Partner Program: agency invitations wired into the creator application form (CR-07; owner decisions OD-P1, OD-P2 and
OD-P6, 2026-12-05).

Revision ID: 0078  (0078, final number at PR time)
Revises: 0077  (D2 invoice scan, #274)

POST /api/v1/public/signups accepts an agency invitation with the creator agreement the applicant accepted. The
invitation is redeemed only when the application's email is confirmed: the agency holds the link and knows the address,
so only the mailbox click (the confirmation email names the agency) proves the creator's own consent.

* agency_signup_context: the invitation (SHA-256 of the link token) and the accepted agreement (version, SHA-256)
  of one unconfirmed application. The first agency-linked submission wins; it goes with the application when an
  unconfirmed one is purged. Closed to every runtime role; written and read through the definers below.
* agency_signup_context_set(signup, token_hash, version, sha256) (hyperchat_app): records it for an unconfirmed
  application that has none ('set'), else changes nothing ('kept' / 'not_unconfirmed').
* agency_signup_context_agency(signup) (hyperchat_app): the agency's name while the recorded invitation is open,
  unexpired, bound to the application's address and the agency active; else NULL. The confirmation email names it.
* agency_invitation_agency(token_hash, email) (hyperchat_app): the same for a link (email NULL: any address). The
  form's prefill reads it; with an address, it decides whether the "not eligible" email may be sent.
* signup_confirm_tokens.agency_invite_hash: what a confirmation link's email named. A trigger
  (signup_confirm_tokens_agency_named) sets it at INSERT, whatever the writer sends, to the recorded invitation while
  agency_signup_context_agency names it, else NULL, and refuses any later change. The email is rendered from the same
  transaction, so a link names an agency exactly when its email did.
* agency_signup_redeem(signup, confirm_token_hash) (hyperchat_app): for a confirmed application with a recorded
  invitation, 0064's agency_invitation_redeem, but only when the link that was clicked named that invitation; a plain
  link (sent before the invitation was recorded, or while the email limit held a new one back) or a link naming
  another invitation answers 'not_named': the application is confirmed plain and the invitation stays open. 'none'
  without an invitation, 'not_confirmed' before confirmation. hyperchat_app loses EXECUTE on agency_invitation_redeem
  itself, so nothing redeems an unconfirmed application.
* OD-P2 (trigger agency_affiliation_refused_rejects_application on agency_affiliations): when an affiliation is
  refused (an exact match at redemption, or an admin refusing an ambiguous one), the application it came from is
  rejected if it is still 'submitted' and confirmed, by nobody (reviewed_by NULL), with a fixed reason and an
  application_events 'reject' row. Only that application: an earlier one, an account or a creator is never touched.
  An admin may reopen it (step-up, 0037); the refused affiliation stays refused.

Downgrade refuses while any agency_signup_context row exists; otherwise it drops what this adds and restores
hyperchat_app's EXECUTE on agency_invitation_redeem.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0078"
down_revision = "0077"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"
TABLE = "agency_signup_context"
APP_FUNCTIONS = ("public.agency_signup_context_set(uuid, text, text, text)",
                 "public.agency_signup_context_agency(uuid)",
                 "public.agency_invitation_agency(text, text)",
                 "public.agency_signup_redeem(uuid, text)")
TRIGGER_FUNCTION = "public.agency_affiliation_refused_rejects_application()"
NAMED_FUNCTION = "public.signup_confirm_tokens_agency_named()"  # what a confirmation link named
REDEEM = "public.agency_invitation_redeem(text, uuid, text, text)"
REJECTION_REASON = ("Not eligible through an agency invitation: this applicant already has a HyperChat account or "
                    "application (OD-P2).")


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_0078", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RUNTIME = _load("0074_agency_invoicing.py").RUNTIME
EVERYONE = ", ".join((*RUNTIME, "PUBLIC"))

# The open-invitation rule, shared by the two lookups (0064's redemption refuses the same cases).
_OPEN = ("i.redeemed_at IS NULL AND i.revoked_at IS NULL AND i.expires_at > now() AND g.status = 'active'")


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE public.{TABLE} (
            signup_id uuid PRIMARY KEY REFERENCES public.user_signups(id) ON DELETE CASCADE,
            invitation_token_hash text NOT NULL CHECK (invitation_token_hash ~ '^[0-9a-f]{{64}}$'),
            agreement_version text NOT NULL CHECK (agreement_version ~ '^[A-Za-z0-9._-]{{1,64}}$'),
            agreement_sha256 text NOT NULL CHECK (agreement_sha256 ~ '^[0-9a-f]{{64}}$'),
            created_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute(f"""
        CREATE FUNCTION public.agency_signup_context_set(p_signup uuid, p_token_hash text, p_version text,
                                                         p_sha256 text)
        RETURNS text LANGUAGE plpgsql {DEFINER} AS $$
        BEGIN
            PERFORM 1 FROM public.user_signups WHERE id = p_signup AND email_confirmed_at IS NULL FOR UPDATE;
            IF NOT FOUND THEN
                RETURN 'not_unconfirmed';
            END IF;
            INSERT INTO public.{TABLE} (signup_id, invitation_token_hash, agreement_version, agreement_sha256)
            VALUES (p_signup, p_token_hash, p_version, p_sha256)
            ON CONFLICT (signup_id) DO NOTHING;
            RETURN CASE WHEN FOUND THEN 'set' ELSE 'kept' END;
        END $$
    """)
    op.execute(f"""
        CREATE FUNCTION public.agency_invitation_agency(p_token_hash text, p_email text) RETURNS text
        LANGUAGE sql STABLE {DEFINER} AS $$
            SELECT g.name FROM public.agency_invitations i JOIN public.agencies g ON g.id = i.agency_id
            WHERE i.token_hash = p_token_hash AND {_OPEN}
              AND (p_email IS NULL OR i.email = lower(btrim(p_email)))
        $$
    """)
    op.execute(f"""
        CREATE FUNCTION public.agency_signup_context_agency(p_signup uuid) RETURNS text
        LANGUAGE sql STABLE {DEFINER} AS $$
            SELECT g.name FROM public.{TABLE} c
            JOIN public.user_signups s ON s.id = c.signup_id
            JOIN public.agency_invitations i ON i.token_hash = c.invitation_token_hash
            JOIN public.agencies g ON g.id = i.agency_id
            WHERE c.signup_id = p_signup AND i.email = lower(s.email) AND {_OPEN}
        $$
    """)
    op.execute(f"""
        CREATE FUNCTION public.agency_signup_redeem(p_signup uuid, p_confirm_token_hash text) RETURNS text
        LANGUAGE plpgsql {DEFINER} AS $$
        DECLARE c public.{TABLE}%ROWTYPE; r text;
        BEGIN
            SELECT * INTO c FROM public.{TABLE} WHERE signup_id = p_signup;
            IF NOT FOUND THEN
                RETURN 'none';
            END IF;
            IF NOT EXISTS (SELECT 1 FROM public.user_signups WHERE id = p_signup AND email_confirmed_at IS NOT NULL)
            THEN
                RETURN 'not_confirmed';
            END IF;
            -- consent: only a link whose email named this very invitation accepts it
            IF NOT EXISTS (SELECT 1 FROM public.signup_confirm_tokens t WHERE t.signup_id = p_signup
                           AND t.token_hash = p_confirm_token_hash AND t.agency_invite_hash = c.invitation_token_hash)
            THEN
                RETURN 'not_named';
            END IF;
            SELECT o_result INTO r FROM {REDEEM.replace("(text, uuid, text, text)", "")}(
                c.invitation_token_hash, p_signup, c.agreement_version, c.agreement_sha256);
            RETURN r;
        END $$
    """)
    op.execute(f"""
        CREATE FUNCTION {TRIGGER_FUNCTION} RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
        BEGIN
            IF NEW.state = 'refused' AND (TG_OP = 'INSERT' OR OLD.state <> 'refused') THEN
                UPDATE public.user_signups
                SET review_status = 'rejected', rejection_reason = '{REJECTION_REASON}', reviewed_by = NULL,
                    reviewed_at = now()
                WHERE id = NEW.signup_id AND review_status = 'submitted' AND email_confirmed_at IS NOT NULL;
                IF FOUND THEN
                    INSERT INTO public.application_events (signup_id, action, note)
                    VALUES (NEW.signup_id, 'reject', 'agency invitation: existing creator (OD-P2)');
                END IF;
            END IF;
            RETURN NULL;
        END $$
    """)
    op.execute(f"CREATE TRIGGER agency_affiliation_refused_rejects_application AFTER INSERT OR UPDATE OF state "
               f"ON public.agency_affiliations FOR EACH ROW EXECUTE FUNCTION {TRIGGER_FUNCTION}")
    op.execute("ALTER TABLE public.signup_confirm_tokens ADD COLUMN agency_invite_hash text "
               "CHECK (agency_invite_hash ~ '^[0-9a-f]{64}$')")
    op.execute(f"""
        CREATE FUNCTION {NAMED_FUNCTION} RETURNS trigger LANGUAGE plpgsql {DEFINER} AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                NEW.agency_invite_hash := CASE WHEN public.agency_signup_context_agency(NEW.signup_id) IS NOT NULL
                    THEN (SELECT c.invitation_token_hash FROM public.{TABLE} c WHERE c.signup_id = NEW.signup_id) END;
            ELSIF NEW.agency_invite_hash IS DISTINCT FROM OLD.agency_invite_hash THEN
                RAISE EXCEPTION 'what a confirmation link named never changes' USING ERRCODE = 'insufficient_privilege';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute(f"CREATE TRIGGER signup_confirm_tokens_agency_named BEFORE INSERT OR UPDATE ON "
               f"public.signup_confirm_tokens FOR EACH ROW EXECUTE FUNCTION {NAMED_FUNCTION}")

    op.execute(f"REVOKE ALL ON public.{TABLE} FROM {EVERYONE}")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(APP_FUNCTIONS)}, {TRIGGER_FUNCTION}, {NAMED_FUNCTION} "
               f"FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(APP_FUNCTIONS)} TO hyperchat_app")
    op.execute(f"REVOKE EXECUTE ON FUNCTION {REDEEM} FROM hyperchat_app")
    _self_check()


def _self_check() -> None:
    runtime = ", ".join(f"'{r}'" for r in RUNTIME)
    functions = ", ".join(f"'{f}'" for f in (*APP_FUNCTIONS, TRIGGER_FUNCTION, NAMED_FUNCTION, REDEEM))
    op.execute(f"""
        DO $$
        DECLARE g text; f text; p text;
        BEGIN
            FOREACH g IN ARRAY ARRAY[{runtime}] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER']
                LOOP
                    IF has_table_privilege(g, 'public.{TABLE}', p) THEN
                        RAISE EXCEPTION '0078 stopped: % has % on public.{TABLE} against the design', g, p;
                    END IF;
                END LOOP;
                FOREACH f IN ARRAY ARRAY[{functions}] LOOP
                    IF has_function_privilege(g, f, 'EXECUTE')
                       <> (g = 'hyperchat_app' AND f NOT IN ('{TRIGGER_FUNCTION}', '{NAMED_FUNCTION}', '{REDEEM}'))
                    THEN
                        RAISE EXCEPTION '0078 stopped: % EXECUTE on % against the design', g, f;
                    END IF;
                END LOOP;
            END LOOP;
        END $$
    """)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.{TABLE}) THEN
                RAISE EXCEPTION '0078 downgrade refused: agency-linked applications exist (public.{TABLE}); '
                                'nothing was changed' USING ERRCODE = 'object_in_use';
            END IF;
        END $$
    """)
    op.execute("DROP TRIGGER signup_confirm_tokens_agency_named ON public.signup_confirm_tokens")
    op.execute(f"DROP FUNCTION {NAMED_FUNCTION}")
    op.execute("ALTER TABLE public.signup_confirm_tokens DROP COLUMN agency_invite_hash")
    op.execute("DROP TRIGGER agency_affiliation_refused_rejects_application ON public.agency_affiliations")
    op.execute(f"DROP FUNCTION {TRIGGER_FUNCTION}, {', '.join(APP_FUNCTIONS)}")
    op.execute(f"DROP TABLE public.{TABLE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {REDEEM} TO hyperchat_app")
