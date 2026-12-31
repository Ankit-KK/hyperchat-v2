"""Only the recorded owner lets agency money leave, and a transfer that happened is always written down (SR-A2-2; owner
2026-12-30). Draft: deployment needs its own go. 9144 is a placeholder.

Revision ID: 9144
Revises: 0140

Nothing here moves money. The payments switch, the enabled countries and the safeguard list keep agency payments closed;
`check_before_transfer` stays in that list, because the release of an unused clearance is not finished.

* agency_invoice_clear: the recorded owner (0124's step, a passkey in draft too) clears one approved invoice for 24 hours,
  for exactly its amount and the agency's verified bank details. It ends after 24 hours, or at once when the
  bank details or the recorded approver change, also when the old values return. It ends by the clock and by the change
  itself; agency_clearance_ends_note (the worker, hourly) only writes that down for the audit.
* agency_invoice_clearance_check: the last look before the click at the bank. A bank shows minutes, so the first and the
  last minute of a clearance are no.
* agency_invoice_clearance_release answers `waiting_time_not_set`: how far the bank statement must reach past the end is
  the owner's to say. Until then an unused clearance blocks a new one, also after the owner has decided that a transfer
  reported for this invoice was another one's.
* agency_transfer_report: any administrator with a passkey writes down a transfer that happened, whatever is closed.
* A payment record names its evidence and its bank time. If anything is missing (authorization, time, passkey, a condition
  of the agency), it is recorded with an exception instead of being refused. `shown`: the whole bank minute lies inside a
  clearance. `not_shown`: V2 cannot tell. `none`: not authorized. A correction never improves the value.
* One reference, one transfer: the first report or payment holds it. The same one for another invoice is recorded as a
  conflict, and no payment is recorded, corrected or voided on either invoice until the owner decides
  (agency_transfer_exception_resolve). What only a report held moves with the owner's decisions; what a payment ever held
  never moves (0106).
* Every payment writes an info alert, every void a warning, every exception an error alert, in the same transaction: no
  alert, no record.
* An invoice with a clearance or an open report is neither payable nor invalidated.

What rests on a person: day and time are what the administrator read in the bank's evidence. Only its hash is kept here.

Not decided, so not built: another amount than the invoice's (`amount_differs`: nothing is recorded), and a reference that a
payment once held on the wrong invoice.

Locks: 0106's order. The agencies row FOR SHARE, 0074's lock, the invoice, then the references of this invoice in the
order of their keys. A reference is compared without spaces and in capital letters.

The upgrade stops while an agency payment is recorded or the payments switch is on; the downgrade while a clearance, an
exception, a payment or a passkey challenge for one of the new actions exists.
"""

import hashlib
import importlib.util
import pathlib

from alembic import op

revision = "9144"
down_revision = "0140"
branch_labels = None
depends_on = None

HERE = pathlib.Path(__file__)


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem[:4]}_for_9144", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _once(sql: str, old: str, new: str) -> str:
    assert sql.count(old) == 1, old
    return sql.replace(old, new)


def _q(values) -> str:
    return ", ".join(f"'{v}'" for v in values)


KEPT, SESSIONS, PAYMENTS = (_load(HERE.with_name(n)) for n in (
    "0138_agency_payment_safeguards.py", "0137_administrator_sessions.py", "0106_agency_invoice_payments.py"))
OWNER, DECISIONS, ROLES = (_load(p) for p in (
    HERE.with_name("0124_settlement_owner_records.py"), HERE.with_name("0136_decision_passkeys.py"),
    HERE.parents[1] / "runtime_roles.py"))
_RECORDS = SESSIONS._RECORDS  # 0135
SEC, REFUSE, EVERYONE = _RECORDS.SEC, _RECORDS.REFUSE, ROLES.everyone()
POLICY_NOW = OWNER._BATCHES.POLICY_NOW
POLICY = "public.ledger_payout_approval_policy"
OLD_ACTIONS = DECISIONS.ACTIONS
CLEAR_ACTION, RELEASE_ACTION = "agency.invoice.clear", "agency.invoice.clearance.release"
REPORT_ACTION, RESOLVE_ACTION = "agency.transfer.report", "agency.transfer.exception.resolve"
NEW_ACTIONS = (CLEAR_ACTION, RELEASE_ACTION, REPORT_ACTION, RESOLVE_ACTION)
ACTIONS = (*OLD_ACTIONS, *NEW_ACTIONS)  # app.stepup.canonical.ACTIONS

TABLES = ("agency_invoice_clearances", "agency_invoice_clearance_ends", "agency_transfer_exceptions",
          "agency_transfer_exception_resolutions")
CLEARANCES, ENDS, EXCEPTIONS, RESOLUTIONS = (f"public.{t}" for t in TABLES)
PAID, VOIDS = "public.agency_invoice_payments", "public.agency_invoice_payment_voids"
REFERENCES, EVENTS = "public.agency_invoice_payment_references", "public.agency_invoice_events"
OLD_EVENTS = PAYMENTS.EVENTS + ("paid", "payment_voided", "payment_corrected")
UNNAMED_EVENTS = ("clearance_changed", "clearance_expired")  # nobody did it
NEW_EVENTS = OLD_EVENTS + ("cleared", *UNNAMED_EVENTS, "transfer_reported", "transfer_decided")
VALUES = ("shown", "not_shown", "none")  # from the best to the worst
BLOCKING = ("reference_conflict", "already_paid", "invoice_not_approved")  # no payment before the owner's `confirmed`
PAYMENT_KIND, VOID_KIND = "agency_payment_recorded", "agency_payment_voided"  # app.alerts.DB_ONLY_KINDS
EXCEPTION_KIND = "agency_transfer_exception"  # app.alerts.DB_ONLY_KINDS
INDIA = "Asia/Kolkata"

CLEAR = "public.agency_invoice_clear(uuid)"
CLEARANCE_RELEASE = "public.agency_invoice_clearance_release(uuid, jsonb)"
CHECK = "public.agency_invoice_clearance_check(uuid)"
NOTE = "public.agency_clearance_ends_note()"
REPORT = "public.agency_transfer_report(uuid, jsonb)"
RESOLVE = "public.agency_transfer_exception_resolve(uuid, jsonb)"
LIST = "public.agency_transfer_exceptions_list(uuid)"
SUMMARY = "public.agency_invoice_transfer_summary(uuid)"
RECORD = "public.agency_invoice_payment_record(uuid, uuid, date, text, text, text, text, timestamptz, jsonb)"
CORRECT = "public.agency_invoice_payment_correct(uuid, uuid, uuid, date, text, text, text, text, text, timestamptz, jsonb)"
WRITE = ("public.agency_invoice_payment_write(uuid, uuid, uuid, text, date, text, text, text, text, timestamptz, "
         "jsonb)")
OPEN = (CLEAR, CLEARANCE_RELEASE, CHECK, NOTE, REPORT, RESOLVE, LIST, SUMMARY, RECORD, CORRECT)  # EXECUTE hyperchat_app
# nobody may execute these: the functions above and the triggers do
KEY = "public.agency_reference_key(text)"
SIGNED_DOCUMENTS = "public.agency_signed_documents(jsonb)"
END = f"public.agency_clearance_end({CLEARANCES})"
CONDITIONS = "public.agency_payment_conditions(public.agency_invoices)"
PROBLEMS = "public.agency_transfer_problems(public.agency_invoices, date, timestamptz, boolean, uuid, text)"
PENDING = "public.agency_transfers_pending(uuid)"
BLOCKED = "public.agency_reference_blocked(uuid)"
CURRENT = "public.agency_clearance_current(uuid)"
STATE = "public.agency_invoice_transfer_state(uuid)"
LOCK = "public.agency_references_lock(uuid, text)"
SETTLE = "public.agency_references_settle(uuid)"
GUARD = "public.agency_transfer_guard()"
PAYMENT_GUARD = "public.agency_invoice_payment_transfer_guard()"
CLOSED = (WRITE, KEY, SIGNED_DOCUMENTS, END, CONDITIONS, PROBLEMS, PENDING, BLOCKED, CURRENT, STATE, LOCK, SETTLE, GUARD,
          PAYMENT_GUARD)

_REASON = """reason text NOT NULL CHECK (reason = btrim(reason) AND char_length(reason) BETWEEN 1 AND 500),
        -- the salt never leaves with the hash alone (log, alert, event): a short reason could be found by trying
        reason_salt text NOT NULL CHECK (reason_salt ~ '^[0-9a-f]{32}$'),
        reason_sha256 text NOT NULL CHECK (reason_sha256
            = encode(sha256(convert_to(reason_salt || ':' || reason, 'UTF8')), 'hex')),"""
_DOCUMENTS = "documents jsonb NOT NULL CHECK (jsonb_typeof(documents) = 'array' AND jsonb_array_length(documents) BETWEEN 1 " \
             f"AND {OWNER.MAX_DOCUMENTS})"
_MINUTE = "CHECK (extract(epoch FROM transferred_at) % 60 = 0)"  # as the bank shows it, cut off

