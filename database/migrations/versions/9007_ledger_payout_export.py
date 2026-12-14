"""Payout path PR-B: export of an approved, manifested payout batch as a neutral CSV, single export per batch, audited
re-delivery of the identical stored bytes. EXPORT ONLY: nothing here pays, calls a payout API or marks anything paid.

Revision ID: 9007  (PLACEHOLDER: the real number is granted by the coordinator; renumber at merge)
Revises: 0096 (M-LB1 Stripe poster switch; payout PR-A is 0090)

State machine of a batch (0090 + this): open -> approved (owner) -> manifested -> EXPORTED (terminal).
rejected and expired are the other terminals. There is no paid, executed or settled state anywhere: the later execution
step needs the owner's separate approval, a settlement-import match (ledger item 5), a decided bank format and a place
that decrypts account numbers (docs/payout-execution-gate.md). 0075's instruction state CHECK ('draft') is untouched.

Objects:
* ledger_payout_exports  one row per batch (PK batch_id): the file body (neutral CSV `export-1`, no account numbers,
          IFSC codes, holder names or UPI ids: last4 and fingerprint only), its SHA-256 (CHECK = sha256(body)), the
          shadow manifest's SHA-256 it was built from (FK: the checksum chain), the actor and the step-up grant.
          Append-only, owner-owned, hyperchat_readonly SELECT; NO runtime role reads the body.
* ledger_payout_export_deliveries  one row per delivery of those bytes (the first export is delivery 1): actor, grant,
          sha256, time. Append-only; hyperchat_app SELECT (no body). delivery count and last delivery are derived.
* ledger_payout_batch_events  'exported' joins the event list. 'manifested' is no longer terminal: terminal events are
          rejected, expired and exported (one per batch); manifested stays unique per batch. So a manifested batch that
          is never exported is rejected or expires (its instructions are voided), never deducted forever.
* ledger_payout_export_batch(batch)  SECURITY DEFINER, EXECUTE hyperchat_app, NO ACTOR ARGUMENT (SEC-09): the actor is
          the claimed step-up grant's user, who must be the recorded owner account. First call: build, record, event,
          delivery 1 ('exported'). Later calls: the identical stored bytes, a new delivery row ('redelivered'); each
          needs a fresh grant. Refuses: owner_unset, owner_inactive, not_owner, not_approved, not_manifested, not_open,
          the live re-check codes of ledger_payout_batch_problem, step_up_required.
* ledger_payout_batch_problem(batch, p_for)  REPLACES 0090's one-argument function (that signature is DROPPED, so
          exactly one overload exists): p_for is 'approve', 'manifest' or 'export'; the first two answer exactly as
          before, 'export' wants a manifested, unexported batch inside the window counted from the manifest. Each
          purpose ends with the W4 check below, so none of them passes while a payment block is in force.
* ledger_payout_batch_payment_block(batch)  owner-only: NULL, 'payout_gate_closed' or 'payout_block', read from
          0084's payment_payout_gate() and payout_blocks_in_force() for every included creator. Also run on a
          re-delivery. It runs in the action's transaction, after the payout advisory lock and before the step-up
          claim: a refusal writes nothing. W4's source writers take that lock SHARED (the L2 fence below).
          approve, manifest, reject and walk_prepare are re-rendered from 0090 with their call site or their
          terminal-event list changed (and reject made owner-only, below).
* L2 fence (owner 12-13, MANDATORY; PR353-CANCELLATION-AND-L2-PROPOSAL §2): a payout block is DERIVED from source
          facts (0084: nothing sets or clears one), so every relation the block, gate and figures predicates read
          (FENCED below) carries the statement trigger <table>_payout_fence (payout_source_fence(): the payout lock
          SHARED, held to commit). Every payout action takes the same key EXCLUSIVE first, through
          ledger_payout_lock(): READ COMMITTED only, lock_timeout at most 5 s, and a refusal when the wait made the
          transaction older than 30 s (the gate's freshness clocks read now()). So no source fact commits inside a
          payout action's decision window, and every block/gate read runs in a statement after the lock. A wait
          raises lock_not_available ('payout_busy'): nothing is written. Lock order and deadlock analysis:
          docs/payout-execution-gate.md.
* LB-0090 (owner 12-13, MANDATORY launch blocker): ledger_payout_batch_close (re-rendered from 0090) refuses
          'payout_gate_closed' and writes nothing when no provider's gate is open (9007's stage predicate), and a
          creator with any row of payout_blocks_in_force(creator, now()) gets an EXCLUDED line, 'payout_gate_closed'
          (that creator's provider gate) or 'payout_block', with its instruction voided at once (0090's account_missing
          pattern): the amount stays owed and the next walk evaluates it again. A block that appears after the build
          refuses approve, manifest and export for the whole batch; the creator is then excluded only through a NEW
          batch built and approved after the owner rejects this one (lines and manifests are never edited).

* Owner decisions 12-13 (proposal §6): ledger_payout_batch_reject is OWNER-ONLY for every open, approved or manifested
          batch ('owner_unset' before the claim, 'not_owner' after it, in the definer); an EXPORTED batch is immutable
          until A3 (no reject, expiry, withdrawal, cancellation, replacement or retry); the 5 s action lock wait and
          the 30 s skew fail closed (a timeout anywhere in the action rolls all of it back).

Downgrade refuses while any export row or exported event exists, any batch has a manifested and a terminal event, or
any line was excluded for a payout block.
"""

