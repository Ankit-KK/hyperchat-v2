"""Creator reserves and owner-approved adjustments, and one confirmation after a restore. Draft: deployment and any real
reserve need their own go.

Revision ID: 0125
Revises: 0124

Nothing here moves money. The installation writes no row and changes no payout figure.

* ledger_creator_reserve_events: every step (imposed, changed, released) of a creator's reserve, one chain per creator and
  kind, append-only. Each step names the one before it, has a gapless number and the SHA-256 of the row before.
  ledger_creator_reserve_record writes it with the recorded owner's passkey on every stored value (0124's
  ledger_settlement_owner_grant). The review date is mandatory; nothing ends by itself.
* A rate (kind 'rate') counts for donations that ARRIVED after the step: the moment V2 recorded the payment as successful
  (ledger_donation_arrived), not the order and not the approval. A donation is held at the lowest rate in force from its
  arrival until now, and together with the provider's reserve at most in full. ledger_payout_figures adds it to
  o_reserved. A fixed amount (kind 'amount') has its place in the table; the function answers amount_not_available
  until its calculation is part of this migration.
* An instruction notes the newest step it was calculated with (rules -> creator_reserve, absent without one). A batch
  whose creator has another newest step is refused (reserve_changed); an instruction like that is left out of a new
  batch, so its amount stays owed. An exported batch stays as it is, and the reads list it.
* ledger_adjustments (0075): ledger_shadow_adjustment_record no longer takes an administrator's id. It is a hyperchat_app
  function that needs the recorded owner's passkey on every stored value. The same request again gives the first result
  and writes nothing; a further adjustment on the same evidence must name the newest one with it. 0075's limits stay.
* ledger_payout_restore_confirmations: a new batch, every event of a batch, a void, a manifest, an export, its delivery
  and a payout clearance need the recorded owner's confirmation of the reserves, adjustments, exports and voided exported
  lines for THIS database (transcription_database(), 0116: another one after a restore). Until then
  ledger_payout_walk_prepare expires and voids nothing, ledger_payout_batch_close answers restore_unconfirmed, and the
  calculation goes on. The installation writes no confirmation, so the first one is needed too. docs/backup-recovery.md
  has the confirmation as a step of its own.
* ledger_adjustments_guard: a row in any of the three tables needs the recorded owner's grant for its action, spent and
  claimed in the same transaction, whoever writes it.
* admin_closed_history (0114) shows when and by whom a reserve step, an adjustment or a confirmation was recorded; no
  amount and no reason.

Locks. A reserve step: the payout lock, then the owner's grant. An adjustment: one lock for all adjustments, the
creator's lock of 0075, then the grant; the fence's shared payout lock comes with the insert, as in the payout
calculation. A confirmation: the adjustments' lock, then the payout lock, then the grant. The fence is also on the two
tables the figures read from now on: the reserve steps and payment_recovery_events.

Downgrade puts the earlier texts back and refuses while a reserve step, a passkey adjustment, a confirmation or a line
left out for reserve_changed exists.
"""

import importlib.util
import pathlib
import re

from alembic import op

revision = "0125"
down_revision = "0124"
branch_labels = None
depends_on = None