TABLES_SQL = (f"""
    CREATE TABLE {CLEARANCES} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        invoice_id uuid NOT NULL REFERENCES public.agency_invoices (id) ON DELETE RESTRICT,
        attempt integer NOT NULL CHECK (attempt >= 1),
        currency text NOT NULL CHECK (currency ~ '^[A-Z]{{3}}$'),
        amount_minor bigint NOT NULL CHECK (amount_minor > 0),
        payee_verification_id uuid NOT NULL REFERENCES public.agency_payee_verifications (id) ON DELETE RESTRICT,
        approver_policy_id bigint NOT NULL,  -- the owner's row in 0090's policy: a later row ends the clearance
        valid_from timestamptz NOT NULL,
        valid_until timestamptz NOT NULL,
        bank_remark text NOT NULL UNIQUE CHECK (bank_remark ~ '^HC[0-9A-F]{{10}}$'),  -- for the bank's remark field
        cleared_by uuid NOT NULL,  -- no FK, as 0124
        grant_id uuid NOT NULL UNIQUE,
        recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        CHECK (valid_until - valid_from = interval '24 hours'),
        UNIQUE (invoice_id, attempt)
    )
""", f"""
    CREATE TABLE {ENDS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        clearance_id uuid NOT NULL REFERENCES {CLEARANCES} (id) ON DELETE RESTRICT,
        kind text NOT NULL CHECK (kind IN ('changed', 'expired', 'released')),
        ended_at timestamptz NOT NULL,
        recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        UNIQUE (clearance_id, kind)
    )
""", f"""
    CREATE TABLE {EXCEPTIONS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        invoice_id uuid NOT NULL REFERENCES public.agency_invoices (id) ON DELETE RESTRICT,
        currency text NOT NULL CHECK (currency ~ '^[A-Z]{{3}}$'),
        amount_minor bigint NOT NULL CHECK (amount_minor > 0),
        reference text NOT NULL CHECK (reference = btrim(reference) AND char_length(reference) BETWEEN 1 AND 64),
        reference_key text NOT NULL CHECK (reference_key = public.agency_reference_key(reference)),
        paid_on date NOT NULL,  -- the Indian day
        transferred_at timestamptz {_MINUTE},  -- NULL: the evidence shows no time
        {_DOCUMENTS},  -- kind, sha256, name; the files stay with the owner
        "authorization" text NOT NULL CHECK ("authorization" IN ({_q(VALUES)})),
        clearance_id uuid REFERENCES {CLEARANCES} (id) ON DELETE RESTRICT,  -- the one that covers the transfer
        failed_checks text[] NOT NULL,
        other_invoice_ids uuid[] NOT NULL DEFAULT '{{}}',  -- the other parties of a reference conflict
        corrects uuid UNIQUE REFERENCES {EXCEPTIONS} (id) ON DELETE RESTRICT,
        first_report_id uuid REFERENCES {EXCEPTIONS} (id) ON DELETE RESTRICT,  -- of this chain; NULL: this is it
        {_REASON}
        actor_user_id uuid NOT NULL,  -- no FK, as 0124
        grant_id uuid UNIQUE,  -- NULL: a payment recorded without a passkey, while step-up is a draft
        recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        CHECK ((corrects IS NULL) = (first_report_id IS NULL)),
        CHECK (("authorization" = 'none') = (clearance_id IS NULL) OR 'corrected' = ANY (failed_checks)),
        CHECK (('reference_conflict' = ANY (failed_checks)) = (cardinality(other_invoice_ids) > 0)),
        CHECK (grant_id IS NOT NULL OR ('not_signed' = ANY (failed_checks) AND "authorization" <> 'shown'))
    )
""", f"CREATE INDEX agency_transfer_exceptions_invoice ON {EXCEPTIONS} (invoice_id)",
    f"CREATE INDEX agency_transfer_exceptions_reference ON {EXCEPTIONS} (reference_key)", f"""
    CREATE TABLE {RESOLUTIONS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        exception_id uuid NOT NULL UNIQUE REFERENCES {EXCEPTIONS} (id) ON DELETE RESTRICT,
        outcome text NOT NULL CHECK (outcome IN ('confirmed', 'not_this_invoice')),
        {_DOCUMENTS},
        {_REASON}
        actor_user_id uuid NOT NULL,
        grant_id uuid NOT NULL UNIQUE,
        recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
    )
""", f"""
    ALTER TABLE {PAID}
        ADD COLUMN clearance_id uuid REFERENCES {CLEARANCES} (id) ON DELETE RESTRICT,
        ADD COLUMN transferred_at timestamptz CONSTRAINT agency_invoice_payments_minute {_MINUTE},
        ADD COLUMN {_DOCUMENTS},
        ADD COLUMN exception_id uuid UNIQUE REFERENCES {EXCEPTIONS} (id) ON DELETE RESTRICT,
        ADD COLUMN failed_checks text[] NOT NULL,
        ADD CONSTRAINT agency_invoice_payments_proven CHECK (exception_id IS NOT NULL OR (
            cardinality(failed_checks) = 0 AND clearance_id IS NOT NULL AND transferred_at IS NOT NULL))
""", f"""
    ALTER TABLE {REFERENCES}
        ALTER COLUMN first_payment_id DROP NOT NULL,
        ADD COLUMN exception_id uuid REFERENCES {EXCEPTIONS} (id) ON DELETE RESTRICT,  -- the report that holds it
        ADD CONSTRAINT agency_invoice_payment_references_holder CHECK (first_payment_id IS NOT NULL
            OR (exception_id IS NOT NULL AND live_payment_id IS NULL)),
        ADD CONSTRAINT agency_invoice_payment_references_key CHECK (reference_key
            = public.agency_reference_key(reference_key))
""")
EVENTS_CHECK = "agency_invoice_events_check"  # 0074's: exactly one of the two actors
ONE_ACTOR = "(actor_user_id IS NULL) <> (actor_account_id IS NULL)"


def _events_sql(actions, actor: str) -> str:
    return (f"ALTER TABLE {EVENTS} DROP CONSTRAINT agency_invoice_events_action_check, "
            f"ADD CONSTRAINT agency_invoice_events_action_check CHECK (action IN ({_q(actions)})), "
            f"DROP CONSTRAINT {EVENTS_CHECK}, ADD CONSTRAINT {EVENTS_CHECK} CHECK ({actor})")


# ── what the functions share ──────────────────────────────────────────────────────

KEY_SQL = f"""
    CREATE FUNCTION public.agency_reference_key(p_reference text) RETURNS text LANGUAGE sql IMMUTABLE
    SET search_path = pg_catalog, pg_temp AS $$ SELECT upper(regexp_replace(p_reference, '[[:space:]]', '', 'g')) $$
"""

SIGNED_DOCUMENTS_SQL = """
    CREATE FUNCTION public.agency_signed_documents(p_documents jsonb) RETURNS jsonb LANGUAGE sql IMMUTABLE
    SET search_path = pg_catalog, pg_temp AS $$
        SELECT jsonb_agg(jsonb_build_object('kind', d ->> 'kind', 'sha256', d ->> 'sha256')
                         ORDER BY (d ->> 'kind') COLLATE "C", (d ->> 'sha256') COLLATE "C")
        FROM jsonb_array_elements(p_documents) x (d)
    $$
"""

# Rows, not times, say what the clearance was given for: the first row that orders after its own ends it, whatever it says.
END_SQL = f"""
    CREATE FUNCTION public.agency_clearance_end(p_clearance {CLEARANCES}, OUT o_kind text, OUT o_at timestamptz)
    LANGUAGE sql STABLE {SEC} AS $$
        SELECT CASE WHEN c.at < p_clearance.valid_until THEN 'changed' ELSE 'expired' END,
               LEAST(c.at, p_clearance.valid_until)
        FROM (SELECT LEAST(
            (SELECT min(later.verified_at) FROM public.agency_payee_verifications later
             JOIN public.agency_payee_verifications own ON own.id = p_clearance.payee_verification_id
             WHERE later.agency_id = own.agency_id AND (later.verified_at, later.id) > (own.verified_at, own.id)),
            (SELECT min(later.effective_from) FROM {POLICY} later JOIN {POLICY} own
             ON own.id = p_clearance.approver_policy_id
             WHERE (later.effective_from, later.id) > (own.effective_from, own.id)),
            -- the owner's row is gone, or a later one has its number (after a restore): nothing shows who approved
            (SELECT p_clearance.valid_from WHERE NOT EXISTS (
                SELECT 1 FROM {POLICY} own WHERE own.id = p_clearance.approver_policy_id
                  AND own.effective_from <= p_clearance.valid_from))) AS at) c
    $$
"""

CONDITIONS_SQL = f"""
    CREATE FUNCTION public.agency_payment_conditions(p_invoice public.agency_invoices) RETURNS text[]
    LANGUAGE sql STABLE {SEC} AS $$
        SELECT array_remove(ARRAY[
            CASE public.agency_funds_hold(p_invoice.agency_id) WHEN 'suspended' THEN 'agency_suspended'
                WHEN 'for_cause_hold' THEN 'for_cause_hold' END,
            CASE WHEN (public.agency_portal_access(p_invoice.agency_id) IN ('full', 'restricted')) IS NOT TRUE
                THEN 'agency_closed' END,
            CASE WHEN public.agency_verified(p_invoice.agency_id) IS NOT TRUE THEN 'agency_unverified'
                WHEN a.o_available IS NOT TRUE THEN 'country_not_enabled'
                WHEN (p_invoice.currency = ANY (a.o_currencies)) IS NOT TRUE THEN 'currency_not_enabled' END,
            CASE WHEN COALESCE((SELECT b.available_minor FROM public.agency_invoice_balance(p_invoice.agency_id) b
                                WHERE b.currency = p_invoice.currency), 0) < 0 THEN 'negative_balance' END], NULL)
        FROM public.agency_payout_availability(p_invoice.agency_id) a
    $$
"""

