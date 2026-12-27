-- Cluster-level roles for HyperChat. Run once per cluster as the postgres superuser:
--   sudo -u postgres psql -p <port> -v ON_ERROR_STOP=1 -f roles.sql
-- Idempotent. No passwords: every login role authenticates with peer over the Unix socket
-- (see pg_ident.conf). Database objects are owned by hyperchat_owner (NOLOGIN).

DO $$
DECLARE
  r record;
BEGIN
  FOR r IN SELECT * FROM (VALUES
      ('hyperchat_owner',    false),
      ('hyperchat_migrator', true),
      ('hyperchat_app',      true),
      ('hyperchat_worker',   true),
      ('hyperchat_readonly', true),
      ('hyperchat_lifecycle', true),
      ('hyperchat_auth',     true),
      ('hyperchat_stepup',   true),
      ('hyperchat_payrecovery', true),
      ('hyperchat_paymonitor', true),
      ('hyperchat_alertdelivery', true),
      ('hyperchat_rates', true),
      ('hyperchat_invoice_scan', true),
      ('hyperchat_ledger', false),
      ('hyperchat_ledger_poster', true),
      ('hyperchat_settle', true),
      ('hyperchat_history', false)) AS t(name, can_login)
  LOOP
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r.name) THEN
      EXECUTE format('CREATE ROLE %I %s NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS',
                     r.name, CASE WHEN r.can_login THEN 'LOGIN' ELSE 'NOLOGIN' END);
    END IF;
  END LOOP;
END $$;

-- The migrator may act as the owner (Alembic runs "SET ROLE hyperchat_owner"); nothing else may.
-- NOINHERIT first: on PostgreSQL 16+ a membership grant records the inherit option at grant time.
ALTER ROLE hyperchat_migrator NOINHERIT;
GRANT hyperchat_owner TO hyperchat_migrator;

-- Connection budget (gate P-12, docs/operations/request-limits.md): each limit holds the old and the new processes at the
-- same time during a deployment. Checked by backend/tests/security/test_request_limits.py.
ALTER ROLE hyperchat_app      CONNECTION LIMIT 40;
ALTER ROLE hyperchat_worker   CONNECTION LIMIT 2;
ALTER ROLE hyperchat_readonly CONNECTION LIMIT 5;
ALTER ROLE hyperchat_lifecycle CONNECTION LIMIT 8;
ALTER ROLE hyperchat_lifecycle SET statement_timeout = '15s';
ALTER ROLE hyperchat_auth CONNECTION LIMIT 16;
ALTER ROLE hyperchat_auth SET statement_timeout = '15s';
ALTER ROLE hyperchat_stepup CONNECTION LIMIT 5;
ALTER ROLE hyperchat_stepup SET statement_timeout = '5s';
ALTER ROLE hyperchat_readonly SET default_transaction_read_only = on;
-- Payment recovery (migration 0053, SEC-04): one operator session at a time, mapped only from root (pg_ident.conf),
-- never a member of any role and no role a member of it; EXECUTE on public.payment_recover_captured only.
ALTER ROLE hyperchat_payrecovery NOINHERIT CONNECTION LIMIT 1;
ALTER ROLE hyperchat_payrecovery SET statement_timeout = '30s';
ALTER ROLE hyperchat_payrecovery SET lock_timeout = '5s';
ALTER ROLE hyperchat_payrecovery SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE hyperchat_app      SET statement_timeout = '15s';
ALTER ROLE hyperchat_worker   SET statement_timeout = '5min';
-- Migration 0054: two narrow roles with no memberships in either direction (NOINHERIT keeps it that way).
ALTER ROLE hyperchat_paymonitor NOINHERIT CONNECTION LIMIT 2;
ALTER ROLE hyperchat_paymonitor SET statement_timeout = '30s';
ALTER ROLE hyperchat_alertdelivery NOINHERIT CONNECTION LIMIT 2;
ALTER ROLE hyperchat_alertdelivery SET statement_timeout = '30s';
-- F-1 (exchange-rate writer): the daily ECB fetch under its own role; no memberships in either direction.
ALTER ROLE hyperchat_rates NOINHERIT CONNECTION LIMIT 2;
ALTER ROLE hyperchat_rates SET statement_timeout = '30s';
-- Migration 0077 (D2): the agency invoice PDF scanner under its own role; no memberships in either direction.
ALTER ROLE hyperchat_invoice_scan NOINHERIT CONNECTION LIMIT 2;
ALTER ROLE hyperchat_invoice_scan SET statement_timeout = '30s';
-- Shared ledger L1 (shadow): NOLOGIN until a ledger process is deployed (then LOGIN, its own OS user and pg_ident).
-- EXECUTE on the two ledger writers only, no table access, no memberships in either direction.
ALTER ROLE hyperchat_ledger NOINHERIT NOLOGIN;
-- The ledger poster (migration 0087): the process that calls the ledger's pending walkers, one session at a time, its own
-- OS user (pg_ident.conf); EXECUTE on ledger_post_pending and agency_commission_post_pending only, no table access.
ALTER ROLE hyperchat_ledger_poster NOINHERIT CONNECTION LIMIT 1;
ALTER ROLE hyperchat_ledger_poster SET statement_timeout = '60s';
-- A5 (migration 0099): the read-only settlement sync under its own role; one connection, no memberships in either
-- direction, EXECUTE on its five writers only (no table access).
ALTER ROLE hyperchat_settle NOINHERIT CONNECTION LIMIT 1;
ALTER ROLE hyperchat_settle SET statement_timeout = '60s';
ALTER ROLE hyperchat_settle SET lock_timeout = '10s';
ALTER ROLE hyperchat_settle SET idle_in_transaction_session_timeout = '60s';
-- The administrators' history reader (migration 0114, owner decision Q-87): owns one function and may SELECT only the
-- columns that function reads. Nothing logs in as it. Its one member is hyperchat_owner (INHERIT FALSE, SET TRUE, no
-- ADMIN), so that a migration can create the function as it; the grant is in the re-assert block below. The payment
-- verifier refuses this membership below 0114: deploy/README.md has the order of this file, the migration and the check.
ALTER ROLE hyperchat_history NOINHERIT NOLOGIN;

