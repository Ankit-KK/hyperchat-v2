"""Partner Program item 12: agency payment records, the 'paid' state and its void path (OD-P7: one full payment per
invoice, never partial). Fail-closed: the 'payments' switch record (9004) is off, no country is enabled (9001) and no
agency is verified (9002), so nothing can be paid. A payment record writes down what an administrator did by hand: it
moves no money and calls no provider; no code path here sends money.

Revision ID: 9005  (placeholder, number at merge)
Revises: 9004 (the funds-control eligibility writer and the finance switches)

* agency_invoices: state 'paid'; the guard (0077's body, the newest) adds approved -> paid, only with a live payment record, and
  paid -> approved, only once that payment is voided. 'paid' is otherwise final (never invalidated).
* agency_invoice_payments (append-only): invoice, amount and currency (always the invoice's: OD-P7), paid_on (never in
  the future, never before the invoice date), method (bank_transfer | wire | other), reference (UTR / transaction id),
  an optional free-text payout_line_ref, note, recorder. Agency payments are recorded by hand and never combined with
  creator payout batches (0090, 0097; owner decision A14): nothing here reads or writes those tables, and nothing
  reads or requires payout_line_ref.
  corrects_payment_id and correction_reason: a CORRECTION (below). References are compared case-insensitively
  everywhere and stored as typed.
* agency_invoice_payment_voids (append-only): the sibling event voiding a payment (reason, admin); the payment row stays.
  A void never reverses the bank transfer, so the original record and its void stay as they are for the audit.
* agency_invoice_payment_references (DERIVED, closed to every runtime role; readonly SELECT): one row per reference
  ever recorded, upper-cased, written only by the triggers below. Its primary key binds a reference to ONE invoice for
  good (one transfer pays one invoice, OD-P7) and its live_payment_id names the payment that holds it (NULL once
  voided; unique). That makes "one live payment per reference, across all invoices, agencies and methods" and "a
  reference ever recorded for another invoice is never recorded for this one" database invariants for EVERY writer: a
  concurrent second insert waits on the row and then fails, with or without the advisory lock. (A partial unique index
  cannot see the void table, and the payments are append-only, so a flag on them cannot be cleared.) Rebuildable from
  the two append-only tables.
* Triggers (the owner's, executable by nobody): a BEFORE INSERT guard (once an invoice has a voided payment a plain
  record is refused, 'correction_required': every replacement is a linked, reasoned correction; a correction names the
  invoice's newest voided payment that has no replacement, so the chain never forks); an AFTER INSERT claim of the
  reference (first time: bound and live; again: refused while live ('reference_in_use') or for another invoice
  ('reference_other_invoice'); a voided reference of the same invoice goes live again by a correction); and a release
  when a void is written.
* A CORRECTION is a NEW payment record with corrects_payment_id (the newest voided record of the SAME invoice that has
  no replacement; unique: at most one replacement per voided record, so a further correction replaces the replacement
  once it is voided) and a correction_reason. It carries either the corrected record's own reference (a wrong date,
  amount-free fix) or a reference never recorded before (a mistyped reference); a reference ever recorded for another
  invoice stays refused there, live or voided. It is also the only record after a void: a transfer the bank returned
  and a second real one are corrections too, with the reason saying so. Voiding and correcting record what an
  administrator did; neither initiates a bank transfer.
* agency_invoice_payment_record(invoice, actor, paid_on, method, reference, note, payout_line_ref) (SECURITY DEFINER,
  EXECUTE hyperchat_app): an active admin, step-up agency.invoice.pay on agency-invoice:{id} with {method, reference}.
  Refuses unless the payments switch is on, the invoice is approved, 0080 holds no funds (agency_funds_hold NULL:
  'agency_suspended', 'for_cause_hold'), the portal is 'full' or 'restricted' (closed not for cause: OD-P5, owner
  2026-12-05, legitimate pre-termination commission stays payable; 'none' refuses with 'agency_closed'), the agency
  is verified (9002), its country is enabled in the invoice currency (9001), the available balance is >= 0 (OD-L3:
  review first), the invoice has no voided payment ('correction_required': the correction below is the only record
  then) and the reference was never recorded before, in any method or case (live anywhere: 'reference_in_use'; ever
  recorded for another invoice: 'reference_other_invoice'). Paying any agency still needs the owner's separate
  approval: this only records.
* agency_invoice_payment_correct(invoice, actor, corrects, paid_on, method, reference, reason, note, payout_line_ref)
  (SECURITY DEFINER, EXECUTE hyperchat_app): step-up agency.invoice.payment.correct on agency-invoice:{id} with {method,
  reference, corrects}: bound to the corrected record, so a plain pay grant can never be used for a correction. A reason
  is required. The same checks as the record, then: the corrected record belongs to this invoice ('correction_target_
  invalid'), is voided ('correction_target_live'), has no replacement yet ('already_corrected') and is the newest such
  record ('correction_not_latest'); the reference is its own or a new one: no live payment holds it ('reference_in_use')
  and it was never recorded for another invoice ('reference_other_invoice'). Both public definers call one internal
  writer (agency_invoice_payment_write).
* agency_invoice_payment_void(invoice, actor, reason): step-up agency.invoice.payment.void; paid -> approved.
* agency_invoice_balance(agency) gains paid_minor (last column): available = eligible - reserved - paid.
* agency_invoices_payable(as_of) (STABLE definer, EXECUTE hyperchat_ledger, NOLOGIN: nothing calls it): the invoices an
  administrator could record a payment for: approved by as_of, payments switch on, no funds hold, portal 'full' or 'restricted', agency
  verified, country and currency enabled, available balance >= 0. Read-only.

Locks, in 0080's order for payability writers: the agencies row FOR SHARE (it waits for a suspension or closure, never
blocks an accrual insert), then 0074's per-agency advisory lock, then the invoice row FOR UPDATE, then a transaction
advisory lock on the upper-cased reference (its own key space, REFERENCE_LOCK), in the record, the correction and the
void alike. The per-agency locks alone would let two agencies record the same reference at once; the reference lock
serializes them with a clean result, and the claim row's primary key and row lock keep the rule for any writer that
does not take it. Nothing takes the agency locks after the reference lock.

Restore: a restore from before a payment, a void or a correction loses that record, never the rule's consequence. The
reference of a lost payment is unknown again, so it is recorded again FIRST (docs/backup-recovery.md); a lost void or
correction leaves the reference live or voided on the SAME invoice, where no other invoice can take it; the lost
records are re-applied in order. Until then agency payments stay off.

Downgrade refuses while any payment record exists or any invoice is paid.
"""

