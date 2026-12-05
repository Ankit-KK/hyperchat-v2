"""Partner Program: agency invoicing, fail-closed: per-agency thresholds, invoice submission with a reservation, admin
review (PDP v2.0 §3.3, §5.4; PDP-REVISIONS CR-07..CR-11 private storage, CR-12..CR-14 accrual is not eligibility).

Revision ID: 0074  (granted by the coordinator, provisional, 2026-12-04)
Revises: 0073 (the commission accruals this draws on)

NOTHING HERE CAN BECOME PAYABLE. There is no `paid` state (the state CHECK excludes it), no payment record and no payout
instruction (OD-P7: no partial payments; payment itself is not built). `approved` is a reviewed claim and nothing reads
it as a payment instruction.

Fail-closed placeholders, each standing in for an open decision:
* Eligibility (02 §8 funds-control rule, OD-L2): agency_commission_eligibility marks an accrual invoice-eligible. No
  function writes it: the writer arrives with the funds-control reconciler. Until then every balance is 0 and every
  submission is refused with its maximum eligible amount (0).
* Threshold (PDP §3.3 step 3): agency_invoice_thresholds, admin-only with step-up. No row = no submission.
* Document validation (D2: a PDF library and a malware scanner, owner): an invoice's document stays 'quarantined';
  nothing writes 'clean', so no invoice can move to under_review and no document is ever served.
* Agency verification (G7, PDP §3.3 step 6): agency_payee_verifications. No function writes it: approval is refused
  ('agency_unverified').
* Negative balance (D7, OD-L3): a reversal after a reservation can take the balance below 0; submission is refused
  ('negative_balance') and the admin balance view shows it. Nothing is invalidated automatically.
* Closure (D6, OD-P5): agency_close (0070) is unchanged; a suspended or closed agency cannot submit, and admin review of
  invoices already submitted continues. A suspended agency's invoice is not approved (payments held, PDP §3.3).

Objects:
* agency_invoice_thresholds: (agency, currency) minimum in minor units, append-only; the newest row is in force.
* agency_commission_eligibility / agency_payee_verifications: append-only markers, owner only, no writer.
* agency_invoices: one claim; its amount is RESERVED while its state is submitted, under_review or approved, and
  released exactly once by rejected / invalidated (a guard trigger allows only the machine's transitions and never a
  change of amount, currency or document). UNIQUE per agency: invoice number, document SHA-256, Idempotency-Key.
* agency_invoice_events: append-only history of every transition.
* agency_invoice_balance(agency): per currency, eligible net commission, reserved, available (eligible - reserved) and
  the threshold in force. Aggregates only: never a creator or a donation (CR-02).
* agency_invoice_threshold_set / agency_invoice_submit / agency_invoice_decide (SECURITY DEFINER, EXECUTE
  hyperchat_app): every reservation and release runs under one per-agency advisory lock.

Downgrade refuses (changing nothing) while any threshold, invoice or marker exists.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0074"
down_revision = "0073"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_0074", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _previous_actions() -> tuple:
    """The step-up action list of the newest earlier migration that defines one, whatever the chain."""
    here = pathlib.Path(__file__)
    for path in sorted(here.parent.glob("[0-9]*_*.py"), reverse=True):
        if path.name[:4] >= revision[:4] or "ACTIONS = " not in path.read_text(encoding="utf-8"):
            continue
        return tuple(_load(path.name).ACTIONS)
    raise RuntimeError("no earlier step-up action list")


RUNTIME = _load("0070_agency_termination.py").RUNTIME
EVERYONE = ", ".join((*RUNTIME, "PUBLIC"))
OLD_ACTIONS = _previous_actions()
THRESHOLD_ACTION, DECIDE_ACTION = "agency.invoice_threshold.set", "agency.invoice.decide"
ACTIONS = OLD_ACTIONS + (THRESHOLD_ACTION, DECIDE_ACTION)  # app.stepup.canonical.ACTIONS
LOCK_SPACE = 1634299497  # pg_advisory_xact_lock(int, int) key space of agency invoice reservations; no other user
APP_READ = ("agency_invoice_thresholds", "agency_invoices", "agency_invoice_events")
OWNER_ONLY = ("agency_commission_eligibility", "agency_payee_verifications")
TABLES = APP_READ + OWNER_ONLY
SET = "public.agency_invoice_threshold_set(uuid, uuid, text, bigint, text)"
SUBMIT = ("public.agency_invoice_submit(uuid, uuid, uuid, text, bigint, text, date, text, text, text, text, "
          "bigint, text, text)")
DECIDE = "public.agency_invoice_decide(uuid, uuid, text, text)"
BALANCE = "public.agency_invoice_balance(uuid)"
APP_FUNCTIONS = (SET, SUBMIT, DECIDE, BALANCE)
INTERNAL = ("public.agency_invoices_guard()",)
STATES = ("submitted", "under_review", "approved", "rejected", "invalidated")  # never 'paid' (OD-P7)
RESERVING = ("submitted", "under_review", "approved")
_Q = lambda xs: ", ".join(f"'{x}'" for x in xs)  # noqa: E731


def _action_check(actions, valid: bool = True) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    op.execute(f"ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({_Q(actions)})){'' if valid else ' NOT VALID'}")


TABLE_SQL = f"""
    CREATE TABLE public.agency_invoice_thresholds (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        agency_id uuid NOT NULL REFERENCES public.agencies(id) ON DELETE RESTRICT,
        currency text NOT NULL CHECK (currency ~ '^[A-Z]{{3}}$'),
        minimum_minor bigint NOT NULL CHECK (minimum_minor > 0),
        previous_minor bigint CHECK (previous_minor > 0),
        set_by uuid NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
        reason text NOT NULL CHECK (char_length(btrim(reason)) BETWEEN 1 AND 500),
        created_at timestamptz NOT NULL DEFAULT clock_timestamp()
    );
    CREATE INDEX agency_invoice_thresholds_agency_idx ON public.agency_invoice_thresholds (agency_id, currency, created_at);
    CREATE TABLE public.agency_commission_eligibility (
        donation_id uuid PRIMARY KEY REFERENCES public.agency_commission_accruals(donation_id) ON DELETE RESTRICT,
        eligible_at timestamptz NOT NULL DEFAULT now(),
        evidence jsonb NOT NULL CHECK (jsonb_typeof(evidence) = 'object' AND evidence <> '{{}}'::jsonb),
        recorded_by text NOT NULL CHECK (char_length(recorded_by) BETWEEN 1 AND 100)
    );
    CREATE TABLE public.agency_payee_verifications (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        agency_id uuid NOT NULL REFERENCES public.agencies(id) ON DELETE RESTRICT,
        verified_at timestamptz NOT NULL DEFAULT now(),
        evidence jsonb NOT NULL CHECK (jsonb_typeof(evidence) = 'object' AND evidence <> '{{}}'::jsonb),
        verified_by uuid NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT
    );
    CREATE TABLE public.agency_invoices (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        agency_id uuid NOT NULL REFERENCES public.agencies(id) ON DELETE RESTRICT,
        submitted_by uuid NOT NULL REFERENCES public.agency_accounts(id) ON DELETE RESTRICT,
        currency text NOT NULL CHECK (currency ~ '^[A-Z]{{3}}$'),
        amount_minor bigint NOT NULL CHECK (amount_minor > 0),
        invoice_number text NOT NULL CHECK (char_length(btrim(invoice_number)) BETWEEN 1 AND 64),
        invoice_date date NOT NULL,
        legal_name text NOT NULL CHECK (char_length(btrim(legal_name)) BETWEEN 1 AND 200),
        tax_id text CHECK (char_length(btrim(tax_id)) BETWEEN 1 AND 64),
        billing_address text NOT NULL CHECK (char_length(btrim(billing_address)) BETWEEN 1 AND 500),
        document_id uuid NOT NULL UNIQUE,
        document_sha256 text NOT NULL CHECK (document_sha256 ~ '^[0-9a-f]{{64}}$'),
        document_size bigint NOT NULL CHECK (document_size BETWEEN 1 AND 5242880),
        document_state text NOT NULL DEFAULT 'quarantined' CHECK (document_state IN ('quarantined', 'clean')),
        state text NOT NULL DEFAULT 'submitted' CHECK (state IN ({_Q(STATES)})),
        decision_reason text CHECK (char_length(btrim(decision_reason)) BETWEEN 1 AND 500),
        decided_by uuid REFERENCES public.users(id) ON DELETE RESTRICT,
        decided_at timestamptz,
        idempotency_key text NOT NULL CHECK (char_length(idempotency_key) BETWEEN 8 AND 128),
        request_hash text NOT NULL CHECK (request_hash ~ '^[0-9a-f]{{64}}$'),
        created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (agency_id, invoice_number),
        UNIQUE (agency_id, document_sha256),
        UNIQUE (agency_id, idempotency_key),
        CHECK (invoice_date <= (created_at AT TIME ZONE 'UTC')::date + 1),
        CHECK (state NOT IN ('rejected', 'invalidated') OR decision_reason IS NOT NULL)
    );
    CREATE INDEX agency_invoices_agency_idx ON public.agency_invoices (agency_id, created_at);
    CREATE INDEX agency_invoices_state_idx ON public.agency_invoices (state, created_at);
    CREATE TABLE public.agency_invoice_events (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        invoice_id uuid NOT NULL REFERENCES public.agency_invoices(id) ON DELETE RESTRICT,
        action text NOT NULL CHECK (action IN ('submitted', 'under_review', 'approved', 'rejected', 'invalidated')),
        from_state text CHECK (from_state IN ({_Q(STATES)})),
        to_state text NOT NULL CHECK (to_state IN ({_Q(STATES)})),
        actor_user_id uuid REFERENCES public.users(id) ON DELETE RESTRICT,
        actor_account_id uuid REFERENCES public.agency_accounts(id) ON DELETE RESTRICT,
        note text CHECK (char_length(note) <= 500),
        created_at timestamptz NOT NULL DEFAULT now(),
        CHECK ((actor_user_id IS NULL) <> (actor_account_id IS NULL))
    )