COMMENT ON ROLE hyperchat_owner    IS 'Owns all HyperChat schema objects. NOLOGIN.';
COMMENT ON ROLE hyperchat_migrator IS 'Runs Alembic migrations (SET ROLE hyperchat_owner).';
COMMENT ON ROLE hyperchat_app      IS 'FastAPI runtime: DML only.';
COMMENT ON ROLE hyperchat_worker   IS 'Background worker runtime: DML only.';
COMMENT ON ROLE hyperchat_readonly IS 'Read-only reporting and verification.';
COMMENT ON ROLE hyperchat_auth IS 'Authentication flows only: sign-in, sessions, password change / reset, invites, identities, admin user management (migration 0024).';
COMMENT ON ROLE hyperchat_lifecycle IS 'Creator lifecycle and onboarding transitions only (EXECUTE on kyc_change_creator_status and onboarding_issue_invite; no table access).';
COMMENT ON ROLE hyperchat_payrecovery IS 'Single-operator payment recovery only (migration 0053, SEC-04): EXECUTE on payment_recover_captured, no table access. Mapped only from root.';
COMMENT ON ROLE hyperchat_paymonitor IS 'SEC-06 captured-but-unfinalized monitor (migration 0054): SELECT on non-PII donations columns, EXECUTE on payment_monitor_alert and payment_monitor_heartbeat only. Mapped only to its own OS user.';
COMMENT ON ROLE hyperchat_alertdelivery IS 'Operator alert delivery to Discord (migration 0054): EXECUTE on system_alert_claim and system_alert_delivered only. Mapped only to its own OS user.';
COMMENT ON ROLE hyperchat_ledger IS 'Shared earnings ledger poster (shadow, Razorpay only): EXECUTE on ledger_post_donation, ledger_post_pending, agency_commission_post and agency_commission_post_pending only (0073), no table access. NOLOGIN: nothing logs in as it in shadow mode.';
COMMENT ON ROLE hyperchat_stepup IS 'Step-up (passkey) verifier only: records verified WebAuthn ceremonies, challenges, grants and session assurance (migration 0025). Mapped only to its own OS user.';
COMMENT ON ROLE hyperchat_rates IS 'Exchange-rate writer (F-1, migration 0065): EXECUTE on exchange_rates_record, exchange_rates_report_failure and exchange_rates_check_stale, SELECT on exchange_rates; no table write and no alert writer. Mapped only to its own OS user.';
COMMENT ON ROLE hyperchat_settle IS 'Automated settlement sync (A5, migration 0099): EXECUTE on ledger_settlement_sync_start, _apply, _report, _finish and _check_stale only; no table access, no receipt writer. Never initiates a payment, refund, settlement or transfer. Mapped only to its own OS user.';
COMMENT ON ROLE hyperchat_history IS 'Reader of the administrators'' history (migration 0114, Q-87): owns admin_closed_history, SELECT on the columns it reads, no write. NOLOGIN; only hyperchat_owner may SET ROLE to it.';
COMMENT ON ROLE hyperchat_invoice_scan IS 'Agency invoice PDF scanner (owner decision D2, migration 0077): EXECUTE on agency_invoice_scan_next and agency_invoice_scan_result only; no table access. Mapped only to its own OS user.';
COMMENT ON ROLE hyperchat_ledger_poster IS 'Shadow ledger poster (migration 0087): EXECUTE on ledger_post_pending and agency_commission_post_pending only, no table access, no memberships. Mapped only to its own OS user.';

-- Re-assert (Strix run 13): every run puts each role's attributes back as designed and revokes any membership that
-- touches a HyperChat role in either direction, except the two designed ones: hyperchat_owner -> hyperchat_migrator and
-- (16+) hyperchat_history -> hyperchat_owner, both INHERIT FALSE, SET TRUE, no ADMIN. One row per role of the list
-- above (tests/test_deploy_isolation.py keeps them equal). Each revoke is a NOTICE; a membership still present afterwards is an error. deploy/postgres/roles_audit.sh runs this file in a
-- rolled-back transaction and reports what it would change.
DO $$
DECLARE
  r record;
  m record;
  pg16 constant boolean := current_setting('server_version_num')::int >= 160000;
  hc text[];
  -- 'role>member'. Before 16 a membership has no INHERIT FALSE of its own, so the second one is not granted there.
  designed constant text[] := ARRAY['hyperchat_owner>hyperchat_migrator']
      || CASE WHEN pg16 THEN ARRAY['hyperchat_history>hyperchat_owner'] ELSE '{}' END;
  d text;