import importlib.util
import pathlib

from alembic import op

revision = "9007"
down_revision = "0096"
branch_labels = None
depends_on = None


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


M = _load("0090_ledger_payout_batches.py")
EXPORT_ACTION = "payout.batch.export"


def _previous_actions() -> tuple:
    """The step-up action list of the newest earlier migration that defines one (0094 at this head), whatever the
    chain: 0090's list alone would drop every action added after it (0094's ledger.settlement.import)."""
    here = pathlib.Path(__file__)
    for path in sorted(here.parent.glob("[0-9]*_*.py"), reverse=True):
        if path.name[:4] >= revision[:4] or "ACTIONS = " not in path.read_text(encoding="utf-8"):
            continue
        return tuple(_load(path.name).ACTIONS)
    raise RuntimeError("no earlier step-up action list")


OLD_ACTIONS = _previous_actions()
assert set(M.ACTIONS) <= set(OLD_ACTIONS) and EXPORT_ACTION not in OLD_ACTIONS
ACTIONS = OLD_ACTIONS + (EXPORT_ACTION,)  # app.stepup.canonical.ACTIONS
EVERYONE = M.EVERYONE
DEFINER, LOCK_SPACE, WINDOW, POLICY_NOW = M.DEFINER, M.LOCK_SPACE, M.WINDOW, M.POLICY_NOW
FORMAT = "export-1"
BANNER = "# HYPERCHAT PAYOUT EXPORT - NOT EXECUTED - NO PAYMENT HAS BEEN MADE - format=export-1"
COLUMNS = ("export_batch_id", "payout_reference", "as_of", "beneficiary_kind", "beneficiary_id", "amount_inr_paise",
           "currency", "payout_account_id", "account_last4", "account_fingerprint")
NEW_TABLES = ("ledger_payout_exports", "ledger_payout_export_deliveries")
APP_READ = ("ledger_payout_export_deliveries",)  # no body: the bytes come only through the step-up definer
PROBLEM_NEW = "public.ledger_payout_batch_problem(bigint, text)"
EXPORT_FN = "public.ledger_payout_export_batch(bigint)"
BLOCK_FN = "public.ledger_payout_batch_payment_block(bigint)"
REPLACED = ("APPROVE_SQL", "MANIFEST_SQL", "REJECT_SQL", "PREPARE_SQL", "CLOSE_SQL")
LOCK_FN = "public.ledger_payout_lock(interval)"
FENCE_FN = "public.payout_source_fence()"
# Every base table read by payment_payout_block_rows, payment_payout_gate, payout_blocks_in_force,
# payment_stripe_coverage and ledger_payout_figures (through their views and helper functions) at this head. A write to
# any of them can create or release a block or change a balance: each takes the payout lock SHARED. The DB test derives
# the same set from the catalog and fails when a migration adds a source without the fence (T4).
FENCED = ("donation_accounting_evaluations", "donation_reversals", "donations", "ledger_adjustments", "ledger_entries",
          "ledger_payout_instruction_voids", "ledger_payout_instructions", "ledger_payout_rules",
          "payment_accounting_state", "payment_evidence_mismatch_resolutions", "payment_integrity_events",
          "payment_monitor_runs", "payment_reversal_monitor_runs", "payment_webhook_events", "stripe_charge_snapshots",
          "stripe_reconciler_findings", "stripe_reconciler_resolutions")