import importlib.util
import pathlib

from alembic import op

revision = "9005"
down_revision = "9004"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_9005", path)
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


M74 = _load("0074_agency_invoicing.py")
M77 = _load("0077_agency_invoice_scan.py")
M80 = _load("0080_agency_suspension_holds.py")  # the balance's newest body (NEW_BALANCE)
M9004 = _load("9004_agency_commission_eligibility_writer.py")
RUNTIME = M9004.RUNTIME
EVERYONE = ", ".join((*RUNTIME, "PUBLIC"))
PAYABLE_ROLE = "hyperchat_ledger"  # NOLOGIN: no process reads the payable list; never the poster's login role
LOCK_SPACE = M74.LOCK_SPACE
REFERENCE_LOCK = 1634887014  # pg_advisory_xact_lock(int, int) key space of payment references (ASCII 'aref'); no other user
OLD_ACTIONS = _previous_actions()
PAY_ACTION, VOID_ACTION = "agency.invoice.pay", "agency.invoice.payment.void"
CORRECT_ACTION = "agency.invoice.payment.correct"
ACTIONS = OLD_ACTIONS + (PAY_ACTION, VOID_ACTION, CORRECT_ACTION)  # app.stepup.canonical.ACTIONS
STATES = M74.STATES + ("paid",)
EVENTS = ("submitted", "under_review", "approved", "rejected", "invalidated")  # 0074
METHODS = ("bank_transfer", "wire", "other")
RECORD = "public.agency_invoice_payment_record(uuid, uuid, date, text, text, text, text)"
CORRECT = "public.agency_invoice_payment_correct(uuid, uuid, uuid, date, text, text, text, text, text)"
VOID = "public.agency_invoice_payment_void(uuid, uuid, text)"
# internal: no role may execute these (the two public definers call the writer; the tables fire the triggers)
WRITE = "public.agency_invoice_payment_write(uuid, uuid, uuid, text, date, text, text, text, text)"
CORR_GUARD = "public.agency_invoice_payment_correction_guard()"
CLAIM = "public.agency_invoice_payment_reference_claim()"
RELEASE = "public.agency_invoice_payment_reference_release()"
INTERNAL = (WRITE, CORR_GUARD, CLAIM, RELEASE)
PAYABLE = "public.agency_invoices_payable(timestamptz)"
BALANCE = M74.BALANCE
APP_FUNCTIONS = (RECORD, CORRECT, VOID)
TABLES = ("agency_invoice_payments", "agency_invoice_payment_voids")
CLAIMS = "agency_invoice_payment_references"  # derived and closed: readonly SELECT only
_Q = lambda xs: ", ".join(f"'{x}'" for x in xs)  # noqa: E731

# the guard: 0077's body (the newest), with the payment transitions tied to the payment records
OLD_MACHINE = """                ('under_review', 'rejected'), ('approved', 'invalidated')) THEN"""
NEW_MACHINE = """                ('under_review', 'rejected'), ('approved', 'invalidated'), ('approved', 'paid'),
                ('paid', 'approved')) THEN"""
PAYMENT_RULE = """        RETURN NEW;
    END $$"""
NEW_PAYMENT_RULE = """        -- 'paid' only with a live payment record; back to 'approved' only once it is voided (OD-P7, Q6)
        IF NEW.state = 'paid' AND OLD.state = 'approved' AND NOT EXISTS (
                SELECT 1 FROM public.agency_invoice_payments p WHERE p.invoice_id = NEW.id
                AND NOT EXISTS (SELECT 1 FROM public.agency_invoice_payment_voids v WHERE v.payment_id = p.id)) THEN
            RAISE EXCEPTION 'an agency invoice is paid only with its payment record' USING ERRCODE = 'insufficient_privilege';
        ELSIF NEW.state = 'approved' AND OLD.state = 'paid' AND EXISTS (
                SELECT 1 FROM public.agency_invoice_payments p WHERE p.invoice_id = NEW.id
                AND NOT EXISTS (SELECT 1 FROM public.agency_invoice_payment_voids v WHERE v.payment_id = p.id)) THEN
            RAISE EXCEPTION 'a paid agency invoice returns to approved only by voiding its payment'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END $$"""
