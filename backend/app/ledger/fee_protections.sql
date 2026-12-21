-- Does this database carry migration 0102's protections of a creator's platform fee? One row, one column:
-- 'protected', or 'missing: ...'. Read by the fee route before every change (app/ledger/fee_rates.py) and by
-- deploy/tools/check-fee-protections.sh, so both ask the same question. Only the catalog is read: any role may run it.
--
-- The md5 is that of the function's exact text (prosrc, as in app/payments/verify.py), so 0067's function, a 0102
-- without the 366-day limit and any edited text all count as missing. A migration that changes the text on purpose
-- changes it here too (tests/test_deploy_fee_protections.py fails until then).
WITH t AS (
    SELECT c.oid, c.relowner FROM pg_catalog.pg_class c WHERE c.oid = to_regclass('public.ledger_creator_rates')
), checks (name, ok) AS (VALUES
    ('fee setter', EXISTS (
        SELECT 1 FROM pg_catalog.pg_proc p, t
        WHERE p.oid = to_regprocedure('public.ledger_creator_rate_set(uuid, integer, timestamp with time zone, text, uuid)')
          AND md5(p.prosrc) = '4d0503bef56c52b49c6e4bfa7c0ad03a' AND p.prosecdef AND p.proowner = t.relowner
          AND p.proconfig = ARRAY['search_path=pg_catalog, pg_temp'])),
    ('only one fee setter', (SELECT count(*) = 1 FROM pg_catalog.pg_proc WHERE proname = 'ledger_creator_rate_set')),
    ('rate guard', EXISTS (
        SELECT 1 FROM pg_catalog.pg_trigger g JOIN pg_catalog.pg_proc p ON p.oid = g.tgfoid, t
        WHERE g.tgrelid = t.oid AND g.tgname = 'ledger_creator_rates_guard' AND NOT g.tgisinternal
          AND g.tgenabled IN ('O', 'A') AND g.tgtype = 7 AND g.tgqual IS NULL  -- 7: before each inserted row
          AND md5(p.prosrc) = '68e43dcb41c021cd96135e58a13d28b6')),
    ('no direct writes', EXISTS (SELECT 1 FROM t) AND NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles r, t
        WHERE r.rolname LIKE 'hyperchat%' AND r.oid <> t.relowner AND NOT r.rolsuper
          AND (has_table_privilege(r.oid, t.oid, 'INSERT, UPDATE, DELETE, TRUNCATE')
               OR has_any_column_privilege(r.oid, t.oid, 'INSERT, UPDATE'))))
)
SELECT CASE WHEN count(*) = 4 AND bool_and(ok IS TRUE) THEN 'protected'
            ELSE 'missing: ' || coalesce(string_agg(name, ', ' ORDER BY name) FILTER (WHERE ok IS NOT TRUE), '?') END
       AS o_state
FROM checks;