EXCLUDED_OLD = ("account_missing", "account_unverified", "fx_unreconciled")
EXCLUDED = EXCLUDED_OLD + ("payout_block", "payout_gate_closed")
MAX_SKEW = "30 seconds"  # proposal §2.1: the longest a payout action may have waited before it decides
LOCK_TIMEOUT_MS = 5000  # a payout action waits at most this for writers holding the fence, then refuses (busy)
_LOCK = f"PERFORM pg_advisory_xact_lock({LOCK_SPACE}, 0);"
_FENCED_LOCK = "PERFORM public.ledger_payout_lock();"


def _action_check(actions, valid: bool = True) -> None:  # this module's own op (the head tests record it)
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    op.execute(f"ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({M._q(actions)})){'' if valid else ' NOT VALID'}")


def _once(sql: str, old: str, new: str) -> str:
    assert sql.count(old) == 1, old
    return sql.replace(old, new)


def _replace_fn(sql: str) -> str:
    return _once(sql, "CREATE FUNCTION ", "CREATE OR REPLACE FUNCTION ")


_OPEN_OLD = ("ELSIF EXISTS (SELECT 1 FROM public.ledger_payout_batch_events e WHERE e.batch_id = p_batch\n"
             "                      AND e.event <> 'approved') OR b.built_at < now() - " + WINDOW + " THEN\n"
             "            RETURN 'not_open';")
_OPEN_NEW = f"""ELSIF p_for <> 'export' AND (EXISTS (SELECT 1 FROM public.ledger_payout_batch_events e
                      WHERE e.batch_id = p_batch AND e.event <> 'approved') OR b.built_at < now() - {WINDOW}) THEN
            RETURN 'not_open';
        ELSIF p_for = 'export' AND EXISTS (SELECT 1 FROM public.ledger_payout_batch_events e
                      WHERE e.batch_id = p_batch AND e.event IN ('rejected', 'expired', 'exported')) THEN
            RETURN 'not_open';
        ELSIF p_for = 'export' AND NOT EXISTS (SELECT 1 FROM public.ledger_payout_batch_events e
                      WHERE e.batch_id = p_batch AND e.event = 'manifested') THEN
            RETURN 'not_manifested';
        -- the export window counts from the manifest (the step before it), like the approval window from the build
        ELSIF p_for = 'export' AND (SELECT m.recorded_at FROM public.ledger_payout_batch_events m
                      WHERE m.batch_id = p_batch AND m.event = 'manifested') < now() - {WINDOW} THEN
            RETURN 'not_open';"""

_PROBLEM = M.PROBLEM_SQL
_PROBLEM = _once(_PROBLEM, "ledger_payout_batch_problem(p_batch bigint) RETURNS text",
                 "ledger_payout_batch_problem(p_batch bigint, p_for text) RETURNS text")
_PROBLEM = _once(_PROBLEM, "        SELECT * INTO b FROM public.ledger_payout_batches WHERE id = p_batch;\n",
                 "        IF p_for IS NULL OR p_for NOT IN ('approve', 'manifest', 'export') THEN\n"
                 "            RETURN 'bad_request';\n        END IF;\n"
                 "        SELECT * INTO b FROM public.ledger_payout_batches WHERE id = p_batch;\n")
_PROBLEM = _once(_PROBLEM, _OPEN_OLD, _OPEN_NEW)
# last, so every earlier answer stays what it was
PROBLEM_SQL = _once(_PROBLEM, "        RETURN NULL;\n    END $$",
                    "        RETURN public.ledger_payout_batch_payment_block(p_batch);\n    END $$")

# A block or a closed gate (W4, 0084): an error inside either function propagates, so it refuses too.
BLOCK_SQL = """
    CREATE FUNCTION public.ledger_payout_batch_payment_block(p_batch bigint) RETURNS text
    LANGUAGE plpgsql STABLE SET search_path = pg_catalog, pg_temp AS $$
    DECLARE v text;
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.payment_payout_gate() g WHERE g.ok) THEN
            RETURN 'payout_gate_closed';  -- closed for every provider: nothing moves on, whatever the lines
        END IF;
        -- shortcut: one call per creator line, each scans the block rows; read them once if batches grow large
        SELECT CASE WHEN bool_or(f.reason = 'gate_closed') THEN 'payout_gate_closed'
                    WHEN count(*) > 0 THEN 'payout_block' END
            INTO v
            FROM public.ledger_payout_batch_lines l
            CROSS JOIN LATERAL public.payout_blocks_in_force(l.streamer_id, now()) f
            WHERE l.batch_id = p_batch AND l.excluded_reason IS NULL;
        RETURN v;
    END $$
"""