assert M77.GUARD_SQL.count(OLD_MACHINE) == 1 and M77.GUARD_SQL.count(PAYMENT_RULE) == 1, "0077's guard changed"
GUARD_SQL = M77.GUARD_SQL.replace(OLD_MACHINE, NEW_MACHINE).replace(PAYMENT_RULE, NEW_PAYMENT_RULE)
OLD_GUARD_SQL = M77.GUARD_SQL

OLD_RESERVED = "SELECT c.currency, COALESCE(e.v, 0), COALESCE(r.v, 0), COALESCE(e.v, 0) - COALESCE(r.v, 0), t.v"
OLD_BALANCE_SQL = M80.NEW_BALANCE  # 0080's body: counts an accrual only when its block reason is NULL
assert OLD_BALANCE_SQL.count(OLD_RESERVED) == 1 and OLD_BALANCE_SQL.count("threshold_minor bigint)") == 1
BALANCE_SQL = (OLD_BALANCE_SQL
               .replace("threshold_minor bigint)", "threshold_minor bigint, paid_minor bigint)")
               .replace("""        ), threshold AS (""", """        ), paid AS (
            SELECT i.currency, sum(i.amount_minor)::bigint AS v FROM public.agency_invoices i
            WHERE i.agency_id = p_agency AND i.state = 'paid' GROUP BY i.currency
        ), threshold AS (""")
               .replace("SELECT currency FROM earned UNION SELECT currency FROM reserved UNION",
                        "SELECT currency FROM earned UNION SELECT currency FROM reserved UNION "
                        "SELECT currency FROM paid UNION")
               .replace(OLD_RESERVED, "SELECT c.currency, COALESCE(e.v, 0), COALESCE(r.v, 0), "
                                      "COALESCE(e.v, 0) - COALESCE(r.v, 0) - COALESCE(p.v, 0), t.v, COALESCE(p.v, 0)")
               .replace("LEFT JOIN threshold t USING (currency)",
                        "LEFT JOIN threshold t USING (currency) LEFT JOIN paid p USING (currency)"))
assert BALANCE_SQL.count("paid p USING") == 1 and BALANCE_SQL.count("FROM paid UNION") == 1

TABLE_SQL = f"""
    CREATE TABLE public.agency_invoice_payments (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        invoice_id uuid NOT NULL REFERENCES public.agency_invoices(id) ON DELETE RESTRICT,
        agency_id uuid NOT NULL REFERENCES public.agencies(id) ON DELETE RESTRICT,
        currency text NOT NULL CHECK (currency ~ '^[A-Z]{{3}}$'),
        amount_minor bigint NOT NULL CHECK (amount_minor > 0),
        paid_on date NOT NULL,
        method text NOT NULL CHECK (method IN ({_Q(METHODS)})),
        reference text NOT NULL CHECK (char_length(reference) BETWEEN 1 AND 64 AND reference = btrim(reference)),
        payout_line_ref text CHECK (char_length(btrim(payout_line_ref)) BETWEEN 1 AND 100),
        note text CHECK (char_length(btrim(note)) BETWEEN 1 AND 500),
        -- a CORRECTION: this record replaces a voided payment of the same invoice, with the same reference (the
        -- trigger checks it for every writer); the voided record and its void stay untouched
        corrects_payment_id uuid REFERENCES public.agency_invoice_payments(id) ON DELETE RESTRICT,
        correction_reason text CHECK (char_length(btrim(correction_reason)) BETWEEN 1 AND 500),
        recorded_by uuid NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
        recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        CHECK ((corrects_payment_id IS NULL) = (correction_reason IS NULL)),
        CHECK (corrects_payment_id IS NULL OR corrects_payment_id <> id)
    );
    -- at most one replacement per voided record (a further correction replaces the replacement once it is voided)
    CREATE UNIQUE INDEX agency_invoice_payments_one_correction ON public.agency_invoice_payments (corrects_payment_id)
        WHERE corrects_payment_id IS NOT NULL;
    CREATE INDEX agency_invoice_payments_reference_idx ON public.agency_invoice_payments (upper(reference));
    CREATE TABLE public.agency_invoice_payment_voids (
        payment_id uuid PRIMARY KEY REFERENCES public.agency_invoice_payments(id) ON DELETE RESTRICT,
        reason text NOT NULL CHECK (char_length(btrim(reason)) BETWEEN 1 AND 500),
        voided_by uuid NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
        voided_at timestamptz NOT NULL DEFAULT clock_timestamp()
    );
    -- DERIVED, one row per reference ever recorded (upper-cased): it binds the reference to ONE invoice for good and
    -- names the payment that holds it live (NULL once voided). The primary key and the row lock make "one live payment
    -- per reference" and "one invoice per reference" database invariants for every writer, advisory lock or not (a
    -- partial index cannot see the void table). Written only by the triggers below; rebuildable from the two
    -- append-only tables.
    CREATE TABLE public.agency_invoice_payment_references (
        reference_key text PRIMARY KEY CHECK (reference_key = upper(reference_key)
                                              AND char_length(reference_key) BETWEEN 1 AND 64),
        invoice_id uuid NOT NULL REFERENCES public.agency_invoices(id) ON DELETE RESTRICT,
        first_payment_id uuid NOT NULL REFERENCES public.agency_invoice_payments(id) ON DELETE RESTRICT,
        live_payment_id uuid UNIQUE REFERENCES public.agency_invoice_payments(id) ON DELETE RESTRICT,
        created_at timestamptz NOT NULL DEFAULT clock_timestamp()
    );
    ALTER TABLE public.agency_invoices DROP CONSTRAINT agency_invoices_state_check,
        ADD CONSTRAINT agency_invoices_state_check CHECK (state IN ({_Q(STATES)}));
    ALTER TABLE public.agency_invoice_events
        DROP CONSTRAINT agency_invoice_events_action_check,
        ADD CONSTRAINT agency_invoice_events_action_check CHECK (action IN ({_Q(EVENTS + ('paid', 'payment_voided',
                                                                                          'payment_corrected'))})),
        DROP CONSTRAINT agency_invoice_events_from_state_check,
        ADD CONSTRAINT agency_invoice_events_from_state_check CHECK (from_state IN ({_Q(STATES)})),
        DROP CONSTRAINT agency_invoice_events_to_state_check,
        ADD CONSTRAINT agency_invoice_events_to_state_check CHECK (to_state IN ({_Q(STATES)}))
"""

