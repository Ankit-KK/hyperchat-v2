"""Partner Program: the invoice PDF validation and malware-scan gate (owner decision D2, 2026-12-05).

Revision ID: 0077 (provisional; the coordinator grants the final number)
Revises: 0074 (STAND-IN: the reserved base is 0076, W1; this file is re-based when it merges)

The pipeline is docs/agency-invoice-scan.md: in-app pre-checks, a pikepdf + qpdf structure and active-content check,
an on-demand ClamAV scan with signatures under 24 h old, steps 2 and 3 in transient sandboxed systemd units. This
migration is its database half. The DATABASE is the gate: a document leaves quarantine only through
agency_invoice_scan_result, which itself checks the evidence of a PASS.

* agency_invoices.document_state gains 'rejected' (final). agency_invoices_guard (0074) is re-rendered from 0074's exact
  body with one rule changed: a document leaves 'quarantined' once, to 'clean' or 'rejected', and never returns.
* agency_invoice_document_scans: one row per scan attempt, claimed 'pending' and finished once as 'pass' | 'reject' |
  'retry' (a reason code; 'pass' carries its evidence). Final rows never change; nothing is ever deleted.
* agency_invoice_scan_next() (SECURITY DEFINER, EXECUTE hyperchat_invoice_scan only): marks attempts pending for 30
  minutes 'retry' (abandoned), then claims the oldest submitted invoice whose document is quarantined, has fewer than
  MAX_ATTEMPTS attempts and none in the last RETRY_AFTER, and returns what to scan. An invoice that used its attempts
  stays quarantined (an admin can still reject it).
* agency_invoice_scan_result(scan, outcome, reason, sha256, evidence) (SECURITY DEFINER, EXECUTE hyperchat_invoice_scan
  only): 'pass' moves the document to 'clean' ONLY when the scanned SHA-256 equals the invoice's, the structure verdict
  is pass, the malware result is clean and the signatures were built within 24 h; otherwise it records 'retry'
  (evidence_refused) and nothing moves. 'reject' moves the document to 'rejected' (final; the invoice itself is decided
  by an admin as before). 'retry' changes nothing but the attempt.
* hyperchat_invoice_scan (deploy/postgres/roles.sql: LOGIN NOINHERIT, no memberships, mapped only to the scanner's OS
  user): EXECUTE on those two functions only, no table access. hyperchat_app and hyperchat_readonly may read the scan
  rows (the admin list shows the latest outcome and the /URI flag).

No invoice state, amount, reservation or balance changes here; nothing becomes payable.

Downgrade refuses (changing nothing) while any scan row or rejected document exists; it restores 0074's guard and
CHECK exactly.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0077"
down_revision = "0074"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"
ROLE = "hyperchat_invoice_scan"


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_0077", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


M74 = _load("0074_agency_invoicing.py")
RUNTIME = (*M74.RUNTIME, ROLE)
EVERYONE = ", ".join((*RUNTIME, "PUBLIC"))
MAX_ATTEMPTS = 5
RETRY_AFTER = "15 minutes"
ABANDONED_AFTER = "30 minutes"
SIGNATURE_MAX_AGE = "24 hours"
NEXT = "public.agency_invoice_scan_next()"
RESULT = "public.agency_invoice_scan_result(bigint, text, text, text, jsonb)"
SCANNER_FUNCTIONS = (NEXT, RESULT)
INTERNAL = ("public.agency_invoice_document_scans_guard()",)
TABLE = "agency_invoice_document_scans"
REASON = "^[a-z0-9_:.-]{1,80}$"

OLD_DOCUMENT_RULE = """        IF NEW.document_state = 'quarantined' AND OLD.document_state = 'clean' THEN
            RAISE EXCEPTION 'a validated document never returns to quarantine' USING ERRCODE = 'insufficient_privilege';
        END IF;
"""
NEW_DOCUMENT_RULE = """        IF NEW.document_state IS DISTINCT FROM OLD.document_state AND (OLD.document_state, NEW.document_state)
           NOT IN (('quarantined', 'clean'), ('quarantined', 'rejected')) THEN
            RAISE EXCEPTION 'an invoice document leaves quarantine once, to clean or rejected, and never returns'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