_HERE = pathlib.Path(__file__).parent


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem}_for_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _once(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, (text.count(old), old)
    return text.replace(old, new)


def _replace_fn(sql: str) -> str:
    return sql if "CREATE OR REPLACE FUNCTION " in sql else _once(sql, "CREATE FUNCTION ", "CREATE OR REPLACE FUNCTION ")


_ROLES = _load(_HERE.parent / "runtime_roles.py")
_PAYOUT = _load(_HERE / "0075_ledger_payout_shadow.py")
_BATCHES = _load(_HERE / "0090_ledger_payout_batches.py")
_EXPORT = _load(_HERE / "0097_ledger_payout_export.py")
_HISTORY = _load(_HERE / "0114_admin_account_history.py")
_SHARES = _load(_HERE / "0122_ledger_fx_final_shares.py")
_HELD = _load(_HERE / "0123_ledger_held_funds.py")
_OWNER = _load(_HERE / "0124_settlement_owner_records.py")
EVERYONE = _ROLES.everyone()
_q = _OWNER._RECORDS._Q
OLD_ACTIONS = _OWNER.ACTIONS
RESERVE_ACTION, ADJUST_ACTION, CONFIRM_ACTION = ("ledger.creator.reserve", "ledger.creator.adjustment",
                                                 "ledger.payout.restore_confirm")
ACTIONS = OLD_ACTIONS + (RESERVE_ACTION, ADJUST_ACTION, CONFIRM_ACTION)  # app.stepup.canonical.ACTIONS

SEC = "SECURITY DEFINER SET search_path = pg_catalog, pg_temp"
READER, APP = "hyperchat_readonly", "hyperchat_app"
RESERVES, ADJUSTMENTS, CONFIRMATIONS = ("public.ledger_creator_reserve_events", "public.ledger_adjustments",
                                        "public.ledger_payout_restore_confirmations")
NEW_TABLES = (RESERVES, CONFIRMATIONS)
UNCONFIRMED = "HC125"
MAX_PAISE = 9_999_999_999_999
ADJUST_LOCK = f"pg_advisory_xact_lock({_PAYOUT.LOCK_SPACE}, 0)"  # before any creator's lock of the same space
TODAY = "(now() AT TIME ZONE 'UTC')::date"

ARRIVED = "public.ledger_donation_arrived(uuid)"
STEPS = "public.ledger_creator_reserve_steps(uuid)"
STATE = "public.ledger_owner_records_state()"
CONFIRMED = "public.ledger_payout_restore_confirmed()"
RESTORE_GUARD = "public.ledger_payout_restore_guard()"
EXPORTED_WITH = "public.ledger_creator_exported_batches(uuid, timestamptz)"
RESERVE = "public.ledger_creator_reserve_record(uuid, text, text, bigint, bigint, integer, text, text, text, date, text, text)"
ADJUST = "public.ledger_shadow_adjustment_record(uuid, text, bigint, text, text, text, bigint)"
CONFIRM = "public.ledger_payout_restore_confirm(text, text, bigint, bigint, bigint, bigint, text, text, text)"
RESERVES_LIST = "public.ledger_creator_reserves_list(uuid, uuid, integer, integer)"
ADJUSTMENTS_LIST = "public.ledger_creator_adjustments_list(uuid, uuid, integer, integer)"
RESTORE_STATE = "public.ledger_payout_restore_state(uuid)"
OWN = "public.ledger_creator_reserve_own(uuid)"
OPEN = (RESERVE, ADJUST, CONFIRM, RESERVES_LIST, ADJUSTMENTS_LIST, RESTORE_STATE, OWN)  # hyperchat_app
READ_FNS = (ARRIVED, STEPS)  # the figures run with their caller's rights (0123)
CLOSED = (STATE, CONFIRMED, RESTORE_GUARD, EXPORTED_WITH)
FENCED = (RESERVES, "public.payment_recovery_events")  # what the figures read from now on (0097's fence)
NEEDS_CONFIRMATION = ("public.ledger_payout_batches", "public.ledger_payout_instruction_voids",
                      "public.ledger_payout_batch_events", "public.ledger_payout_manifests", "public.ledger_payout_exports",
                      "public.ledger_payout_export_deliveries", "public.payment_payout_clearances")
EXCLUDED = (*_EXPORT.EXCLUDED, "reserve_changed")


def _text(column: str, low: int, high: int) -> str:
    return (f"char_length({column}) BETWEEN {low} AND {high} AND {column} = btrim({column}) "
            f"AND {column} !~ '[[:cntrl:]]'")


TABLES_SQL = f"""
    CREATE TABLE {RESERVES} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        entry_no bigint NOT NULL UNIQUE CHECK (entry_no > 0),  -- gapless over the table
        previous_sha256 text CHECK (previous_sha256 ~ '^[0-9a-f]{{64}}$'),  -- of the row numbered before this one
        streamer_id uuid NOT NULL REFERENCES public.streamers (id) ON DELETE RESTRICT,
        kind text NOT NULL CHECK (kind IN ('amount', 'rate')),
        step text NOT NULL CHECK (step IN ('imposed', 'changed', 'released')),
        previous_id bigint UNIQUE,  -- a step is followed once
        amount_inr_paise bigint CHECK (amount_inr_paise BETWEEN 1 AND {MAX_PAISE}),
        rate_bp integer CHECK (rate_bp BETWEEN 1 AND 10000),
        reason text NOT NULL CHECK ({_text("reason", 10, 500)}),  -- internal
        creator_text text CHECK ({_text("creator_text", 10, 500)}),  -- what the creator reads
        release_condition text CHECK ({_text("release_condition", 10, 500)}),
        review_on date,
        evidence_ref text NOT NULL CHECK ({_text("evidence_ref", 1, 500)}),
        evidence_sha256 text NOT NULL CHECK (evidence_sha256 ~ '^[0-9a-f]{{64}}$'),
        actor_user_id uuid NOT NULL,  -- no FK, as the adjustments
        grant_id uuid NOT NULL UNIQUE,
        recorded_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (id, streamer_id, kind),
        FOREIGN KEY (previous_id, streamer_id, kind) REFERENCES {RESERVES} (id, streamer_id, kind),
        CONSTRAINT ledger_creator_reserve_events_chain CHECK ((entry_no = 1) = (previous_sha256 IS NULL)
            AND (step = 'imposed' OR previous_id IS NOT NULL)),
        CONSTRAINT ledger_creator_reserve_events_values CHECK (CASE WHEN step = 'released'
            THEN num_nonnulls(amount_inr_paise, rate_bp, creator_text, release_condition, review_on) = 0
            ELSE num_nonnulls(creator_text, release_condition, review_on) = 3
                 AND (amount_inr_paise IS NOT NULL) = (kind = 'amount') AND (rate_bp IS NOT NULL) = (kind = 'rate') END)
    );
    CREATE UNIQUE INDEX ledger_creator_reserve_events_first ON {RESERVES} (streamer_id, kind) WHERE previous_id IS NULL;
    CREATE INDEX ledger_creator_reserve_events_creator_idx ON {RESERVES} (streamer_id, kind, entry_no);
    CREATE TABLE {CONFIRMATIONS} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        database_identity text NOT NULL,
        fingerprint_sha256 text NOT NULL CHECK (fingerprint_sha256 ~ '^[0-9a-f]{{64}}$'),
        reserve_steps bigint NOT NULL CHECK (reserve_steps >= 0),
        adjustments bigint NOT NULL CHECK (adjustments >= 0),
        exports bigint NOT NULL CHECK (exports >= 0),
        exported_voids bigint NOT NULL CHECK (exported_voids >= 0),
        reason text NOT NULL CHECK ({_text("reason", 10, 500)}),
        evidence_ref text NOT NULL CHECK ({_text("evidence_ref", 1, 500)}),
        evidence_sha256 text NOT NULL CHECK (evidence_sha256 ~ '^[0-9a-f]{{64}}$'),
        actor_user_id uuid NOT NULL,
        grant_id uuid NOT NULL UNIQUE,
        confirmed_at timestamptz NOT NULL DEFAULT now()
    );
    ALTER TABLE {ADJUSTMENTS}
        ADD COLUMN currency character(3) NOT NULL DEFAULT 'INR' CHECK (currency = 'INR'),
        ADD COLUMN follows_id bigint UNIQUE REFERENCES {ADJUSTMENTS} (id),  -- the earlier one with the same evidence
        ADD COLUMN grant_id uuid UNIQUE,
        ADD COLUMN entry_no bigint UNIQUE CHECK (entry_no > 0),
        ADD COLUMN previous_sha256 text CHECK (previous_sha256 ~ '^[0-9a-f]{{64}}$');
    -- NOT VALID: the adjustments recorded before the passkey stay as they are, without a grant and a number
    ALTER TABLE {ADJUSTMENTS} ADD CONSTRAINT ledger_adjustments_owner_check
        CHECK (grant_id IS NOT NULL AND entry_no IS NOT NULL AND (entry_no = 1) = (previous_sha256 IS NULL)) NOT VALID;
    CREATE INDEX ledger_adjustments_evidence_idx ON {ADJUSTMENTS} (evidence_sha256);
    CREATE INDEX payment_webhook_events_completed_idx ON public.payment_webhook_events (donation_id)
        WHERE outcome = 'completed';
    CREATE INDEX payment_recovery_events_recovered_idx ON public.payment_recovery_events (donation_id)
        WHERE result = 'recovered'
"""


def _sha(*values: str) -> str:
    """SHA-256 over the values as text, NULL kept apart from an empty text, whatever the session's settings."""
    return f"encode(sha256(convert_to(jsonb_build_array({', '.join(values)})::text, 'UTF8')), 'hex')"


def _utc(column: str) -> str:
    return f"to_char({column} AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US')"


RESERVE_SHA = _sha("'reserve-1'", "e.id::text", "e.entry_no::text", "e.previous_sha256", "e.streamer_id::text", "e.kind",
                   "e.step", "e.previous_id::text", "e.amount_inr_paise::text", "e.rate_bp::text", "e.reason", "e.creator_text",
                   "e.release_condition", "to_char(e.review_on, 'YYYY-MM-DD')", "e.evidence_ref", "e.evidence_sha256",
                   "e.actor_user_id::text", "e.grant_id::text", _utc("e.recorded_at"))
ADJUST_SHA = _sha("'adjustment-1'", "e.id::text", "e.entry_no::text", "e.previous_sha256", "e.streamer_id::text", "e.kind",
                  "e.amount_inr_paise::text", "e.currency::text", "e.reason", "e.evidence_ref", "e.evidence_sha256",
                  "e.actor_user_id::text", "e.actor_email", "e.approval_ref", "e.follows_id::text", "e.grant_id::text",
                  _utc("e.recorded_at"))
EXPORT_SHA = _sha("'export-1'", "e.batch_id::text", "e.sha256", "e.manifest_sha256", "e.row_count::text",
                  "e.total_inr_paise::text", "e.actor_user_id::text", "e.grant_id::text", _utc("e.recorded_at"))
VOID_SHA = _sha("'exported-void-1'", "v.instruction_id::text", "v.reason", _utc("v.recorded_at"))

# intact: every number from 1 on is there, and every row names the SHA-256 of the row before it. Exports and voids have no
# such chain: only count and fingerprint show a missing one, against the copy kept elsewhere
STATE_SQL = f"""
    CREATE FUNCTION public.ledger_owner_records_state(OUT o_intact boolean, OUT o_reserve_steps bigint,
                                                      OUT o_adjustments bigint, OUT o_exports bigint,
                                                      OUT o_exported_voids bigint, OUT o_fingerprint text)
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        WITH r AS (SELECT e.entry_no, e.previous_sha256, {RESERVE_SHA} AS sha FROM {RESERVES} e),
        a AS (SELECT e.id, e.entry_no, e.previous_sha256, {ADJUST_SHA} AS sha FROM {ADJUSTMENTS} e),
        rc AS (SELECT r.entry_no = row_number() OVER w AND r.previous_sha256 IS NOT DISTINCT FROM lag(r.sha) OVER w AS ok
               FROM r WINDOW w AS (ORDER BY r.entry_no)),
        ac AS (SELECT a.entry_no = row_number() OVER w AND a.previous_sha256 IS NOT DISTINCT FROM lag(a.sha) OVER w AS ok
               FROM a WHERE a.entry_no IS NOT NULL WINDOW w AS (ORDER BY a.entry_no)),
        x AS (SELECT e.batch_id, {EXPORT_SHA} AS sha FROM public.ledger_payout_exports e),
        v AS (SELECT v.instruction_id, {VOID_SHA} AS sha FROM public.ledger_payout_instruction_voids v
              JOIN public.ledger_payout_batch_lines l ON l.instruction_id = v.instruction_id AND l.excluded_reason IS NULL
              JOIN public.ledger_payout_exports e ON e.batch_id = l.batch_id)
        SELECT COALESCE((SELECT bool_and(rc.ok) FROM rc), true) AND COALESCE((SELECT bool_and(ac.ok) FROM ac), true),
               (SELECT count(*) FROM r), (SELECT count(*) FROM a), (SELECT count(*) FROM x), (SELECT count(*) FROM v),
               {_sha("'owner-records-1'", "(SELECT count(*)::text FROM r)", "(SELECT r.sha FROM r ORDER BY r.entry_no DESC LIMIT 1)",
                     "(SELECT count(*)::text FROM a)",
                     "(SELECT a.sha FROM a WHERE a.entry_no IS NOT NULL ORDER BY a.entry_no DESC LIMIT 1)",
                     "(SELECT string_agg(a.sha, ',' ORDER BY a.id) FROM a WHERE a.entry_no IS NULL)",
                     "(SELECT string_agg(x.sha, ',' ORDER BY x.batch_id) FROM x)",
                     "(SELECT string_agg(v.sha, ',' ORDER BY v.instruction_id) FROM v)")}
    $$
"""

# Every way to paid writes one of the two in the donation's own transaction (0053, 0056, 0058, 0088). Without either (none
# is known) the time of the order decides.
ARRIVED_SQL = """
    CREATE FUNCTION public.ledger_donation_arrived(p_donation uuid) RETURNS timestamptz
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        SELECT COALESCE(LEAST(
                   (SELECT min(w.processed_at) FROM public.payment_webhook_events w
                    WHERE w.donation_id = x.id AND w.outcome = 'completed'),
                   (SELECT min(r.created_at) FROM public.payment_recovery_events r
                    WHERE r.donation_id = x.id AND r.result = 'recovered')), x.created_at)
        FROM public.donations x WHERE x.id = p_donation
    $$
"""

# the newest step per kind, a release included; NULL for a creator who never had one
STEPS_SQL = f"""
    CREATE FUNCTION public.ledger_creator_reserve_steps(p_streamer uuid) RETURNS jsonb
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        SELECT jsonb_object_agg(n.kind, n.id)
        FROM (SELECT DISTINCT ON (s.kind) s.kind, s.id FROM {RESERVES} s WHERE s.streamer_id = p_streamer
              ORDER BY s.kind, s.entry_no DESC) n
    $$
"""

FIGURES_SQL = _once(_HELD.FIGURES_SQL, "        e AS (SELECT b.o_creator AS creator,", f"""\
        s AS (SELECT r.entry_no, r.recorded_at, COALESCE(r.rate_bp, 0) AS rate_bp  -- released: 0
              FROM {RESERVES} r WHERE r.streamer_id = p_streamer AND r.kind = 'rate'),
        e AS (SELECT b.o_creator AS creator,""")
FIGURES_SQL = _once(FIGURES_SQL, "b.o_due AND NOT b.o_held AS eligible\n", """\
b.o_due AND NOT b.o_held AS eligible,
                     -- the lowest rate since the donation arrived; it arrived before the first step: none
                     COALESCE((SELECT min(s.rate_bp) FROM s WHERE s.entry_no >= (
                         SELECT max(q.entry_no) FROM s q
                         WHERE q.recorded_at < (SELECT public.ledger_donation_arrived(b.o_donation_id)))), 0) AS creator_bp
""")
_PROVIDER_PART = """CASE WHEN e.eligible AND e.reserving THEN public.ledger_rule_tds(e.creator, e.reserve_bp)
                                     ELSE 0 END"""
FIGURES_SQL = _once(FIGURES_SQL, _PROVIDER_PART, _PROVIDER_PART + f"""
                                -- both together never more than the donation
                                + CASE WHEN e.eligible AND e.creator_bp > 0 THEN LEAST(
                                      public.ledger_rule_tds(e.creator, e.creator_bp), e.creator - {_PROVIDER_PART})
                                       ELSE 0 END""")
FIGURES_SQL = _once(FIGURES_SQL, "'{}'::jsonb) FROM rules r), f.held", """'{}'::jsonb) FROM rules r)
                   || jsonb_strip_nulls(jsonb_build_object('creator_reserve', public.ledger_creator_reserve_steps(p_streamer))),
               f.held""")

_CHANGED = "p.rules -> 'creator_reserve' IS DISTINCT FROM public.ledger_creator_reserve_steps(p.streamer_id)"
PROBLEM_SQL = _once(_HELD.PROBLEM_SQL, "THEN 'balance_changed' END);\n    END $$", f"""\
THEN 'balance_changed' END,
            -- last, so every earlier answer stays what it was; the old value put back is another step too (Q-109)
            CASE WHEN EXISTS (SELECT 1 FROM public.ledger_payout_batch_lines l
                              JOIN public.ledger_payout_instructions p ON p.id = l.instruction_id
                              WHERE l.batch_id = p_batch AND l.excluded_reason IS NULL AND {_CHANGED})
                 THEN 'reserve_changed' END);
    END $$""")
CLOSE_SQL = _once(_replace_fn(_SHARES.CLOSE_SQL), "WHEN k.n > 0 THEN 'payout_block' END AS excluded_reason", f"""\
WHEN k.n > 0 THEN 'payout_block'
                        WHEN {_CHANGED} THEN 'reserve_changed'
                        END AS excluded_reason""")

_GRANT = """        SELECT a.o_result, a.o_grant, a.o_actor INTO v_result, v_grant, v_actor
        FROM public.ledger_settlement_owner_grant({}) a;
        IF v_result <> 'ok' THEN
            RETURN jsonb_build_object('result', v_result);  -- the caller rolls back: the grant stays unspent
        END IF;
"""

# until this database is confirmed nothing is expired, voided or closed into a batch; the calculation in between goes on
_LOCKED = "PERFORM public.ledger_payout_lock();"
PREPARE_SQL = _once(_replace_fn(_EXPORT.PREPARE_SQL), _LOCKED, f"""{_LOCKED}
        IF NOT {CONFIRMED} THEN
            RETURN QUERY SELECT 0, 0; RETURN;
        END IF;""")
CLOSE_SQL = _once(CLOSE_SQL, _LOCKED, f"""{_LOCKED}
        IF NOT {CONFIRMED} THEN
            RETURN QUERY SELECT 'restore_unconfirmed'::text, NULL::bigint; RETURN;
        END IF;""")

# batches that include this creator and were exported up to p_until: a reserve set later does not change them
EXPORTED_WITH_SQL = """
    CREATE FUNCTION public.ledger_creator_exported_batches(p_streamer uuid, p_until timestamptz) RETURNS jsonb
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        SELECT COALESCE(jsonb_agg(jsonb_build_object('batch_id', l.batch_id, 'amount_inr_paise', l.amount_inr_paise,
                                                     'exported_at', e.recorded_at) ORDER BY e.recorded_at DESC, l.batch_id DESC),
                        '[]'::jsonb)
        FROM public.ledger_payout_batch_lines l
        JOIN public.ledger_payout_batch_events e ON e.batch_id = l.batch_id AND e.event = 'exported'
        WHERE l.streamer_id = p_streamer AND l.excluded_reason IS NULL AND e.recorded_at <= p_until
    $$
"""

RESERVE_SQL = f"""
    CREATE FUNCTION public.ledger_creator_reserve_record(p_streamer uuid, p_kind text, p_step text, p_previous bigint,
        p_amount_inr_paise bigint, p_rate_bp integer, p_reason text, p_creator_text text, p_release_condition text,
        p_review_on date, p_evidence_ref text, p_evidence_sha256 text)
    RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_last {RESERVES}; v_result text; v_grant uuid; v_actor uuid; v_no bigint; v_sha text; v_id bigint;
    BEGIN
        IF (p_streamer IS NOT NULL AND p_kind IN ('amount', 'rate') AND p_step IN ('imposed', 'changed', 'released')
            AND {_text("p_reason", 10, 500)} AND {_text("p_evidence_ref", 1, 500)}
            AND p_evidence_sha256 ~ '^[0-9a-f]{{64}}$'
            AND CASE WHEN p_step = 'released'
                     THEN num_nonnulls(p_amount_inr_paise, p_rate_bp, p_creator_text, p_release_condition, p_review_on) = 0
                     ELSE {_text("p_creator_text", 10, 500)} AND {_text("p_release_condition", 10, 500)}
                          AND p_review_on >= {TODAY}
                          AND CASE p_kind WHEN 'amount' THEN p_rate_bp IS NULL AND p_amount_inr_paise BETWEEN 1 AND {MAX_PAISE}
                                          ELSE p_amount_inr_paise IS NULL AND p_rate_bp BETWEEN 1 AND 10000 END
                END) IS NOT TRUE THEN
            RETURN jsonb_build_object('result', 'bad_request');
        ELSIF p_kind = 'amount' THEN
            RETURN jsonb_build_object('result', 'amount_not_available');
        END IF;
        PERFORM public.ledger_payout_lock();  -- READ COMMITTED only; every payout action and every other step waits
        IF NOT EXISTS (SELECT 1 FROM public.streamers t WHERE t.id = p_streamer) THEN
            RETURN jsonb_build_object('result', 'not_found');
        END IF;
        SELECT * INTO v_last FROM {RESERVES} t WHERE t.streamer_id = p_streamer AND t.kind = p_kind
        ORDER BY t.entry_no DESC LIMIT 1;
        IF v_last.id IS DISTINCT FROM p_previous THEN
            RETURN jsonb_build_object('result', 'previous_mismatch', 'newest_id', v_last.id);
        ELSIF (COALESCE(v_last.step, 'released') = 'released') <> (p_step = 'imposed') THEN
            RETURN jsonb_build_object('result', 'wrong_step');  -- only one in force can be changed or released
        ELSIF p_step = 'changed' AND (v_last.amount_inr_paise, v_last.rate_bp, v_last.reason, v_last.creator_text,
                                      v_last.release_condition, v_last.review_on, v_last.evidence_ref, v_last.evidence_sha256)
              IS NOT DISTINCT FROM (p_amount_inr_paise, p_rate_bp, p_reason, p_creator_text, p_release_condition,
                                    p_review_on, p_evidence_ref, p_evidence_sha256) THEN
            RETURN jsonb_build_object('result', 'unchanged');
        END IF;
{_GRANT.format(f'''
            '{RESERVE_ACTION}', 'creator-reserve:' || p_streamer,
            jsonb_build_object('kind', p_kind, 'step', p_step, 'previous', p_previous, 'amount_inr_paise', p_amount_inr_paise,
                'rate_bp', p_rate_bp, 'reason', p_reason, 'creator_text', p_creator_text,
                'release_condition', p_release_condition, 'review_on', to_char(p_review_on, 'YYYY-MM-DD'),
                'evidence_ref', p_evidence_ref, 'evidence_sha256', p_evidence_sha256),
            'ledger_creator_reserve_events.record\'''')}\
        SELECT e.entry_no, {RESERVE_SHA} INTO v_no, v_sha FROM {RESERVES} e ORDER BY e.entry_no DESC LIMIT 1;
        INSERT INTO {RESERVES} (entry_no, previous_sha256, streamer_id, kind, step, previous_id, amount_inr_paise, rate_bp,
                                reason, creator_text, release_condition, review_on, evidence_ref, evidence_sha256,
                                actor_user_id, grant_id)
            VALUES (COALESCE(v_no, 0) + 1, v_sha, p_streamer, p_kind, p_step, p_previous, p_amount_inr_paise, p_rate_bp,
                    p_reason, p_creator_text, p_release_condition, p_review_on, p_evidence_ref, p_evidence_sha256,
                    v_actor, v_grant)
            RETURNING id INTO v_id;
        RETURN jsonb_build_object('result', 'recorded', 'id', v_id,
                                  'exported_batches', public.ledger_creator_exported_batches(p_streamer, now()));
    END $$
"""

ADJUST_SQL = f"""
    CREATE FUNCTION public.ledger_shadow_adjustment_record(p_streamer uuid, p_kind text, p_amount_inr_paise bigint,
        p_reason text, p_evidence_ref text, p_evidence_sha256 text, p_follows bigint)
    RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_result text; v_grant uuid; v_actor uuid; v_no bigint; v_sha text; v_id bigint; v_same bigint[]; f record;
    BEGIN
{_OWNER._isolation_guard("ledger_shadow_adjustment_record")}\
        IF (p_streamer IS NOT NULL AND p_kind IN ('adjustment', 'fee_waiver', 'write_off')
            AND p_amount_inr_paise BETWEEN -{MAX_PAISE} AND {MAX_PAISE} AND p_amount_inr_paise <> 0
            AND (p_kind = 'adjustment' OR p_amount_inr_paise > 0)
            AND {_text("p_reason", 10, 500)} AND {_text("p_evidence_ref", 1, 500)}
            AND p_evidence_sha256 ~ '^[0-9a-f]{{64}}$') IS NOT TRUE THEN
            RETURN jsonb_build_object('result', 'bad_request');
        END IF;
        PERFORM {ADJUST_LOCK};  -- numbers and evidence are judged over all creators
        PERFORM pg_advisory_xact_lock({_PAYOUT.LOCK_SPACE}, hashtext(p_streamer::text));  -- as the payout calculation
        IF NOT EXISTS (SELECT 1 FROM public.streamers t WHERE t.id = p_streamer) THEN
            RETURN jsonb_build_object('result', 'not_found');
        END IF;
        SELECT max(j.id) INTO v_id FROM {ADJUSTMENTS} j
        WHERE j.streamer_id = p_streamer AND j.kind = p_kind AND j.amount_inr_paise = p_amount_inr_paise
          AND j.reason = p_reason AND j.evidence_ref = p_evidence_ref AND j.evidence_sha256 = p_evidence_sha256
          AND j.follows_id IS NOT DISTINCT FROM p_follows;
        IF v_id IS NOT NULL THEN
            RETURN jsonb_build_object('result', 'already_recorded', 'id', v_id);  -- the same request again
        ELSIF EXISTS (SELECT 1 FROM {ADJUSTMENTS} j WHERE (lower(btrim(j.evidence_ref)) = lower(p_evidence_ref))
                                                          <> (j.evidence_sha256 = p_evidence_sha256)) THEN
            RETURN jsonb_build_object('result', 'evidence_conflict');  -- one name, one file
        END IF;
        SELECT array_agg(j.id ORDER BY j.id DESC) INTO v_same FROM {ADJUSTMENTS} j
        WHERE j.evidence_sha256 = p_evidence_sha256;
        IF p_follows IS NULL AND v_same IS NOT NULL THEN
            RETURN jsonb_build_object('result', 'evidence_already_used', 'ids', to_jsonb(v_same));
        ELSIF p_follows IS DISTINCT FROM v_same[1] THEN
            RETURN jsonb_build_object('result', 'earlier_mismatch');
        END IF;
        SELECT * INTO f FROM public.ledger_payout_figures(p_streamer, now());
        IF p_kind = 'write_off' AND p_amount_inr_paise > GREATEST(-(f.o_balance + f.o_reserved), 0) THEN
            RETURN jsonb_build_object('result', 'above_outstanding');  -- OD-L3: a real debt only, a reserve makes none
        ELSIF p_kind = 'fee_waiver' AND f.o_waived + p_amount_inr_paise > f.o_retained_platform THEN
            RETURN jsonb_build_object('result', 'above_platform_share');  -- never below the commission
        END IF;
{_GRANT.format(f'''
            '{ADJUST_ACTION}', 'creator-adjustment:' || p_streamer,
            jsonb_build_object('kind', p_kind, 'amount_inr_paise', p_amount_inr_paise, 'currency', 'INR', 'reason', p_reason,
                'evidence_ref', p_evidence_ref, 'evidence_sha256', p_evidence_sha256, 'follows', p_follows),
            'ledger_adjustments.record\'''')}\
        SELECT e.entry_no, {ADJUST_SHA} INTO v_no, v_sha FROM {ADJUSTMENTS} e WHERE e.entry_no IS NOT NULL
        ORDER BY e.entry_no DESC LIMIT 1;
        INSERT INTO {ADJUSTMENTS} (streamer_id, kind, amount_inr_paise, reason, evidence_ref, evidence_sha256, actor_user_id,
                                   actor_email, approval_ref, follows_id, grant_id, entry_no, previous_sha256)
            SELECT p_streamer, p_kind, p_amount_inr_paise, p_reason, p_evidence_ref, p_evidence_sha256, v_actor,
                   u.email::text, CASE WHEN p_kind = 'write_off' THEN 'passkey ' || v_grant END, p_follows, v_grant,
                   COALESCE(v_no, 0) + 1, v_sha
            FROM public.users u WHERE u.id = v_actor
            RETURNING id INTO v_id;
        RETURN jsonb_build_object('result', 'recorded', 'id', v_id);
    END $$
"""

# The name stays (0075): one body for the three tables. Id and time of the transaction both, as 0124: a restored
# database reuses transaction ids.
GUARD_SQL = f"""
    CREATE OR REPLACE FUNCTION public.ledger_adjustments_guard() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.stepup_grants g
                       WHERE g.id = NEW.grant_id AND g.user_id = NEW.actor_user_id
                         AND g.action = CASE TG_TABLE_NAME WHEN 'ledger_adjustments' THEN '{ADJUST_ACTION}'
                                                           WHEN 'ledger_creator_reserve_events' THEN '{RESERVE_ACTION}'
                                                           WHEN 'ledger_payout_restore_confirmations' THEN '{CONFIRM_ACTION}' END
                         AND g.user_id = ({_BATCHES.POLICY_NOW}) AND g.claimed_at IS NOT NULL
                         AND g.consumed_txid = pg_current_xact_id_if_assigned() AND g.consumed_at = now()) THEN
            RAISE EXCEPTION '% needs the passkey of the recorded owner', TG_TABLE_NAME
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END $$
"""

CONFIRMED_SQL = f"""
    CREATE FUNCTION {CONFIRMED} RETURNS boolean LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        SELECT COALESCE((SELECT c.database_identity FROM {CONFIRMATIONS} c ORDER BY c.id DESC LIMIT 1)
                        = public.transcription_database(), false)  -- an identity that cannot be read confirms nothing
    $$
"""

RESTORE_GUARD_SQL = f"""
    CREATE FUNCTION {RESTORE_GUARD} RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF {CONFIRMED} THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'payouts wait for the recorded owner: the payout records of this database are not confirmed (%)',
            TG_TABLE_NAME USING ERRCODE = '{UNCONFIRMED}';
    END $$
"""

IDENTITY_SHA = "encode(sha256(convert_to(public.transcription_database(), 'UTF8')), 'hex')"
CONFIRM_SQL = f"""
    CREATE FUNCTION public.ledger_payout_restore_confirm(p_database text, p_fingerprint text, p_reserve_steps bigint,
        p_adjustments bigint, p_exports bigint, p_exported_voids bigint, p_reason text, p_evidence_ref text,
        p_evidence_sha256 text)
    RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_database text; v_now record; v_result text; v_grant uuid; v_actor uuid; v_id bigint;
    BEGIN
        IF (p_database ~ '^[0-9a-f]{{64}}$' AND p_fingerprint ~ '^[0-9a-f]{{64}}$' AND p_reserve_steps >= 0
            AND p_adjustments >= 0 AND p_exports >= 0 AND p_exported_voids >= 0
            AND {_text("p_reason", 10, 500)} AND {_text("p_evidence_ref", 1, 500)}
            AND p_evidence_sha256 ~ '^[0-9a-f]{{64}}$') IS NOT TRUE THEN
            RETURN jsonb_build_object('result', 'bad_request');
        END IF;
        PERFORM {ADJUST_LOCK};  -- no adjustment meanwhile; first, as an adjustment takes the payout lock after it
        PERFORM public.ledger_payout_lock();  -- and no reserve step and no payout action
        v_database := {IDENTITY_SHA};
        IF v_database IS NULL THEN
            RETURN jsonb_build_object('result', 'database_unknown');
        ELSIF v_database <> p_database THEN
            RETURN jsonb_build_object('result', 'database_changed');
        END IF;
        SELECT * INTO v_now FROM {STATE};
        IF v_now.o_intact IS NOT TRUE THEN
            RETURN jsonb_build_object('result', 'records_incomplete');
        ELSIF (v_now.o_fingerprint, v_now.o_reserve_steps, v_now.o_adjustments, v_now.o_exports, v_now.o_exported_voids)
              IS DISTINCT FROM (p_fingerprint, p_reserve_steps, p_adjustments, p_exports, p_exported_voids) THEN
            RETURN jsonb_build_object('result', 'records_changed');  -- something was recorded since the owner looked
        END IF;
{_GRANT.format(f'''
            '{CONFIRM_ACTION}', 'payout-restore:' || p_database,
            jsonb_build_object('fingerprint_sha256', p_fingerprint, 'reserve_steps', p_reserve_steps,
                'adjustments', p_adjustments, 'exports', p_exports, 'exported_voids', p_exported_voids,
                'reason', p_reason, 'evidence_ref', p_evidence_ref,
                'evidence_sha256', p_evidence_sha256),
            'ledger_payout_restore_confirmations.record\'''')}\
        INSERT INTO {CONFIRMATIONS} (database_identity, fingerprint_sha256, reserve_steps, adjustments, exports, exported_voids,
                                     reason, evidence_ref, evidence_sha256, actor_user_id, grant_id)
            VALUES (public.transcription_database(), p_fingerprint, p_reserve_steps, p_adjustments, p_exports,
                    p_exported_voids, p_reason, p_evidence_ref, p_evidence_sha256, v_actor, v_grant)
            RETURNING id INTO v_id;
        RETURN jsonb_build_object('result', 'recorded', 'id', v_id);
    END $$
"""


def _admin_read(name: str, args: str, checks: str, data: str, default: str = "") -> str:
    """A STABLE read for the signed-in administrator, as 0122's: (o_result, o_data)."""
    return f"""
    CREATE FUNCTION public.{name}(p_actor uuid{args})
    RETURNS TABLE (o_result text, o_data jsonb) LANGUAGE plpgsql STABLE {SEC} AS $${_SHARES._READ_COMMITTED}
        IF NOT public.admin_session_present(p_actor) THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::jsonb; RETURN;
        END IF;
{checks}        RETURN QUERY SELECT 'ok'::text, {data};
    END $$
"""


_PAGE = ", p_streamer uuid, p_limit integer, p_offset integer"
_PAGE_CHECKS = """\
        IF (p_limit BETWEEN 1 AND 200 AND p_offset BETWEEN 0 AND 100000) IS NOT TRUE THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::jsonb; RETURN;
        ELSIF p_streamer IS NOT NULL AND NOT EXISTS (SELECT 1 FROM public.streamers s WHERE s.id = p_streamer) THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::jsonb; RETURN;
        END IF;
"""
_NEWEST = f"""(SELECT DISTINCT ON (s.streamer_id, s.kind) s.* FROM {RESERVES} s
                      WHERE p_streamer IS NULL OR s.streamer_id = p_streamer
                      ORDER BY s.streamer_id, s.kind, s.entry_no DESC)"""
_STEP = """'id', {0}.id, 'streamer_id', {0}.streamer_id, 'kind', {0}.kind, 'step', {0}.step, 'previous_id', {0}.previous_id,
                           'amount_inr_paise', {0}.amount_inr_paise, 'rate_bp', {0}.rate_bp, 'reason', {0}.reason,
                           'creator_text', {0}.creator_text, 'release_condition', {0}.release_condition,
                           'review_on', {0}.review_on, 'evidence_ref', {0}.evidence_ref, 'evidence_sha256', {0}.evidence_sha256,
                           'actor_user_id', {0}.actor_user_id, 'recorded_at', {0}.recorded_at"""
RESERVES_LIST_SQL = _admin_read("ledger_creator_reserves_list", _PAGE, _PAGE_CHECKS, f"""jsonb_build_object(
            'total', (SELECT count(*) FROM {_NEWEST} n WHERE n.step <> 'released'),
            'overdue', (SELECT count(*) FROM {_NEWEST} n WHERE n.review_on < {TODAY}),
            -- in force, overdue first; exported_batches: already exported when the step was recorded, unchanged by it
            'reserves', COALESCE((SELECT jsonb_agg(p.item ORDER BY p.review_on, p.id) FROM (
                SELECT n.review_on, n.id, jsonb_build_object({_STEP.format("n")},
                           'review_overdue', n.review_on < {TODAY},
                           'exported_batches', public.ledger_creator_exported_batches(n.streamer_id, n.recorded_at)) AS item
                FROM {_NEWEST} n WHERE n.step <> 'released' ORDER BY n.review_on, n.id LIMIT p_limit OFFSET p_offset) p),
                '[]'::jsonb),
            -- every step of the one creator asked for, newest first
            'steps', (SELECT COALESCE(jsonb_agg(p.item ORDER BY p.entry_no DESC), '[]'::jsonb) FROM (
                SELECT h.entry_no, jsonb_build_object({_STEP.format("h")}) AS item
                FROM {RESERVES} h WHERE h.streamer_id = p_streamer
                ORDER BY h.entry_no DESC LIMIT p_limit OFFSET p_offset) p))""")
ADJUSTMENTS_LIST_SQL = _admin_read("ledger_creator_adjustments_list", _PAGE, _PAGE_CHECKS, f"""jsonb_build_object(
            'total', (SELECT count(*) FROM {ADJUSTMENTS} j WHERE p_streamer IS NULL OR j.streamer_id = p_streamer),
            'adjustments', COALESCE((SELECT jsonb_agg(p.item ORDER BY p.id DESC) FROM (
                SELECT j.id, jsonb_build_object('id', j.id, 'streamer_id', j.streamer_id, 'kind', j.kind,
                           'amount_inr_paise', j.amount_inr_paise, 'currency', j.currency, 'reason', j.reason,
                           'evidence_ref', j.evidence_ref, 'evidence_sha256', j.evidence_sha256, 'follows_id', j.follows_id,
                           'actor_user_id', j.actor_user_id, 'with_passkey', j.grant_id IS NOT NULL,
                           'recorded_at', j.recorded_at) AS item
                FROM {ADJUSTMENTS} j WHERE p_streamer IS NULL OR j.streamer_id = p_streamer
                ORDER BY j.id DESC LIMIT p_limit OFFSET p_offset) p), '[]'::jsonb))""")
RESTORE_STATE_SQL = _admin_read("ledger_payout_restore_state", "", "", f"""(SELECT jsonb_build_object(
            'confirmed', {CONFIRMED}, 'database', {IDENTITY_SHA}, 'intact', t.o_intact, 'fingerprint_sha256', t.o_fingerprint,
            'reserve_steps', t.o_reserve_steps, 'adjustments', t.o_adjustments, 'exports', t.o_exports,
            'exported_voids', t.o_exported_voids,
            'last_confirmed_at', (SELECT c.confirmed_at FROM {CONFIRMATIONS} c ORDER BY c.id DESC LIMIT 1))
            FROM {STATE} t)""")

# the route has checked the access; never the internal reason, the evidence or who recorded it
OWN_SQL = f"""
    CREATE FUNCTION {OWN.replace("(uuid)", "(p_streamer uuid)")} RETURNS jsonb LANGUAGE sql STABLE {SEC} AS $$
        SELECT COALESCE(jsonb_agg(jsonb_build_object(
                   'kind', n.kind, 'amount_inr_paise', n.amount_inr_paise, 'rate_bp', n.rate_bp,
                   'applies_to', CASE n.kind WHEN 'amount' THEN 'earnings_before' ELSE 'donations_after' END,
                   'since', (SELECT max(i.recorded_at) FROM {RESERVES} i
                             WHERE i.streamer_id = n.streamer_id AND i.kind = n.kind AND i.step = 'imposed'),
                   'changed_at', n.recorded_at, 'reason', n.creator_text, 'release_condition', n.release_condition,
                   'review_on', n.review_on, 'review_overdue', n.review_on < {TODAY}) ORDER BY n.kind), '[]'::jsonb)
        FROM {_NEWEST} n WHERE n.step <> 'released' AND p_streamer IS NOT NULL
    $$
"""

HISTORY_SOURCES = (
    (RESERVES.removeprefix("public."), "recorded_at", "'creator_reserve_recorded'", "actor_user_id", "operator",
     "streamer_id", "true"),
    (ADJUSTMENTS.removeprefix("public."), "recorded_at", "'creator_adjustment_recorded'", "actor_user_id", "operator",
     "streamer_id", "true"),
    (CONFIRMATIONS.removeprefix("public."), "confirmed_at", "'payout_restore_confirmed'", "actor_user_id", "operator", None,
     "true"),
)
HISTORY_COLUMNS = {s[0]: sorted(set(re.findall(r"\bt\.(\w+)", _HISTORY._closed(*s)))) for s in HISTORY_SOURCES}
HISTORY_SQL = _once(_replace_fn(_HISTORY.CLOSED_SQL), "\n    $$\n",
                    "".join(f" UNION ALL {_HISTORY._closed(*s)}" for s in HISTORY_SOURCES) + "\n    $$\n")

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; p text; f text; t text; bad text[] := ARRAY[]::text[];
    BEGIN
        FOREACH g IN ARRAY ARRAY[{_q((*_ROLES.ALL_RUNTIME, "public"))}] LOOP
            FOREACH t IN ARRAY ARRAY[{_q((*NEW_TABLES, ADJUSTMENTS))}] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                    IF has_table_privilege(g, t, p) <> (g = '{READER}' AND p = 'SELECT') THEN
                        bad := bad || format('%s %s on %s', g, p, t);
                    END IF;
                END LOOP;
            END LOOP;
            FOREACH f IN ARRAY ARRAY[{_q((*OPEN, *READ_FNS, *CLOSED))}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> ((g = '{APP}' AND f IN ({_q(OPEN)}))
                                                              OR (g = '{READER}' AND f IN ({_q(READ_FNS)}))) THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '{revision} stopped: unexpected privileges: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def _excluded_check(reasons) -> None:
    name = "ledger_payout_batch_lines_excluded_reason_check"
    op.execute(f"ALTER TABLE public.ledger_payout_batch_lines DROP CONSTRAINT {name}, "
               f"ADD CONSTRAINT {name} CHECK (excluded_reason IN ({_q(reasons)}))")


def _as_history_reader(sql: str) -> None:
    """admin_closed_history belongs to 0114's reader, so only it replaces the body; CREATE lasts for this statement."""
    op.execute(f"GRANT CREATE ON SCHEMA public TO {_HISTORY.READER}")
    op.execute(f"SET LOCAL ROLE {_HISTORY.READER}")
    op.execute(sql)
    op.execute("SET LOCAL ROLE hyperchat_owner")  # what env.py set; never RESET (that is the migrator)
    op.execute(f"REVOKE CREATE ON SCHEMA public FROM {_HISTORY.READER}")


def _action_check(actions, valid: bool = True) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    op.execute("ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check CHECK (action IN ("
               + _q(actions) + f")){'' if valid else ' NOT VALID'}")


def upgrade() -> None:
    _action_check(ACTIONS)
    op.execute(TABLES_SQL)
    for table in NEW_TABLES:
        name = table.removeprefix("public.")
        op.execute(f"CREATE TRIGGER {name}_append_only BEFORE UPDATE OR DELETE ON {table} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {name}_append_only_truncate BEFORE TRUNCATE ON {table} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"REVOKE ALL ON {table} FROM {EVERYONE}")  # 0007's default privileges
        op.execute(f"REVOKE ALL ON SEQUENCE {table}_id_seq FROM {EVERYONE}")
        op.execute(f"GRANT SELECT ON {table} TO {READER}")
    for table in FENCED:
        op.execute(f"CREATE TRIGGER {table.removeprefix('public.')}_payout_fence AFTER INSERT OR UPDATE OR DELETE "
                   f"OR TRUNCATE ON {table} FOR EACH STATEMENT EXECUTE FUNCTION public.payout_source_fence()")
    op.execute(f"DROP FUNCTION {_PAYOUT.ADJUST}")  # the form that took an administrator's id
    for sql in (STATE_SQL, ARRIVED_SQL, STEPS_SQL, FIGURES_SQL, PROBLEM_SQL, CONFIRMED_SQL, PREPARE_SQL, CLOSE_SQL,
                EXPORTED_WITH_SQL, RESERVE_SQL, ADJUST_SQL, GUARD_SQL, RESTORE_GUARD_SQL, CONFIRM_SQL, RESERVES_LIST_SQL,
                ADJUSTMENTS_LIST_SQL,
                RESTORE_STATE_SQL, OWN_SQL):  # a replaced function keeps its owner and grants
        op.execute(sql)
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join((*OPEN, *READ_FNS, *CLOSED))} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(OPEN)} TO {APP}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(READ_FNS)} TO {READER}")
    for table in NEW_TABLES:
        op.execute(f"CREATE TRIGGER {table.removeprefix('public.')}_owner_guard BEFORE INSERT ON {table} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_adjustments_guard()")
    for table in NEEDS_CONFIRMATION:  # sorts after 0123's _safeguard, whose answer comes first
        op.execute(f"CREATE TRIGGER {table.removeprefix('public.')}_unconfirmed BEFORE INSERT ON {table} "
                   f"FOR EACH ROW EXECUTE FUNCTION {RESTORE_GUARD}")
    _excluded_check(EXCLUDED)
    for table, columns in HISTORY_COLUMNS.items():
        op.execute(f"GRANT SELECT ({', '.join(columns)}) ON public.{table} TO {_HISTORY.READER}")
    _as_history_reader(HISTORY_SQL)
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {RESERVES}) OR EXISTS (SELECT 1 FROM {CONFIRMATIONS})
               OR EXISTS (SELECT 1 FROM {ADJUSTMENTS} WHERE grant_id IS NOT NULL)
               OR EXISTS (SELECT 1 FROM public.ledger_payout_batch_lines WHERE excluded_reason = 'reserve_changed') THEN
                RAISE EXCEPTION 'downgrade of {revision} refused: reserve steps, passkey adjustments, confirmations or lines '
                                'left out for them exist (rollback of a deployed ledger is a restore)';
            END IF;
        END $$
    """)
    _as_history_reader(_replace_fn(_HISTORY.CLOSED_SQL))
    for table, columns in HISTORY_COLUMNS.items():
        op.execute(f"REVOKE SELECT ({', '.join(columns)}) ON public.{table} FROM {_HISTORY.READER}")
    _excluded_check(_EXPORT.EXCLUDED)
    for table in NEEDS_CONFIRMATION:
        op.execute(f"DROP TRIGGER {table.removeprefix('public.')}_unconfirmed ON {table}")
    for sql in (_HELD.FIGURES_SQL, _HELD.PROBLEM_SQL, _replace_fn(_SHARES.CLOSE_SQL),
                _replace_fn(_EXPORT.PREPARE_SQL), _replace_fn(_PAYOUT.GUARD_SQL)):
        op.execute(sql)
    op.execute(f"DROP FUNCTION {', '.join((*OPEN, RESTORE_GUARD, CONFIRMED, STATE, EXPORTED_WITH, STEPS, ARRIVED))}")
    op.execute(f"DROP TABLE {', '.join(NEW_TABLES)}")
    op.execute("DROP TRIGGER payment_recovery_events_payout_fence ON public.payment_recovery_events")
    op.execute("DROP INDEX public.payment_webhook_events_completed_idx, public.payment_recovery_events_recovered_idx, "
               "public.ledger_adjustments_evidence_idx")
    op.execute(f"ALTER TABLE {ADJUSTMENTS} DROP CONSTRAINT ledger_adjustments_owner_check, DROP COLUMN previous_sha256, "
               "DROP COLUMN entry_no, DROP COLUMN grant_id, DROP COLUMN follows_id, DROP COLUMN currency")
    op.execute(_PAYOUT.ADJUST_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION {_PAYOUT.ADJUST} FROM {EVERYONE}")
    _action_check(OLD_ACTIONS, valid=False)  # challenges already issued stay as history (0113)