BEGIN
  FOR r IN SELECT * FROM (VALUES
      ('hyperchat_owner',         'NOLOGIN', 'INHERIT'),
      ('hyperchat_migrator',      'LOGIN',   'NOINHERIT'),
      ('hyperchat_app',           'LOGIN',   'INHERIT'),
      ('hyperchat_worker',        'LOGIN',   'INHERIT'),
      ('hyperchat_readonly',      'LOGIN',   'INHERIT'),
      ('hyperchat_lifecycle',     'LOGIN',   'INHERIT'),
      ('hyperchat_auth',          'LOGIN',   'INHERIT'),
      ('hyperchat_stepup',        'LOGIN',   'INHERIT'),
      ('hyperchat_payrecovery',   'LOGIN',   'NOINHERIT'),
      ('hyperchat_paymonitor',    'LOGIN',   'NOINHERIT'),
      ('hyperchat_alertdelivery', 'LOGIN',   'NOINHERIT'),
      ('hyperchat_rates',         'LOGIN',   'NOINHERIT'),
      ('hyperchat_invoice_scan',  'LOGIN',   'NOINHERIT'),
      ('hyperchat_ledger',        'NOLOGIN', 'NOINHERIT'),
      ('hyperchat_ledger_poster', 'LOGIN',   'NOINHERIT'),
      ('hyperchat_settle',        'LOGIN',   'NOINHERIT'),
      ('hyperchat_history',       'NOLOGIN', 'NOINHERIT')) AS t(name, login, inherit)
  LOOP
    EXECUTE format('ALTER ROLE %I %s %s NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS',
                   r.name, r.login, r.inherit);
    hc := hc || r.name;
  END LOOP;

  -- Stray memberships: either side a HyperChat role. On 16+ each grantor's grant is its own row (and the
  -- designed grants must carry INHERIT FALSE, SET TRUE, no ADMIN); before 16 a membership is one row.
  FOR m IN SELECT a.rolname AS grp, b.rolname AS member, g.rolname AS grantor, am.admin_option,
                  CASE WHEN pg16 THEN (to_jsonb(am) ->> 'inherit_option')::boolean END AS inh,
                  CASE WHEN pg16 THEN (to_jsonb(am) ->> 'set_option')::boolean END AS sets
           FROM pg_auth_members am
           JOIN pg_roles a ON a.oid = am.roleid JOIN pg_roles b ON b.oid = am.member
           LEFT JOIN pg_roles g ON g.oid = am.grantor
           WHERE a.rolname = ANY (hc) OR b.rolname = ANY (hc)
  LOOP
    IF m.grp || '>' || m.member = ANY (designed)
       AND NOT m.admin_option AND (NOT pg16 OR (NOT m.inh AND m.sets)) THEN
      CONTINUE;
    END IF;
    RAISE NOTICE 'roles.sql: revoking % from % (granted by %)', m.grp, m.member, coalesce(m.grantor, '?');
    IF pg16 AND m.grantor IS NOT NULL THEN
      EXECUTE format('REVOKE %I FROM %I GRANTED BY %I CASCADE', m.grp, m.member, m.grantor);
    ELSE
      EXECUTE format('REVOKE %I FROM %I CASCADE', m.grp, m.member);
    END IF;
  END LOOP;
  -- The designed memberships, with their designed options (granted when absent or revoked above).
  FOREACH d IN ARRAY designed LOOP
    IF NOT EXISTS (SELECT 1 FROM pg_auth_members am
                   JOIN pg_roles a ON a.oid = am.roleid JOIN pg_roles b ON b.oid = am.member
                   WHERE a.rolname || '>' || b.rolname = d) THEN
      EXECUTE format('GRANT %I TO %I', split_part(d, '>', 1), split_part(d, '>', 2))
              || CASE WHEN pg16 THEN ' WITH ADMIN FALSE, INHERIT FALSE, SET TRUE' ELSE '' END;
    END IF;
  END LOOP;

  IF EXISTS (SELECT 1 FROM pg_auth_members am
             JOIN pg_roles a ON a.oid = am.roleid JOIN pg_roles b ON b.oid = am.member
             WHERE (a.rolname = ANY (hc) OR b.rolname = ANY (hc))
               AND NOT (a.rolname || '>' || b.rolname = ANY (designed) AND NOT am.admin_option
                        AND (NOT pg16 OR (NOT (to_jsonb(am) ->> 'inherit_option')::boolean
                                          AND (to_jsonb(am) ->> 'set_option')::boolean)))) THEN
    RAISE EXCEPTION 'roles.sql: a membership of a HyperChat role remains after the revokes';
  END IF;
END $$;