# The one place that says what a transfer lacks. p_corrects: the report it corrects; p_key: its reference. A voided payment of
# this invoice counts as corrected too, whoever writes next and in whatever form, and so does a report that named this
# reference and that the owner decided was not this invoice's.
PROBLEMS_SQL = f"""
    CREATE FUNCTION public.agency_transfer_problems(p_invoice public.agency_invoices, p_day date, p_at timestamptz,
        p_signed boolean, p_corrects uuid, p_key text, OUT o_value text, OUT o_clearance uuid, OUT o_checks text[])
    LANGUAGE plpgsql STABLE {SEC} AS $$
    DECLARE v_start timestamptz := COALESCE(p_at, p_day::timestamp AT TIME ZONE '{INDIA}');
            v_end timestamptz := COALESCE(p_at + interval '1 minute', (p_day + 1)::timestamp AT TIME ZONE '{INDIA}');
            v_old record;
            v_refused uuid[] := ARRAY(
                SELECT x.id FROM {EXCEPTIONS} x JOIN {RESOLUTIONS} d ON d.exception_id = x.id
                WHERE x.invoice_id = p_invoice.id AND d.outcome = 'not_this_invoice' AND EXISTS (
                    SELECT 1 FROM {EXCEPTIONS} named WHERE named.reference_key = p_key
                    AND COALESCE(named.first_report_id, named.id) = COALESCE(x.first_report_id, x.id)));
    BEGIN
        SELECT w.id, w.value INTO o_clearance, o_value FROM (
            SELECT c.id, c.attempt, CASE
                WHEN e.o_at <= c.valid_from OR v_start >= e.o_at OR v_end <= c.valid_from THEN 'none'
                WHEN p_at IS NOT NULL AND v_start >= c.valid_from AND v_end <= e.o_at THEN 'shown'
                ELSE 'not_shown' END AS value
            FROM {CLEARANCES} c CROSS JOIN LATERAL public.agency_clearance_end(c) e
            WHERE c.invoice_id = p_invoice.id) w
        ORDER BY array_position(ARRAY[{_q(VALUES)}], w.value), w.attempt DESC LIMIT 1;
        o_checks := CASE WHEN o_value IS NULL THEN ARRAY['not_cleared'] WHEN o_value = 'none' THEN ARRAY['outside_clearance']
                         WHEN o_value = 'not_shown' THEN ARRAY['time_not_shown'] ELSE ARRAY[]::text[] END;
        o_value := COALESCE(o_value, 'none');
        IF o_value = 'none' THEN
            o_clearance := NULL;
        END IF;
        IF p_signed IS NOT TRUE THEN  -- nobody approved this day and time
            o_checks := o_checks || 'not_signed'::text;
            o_value := CASE o_value WHEN 'shown' THEN 'not_shown' ELSE o_value END;
        END IF;
        o_checks := o_checks || public.agency_payment_conditions(p_invoice);
        IF p_corrects IS NOT NULL OR cardinality(v_refused) > 0 OR EXISTS (
                SELECT 1 FROM {PAID} p JOIN {VOIDS} v ON v.payment_id = p.id WHERE p.invoice_id = p_invoice.id) THEN
            o_value := CASE o_value WHEN 'shown' THEN 'not_shown' ELSE o_value END;
            FOR v_old IN
                SELECT x."authorization" AS value, x.failed_checks,
                       EXISTS (SELECT 1 FROM {RESOLUTIONS} d WHERE d.exception_id = x.id) AS decided
                FROM {EXCEPTIONS} x WHERE x.id = p_corrects OR x.id = ANY (v_refused) OR x.id IN (
                    SELECT p.exception_id FROM {PAID} p JOIN {VOIDS} v ON v.payment_id = p.id
                    WHERE p.invoice_id = p_invoice.id) ORDER BY x.recorded_at, x.id LOOP
                IF v_old.value = 'none' THEN
                    o_value := 'none';
                END IF;
                -- every reason stays; one that allows no payment stays until the owner has decided
                o_checks := o_checks || ARRAY(
                    SELECT f.code FROM unnest(v_old.failed_checks) WITH ORDINALITY f (code, n)
                    WHERE f.code <> ALL (o_checks) AND f.code <> 'corrected'
                      AND NOT (v_old.decided AND f.code = ANY (ARRAY[{_q(BLOCKING)}])) ORDER BY f.n);
            END LOOP;
            o_checks := o_checks || 'corrected'::text;
        END IF;
    END $$
"""

# reported, not corrected, without a payment record, and not decided to be another invoice's
PENDING_SQL = f"""
    CREATE FUNCTION public.agency_transfers_pending(p_invoice uuid) RETURNS SETOF {EXCEPTIONS}
    LANGUAGE sql STABLE {SEC} AS $$
        SELECT x.* FROM {EXCEPTIONS} x WHERE x.invoice_id = p_invoice
          AND NOT EXISTS (SELECT 1 FROM {EXCEPTIONS} n WHERE n.corrects = x.id)
          AND NOT EXISTS (SELECT 1 FROM {PAID} p WHERE p.exception_id = x.id)
          AND NOT EXISTS (SELECT 1 FROM {RESOLUTIONS} d WHERE d.exception_id = x.id AND d.outcome = 'not_this_invoice')
        ORDER BY x.recorded_at, x.id
    $$
"""

# A conflict ends with the owner's `not_this_invoice`, or with `confirmed` once the reference has moved here. Where a
# payment once held it, it never moves: `confirmed` then frees the other invoice, and this one stays without a payment.
BLOCKED_SQL = f"""
    CREATE FUNCTION public.agency_reference_blocked(p_invoice uuid) RETURNS boolean LANGUAGE sql STABLE {SEC} AS $$
        SELECT EXISTS (
            SELECT 1 FROM {EXCEPTIONS} x LEFT JOIN {RESOLUTIONS} d ON d.exception_id = x.id
            WHERE 'reference_conflict' = ANY (x.failed_checks)
              AND (x.invoice_id = p_invoice OR p_invoice = ANY (x.other_invoice_ids))
              AND NOT EXISTS (SELECT 1 FROM {EXCEPTIONS} n WHERE n.corrects = x.id)
              AND (d.id IS NULL OR (d.outcome = 'confirmed' AND NOT EXISTS (
                      SELECT 1 FROM {REFERENCES} r WHERE r.reference_key = x.reference_key
                      AND (r.invoice_id = x.invoice_id OR r.first_payment_id IS NOT NULL)))))
    $$
"""

# The newest clearance. A decision about a reported transfer never ends it: `not_this_invoice` says nothing about the
# transfer that was cleared, which may still be on its way. Only its release will.
CURRENT_SQL = f"""
    CREATE FUNCTION public.agency_clearance_current(p_invoice uuid) RETURNS SETOF {CLEARANCES}
    LANGUAGE sql STABLE {SEC} AS $$
        SELECT c.* FROM {CLEARANCES} c WHERE c.invoice_id = p_invoice ORDER BY c.attempt DESC LIMIT 1
    $$
"""

# why this invoice is neither payable, nor cleared again, nor invalidated; NULL: nothing of this is open
STATE_SQL = f"""
    CREATE FUNCTION public.agency_invoice_transfer_state(p_invoice uuid) RETURNS text LANGUAGE sql STABLE {SEC} AS $$
        SELECT CASE WHEN public.agency_reference_blocked(p_invoice) THEN 'reference_conflict'
                    WHEN EXISTS (SELECT 1 FROM public.agency_transfers_pending(p_invoice)) THEN 'transfer_reported'
                    WHEN EXISTS (SELECT 1 FROM public.agency_clearance_current(p_invoice)) THEN 'clearance_open' END
    $$
"""

# After the invoice's lock, which is what adds a reference to it. Always in the same order.
LOCK_SQL = f"""
    CREATE FUNCTION public.agency_references_lock(p_invoice uuid, p_key text) RETURNS void LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_lock integer;
    BEGIN
        FOR v_lock IN SELECT DISTINCT hashtext(k.key) FROM (
                SELECT p_key AS key UNION SELECT x.reference_key FROM {EXCEPTIONS} x WHERE x.invoice_id = p_invoice
                UNION SELECT r.reference_key FROM {REFERENCES} r WHERE r.invoice_id = p_invoice) k
                WHERE k.key IS NOT NULL ORDER BY 1 LOOP
            PERFORM pg_advisory_xact_lock({PAYMENTS.REFERENCE_LOCK}, v_lock);
        END LOOP;
    END $$
"""

# After a decision: each reference of the decided chain goes to the invoice the owner confirmed it for, or becomes free.
# It stays where it is while a report that ever named it is undecided, and for good once a payment held it.
SETTLE_SQL = f"""
    CREATE FUNCTION public.agency_references_settle(p_exception uuid) RETURNS void LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_claim {REFERENCES}%ROWTYPE; v_mine {EXCEPTIONS}%ROWTYPE;
    BEGIN
        FOR v_claim IN
            SELECT r.* FROM {REFERENCES} r WHERE r.first_payment_id IS NULL AND r.reference_key IN (
                SELECT x.reference_key FROM {EXCEPTIONS} x JOIN {EXCEPTIONS} own ON own.id = p_exception
                WHERE COALESCE(x.first_report_id, x.id) = COALESCE(own.first_report_id, own.id))
            ORDER BY r.reference_key FOR UPDATE LOOP
            CONTINUE WHEN EXISTS (
                SELECT 1 FROM {EXCEPTIONS} named
                JOIN {EXCEPTIONS} x ON COALESCE(x.first_report_id, x.id) = COALESCE(named.first_report_id, named.id)
                WHERE named.reference_key = v_claim.reference_key
                  AND NOT EXISTS (SELECT 1 FROM {EXCEPTIONS} n WHERE n.corrects = x.id)
                  AND NOT EXISTS (SELECT 1 FROM {RESOLUTIONS} d WHERE d.exception_id = x.id));
            SELECT x.* INTO v_mine FROM {EXCEPTIONS} x JOIN {RESOLUTIONS} d ON d.exception_id = x.id
            WHERE x.reference_key = v_claim.reference_key AND d.outcome = 'confirmed'
              AND NOT EXISTS (SELECT 1 FROM {EXCEPTIONS} n WHERE n.corrects = x.id);
            IF FOUND THEN
                UPDATE {REFERENCES} SET invoice_id = v_mine.invoice_id, exception_id = v_mine.id
                WHERE reference_key = v_claim.reference_key;
            ELSE
                DELETE FROM {REFERENCES} WHERE reference_key = v_claim.reference_key;
            END IF;
        END LOOP;
    END $$
"""

# ── the rules for every writer, the owner of the tables too ───────────────────────────────

