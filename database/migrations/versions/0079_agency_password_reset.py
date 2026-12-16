"""Partner Program: agency owner password reset (reserved 0079, owner approval 2026-12-05: "Complete the remaining
Partner Program implementation"; OD-P3 separate accounts and permission boundaries).

Revision ID: 0079  (0079, final number at PR time)
Revises: 0078  (agency signups wiring, #287)

The same standards as the creator reset (migration 0001 password_reset_tokens, app.auth.service), on the agency
identity domain only: nothing here reads or writes users, sessions or password_reset_tokens, and the creator reset
never reaches these rows.

* agency_password_reset_tokens: SHA-256 of the link token only; one hour by default (the TTL is bounded 5-120
  minutes); single use. Closed to every runtime role: written and redeemed only through the two definers below.
* agency_password_reset_issue(email, token_hash, ttl_minutes) (hyperchat_auth): under the account row lock, for an
  active account whose agency is not closed and whose address is still `email`, burns every open link of the account
  and records the new one ('issued'); otherwise writes nothing ('refused'). The caller answers the same either way.
* agency_password_reset_redeem(token_hash, password_hash) (hyperchat_auth): in one transaction, account row first
  (then the agency, FOR SHARE, as a sign-in), re-checks the account is active and its agency not closed, spends the
  unused, unexpired link, sets the password, burns every other open link and revokes every live agency session of
  the account. Returns ('reset', account, sessions revoked) or ('bad_token', NULL, 0) with nothing written.

Downgrade refuses while any reset link exists; otherwise it drops what this adds.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0079"
down_revision = "0078"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"
TABLE = "agency_password_reset_tokens"
ISSUE = "public.agency_password_reset_issue(text, text, integer)"
REDEEM = "public.agency_password_reset_redeem(text, text)"


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_0079", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RUNTIME = (*_load("0074_agency_invoicing.py").RUNTIME, "hyperchat_invoice_scan")  # 0077 added the scanner role
EVERYONE = ", ".join((*RUNTIME, "PUBLIC"))

ISSUE_SQL = f"""
        CREATE FUNCTION {ISSUE.replace("(text, text, integer)", "")}(p_email text, p_token_hash text,
                                                                     p_ttl_minutes integer)
        RETURNS text LANGUAGE plpgsql {DEFINER} AS $$
        DECLARE acct uuid;
        BEGIN
            IF p_ttl_minutes IS NULL OR p_ttl_minutes NOT BETWEEN 5 AND 120 THEN
                RETURN 'refused';
            END IF;
            SELECT a.id INTO acct FROM public.agency_accounts a
            WHERE a.email = lower(btrim(p_email)) AND a.is_active FOR UPDATE;
            IF NOT FOUND OR NOT EXISTS (SELECT 1 FROM public.agency_accounts a JOIN public.agencies g
                                        ON g.id = a.agency_id WHERE a.id = acct AND g.status <> 'closed') THEN
                RETURN 'refused';
            END IF;
            UPDATE public.{TABLE} SET used_at = now() WHERE account_id = acct AND used_at IS NULL;
            INSERT INTO public.{TABLE} (account_id, token_hash, expires_at)
            VALUES (acct, p_token_hash, now() + make_interval(mins => p_ttl_minutes));
            RETURN 'issued';
        END $$
    """

REDEEM_SQL = f"""
        CREATE FUNCTION {REDEEM.replace("(text, text)", "")}(p_token_hash text, p_password_hash text)
        RETURNS TABLE (o_result text, o_account_id uuid, o_revoked integer) LANGUAGE plpgsql {DEFINER} AS $$
        DECLARE acct uuid; n integer;
        BEGIN
            SELECT account_id INTO acct FROM public.{TABLE} WHERE token_hash = p_token_hash;
            IF NOT FOUND THEN
                RETURN QUERY SELECT 'bad_token'::text, NULL::uuid, 0; RETURN;
            END IF;
            -- the account first, then its agency (a sign-in's order); a closure in progress is waited for
            PERFORM 1 FROM public.agency_accounts WHERE id = acct AND is_active FOR UPDATE;
            IF NOT FOUND THEN
                RETURN QUERY SELECT 'bad_token'::text, NULL::uuid, 0; RETURN;
            END IF;
            PERFORM 1 FROM public.agency_accounts a JOIN public.agencies g ON g.id = a.agency_id
            WHERE a.id = acct AND g.status <> 'closed' FOR SHARE OF g;
            IF NOT FOUND THEN
                RETURN QUERY SELECT 'bad_token'::text, NULL::uuid, 0; RETURN;
            END IF;
            UPDATE public.{TABLE} SET used_at = now()
            WHERE token_hash = p_token_hash AND account_id = acct AND used_at IS NULL AND expires_at > now();
            IF NOT FOUND THEN  -- used, burned by a newer link or a completed reset, or expired
                RETURN QUERY SELECT 'bad_token'::text, NULL::uuid, 0; RETURN;
            END IF;
            UPDATE public.agency_accounts SET password_hash = p_password_hash, password_changed_at = now()
            WHERE id = acct;
            UPDATE public.{TABLE} SET used_at = now() WHERE account_id = acct AND used_at IS NULL;
            UPDATE public.agency_sessions SET revoked_at = now() WHERE account_id = acct AND revoked_at IS NULL;
            GET DIAGNOSTICS n = ROW_COUNT;
            RETURN QUERY SELECT 'reset'::text, acct, n;
        END $$
    """


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE public.{TABLE} (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            account_id uuid NOT NULL REFERENCES public.agency_accounts(id) ON DELETE CASCADE,
            token_hash text NOT NULL UNIQUE CHECK (token_hash ~ '^[0-9a-f]{{64}}$'),
            created_at timestamptz NOT NULL DEFAULT now(),
            expires_at timestamptz NOT NULL,
            used_at timestamptz,
            CHECK (expires_at > created_at AND expires_at <= created_at + interval '2 hours')
        )
    """)
    op.execute(f"CREATE INDEX {TABLE}_open_idx ON public.{TABLE} (account_id) WHERE used_at IS NULL")
    op.execute(ISSUE_SQL)
    op.execute(REDEEM_SQL)

    # 0007's default privileges gave app and worker full DML on the new table; take it back, as 0063 does
    op.execute(f"REVOKE ALL ON public.{TABLE} FROM {EVERYONE}")
    op.execute(f"REVOKE ALL ON FUNCTION {ISSUE}, {REDEEM} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {ISSUE}, {REDEEM} TO hyperchat_auth")
    _self_check()


def _self_check() -> None:
    runtime = ", ".join(f"'{r}'" for r in RUNTIME)
    op.execute(f"""
        DO $$
        DECLARE g text; f text; p text;
        BEGIN
            FOREACH g IN ARRAY ARRAY[{runtime}] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER']
                LOOP
                    IF has_table_privilege(g, 'public.{TABLE}', p) THEN
                        RAISE EXCEPTION '0079 stopped: % has % on public.{TABLE} against the design', g, p;
                    END IF;
                END LOOP;
                FOREACH f IN ARRAY ARRAY['{ISSUE}', '{REDEEM}'] LOOP
                    IF has_function_privilege(g, f, 'EXECUTE') <> (g = 'hyperchat_auth') THEN
                        RAISE EXCEPTION '0079 stopped: % EXECUTE on % against the design', g, f;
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
                RAISE EXCEPTION '0079 downgrade refused: agency password reset links exist (public.{TABLE}); '
                                'nothing was changed' USING ERRCODE = 'object_in_use';
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {ISSUE}, {REDEEM}")
    op.execute(f"DROP TABLE public.{TABLE}")