"""

GUARD_SQL = f"""
    CREATE FUNCTION public.agency_invoices_guard() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF TG_OP <> 'UPDATE' THEN
            RAISE EXCEPTION 'an agency invoice is never removed' USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF (NEW.id, NEW.agency_id, NEW.submitted_by, NEW.currency, NEW.amount_minor, NEW.invoice_number,
            NEW.invoice_date, NEW.legal_name, NEW.tax_id, NEW.billing_address, NEW.document_id, NEW.document_sha256,
            NEW.document_size, NEW.idempotency_key, NEW.request_hash, NEW.created_at)
           IS DISTINCT FROM
           (OLD.id, OLD.agency_id, OLD.submitted_by, OLD.currency, OLD.amount_minor, OLD.invoice_number,
            OLD.invoice_date, OLD.legal_name, OLD.tax_id, OLD.billing_address, OLD.document_id, OLD.document_sha256,
            OLD.document_size, OLD.idempotency_key, OLD.request_hash, OLD.created_at) THEN
            RAISE EXCEPTION 'an agency invoice''s claim is never changed' USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF NEW.document_state = 'quarantined' AND OLD.document_state = 'clean' THEN
            RAISE EXCEPTION 'a validated document never returns to quarantine' USING ERRCODE = 'insufficient_privilege';
        END IF;
        -- the machine; a reservation (submitted | under_review | approved) is released once, by a final state
        IF NEW.state IS DISTINCT FROM OLD.state AND (OLD.state, NEW.state) NOT IN (
                ('submitted', 'under_review'), ('submitted', 'rejected'), ('under_review', 'approved'),
                ('under_review', 'rejected'), ('approved', 'invalidated')) THEN
            RAISE EXCEPTION 'agency invoice transition % -> % is not allowed', OLD.state, NEW.state
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END $$
"""

# Per currency: the net commission (accrual minus its reversals, minor units) of eligible accruals not on hold, the
# reserved invoice amounts, and the threshold in force. on_hold (OD-P4) never counts, whatever the eligibility row says.
BALANCE_SQL = f"""
    CREATE FUNCTION {BALANCE.replace('(uuid)', '(p_agency uuid)')}
    RETURNS TABLE (currency text, eligible_minor bigint, reserved_minor bigint, available_minor bigint,
                   threshold_minor bigint)
    LANGUAGE sql STABLE {DEFINER} AS $$
        WITH earned AS (
            SELECT a.currency, sum(a.amount_minor - COALESCE((  -- a reversal row carries the amount reversed
                       SELECT sum(l.amount_minor) FROM public.ledger_entries l
                       WHERE l.donation_id = a.donation_id AND l.entry_kind = 'component_reversal'
                         AND l.component = 'commission'), 0))::bigint AS v
            FROM public.agency_commission_accruals a
            JOIN public.agency_commission_eligibility e ON e.donation_id = a.donation_id
            WHERE a.agency_id = p_agency AND a.state = 'accrued'
            GROUP BY a.currency
        ), reserved AS (
            SELECT i.currency, sum(i.amount_minor)::bigint AS v FROM public.agency_invoices i
            WHERE i.agency_id = p_agency AND i.state IN ({_Q(RESERVING)}) GROUP BY i.currency
        ), threshold AS (
            SELECT DISTINCT ON (t.currency) t.currency, t.minimum_minor AS v FROM public.agency_invoice_thresholds t
            WHERE t.agency_id = p_agency ORDER BY t.currency, t.created_at DESC, t.id DESC
        ), cur AS (
            SELECT currency FROM earned UNION SELECT currency FROM reserved UNION SELECT currency FROM threshold
        )
        SELECT c.currency, COALESCE(e.v, 0), COALESCE(r.v, 0), COALESCE(e.v, 0) - COALESCE(r.v, 0), t.v
        FROM cur c LEFT JOIN earned e USING (currency) LEFT JOIN reserved r USING (currency)
        LEFT JOIN threshold t USING (currency)
        ORDER BY c.currency
    $$
