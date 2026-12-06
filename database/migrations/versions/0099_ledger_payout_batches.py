"""Payout path PR-A: shadow payout batches, approval with a step-up grant bound to the approver, export manifests
recorded with their SHA-256, the batch walker's database half, and a no-backdating guard on payout configuration
(audit 2026-12-06 §6.1B, Ledger item 9; the design and split are in the PR body).

Revision ID: 0099  (PLACEHOLDER: the real number is granted by the coordinator; renumber before merge)
Revises: 0077

NOTHING HERE PAYS, EXECUTES OR CUTS OVER (P-8). Every new table is mode = 'shadow' by CHECK. 0075 is untouched: its
instruction state CHECK still admits only 'draft'. Approval, rejection, expiry and the manifest are sibling append-only
rows. A shadow manifest carries no bank details, holder names or UPI ids, and its first line says it is not a payment
instruction. Going live needs a new migration, which is the separate owner authorization.

Objects (owner-owned; append-only for every role through 0067's ledger_entries_append_only; hyperchat_readonly SELECT):
* ledger_payout_approval_policy  OWNER ONLY (owner decision 2026-12-06): one named account approves each batch. The
          schema owner INSERTs the row (no runtime role may write it; append-only like 0029's evidence guard), and no
          id is seeded anywhere: approval refuses 'owner_unset' until the owner records it after deploy. At approval
          and export the named user must exist, be active and an administrator ('owner_inactive'), and be the caller
          ('not_owner'). batch_expiry: the approval window, 3 days, shorter allowed, never longer (owner ruling).
* ledger_payout_config_guard  BEFORE INSERT on ledger_payout_rules, ledger_review_thresholds and the policy: a new row
          takes effect at or after now() and after the newest row of its key (provider for rules), so a rule is never
          backdated under an evaluation already made (W5 Skipped list). 0075's '-infinity' seeds are already in place.
* ledger_payout_batches / ledger_payout_batch_lines  one batch per walk (as_of strictly increasing). A line per
          unvoided 'instructed' instruction of that as_of, with the creator's payout account and a fingerprint of it.
          A creator with no verified payout account gets an excluded line and that instruction is VOIDED at once, so
          the amount stays owed and is re-evaluated by the next walk (never deducted as if paid).
* ledger_payout_batch_events  approved (actor + grant) | rejected (actor + grant + reason) | expired | manifested.
          Rejection and expiry VOID every included instruction of the batch in the same transaction: 0075's figures
          subtract every unvoided 'instructed' row as if paid, so an unpaid batch must never keep one.
* ledger_payout_manifests  one per batch: the CSV body rendered here (deterministic: fixed columns, ordered rows, LF),
          its SHA-256, row count and total; the API serves the stored bytes unchanged.
* ledger_payout_batch_approve(batch, digest) / _reject(batch, reason) / ledger_payout_manifest_build(batch)
          SECURITY DEFINER, EXECUTE hyperchat_app. NO ACTOR ARGUMENT (SEC-09): the actor is the user of the step-up
          grant claimed by stepup_authorize, and a grant is REQUIRED whatever stepup_enforcement says (draft's legacy
          path returns NULL, which these refuse as 'step_up_required').
* ledger_payout_batch_close(as_of) / ledger_payout_walk_candidates(as_of)  SECURITY DEFINER, EXECUTE hyperchat_ledger
          (NOLOGIN: nothing runs them live; the walker CLI is app.payments.payouts).
* ledger_payout_batch_problem(batch)  owner-only: the live re-check behind approve and manifest.

Downgrade refuses while any batch or policy row exists.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0099"
down_revision = "0077"
branch_labels = None
depends_on = None


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_{revision}", path)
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


EVERYONE = _load("0075_ledger_payout_shadow.py").EVERYONE
OLD_ACTIONS = _previous_actions()
APPROVE_ACTION, REJECT_ACTION, EXPORT_ACTION = "payout.batch.approve", "payout.batch.reject", "payout.manifest.export"
ACTIONS = OLD_ACTIONS + (APPROVE_ACTION, REJECT_ACTION, EXPORT_ACTION)  # app.stepup.canonical.ACTIONS
LOCK_SPACE = 1887003233  # pg_advisory_xact_lock(int, int) key space of payout batches (ASCII 'pyba'); no other user
EXPIRY = "3 days"  # Q6 (owner 12-06): the approval window and its cap; the policy in force may only shorten it
# the window in force now: the policy's, else the default; an open batch older than it is void
POLICY_NOW = ("SELECT r.approver_user_id FROM public.ledger_payout_approval_policy r WHERE r.effective_from <= now() "
              "ORDER BY r.effective_from DESC, r.id DESC LIMIT 1")
WINDOW = ("COALESCE((SELECT r.batch_expiry FROM public.ledger_payout_approval_policy r WHERE r.effective_from <= now() "
          f"ORDER BY r.effective_from DESC LIMIT 1), interval '{EXPIRY}')")
FORMAT = "shadow-1"
BANNER = "# HYPERCHAT SHADOW MANIFEST - NOT A PAYMENT INSTRUCTION - mode=shadow"
COLUMNS = ("manifest_batch_id", "instruction_id", "as_of", "beneficiary_kind", "beneficiary_id", "amount_inr_paise",
           "currency", "payout_account_id", "account_last4", "account_fingerprint")
APP_READ = ("ledger_payout_batches", "ledger_payout_batch_lines", "ledger_payout_batch_events",
            "ledger_payout_manifests")
TABLES = ("ledger_payout_approval_policy",) + APP_READ
CONFIG_TABLES = ("ledger_payout_rules", "ledger_review_thresholds", "ledger_payout_approval_policy")
GUARD = "public.ledger_payout_config_guard()"
PROBLEM = "public.ledger_payout_batch_problem(bigint)"
FINGERPRINT = "public.ledger_payout_account_fingerprint(uuid)"
CANDIDATES = "public.ledger_payout_walk_candidates(timestamp with time zone)"
PREPARE = "public.ledger_payout_walk_prepare(timestamp with time zone)"
CLOSE = "public.ledger_payout_batch_close(timestamp with time zone)"
APPROVE = "public.ledger_payout_batch_approve(bigint, text)"
REJECT = "public.ledger_payout_batch_reject(bigint, text)"
MANIFEST = "public.ledger_payout_manifest_build(bigint)"
FUNCTIONS = (GUARD, FINGERPRINT, PROBLEM, PREPARE, CANDIDATES, CLOSE, APPROVE, REJECT, MANIFEST)
LEDGER_FNS = (PREPARE, CANDIDATES, CLOSE)
APP_FNS = (APPROVE, REJECT, MANIFEST)
DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, pg_temp"


def _q(names) -> str:
    return ", ".join(f"'{n}'" for n in names)


def _action_check(actions, valid: bool = True) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    op.execute(f"ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({_q(actions)})){'' if valid else ' NOT VALID'}")


TABLES_SQL = """
    CREATE TABLE public.ledger_payout_approval_policy (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        approver_user_id uuid NOT NULL,  -- no FK: a deleted account stays named (and nobody approves)
        batch_expiry interval NOT NULL DEFAULT interval '3 days'
            CHECK (batch_expiry > interval '0' AND batch_expiry <= interval '3 days'),  -- longer: new migration
        effective_from timestamptz NOT NULL UNIQUE,
        reason text NOT NULL CHECK (char_length(reason) BETWEEN 10 AND 500 AND reason = btrim(reason)),
        recorded_by text NOT NULL DEFAULT session_user,
        recorded_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE TABLE public.ledger_payout_batches (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        as_of timestamptz NOT NULL UNIQUE,
        mode text NOT NULL DEFAULT 'shadow' CHECK (mode = 'shadow'),
        line_count integer NOT NULL CHECK (line_count >= 0),
        total_inr_paise bigint NOT NULL CHECK (total_inr_paise >= 0),
        excluded_count integer NOT NULL CHECK (excluded_count >= 0),
        line_digest text NOT NULL CHECK (line_digest ~ '^[0-9a-f]{64}$'),
        built_by text NOT NULL DEFAULT session_user,
        built_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE TABLE public.ledger_payout_batch_lines (
        instruction_id bigint PRIMARY KEY REFERENCES public.ledger_payout_instructions(id) ON DELETE RESTRICT,
        batch_id bigint NOT NULL REFERENCES public.ledger_payout_batches(id) ON DELETE RESTRICT,
        beneficiary_kind text NOT NULL DEFAULT 'creator' CHECK (beneficiary_kind = 'creator'),  -- agency: PR-C
        streamer_id uuid NOT NULL REFERENCES public.streamers(id) ON DELETE RESTRICT,
        amount_inr_paise bigint NOT NULL CHECK (amount_inr_paise > 0),
        payout_account_id uuid,  -- no FK: the evidence keeps the id even if the account row goes
        account_last4 text CHECK (account_last4 ~ '^[0-9]{1,4}$'),
        account_fingerprint text CHECK (account_fingerprint ~ '^[0-9a-f]{64}$'),
        excluded_reason text CHECK (excluded_reason IN ('account_missing', 'account_unverified', 'fx_unreconciled')),
        CONSTRAINT ledger_payout_batch_lines_account CHECK (
            (excluded_reason IS NULL) = (account_fingerprint IS NOT NULL AND payout_account_id IS NOT NULL))
    );
    CREATE INDEX ledger_payout_batch_lines_batch ON public.ledger_payout_batch_lines (batch_id);
    CREATE TABLE public.ledger_payout_batch_events (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        batch_id bigint NOT NULL REFERENCES public.ledger_payout_batches(id) ON DELETE RESTRICT,
        event text NOT NULL CHECK (event IN ('approved', 'rejected', 'expired', 'manifested')),
        actor_user_id uuid,  -- the step-up grant's user (no FK: the audit keeps the identity)
        grant_id uuid,
        reason text CHECK (char_length(reason) BETWEEN 10 AND 500 AND reason = btrim(reason)),
        recorded_by text NOT NULL DEFAULT session_user,
        recorded_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT ledger_payout_batch_events_actor CHECK ((event = 'expired') = (actor_user_id IS NULL)
                                                          AND (actor_user_id IS NULL) = (grant_id IS NULL)),
        CONSTRAINT ledger_payout_batch_events_reason CHECK ((event = 'rejected') = (reason IS NOT NULL))
    );
    -- one approval per admin per batch; at most one terminal event per batch
    CREATE UNIQUE INDEX ledger_payout_batch_events_approver ON public.ledger_payout_batch_events (batch_id, actor_user_id)
        WHERE event = 'approved';
    CREATE UNIQUE INDEX ledger_payout_batch_events_terminal ON public.ledger_payout_batch_events (batch_id)
        WHERE event <> 'approved';
    CREATE TABLE public.ledger_payout_manifests (
        batch_id bigint PRIMARY KEY REFERENCES public.ledger_payout_batches(id) ON DELETE RESTRICT,
        mode text NOT NULL DEFAULT 'shadow' CHECK (mode = 'shadow'),
        format_version text NOT NULL,
        body text NOT NULL,
        sha256 text NOT NULL UNIQUE CHECK (sha256 ~ '^[0-9a-f]{64}$'),
        row_count integer NOT NULL CHECK (row_count >= 0),
        total_inr_paise bigint NOT NULL CHECK (total_inr_paise >= 0),
        actor_user_id uuid NOT NULL,
        grant_id uuid NOT NULL,
        recorded_by text NOT NULL DEFAULT session_user,
        recorded_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT ledger_payout_manifests_hash CHECK (sha256 = encode(sha256(convert_to(body, 'UTF8')), 'hex'))
    )
"""

GUARD_SQL = """
    CREATE FUNCTION public.ledger_payout_config_guard() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $$
    DECLARE v_newest timestamptz;
    BEGIN
        IF TG_TABLE_NAME = 'ledger_payout_rules' THEN
            SELECT max(effective_from) INTO v_newest FROM public.ledger_payout_rules WHERE provider = NEW.provider;
        ELSIF TG_TABLE_NAME = 'ledger_review_thresholds' THEN
            SELECT max(effective_from) INTO v_newest FROM public.ledger_review_thresholds;
        ELSE
            SELECT max(effective_from) INTO v_newest FROM public.ledger_payout_approval_policy;
        END IF;
        -- never backdated under an evaluation already made, never inserted before the schedule's newest row
        IF NEW.effective_from < now() OR NEW.effective_from <= v_newest THEN
            RAISE EXCEPTION 'payout configuration takes effect at or after now() and after its newest row'
                USING ERRCODE = 'invalid_parameter_value';
        END IF;
        RETURN NEW;
    END $$
"""

# The SHA-256 of every field of the creator's payout account that an executor would use, plus its status and change
# time: any edit between the build and the manifest changes it. NULL when the creator has no account.
FINGERPRINT_SQL = """
    CREATE FUNCTION public.ledger_payout_account_fingerprint(p_streamer uuid)
    RETURNS TABLE (o_account uuid, o_status text, o_last4 text, o_fingerprint text)
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        SELECT a.id, a.verification_status,
               CASE WHEN a.account_number_last4 ~ '^[0-9]{1,4}$' THEN a.account_number_last4 END,
               encode(sha256(convert_to(concat_ws(E'\\x1f', a.id::text, a.user_id::text, a.account_holder_name,
                   a.bank_name, a.ifsc_code, a.account_number_encrypted, a.account_number_last4, a.account_type,
                   COALESCE(a.upi_id, ''), a.verification_status,
                   to_char(a.updated_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US')), 'UTF8')), 'hex')
        FROM public.streamers s JOIN public.payout_accounts a ON a.user_id = s.user_id
        WHERE s.id = p_streamer
    $$
"""

CANDIDATES_SQL = f"""
    CREATE FUNCTION public.ledger_payout_walk_candidates(p_as_of timestamptz)
    RETURNS TABLE (o_streamer_id uuid) LANGUAGE sql STABLE {DEFINER} AS $$
        -- every creator the ledger or an adjustment knows by as_of, not yet evaluated for this or a later period
        SELECT c.sid FROM (
            SELECT l.streamer_id AS sid FROM public.ledger_entries l WHERE l.posted_at <= p_as_of
            UNION SELECT j.streamer_id FROM public.ledger_adjustments j WHERE j.recorded_at <= p_as_of) c
        WHERE NOT EXISTS (SELECT 1 FROM public.ledger_payout_instructions p WHERE p.streamer_id = c.sid
                          AND p.outcome <> 'blocked' AND p.as_of >= p_as_of)
        ORDER BY c.sid
    $$
"""

# Run by the walker BEFORE any build of the period, so the new figures never subtract an amount nobody will pay:
# (1) an open batch older than WINDOW is expired and its instructions voided (its approvals never authorize a later
# balance); (2) every 'instructed' row of an earlier period that never reached a batch (a walk that stopped, a build
# after its period closed, any other caller of the 0075 build) is voided.
PREPARE_SQL = f"""
    CREATE FUNCTION public.ledger_payout_walk_prepare(p_as_of timestamptz)
    RETURNS TABLE (o_expired integer, o_swept integer) LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE
        v_stale record;
        v_expired integer := 0;
        v_swept integer;
    BEGIN
        IF p_as_of IS NULL OR p_as_of > now() THEN
            RAISE EXCEPTION 'an as_of not in the future is required' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        PERFORM pg_advisory_xact_lock({LOCK_SPACE}, 0);
        FOR v_stale IN
            SELECT b.id FROM public.ledger_payout_batches b
            WHERE b.built_at < now() - {WINDOW}
              AND NOT EXISTS (SELECT 1 FROM public.ledger_payout_batch_events e WHERE e.batch_id = b.id
                              AND e.event <> 'approved')
        LOOP
            INSERT INTO public.ledger_payout_batch_events (batch_id, event) VALUES (v_stale.id, 'expired');
            INSERT INTO public.ledger_payout_instruction_voids (instruction_id, reason)
                SELECT l.instruction_id, 'payout batch ' || v_stale.id || ' expired unmanifested'
                FROM public.ledger_payout_batch_lines l
                WHERE l.batch_id = v_stale.id AND l.excluded_reason IS NULL;
            v_expired := v_expired + 1;
        END LOOP;
        INSERT INTO public.ledger_payout_instruction_voids (instruction_id, reason)
            SELECT p.id, 'never batched: swept before the walk of ' || to_char(p_as_of AT TIME ZONE 'UTC',
                                                                               'YYYY-MM-DD"T"HH24:MI:SS"Z"')
            FROM public.ledger_payout_instructions p
            WHERE p.outcome = 'instructed' AND p.as_of < p_as_of
              AND NOT EXISTS (SELECT 1 FROM public.ledger_payout_instruction_voids v WHERE v.instruction_id = p.id)
              AND NOT EXISTS (SELECT 1 FROM public.ledger_payout_batch_lines l WHERE l.instruction_id = p.id);
        GET DIAGNOSTICS v_swept = ROW_COUNT;
        RETURN QUERY SELECT v_expired, v_swept;
    END $$
"""

CLOSE_SQL = f"""
    CREATE FUNCTION public.ledger_payout_batch_close(p_as_of timestamptz)
    RETURNS TABLE (o_result text, o_batch_id bigint) LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE
        v_batch bigint;
    BEGIN
        IF p_as_of IS NULL OR p_as_of > now() THEN
            RAISE EXCEPTION 'an as_of not in the future is required' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        PERFORM pg_advisory_xact_lock({LOCK_SPACE}, 0);
        IF EXISTS (SELECT 1 FROM public.ledger_payout_batches b WHERE b.as_of >= p_as_of) THEN
            RETURN QUERY SELECT 'not_after_latest'::text, NULL::bigint; RETURN;  -- periods only move forward
        END IF;
        CREATE TEMP TABLE pg_temp.payout_close_lines ON COMMIT DROP AS
            SELECT p.id AS instruction_id, p.streamer_id, p.amount_inr_paise, f.o_account, f.o_last4,
                   f.o_fingerprint,
                   CASE WHEN f.o_account IS NULL THEN 'account_missing'
                        WHEN f.o_status <> 'verified' THEN 'account_unverified'
                        -- L-FX-1: a provisional ECB INR figure is not explained or reconciled (W9 does not exist):
                        -- a creator with any foreign-currency donation in the ledger is not paid in shadow either
                        WHEN EXISTS (SELECT 1 FROM public.ledger_entries g WHERE g.streamer_id = p.streamer_id
                                     AND g.entry_kind = 'gross_recognized' AND g.currency <> 'INR'
                                     AND g.posted_at <= p_as_of) THEN 'fx_unreconciled' END AS excluded_reason
            FROM public.ledger_payout_instructions p
            LEFT JOIN LATERAL public.ledger_payout_account_fingerprint(p.streamer_id) f ON true
            WHERE p.as_of = p_as_of AND p.outcome = 'instructed'
              AND NOT EXISTS (SELECT 1 FROM public.ledger_payout_instruction_voids v WHERE v.instruction_id = p.id)
              AND NOT EXISTS (SELECT 1 FROM public.ledger_payout_batch_lines bl WHERE bl.instruction_id = p.id);
        IF NOT EXISTS (SELECT 1 FROM pg_temp.payout_close_lines) THEN
            DROP TABLE pg_temp.payout_close_lines;
            RETURN QUERY SELECT 'empty'::text, NULL::bigint; RETURN;
        END IF;
        INSERT INTO public.ledger_payout_batches (as_of, line_count, total_inr_paise, excluded_count, line_digest)
            SELECT p_as_of, count(*) FILTER (WHERE c.excluded_reason IS NULL),
                   COALESCE(sum(c.amount_inr_paise) FILTER (WHERE c.excluded_reason IS NULL), 0),
                   count(*) FILTER (WHERE c.excluded_reason IS NOT NULL),
                   encode(sha256(convert_to(COALESCE(string_agg(
                       concat_ws('|', c.instruction_id, c.streamer_id, c.amount_inr_paise, c.o_account,
                                 c.o_fingerprint), E'\\n' ORDER BY c.instruction_id)
                       FILTER (WHERE c.excluded_reason IS NULL), ''), 'UTF8')), 'hex')
            FROM pg_temp.payout_close_lines c
            RETURNING id INTO v_batch;
        INSERT INTO public.ledger_payout_batch_lines (instruction_id, batch_id, streamer_id, amount_inr_paise,
                payout_account_id, account_last4, account_fingerprint, excluded_reason)
            SELECT c.instruction_id, v_batch, c.streamer_id, c.amount_inr_paise,
                   CASE WHEN c.excluded_reason IS NULL THEN c.o_account END, c.o_last4,
                   CASE WHEN c.excluded_reason IS NULL THEN c.o_fingerprint END, c.excluded_reason
            FROM pg_temp.payout_close_lines c;
        -- excluded: the amount stays owed (voided, so the next walk evaluates it again), never "paid"
        INSERT INTO public.ledger_payout_instruction_voids (instruction_id, reason)
            SELECT c.instruction_id, 'payout batch ' || v_batch || ': ' || c.excluded_reason
            FROM pg_temp.payout_close_lines c WHERE c.excluded_reason IS NOT NULL;
        DROP TABLE pg_temp.payout_close_lines;
        RETURN QUERY SELECT 'closed'::text, v_batch;
    END $$
"""

# The live re-check behind approve and manifest: NULL, or the first reason the batch may not move on.
PROBLEM_SQL = f"""
    CREATE FUNCTION public.ledger_payout_batch_problem(p_batch bigint) RETURNS text
    LANGUAGE plpgsql STABLE SET search_path = pg_catalog, pg_temp AS $$
    DECLARE b public.ledger_payout_batches;
    BEGIN
        SELECT * INTO b FROM public.ledger_payout_batches WHERE id = p_batch;
        IF NOT FOUND THEN
            RETURN 'not_found';
        ELSIF EXISTS (SELECT 1 FROM public.ledger_payout_batch_events e WHERE e.batch_id = p_batch
                      AND e.event <> 'approved') OR b.built_at < now() - {WINDOW} THEN
            RETURN 'not_open';
        ELSIF NOT EXISTS ({POLICY_NOW}) THEN
            RETURN 'owner_unset';  -- the owner has not recorded the approver account yet
        ELSIF NOT EXISTS (SELECT 1 FROM public.users u WHERE u.id = ({POLICY_NOW}) AND u.is_active
                          AND u.role = 'admin') THEN
            RETURN 'owner_inactive';  -- deleted, disabled or no longer an administrator: nobody approves
        ELSIF b.line_count = 0 THEN
            RETURN 'nothing_to_pay';
        ELSIF (SELECT a.state FROM public.payment_accounting_state a) IS DISTINCT FROM 'active' THEN
            RETURN 'blocks_present';
        ELSIF EXISTS (
                SELECT 1 FROM public.ledger_payout_batch_lines l
                JOIN public.streamers s ON s.id = l.streamer_id
                WHERE l.batch_id = p_batch AND l.excluded_reason IS NULL
                  AND (s.status <> 'active'
                       OR EXISTS (SELECT 1 FROM public.kyc_payout_holds h WHERE h.user_id = s.user_id
                                  AND h.cleared_at IS NULL)
                       -- a block recorded since the build (OD-7 evidence, a fee above the ceiling)
                       OR EXISTS (SELECT 1 FROM public.ledger_payout_instructions p WHERE p.streamer_id = l.streamer_id
                                  AND p.outcome = 'blocked' AND p.recorded_at > b.built_at)
                       -- a PAY-15 reversal the ledger has not mirrored yet (0075's ledger_behind, verbatim)
                       OR EXISTS (
                           SELECT 1 FROM public.donations x
                           JOIN LATERAL (SELECT ce.reversed_after_paise FROM public.donation_credit_events ce
                                         WHERE ce.donation_id = x.id AND ce.reversed_after_paise IS NOT NULL
                                         ORDER BY ce.id DESC LIMIT 1) e ON true
                           WHERE x.streamer_id = l.streamer_id
                             AND EXISTS (SELECT 1 FROM public.ledger_entries g WHERE g.donation_id = x.id
                                         AND g.entry_kind = 'gross_recognized')
                             AND LEAST(GREATEST(e.reversed_after_paise, 0), (x.amount * 100)::bigint) <> (
                                 SELECT COALESCE(sum(r.amount_minor), 0) FROM public.ledger_entries r
                                 WHERE r.donation_id = x.id AND r.entry_kind = 'component_reversal'
                                   AND r.component = 'gross')))) THEN
            RETURN 'blocks_present';
        ELSIF EXISTS (
                -- re-evaluated now, this batch's own instruction counted as paid: a refund, a new PAY-15 hold or an
                -- open dispute since the build leaves less than was instructed (OD-4 a, OD-7)
                SELECT 1 FROM public.ledger_payout_batch_lines l
                CROSS JOIN LATERAL public.ledger_payout_figures(l.streamer_id, now()) f
                WHERE l.batch_id = p_batch AND l.excluded_reason IS NULL AND f.o_balance < 0) THEN
            RETURN 'balance_changed';
        ELSIF EXISTS (
                SELECT 1 FROM public.ledger_payout_batch_lines l
                LEFT JOIN LATERAL public.ledger_payout_account_fingerprint(l.streamer_id) f ON true
                WHERE l.batch_id = p_batch AND l.excluded_reason IS NULL
                  AND (f.o_fingerprint IS DISTINCT FROM l.account_fingerprint
                       OR f.o_account IS DISTINCT FROM l.payout_account_id)) THEN
            RETURN 'account_changed';  -- an edit between build and export: reject and walk again
        END IF;
        RETURN NULL;
    END $$
"""

# The step-up grant claimed in this transaction, or NULL. Unlike the 0027 legacy path, NULL is a refusal here.
_GRANT = """
        v_grant := public.stepup_authorize('{action}', 'payout-batch:' || p_batch, {params}, '{anchor}');
        IF v_grant IS NULL THEN
            RETURN QUERY SELECT 'step_up_required'::text, NULL::{ret}; RETURN;
        END IF;
        SELECT g.user_id INTO v_actor FROM public.stepup_grants g WHERE g.id = v_grant;"""

APPROVE_SQL = f"""
    CREATE FUNCTION public.ledger_payout_batch_approve(p_batch bigint, p_digest text)
    RETURNS TABLE (o_result text, o_approvals integer) LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE
        v_grant uuid;
        v_actor uuid;
        v_problem text;
        v_count integer;
    BEGIN
        IF p_batch IS NULL OR COALESCE(p_digest, '') !~ '^[0-9a-f]{{64}}$' THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::integer; RETURN;
        END IF;
        PERFORM pg_advisory_xact_lock({LOCK_SPACE}, 0);
        v_problem := public.ledger_payout_batch_problem(p_batch);
        IF v_problem IS NOT NULL THEN
            RETURN QUERY SELECT v_problem, NULL::integer; RETURN;
        END IF;
        IF p_digest <> (SELECT b.line_digest FROM public.ledger_payout_batches b WHERE b.id = p_batch) THEN
            RETURN QUERY SELECT 'digest_mismatch'::text, NULL::integer; RETURN;  -- not the lines the approver saw
        END IF;
{_GRANT.format(action=APPROVE_ACTION, params="jsonb_build_object('digest', p_digest)",
                             anchor="ledger_payout_batch_events.approved", ret="integer")}
        -- refusals after the claim: the caller rolls back on any result but approved, which returns the grant
        -- unspent (a direct caller that commits anyway has spent its own grant on nothing)
        IF v_actor IS DISTINCT FROM ({POLICY_NOW}) THEN
            RETURN QUERY SELECT 'not_owner'::text, NULL::integer; RETURN;
        END IF;
        IF EXISTS (SELECT 1 FROM public.ledger_payout_batch_events e WHERE e.batch_id = p_batch
                   AND e.event = 'approved' AND e.actor_user_id = v_actor) THEN
            RETURN QUERY SELECT 'already_approved'::text, NULL::integer; RETURN;
        END IF;
        INSERT INTO public.ledger_payout_batch_events (batch_id, event, actor_user_id, grant_id)
            VALUES (p_batch, 'approved', v_actor, v_grant);
        SELECT count(*) INTO v_count FROM public.ledger_payout_batch_events e
            WHERE e.batch_id = p_batch AND e.event = 'approved';
        RETURN QUERY SELECT 'approved'::text, v_count;
    END $$
"""

REJECT_SQL = f"""
    CREATE FUNCTION public.ledger_payout_batch_reject(p_batch bigint, p_reason text)
    RETURNS TABLE (o_result text, o_voided integer) LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE
        v_grant uuid;
        v_actor uuid;
        v_reason text := btrim(p_reason);
        v_count integer;
    BEGIN
        IF p_batch IS NULL OR v_reason IS NULL OR char_length(v_reason) NOT BETWEEN 10 AND 500 THEN
            RETURN QUERY SELECT 'reason_required'::text, NULL::integer; RETURN;
        END IF;
        PERFORM pg_advisory_xact_lock({LOCK_SPACE}, 0);
        IF NOT EXISTS (SELECT 1 FROM public.ledger_payout_batches b WHERE b.id = p_batch) THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::integer; RETURN;
        ELSIF EXISTS (SELECT 1 FROM public.ledger_payout_batch_events e WHERE e.batch_id = p_batch
                      AND e.event <> 'approved') THEN
            RETURN QUERY SELECT 'not_open'::text, NULL::integer; RETURN;  -- a stale batch may still be rejected
        END IF;{_GRANT.format(action=REJECT_ACTION, params="jsonb_build_object('reason', v_reason)",
                             anchor="ledger_payout_batch_events.rejected", ret="integer")}
        INSERT INTO public.ledger_payout_batch_events (batch_id, event, actor_user_id, grant_id, reason)
            VALUES (p_batch, 'rejected', v_actor, v_grant, v_reason);
        -- unpaid: every included instruction stops counting, so the next walk evaluates the balance again
        INSERT INTO public.ledger_payout_instruction_voids (instruction_id, reason)
            SELECT l.instruction_id, 'payout batch ' || p_batch || ' rejected: ' || left(v_reason, 400)
            FROM public.ledger_payout_batch_lines l WHERE l.batch_id = p_batch AND l.excluded_reason IS NULL;
        GET DIAGNOSTICS v_count = ROW_COUNT;
        RETURN QUERY SELECT 'rejected'::text, v_count;
    END $$
"""

MANIFEST_SQL = f"""
    CREATE FUNCTION public.ledger_payout_manifest_build(p_batch bigint)
    RETURNS TABLE (o_result text, o_sha256 text) LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE
        v_grant uuid;
        v_actor uuid;
        v_problem text;
        v_body text;
        b public.ledger_payout_batches;
    BEGIN
        IF p_batch IS NULL THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::text; RETURN;
        END IF;
        PERFORM pg_advisory_xact_lock({LOCK_SPACE}, 0);
        v_problem := public.ledger_payout_batch_problem(p_batch);
        IF v_problem IS NOT NULL THEN
            RETURN QUERY SELECT v_problem, NULL::text; RETURN;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM public.ledger_payout_batch_events e WHERE e.batch_id = p_batch
                       AND e.event = 'approved' AND e.actor_user_id = ({POLICY_NOW})) THEN
            RETURN QUERY SELECT 'not_approved'::text, NULL::text; RETURN;  -- by the approver recorded now
        END IF;{_GRANT.format(action=EXPORT_ACTION, params="'{}'::jsonb",
                             anchor="ledger_payout_manifests.insert", ret="text")}
        SELECT * INTO b FROM public.ledger_payout_batches WHERE id = p_batch;
        -- deterministic: banner, header, one LF-terminated row per included line ordered by creator then
        -- instruction; only ids, integers, hex and digits (no free text, so no CSV formula surface)
        SELECT '{BANNER}' || E'\\n' || '{",".join(COLUMNS)}' || E'\\n' || COALESCE(string_agg(
                   concat_ws(',', b.id, l.instruction_id,
                             to_char(b.as_of AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
                             l.beneficiary_kind, l.streamer_id, l.amount_inr_paise, 'INR', l.payout_account_id,
                             COALESCE(l.account_last4, ''), l.account_fingerprint) || E'\\n',
                   '' ORDER BY l.streamer_id, l.instruction_id), '')
            INTO v_body
            FROM public.ledger_payout_batch_lines l WHERE l.batch_id = p_batch AND l.excluded_reason IS NULL;
        INSERT INTO public.ledger_payout_manifests (batch_id, format_version, body, sha256, row_count, total_inr_paise,
                actor_user_id, grant_id)
            VALUES (p_batch, '{FORMAT}', v_body, encode(sha256(convert_to(v_body, 'UTF8')), 'hex'), b.line_count,
                    b.total_inr_paise, v_actor, v_grant);
        INSERT INTO public.ledger_payout_batch_events (batch_id, event, actor_user_id, grant_id)
            VALUES (p_batch, 'manifested', v_actor, v_grant);
        RETURN QUERY SELECT 'manifested'::text, encode(sha256(convert_to(v_body, 'UTF8')), 'hex');
    END $$
"""

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; p text; t text; f text; bad text[] := '{{}}';
    BEGIN
        FOREACH g IN ARRAY ARRAY['hyperchat_app', 'hyperchat_worker', 'hyperchat_auth', 'hyperchat_lifecycle',
                                 'hyperchat_stepup', 'hyperchat_readonly', 'hyperchat_payrecovery',
                                 'hyperchat_paymonitor', 'hyperchat_alertdelivery', 'hyperchat_rates', 'hyperchat_ledger',
                                 'public'] LOOP
            FOREACH t IN ARRAY ARRAY[{_q(TABLES)}] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                    IF has_table_privilege(g, 'public.' || t, p)
                       <> (p = 'SELECT' AND (g = 'hyperchat_readonly' OR (g = 'hyperchat_app' AND t IN ({_q(APP_READ)})))) THEN
                        bad := bad || format('%s %s on %s', g, p, t);
                    END IF;
                END LOOP;
            END LOOP;
            FOREACH t IN ARRAY ARRAY['ledger_payout_approval_policy', 'ledger_payout_batches',
                                     'ledger_payout_batch_events'] LOOP
                IF has_sequence_privilege(g, 'public.' || t || '_id_seq', 'USAGE')
                   OR has_sequence_privilege(g, 'public.' || t || '_id_seq', 'UPDATE') THEN
                    bad := bad || format('%s on %s_id_seq', g, t);
                END IF;
            END LOOP;
            FOREACH f IN ARRAY ARRAY[{_q(FUNCTIONS)}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE')
                   <> ((g = 'hyperchat_ledger' AND f IN ({_q(LEDGER_FNS)})) OR (g = 'hyperchat_app' AND f IN ({_q(APP_FNS)}))) THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION 'payout batch migration stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    _action_check(ACTIONS)
    op.execute(TABLES_SQL)
    op.execute(GUARD_SQL)
    for table in CONFIG_TABLES:
        op.execute(f"CREATE TRIGGER {table}_config_guard BEFORE INSERT ON public.{table} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_payout_config_guard()")
    for table in TABLES:  # append-only for every role, the owner too (0067's guard, unchanged)
        op.execute(f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON public.{table} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {table}_append_only_truncate BEFORE TRUNCATE ON public.{table} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    for sql in (FINGERPRINT_SQL, PREPARE_SQL, CANDIDATES_SQL, CLOSE_SQL, PROBLEM_SQL, APPROVE_SQL, REJECT_SQL, MANIFEST_SQL):
        op.execute(sql)
    for table in TABLES:  # 0007's default privileges gave the runtime roles DML (and the sequences): revoke, then grant
        op.execute(f"REVOKE ALL ON public.{table} FROM {EVERYONE}")
        op.execute(f"GRANT SELECT ON public.{table} TO hyperchat_readonly")
    for table in APP_READ:
        op.execute(f"GRANT SELECT ON public.{table} TO hyperchat_app")  # the admin read routes
    for table in ("ledger_payout_approval_policy", "ledger_payout_batches", "ledger_payout_batch_events"):
        op.execute(f"REVOKE ALL ON SEQUENCE public.{table}_id_seq FROM {EVERYONE}")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(FUNCTIONS)} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(LEDGER_FNS)} TO hyperchat_ledger")  # NOLOGIN: nothing runs it
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(APP_FNS)} TO hyperchat_app")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.ledger_payout_batches)
               OR EXISTS (SELECT 1 FROM public.ledger_payout_approval_policy) THEN
                RAISE EXCEPTION 'downgrade of 0099 stopped: payout batches or an approval policy exist (rollback of a '
                                'deployed ledger is a restore)';
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {MANIFEST}, {REJECT}, {APPROVE}, {PROBLEM}, {CLOSE}, {CANDIDATES}, {PREPARE}, {FINGERPRINT}")
    for table in CONFIG_TABLES[:2]:
        op.execute(f"DROP TRIGGER {table}_config_guard ON public.{table}")
    op.execute("DROP TABLE public.ledger_payout_manifests, public.ledger_payout_batch_events, "
               "public.ledger_payout_batch_lines, public.ledger_payout_batches, public.ledger_payout_approval_policy")
    op.execute(f"DROP FUNCTION {GUARD}")
    _action_check(OLD_ACTIONS, valid=False)