_CALL = "public.ledger_payout_batch_problem(p_batch)"
APPROVE_SQL = _once(_once(_replace_fn(M.APPROVE_SQL), _CALL, "public.ledger_payout_batch_problem(p_batch, 'approve')"),
                    _LOCK, _FENCED_LOCK)
MANIFEST_SQL = _once(_once(_replace_fn(M.MANIFEST_SQL), _CALL,
                           "public.ledger_payout_batch_problem(p_batch, 'manifest')"), _LOCK, _FENCED_LOCK)
# a manifested, unexported batch can still be rejected (nothing left the system): only the terminal events block it,
# so an EXPORTED batch is immutable until A3 (owner 12-13 decision 3). Owner-only (decision 2): the recorded owner
# account, checked here in the definer on the claimed grant's user, so a route is never the only gate.
_REJ = _once(_once(_replace_fn(M.REJECT_SQL), "AND e.event <> 'approved') THEN",
                   "AND e.event IN ('rejected', 'expired', 'exported')) THEN"), _LOCK, _FENCED_LOCK)
_REJ = _once(_REJ, "RETURN QUERY SELECT 'not_open'::text, NULL::integer; RETURN;  -- a stale batch may still be rejected\n"
                   "        END IF;",
             "RETURN QUERY SELECT 'not_open'::text, NULL::integer; RETURN;  -- a stale batch may still be rejected\n"
             f"        ELSIF NOT EXISTS ({M.POLICY_NOW}) THEN\n"
             "            RETURN QUERY SELECT 'owner_unset'::text, NULL::integer; RETURN;\n"
             "        END IF;")
REJECT_SQL = _once(_REJ, "        INSERT INTO public.ledger_payout_batch_events (batch_id, event, actor_user_id, grant_id, "
                         "reason)",
                   "        -- after the claim: the caller rolls back on any result but rejected (the grant unspent)\n"
                   f"        IF v_actor IS DISTINCT FROM ({M.POLICY_NOW}) THEN\n"
                   "            RETURN QUERY SELECT 'not_owner'::text, NULL::integer; RETURN;\n"
                   "        END IF;\n"
                   "        INSERT INTO public.ledger_payout_batch_events (batch_id, event, actor_user_id, grant_id, "
                   "reason)")
# a manifested batch expires WINDOW after its manifest (not after its build); an exported batch never expires
_PREP = _replace_fn(M.PREPARE_SQL)
_PREP = _once(_PREP, "WHERE b.built_at < now() - " + WINDOW,
              "WHERE COALESCE((SELECT m.recorded_at FROM public.ledger_payout_batch_events m\n"
              "                            WHERE m.batch_id = b.id AND m.event = 'manifested'), b.built_at)\n"
              "                  < now() - " + WINDOW)
_PREP = _once(_PREP, "AND e.event <> 'approved')\n        LOOP", "AND e.event IN ('rejected', 'expired', 'exported'))\n        LOOP")
PREPARE_SQL = _once(_once(_PREP, "expired unmanifested", "expired before it was exported"), _LOCK, _FENCED_LOCK)

# LB-0090: the build applies 0084's blocks with 9007's stage predicate at the same instant (now(), not as_of: a block on
# a donation newer than as_of would otherwise pass the build and refuse every later stage, holding the whole batch)
_CLOSE = _once(_replace_fn(M.CLOSE_SQL), _LOCK, _FENCED_LOCK)
_CLOSE = _once(_CLOSE, """            RETURN QUERY SELECT 'not_after_latest'::text, NULL::bigint; RETURN;  -- periods only move forward
        END IF;
""", """            RETURN QUERY SELECT 'not_after_latest'::text, NULL::bigint; RETURN;  -- periods only move forward
        END IF;
        IF NOT EXISTS (SELECT 1 FROM public.payment_payout_gate() g WHERE g.ok) THEN
            RETURN QUERY SELECT 'payout_gate_closed'::text, NULL::bigint; RETURN;  -- closed for every provider
        END IF;
""")
_CLOSE = _once(_CLOSE, """                                     AND g.posted_at <= p_as_of) THEN 'fx_unreconciled' END AS excluded_reason""",
               """                                     AND g.posted_at <= p_as_of) THEN 'fx_unreconciled'
                        -- LB-0090: excluded, voided below, so the amount stays owed and is never "paid"
                        WHEN k.gate THEN 'payout_gate_closed'
                        WHEN k.n > 0 THEN 'payout_block' END AS excluded_reason""")
