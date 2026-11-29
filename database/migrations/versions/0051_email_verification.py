"""Email verification (owner decisions 2026-11-29): confirmed creator applications, verified accounts.

Applications (POST /api/v1/public/signups stays anonymous):
* user_signups.email_confirmed_at: NULL until the applicant opens the single-use link (1 hour) the form sends. Rows
  that exist now (the old flow, and legacy imports) are backfilled with their created_at. The column defaults to
  now(): only the public form (the one unauthenticated writer) inserts NULL, explicitly.
* CHECK user_signups_reviewed_only_when_confirmed: an application leaves 'submitted' only once confirmed, so an
  unconfirmed one can never be approved, rejected or invited, by an admin, by the auto-invite loop (Stage 2A) or by
  onboarding_issue_invite (0038), whatever the caller. The admin queue and the auto-invite pick also hide them.
* signup_confirm_tokens: sha256 of the link token, single use, 1 hour; a newer one burns the older ones. The daily
  cleanup deletes unconfirmed applications 7 days after they were submitted (their tokens go with them).

Accounts:
* users.email_verified_via: how email_verified_at was proven (link | google | invite | password_reset | bootstrap);
  NULL for rows verified before this migration and for unverified ones. Set only together with email_verified_at.
* user_email_tokens: sha256 of the link token, single use, 1 hour, burned by a newer one and by an email change.
  Written by hyperchat_auth. As for password_reset_tokens (0024), a guard refuses the runtime roles
  (hyperchat_app, hyperchat_worker) everything but burning (used_at NULL -> now) and deleting, so their credentials
  alone cannot mint a link that verifies an address.

No PAY-15 function, trigger or ACL changes. Downgrade refuses while an unconfirmed application exists (without the
column it would look like a confirmed one and reach the admin queue); otherwise it drops what this adds.
"""

from alembic import op

revision = "0051"
down_revision = "0050"
branch_labels = None
depends_on = None

VIA = "('link', 'google', 'invite', 'password_reset', 'bootstrap')"
RUNTIME = "('hyperchat_app', 'hyperchat_worker')"


def upgrade() -> None:
    op.execute(f"""
        ALTER TABLE public.users
            ADD COLUMN email_verified_via text,
            ADD CONSTRAINT users_email_verified_via_check CHECK (email_verified_via IS NULL OR email_verified_via IN {VIA}),
            ADD CONSTRAINT users_email_verified_via_needs_time CHECK (email_verified_via IS NULL OR email_verified_at IS NOT NULL)
    """)
    op.execute("""
        CREATE TABLE public.user_email_tokens (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
            token_hash text NOT NULL UNIQUE CHECK (token_hash ~ '^[0-9a-f]{64}$'),
            expires_at timestamptz NOT NULL,
            used_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX user_email_tokens_user_idx ON public.user_email_tokens (user_id)")
    op.execute(f"""
        CREATE FUNCTION public.auth_guard_user_email_tokens() RETURNS trigger LANGUAGE plpgsql
        SET search_path = pg_catalog, public AS $$
        BEGIN
            IF current_user NOT IN {RUNTIME} THEN
                RETURN NEW;
            END IF;
            IF TG_OP = 'INSERT' OR OLD.used_at IS NOT NULL OR NEW.used_at IS NULL
               OR (to_jsonb(NEW) - 'used_at') <> (to_jsonb(OLD) - 'used_at') THEN
                RAISE EXCEPTION 'email verification links are created only by the authentication role'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("REVOKE ALL ON FUNCTION public.auth_guard_user_email_tokens() FROM PUBLIC")
    op.execute("CREATE TRIGGER auth_guard_user_email_tokens BEFORE INSERT OR UPDATE ON public.user_email_tokens "
               "FOR EACH ROW EXECUTE FUNCTION public.auth_guard_user_email_tokens()")
    op.execute("GRANT SELECT, INSERT, UPDATE ON public.user_email_tokens TO hyperchat_auth")

    op.execute("ALTER TABLE public.user_signups ADD COLUMN email_confirmed_at timestamptz")
    op.execute("UPDATE public.user_signups SET email_confirmed_at = created_at WHERE email_confirmed_at IS NULL")
    # Any other writer (an operator, fixtures, the legacy import) inserts a confirmed row; the public form, the only
    # unauthenticated writer, stores NULL explicitly (app.public.signups.SignupRepository.add).
    op.execute("ALTER TABLE public.user_signups ALTER COLUMN email_confirmed_at SET DEFAULT now()")
    op.execute("""
        ALTER TABLE public.user_signups ADD CONSTRAINT user_signups_reviewed_only_when_confirmed
            CHECK (review_status = 'submitted' OR email_confirmed_at IS NOT NULL)
    """)
    op.execute("""
        CREATE TABLE public.signup_confirm_tokens (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            signup_id uuid NOT NULL REFERENCES public.user_signups(id) ON DELETE CASCADE,
            token_hash text NOT NULL UNIQUE CHECK (token_hash ~ '^[0-9a-f]{64}$'),
            expires_at timestamptz NOT NULL,
            used_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX signup_confirm_tokens_signup_idx ON public.signup_confirm_tokens (signup_id)")
    op.execute("CREATE INDEX user_signups_unconfirmed_idx ON public.user_signups (created_at) "
               "WHERE email_confirmed_at IS NULL")


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.user_signups WHERE email_confirmed_at IS NULL) THEN
                RAISE EXCEPTION '0051 downgrade refused: unconfirmed applications exist (they would reach the admin queue)';
            END IF;
        END $$
    """)
    op.execute("DROP TABLE public.signup_confirm_tokens")
    op.execute("ALTER TABLE public.user_signups DROP CONSTRAINT user_signups_reviewed_only_when_confirmed")
    op.execute("DROP INDEX public.user_signups_unconfirmed_idx")
    op.execute("ALTER TABLE public.user_signups DROP COLUMN email_confirmed_at")
    op.execute("DROP TABLE public.user_email_tokens")
    op.execute("DROP FUNCTION public.auth_guard_user_email_tokens()")
    op.execute("ALTER TABLE public.users DROP CONSTRAINT users_email_verified_via_needs_time, "
               "DROP CONSTRAINT users_email_verified_via_check, DROP COLUMN email_verified_via")
