"""Partner Program (agencies) G01: public agency applications, admin approval and rejection (owner 2026-12-02,
PDP v2.1 with CR-07..CR-11; design D:\\tmp\\hyperchat-phase0-payments-partners\\04 §1, §6).

Revision ID: 0062  (granted by the coordinator, 2026-12-02)
Revises: 0061

"Partner" and /api/v1/partner/* already mean the ClipWave API (0003's partner_signups, partner_api_keys); nothing here
touches them. The programme is "agency" everywhere.

* agency_applications: the public form's rows (POST /api/v1/public/agency-applications). The applicant's fields and
  the accepted terms (version and SHA-256 of the text shown) are the only columns hyperchat_app may insert; the
  review columns are written only by the two definers below. One open or approved application per contact email
  (a partial UNIQUE index): a repeat gets the same generic answer and stores nothing. A rejected applicant may apply
  again; that is a new row and the rejected one keeps its history.
* agencies: one per approved application (agency_applications.agency_id, UNIQUE, RESTRICT). Status active |
  suspended | closed; this revision only creates active agencies. No money, rate or payout column exists.
* agency_application_events: append-only review history (approve / reject), written only by the definers; the
  runtime roles may read it, never insert, update or delete.
* agency_application_approve(application, actor) (SECURITY DEFINER, EXECUTE hyperchat_app only): an active admin, the
  application locked, then the step-up action agency.application.approve on target agency-application:<id> with the
  params {email, organization_name} as stored, claimed at this write (the action CHECK is widened as 0041 did), then
  the agency, the approval and its event in the caller's transaction. Approval never grants payout or rate rights.
* agency_application_reject(application, actor, reason): an active admin and a reason; no step-up (a rejection grants
  nothing, as for creator applications).

Downgrade refuses (changing nothing) while any agency application exists.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0062"
down_revision = "0061"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"
EVERYONE = ("hyperchat_app, hyperchat_worker, hyperchat_auth, hyperchat_lifecycle, hyperchat_readonly, "
            "hyperchat_stepup, hyperchat_payrecovery, hyperchat_paymonitor, hyperchat_alertdelivery, PUBLIC")
TABLES = ("agency_application_events", "agency_applications", "agencies")
FUNCTIONS = ("public.agency_application_approve(uuid, uuid)", "public.agency_application_reject(uuid, uuid, text)")
ORG_TYPES = ("agency", "esports_organization", "talent_manager", "creator_network", "other")
APPLICANT_COLUMNS = ("organization_name", "organization_type", "country_code", "representative_name",
                     "contact_email", "website", "social_links", "description", "terms_version", "terms_sha256")


def _m0041():
    path = pathlib.Path(__file__).with_name("0041_kyc_pan_evidence.py")
    spec = importlib.util.spec_from_file_location("_hyperchat_0041_for_0062", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


OLD_ACTIONS = _m0041().ACTIONS
ACTIONS = OLD_ACTIONS + ("agency.application.approve",)  # app.stepup.canonical.ACTIONS


def _action_check(actions, valid: bool = True) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    quoted = ", ".join(f"'{a}'" for a in actions)
    op.execute(f"ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({quoted})){'' if valid else ' NOT VALID'}")


def _text(column: str, low: int, high: int) -> str:
    return f"CHECK (char_length(btrim({column})) BETWEEN {low} AND {high} AND {column} = btrim({column}))"


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE public.agencies (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            name text NOT NULL {_text('name', 1, 200)},
            country_code text NOT NULL CHECK (country_code ~ '^[A-Z]{{2}}$'),
            status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended', 'closed')),
            created_at timestamptz NOT NULL DEFAULT now(),
            created_by uuid REFERENCES public.users(id) ON DELETE SET NULL
        )
    """)
    types = ", ".join(f"'{t}'" for t in ORG_TYPES)
    op.execute(f"""
        CREATE TABLE public.agency_applications (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            organization_name text NOT NULL {_text('organization_name', 1, 200)},
            organization_type text NOT NULL CHECK (organization_type IN ({types})),
            country_code text NOT NULL CHECK (country_code ~ '^[A-Z]{{2}}$'),
            representative_name text NOT NULL {_text('representative_name', 1, 200)},
            contact_email text NOT NULL CHECK (contact_email = lower(btrim(contact_email))
                                               AND char_length(contact_email) BETWEEN 3 AND 254
                                               AND contact_email ~ '^[^@\\s]+@[^@\\s]+$'),
            website text CHECK (website ~ '^https://[^\\s]+$' AND char_length(website) <= 300),
            social_links text[] NOT NULL DEFAULT '{{}}' CHECK (cardinality(social_links) <= 5
                AND array_position(social_links, NULL) IS NULL),
            description text NOT NULL {_text('description', 1, 2000)},
            terms_version text NOT NULL CHECK (terms_version ~ '^[A-Za-z0-9._-]{{1,64}}$'),
            terms_sha256 text NOT NULL CHECK (terms_sha256 ~ '^[0-9a-f]{{64}}$'),
            terms_accepted_at timestamptz NOT NULL DEFAULT now(),
            created_at timestamptz NOT NULL DEFAULT now(),
            review_status text NOT NULL DEFAULT 'submitted' CHECK (review_status IN ('submitted', 'approved',
                                                                                     'rejected')),
            reviewed_by uuid REFERENCES public.users(id) ON DELETE SET NULL,
            reviewed_at timestamptz,
            rejection_reason text CHECK (char_length(rejection_reason) BETWEEN 1 AND 500),
            agency_id uuid UNIQUE REFERENCES public.agencies(id) ON DELETE RESTRICT,
            CONSTRAINT agency_applications_approved_has_agency CHECK ((review_status = 'approved') = (agency_id IS NOT NULL)),
            CONSTRAINT agency_applications_rejected_has_reason
                CHECK ((review_status = 'rejected') = (rejection_reason IS NOT NULL)),
            CONSTRAINT agency_applications_reviewed_when_decided
                CHECK ((review_status = 'submitted') = (reviewed_at IS NULL))
        )
    """)
    # One open or approved application per address; a rejected one may apply again (a new row).
    op.execute("CREATE UNIQUE INDEX agency_applications_one_live ON public.agency_applications (contact_email) "
               "WHERE review_status IN ('submitted', 'approved')")
    op.execute("CREATE INDEX agency_applications_review_idx ON public.agency_applications (review_status, created_at)")
    op.execute("""
        CREATE TABLE public.agency_application_events (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            application_id uuid NOT NULL REFERENCES public.agency_applications(id) ON DELETE RESTRICT,
            action text NOT NULL CHECK (action IN ('approve', 'reject')),
            actor_user_id uuid REFERENCES public.users(id) ON DELETE SET NULL,
            note text CHECK (char_length(note) <= 500),
            agency_id uuid REFERENCES public.agencies(id) ON DELETE RESTRICT,
            created_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX agency_application_events_app_idx "
               "ON public.agency_application_events (application_id, created_at)")

    op.execute(f"""
        CREATE FUNCTION public.agency_application_approve(p_application uuid, p_actor uuid)
        RETURNS TABLE (o_result text, o_agency_id uuid) LANGUAGE plpgsql {DEFINER} AS $$
        DECLARE a public.agency_applications%ROWTYPE; new_id uuid;
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
                RETURN QUERY SELECT 'not_authorized'::text, NULL::uuid; RETURN;
            END IF;
            SELECT * INTO a FROM public.agency_applications WHERE id = p_application FOR UPDATE;
            IF NOT FOUND THEN
                RETURN QUERY SELECT 'not_found'::text, NULL::uuid; RETURN;
            ELSIF a.review_status = 'approved' THEN
                RETURN QUERY SELECT 'already_approved'::text, a.agency_id; RETURN;
            ELSIF a.review_status <> 'submitted' THEN
                RETURN QUERY SELECT 'not_reviewable'::text, NULL::uuid; RETURN;
            END IF;
            PERFORM public.stepup_authorize('agency.application.approve', 'agency-application:' || a.id,
                jsonb_build_object('email', a.contact_email, 'organization_name', a.organization_name),
                'agency_applications.approve');
            INSERT INTO public.agencies (name, country_code, created_by)
            VALUES (a.organization_name, a.country_code, p_actor) RETURNING id INTO new_id;
            UPDATE public.agency_applications SET review_status = 'approved', reviewed_by = p_actor,
                reviewed_at = now(), agency_id = new_id
            WHERE id = a.id;
            INSERT INTO public.agency_application_events (application_id, action, actor_user_id, agency_id)
            VALUES (a.id, 'approve', p_actor, new_id);
            RETURN QUERY SELECT 'approved'::text, new_id;
        END $$
    """)
    op.execute(f"""
        CREATE FUNCTION public.agency_application_reject(p_application uuid, p_actor uuid, p_reason text)
        RETURNS text LANGUAGE plpgsql {DEFINER} AS $$
        DECLARE a public.agency_applications%ROWTYPE; reason text := btrim(p_reason);
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
                RETURN 'not_authorized';
            END IF;
            IF nullif(reason, '') IS NULL OR char_length(reason) > 500 THEN
                RETURN 'reason_required';
            END IF;
            SELECT * INTO a FROM public.agency_applications WHERE id = p_application FOR UPDATE;
            IF NOT FOUND THEN
                RETURN 'not_found';
            ELSIF a.review_status <> 'submitted' THEN
                RETURN 'not_reviewable';
            END IF;
            UPDATE public.agency_applications SET review_status = 'rejected', rejection_reason = reason,
                reviewed_by = p_actor, reviewed_at = now()
            WHERE id = a.id;
            INSERT INTO public.agency_application_events (application_id, action, actor_user_id, note)
            VALUES (a.id, 'reject', p_actor, reason);
            RETURN 'rejected';
        END $$
    """)
    _action_check(ACTIONS)

    # ── privileges: 0007's default privileges gave app and worker full DML on the new tables; take it back ──────
    op.execute(f"REVOKE ALL ON {', '.join('public.' + t for t in TABLES)} FROM hyperchat_app, hyperchat_worker")
    op.execute(f"GRANT SELECT ON {', '.join('public.' + t for t in TABLES)} TO hyperchat_app")
    op.execute(f"GRANT INSERT ({', '.join(APPLICANT_COLUMNS)}) ON public.agency_applications TO hyperchat_app")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(FUNCTIONS)} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(FUNCTIONS)} TO hyperchat_app")


def downgrade() -> None:
    op.execute("""
        DO $$
        DECLARE n bigint;
        BEGIN
            SELECT count(*) INTO n FROM public.agency_applications;
            IF n > 0 THEN
                RAISE EXCEPTION 'downgrade of 0062 stopped: % agency application(s) exist '
                                '(nothing was changed); the operational rollback is a restore', n;
            END IF;
        END $$
    """)
    _action_check(OLD_ACTIONS, valid=False)  # challenges already issued for the action stay as audit history
    for fn in FUNCTIONS:
        op.execute(f"DROP FUNCTION {fn}")
    for table in TABLES:
        op.execute(f"DROP TABLE public.{table}")