CLOSE_SQL = _once(_CLOSE, """            LEFT JOIN LATERAL public.ledger_payout_account_fingerprint(p.streamer_id) f ON true
""", """            LEFT JOIN LATERAL public.ledger_payout_account_fingerprint(p.streamer_id) f ON true
            CROSS JOIN LATERAL (SELECT count(*) AS n, COALESCE(bool_or(i.reason = 'gate_closed'), false) AS gate
                                FROM public.payout_blocks_in_force(p.streamer_id, now()) i) k
""")

# Fired AFTER each statement on a FENCED table, whoever writes (definer, app SQL, ETL, psql): shared holders never
# wait for each other; an exclusive payout action waits for them, and they wait for it.
FENCE_SQL = f"""
    CREATE FUNCTION public.payout_source_fence() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        PERFORM pg_catalog.pg_advisory_xact_lock_shared({LOCK_SPACE}, 0);
        RETURN NULL;
    END $$
"""

# The first statement of every payout action. p_max_skew may only shorten the bound (the tests call it directly).
LOCK_SQL = f"""
    CREATE FUNCTION public.ledger_payout_lock(p_max_skew interval DEFAULT interval '{MAX_SKEW}') RETURNS void
    LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        -- a REPEATABLE READ / SERIALIZABLE snapshot predates the lock, so the re-check would not see a writer it waited for
        IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'payout actions run at READ COMMITTED only' USING ERRCODE = 'invalid_transaction_state';
        END IF;
        IF (SELECT s.setting::bigint FROM pg_catalog.pg_settings s WHERE s.name = 'lock_timeout')
           NOT BETWEEN 1 AND {LOCK_TIMEOUT_MS} THEN
            PERFORM pg_catalog.set_config('lock_timeout', '{LOCK_TIMEOUT_MS}ms', true);  -- never wait unbounded
        END IF;
        PERFORM pg_catalog.pg_advisory_xact_lock({LOCK_SPACE}, 0);
        -- the gate's freshness conditions read now() (transaction start): refuse when that instant is too old
        IF pg_catalog.clock_timestamp() - pg_catalog.now() > LEAST(p_max_skew, interval '{MAX_SKEW}') THEN
            RAISE EXCEPTION 'payout_busy: the payout lock was held too long, try again'
                USING ERRCODE = 'lock_not_available';
        END IF;
    END $$
"""

TABLES_SQL = """
    CREATE TABLE public.ledger_payout_exports (
        batch_id bigint PRIMARY KEY REFERENCES public.ledger_payout_batches(id) ON DELETE RESTRICT,
        format_version text NOT NULL CHECK (format_version = 'export-1'),
        body text NOT NULL,
        sha256 text NOT NULL UNIQUE CHECK (sha256 ~ '^[0-9a-f]{64}$'),
        manifest_sha256 text NOT NULL REFERENCES public.ledger_payout_manifests(sha256) ON DELETE RESTRICT,
        row_count integer NOT NULL CHECK (row_count >= 0),
        total_inr_paise bigint NOT NULL CHECK (total_inr_paise >= 0),
        actor_user_id uuid NOT NULL,
        grant_id uuid NOT NULL,
        recorded_by text NOT NULL DEFAULT session_user,
        recorded_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT ledger_payout_exports_hash CHECK (sha256 = encode(sha256(convert_to(body, 'UTF8')), 'hex')),
        CONSTRAINT ledger_payout_exports_banner CHECK (body LIKE '# HYPERCHAT PAYOUT EXPORT - NOT EXECUTED%')
    );
    CREATE TABLE public.ledger_payout_export_deliveries (
        batch_id bigint NOT NULL REFERENCES public.ledger_payout_exports(batch_id) ON DELETE RESTRICT,
        delivery_no integer NOT NULL CHECK (delivery_no >= 1),
        sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
        actor_user_id uuid NOT NULL,
        grant_id uuid NOT NULL,
        recorded_by text NOT NULL DEFAULT session_user,
        delivered_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (batch_id, delivery_no)
    )
"""

