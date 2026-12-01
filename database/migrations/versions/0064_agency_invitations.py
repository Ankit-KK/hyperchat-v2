"""Partner Program (agencies) G03 and the email/account half of G04: creator invitations, affiliation records,
existing-creator protection by email and account, and the admin path for ambiguous matches (owner 2026-12-02, PDP
v2.1 CR-07..CR-11; design 04 §2, §3, §6).

Revision ID: 0064  (granted by the coordinator, 2026-12-02)
Revises: 0063

* agency_invitations: an agency owner's invitation for one creator, bound to the creator's email (OD-P6's
  recommendation; the open-link alternative is not built), token SHA-256 only, 14 days, single use, revocable.
  Written only by agency_invitation_create / _revoke (the owner's account, active agency) and by the redemption.
* agency_affiliations: the record a redeemed invitation creates, with the creator's versioned consent (agreement
  version and SHA-256, accepted_at) and the protection outcome. States in this revision:
      needs_admin_review  an ambiguous match: an admin clears it (step-up agency.affiliation.clear) or refuses it
      pending_identity    no email/account match; waits for the KYC identity check (G7), which does not exist yet
      refused             an exact match, or an admin's refusal; the invitation shows the agency "closed"
  There is no 'active' state: no affiliation can take effect until the KYC half (G7) adds it.
* agency_affiliation_events: append-only history (created / cleared / refused), definers only.
* agency_creator_match(email, mobile, youtube, instagram, exclude_signup) (owner only): 'exact' when the address is
  a HyperChat account's, or an earlier creator application's; 'ambiguous' when only a folded form of the address
  (case/Unicode-normalized, dots and +tags of the local part ignored) or the mobile number (last 10 digits), YouTube
  channel or Instagram handle matches an existing account's or application's; else 'none'. Its result is never
  returned to an agency.
* agency_invitation_redeem(token_hash, signup_id, agreement_version, agreement_sha256) (EXECUTE hyperchat_app): the
  atomic redemption for the creator-application flow. It is NOT called by POST /api/v1/public/signups in this
  revision: wiring it in (CR-07) waits for owner decisions OD-P1, P2, P3 and P6.

Downgrade refuses (changing nothing) while any invitation exists.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0064"
down_revision = "0063"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"
EVERYONE = ("hyperchat_app, hyperchat_worker, hyperchat_auth, hyperchat_lifecycle, hyperchat_readonly, "
            "hyperchat_stepup, hyperchat_payrecovery, hyperchat_paymonitor, hyperchat_alertdelivery, PUBLIC")
TABLES = ("agency_affiliation_events", "agency_affiliations", "agency_invitations")
APP_FUNCTIONS = ("public.agency_invitation_create(uuid, text, text, integer)",
                 "public.agency_invitation_revoke(uuid, uuid)",
                 "public.agency_invitation_redeem(text, uuid, text, text)",
                 "public.agency_affiliation_resolve(uuid, uuid, text, text)")
INTERNAL_FUNCTIONS = ("public.agency_email_fold(text)", "public.agency_creator_match(text, text, text, text, uuid)")
INVITATION_PUBLIC = ("id", "agency_id", "email", "created_by", "created_at", "expires_at", "revoked_at",
                     "redeemed_at", "signup_id")


def _previous():
    path = pathlib.Path(__file__).with_name("0063_agency_accounts.py")
    spec = importlib.util.spec_from_file_location("_hyperchat_0063_for_0064", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


OLD_ACTIONS = _previous().ACTIONS
ACTIONS = OLD_ACTIONS + ("agency.affiliation.clear",)  # app.stepup.canonical.ACTIONS


def _action_check(actions, valid: bool = True) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    quoted = ", ".join(f"'{a}'" for a in actions)
    op.execute(f"ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({quoted})){'' if valid else ' NOT VALID'}")


def upgrade() -> None:
    op.execute("""
        CREATE TABLE public.agency_invitations (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            agency_id uuid NOT NULL REFERENCES public.agencies(id) ON DELETE RESTRICT,
            email text NOT NULL CHECK (email = lower(btrim(email)) AND char_length(email) BETWEEN 3 AND 254),
            token_hash text NOT NULL UNIQUE CHECK (token_hash ~ '^[0-9a-f]{64}$'),
            created_by uuid NOT NULL REFERENCES public.agency_accounts(id) ON DELETE RESTRICT,
            created_at timestamptz NOT NULL DEFAULT now(),
            expires_at timestamptz NOT NULL,
            revoked_at timestamptz,
            redeemed_at timestamptz,
            signup_id uuid UNIQUE REFERENCES public.user_signups(id) ON DELETE RESTRICT,
            CHECK ((redeemed_at IS NULL) = (signup_id IS NULL)),
            CHECK (redeemed_at IS NULL OR revoked_at IS NULL),
            CHECK (expires_at > created_at AND expires_at <= created_at + interval '14 days')
        )
    """)
    op.execute("CREATE INDEX agency_invitations_agency_idx ON public.agency_invitations (agency_id, created_at)")
    # One open invitation per agency and address: a repeat is refused, the agency revokes first.
    op.execute("CREATE UNIQUE INDEX agency_invitations_one_open ON public.agency_invitations (agency_id, email) "
               "WHERE redeemed_at IS NULL AND revoked_at IS NULL")
    op.execute("""
        CREATE TABLE public.agency_affiliations (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            agency_id uuid NOT NULL REFERENCES public.agencies(id) ON DELETE RESTRICT,
            invitation_id uuid NOT NULL UNIQUE REFERENCES public.agency_invitations(id) ON DELETE RESTRICT,
            signup_id uuid NOT NULL UNIQUE REFERENCES public.user_signups(id) ON DELETE RESTRICT,
            state text NOT NULL CHECK (state IN ('needs_admin_review', 'pending_identity', 'refused')),
            match_result text NOT NULL CHECK (match_result IN ('none', 'ambiguous', 'exact')),
            agreement_version text NOT NULL CHECK (agreement_version ~ '^[A-Za-z0-9._-]{1,64}$'),
            agreement_sha256 text NOT NULL CHECK (agreement_sha256 ~ '^[0-9a-f]{64}$'),
            accepted_at timestamptz NOT NULL DEFAULT now(),
            created_at timestamptz NOT NULL DEFAULT now(),
            decided_by uuid REFERENCES public.users(id) ON DELETE SET NULL,
            decided_at timestamptz,
            CHECK (match_result <> 'exact' OR state = 'refused'),
            CHECK (match_result <> 'none' OR state <> 'needs_admin_review')
        )
    """)
    op.execute("CREATE INDEX agency_affiliations_state_idx ON public.agency_affiliations (state, created_at)")
    op.execute("""
        CREATE TABLE public.agency_affiliation_events (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            affiliation_id uuid NOT NULL REFERENCES public.agency_affiliations(id) ON DELETE RESTRICT,
            action text NOT NULL CHECK (action IN ('created', 'cleared', 'refused')),
            actor_user_id uuid REFERENCES public.users(id) ON DELETE SET NULL,
            note text CHECK (char_length(note) <= 500),
            created_at timestamptz NOT NULL DEFAULT now()
        )
    """)

    # ── existing-creator protection, email/account half (the KYC half is G7) ─────────────────────────────────────
    op.execute("""
        CREATE FUNCTION public.agency_email_fold(p_email text) RETURNS text LANGUAGE sql IMMUTABLE STRICT
        SET search_path = pg_catalog AS $$
            SELECT CASE WHEN position('@' IN e) = 0 THEN e
                        ELSE replace(split_part(split_part(e, '@', 1), '+', 1), '.', '') || '@' || split_part(e, '@', 2)
                   END
            FROM (SELECT lower(normalize(btrim(p_email), NFKC)) AS e) x
        $$
    """)
    op.execute(f"""
        CREATE FUNCTION public.agency_creator_match(p_email text, p_mobile text, p_youtube text, p_instagram text,
                                                    p_exclude_signup uuid)
        RETURNS text LANGUAGE plpgsql STABLE {DEFINER} AS $$
        DECLARE e text := lower(btrim(p_email)); f text := public.agency_email_fold(p_email);
                m text := right(regexp_replace(coalesce(p_mobile, ''), '[^0-9]', '', 'g'), 10);
                y text := nullif(lower(btrim(coalesce(p_youtube, ''))), '');
                i text := nullif(ltrim(lower(btrim(coalesce(p_instagram, ''))), '@'), '');
        BEGIN
            IF EXISTS (SELECT 1 FROM public.users WHERE lower(email::text) = e)
               OR EXISTS (SELECT 1 FROM public.user_signups WHERE lower(email) = e AND id IS DISTINCT FROM p_exclude_signup)
            THEN
                RETURN 'exact';
            END IF;
            IF EXISTS (SELECT 1 FROM public.users WHERE public.agency_email_fold(email::text) = f)
               OR EXISTS (SELECT 1 FROM public.user_signups s WHERE s.id IS DISTINCT FROM p_exclude_signup AND (
                    public.agency_email_fold(s.email) = f
                    OR (char_length(m) = 10 AND right(regexp_replace(s.mobile_number, '[^0-9]', '', 'g'), 10) = m)
                    OR (y IS NOT NULL AND lower(btrim(s.youtube_channel)) = y)
                    OR (i IS NOT NULL AND ltrim(lower(btrim(s.instagram_handle)), '@') = i)))
            THEN
                RETURN 'ambiguous';
            END IF;
            RETURN 'none';
        END $$
    """)

    # ── invitations ─────────────────────────────────────────────────────────────────────────────────────────────
    op.execute(f"""
        CREATE FUNCTION public.agency_invitation_create(p_account uuid, p_email text, p_token_hash text,
                                                        p_ttl_days integer)
        RETURNS TABLE (o_result text, o_invitation_id uuid, o_expires_at timestamptz)
        LANGUAGE plpgsql {DEFINER} AS $$
        DECLARE acct public.agency_accounts%ROWTYPE; addr text := lower(btrim(p_email)); new_id uuid; exp timestamptz;
        BEGIN
            SELECT a.* INTO acct FROM public.agency_accounts a JOIN public.agencies g ON g.id = a.agency_id
            WHERE a.id = p_account AND a.is_active AND g.status = 'active' FOR SHARE OF g;
            IF NOT FOUND THEN
                RETURN QUERY SELECT 'not_authorized'::text, NULL::uuid, NULL::timestamptz; RETURN;
            END IF;
            IF p_ttl_days IS NULL OR p_ttl_days NOT BETWEEN 1 AND 14 OR addr !~ '^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$'
               OR char_length(addr) > 254 THEN
                RETURN QUERY SELECT 'bad_request'::text, NULL::uuid, NULL::timestamptz; RETURN;
            END IF;
            INSERT INTO public.agency_invitations (agency_id, email, token_hash, created_by, expires_at)
            VALUES (acct.agency_id, addr, p_token_hash, acct.id, now() + make_interval(days => p_ttl_days))
            ON CONFLICT DO NOTHING
            RETURNING id, expires_at INTO new_id, exp;
            IF new_id IS NULL THEN
                RETURN QUERY SELECT 'already_open'::text, NULL::uuid, NULL::timestamptz; RETURN;
            END IF;
            RETURN QUERY SELECT 'created'::text, new_id, exp;
        END $$
    """)
    op.execute(f"""
        CREATE FUNCTION public.agency_invitation_revoke(p_account uuid, p_invitation uuid) RETURNS text
        LANGUAGE plpgsql {DEFINER} AS $$
        BEGIN
            UPDATE public.agency_invitations i SET revoked_at = now()
            FROM public.agency_accounts a
            WHERE a.id = p_account AND a.is_active AND i.agency_id = a.agency_id AND i.id = p_invitation
              AND i.redeemed_at IS NULL AND i.revoked_at IS NULL;
            RETURN CASE WHEN FOUND THEN 'revoked' ELSE 'not_open' END;
        END $$
    """)
    op.execute(f"""
        CREATE FUNCTION public.agency_invitation_redeem(p_token_hash text, p_signup uuid, p_agreement_version text,
                                                        p_agreement_sha256 text)
        RETURNS TABLE (o_result text, o_affiliation_id uuid) LANGUAGE plpgsql {DEFINER} AS $$
        DECLARE inv public.agency_invitations%ROWTYPE; s public.user_signups%ROWTYPE; verdict text; st text;
                aff uuid;
        BEGIN
            -- Lock order: the invitation, then the application (two redemptions of one token serialize here).
            SELECT * INTO inv FROM public.agency_invitations WHERE token_hash = p_token_hash FOR UPDATE;
            IF NOT FOUND OR inv.redeemed_at IS NOT NULL OR inv.revoked_at IS NOT NULL OR inv.expires_at <= now() THEN
                RETURN QUERY SELECT 'bad_token'::text, NULL::uuid; RETURN;
            END IF;
            PERFORM 1 FROM public.agencies WHERE id = inv.agency_id AND status = 'active' FOR SHARE;
            IF NOT FOUND THEN
                RETURN QUERY SELECT 'agency_not_active'::text, NULL::uuid; RETURN;
            END IF;
            SELECT * INTO s FROM public.user_signups WHERE id = p_signup FOR UPDATE;
            IF NOT FOUND OR EXISTS (SELECT 1 FROM public.agency_affiliations WHERE signup_id = s.id) THEN
                RETURN QUERY SELECT 'bad_application'::text, NULL::uuid; RETURN;
            END IF;
            IF lower(s.email) <> inv.email THEN  -- email-bound (OD-P6 recommendation)
                RETURN QUERY SELECT 'email_mismatch'::text, NULL::uuid; RETURN;
            END IF;
            verdict := public.agency_creator_match(s.email, s.mobile_number, s.youtube_channel, s.instagram_handle,
                                                   s.id);
            st := CASE verdict WHEN 'exact' THEN 'refused' WHEN 'ambiguous' THEN 'needs_admin_review'
                               ELSE 'pending_identity' END;
            UPDATE public.agency_invitations SET redeemed_at = now(), signup_id = s.id WHERE id = inv.id;
            INSERT INTO public.agency_affiliations (agency_id, invitation_id, signup_id, state, match_result,
                                                    agreement_version, agreement_sha256)
            VALUES (inv.agency_id, inv.id, s.id, st, verdict, p_agreement_version, p_agreement_sha256)
            RETURNING id INTO aff;
            INSERT INTO public.agency_affiliation_events (affiliation_id, action, note)
            VALUES (aff, 'created', verdict);
            RETURN QUERY SELECT st, aff;
        END $$
    """)

    # ── the admin path for ambiguous matches ───────────────────────────────────────────────────────────────────
    op.execute(f"""
        CREATE FUNCTION public.agency_affiliation_resolve(p_affiliation uuid, p_actor uuid, p_decision text,
                                                          p_note text)
        RETURNS text LANGUAGE plpgsql {DEFINER} AS $$
        DECLARE a public.agency_affiliations%ROWTYPE; note text := nullif(btrim(p_note), '');
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
                RETURN 'not_authorized';
            END IF;
            IF p_decision NOT IN ('clear', 'refuse') OR note IS NULL OR char_length(note) > 500 THEN
                RETURN 'bad_request';
            END IF;
            SELECT * INTO a FROM public.agency_affiliations WHERE id = p_affiliation FOR UPDATE;
            IF NOT FOUND THEN
                RETURN 'not_found';
            ELSIF a.state <> 'needs_admin_review' THEN
                RETURN 'not_reviewable';
            END IF;
            IF p_decision = 'clear' THEN
                PERFORM public.stepup_authorize('agency.affiliation.clear', 'agency-affiliation:' || a.id,
                                                '{{}}'::jsonb, 'agency_affiliations.clear');
            END IF;
            UPDATE public.agency_affiliations
            SET state = CASE p_decision WHEN 'clear' THEN 'pending_identity' ELSE 'refused' END,
                decided_by = p_actor, decided_at = now()
            WHERE id = a.id;
            INSERT INTO public.agency_affiliation_events (affiliation_id, action, actor_user_id, note)
            VALUES (a.id, CASE p_decision WHEN 'clear' THEN 'cleared' ELSE 'refused' END, p_actor, note);
            RETURN CASE p_decision WHEN 'clear' THEN 'cleared' ELSE 'refused' END;
        END $$
    """)
    _action_check(ACTIONS)

    # ── privileges ─────────────────────────────────────────────────────────────────────────────────────────────
    all_tables = ", ".join("public." + t for t in TABLES)
    op.execute(f"REVOKE ALL ON {all_tables} FROM hyperchat_app, hyperchat_worker, hyperchat_readonly")
    for role in ("hyperchat_app", "hyperchat_readonly"):
        op.execute(f"GRANT SELECT ON public.agency_affiliations, public.agency_affiliation_events TO {role}")
        op.execute(f"GRANT SELECT ({', '.join(INVITATION_PUBLIC)}) ON public.agency_invitations TO {role}")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(APP_FUNCTIONS + INTERNAL_FUNCTIONS)} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(APP_FUNCTIONS)} TO hyperchat_app")


def downgrade() -> None:
    op.execute("""
        DO $$
        DECLARE n bigint;
        BEGIN
            SELECT count(*) INTO n FROM public.agency_invitations;
            IF n > 0 THEN
                RAISE EXCEPTION 'downgrade of 0064 stopped: % invitation(s) exist '
                                '(nothing was changed); the operational rollback is a restore', n;
            END IF;
        END $$
    """)
    _action_check(OLD_ACTIONS, valid=False)
    for fn in APP_FUNCTIONS + ("public.agency_creator_match(text, text, text, text, uuid)",
                               "public.agency_email_fold(text)"):
        op.execute(f"DROP FUNCTION {fn}")
    for table in TABLES:
        op.execute(f"DROP TABLE public.{table}")