"""

SET_SQL = f"""
    CREATE FUNCTION public.agency_invoice_threshold_set(p_agency uuid, p_actor uuid, p_currency text, p_minimum bigint,
                                                        p_reason text)
    RETURNS TABLE (o_result text, o_threshold_id uuid) LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE g public.agencies%ROWTYPE; reason text := btrim(p_reason); prev bigint; new_id uuid;
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::uuid; RETURN;
        END IF;
        IF nullif(reason, '') IS NULL OR char_length(reason) > 500 THEN
            RETURN QUERY SELECT 'reason_required'::text, NULL::uuid; RETURN;
        END IF;
        IF p_currency IS NULL OR p_currency !~ '^[A-Z]{{3}}$' OR p_minimum IS NULL OR p_minimum <= 0 THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::uuid; RETURN;
        END IF;
        SELECT * INTO g FROM public.agencies WHERE id = p_agency FOR UPDATE;
        IF NOT FOUND THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::uuid; RETURN;
        ELSIF g.status = 'closed' THEN
            RETURN QUERY SELECT 'agency_closed'::text, NULL::uuid; RETURN;
        END IF;
        PERFORM pg_advisory_xact_lock({LOCK_SPACE}, hashtext(g.id::text));
        SELECT minimum_minor INTO prev FROM public.agency_invoice_thresholds
        WHERE agency_id = g.id AND currency = p_currency ORDER BY created_at DESC, id DESC LIMIT 1;
        PERFORM public.stepup_authorize('{THRESHOLD_ACTION}', 'agency:' || g.id,
            jsonb_build_object('currency', p_currency, 'minimum_minor', p_minimum), 'agency_invoice_thresholds.set');
        INSERT INTO public.agency_invoice_thresholds (agency_id, currency, minimum_minor, previous_minor, set_by, reason)
        VALUES (g.id, p_currency, p_minimum, prev, p_actor, reason) RETURNING id INTO new_id;
        RETURN QUERY SELECT 'set'::text, new_id;
    END $$