"""
assert M74.GUARD_SQL.count(OLD_DOCUMENT_RULE) == 1, "0074's guard body changed: re-derive 0077's"
GUARD_SQL = M74.GUARD_SQL.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1).replace(OLD_DOCUMENT_RULE,
                                                                                              NEW_DOCUMENT_RULE)
OLD_GUARD_SQL = M74.GUARD_SQL.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)


def _document_check(states) -> None:
    op.execute("ALTER TABLE public.agency_invoices DROP CONSTRAINT agency_invoices_document_state_check")
    op.execute("ALTER TABLE public.agency_invoices ADD CONSTRAINT agency_invoices_document_state_check "
               f"CHECK (document_state IN ({', '.join(repr(s) for s in states)}))")


TABLE_SQL = f"""
    CREATE TABLE public.{TABLE} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        invoice_id uuid NOT NULL REFERENCES public.agency_invoices(id) ON DELETE RESTRICT,
        document_sha256 text NOT NULL CHECK (document_sha256 ~ '^[0-9a-f]{{64}}$'),
        started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        finished_at timestamptz,
        outcome text NOT NULL DEFAULT 'pending' CHECK (outcome IN ('pending', 'pass', 'reject', 'retry')),
        reason text CHECK (reason ~ '{REASON}'),
        evidence jsonb CHECK (evidence IS NULL OR (jsonb_typeof(evidence) = 'object' AND pg_column_size(evidence) <= 8192)),
        CHECK ((outcome = 'pending') = (finished_at IS NULL)),
        CHECK (outcome IN ('pending', 'pass') OR reason IS NOT NULL),
        CHECK (outcome <> 'pass' OR evidence IS NOT NULL)
    );
    CREATE INDEX {TABLE}_invoice_idx ON public.{TABLE} (invoice_id, started_at);
    CREATE UNIQUE INDEX {TABLE}_one_pending ON public.{TABLE} (invoice_id) WHERE outcome = 'pending'
"""

SCAN_GUARD_SQL = f"""
    CREATE FUNCTION public.agency_invoice_document_scans_guard() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF TG_OP <> 'UPDATE' THEN
            RAISE EXCEPTION 'an invoice scan record is never removed' USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF OLD.outcome <> 'pending' OR NEW.outcome = 'pending'
           OR (NEW.id, NEW.invoice_id, NEW.document_sha256, NEW.started_at)
              IS DISTINCT FROM (OLD.id, OLD.invoice_id, OLD.document_sha256, OLD.started_at) THEN
            RAISE EXCEPTION 'an invoice scan record is finished once and never changed'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END $$
"""

NEXT_SQL = f"""
    CREATE FUNCTION {NEXT}
    RETURNS TABLE (o_scan bigint, o_invoice uuid, o_agency uuid, o_document uuid, o_sha256 text, o_size bigint)
    LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE inv public.agency_invoices%ROWTYPE; sid bigint;
    BEGIN
        UPDATE public.{TABLE} SET outcome = 'retry', reason = 'abandoned', finished_at = clock_timestamp()
        WHERE outcome = 'pending' AND started_at < clock_timestamp() - interval '{ABANDONED_AFTER}';
        SELECT i.* INTO inv FROM public.agency_invoices i
        WHERE i.state = 'submitted' AND i.document_state = 'quarantined'
          AND (SELECT count(*) FROM public.{TABLE} s WHERE s.invoice_id = i.id) < {MAX_ATTEMPTS}
          AND NOT EXISTS (SELECT 1 FROM public.{TABLE} s WHERE s.invoice_id = i.id
                          AND (s.outcome = 'pending' OR s.started_at > clock_timestamp() - interval '{RETRY_AFTER}'))
        ORDER BY i.created_at, i.id
        LIMIT 1 FOR UPDATE OF i SKIP LOCKED;
        IF NOT FOUND THEN
            RETURN;
        END IF;
        INSERT INTO public.{TABLE} (invoice_id, document_sha256) VALUES (inv.id, inv.document_sha256)
        RETURNING id INTO sid;
        RETURN QUERY SELECT sid, inv.id, inv.agency_id, inv.document_id, inv.document_sha256, inv.document_size;
    END $$