# The triggers keep the two rules for EVERY writer, the definers' advisory lock or not. They run as the owner (the
# tables are closed to every runtime role); nothing may execute them directly.
TRIGGER_SQL = f"""
    CREATE FUNCTION {CORR_GUARD} RETURNS trigger LANGUAGE plpgsql {DEFINER} AS $$
    BEGIN
        IF NEW.corrects_payment_id IS NULL THEN
            IF EXISTS (SELECT 1 FROM public.agency_invoice_payments p JOIN public.agency_invoice_payment_voids v
                       ON v.payment_id = p.id WHERE p.invoice_id = NEW.invoice_id) THEN
                RAISE EXCEPTION 'correction_required: an invoice with a voided payment gets a linked correction, '
                    'with a reason, as its next record' USING ERRCODE = 'check_violation';
            END IF;
        ELSIF NOT EXISTS (SELECT 1 FROM public.agency_invoice_payments c WHERE c.id = NEW.corrects_payment_id
                          AND c.invoice_id = NEW.invoice_id) THEN
            RAISE EXCEPTION 'correction_target_invalid: a correction replaces a payment of the same invoice'
                USING ERRCODE = 'check_violation';
        ELSIF NOT EXISTS (SELECT 1 FROM public.agency_invoice_payment_voids v WHERE v.payment_id = NEW.corrects_payment_id)
        THEN
            RAISE EXCEPTION 'correction_target_live: only a voided payment is corrected' USING ERRCODE = 'check_violation';
        ELSIF EXISTS (SELECT 1 FROM public.agency_invoice_payments n JOIN public.agency_invoice_payment_voids nv
                          ON nv.payment_id = n.id
                      JOIN public.agency_invoice_payments c ON c.id = NEW.corrects_payment_id
                      WHERE n.invoice_id = NEW.invoice_id AND n.id <> c.id AND (n.recorded_at, n.id) > (c.recorded_at, c.id)
                        AND NOT EXISTS (SELECT 1 FROM public.agency_invoice_payments r WHERE r.corrects_payment_id = n.id))
        THEN
            RAISE EXCEPTION 'correction_not_latest: a correction replaces the newest voided payment of the invoice'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END $$;
    CREATE FUNCTION {CLAIM} RETURNS trigger LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE k text := upper(NEW.reference); r public.agency_invoice_payment_references%ROWTYPE;
    BEGIN
        INSERT INTO public.agency_invoice_payment_references (reference_key, invoice_id, first_payment_id,
                                                             live_payment_id)
        VALUES (k, NEW.invoice_id, NEW.id, NEW.id) ON CONFLICT (reference_key) DO NOTHING;
        IF FOUND THEN
            RETURN NULL;  -- the first time this reference is recorded anywhere: bound to this invoice, held live
        END IF;
        SELECT * INTO r FROM public.agency_invoice_payment_references WHERE reference_key = k FOR UPDATE;  -- waits
        IF r.live_payment_id IS NOT NULL THEN
            RAISE EXCEPTION 'reference_in_use: a live payment holds this reference' USING ERRCODE = 'unique_violation';
        ELSIF r.invoice_id <> NEW.invoice_id THEN
            RAISE EXCEPTION 'reference_other_invoice: this reference was recorded for another invoice'
                USING ERRCODE = 'check_violation';
        ELSIF NEW.corrects_payment_id IS NULL THEN  -- unreachable through the guard; kept for the claim's own sake
            RAISE EXCEPTION 'reference_voided: a voided reference is reused only by a correction'
                USING ERRCODE = 'check_violation';
        END IF;
        UPDATE public.agency_invoice_payment_references SET live_payment_id = NEW.id WHERE reference_key = k;
        RETURN NULL;
    END $$;
    CREATE FUNCTION {RELEASE} RETURNS trigger LANGUAGE plpgsql {DEFINER} AS $$
    BEGIN
        UPDATE public.agency_invoice_payment_references SET live_payment_id = NULL
        WHERE live_payment_id = NEW.payment_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'a void names a payment that holds no reference' USING ERRCODE = 'check_violation';
        END IF;
        RETURN NULL;
    END $$;
    CREATE TRIGGER agency_invoice_payments_correction BEFORE INSERT ON public.agency_invoice_payments
        FOR EACH ROW EXECUTE FUNCTION {CORR_GUARD};
    CREATE TRIGGER agency_invoice_payments_claim AFTER INSERT ON public.agency_invoice_payments
        FOR EACH ROW EXECUTE FUNCTION {CLAIM};
    CREATE TRIGGER agency_invoice_payment_voids_release AFTER INSERT ON public.agency_invoice_payment_voids
        FOR EACH ROW EXECUTE FUNCTION {RELEASE}
"""

