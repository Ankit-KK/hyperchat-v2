-- READ ONLY. What has to be empty before an upgrade to 0123 or later; every line must say "ok". Counts only.
-- psql -X -v ON_ERROR_STOP=1 -f database/tests/count_before_0123.sql, as the schema owner
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '5min';

WITH head AS (
    -- a database without alembic_version is not ours: this fails with an error, on purpose
    SELECT count(*) AS n, max(version_num) AS version FROM public.alembic_version
), checks (nr, what, needs, query) AS (VALUES
    (1, 'payout instructions not voided',
        ARRAY['ledger_payout_instructions', 'ledger_payout_instruction_voids'],
        $q$SELECT count(*) AS n FROM public.ledger_payout_instructions p
           WHERE p.outcome = 'instructed'
             AND NOT EXISTS (SELECT 1 FROM public.ledger_payout_instruction_voids v WHERE v.instruction_id = p.id)$q$),
    (2, '  of these: in no batch (count as already paid from 0123 on)',
        ARRAY['ledger_payout_instructions', 'ledger_payout_instruction_voids', 'ledger_payout_batch_lines'],
        $q$SELECT count(*) AS n FROM public.ledger_payout_instructions p
           WHERE p.outcome = 'instructed'
             AND NOT EXISTS (SELECT 1 FROM public.ledger_payout_instruction_voids v WHERE v.instruction_id = p.id)
             AND NOT EXISTS (SELECT 1 FROM public.ledger_payout_batch_lines l WHERE l.instruction_id = p.id)$q$),
    (3, 'approvers recorded', ARRAY['ledger_payout_approval_policy'],
        $q$SELECT count(*) AS n FROM public.ledger_payout_approval_policy$q$),
    (4, '  of these: start in the future', ARRAY['ledger_payout_approval_policy'],
        $q$SELECT count(*) AS n FROM public.ledger_payout_approval_policy WHERE effective_from > clock_timestamp()$q$),
    (5, 'manifests', ARRAY['ledger_payout_manifests'],
        $q$SELECT count(*) AS n FROM public.ledger_payout_manifests$q$),
    (6, 'exports', ARRAY['ledger_payout_exports'],
        $q$SELECT count(*) AS n FROM public.ledger_payout_exports$q$),
    (7, 'export deliveries', ARRAY['ledger_payout_export_deliveries'],
        $q$SELECT count(*) AS n FROM public.ledger_payout_export_deliveries$q$),
    (8, 'payout clearances', ARRAY['payment_payout_clearances'],
        $q$SELECT count(*) AS n FROM public.payment_payout_clearances$q$),
    (9, '  of these: still valid (the upgrade itself stops)', ARRAY['payment_payout_clearances'],
        $q$SELECT count(*) AS n FROM public.payment_payout_clearances WHERE valid_until >= clock_timestamp()$q$),
    (10, 'agency payments', ARRAY['agency_invoice_payments'],
        $q$SELECT count(*) AS n FROM public.agency_invoice_payments$q$),
    (11, 'agency payment switch, rows ever recorded', ARRAY['agency_finance_switches'],
        $q$SELECT count(*) AS n FROM public.agency_finance_switches WHERE switch = 'payments'$q$),
    (12, 'agency payment switch is on: 1 = yes or not known (the upgrade itself stops)', ARRAY['agency_finance_switches'],
        $q$SELECT CASE WHEN public.agency_finance_switch_on('payments') IS DISTINCT FROM false THEN 1 ELSE 0 END AS n$q$)
), counted AS (
    SELECT c.nr, c.what, m.missing,
           CASE WHEN m.missing IS NULL
                THEN (xpath('/row/n/text()', query_to_xml(c.query, false, true, '')))[1]::text::bigint END AS n
    FROM checks c
    CROSS JOIN LATERAL (SELECT string_agg(t, ', ') AS missing FROM unnest(c.needs) AS t
                        WHERE to_regclass('public.' || t) IS NULL) m
)
SELECT 0 AS nr, 'migration of this database' AS what, h.version AS found, 'before 0123' AS expected,
       CASE WHEN h.n = 1 AND h.version ~ '^[0-9]{4}$' AND h.version < '0123' THEN 'ok' ELSE 'STOP' END AS result
FROM head h
UNION ALL
SELECT c.nr, c.what, COALESCE(c.n::text, '-'), '0',
       CASE WHEN c.missing IS NOT NULL THEN 'ok, not there yet: ' || c.missing
            WHEN c.n = 0 THEN 'ok' ELSE 'STOP' END
FROM counted c
ORDER BY nr;

ROLLBACK;