GUARD_SQL = f"""
    CREATE FUNCTION {GUARD} RETURNS trigger LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_row jsonb := to_jsonb(NEW); v_actions text[]; v_target text; v_actor uuid; v_kind text; v_at timestamptz;
    BEGIN
        IF TG_TABLE_NAME = 'agency_invoice_clearance_ends' THEN
            SELECT e.o_kind, e.o_at INTO v_kind, v_at FROM {CLEARANCES} c
            CROSS JOIN LATERAL public.agency_clearance_end(c) e WHERE c.id = (v_row ->> 'clearance_id')::uuid;
            IF (v_row ->> 'kind' = v_kind AND (v_row ->> 'ended_at')::timestamptz = v_at
                AND v_at <= clock_timestamp()) IS NOT TRUE THEN
                RAISE EXCEPTION 'a clearance ends by the clock or by a change, never by this row' {REFUSE};
            END IF;
            RETURN NEW;
        END IF;
        v_actor := COALESCE(v_row ->> 'actor_user_id', v_row ->> 'cleared_by')::uuid;
        v_target := CASE TG_TABLE_NAME WHEN 'agency_transfer_exception_resolutions'
            THEN 'agency-transfer-exception:' || (v_row ->> 'exception_id')
            ELSE 'agency-invoice:' || (v_row ->> 'invoice_id') END;
        v_actions := CASE TG_TABLE_NAME WHEN 'agency_invoice_clearances' THEN ARRAY['{CLEAR_ACTION}']
            WHEN 'agency_transfer_exception_resolutions' THEN ARRAY['{RESOLVE_ACTION}']
            WHEN 'agency_transfer_exceptions'
            THEN ARRAY['{REPORT_ACTION}', '{PAYMENTS.PAY_ACTION}', '{PAYMENTS.CORRECT_ACTION}'] END;
        IF TG_TABLE_NAME = 'agency_transfer_exceptions' AND v_row ->> 'grant_id' IS NULL
           AND (SELECT s.state FROM public.stepup_enforcement s) = 'draft' AND NOT EXISTS (
               SELECT 1 FROM public.stepup_grants g WHERE g.consumed_txid = pg_current_xact_id_if_assigned()) THEN
            RETURN NEW;  -- a payment as draft still takes it; the table marks it not_signed
        END IF;
        -- id and time of the transaction both: a restored database reuses transaction ids (0117)
        IF NOT EXISTS (SELECT 1 FROM public.stepup_grants g
                       WHERE g.id = (v_row ->> 'grant_id')::uuid AND g.action = ANY (v_actions) AND g.target = v_target
                         AND g.user_id = v_actor AND g.claimed_at IS NOT NULL
                         AND (TG_TABLE_NAME = 'agency_transfer_exceptions' OR g.user_id = ({POLICY_NOW}))
                         AND g.consumed_txid = pg_current_xact_id_if_assigned() AND g.consumed_at = now()) THEN
            RAISE EXCEPTION 'the recorded administrator is not the one who gave the passkey (%)', TG_TABLE_NAME {REFUSE};
        END IF;
        RETURN NEW;
    END $$
"""

PAYMENT_GUARD_SQL = f"""
    CREATE FUNCTION {PAYMENT_GUARD} RETURNS trigger LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_fits boolean;
    BEGIN
        IF NEW.exception_id IS NOT NULL THEN  -- of this transfer, and not one that allows no payment
            SELECT x.invoice_id = NEW.invoice_id AND x.reference_key = public.agency_reference_key(NEW.reference)
                   AND x.paid_on = NEW.paid_on AND x.transferred_at IS NOT DISTINCT FROM NEW.transferred_at
                   AND x.amount_minor = NEW.amount_minor AND x.currency = NEW.currency
                   AND d.outcome IS DISTINCT FROM 'not_this_invoice'
                   AND (d.outcome = 'confirmed' OR NOT x.failed_checks && ARRAY[{_q(BLOCKING)}])
              INTO v_fits FROM {EXCEPTIONS} x LEFT JOIN {RESOLUTIONS} d ON d.exception_id = x.id
             WHERE x.id = NEW.exception_id;
        ELSE  -- nothing is missing
            SELECT p.o_checks = '{{}}' AND p.o_clearance = NEW.clearance_id INTO v_fits FROM public.agency_invoices i
            CROSS JOIN LATERAL public.agency_transfer_problems(i, NEW.paid_on, NEW.transferred_at, EXISTS (
                SELECT 1 FROM public.stepup_grants g WHERE g.action IN ('{PAYMENTS.PAY_ACTION}', '{PAYMENTS.CORRECT_ACTION}')
                AND g.target = 'agency-invoice:' || NEW.invoice_id AND g.user_id = NEW.recorded_by
                AND g.claimed_at IS NOT NULL AND g.consumed_txid = pg_current_xact_id_if_assigned()
                AND g.consumed_at = now()), NULL, public.agency_reference_key(NEW.reference)) p WHERE i.id = NEW.invoice_id;
        END IF;
        IF v_fits IS NOT TRUE THEN
            RAISE EXCEPTION 'an agency payment needs the owner''s clearance or its own exception' {REFUSE};
        END IF;
        RETURN NEW;
    END $$
"""

# 0106's claim, for a reference that a report may hold
_CLAIM = PAYMENTS.TRIGGER_SQL[PAYMENTS.TRIGGER_SQL.index(f"CREATE FUNCTION {PAYMENTS.CLAIM}"):
                              PAYMENTS.TRIGGER_SQL.index(f"CREATE FUNCTION {PAYMENTS.RELEASE}")].rstrip().rstrip(";")