# the agency may be paid: no funds hold, portal full or restricted, verified, its country enabled in this currency
# (9001/9002), payments switched on
_PAYABLE_AGENCY = """public.agency_finance_switch_on('payments') AND public.agency_funds_hold(g.id) IS NULL
              AND public.agency_portal_access(g.id) IN ('full', 'restricted') AND public.agency_verified(g.id)
              AND EXISTS (SELECT 1 FROM public.agency_payout_availability(g.id) a
                          WHERE a.o_available AND i.currency = ANY (a.o_currencies))"""

# The one writer behind the record and the correction (internal: no role may execute it; the two public definers below
# call it). p_corrects NULL: a plain record (step-up agency.invoice.pay, {method, reference}); otherwise a correction
# (step-up agency.invoice.payment.correct, {method, reference, corrects}).
WRITE_SQL = f"""
    CREATE FUNCTION {WRITE.replace('(uuid, uuid, uuid, text, date, text, text, text, text)',
        '(p_invoice uuid, p_actor uuid, p_corrects uuid, p_correction_reason text, p_paid_on date, p_method text, p_reference text, p_note text, p_payout_line_ref text)')}
    RETURNS TABLE (o_result text, o_payment_id uuid) LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE i public.agency_invoices%ROWTYPE; g public.agencies%ROWTYPE; c record; b record; new_id uuid; hold text;
            rc public.agency_invoice_payment_references%ROWTYPE; cp public.agency_invoice_payments%ROWTYPE; cname text;
            ref text := btrim(p_reference); note text := nullif(btrim(p_note), '');
            line text := nullif(btrim(p_payout_line_ref), ''); why text := nullif(btrim(p_correction_reason), '');
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::uuid; RETURN;
        END IF;
        IF p_paid_on IS NULL OR p_paid_on > current_date OR p_method IS NULL OR p_method NOT IN ({_Q(METHODS)})
           OR ref IS NULL OR char_length(ref) NOT BETWEEN 1 AND 64 OR char_length(note) > 500
           OR char_length(line) > 100 OR char_length(why) > 500 THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::uuid; RETURN;
        ELSIF p_corrects IS NOT NULL AND why IS NULL THEN
            RETURN QUERY SELECT 'reason_required'::text, NULL::uuid; RETURN;
        END IF;
        SELECT * INTO i FROM public.agency_invoices WHERE id = p_invoice;
        IF NOT FOUND THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::uuid; RETURN;
        END IF;
        -- the lock order (docstring): the agencies row FOR SHARE, 0074's lock, then the invoice
        SELECT * INTO g FROM public.agencies WHERE id = i.agency_id FOR SHARE;
        PERFORM pg_advisory_xact_lock({LOCK_SPACE}, hashtext(g.id::text));
        SELECT * INTO i FROM public.agency_invoices WHERE id = p_invoice FOR UPDATE;
        hold := public.agency_funds_hold(g.id);
        IF NOT public.agency_finance_switch_on('payments') THEN
            RETURN QUERY SELECT 'payments_disabled'::text, NULL::uuid; RETURN;
        ELSIF i.state <> 'approved' THEN
            RETURN QUERY SELECT 'invalid_state'::text, NULL::uuid; RETURN;
        ELSIF p_paid_on < i.invoice_date THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::uuid; RETURN;
        ELSIF hold = 'suspended' THEN  -- OD-P4: payments held
            RETURN QUERY SELECT 'agency_suspended'::text, NULL::uuid; RETURN;
        ELSIF hold IS NOT NULL THEN  -- OD-P5: held pending the owner's audited decision
            RETURN QUERY SELECT 'for_cause_hold'::text, NULL::uuid; RETURN;
        ELSIF public.agency_portal_access(g.id) NOT IN ('full', 'restricted') THEN  -- closed for cause or unreadable
            RETURN QUERY SELECT 'agency_closed'::text, NULL::uuid; RETURN;
        ELSIF NOT public.agency_verified(g.id) THEN
            RETURN QUERY SELECT 'agency_unverified'::text, NULL::uuid; RETURN;
        END IF;
        SELECT a.o_available, a.o_currencies INTO c FROM public.agency_payout_availability(g.id) a;
        IF NOT c.o_available THEN
            RETURN QUERY SELECT 'country_not_enabled'::text, NULL::uuid; RETURN;
        ELSIF NOT i.currency = ANY (c.o_currencies) THEN
            RETURN QUERY SELECT 'currency_not_enabled'::text, NULL::uuid; RETURN;
        END IF;
        SELECT * INTO b FROM public.agency_invoice_balance(g.id) x WHERE x.currency = i.currency;
        IF COALESCE(b.available_minor, 0) < 0 THEN  -- OD-L3: a reversal after the reservation is reviewed first
            RETURN QUERY SELECT 'negative_balance'::text, NULL::uuid; RETURN;
        END IF;
        -- the reference lock (docstring), so no other agency records this reference meanwhile; the claim row and its
        -- triggers keep the same rules for any writer that does not take it
        PERFORM pg_advisory_xact_lock({REFERENCE_LOCK}, hashtext(upper(ref)));
        SELECT * INTO rc FROM public.agency_invoice_payment_references WHERE reference_key = upper(ref);
        IF p_corrects IS NULL THEN
            IF EXISTS (SELECT 1 FROM public.agency_invoice_payments p JOIN public.agency_invoice_payment_voids v
                       ON v.payment_id = p.id WHERE p.invoice_id = i.id) THEN  -- every replacement is a correction
                RETURN QUERY SELECT 'correction_required'::text, NULL::uuid; RETURN;
            ELSIF rc.reference_key IS NOT NULL THEN
                IF rc.live_payment_id IS NOT NULL THEN  -- one transfer pays one invoice (OD-P7): any invoice, any method
                    RETURN QUERY SELECT 'reference_in_use'::text, NULL::uuid; RETURN;
                END IF;  -- ever recorded for ANOTHER invoice, voided or not (a voided one of this invoice: see above)
                RETURN QUERY SELECT 'reference_other_invoice'::text, NULL::uuid; RETURN;
            END IF;
        ELSE
            SELECT * INTO cp FROM public.agency_invoice_payments WHERE id = p_corrects AND invoice_id = i.id;
            IF NOT FOUND THEN
                RETURN QUERY SELECT 'correction_target_invalid'::text, NULL::uuid; RETURN;
            ELSIF NOT EXISTS (SELECT 1 FROM public.agency_invoice_payment_voids v WHERE v.payment_id = cp.id) THEN
                RETURN QUERY SELECT 'correction_target_live'::text, NULL::uuid; RETURN;
            ELSIF EXISTS (SELECT 1 FROM public.agency_invoice_payments r WHERE r.corrects_payment_id = cp.id) THEN
                RETURN QUERY SELECT 'already_corrected'::text, NULL::uuid; RETURN;
            ELSIF EXISTS (SELECT 1 FROM public.agency_invoice_payments n JOIN public.agency_invoice_payment_voids nv
                              ON nv.payment_id = n.id
                          WHERE n.invoice_id = i.id AND n.id <> cp.id AND (n.recorded_at, n.id) > (cp.recorded_at, cp.id)
                            AND NOT EXISTS (SELECT 1 FROM public.agency_invoice_payments r
                                            WHERE r.corrects_payment_id = n.id)) THEN
                RETURN QUERY SELECT 'correction_not_latest'::text, NULL::uuid; RETURN;
            ELSIF rc.reference_key IS NOT NULL THEN  -- the reference row: its own or a new reference only
                IF rc.live_payment_id IS NOT NULL THEN
                    RETURN QUERY SELECT 'reference_in_use'::text, NULL::uuid; RETURN;
                ELSIF rc.invoice_id <> i.id THEN
                    RETURN QUERY SELECT 'reference_other_invoice'::text, NULL::uuid; RETURN;
                END IF;
            END IF;
        END IF;
        IF p_corrects IS NULL THEN
            PERFORM public.stepup_authorize('{PAY_ACTION}', 'agency-invoice:' || i.id,
                jsonb_build_object('method', p_method, 'reference', ref), 'agency_invoice_payments.record');
        ELSE  -- bound to the corrected record, so a plain pay grant can never be used for a correction
            PERFORM public.stepup_authorize('{CORRECT_ACTION}', 'agency-invoice:' || i.id,
                jsonb_build_object('method', p_method, 'reference', ref, 'corrects', p_corrects::text),
                'agency_invoice_payments.correct');
        END IF;
        BEGIN
            INSERT INTO public.agency_invoice_payments (invoice_id, agency_id, currency, amount_minor, paid_on, method,
                    reference, payout_line_ref, note, corrects_payment_id, correction_reason, recorded_by)
            VALUES (i.id, i.agency_id, i.currency, i.amount_minor, p_paid_on, p_method, ref, line, note, p_corrects, why,
                    p_actor)
            RETURNING id INTO new_id;
        EXCEPTION
            WHEN unique_violation THEN  -- the database's own rules, for a writer that raced past the checks above
                GET STACKED DIAGNOSTICS cname = CONSTRAINT_NAME;
                RETURN QUERY SELECT CASE WHEN cname = 'agency_invoice_payments_one_correction'
                                         THEN 'already_corrected' ELSE 'reference_in_use' END, NULL::uuid;
                RETURN;
            WHEN check_violation THEN
                IF SQLERRM LIKE 'reference_other_invoice%' OR SQLERRM LIKE 'reference_voided%'
                   OR SQLERRM LIKE 'correction_target_%' OR SQLERRM LIKE 'correction_required%'
                   OR SQLERRM LIKE 'correction_not_latest%' THEN
                    RETURN QUERY SELECT split_part(SQLERRM, ':', 1), NULL::uuid; RETURN;
                END IF;
                RAISE;
        END;
        UPDATE public.agency_invoices SET state = 'paid' WHERE id = i.id;
        INSERT INTO public.agency_invoice_events (invoice_id, action, from_state, to_state, actor_user_id, note)
        VALUES (i.id, CASE WHEN p_corrects IS NULL THEN 'paid' ELSE 'payment_corrected' END, 'approved', 'paid',
                p_actor, COALESCE(why, note));
        RETURN QUERY SELECT 'paid'::text, new_id;
    END $$
"""