"""

RESULT_SQL = f"""
    CREATE FUNCTION public.agency_invoice_scan_result(p_scan bigint, p_outcome text, p_reason text, p_sha256 text,
                                                      p_evidence jsonb)
    RETURNS text LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE s public.{TABLE}%ROWTYPE; inv public.agency_invoices%ROWTYPE; built timestamptz;
    BEGIN
        IF p_outcome IS NULL OR p_outcome NOT IN ('pass', 'reject', 'retry')
           OR (p_outcome <> 'pass' AND (p_reason IS NULL OR p_reason !~ '{REASON}'))
           OR (p_evidence IS NOT NULL AND (jsonb_typeof(p_evidence) <> 'object' OR pg_column_size(p_evidence) > 8192))
           OR (p_outcome = 'pass' AND p_evidence IS NULL) THEN
            RETURN 'bad_request';
        END IF;
        SELECT * INTO s FROM public.{TABLE} WHERE id = p_scan;
        IF NOT FOUND THEN
            RETURN 'not_found';
        END IF;
        -- Lock order: the invoice, then its scan row.
        SELECT * INTO inv FROM public.agency_invoices WHERE id = s.invoice_id FOR UPDATE;
        SELECT * INTO s FROM public.{TABLE} WHERE id = p_scan FOR UPDATE;
        IF s.outcome <> 'pending' THEN
            RETURN 'not_pending';
        END IF;
        IF inv.state <> 'submitted' OR inv.document_state <> 'quarantined' THEN  -- decided meanwhile: nothing moves
            UPDATE public.{TABLE} SET outcome = 'retry', reason = 'invoice_moved_on', finished_at = clock_timestamp()
            WHERE id = s.id;
            RETURN 'invoice_moved_on';
        END IF;
        IF p_outcome = 'retry' THEN
            UPDATE public.{TABLE} SET outcome = 'retry', reason = p_reason, evidence = p_evidence,
                finished_at = clock_timestamp() WHERE id = s.id;
            RETURN 'retry';
        ELSIF p_outcome = 'reject' THEN
            UPDATE public.{TABLE} SET outcome = 'reject', reason = p_reason, evidence = p_evidence,
                finished_at = clock_timestamp() WHERE id = s.id;
            UPDATE public.agency_invoices SET document_state = 'rejected' WHERE id = inv.id;
            RETURN 'rejected';
        END IF;
        -- PASS: the database checks the evidence itself (D2: only a stored PASS releases the file to review).
        BEGIN
            built := (p_evidence -> 'signatures' ->> 'built_at')::timestamptz;
        EXCEPTION WHEN others THEN
            built := NULL;
        END;
        IF p_sha256 IS DISTINCT FROM inv.document_sha256 OR s.document_sha256 IS DISTINCT FROM inv.document_sha256
           OR p_evidence -> 'structure' ->> 'verdict' IS DISTINCT FROM 'pass'
           OR p_evidence -> 'malware' ->> 'result' IS DISTINCT FROM 'clean'
           OR built IS NULL OR built < clock_timestamp() - interval '{SIGNATURE_MAX_AGE}'
           OR built > clock_timestamp() + interval '1 hour' THEN
            UPDATE public.{TABLE} SET outcome = 'retry', reason = 'evidence_refused', evidence = p_evidence,
                finished_at = clock_timestamp() WHERE id = s.id;
            RETURN 'evidence_refused';
        END IF;
        UPDATE public.{TABLE} SET outcome = 'pass', evidence = p_evidence, finished_at = clock_timestamp()
        WHERE id = s.id;
        UPDATE public.agency_invoices SET document_state = 'clean' WHERE id = inv.id;
        RETURN 'clean';
    END $$