OLD_CLAIM_SQL = "    " + _once(_CLAIM, "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
CLAIM_SQL = _once(OLD_CLAIM_SQL, "k text := upper(NEW.reference);", "k text := public.agency_reference_key(NEW.reference);")
CLAIM_SQL = _once(CLAIM_SQL, "        ELSIF NEW.corrects_payment_id IS NULL THEN", """\
        ELSIF r.first_payment_id IS NULL THEN  -- a report of this invoice held it: from here on, its payment
            UPDATE public.agency_invoice_payment_references SET first_payment_id = NEW.id, live_payment_id = NEW.id
            WHERE reference_key = k;
            RETURN NULL;
        ELSIF NEW.corrects_payment_id IS NULL THEN""")

# ── what the owner and the administrators do ────────────────────────────────────────────

_LOCKS = f"""        PERFORM 1 FROM public.agencies g WHERE g.id = i.agency_id FOR SHARE;  -- 0106's order
        PERFORM pg_advisory_xact_lock({PAYMENTS.LOCK_SPACE}, hashtext(i.agency_id::text));
        SELECT * INTO i FROM public.agency_invoices WHERE id = i.id FOR UPDATE;
"""
_PAYMENTS_OPEN = ("public.agency_finance_switch_on('payments') "
                  "AND cardinality(public.agency_payment_safeguards_missing()) = 0")  # unknown is closed
_TODAY = f"(clock_timestamp() AT TIME ZONE '{INDIA}')::date"


def _says(result: str) -> str:
    return f"RETURN jsonb_build_object('result', {result});"


def _time_bad(day: str, at: str) -> str:
    return (f"{day} IS NULL OR {day} > {_TODAY} OR {day} < DATE '2020-01-01' OR ({at} IS NOT NULL AND ("
            f"extract(epoch FROM {at}) % 60 <> 0 OR {at} > clock_timestamp()\n"
            f"               OR ({at} AT TIME ZONE '{INDIA}')::date <> {day}))")


def _alert(severity: str, kind: str, context: str) -> str:
    return (f"INSERT INTO public.system_alerts (source, severity, message, context) VALUES ('admin', '{severity}', "
            f"'{kind}',\n            jsonb_strip_nulls(jsonb_build_object('kind', '{kind}', {context})));")


# what a clearance is given for, from the stored rows: signed, and shown before it is signed
_SIGN = """jsonb_build_object('invoice_number', i.invoice_number, 'agency', i.agency_id,
                'amount_minor', i.amount_minor, 'currency', i.currency, 'payee_verification', (
                    SELECT v.id FROM public.agency_payee_verifications v WHERE v.agency_id = i.agency_id
                    ORDER BY v.verified_at DESC, v.id DESC LIMIT 1))"""

CLEAR_SQL = f"""
    CREATE FUNCTION public.agency_invoice_clear(p_invoice uuid) RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
    DECLARE i public.agency_invoices%ROWTYPE; v_open text; v_checks text[]; v_verification uuid; v_policy bigint;
            v_result text; v_grant uuid; v_actor uuid; v_new {CLEARANCES}%ROWTYPE; v_now timestamptz;
    BEGIN
{_RECORDS.isolation_guard("agency_invoice_clear")}\
        SELECT * INTO i FROM public.agency_invoices WHERE id = p_invoice;
        IF NOT FOUND THEN
            {_says("'not_found'")}
        END IF;
{_LOCKS}\
        v_open := public.agency_invoice_transfer_state(i.id);
        IF i.state <> 'approved' THEN
            {_says("'invalid_state'")}
        ELSIF EXISTS (SELECT 1 FROM {PAID} p WHERE p.invoice_id = i.id) THEN  -- the next record is a correction (0106)
            {_says("'payment_recorded'")}
        ELSIF v_open = 'clearance_open' THEN  -- also when it has ended: a transfer may be on its way
            RETURN (SELECT jsonb_build_object('result', CASE WHEN e.o_at > clock_timestamp() THEN 'already_cleared'
                                                             ELSE 'clearance_' || e.o_kind END)
                    FROM public.agency_clearance_current(i.id) c CROSS JOIN LATERAL public.agency_clearance_end(c) e);
        ELSIF v_open IS NOT NULL THEN
            {_says("v_open")}
        ELSIF ({_PAYMENTS_OPEN}) IS NOT TRUE THEN
            {_says("'payments_disabled'")}
        END IF;
        v_checks := public.agency_payment_conditions(i);
        IF cardinality(v_checks) > 0 THEN
            {_says("v_checks[1]")}
        END IF;
        SELECT v.id INTO v_verification FROM public.agency_payee_verifications v WHERE v.agency_id = i.agency_id
        ORDER BY v.verified_at DESC, v.id DESC LIMIT 1;  -- the same as in _SIGN: under the lock of the agency
        SELECT a.o_result, a.o_grant, a.o_actor INTO v_result, v_grant, v_actor
        FROM public.ledger_settlement_owner_grant('{CLEAR_ACTION}', 'agency-invoice:' || i.id,
            {_SIGN},
            'agency_invoice_clearances.insert') a;
        IF v_result <> 'ok' THEN
            {_says("v_result")}  -- the caller rolls back: the grant stays unspent
        END IF;
        SELECT r.id INTO v_policy FROM {POLICY} r WHERE r.effective_from <= now()
        ORDER BY r.effective_from DESC, r.id DESC LIMIT 1;  -- the row the owner step above decided by
        v_now := clock_timestamp();
        INSERT INTO {CLEARANCES} (invoice_id, attempt, currency, amount_minor, payee_verification_id, approver_policy_id,
                                  valid_from, valid_until, bank_remark, cleared_by, grant_id)
        SELECT i.id, 1 + (SELECT count(*) FROM {CLEARANCES} c WHERE c.invoice_id = i.id), i.currency, i.amount_minor,
               v_verification, v_policy, v_now, v_now + interval '24 hours',
               'HC' || upper(left(replace(gen_random_uuid()::text, '-', ''), 10)), v_actor, v_grant
        RETURNING * INTO v_new;
        INSERT INTO {EVENTS} (invoice_id, action, from_state, to_state, actor_user_id)
        VALUES (i.id, 'cleared', i.state, i.state, v_actor);
        RETURN jsonb_build_object('result', 'cleared', 'valid_from', v_new.valid_from, 'valid_until', v_new.valid_until,
                                  'bank_remark', v_new.bank_remark);
    END $$
"""

# Two values, both the owner's: a transfer within India and one abroad. NULL: not set, so nothing is released.
CLEARANCE_RELEASE_SQL = f"""
    CREATE FUNCTION public.agency_invoice_clearance_release(p_invoice uuid, p_release jsonb) RETURNS jsonb
    LANGUAGE sql STABLE {SEC} AS $$ SELECT jsonb_build_object('result', 'waiting_time_not_set') $$
"""

CHECK_SQL = f"""
    CREATE FUNCTION public.agency_invoice_clearance_check(p_invoice uuid) RETURNS jsonb LANGUAGE plpgsql STABLE {SEC} AS $$
    DECLARE i public.agency_invoices%ROWTYPE; c {CLEARANCES}%ROWTYPE; v_open text; v_checks text[]; v_kind text;
            v_end timestamptz; v_result text;
            v_minute timestamptz := to_timestamp(floor(extract(epoch FROM clock_timestamp()) / 60) * 60);
    BEGIN
        SELECT * INTO i FROM public.agency_invoices WHERE id = p_invoice;
        IF NOT FOUND THEN
            {_says("'not_found'")}
        END IF;
        v_open := public.agency_invoice_transfer_state(i.id);
        SELECT x.* INTO c FROM public.agency_clearance_current(i.id) x;
        IF c.id IS NOT NULL THEN
            SELECT e.o_kind, e.o_at INTO v_kind, v_end FROM public.agency_clearance_end(c) e;
            v_checks := public.agency_payment_conditions(i);
        END IF;
        v_result := CASE
            WHEN i.state <> 'approved' THEN 'invalid_state'
            WHEN EXISTS (SELECT 1 FROM {PAID} p WHERE p.invoice_id = i.id) THEN 'payment_recorded'  -- also voided
            WHEN v_open IS DISTINCT FROM 'clearance_open' THEN COALESCE(v_open, 'not_cleared')
            WHEN v_minute + interval '1 minute' > v_end THEN 'clearance_' || v_kind  -- the bank's minute must fit
            WHEN v_minute < c.valid_from THEN 'wait'
            WHEN ({_PAYMENTS_OPEN}) IS NOT TRUE THEN 'payments_disabled'
            WHEN cardinality(v_checks) > 0 THEN v_checks[1]
            WHEN v_end IS NULL OR v_checks IS NULL THEN 'not_cleared'
            ELSE 'ok' END;
        RETURN jsonb_build_object('result', v_result, 'sign', {_SIGN}) || CASE WHEN c.id IS NULL THEN '{{}}'::jsonb ELSE
            jsonb_build_object('clearance', jsonb_build_object('valid_from', c.valid_from, 'valid_until', c.valid_until,
                'ends_at', v_end, 'bank_remark', c.bank_remark, 'amount_minor', c.amount_minor, 'currency', c.currency)) END;
    END $$
"""

NOTE_SQL = f"""
    CREATE FUNCTION {NOTE} RETURNS integer LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_noted integer;
    BEGIN
{_RECORDS.isolation_guard("agency_clearance_ends_note")}\
        WITH noted AS (
            INSERT INTO {ENDS} (clearance_id, kind, ended_at)
            SELECT c.id, e.o_kind, e.o_at FROM {CLEARANCES} c CROSS JOIN LATERAL public.agency_clearance_end(c) e
            WHERE e.o_at <= clock_timestamp() AND NOT EXISTS (SELECT 1 FROM {ENDS} n WHERE n.clearance_id = c.id)
            ORDER BY c.recorded_at, c.id ON CONFLICT DO NOTHING RETURNING clearance_id, kind, ended_at)
        INSERT INTO {EVENTS} (invoice_id, action, from_state, to_state, note)
        SELECT i.id, 'clearance_' || n.kind, i.state, i.state,
               'ended at ' || to_char(n.ended_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')
        FROM noted n JOIN {CLEARANCES} c ON c.id = n.clearance_id JOIN public.agency_invoices i ON i.id = c.invoice_id;
        GET DIAGNOSTICS v_noted = ROW_COUNT;
        RETURN v_noted;
    END $$
"""

_REPORT_KEYS = ("currency", "amount_minor", "reference", "paid_on", "transferred_at", "reason", "documents", "corrects")
_REASON_BAD = "v_reason IS NULL OR char_length(v_reason) > 500 OR v_reason ~ '[[:cntrl:]]'"
_SALTED = "encode(sha256(convert_to(v_salt || ':' || v_reason, 'UTF8')), 'hex')"
_SALT = "replace(gen_random_uuid()::text, '-', '')"

REPORT_SQL = f"""
    CREATE FUNCTION public.agency_transfer_report(p_invoice uuid, p_record jsonb) RETURNS jsonb
    LANGUAGE plpgsql {SEC} AS $$
    DECLARE i public.agency_invoices%ROWTYPE; v_docs jsonb := p_record -> 'documents'; v_day date; v_at timestamptz;
            v_ref text := btrim(p_record ->> 'reference'); v_key text := public.agency_reference_key(v_ref);
            v_reason text := nullif(btrim(p_record ->> 'reason'), ''); v_salt text := {_SALT};
            v_old {EXCEPTIONS}%ROWTYPE; v_claim {REFERENCES}%ROWTYPE; v_grant uuid; v_actor uuid; v_value text;
            v_clearance uuid; v_checks text[]; v_others uuid[]; v_new uuid; v_chain uuid;
    BEGIN
{_RECORDS.isolation_guard("agency_transfer_report")}\
        IF (jsonb_typeof(p_record) = 'object' AND p_record ?& ARRAY[{_q(_REPORT_KEYS)}]
            AND p_record - ARRAY[{_q(_REPORT_KEYS)}] = '{{}}'::jsonb
            AND jsonb_typeof(p_record -> 'amount_minor') = 'number' AND p_record ->> 'amount_minor' ~ '^[1-9][0-9]{{0,15}}$'
            AND p_record ->> 'paid_on' ~ '^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}$'
            AND pg_input_is_valid(p_record ->> 'paid_on', 'date')
            AND (jsonb_typeof(p_record -> 'transferred_at') = 'null' OR (jsonb_typeof(p_record -> 'transferred_at') = 'number'
                 AND p_record ->> 'transferred_at' ~ '^[1-9][0-9]{{0,10}}$'))
            AND (jsonb_typeof(p_record -> 'corrects') = 'null' OR (jsonb_typeof(p_record -> 'corrects') = 'string'
                 AND pg_input_is_valid(p_record ->> 'corrects', 'uuid')))
            AND jsonb_typeof(v_docs) = 'array') IS NOT TRUE THEN
            {_says("'bad_request'")}
        END IF;
        v_day := (p_record ->> 'paid_on')::date;
        v_at := to_timestamp((p_record ->> 'transferred_at')::bigint);
        IF jsonb_array_length(v_docs) = 0 OR {OWNER.DOCUMENTS_BAD}
           OR {_time_bad("v_day", "v_at")}
           OR v_ref IS NULL OR char_length(v_ref) NOT BETWEEN 1 AND 64 OR v_ref ~ '[[:cntrl:]]' OR v_key = ''
           OR {_REASON_BAD} THEN
            {_says("'bad_request'")}
        END IF;
        SELECT * INTO i FROM public.agency_invoices WHERE id = p_invoice;
        IF NOT FOUND THEN
            {_says("'not_found'")}
        ELSIF p_record ->> 'currency' IS DISTINCT FROM i.currency OR (p_record ->> 'amount_minor')::bigint <> i.amount_minor THEN
            {_says("'amount_differs'")}  -- what then counts as paid is the owner's rule to make
        END IF;
{_LOCKS}\
        PERFORM public.agency_references_lock(i.id, v_key);
        v_grant := public.stepup_authorize('{REPORT_ACTION}', 'agency-invoice:' || i.id, jsonb_build_object(
            'agency', i.agency_id, 'amount_minor', i.amount_minor, 'currency', i.currency, 'reference', v_ref,
            'paid_on', to_char(v_day, 'YYYY-MM-DD'), 'transferred_at', extract(epoch FROM v_at)::bigint, 'reason', v_reason,
            'documents', public.agency_signed_documents(v_docs), 'corrects', (p_record ->> 'corrects')::uuid),
            'agency_transfer_exceptions.insert');
        IF v_grant IS NULL THEN  -- in draft too
            {_says("'step_up_required'")}
        END IF;
        SELECT g.user_id INTO v_actor FROM public.stepup_grants g WHERE g.id = v_grant;
        IF NOT public.admin_session_hold(v_actor) THEN
            {_says("'not_authorized'")}
        END IF;
        IF p_record ->> 'corrects' IS NOT NULL THEN
            SELECT * INTO v_old FROM {EXCEPTIONS} WHERE id = (p_record ->> 'corrects')::uuid AND invoice_id = i.id;
            IF NOT FOUND THEN
                {_says("'bad_request'")}
            ELSIF EXISTS (SELECT 1 FROM {EXCEPTIONS} n WHERE n.corrects = v_old.id) THEN
                {_says("'already_corrected'")}
            ELSIF EXISTS (SELECT 1 FROM {PAID} p WHERE p.exception_id = v_old.id) THEN
                {_says("'payment_recorded'")}  -- the payment is corrected, not its report
            ELSIF EXISTS (SELECT 1 FROM {RESOLUTIONS} d WHERE d.exception_id = v_old.id) THEN
                {_says("'already_resolved'")}
            END IF;
            v_chain := COALESCE(v_old.first_report_id, v_old.id);
        END IF;
        SELECT * INTO v_claim FROM {REFERENCES} WHERE reference_key = v_key;
        IF EXISTS (SELECT 1 FROM {PAID} p WHERE p.invoice_id = i.id AND public.agency_reference_key(p.reference) = v_key
                   AND (p.id = v_claim.live_payment_id OR p.exception_id IS NOT NULL)) THEN
            {_says("'payment_recorded'")}  -- written down already
        ELSIF EXISTS (SELECT 1 FROM public.agency_transfers_pending(i.id) q WHERE q.reference_key = v_key
                      AND COALESCE(q.first_report_id, q.id) IS DISTINCT FROM v_chain) THEN
            {_says("'already_reported'")}
        END IF;
        SELECT p.o_value, p.o_clearance, p.o_checks INTO v_value, v_clearance, v_checks
        FROM public.agency_transfer_problems(i, v_day, v_at, true, v_old.id, v_key) p;
        v_others := COALESCE(v_old.other_invoice_ids, '{{}}');
        IF v_claim.invoice_id <> i.id THEN
            v_checks := array_remove(v_checks, 'reference_conflict') || 'reference_conflict'::text;
            v_others := array_remove(v_others, v_claim.invoice_id) || v_claim.invoice_id;
        END IF;
        IF i.state = 'paid' OR EXISTS (SELECT 1 FROM public.agency_transfers_pending(i.id) q
                                       WHERE COALESCE(q.first_report_id, q.id) IS DISTINCT FROM v_chain) THEN
            v_checks := array_remove(v_checks, 'already_paid') || 'already_paid'::text;  -- a second transfer
            v_value := CASE v_value WHEN 'shown' THEN 'not_shown' ELSE v_value END;  -- the owner approved one of the two
        ELSIF i.state <> 'approved' THEN
            v_checks := array_remove(v_checks, 'invoice_not_approved') || 'invoice_not_approved'::text;
        END IF;
        INSERT INTO {EXCEPTIONS} (invoice_id, currency, amount_minor, reference, reference_key, paid_on, transferred_at,
            documents, "authorization", clearance_id, failed_checks, other_invoice_ids, corrects, first_report_id, reason,
            reason_salt, reason_sha256, actor_user_id, grant_id)
        VALUES (i.id, i.currency, i.amount_minor, v_ref, v_key, v_day, v_at, v_docs, v_value, v_clearance, v_checks,
                v_others, v_old.id, v_chain, v_reason, v_salt, {_SALTED}, v_actor, v_grant)
        RETURNING id INTO v_new;
        INSERT INTO {REFERENCES} (reference_key, invoice_id, exception_id) VALUES (v_key, i.id, v_new)
        ON CONFLICT (reference_key) DO NOTHING;  -- the first one holds it
        INSERT INTO {EVENTS} (invoice_id, action, from_state, to_state, actor_user_id)
        VALUES (i.id, 'transfer_reported', i.state, i.state, v_actor);
        {_alert("error", EXCEPTION_KIND, '''\'invoice_id', i.id, 'exception_id', v_new, 'authorization', v_value,
            'failed_checks', array_to_string(v_checks, ','), 'other_invoice_id', nullif(array_to_string(v_others, ','), '')''')}
        RETURN jsonb_build_object('result', 'reported', 'exception', v_new, 'authorization', v_value,
                                  'failed_checks', to_jsonb(v_checks));
    END $$
"""

RESOLVE_SQL = f"""
    CREATE FUNCTION public.agency_transfer_exception_resolve(p_exception uuid, p_decision jsonb) RETURNS jsonb
    LANGUAGE plpgsql {SEC} AS $$
    DECLARE x {EXCEPTIONS}%ROWTYPE; i public.agency_invoices%ROWTYPE; v_docs jsonb := p_decision -> 'documents';
            v_outcome text := p_decision ->> 'outcome'; v_reason text := nullif(btrim(p_decision ->> 'reason'), '');
            v_salt text := {_SALT}; v_result text; v_grant uuid; v_actor uuid;
    BEGIN
{_RECORDS.isolation_guard("agency_transfer_exception_resolve")}\
        IF (jsonb_typeof(p_decision) = 'object' AND p_decision - ARRAY['outcome', 'reason', 'documents'] = '{{}}'::jsonb
            AND v_outcome IN ('confirmed', 'not_this_invoice') AND jsonb_typeof(v_docs) = 'array') IS NOT TRUE THEN
            {_says("'bad_request'")}
        ELSIF jsonb_array_length(v_docs) = 0 OR {OWNER.DOCUMENTS_BAD}
           OR {_REASON_BAD} THEN
            {_says("'bad_request'")}
        END IF;
        SELECT * INTO x FROM {EXCEPTIONS} WHERE id = p_exception;
        IF NOT FOUND THEN
            {_says("'not_found'")}
        END IF;
        SELECT * INTO i FROM public.agency_invoices WHERE id = x.invoice_id;
{_LOCKS}\
        PERFORM public.agency_references_lock(i.id, x.reference_key);
        IF EXISTS (SELECT 1 FROM {EXCEPTIONS} n WHERE n.corrects = x.id) THEN  -- only the newest is decided
            {_says("'already_corrected'")}
        ELSIF EXISTS (SELECT 1 FROM {RESOLUTIONS} d WHERE d.exception_id = x.id) THEN
            {_says("'already_resolved'")}
        ELSIF v_outcome = 'not_this_invoice' AND EXISTS (SELECT 1 FROM {PAID} p WHERE p.exception_id = x.id) THEN
            {_says("'payment_recorded'")}
        ELSIF v_outcome = 'confirmed' AND EXISTS (  -- one transfer is one invoice's
                SELECT 1 FROM {EXCEPTIONS} o JOIN {RESOLUTIONS} d ON d.exception_id = o.id
                WHERE o.reference_key = x.reference_key AND o.invoice_id <> i.id AND d.outcome = 'confirmed'
                  AND NOT EXISTS (SELECT 1 FROM {EXCEPTIONS} n WHERE n.corrects = o.id)) THEN
            {_says("'reference_conflict'")}
        END IF;
        SELECT a.o_result, a.o_grant, a.o_actor INTO v_result, v_grant, v_actor
        FROM public.ledger_settlement_owner_grant('{RESOLVE_ACTION}', 'agency-transfer-exception:' || x.id,
            jsonb_build_object('invoice', i.id, 'agency', i.agency_id, 'amount_minor', x.amount_minor, 'currency', x.currency,
                'reference', x.reference, 'outcome', v_outcome, 'reason', v_reason,
                'documents', public.agency_signed_documents(v_docs)),
            'agency_transfer_exception_resolutions.insert') a;
        IF v_result <> 'ok' THEN
            {_says("v_result")}  -- the caller rolls back: the grant stays unspent
        END IF;
        INSERT INTO {RESOLUTIONS} (exception_id, outcome, documents, reason, reason_salt, reason_sha256, actor_user_id,
                                   grant_id)
        VALUES (x.id, v_outcome, v_docs, v_reason, v_salt, {_SALTED}, v_actor, v_grant);
        PERFORM public.agency_references_settle(x.id);
        INSERT INTO {EVENTS} (invoice_id, action, from_state, to_state, actor_user_id)
        VALUES (i.id, 'transfer_decided', i.state, i.state, v_actor);
        {_says("'resolved'")}
    END $$
"""

LIST_SQL = f"""
    CREATE FUNCTION public.agency_transfer_exceptions_list(p_actor uuid) RETURNS jsonb LANGUAGE plpgsql STABLE {SEC} AS $$
    BEGIN
        IF NOT public.admin_session_present(p_actor) THEN
            RETURN jsonb_build_object('result', 'not_authorized');
        END IF;
        RETURN jsonb_build_object('result', 'ok', 'exceptions', COALESCE((
            SELECT jsonb_agg(w.shown ORDER BY w.is_open DESC, w.recorded_at DESC, w.id) FROM (
                SELECT x.id, x.recorded_at, d.id IS NULL AND n.id IS NULL AS is_open, jsonb_build_object(
                    'id', x.id, 'invoice_id', x.invoice_id, 'agency_id', i.agency_id, 'currency', x.currency,
                    'amount_minor', x.amount_minor, 'reference', x.reference, 'paid_on', to_char(x.paid_on, 'YYYY-MM-DD'),
                    'transferred_at', extract(epoch FROM x.transferred_at)::bigint, 'documents', x.documents,
                    'authorization', x."authorization", 'failed_checks', to_jsonb(x.failed_checks),
                    'other_invoice_ids', to_jsonb(x.other_invoice_ids), 'corrects', x.corrects, 'corrected_by', n.id,
                    'payment_id', p.id, 'reason', x.reason, 'actor_user_id', x.actor_user_id, 'recorded_at', x.recorded_at,
                    'resolution', CASE WHEN d.id IS NOT NULL THEN jsonb_build_object('outcome', d.outcome,
                        'reason', d.reason, 'documents', d.documents, 'actor_user_id', d.actor_user_id,
                        'recorded_at', d.recorded_at) END) AS shown
                FROM {EXCEPTIONS} x JOIN public.agency_invoices i ON i.id = x.invoice_id
                LEFT JOIN {EXCEPTIONS} n ON n.corrects = x.id LEFT JOIN {PAID} p ON p.exception_id = x.id
                LEFT JOIN {RESOLUTIONS} d ON d.exception_id = x.id
                ORDER BY is_open DESC, x.recorded_at DESC, x.id LIMIT 1001) w), '[]'::jsonb));  -- one more than shown
    END $$
"""

# for the administrators' list of invoices: no reason, reference or document, so the invoice's own reading right is enough
SUMMARY_SQL = f"""
    CREATE FUNCTION public.agency_invoice_transfer_summary(p_invoice uuid) RETURNS jsonb LANGUAGE sql STABLE {SEC} AS $$
        SELECT jsonb_build_object(
            'clearance', (SELECT jsonb_build_object('valid_from', c.valid_from, 'valid_until', c.valid_until,
                                                    'ends_at', e.o_at, 'end', e.o_kind, 'bank_remark', c.bank_remark)
                          FROM public.agency_clearance_current(p_invoice) c
                          CROSS JOIN LATERAL public.agency_clearance_end(c) e),
            'exception', (SELECT jsonb_build_object('id', x.id, 'authorization', x."authorization",
                                                    'failed_checks', to_jsonb(x.failed_checks), 'outcome', d.outcome)
                          FROM {EXCEPTIONS} x LEFT JOIN {RESOLUTIONS} d ON d.exception_id = x.id
                          WHERE x.invoice_id = p_invoice ORDER BY x.recorded_at DESC, x.id LIMIT 1))
    $$
"""

# ── the payment record ───────────────────────────────────────────────────────────────

OLD_WRITE_SQL = SESSIONS.NEW_SQL["agency_invoice_payment_write"]
_OLD_ARGS = "p_note text, p_payout_line_ref text)"
_NEW_ARGS = "p_note text, p_payout_line_ref text,\n        p_transferred_at timestamptz, p_documents jsonb)"
WRITE_SQL = _once(OLD_WRITE_SQL, "CREATE OR REPLACE FUNCTION", "CREATE FUNCTION")
WRITE_SQL = _once(WRITE_SQL, _OLD_ARGS, _NEW_ARGS)
WRITE_SQL = _once(WRITE_SQL, "why text := nullif(btrim(p_correction_reason), '');", f"""why text := nullif(btrim(p_correction_reason), '');
            v_docs jsonb := p_documents; v_key text := public.agency_reference_key(p_reference);
            v_report {EXCEPTIONS}%ROWTYPE; v_value text; v_clearance uuid; v_checks text[]; v_exception uuid;
            v_grant uuid; v_reason text; v_salt text := {_SALT};""")
WRITE_SQL = _once(WRITE_SQL, "        IF p_paid_on IS NULL OR p_paid_on > current_date OR p_method IS NULL", f"""\
        IF jsonb_typeof(v_docs) IS DISTINCT FROM 'array' THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::uuid; RETURN;
        ELSIF jsonb_array_length(v_docs) = 0 OR {OWNER.DOCUMENTS_BAD}
           OR {_time_bad("p_paid_on", "p_transferred_at")} OR v_key = '' OR ref ~ '[[:cntrl:]]' THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::uuid; RETURN;
        END IF;
        IF p_method IS NULL""")
_FROM, _TO = "        ELSIF hold = 'suspended' THEN  -- OD-P4: payments held", "        -- the reference lock (docstring)"
WRITE_SQL = (WRITE_SQL[:WRITE_SQL.index(_FROM)] + "        END IF;  -- a hold or a missing condition is recorded, not refused\n"
             + WRITE_SQL[WRITE_SQL.index(_TO):])
WRITE_SQL = _once(WRITE_SQL, "        hold := public.agency_funds_hold(g.id);\n", "")
WRITE_SQL = _once(WRITE_SQL, "c record; b record; new_id uuid; hold text;", "new_id uuid;")
WRITE_SQL = _once(WRITE_SQL, f"PERFORM pg_advisory_xact_lock({PAYMENTS.REFERENCE_LOCK}, hashtext(upper(ref)));",
                  "PERFORM public.agency_references_lock(i.id, v_key);")
WRITE_SQL = _once(WRITE_SQL, "WHERE reference_key = upper(ref);", """WHERE reference_key = v_key;
        IF public.agency_reference_blocked(i.id) THEN  -- both invoices, until the owner has decided
            RETURN QUERY SELECT 'reference_conflict'::text, NULL::uuid; RETURN;
        ELSIF rc.first_payment_id IS NULL AND rc.invoice_id <> i.id THEN  -- reported for another invoice: report it here too
            RETURN QUERY SELECT 'reference_conflict'::text, NULL::uuid; RETURN;
        END IF;""")
WRITE_SQL = _once(WRITE_SQL, "            ELSIF rc.reference_key IS NOT NULL THEN\n",
                  "            ELSIF rc.first_payment_id IS NOT NULL THEN  -- what a report of this invoice holds is no obstacle\n")
WRITE_SQL = _once(WRITE_SQL, "        IF NOT public.admin_session_hold(p_actor) THEN", f"""\
        SELECT q.* INTO v_report FROM public.agency_transfers_pending(i.id) q WHERE q.reference_key = v_key;
        IF FOUND THEN  -- the reported transfer, and nothing else
            IF (v_report.paid_on, v_report.transferred_at, v_report.currency, v_report.amount_minor)
               IS DISTINCT FROM (p_paid_on, p_transferred_at, i.currency, i.amount_minor)
               OR public.agency_signed_documents(v_report.documents) <> public.agency_signed_documents(v_docs) THEN
                RETURN QUERY SELECT 'report_differs'::text, NULL::uuid; RETURN;
            ELSIF v_report.failed_checks && ARRAY[{_q(BLOCKING)}] AND NOT EXISTS (
                    SELECT 1 FROM {RESOLUTIONS} d WHERE d.exception_id = v_report.id AND d.outcome = 'confirmed') THEN
                RETURN QUERY SELECT f.code, NULL::uuid FROM unnest(ARRAY[{_q(BLOCKING)}]) f (code)
                             WHERE f.code = ANY (v_report.failed_checks) LIMIT 1;
                RETURN;
            END IF;
        ELSIF EXISTS (SELECT 1 FROM public.agency_transfers_pending(i.id) q WHERE p_corrects IS NULL OR NOT EXISTS (
                SELECT 1 FROM {RESOLUTIONS} d WHERE d.exception_id = q.id)) THEN  -- that one is settled first
            RETURN QUERY SELECT 'transfer_reported'::text, NULL::uuid; RETURN;
        END IF;
        IF NOT public.admin_session_hold(p_actor) THEN""")
_SIGNED = """'method', p_method, 'reference', ref,
                'paid_on', to_char(p_paid_on, 'YYYY-MM-DD'), 'transferred_at', extract(epoch FROM p_transferred_at)::bigint,
                'documents', public.agency_signed_documents(v_docs)"""
WRITE_SQL = _once(WRITE_SQL, f"PERFORM public.stepup_authorize('{PAYMENTS.PAY_ACTION}'",
                  f"v_grant := public.stepup_authorize('{PAYMENTS.PAY_ACTION}'")
WRITE_SQL = _once(WRITE_SQL, f"PERFORM public.stepup_authorize('{PAYMENTS.CORRECT_ACTION}'",
                  f"v_grant := public.stepup_authorize('{PAYMENTS.CORRECT_ACTION}'")
WRITE_SQL = _once(WRITE_SQL, "jsonb_build_object('method', p_method, 'reference', ref),", f"jsonb_build_object({_SIGNED}),")
WRITE_SQL = _once(WRITE_SQL, "jsonb_build_object('method', p_method, 'reference', ref, 'corrects', p_corrects::text),",
                  f"jsonb_build_object({_SIGNED}, 'corrects', p_corrects::text),")
WRITE_SQL = _once(WRITE_SQL, "        BEGIN\n            INSERT INTO public.agency_invoice_payments (", f"""\
        SELECT x.o_value, x.o_clearance, x.o_checks INTO v_value, v_clearance, v_checks
        FROM public.agency_transfer_problems(i, p_paid_on, p_transferred_at, v_grant IS NOT NULL, v_report.corrects,
                                             v_key) x;
        BEGIN
            v_exception := v_report.id;
            IF v_exception IS NULL AND cardinality(v_checks) > 0 THEN
                v_reason := COALESCE(why, note, 'recorded with the payment');
                INSERT INTO {EXCEPTIONS} (invoice_id, currency, amount_minor, reference, reference_key, paid_on,
                    transferred_at, documents, "authorization", clearance_id, failed_checks, corrects, first_report_id,
                    reason, reason_salt, reason_sha256, actor_user_id, grant_id)
                VALUES (i.id, i.currency, i.amount_minor, ref, v_key, p_paid_on, p_transferred_at, v_docs, v_value,
                        v_clearance, v_checks, cp.exception_id, (SELECT COALESCE(x.first_report_id, x.id)
                            FROM {EXCEPTIONS} x WHERE x.id = cp.exception_id), v_reason, v_salt, {_SALTED}, p_actor, v_grant)
                RETURNING id INTO v_exception;
            END IF;
            INSERT INTO public.agency_invoice_payments (""")
WRITE_SQL = _once(WRITE_SQL, "corrects_payment_id, correction_reason, recorded_by)",
                  "corrects_payment_id, correction_reason, recorded_by,\n"
                  "                    clearance_id, transferred_at, documents, exception_id, failed_checks)")
WRITE_SQL = _once(WRITE_SQL, "p_corrects, why,\n                    p_actor)",
                  "p_corrects, why,\n                    p_actor, v_clearance, p_transferred_at, v_docs, v_exception, v_checks)")
WRITE_SQL = _once(WRITE_SQL, "        RETURN QUERY SELECT 'paid'::text, new_id;", f"""\
        {_alert("info", PAYMENT_KIND, "'invoice_id', i.id, 'payment_id', new_id, 'transferred_at', "
                "extract(epoch FROM p_transferred_at)::bigint")}
        IF v_exception IS NOT NULL AND NOT v_checks <@ COALESCE(v_report.failed_checks, '{{}}') THEN  -- what no report said
            {_alert("error", EXCEPTION_KIND, "'invoice_id', i.id, 'exception_id', v_exception, "
                    "'authorization', v_value, 'failed_checks', array_to_string(v_checks, ',')")}
        END IF;
        RETURN QUERY SELECT 'paid'::text, new_id;""")


def _wrapper(sql: str) -> str:
    return _once(_once(sql, "p_payout_line_ref text)", "p_payout_line_ref text,\n        p_transferred_at timestamptz, "
                 "p_documents jsonb)"), "p_payout_line_ref)", "p_payout_line_ref, p_transferred_at, p_documents)")


RECORD_SQL, CORRECT_SQL = _wrapper(PAYMENTS.RECORD_SQL), _wrapper(PAYMENTS.CORRECT_SQL)

# ── 0138's texts, each with one addition ────────────────────────────────────────────────

OLD_SQL = dict(KEPT.NEW_SQL)
NEW_SQL = {
    "agency_invoice_decide": KEPT._before(
        OLD_SQL["agency_invoice_decide"], "        IF target = 'under_review' AND i.document_state <> 'clean' THEN",
        """        IF target = 'invalidated' AND public.agency_invoice_transfer_state(i.id) IS NOT NULL THEN
            RETURN QUERY SELECT public.agency_invoice_transfer_state(i.id), i.state; RETURN;  -- money may be on its way
        END IF;
"""),
    "agency_invoice_payment_void": _once(
        OLD_SQL["agency_invoice_payment_void"],
        f"        PERFORM pg_advisory_xact_lock({PAYMENTS.REFERENCE_LOCK}, hashtext(upper(pref)));",
        """        IF public.agency_reference_blocked(i.id) THEN
            RETURN QUERY SELECT 'reference_conflict'::text, NULL::uuid; RETURN;
        END IF;""").replace("END IF;  -- the reference lock, as the record", "END IF;"),
    "agency_invoices_guard": KEPT._before(
        OLD_SQL["agency_invoices_guard"], "        -- 'paid' only with a live payment record;",
        """        IF NEW.state = 'invalidated' AND OLD.state = 'approved'
           AND public.agency_invoice_transfer_state(NEW.id) IS NOT NULL THEN
            RAISE EXCEPTION 'an agency invoice with a clearance or a reported transfer is never invalidated'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
"""),
    "agency_invoices_payable": KEPT._before(
        OLD_SQL["agency_invoices_payable"], "          AND COALESCE((SELECT b.available_minor",
        "          AND public.agency_invoice_transfer_state(i.id) IS NULL\n"),
}
# the lock comes first, so that a conflict reported meanwhile is seen
NEW_SQL["agency_invoice_payment_void"] = KEPT._before(
    NEW_SQL["agency_invoice_payment_void"], "        IF public.agency_reference_blocked(i.id) THEN",
    "        PERFORM public.agency_references_lock(i.id, public.agency_reference_key(pref));  -- as the record\n")
NEW_SQL["agency_invoice_payment_void"] = KEPT._before(
    NEW_SQL["agency_invoice_payment_void"], "        RETURN QUERY SELECT 'voided'::text, pay;",
    "        " + _alert("warning", VOID_KIND, "'invoice_id', i.id, 'payment_id', pay") + "\n")


def _md5(sql: str) -> str:
    return hashlib.md5(sql[sql.index("$$") + 2:sql.rindex("$$")].encode()).hexdigest()


# the safeguard list compares these four: the new texts. No entry leaves it here.
SAFEGUARDS = OLD_SQL["agency_payment_safeguards_missing"]
for _name, _sql in NEW_SQL.items():
    SAFEGUARDS = _once(SAFEGUARDS, _md5(OLD_SQL[_name]), _md5(_sql))
NEW_SQL["agency_payment_safeguards_missing"] = SAFEGUARDS

# a decision names the exception, its audit event the invoice
OLD_PROVES_SQL = DECISIONS.PROVES_SQL
_LAST = "('creator.rename', 'streamer_name_changes', NULL, 'streamer_id')"
_CLOSING = "            -- an administrator's invitation has no target yet;"
PROVES_SQL = _once(_once(OLD_PROVES_SQL, _LAST, f"""{_LAST},
            ('{CLEAR_ACTION}', 'agency_invoice_events', 'cleared', 'invoice_id'),
            ('{REPORT_ACTION}', 'agency_invoice_events', 'transfer_reported', 'invoice_id')"""), _CLOSING, f"""\
            OR (p_action = '{RESOLVE_ACTION}' AND p_table = 'agency_invoice_events'
                AND p_row ->> 'action' = 'transfer_decided'
                AND EXISTS (SELECT 1 FROM {EXCEPTIONS} x WHERE x.id::text = split_part(p_target, ':', 2)
                            AND x.invoice_id::text = p_row ->> 'invoice_id'))
{_CLOSING}""")

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; p text; f text; t text; bad text[] := ARRAY[]::text[];
    BEGIN
        FOREACH g IN ARRAY ARRAY[{_q((*ROLES.ALL_RUNTIME, "public"))}] LOOP
            FOREACH t IN ARRAY ARRAY[{_q(TABLES)}] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                    IF has_table_privilege(g, 'public.' || t, p) <> (g = 'hyperchat_readonly' AND p = 'SELECT') THEN
                        bad := bad || format('%s %s on %s', g, p, t);
                    END IF;
                END LOOP;
            END LOOP;
            FOREACH f IN ARRAY ARRAY[{_q((*OPEN, *CLOSED))}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = 'hyperchat_app' AND f IN ({_q(OPEN)})) THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '{revision} stopped: unexpected privileges: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def _stop(what: str, condition: str, why: str) -> str:
    return f"""
        DO $$
        BEGIN
            IF {condition} THEN
                RAISE EXCEPTION '{what} of {revision} stopped: {why} (nothing was changed)';
            END IF;
        END $$
    """


def _action_check(actions) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check, "
               f"ADD CONSTRAINT stepup_challenges_action_check CHECK (action IN ({_q(actions)}))")


