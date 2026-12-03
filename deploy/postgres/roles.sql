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
      ('hyperchat_rates', true)) AS t(name, can_login)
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

ALTER ROLE hyperchat_app      CONNECTION LIMIT 20;
ALTER ROLE hyperchat_worker   CONNECTION LIMIT 10;
ALTER ROLE hyperchat_readonly CONNECTION LIMIT 5;
ALTER ROLE hyperchat_lifecycle CONNECTION LIMIT 5;
ALTER ROLE hyperchat_lifecycle SET statement_timeout = '15s';
ALTER ROLE hyperchat_auth CONNECTION LIMIT 10;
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
COMMENT ON ROLE hyperchat_stepup IS 'Step-up (passkey) verifier only: records verified WebAuthn ceremonies, challenges, grants and session assurance (migration 0025). Mapped only to its own OS user.';
COMMENT ON ROLE hyperchat_rates IS 'Exchange-rate writer (F-1, migration 0065): EXECUTE on exchange_rates_record, exchange_rates_report_failure and exchange_rates_check_stale, SELECT on exchange_rates; no table write and no alert writer. Mapped only to its own OS user.';