"""

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; t text; p text; f text;
    BEGIN
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members m JOIN pg_catalog.pg_roles a ON a.oid = m.member
                   JOIN pg_catalog.pg_roles b ON b.oid = m.roleid WHERE '{ROLE}' IN (a.rolname, b.rolname)) THEN
            RAISE EXCEPTION '0077 stopped: {ROLE} must have no memberships in either direction';
        END IF;
        FOREACH g IN ARRAY ARRAY[{", ".join(f"'{r}'" for r in RUNTIME)}, 'public'] LOOP
            FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                IF has_table_privilege(g, 'public.{TABLE}', p)
                   <> (p = 'SELECT' AND g IN ('hyperchat_app', 'hyperchat_readonly')) THEN
                    RAISE EXCEPTION '0077 stopped: % has % on public.{TABLE} against the design', g, p;
                END IF;
            END LOOP;
            FOREACH f IN ARRAY ARRAY[{", ".join(f"'{x}'" for x in SCANNER_FUNCTIONS + INTERNAL)}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE')
                   <> (g = '{ROLE}' AND f IN ({", ".join(f"'{x}'" for x in SCANNER_FUNCTIONS)})) THEN
                    RAISE EXCEPTION '0077 stopped: % EXECUTE on % against the design', g, f;
                END IF;
            END LOOP;
        END LOOP;
        -- the scanner role reads and writes no table at all
        FOR t IN SELECT c.oid::regclass::text FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n
                 ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relkind IN ('r', 'v', 'm', 'p') LOOP
            IF has_table_privilege('{ROLE}', t, 'SELECT') OR has_table_privilege('{ROLE}', t, 'INSERT')
               OR has_table_privilege('{ROLE}', t, 'UPDATE') OR has_table_privilege('{ROLE}', t, 'DELETE') THEN
                RAISE EXCEPTION '0077 stopped: {ROLE} has table access on %', t;
            END IF;
        END LOOP;
    END $$
"""


def upgrade() -> None:
    op.execute(f"""
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}') THEN
                RAISE EXCEPTION '0077 stopped: role {ROLE} does not exist; run deploy/postgres/roles.sql first'
                    USING ERRCODE = 'undefined_object';
            END IF;
        END $$
    """)
    _document_check(("quarantined", "clean", "rejected"))
    op.execute(GUARD_SQL)
    op.execute(TABLE_SQL)
    op.execute(SCAN_GUARD_SQL)
    op.execute(f"CREATE TRIGGER {TABLE}_guard BEFORE UPDATE OR DELETE ON public.{TABLE} "
               "FOR EACH ROW EXECUTE FUNCTION public.agency_invoice_document_scans_guard()")
    op.execute(f"CREATE TRIGGER {TABLE}_guard_truncate BEFORE TRUNCATE ON public.{TABLE} "
               "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(NEXT_SQL)
    op.execute(RESULT_SQL)
    op.execute(f"REVOKE ALL ON public.{TABLE} FROM {EVERYONE}")
    op.execute(f"GRANT SELECT ON public.{TABLE} TO hyperchat_app, hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(SCANNER_FUNCTIONS + INTERNAL)} FROM {EVERYONE}")
    op.execute(f"GRANT USAGE ON SCHEMA public TO {ROLE}")  # as 0065 for hyperchat_rates
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(SCANNER_FUNCTIONS)} TO {ROLE}")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM public.{TABLE})
               OR EXISTS (SELECT 1 FROM public.agency_invoices WHERE document_state = 'rejected') THEN
                RAISE EXCEPTION '0077 downgrade refused: invoice scan records or rejected documents exist '
                                '(reverting would erase the D2 evidence)' USING ERRCODE = 'object_in_use';
            END IF;
        END $$
    """)
    op.execute(f"REVOKE USAGE ON SCHEMA public FROM {ROLE}")
    op.execute(f"DROP FUNCTION {NEXT}, {RESULT}")
    op.execute(f"DROP TABLE public.{TABLE}")
    op.execute("DROP FUNCTION public.agency_invoice_document_scans_guard()")
    op.execute(OLD_GUARD_SQL)
    _document_check(("quarantined", "clean"))