def upgrade() -> None:
    op.execute(_stop("upgrade", f"EXISTS (SELECT 1 FROM {PAID}) OR public.agency_finance_switch_on('payments')",
                     "an agency payment is recorded or the payments switch is on"))
    _action_check(ACTIONS)
    op.execute(KEY_SQL)
    for sql in TABLES_SQL:
        op.execute(sql)
    op.execute(_events_sql(NEW_EVENTS, f"{ONE_ACTOR} OR (action IN ({_q(UNNAMED_EVENTS)}) AND actor_user_id IS NULL "
                                       "AND actor_account_id IS NULL)"))
    for table in TABLES:
        op.execute(f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON public.{table} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {table}_append_only_truncate BEFORE TRUNCATE ON public.{table} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"REVOKE ALL ON public.{table} FROM {EVERYONE}")  # 0007's default privileges
        op.execute(f"GRANT SELECT ON public.{table} TO hyperchat_readonly")
    op.execute(f"DROP FUNCTION {PAYMENTS.RECORD}, {PAYMENTS.CORRECT}, {PAYMENTS.WRITE}")
    for sql in (SIGNED_DOCUMENTS_SQL, END_SQL, CONDITIONS_SQL, PROBLEMS_SQL, PENDING_SQL, BLOCKED_SQL, CURRENT_SQL, STATE_SQL,
                LOCK_SQL, SETTLE_SQL, GUARD_SQL, PAYMENT_GUARD_SQL, CLAIM_SQL, *NEW_SQL.values(), PROVES_SQL, CLEAR_SQL,
                CLEARANCE_RELEASE_SQL, CHECK_SQL, NOTE_SQL, REPORT_SQL, RESOLVE_SQL, LIST_SQL, SUMMARY_SQL, WRITE_SQL, RECORD_SQL,
                CORRECT_SQL):
        op.execute(sql)
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join((*OPEN, *CLOSED))} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(OPEN)} TO hyperchat_app")
    for table in TABLES:
        op.execute(f"CREATE TRIGGER {table}_guard BEFORE INSERT ON public.{table} FOR EACH ROW EXECUTE FUNCTION {GUARD}")
    # after 0106's and 0123's (name order), so their refusals are still what a writer hears first
    op.execute(f"CREATE TRIGGER agency_invoice_payments_transfer BEFORE INSERT ON {PAID} "
               f"FOR EACH ROW EXECUTE FUNCTION {PAYMENT_GUARD}")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(_stop("downgrade", " OR ".join(f"EXISTS (SELECT 1 FROM {t})" for t in (CLEARANCES, EXCEPTIONS, PAID))
                     + f" OR EXISTS (SELECT 1 FROM public.stepup_challenges WHERE action IN ({_q(NEW_ACTIONS)}))",
                     "a clearance, an exception, a payment or a passkey challenge for its actions exists"))
    op.execute(f"DROP TRIGGER agency_invoice_payments_transfer ON {PAID}")
    op.execute(f"DROP FUNCTION {', '.join(OPEN)}, {WRITE}")
    for sql in (*OLD_SQL.values(), OLD_CLAIM_SQL, OLD_PROVES_SQL, OLD_WRITE_SQL, PAYMENTS.RECORD_SQL, PAYMENTS.CORRECT_SQL):
        op.execute(sql)
    op.execute(f"REVOKE ALL ON FUNCTION {PAYMENTS.RECORD}, {PAYMENTS.CORRECT}, {PAYMENTS.WRITE} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {PAYMENTS.RECORD}, {PAYMENTS.CORRECT} TO hyperchat_app")
    op.execute(f"ALTER TABLE {REFERENCES} DROP CONSTRAINT agency_invoice_payment_references_key, "
               "DROP CONSTRAINT agency_invoice_payment_references_holder, DROP COLUMN exception_id, "
               "ALTER COLUMN first_payment_id SET NOT NULL")
    op.execute(f"ALTER TABLE {PAID} DROP CONSTRAINT agency_invoice_payments_proven, DROP COLUMN failed_checks, "
               "DROP COLUMN exception_id, DROP COLUMN documents, DROP COLUMN transferred_at, DROP COLUMN clearance_id")
    for table in TABLES:
        op.execute(f"DROP TRIGGER {table}_guard ON public.{table}")
    op.execute(f"DROP FUNCTION {', '.join(f for f in CLOSED if f not in (WRITE, KEY))}")
    op.execute(f"DROP TABLE {RESOLUTIONS}, {EXCEPTIONS}, {ENDS}, {CLEARANCES}")
    op.execute(f"DROP FUNCTION {KEY}")
    op.execute(_events_sql(OLD_EVENTS, ONE_ACTOR))
    _action_check(OLD_ACTIONS)