RECORD_SQL = f"""
    CREATE FUNCTION public.agency_invoice_payment_record(p_invoice uuid, p_actor uuid, p_paid_on date, p_method text,
                                                         p_reference text, p_note text, p_payout_line_ref text)
    RETURNS TABLE (o_result text, o_payment_id uuid) LANGUAGE sql {DEFINER} AS $$
        SELECT * FROM public.agency_invoice_payment_write(p_invoice, p_actor, NULL::uuid, NULL::text, p_paid_on,
                                                          p_method, p_reference, p_note, p_payout_line_ref)
    $$
"""

CORRECT_SQL = f"""
    CREATE FUNCTION public.agency_invoice_payment_correct(p_invoice uuid, p_actor uuid, p_corrects uuid, p_paid_on date,
                                                          p_method text, p_reference text, p_reason text, p_note text,
                                                          p_payout_line_ref text)
    RETURNS TABLE (o_result text, o_payment_id uuid) LANGUAGE sql {DEFINER} AS $$
        SELECT * FROM public.agency_invoice_payment_write(p_invoice, p_actor, COALESCE(p_corrects, gen_random_uuid()),
                                                          COALESCE(p_reason, ''), p_paid_on, p_method, p_reference,
                                                          p_note, p_payout_line_ref)
    $$
"""