EXPORT_SQL = f"""
    CREATE FUNCTION public.ledger_payout_export_batch(p_batch bigint)
    RETURNS TABLE (o_result text, o_body text, o_sha256 text, o_delivery integer)
    LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE
        v_grant uuid;
        v_actor uuid;
        v_owner uuid;
        v_problem text;
        v_body text;
        v_sha text;
        v_manifest text;
        v_delivery integer;
        v_exists boolean;
        b public.ledger_payout_batches;
    BEGIN
        IF p_batch IS NULL THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::text, NULL::text, NULL::integer; RETURN;
        END IF;
        PERFORM public.ledger_payout_lock();
        v_owner := ({POLICY_NOW});
        IF v_owner IS NULL THEN
            RETURN QUERY SELECT 'owner_unset'::text, NULL::text, NULL::text, NULL::integer; RETURN;
        ELSIF NOT EXISTS (SELECT 1 FROM public.users u WHERE u.id = v_owner AND u.is_active AND u.role = 'admin') THEN
            RETURN QUERY SELECT 'owner_inactive'::text, NULL::text, NULL::text, NULL::integer; RETURN;
        END IF;
        SELECT EXISTS (SELECT 1 FROM public.ledger_payout_exports x WHERE x.batch_id = p_batch) INTO v_exists;
        IF NOT v_exists THEN  -- a first export: the batch must be manifested, approved by this owner, and still valid
            v_problem := public.ledger_payout_batch_problem(p_batch, 'export');
            IF v_problem IS NOT NULL THEN
                RETURN QUERY SELECT v_problem, NULL::text, NULL::text, NULL::integer; RETURN;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM public.ledger_payout_batch_events e WHERE e.batch_id = p_batch
                           AND e.event = 'approved' AND e.actor_user_id = v_owner) THEN
                RETURN QUERY SELECT 'not_approved'::text, NULL::text, NULL::text, NULL::integer; RETURN;
            END IF;
        ELSE  -- the stored bytes do not leave again while a block is in force
            v_problem := public.ledger_payout_batch_payment_block(p_batch);
            IF v_problem IS NOT NULL THEN
                RETURN QUERY SELECT v_problem, NULL::text, NULL::text, NULL::integer; RETURN;
            END IF;
        END IF;
        v_grant := public.stepup_authorize('{EXPORT_ACTION}', 'payout-batch:' || p_batch, '{{}}'::jsonb,
                                           'ledger_payout_exports.insert');
        IF v_grant IS NULL THEN  -- a grant is required whatever stepup_enforcement says
            RETURN QUERY SELECT 'step_up_required'::text, NULL::text, NULL::text, NULL::integer; RETURN;
        END IF;
        SELECT g.user_id INTO v_actor FROM public.stepup_grants g WHERE g.id = v_grant;
        IF v_actor IS DISTINCT FROM v_owner THEN  -- refusals after the claim roll back at the caller
            RETURN QUERY SELECT 'not_owner'::text, NULL::text, NULL::text, NULL::integer; RETURN;
        END IF;
        IF v_exists THEN  -- re-delivery: the identical stored bytes, never a rebuild
            SELECT x.body, x.sha256 INTO v_body, v_sha FROM public.ledger_payout_exports x WHERE x.batch_id = p_batch;
            IF v_sha IS DISTINCT FROM encode(sha256(convert_to(v_body, 'UTF8')), 'hex') THEN
                RAISE EXCEPTION 'the stored payout export does not match its checksum' USING ERRCODE = 'data_corrupted';
            END IF;
        ELSE
            SELECT * INTO b FROM public.ledger_payout_batches WHERE id = p_batch;
            SELECT m.sha256 INTO v_manifest FROM public.ledger_payout_manifests m WHERE m.batch_id = p_batch;
            -- deterministic: banner, the chain line, header, one LF-terminated row per included line ordered by
            -- creator then instruction; only ids, integers, hex and digits (no free text, no bank details)
            SELECT '{BANNER}' || E'\\n' || '# batch=' || p_batch::text || ' manifest_sha256=' || v_manifest || E'\\n'
                       || '{",".join(COLUMNS)}' || E'\\n' || COALESCE(string_agg(
                       concat_ws(',', b.id, l.instruction_id,
                                 to_char(b.as_of AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
                                 l.beneficiary_kind, l.streamer_id, l.amount_inr_paise, 'INR', l.payout_account_id,
                                 COALESCE(l.account_last4, ''), l.account_fingerprint) || E'\\n',
                       '' ORDER BY l.streamer_id, l.instruction_id), '')
                INTO v_body
                FROM public.ledger_payout_batch_lines l WHERE l.batch_id = p_batch AND l.excluded_reason IS NULL;
            v_sha := encode(sha256(convert_to(v_body, 'UTF8')), 'hex');
            INSERT INTO public.ledger_payout_exports (batch_id, format_version, body, sha256, manifest_sha256,
                    row_count, total_inr_paise, actor_user_id, grant_id)
                VALUES (p_batch, '{FORMAT}', v_body, v_sha, v_manifest, b.line_count, b.total_inr_paise, v_actor,
                        v_grant);
            INSERT INTO public.ledger_payout_batch_events (batch_id, event, actor_user_id, grant_id)
                VALUES (p_batch, 'exported', v_actor, v_grant);
        END IF;
        SELECT COALESCE(max(d.delivery_no), 0) + 1 INTO v_delivery
            FROM public.ledger_payout_export_deliveries d WHERE d.batch_id = p_batch;
        INSERT INTO public.ledger_payout_export_deliveries (batch_id, delivery_no, sha256, actor_user_id, grant_id)
            VALUES (p_batch, v_delivery, v_sha, v_actor, v_grant);
        RETURN QUERY SELECT CASE WHEN v_exists THEN 'redelivered' ELSE 'exported' END, v_body, v_sha, v_delivery;
    END $$
"""

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; p text; t text; f text; bad text[] := '{{}}';
    BEGIN
        FOREACH g IN ARRAY ARRAY[{M._q(sorted({*M.RUNTIME, 'hyperchat_readonly', 'hyperchat_ledger'}))}, 'public'] LOOP
            FOREACH t IN ARRAY ARRAY[{M._q(NEW_TABLES)}] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                    IF has_table_privilege(g, 'public.' || t, p)
                       <> (p = 'SELECT' AND (g = 'hyperchat_readonly' OR (g = 'hyperchat_app' AND t IN ({M._q(APP_READ)})))) THEN
                        bad := bad || format('%s %s on %s', g, p, t);
                    END IF;
                END LOOP;
            END LOOP;
            FOREACH f IN ARRAY ARRAY['{PROBLEM_NEW}', '{BLOCK_FN}', '{EXPORT_FN}', '{LOCK_FN}', '{FENCE_FN}', '{M.CLOSE}',
                                     '{M.PREPARE}', '{M.APPROVE}', '{M.REJECT}', '{M.MANIFEST}'] LOOP
                IF has_function_privilege(g, f, 'EXECUTE')
                   <> ((g = 'hyperchat_app' AND f IN ('{EXPORT_FN}', '{M.APPROVE}', '{M.REJECT}', '{M.MANIFEST}'))
                       OR (g = 'hyperchat_ledger' AND f IN ('{M.CLOSE}', '{M.PREPARE}'))) THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        -- the L2 fence: every source relation carries the enabled statement trigger, and only those
        IF (SELECT array_agg(c.relname::text ORDER BY c.relname) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
            WHERE t.tgfoid = '{FENCE_FN}'::regprocedure AND t.tgenabled = 'O'
              AND t.tgname = c.relname || '_payout_fence') IS DISTINCT FROM ARRAY[{M._q(sorted(FENCED))}]::text[]
           OR (SELECT count(*) FROM pg_trigger t WHERE t.tgfoid = '{FENCE_FN}'::regprocedure) <> {len(FENCED)} THEN
            bad := bad || 'the payout source fence is not on exactly the source relations';
        END IF;
        IF (SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace
            AND proname = 'ledger_payout_batch_problem') <> 1 THEN
            bad := bad || 'ledger_payout_batch_problem has more than one overload';
        END IF;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION 'payout export migration stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    _action_check(ACTIONS)
    op.execute("ALTER TABLE public.ledger_payout_batch_events DROP CONSTRAINT ledger_payout_batch_events_event_check")
    op.execute("ALTER TABLE public.ledger_payout_batch_events ADD CONSTRAINT ledger_payout_batch_events_event_check "
               "CHECK (event IN ('approved', 'rejected', 'expired', 'manifested', 'exported'))")
    op.execute("DROP INDEX public.ledger_payout_batch_events_terminal")
    op.execute("CREATE UNIQUE INDEX ledger_payout_batch_events_terminal ON public.ledger_payout_batch_events "
               "(batch_id) WHERE event IN ('rejected', 'expired', 'exported')")
    op.execute("CREATE UNIQUE INDEX ledger_payout_batch_events_manifested ON public.ledger_payout_batch_events "
               "(batch_id) WHERE event = 'manifested'")
    op.execute(TABLES_SQL)
    for table in NEW_TABLES:  # append-only for every role, the owner too (0067's guard, unchanged)
        op.execute(f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON public.{table} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {table}_append_only_truncate BEFORE TRUNCATE ON public.{table} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute("ALTER TABLE public.ledger_payout_batch_lines DROP CONSTRAINT "
               "ledger_payout_batch_lines_excluded_reason_check")
    op.execute("ALTER TABLE public.ledger_payout_batch_lines ADD CONSTRAINT ledger_payout_batch_lines_excluded_reason_check "
               f"CHECK (excluded_reason IN ({M._q(EXCLUDED)}))")
    op.execute(FENCE_SQL)
    op.execute(LOCK_SQL)
    for table in FENCED:  # L2: shared payout lock for every writer of a block, gate or balance source
        op.execute(f"CREATE TRIGGER {table}_payout_fence AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE "
                   f"ON public.{table} FOR EACH STATEMENT EXECUTE FUNCTION {FENCE_FN}")
    op.execute(BLOCK_SQL)
    op.execute(PROBLEM_SQL)  # the new two-argument function first; its callers are re-rendered next
    for sql in (APPROVE_SQL, MANIFEST_SQL, REJECT_SQL, PREPARE_SQL, CLOSE_SQL, EXPORT_SQL):
        op.execute(sql)
    op.execute(f"DROP FUNCTION {M.PROBLEM}")  # exactly one overload remains
    for table in NEW_TABLES:
        op.execute(f"REVOKE ALL ON public.{table} FROM {EVERYONE}")
        op.execute(f"GRANT SELECT ON public.{table} TO hyperchat_readonly")
    for table in APP_READ:
        op.execute(f"GRANT SELECT ON public.{table} TO hyperchat_app")
    op.execute(f"REVOKE ALL ON FUNCTION {PROBLEM_NEW}, {BLOCK_FN}, {EXPORT_FN}, {LOCK_FN}, {FENCE_FN} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {EXPORT_FN} TO hyperchat_app")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.ledger_payout_exports)
               OR EXISTS (SELECT 1 FROM public.ledger_payout_batch_events WHERE event = 'exported')
               OR EXISTS (SELECT 1 FROM public.ledger_payout_batch_lines
                          WHERE excluded_reason IN ('payout_block', 'payout_gate_closed'))
               OR EXISTS (SELECT 1 FROM public.ledger_payout_batch_events e WHERE e.event IN ('rejected', 'expired')
                          AND EXISTS (SELECT 1 FROM public.ledger_payout_batch_events m WHERE m.batch_id = e.batch_id
                                      AND m.event = 'manifested')) THEN
                RAISE EXCEPTION 'downgrade of 9007 stopped: payout exports exist, a manifested batch was rejected '
                                'or expired, or a line was excluded for a payout block (rollback of a deployed '
                                'ledger is a restore)';
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {EXPORT_FN}")
    op.execute(M.PROBLEM_SQL)  # the one-argument function back, then its callers as 0090 rendered them
    for sql in (M.APPROVE_SQL, M.MANIFEST_SQL, M.REJECT_SQL, M.PREPARE_SQL, M.CLOSE_SQL):
        op.execute(_replace_fn(sql))
    op.execute(f"DROP FUNCTION {PROBLEM_NEW}, {BLOCK_FN}")
    for table in FENCED:
        op.execute(f"DROP TRIGGER {table}_payout_fence ON public.{table}")
    op.execute(f"DROP FUNCTION {FENCE_FN}, {LOCK_FN}")
    op.execute("ALTER TABLE public.ledger_payout_batch_lines DROP CONSTRAINT "
               "ledger_payout_batch_lines_excluded_reason_check")
    op.execute("ALTER TABLE public.ledger_payout_batch_lines ADD CONSTRAINT ledger_payout_batch_lines_excluded_reason_check "
               f"CHECK (excluded_reason IN ({M._q(EXCLUDED_OLD)}))")
    op.execute(f"REVOKE ALL ON FUNCTION {M.PROBLEM} FROM {EVERYONE}")
    op.execute("DROP TABLE public.ledger_payout_export_deliveries, public.ledger_payout_exports")
    op.execute("DROP INDEX public.ledger_payout_batch_events_manifested")
    op.execute("DROP INDEX public.ledger_payout_batch_events_terminal")
    op.execute("CREATE UNIQUE INDEX ledger_payout_batch_events_terminal ON public.ledger_payout_batch_events "
               "(batch_id) WHERE event <> 'approved'")
    op.execute("ALTER TABLE public.ledger_payout_batch_events DROP CONSTRAINT ledger_payout_batch_events_event_check")
    op.execute("ALTER TABLE public.ledger_payout_batch_events ADD CONSTRAINT ledger_payout_batch_events_event_check "
               "CHECK (event IN ('approved', 'rejected', 'expired', 'manifested'))")
    _action_check(OLD_ACTIONS, valid=False)