"""

# Order: idempotent replay, the agency, the per-agency lock, then threshold, balance and amount. o_maximum is the
# available (eligible, unreserved) amount whenever the claim is refused for its size.
SUBMIT_SQL = f"""
    CREATE FUNCTION public.agency_invoice_submit(p_agency uuid, p_account uuid, p_document uuid, p_currency text,
            p_amount bigint, p_number text, p_date date, p_legal_name text, p_tax_id text, p_address text,
            p_sha256 text, p_size bigint, p_idempotency_key text, p_request_hash text)
    RETURNS TABLE (o_result text, o_invoice_id uuid, o_maximum bigint) LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE g public.agencies%ROWTYPE; prior public.agency_invoices%ROWTYPE; b record; new_id uuid;
    BEGIN
        -- the agency row first, FOR SHARE: a closure or suspension committing meanwhile is waited for and then seen
        -- (the threshold setter's order too: the row, then the advisory lock)
        SELECT * INTO g FROM public.agencies WHERE id = p_agency FOR SHARE;
        IF NOT FOUND OR NOT EXISTS (SELECT 1 FROM public.agency_accounts
                                    WHERE id = p_account AND agency_id = p_agency AND is_active) THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::uuid, NULL::bigint; RETURN;
        END IF;
        PERFORM pg_advisory_xact_lock({LOCK_SPACE}, hashtext(g.id::text));
        SELECT * INTO prior FROM public.agency_invoices WHERE agency_id = g.id AND idempotency_key = p_idempotency_key;
        IF FOUND THEN
            RETURN QUERY SELECT CASE WHEN prior.request_hash = p_request_hash THEN 'replayed' ELSE 'idempotency_conflict'
                                END, prior.id, NULL::bigint;
            RETURN;
        END IF;
        IF g.status <> 'active' THEN  -- suspension and closure block new invoices (PDP §3.3, D6)
            RETURN QUERY SELECT 'agency_inactive'::text, NULL::uuid, NULL::bigint; RETURN;
        END IF;
        IF p_currency IS NULL OR p_currency !~ '^[A-Z]{{3}}$' OR p_amount IS NULL OR p_amount <= 0
           OR p_document IS NULL OR p_date IS NULL OR p_date > (now() AT TIME ZONE 'UTC')::date + 1
           OR COALESCE(char_length(btrim(p_number)), 0) NOT BETWEEN 1 AND 64
           OR COALESCE(char_length(btrim(p_legal_name)), 0) NOT BETWEEN 1 AND 200
           OR COALESCE(char_length(btrim(p_address)), 0) NOT BETWEEN 1 AND 500
           OR char_length(btrim(p_tax_id)) > 64
           OR p_sha256 IS NULL OR p_sha256 !~ '^[0-9a-f]{{64}}$' OR p_size IS NULL OR p_size NOT BETWEEN 1 AND 5242880
           OR COALESCE(char_length(p_idempotency_key), 0) NOT BETWEEN 8 AND 128
           OR p_request_hash IS NULL OR p_request_hash !~ '^[0-9a-f]{{64}}$' THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::uuid, NULL::bigint; RETURN;
        END IF;
        SELECT * INTO b FROM public.agency_invoice_balance(g.id) x WHERE x.currency = p_currency;
        IF b.threshold_minor IS NULL THEN
            RETURN QUERY SELECT 'no_threshold'::text, NULL::uuid, NULL::bigint; RETURN;
        END IF;
        IF COALESCE(b.available_minor, 0) < 0 THEN  -- OD-L3 open: review, never a silent write-off
            RETURN QUERY SELECT 'negative_balance'::text, NULL::uuid, 0::bigint; RETURN;
        ELSIF COALESCE(b.available_minor, 0) < b.threshold_minor THEN
            RETURN QUERY SELECT 'below_threshold'::text, NULL::uuid, COALESCE(b.available_minor, 0); RETURN;
        ELSIF p_amount > b.available_minor THEN
            RETURN QUERY SELECT 'over_limit'::text, NULL::uuid, b.available_minor; RETURN;
        END IF;
        IF EXISTS (SELECT 1 FROM public.agency_invoices WHERE agency_id = g.id AND invoice_number = btrim(p_number)) THEN
            RETURN QUERY SELECT 'duplicate_number'::text, NULL::uuid, NULL::bigint; RETURN;
        ELSIF EXISTS (SELECT 1 FROM public.agency_invoices WHERE agency_id = g.id AND document_sha256 = p_sha256)
              OR EXISTS (SELECT 1 FROM public.agency_invoices WHERE document_id = p_document) THEN
            RETURN QUERY SELECT 'duplicate_document'::text, NULL::uuid, NULL::bigint; RETURN;
        END IF;
        INSERT INTO public.agency_invoices (agency_id, submitted_by, currency, amount_minor, invoice_number,
                invoice_date, legal_name, tax_id, billing_address, document_id, document_sha256, document_size,
                idempotency_key, request_hash)
        VALUES (g.id, p_account, p_currency, p_amount, btrim(p_number), p_date, btrim(p_legal_name),
                nullif(btrim(p_tax_id), ''), btrim(p_address), p_document, p_sha256, p_size, p_idempotency_key,
                p_request_hash)
        RETURNING id INTO new_id;
        INSERT INTO public.agency_invoice_events (invoice_id, action, from_state, to_state, actor_account_id)
        VALUES (new_id, 'submitted', NULL, 'submitted', p_account);
        RETURN QUERY SELECT 'submitted'::text, new_id, NULL::bigint;
    END $$
"""

DECIDE_SQL = f"""
    CREATE FUNCTION public.agency_invoice_decide(p_invoice uuid, p_actor uuid, p_action text, p_reason text)
    RETURNS TABLE (o_result text, o_state text) LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE i public.agency_invoices%ROWTYPE; g public.agencies%ROWTYPE; reason text := nullif(btrim(p_reason), '');
            target text;
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::text; RETURN;
        END IF;
        target := CASE p_action WHEN 'review' THEN 'under_review' WHEN 'approve' THEN 'approved'
                                WHEN 'reject' THEN 'rejected' WHEN 'invalidate' THEN 'invalidated' END;
        IF target IS NULL OR char_length(reason) > 500 THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::text; RETURN;
        ELSIF target IN ('rejected', 'invalidated') AND reason IS NULL THEN
            RETURN QUERY SELECT 'reason_required'::text, NULL::text; RETURN;
        END IF;
        SELECT * INTO i FROM public.agency_invoices WHERE id = p_invoice;
        IF NOT FOUND THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::text; RETURN;
        END IF;
        PERFORM pg_advisory_xact_lock({LOCK_SPACE}, hashtext(i.agency_id::text));
        SELECT * INTO i FROM public.agency_invoices WHERE id = p_invoice FOR UPDATE;
        SELECT * INTO g FROM public.agencies WHERE id = i.agency_id;
        IF (i.state, target) NOT IN (('submitted', 'under_review'), ('submitted', 'rejected'),
                                     ('under_review', 'approved'), ('under_review', 'rejected'),
                                     ('approved', 'invalidated')) THEN
            RETURN QUERY SELECT 'invalid_transition'::text, i.state; RETURN;
        END IF;
        IF target = 'under_review' AND i.document_state <> 'clean' THEN  -- D2: no validator yet, nothing is clean
            RETURN QUERY SELECT 'document_unverified'::text, i.state; RETURN;
        END IF;
        IF target = 'approved' THEN
            IF NOT EXISTS (SELECT 1 FROM public.agency_payee_verifications WHERE agency_id = i.agency_id) THEN
                RETURN QUERY SELECT 'agency_unverified'::text, i.state; RETURN;  -- G7: nothing verifies one yet
            ELSIF g.status = 'suspended' THEN  -- payments held pending review (PDP §3.3)
                RETURN QUERY SELECT 'agency_suspended'::text, i.state; RETURN;
            END IF;
        END IF;
        PERFORM public.stepup_authorize('{DECIDE_ACTION}', 'agency-invoice:' || i.id,
            jsonb_build_object('action', p_action), 'agency_invoices.decide');
        UPDATE public.agency_invoices SET state = target, decided_by = p_actor, decided_at = now(),
            decision_reason = COALESCE(reason, decision_reason)
        WHERE id = i.id;
        INSERT INTO public.agency_invoice_events (invoice_id, action, from_state, to_state, actor_user_id, note)
        VALUES (i.id, target, i.state, target, p_actor, reason);
        RETURN QUERY SELECT 'decided'::text, target;
    END $$
"""

# After the grants: SELECT on the three app tables for app and readonly, SELECT on the two markers for readonly only,
# EXECUTE on the four functions for app only; nothing else for any runtime role or PUBLIC.
SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; p text; t text; f text; bad text[] := '{{}}';
    BEGIN
        FOREACH g IN ARRAY ARRAY[{_Q(RUNTIME)}, 'public'] LOOP
            FOREACH t IN ARRAY ARRAY[{_Q(TABLES)}] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                    IF has_table_privilege(g, 'public.' || t, p)
                       <> (p = 'SELECT' AND (g = 'hyperchat_readonly'
                                             OR (g = 'hyperchat_app' AND t IN ({_Q(APP_READ)})))) THEN
                        bad := bad || format('%s %s on %s', g, p, t);
                    END IF;
                END LOOP;
            END LOOP;
            FOREACH f IN ARRAY ARRAY[{_Q(APP_FUNCTIONS + INTERNAL)}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = 'hyperchat_app' AND f IN ({_Q(APP_FUNCTIONS)})) THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0074 stopped: unexpected privileges: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    op.execute(TABLE_SQL)
    op.execute(GUARD_SQL)
    op.execute("CREATE TRIGGER agency_invoices_guard BEFORE UPDATE OR DELETE ON public.agency_invoices "
               "FOR EACH ROW EXECUTE FUNCTION public.agency_invoices_guard()")
    op.execute("CREATE TRIGGER agency_invoices_guard_truncate BEFORE TRUNCATE ON public.agency_invoices "
               "FOR EACH STATEMENT EXECUTE FUNCTION public.agency_invoices_guard()")
    # append-only for every role, the owner too: the ledger's own guard function (0067), unchanged
    for t in ("agency_invoice_thresholds", "agency_commission_eligibility", "agency_payee_verifications",
              "agency_invoice_events"):
        op.execute(f"CREATE TRIGGER {t}_append_only BEFORE UPDATE OR DELETE ON public.{t} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {t}_append_only_truncate BEFORE TRUNCATE ON public.{t} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(BALANCE_SQL)
    op.execute(SET_SQL)
    op.execute(SUBMIT_SQL)
    op.execute(DECIDE_SQL)
    _action_check(ACTIONS)

    # ── privileges: 0007's default privileges gave app and worker full DML on the new tables; take it back ──────
    op.execute(f"REVOKE ALL ON {', '.join('public.' + t for t in TABLES)} FROM {EVERYONE}")
    op.execute(f"GRANT SELECT ON {', '.join('public.' + t for t in APP_READ)} TO hyperchat_app")
    op.execute(f"GRANT SELECT ON {', '.join('public.' + t for t in TABLES)} TO hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(APP_FUNCTIONS + INTERNAL)} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(APP_FUNCTIONS)} TO hyperchat_app")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        DECLARE n bigint;
        BEGIN
            SELECT (SELECT count(*) FROM public.agency_invoice_thresholds) + (SELECT count(*) FROM public.agency_invoices)
                 + (SELECT count(*) FROM public.agency_commission_eligibility)
                 + (SELECT count(*) FROM public.agency_payee_verifications) INTO n;
            IF n > 0 THEN
                RAISE EXCEPTION 'downgrade of 0074 stopped: % invoicing row(s) (nothing was changed); '
                                'the operational rollback is a restore', n;
            END IF;
        END $$
    """)
    _action_check(OLD_ACTIONS, valid=False)
    for fn in (DECIDE, SUBMIT, SET, BALANCE):
        op.execute(f"DROP FUNCTION {fn}")
    op.execute("DROP TABLE public.agency_invoice_events, public.agency_invoices, public.agency_payee_verifications, "
               "public.agency_commission_eligibility, public.agency_invoice_thresholds")
    op.execute("DROP FUNCTION public.agency_invoices_guard()")