VOID_SQL = f"""
    CREATE FUNCTION public.agency_invoice_payment_void(p_invoice uuid, p_actor uuid, p_reason text)
    RETURNS TABLE (o_result text, o_payment_id uuid) LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE i public.agency_invoices%ROWTYPE; pay uuid; pref text; reason text := nullif(btrim(p_reason), '');
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::uuid; RETURN;
        ELSIF reason IS NULL THEN
            RETURN QUERY SELECT 'reason_required'::text, NULL::uuid; RETURN;
        ELSIF char_length(reason) > 500 THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::uuid; RETURN;
        END IF;
        SELECT * INTO i FROM public.agency_invoices WHERE id = p_invoice;
        IF NOT FOUND THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::uuid; RETURN;
        END IF;
        PERFORM 1 FROM public.agencies WHERE id = i.agency_id FOR SHARE;  -- the lock order (docstring)
        PERFORM pg_advisory_xact_lock({LOCK_SPACE}, hashtext(i.agency_id::text));
        SELECT * INTO i FROM public.agency_invoices WHERE id = p_invoice FOR UPDATE;
        IF i.state <> 'paid' THEN
            RETURN QUERY SELECT 'invalid_state'::text, NULL::uuid; RETURN;
        END IF;
        SELECT p.id, p.reference INTO pay, pref FROM public.agency_invoice_payments p WHERE p.invoice_id = i.id
            AND NOT EXISTS (SELECT 1 FROM public.agency_invoice_payment_voids v WHERE v.payment_id = p.id);
        PERFORM pg_advisory_xact_lock({REFERENCE_LOCK}, hashtext(upper(pref)));  -- the reference lock, as the record
        PERFORM public.stepup_authorize('{VOID_ACTION}', 'agency-invoice:' || i.id,
            jsonb_build_object('action', 'void'), 'agency_invoice_payments.void');
        INSERT INTO public.agency_invoice_payment_voids (payment_id, reason, voided_by) VALUES (pay, reason, p_actor);
        UPDATE public.agency_invoices SET state = 'approved' WHERE id = i.id;
        INSERT INTO public.agency_invoice_events (invoice_id, action, from_state, to_state, actor_user_id, note)
        VALUES (i.id, 'payment_voided', 'paid', 'approved', p_actor, reason);
        RETURN QUERY SELECT 'voided'::text, pay;
    END $$
"""

PAYABLE_SQL = f"""
    CREATE FUNCTION public.agency_invoices_payable(p_as_of timestamptz)
    RETURNS TABLE (invoice_id uuid, agency_id uuid, currency text, amount_minor bigint, approved_at timestamptz)
    LANGUAGE sql STABLE {DEFINER} AS $$
        SELECT i.id, i.agency_id, i.currency, i.amount_minor, i.decided_at
        FROM public.agency_invoices i JOIN public.agencies g ON g.id = i.agency_id
        WHERE p_as_of IS NOT NULL AND i.state = 'approved' AND i.decided_at <= p_as_of
          AND {_PAYABLE_AGENCY}
          AND COALESCE((SELECT b.available_minor FROM public.agency_invoice_balance(g.id) b
                        WHERE b.currency = i.currency), 0) >= 0
        ORDER BY i.decided_at, i.id
    $$
"""

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; p text; t text; f text; bad text[] := '{{}}';
    BEGIN
        FOREACH g IN ARRAY ARRAY[{_Q(RUNTIME)}, 'public'] LOOP
            FOREACH t IN ARRAY ARRAY[{_Q(TABLES)}] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                    IF has_table_privilege(g, 'public.' || t, p)
                       <> (p = 'SELECT' AND g IN ('hyperchat_app', 'hyperchat_readonly')) THEN
                        bad := bad || format('%s %s on %s', g, p, t);
                    END IF;
                END LOOP;
            END LOOP;
            FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                IF has_table_privilege(g, 'public.{CLAIMS}', p) <> (p = 'SELECT' AND g = 'hyperchat_readonly') THEN
                    bad := bad || format('%s %s on {CLAIMS}', g, p);
                END IF;
            END LOOP;
            FOREACH f IN ARRAY ARRAY[{_Q(APP_FUNCTIONS + (PAYABLE,) + INTERNAL)}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE')
                   <> ((g = 'hyperchat_app' AND f IN ({_Q(APP_FUNCTIONS)})) OR (g = '{PAYABLE_ROLE}' AND f = '{PAYABLE}'))
                THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
            IF has_function_privilege(g, '{BALANCE}', 'EXECUTE') <> (g = 'hyperchat_app') THEN
                bad := bad || format('%s EXECUTE %s', g, '{BALANCE}');
            END IF;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '9005 stopped: unexpected privileges: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def _action_check(actions, valid: bool = True) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    op.execute(f"ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({_Q(actions)})){'' if valid else ' NOT VALID'}")


def _balance(sql: str) -> None:
    op.execute(f"DROP FUNCTION {BALANCE}")  # its result columns change: no CREATE OR REPLACE
    op.execute(sql)
    op.execute(f"REVOKE ALL ON FUNCTION {BALANCE} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {BALANCE} TO hyperchat_app")


def upgrade() -> None:
    op.execute(TABLE_SQL)
    for t in TABLES:
        op.execute(f"CREATE TRIGGER {t}_append_only BEFORE UPDATE OR DELETE ON public.{t} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {t}_append_only_truncate BEFORE TRUNCATE ON public.{t} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(TRIGGER_SQL)
    op.execute(GUARD_SQL)
    _balance(BALANCE_SQL)
    op.execute(WRITE_SQL)
    op.execute(RECORD_SQL)
    op.execute(CORRECT_SQL)
    op.execute(VOID_SQL)
    op.execute(PAYABLE_SQL)
    _action_check(ACTIONS)
    op.execute(f"REVOKE ALL ON {', '.join('public.' + t for t in TABLES + (CLAIMS,))} FROM {EVERYONE}")
    op.execute(f"GRANT SELECT ON {', '.join('public.' + t for t in TABLES)} TO hyperchat_app, hyperchat_readonly")
    op.execute(f"GRANT SELECT ON public.{CLAIMS} TO hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(APP_FUNCTIONS + (PAYABLE,) + INTERNAL)} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(APP_FUNCTIONS)} TO hyperchat_app")
    op.execute(f"GRANT EXECUTE ON FUNCTION {PAYABLE} TO {PAYABLE_ROLE}")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute("""
        DO $$
        DECLARE n bigint;
        BEGIN
            SELECT (SELECT count(*) FROM public.agency_invoice_payments)
                 + (SELECT count(*) FROM public.agency_invoices WHERE state = 'paid') INTO n;
            IF n > 0 THEN
                RAISE EXCEPTION 'downgrade of 9005 stopped: % payment record(s) or paid invoice(s) (nothing was '
                                'changed); the operational rollback is a restore', n;
            END IF;
        END $$
    """)
    _action_check(OLD_ACTIONS, valid=False)
    op.execute(f"DROP FUNCTION {PAYABLE}, {VOID}, {CORRECT}, {RECORD}, {WRITE}")
    _balance(OLD_BALANCE_SQL)
    op.execute(OLD_GUARD_SQL)
    op.execute(f"""
        ALTER TABLE public.agency_invoice_events
            DROP CONSTRAINT agency_invoice_events_to_state_check,
            ADD CONSTRAINT agency_invoice_events_to_state_check CHECK (to_state IN ({_Q(M74.STATES)})),
            DROP CONSTRAINT agency_invoice_events_from_state_check,
            ADD CONSTRAINT agency_invoice_events_from_state_check CHECK (from_state IN ({_Q(M74.STATES)})),
            DROP CONSTRAINT agency_invoice_events_action_check,
            ADD CONSTRAINT agency_invoice_events_action_check CHECK (action IN ({_Q(EVENTS)}));
        ALTER TABLE public.agency_invoices DROP CONSTRAINT agency_invoices_state_check,
            ADD CONSTRAINT agency_invoices_state_check CHECK (state IN ({_Q(M74.STATES)}))
    """)
    op.execute(f"DROP TABLE public.{CLAIMS}, public.agency_invoice_payment_voids, public.agency_invoice_payments")
    op.execute(f"DROP FUNCTION {CORR_GUARD}, {CLAIM}, {RELEASE}")
