"""Creator reserves and owner-approved adjustments, and one confirmation after a restore. Draft: deployment and any real
reserve need their own go.

Revision ID: 0150
Revises: 0140

Nothing here moves money. The installation writes no row and changes no payout figure. It is refused while a payout from
before it counts (not voided, or exported), because what that one settled per donation was not stored.

* ledger_creator_reserve_events: every step (imposed, changed, released) of a creator's reserve, one chain per creator and
  kind, append-only. Each step names the one before it, has a gapless number and the SHA-256 of the row before.
  ledger_creator_reserve_record writes it with the recorded owner's passkey on every stored value (0124's
  ledger_settlement_owner_grant). The review date is mandatory; nothing ends by itself.
* A rate (kind 'rate') counts for donations that ARRIVED after the step: the moment V2 recorded the payment as successful
  (ledger_donation_arrived), not the order and not the approval. A donation is held at the lowest rate in force from its
  arrival until now. Creator's and provider's rate together hold at most what is not settled of the donation yet, and all
  rates together at most what is free.
* An amount (kind 'amount') sits on what had arrived when it was set or raised, never on later earnings. A deduction or a
  loss uses that money up first, so the reserve can become smaller; ledger_creator_reserves_list says when and why. It
  returns with a loss that is undone and with a credit that names its deduction (ledger_adjustments.undoes_id).
* ledger_payout_instruction_shares: per payout, donation and adjustment what the payout settled and what each reserve held
  then (ledger_payout_shares, from which ledger_payout_figures adds up its totals).
* ledger_reinstatement_notes: "this rejection uncovered so much of this debt". A note moves no money, is never added up as
  a debt and changes no entry; the debt stays the one that was booked. A note is named after the event that made it: a
  change of a rejection, or a booking or adjustment that became visible late. ledger_reinstatement_marks keeps every such
  event once, so that calculating again writes nothing.
* The calculation stops a creator (blocked, with an alert) for records_differ, debt_not_explained, written_off_too_much and
  exported_payout_voided. It answers restore_unconfirmed or earlier_payout_open and writes nothing while it has to wait.
  A write-off is refused in all of these cases.
* written_off_too_much ends by a decision of the recorded owner on that write-off (ledger_adjustments.resolves_id): a
  deduction that names it, which is the usual way, or kind 'write_off_left', which leaves an exact amount with the creator.
  The second changes no balance: its amount_inr_paise is 0 by a CHECK, and left_inr_paise only says how much was left. Both
  may be combined, together at most what is still too much (ledger_write_offs_open), the older write-off first. A larger
  amount stops the creator again; the same amount does not. Neither one ends another stop.
* A payout that was exported counts for good, also after a void.
* An instruction notes the newest step it was calculated with (rules -> creator_reserve, absent without one). A batch
  whose creator has another newest step is refused (reserve_changed); an instruction like that is left out of a new
  batch, so its amount stays owed. A batch is also refused when paying it would make the amount held smaller
  (reserve_smaller), or when one of its lines was voided (instruction_voided). An exported batch stays as it is, and the reads list it.
* A payout step reads 0084's gate and payment blocks once for all its creators (payout_blocks_of), not once per creator; the
  answers are the same. payout_blocks_in_force is the same question for one creator. ledger_entries gets an index on the
  creator, which every figure of a creator uses.
* ledger_adjustments (0075): ledger_shadow_adjustment_record no longer takes an administrator's id. It is a hyperchat_app
  function that needs the recorded owner's passkey on every stored value. The same request again gives the first result
  and writes nothing; a further adjustment on the same evidence must name the newest one with it. 0075's limits stay.
* ledger_payout_restore_confirmations: a new batch, every event of a batch, a void, a manifest, an export, its delivery
  and a payout clearance need the recorded owner's confirmation of the reserves, adjustments, exports and voided exported
  lines for THIS database (transcription_database(), 0116: another one after a restore). Until then
  ledger_payout_walk_prepare expires and voids nothing, and ledger_payout_batch_close and the calculation answer
  restore_unconfirmed. Only until then can a step or an adjustment that the restore lost be entered with its original time,
  from the register and with the same passkey. An adjustment entered again gets a new number, and a later record names that
  one: a write-off whose debts name anything but an earlier deduction of the creator is refused. The installation writes no
  confirmation, so the first one is needed too. docs/backup-recovery.md
  has the confirmation as a step of its own.
* ledger_adjustments_guard: a row in any of the three tables needs the recorded owner's grant for its action, spent and
  claimed in the same transaction, whoever writes it.
* admin_closed_history (0114) shows when and by whom a reserve step, an adjustment or a confirmation was recorded; no
  amount and no reason.

Locks. Both directions first lock the tables they change, in one order and in the strongest mode they need, and only then
ask whether they may go on. A reserve step: the payout lock, then the owner's grant. An adjustment: one lock for all
adjustments, the creator's lock of 0075, then the grant; the fence's shared payout lock comes with the insert, as in the payout
calculation. A confirmation: the adjustments' lock, then the payout lock, then the grant. The fence is also on the three
tables the figures read from now on: the reserve steps, the shares per payout and payment_recovery_events.

Downgrade puts the earlier texts back and refuses while a reserve step, a passkey adjustment, a confirmation, a payout
calculated with this migration, a mark, a note or a line left out for reserve_changed exists.
"""

import importlib.util
import pathlib
import re

from alembic import op

revision = "0150"
down_revision = "0140"
branch_labels = None
depends_on = None

_HERE = pathlib.Path(__file__).parent


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem}_for_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _previous_actions() -> tuple:
    """The step-up action list of the newest earlier migration that defines one, whatever the chain (0099's rule)."""
    for path in sorted(_HERE.glob("[0-9]*_*.py"), reverse=True):
        if path.name[:4] < revision and re.search(r"^ACTIONS = ", path.read_text(encoding="utf-8"), re.M):
            return tuple((_OWNER if str(path) == _OWNER.__file__ else _load(path)).ACTIONS)  # loaded once: it is slow
    raise RuntimeError("no earlier step-up action list")


def _once(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, (text.count(old), old)
    return text.replace(old, new)


def _replace_fn(sql: str) -> str:
    return sql if "CREATE OR REPLACE FUNCTION " in sql else _once(sql, "CREATE FUNCTION ", "CREATE OR REPLACE FUNCTION ")


_ROLES = _load(_HERE.parent / "runtime_roles.py")
_PAYOUT = _load(_HERE / "0075_ledger_payout_shadow.py")
_BATCHES = _load(_HERE / "0090_ledger_payout_batches.py")
_RECONCILER = _load(_HERE / "0088_stripe_monitor_recovery_reconciler.py")
_EXPORT = _load(_HERE / "0097_ledger_payout_export.py")
_HISTORY = _load(_HERE / "0114_admin_account_history.py")
_SHARES = _load(_HERE / "0122_ledger_fx_final_shares.py")
_HELD = _load(_HERE / "0123_ledger_held_funds.py")
_OWNER = _load(_HERE / "0124_settlement_owner_records.py")
EVERYONE = _ROLES.everyone()
_q = _OWNER._RECORDS._Q
OLD_ACTIONS = _previous_actions()
RESERVE_ACTION, ADJUST_ACTION, CONFIRM_ACTION = ("ledger.creator.reserve", "ledger.creator.adjustment",
                                                 "ledger.payout.restore_confirm")
ACTIONS = OLD_ACTIONS + (RESERVE_ACTION, ADJUST_ACTION, CONFIRM_ACTION)  # app.stepup.canonical.ACTIONS

SEC = "SECURITY DEFINER SET search_path = pg_catalog, pg_temp"
READER, APP = "hyperchat_readonly", "hyperchat_app"
RESERVES, ADJUSTMENTS, CONFIRMATIONS = ("public.ledger_creator_reserve_events", "public.ledger_adjustments",
                                        "public.ledger_payout_restore_confirmations")
SHARES, MARKS, NOTES = ("public.ledger_payout_instruction_shares", "public.ledger_reinstatement_marks",
                        "public.ledger_reinstatement_notes")
NEW_TABLES = (RESERVES, CONFIRMATIONS, SHARES, MARKS, NOTES)
OWNER_TABLES = (RESERVES, CONFIRMATIONS)  # a row needs the recorded owner's passkey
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
SHARES_FN = "public.ledger_payout_shares(uuid, timestamptz, bigint, bigint)"
FACTS = "public.ledger_creator_facts(uuid)"
REJECTED = "public.ledger_standing_rejections(uuid)"
NOT_COUNTING = "public.ledger_not_counting(uuid, timestamptz)"
DEBTS = "public.ledger_creator_debts(uuid, timestamptz, uuid[], bigint, boolean, boolean)"
DUE = "public.ledger_reinstatements_due(uuid)"
MISSING = "public.ledger_reinstatements_missing(uuid)"
UNMARKED = "public.ledger_reinstatement_unmarked(uuid)"
RECORD = "public.ledger_reinstatement_record(uuid)"
WRITE_OFFS = "public.ledger_write_offs_open(uuid)"
DEBT_PROBLEM = "public.ledger_debt_problem(uuid)"
OPEN_PAYOUT = "public.ledger_payout_open(uuid)"
STOP = "public.ledger_payout_stop(uuid)"
SUMMARY = "public.ledger_creator_money(uuid, bigint)"
RESERVE = ("public.ledger_creator_reserve_record(uuid, text, text, bigint, bigint, integer, text, text, text, date, "
           "text, text, timestamptz)")
ADJUST = ("public.ledger_shadow_adjustment_record(uuid, text, bigint, text, text, text, bigint, bigint, timestamptz, "
          "text, bigint)")
CONFIRM = "public.ledger_payout_restore_confirm(text, text, bigint, bigint, bigint, bigint, text, text, text)"
RESERVES_LIST = "public.ledger_creator_reserves_list(uuid, uuid, integer, integer)"
ADJUSTMENTS_LIST = "public.ledger_creator_adjustments_list(uuid, uuid, integer, integer)"
REINSTATEMENTS_LIST = "public.ledger_creator_reinstatements_list(uuid, uuid, integer, integer)"
PREVIEW = "public.ledger_creator_reserve_preview(uuid, uuid, bigint)"
RESTORE_STATE = "public.ledger_payout_restore_state(uuid)"
OWN = "public.ledger_creator_reserve_own(uuid)"
STOPPED = "public.ledger_payout_batch_stopped(bigint)"
BLOCKS_OF = "public.payout_blocks_of(uuid[], timestamptz)"
OPEN = (RESERVE, ADJUST, CONFIRM, RESERVES_LIST, ADJUSTMENTS_LIST, REINSTATEMENTS_LIST, PREVIEW, RESTORE_STATE,
        OWN, STOPPED)  # hyperchat_app
READ_FNS = (ARRIVED, STEPS, SHARES_FN)  # the figures run with their caller's rights (0123)
CLOSED = (STATE, CONFIRMED, RESTORE_GUARD, EXPORTED_WITH, FACTS, REJECTED, NOT_COUNTING, DEBTS, DUE, MISSING, UNMARKED,
          RECORD, WRITE_OFFS, DEBT_PROBLEM, OPEN_PAYOUT, STOP, SUMMARY, BLOCKS_OF)
FENCED = (RESERVES, SHARES, "public.payment_recovery_events")  # what the figures read from now on (0097's fence)
NEEDS_CONFIRMATION = ("public.ledger_payout_batches", "public.ledger_payout_instruction_voids",
                      "public.ledger_payout_batch_events", "public.ledger_payout_manifests", "public.ledger_payout_exports",
                      "public.ledger_payout_export_deliveries", "public.payment_payout_clearances", SHARES, MARKS, NOTES)
# Lock order: passkeys, payouts, adjustments, payout steps, recovery events; the downgrade goes on with streamers, webhook
# events, the new tables and the ledger entries. The upgrade only references or indexes the first two and the last: that
# statement takes its full lock at once.
ALTERED = ("public.stepup_challenges", "public.ledger_payout_instructions", "public.ledger_payout_batch_lines", ADJUSTMENTS)
TRIGGERED = (*(t for t in NEEDS_CONFIRMATION if t not in NEW_TABLES), "public.payment_recovery_events")
EXCLUDED = (*_EXPORT.EXCLUDED, "reserve_changed")
BLOCKS = (*_PAYOUT.BLOCKS, "exported_payout_voided", "records_differ", "debt_not_explained", "written_off_too_much")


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
    -- per payout: what it settled of each donation and adjustment, and what each reserve held of it then. Only changes:
    -- the settled share of an item is the sum over the payouts that count
    CREATE TABLE {SHARES} (
        instruction_id bigint NOT NULL REFERENCES public.ledger_payout_instructions (id) ON DELETE RESTRICT,
        item_kind text NOT NULL CHECK (item_kind IN ('donation', 'adjustment')),
        item_id text NOT NULL,
        counted_inr_paise bigint NOT NULL,
        change_inr_paise bigint NOT NULL,  -- the change this payout made
        held_amount_inr_paise bigint NOT NULL CHECK (held_amount_inr_paise >= 0),
        held_creator_rate_inr_paise bigint NOT NULL CHECK (held_creator_rate_inr_paise >= 0),
        held_provider_rate_inr_paise bigint NOT NULL CHECK (held_provider_rate_inr_paise >= 0),
        not_back_inr_paise bigint NOT NULL CHECK (not_back_inr_paise >= 0),  -- lost after a payout and not back yet
        PRIMARY KEY (instruction_id, item_kind, item_id)
    );
    CREATE INDEX ledger_payout_instruction_shares_item_idx ON {SHARES} (item_kind, item_id);
    ALTER TABLE public.ledger_payout_instructions
        ADD COLUMN reserve_left_inr_paise bigint,  -- what the fixed amount could still sit on, also below 0
        ADD COLUMN calculated_at timestamptz;  -- after everything it read; as_of is the chosen period
    ALTER TABLE public.ledger_payout_instructions ADD CONSTRAINT ledger_payout_instructions_shares_check
        CHECK (outcome <> 'instructed' OR num_nonnulls(reserve_left_inr_paise, calculated_at) = 2) NOT VALID;
    -- every fact the notes were calculated from, once; also when it wrote no note
    CREATE TABLE {MARKS} (
        streamer_id uuid NOT NULL REFERENCES public.streamers (id) ON DELETE RESTRICT,
        mark_no bigint NOT NULL CHECK (mark_no > 0),  -- gapless per creator
        event_kind text NOT NULL CHECK (event_kind IN ('booking', 'adjustment', 'moderation')),
        event_id text NOT NULL,
        occurred_at timestamptz NOT NULL,  -- the event's own time
        held_back uuid[] NOT NULL,  -- donations that did not count for a payout then
        recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY (streamer_id, mark_no),
        UNIQUE (event_kind, event_id)
    );
    -- "this rejection uncovered so much of this debt". A note moves no money and is never added up as a debt: the debt is
    -- counted once, where it was booked. One line per event, rejection and debt, for good
    CREATE TABLE {NOTES} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        streamer_id uuid NOT NULL REFERENCES public.streamers (id) ON DELETE RESTRICT,
        event_kind text NOT NULL,
        event_id text NOT NULL,
        rejection_id uuid NOT NULL,  -- moderation_actions; no FK, as the ledger keeps its own history
        donation_id uuid NOT NULL,
        debt_kind text NOT NULL CHECK (debt_kind IN ('donation', 'adjustment')),
        debt_id text NOT NULL,
        amount_inr_paise bigint NOT NULL CHECK (amount_inr_paise <> 0),  -- below 0: taken back
        recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        UNIQUE (event_kind, event_id, rejection_id, debt_kind, debt_id),
        FOREIGN KEY (event_kind, event_id) REFERENCES {MARKS} (event_kind, event_id)
    );
    CREATE INDEX ledger_reinstatement_notes_creator_idx ON {NOTES} (streamer_id, id);
    ALTER TABLE {ADJUSTMENTS}
        ADD COLUMN currency character(3) NOT NULL DEFAULT 'INR' CHECK (currency = 'INR'),
        ADD COLUMN follows_id bigint UNIQUE REFERENCES {ADJUSTMENTS} (id),  -- the earlier one with the same evidence
        ADD COLUMN grant_id uuid UNIQUE,
        ADD COLUMN entry_no bigint UNIQUE CHECK (entry_no > 0),
        ADD COLUMN previous_sha256 text CHECK (previous_sha256 ~ '^[0-9a-f]{{64}}$'),
        ADD COLUMN undoes_id bigint REFERENCES {ADJUSTMENTS} (id),  -- the deduction this credit undoes
        ADD COLUMN covers jsonb,  -- a write-off: the debts it covers, [{{kind, id, amount}}]
        ADD COLUMN held_back uuid[],  -- a write-off: donations that did not count for a payout then
        ADD COLUMN seen_mark bigint,  -- a write-off: the creator's newest mark then
        ADD COLUMN resolves_id bigint REFERENCES {ADJUSTMENTS} (id),  -- the write-off that was too high
        ADD COLUMN left_inr_paise bigint CHECK (left_inr_paise BETWEEN 1 AND {MAX_PAISE}),  -- left with the creator: no money
        ADD COLUMN entered_at timestamptz;  -- later than recorded_at: entered again after a restore. NULL: before 0150
    ALTER TABLE {ADJUSTMENTS} ALTER COLUMN entered_at SET DEFAULT clock_timestamp();
    ALTER TABLE {ADJUSTMENTS} ADD CONSTRAINT ledger_adjustments_undoes_check
        CHECK (undoes_id IS NULL OR (kind = 'adjustment' AND amount_inr_paise > 0));
    CREATE INDEX ledger_adjustments_undoes_idx ON {ADJUSTMENTS} (undoes_id) WHERE undoes_id IS NOT NULL;
    ALTER TABLE {ADJUSTMENTS} ADD CONSTRAINT ledger_adjustments_resolves_check
        CHECK ((kind = 'write_off_left') = (left_inr_paise IS NOT NULL) AND CASE WHEN resolves_id IS NULL
            THEN kind <> 'write_off_left'
            ELSE undoes_id IS NULL AND (kind = 'write_off_left' OR (kind = 'adjustment' AND amount_inr_paise < 0)) END);
    CREATE INDEX ledger_adjustments_resolves_idx ON {ADJUSTMENTS} (resolves_id) WHERE resolves_id IS NOT NULL;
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
                  _utc("e.recorded_at"), "e.undoes_id::text", "e.covers::text", "to_jsonb(e.held_back)::text",
                  _utc("e.entered_at"), "e.resolves_id::text", "e.left_inr_paise::text")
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

# ── what a payout settled and held, per donation and adjustment ──────────────────
# A payout counts until it is voided, and for good once it was an included line of an exported batch.
_EXPORTED = """EXISTS (
                SELECT 1 FROM public.ledger_payout_batch_lines xl
                JOIN public.ledger_payout_batch_events xe ON xe.batch_id = xl.batch_id AND xe.event = 'exported'
                WHERE xl.instruction_id = {0}.id AND xl.excluded_reason IS NULL)"""
_VOIDED = "EXISTS (SELECT 1 FROM public.ledger_payout_instruction_voids xv WHERE xv.instruction_id = {0}.id)"
_COUNTS = f"({_EXPORTED} OR NOT {_VOIDED})"

# "Already paid out" (0123): also under a later payout that changed the donation's share, and also after a void.
PAID_SQL = f"""
    CREATE OR REPLACE FUNCTION public.ledger_payout_exported(p_donation uuid, p_as_of timestamptz)
    RETURNS boolean LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        SELECT EXISTS (
            SELECT 1 FROM public.donations x
            JOIN public.ledger_payout_instructions p ON p.streamer_id = x.streamer_id AND p.outcome = 'instructed'
                                                    AND p.as_of < p_as_of
            WHERE x.id = p_donation AND {_EXPORTED.format("p")}
              AND (EXISTS (SELECT 1 FROM {_HELD.INCLUDED} i WHERE i.donation_id = x.id AND i.instruction_id = p.id)
                   OR EXISTS (SELECT 1 FROM {SHARES} s WHERE s.instruction_id = p.id AND s.item_kind = 'donation'
                                                         AND s.item_id = x.id::text AND s.change_inr_paise <> 0)))
    $$
"""

# One row per donation and adjustment, the totals on every row.
#   counted    what it counts for now, before every reserve. Not approved but paid out: at most its lowest settled share
#              since the newest exported payout, so a rejection never raises what is payable
#   unsettled  counted minus what the payouts that count have settled; below 0 it is a debt
#   rates      hold at most what is unsettled of the donation; the provider's part first
#   place      where the fixed amount may sit: what had arrived when it was set, a credit for a deduction, and the part of a
#              later donation that was lost after a payout and came back. Later earnings are no place
#   left       the places minus every debt, plus write-offs, plus a shortfall that an earlier payout covered with later earnings
# p_without: leave this instruction out (a batch compared with and without itself). p_amount: another fixed amount (preview).
# o_by_amount_with: what the fixed amount holds when that instruction counts too. The donations are read once and the same
# steps are taken for both looks at them; without p_without or without a fixed amount there is one look, and this is NULL.
SHARES_SQL = f"""
    CREATE FUNCTION public.ledger_payout_shares(p_streamer uuid, p_as_of timestamptz, p_without bigint, p_amount bigint)
    RETURNS TABLE (o_item_kind text, o_item_id text, o_worth bigint, o_counted bigint, o_settled bigint, o_change bigint,
                   o_held bigint, o_creator_rate bigint, o_provider_rate bigint, o_not_back bigint, o_due boolean,
                   o_withheld boolean, o_retained bigint, o_fee_bp integer, o_free bigint, o_by_rates bigint,
                   o_by_amount bigint, o_left bigint, o_by_amount_with bigint)
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        WITH p AS (
            SELECT i.id, i.reserve_left_inr_paise, i.calculated_at, {_EXPORTED.format("i")} AS exported
            FROM public.ledger_payout_instructions i
            WHERE i.streamer_id = p_streamer AND i.outcome = 'instructed' AND i.as_of < p_as_of
              AND {_COUNTS.format("i")}),
        step AS (SELECT r.entry_no, r.recorded_at, COALESCE(r.amount_inr_paise, 0) AS amount,  -- released: 0
                        lag(COALESCE(r.amount_inr_paise, 0), 1, 0::bigint) OVER (ORDER BY r.entry_no) AS was
                 FROM {RESERVES} r WHERE r.streamer_id = p_streamer AND r.kind = 'amount'),
        chosen AS (SELECT COALESCE((SELECT step.amount FROM step ORDER BY step.entry_no DESC LIMIT 1), 0) AS amount,
                          (SELECT max(step.recorded_at) FROM step WHERE step.amount > step.was) AS cut),  -- raised last
        fixed AS (SELECT COALESCE(p_amount, chosen.amount) AS amount,
                         CASE WHEN p_amount > chosen.amount THEN 'infinity'::timestamptz ELSE chosen.cut END AS cut
                  FROM chosen),
        look AS (SELECT false AS complete UNION ALL SELECT true FROM fixed WHERE p_without IS NOT NULL AND fixed.amount > 0),
        prev AS (SELECT look.complete, q.* FROM look CROSS JOIN LATERAL (
                     SELECT p.* FROM p WHERE look.complete OR p.id IS DISTINCT FROM p_without ORDER BY p.id DESC LIMIT 1) q),
        m AS (SELECT s.item_kind, s.item_id, s.change_inr_paise AS settled, s.not_back_inr_paise AS not_back, p.id
              FROM {SHARES} s JOIN p ON p.id = s.instruction_id),
        s AS (SELECT look.complete, m.item_kind, m.item_id, sum(m.settled) AS settled
              FROM look JOIN m ON look.complete OR m.id IS DISTINCT FROM p_without
              GROUP BY look.complete, m.item_kind, m.item_id),
        lost AS (SELECT prev.complete, m.item_kind, m.item_id, m.not_back FROM m JOIN prev ON prev.id = m.id),
        lows AS (  -- the settled share after the newest exported payout and after every later one
            SELECT t.item_id, LEAST(min(t.total), CASE WHEN min(t.id) > min(e.id) THEN 0 END) AS lowest
            FROM (SELECT m.item_id, m.id, sum(m.settled) OVER w AS total, lead(m.id) OVER w AS next_id
                  FROM m WHERE m.item_kind = 'donation' WINDOW w AS (PARTITION BY m.item_id ORDER BY m.id)) t
            JOIN (SELECT max(p.id) AS id FROM p WHERE p.exported) e ON t.next_id IS NULL OR t.next_id > e.id
            WHERE e.id IS NOT NULL GROUP BY t.item_id),
        rate AS (SELECT r.entry_no, r.recorded_at, COALESCE(r.rate_bp, 0) AS rate_bp  -- released: 0
                 FROM {RESERVES} r WHERE r.streamer_id = p_streamer AND r.kind = 'rate'),
        d AS (SELECT b.*, x.moderation_status IN {_HELD.APPROVED} AS approved,
                     CASE WHEN p_amount IS NOT NULL OR EXISTS (SELECT 1 FROM {RESERVES} r WHERE r.streamer_id = p_streamer)
                          THEN public.ledger_donation_arrived(b.o_donation_id) END AS arrived
              FROM public.ledger_payout_donations(p_streamer, p_as_of) b
              -- each donation by its key; as a plain join the planner reads the donations of every creator (OFFSET 0 keeps it)
              CROSS JOIN LATERAL (SELECT z.moderation_status FROM public.donations z WHERE z.id = b.o_donation_id OFFSET 0) x),
        i AS MATERIALIZED (  -- read once, whatever plan joins it with the looks
            SELECT 'donation'::text AS item_kind, d.o_donation_id::text AS item_id, d.o_creator AS worth,
                   CASE WHEN NOT d.o_due OR d.o_held THEN 0 WHEN d.approved THEN d.o_creator
                        ELSE LEAST(d.o_creator, COALESCE(lows.lowest, 0)) END::bigint AS counted,
                   -- the ledger's own half-away-from-zero rounding, each rate for itself
                   CASE WHEN d.approved AND d.o_reserving THEN public.ledger_rule_tds(d.o_creator, d.o_reserve_bp)
                        ELSE 0 END AS by_provider,
                   CASE WHEN d.approved AND c.rate_bp > 0 THEN public.ledger_rule_tds(d.o_creator, c.rate_bp)
                        ELSE 0 END AS by_creator,
                   d.o_due AS due, NOT d.o_due OR d.o_held AS withheld, d.o_retained AS retained, d.o_fee_bp AS fee_bp,
                   d.arrived, false AS linked, false AS write_off
            FROM d LEFT JOIN lows ON lows.item_id = d.o_donation_id::text
            -- the lowest rate since the donation arrived; it arrived before the first step: none
            CROSS JOIN LATERAL (SELECT COALESCE((SELECT min(rate.rate_bp) FROM rate WHERE rate.entry_no >= (
                         SELECT max(q.entry_no) FROM rate q WHERE q.recorded_at < d.arrived)), 0) AS rate_bp) c
            UNION ALL
            SELECT 'adjustment', j.id::text, j.amount_inr_paise, j.amount_inr_paise, 0, 0, true, false, 0, NULL,
                   j.recorded_at, j.undoes_id IS NOT NULL, j.kind = 'write_off'
            FROM {ADJUSTMENTS} j WHERE j.streamer_id = p_streamer AND j.recorded_at <= p_as_of),
        u AS (SELECT i.*, look.complete, COALESCE(s.settled, 0)::bigint AS settled,
                     (i.counted - COALESCE(s.settled, 0))::bigint AS unsettled, COALESCE(lost.not_back, 0) AS not_back
              FROM i CROSS JOIN look
              LEFT JOIN s ON s.complete = look.complete AND s.item_kind = i.item_kind AND s.item_id = i.item_id
              LEFT JOIN lost ON lost.complete = look.complete AND lost.item_kind = i.item_kind AND lost.item_id = i.item_id),
        r AS (SELECT u.*, LEAST(u.by_provider, GREATEST(u.unsettled, 0)) AS provider_part FROM u),
        v AS (SELECT r.*, LEAST(r.by_creator, GREATEST(r.unsettled, 0) - r.provider_part) AS creator_part FROM r),
        y AS (SELECT v.*, v.unsettled - v.provider_part - v.creator_part AS rest, fixed.amount,
                     COALESCE(v.arrived <= fixed.cut, false) OR v.linked AS whole
              FROM v CROSS JOIN fixed),
        a AS (SELECT y.*, CASE WHEN y.whole THEN GREATEST(y.rest, 0)
                               ELSE LEAST(GREATEST(y.rest, 0), y.not_back) END AS place FROM y),
        t AS (SELECT a.*, sum(a.unsettled) OVER (PARTITION BY a.complete) AS free,
                     sum(a.provider_part + a.creator_part) OVER (PARTITION BY a.complete) AS rates,
                     sum(a.place + LEAST(a.rest, 0)
                         + CASE WHEN a.write_off THEN GREATEST(a.rest, 0) - a.place ELSE 0 END) OVER (PARTITION BY a.complete)
                         + COALESCE((SELECT LEAST(prev.reserve_left_inr_paise, 0) FROM prev CROSS JOIN fixed
                                     WHERE prev.complete = a.complete
                                       AND COALESCE(prev.calculated_at > fixed.cut, true)), 0) AS left_now,
                     -- newest first; at one moment adjustments before donations, then the id
                     COALESCE(sum(a.place) OVER (PARTITION BY a.complete
                                                 ORDER BY a.arrived DESC NULLS LAST, a.item_kind, a.item_id COLLATE "C"
                                                 ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0) AS newer_places
              FROM a),
        h AS (SELECT t.*, GREATEST(LEAST(t.amount, t.left_now), 0) AS by_amount FROM t),
        o AS (SELECT h.*, LEAST(h.place, GREATEST(h.by_amount - h.newer_places, 0)) AS held,
                     max(h.by_amount) FILTER (WHERE h.complete) OVER () AS by_amount_with FROM h)
        SELECT o.item_kind, o.item_id, o.worth, o.counted, o.settled, (o.rest - o.held)::bigint, o.held::bigint,
               o.creator_part::bigint, o.provider_part::bigint,
               -- lost after a payout and not back yet; what the fixed amount holds of it stays in it
               CASE WHEN o.item_kind = 'donation' THEN GREATEST(o.not_back + GREATEST(-o.rest, 0) - CASE WHEN o.whole THEN 0
                         ELSE LEAST(o.not_back, GREATEST(o.rest, 0)) - o.held END, 0) ELSE 0 END::bigint,
               o.due, o.withheld, o.retained, o.fee_bp, o.free::bigint,
               LEAST(o.rates, GREATEST(o.free, 0))::bigint, o.by_amount::bigint, o.left_now::bigint,
               o.by_amount_with::bigint
        FROM o WHERE NOT o.complete
    $$
"""

# The figures keep their columns: reserved = all that is held by rates and by the fixed amount.
_FIGURES_HEAD, _ = _HELD.FIGURES_SQL.split("        e AS (SELECT b.o_creator AS creator,")
FIGURES_SQL = _FIGURES_HEAD + f"""\
        t AS (
            SELECT COALESCE(sum(s.o_counted) FILTER (WHERE s.o_item_kind = 'donation'), 0)::bigint AS eligible_net,
                   COALESCE(max(s.o_by_rates + s.o_by_amount), 0)::bigint AS reserved,
                   COALESCE(sum(s.o_retained), 0)::bigint AS retained, max(s.o_fee_bp) AS max_fee,
                   COALESCE(sum(s.o_worth) FILTER (WHERE s.o_due AND s.o_withheld), 0)::bigint AS held
            FROM public.ledger_payout_shares(p_streamer, p_as_of, NULL, NULL) s),
        a AS (
            SELECT COALESCE(sum(j.amount_inr_paise), 0)::bigint AS adjustments,
                   COALESCE(sum(j.amount_inr_paise) FILTER (WHERE j.kind = 'fee_waiver'), 0)::bigint AS waived
            FROM {ADJUSTMENTS} j WHERE j.streamer_id = p_streamer AND j.recorded_at <= p_as_of),
        i AS (
            SELECT COALESCE(sum(p.amount_inr_paise), 0)::bigint AS instructed
            FROM public.ledger_payout_instructions p
            WHERE p.streamer_id = p_streamer AND p.outcome = 'instructed' AND p.as_of < p_as_of
              AND {_COUNTS.format("p")})
        SELECT t.eligible_net, t.reserved, a.adjustments, i.instructed,
               t.eligible_net - t.reserved + a.adjustments - i.instructed, t.retained, a.waived, t.max_fee,
               (SELECT COALESCE(jsonb_object_agg(r.provider, r.id), '{{}}'::jsonb) FROM rules r)
                   || jsonb_strip_nulls(jsonb_build_object('creator_reserve', public.ledger_creator_reserve_steps(p_streamer))),
               t.held
        FROM t, a, i
    $$
"""

# ── a debt that stands again because the donation that covered it was rejected ───
# Every dated fact of a creator: a booking of their share, an adjustment, and a moderation row that CHANGES between rejected
# and not rejected (a row that only hides a message has the same status twice).
FACTS_SQL = f"""
    CREATE FUNCTION public.ledger_creator_facts(p_streamer uuid)
    RETURNS TABLE (o_kind text, o_id text, o_at timestamptz, o_item_kind text, o_item_id text, o_amount bigint,
                   o_rejected boolean)
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        SELECT 'booking'::text, l.id::text, l.posted_at, 'donation'::text, l.donation_id::text,
               CASE WHEN l.entry_kind = 'component_reversal' THEN -l.amount_inr_paise ELSE l.amount_inr_paise END, false
        FROM public.ledger_entries l
        WHERE l.streamer_id = p_streamer AND l.component = 'creator' AND l.entry_kind <> '{_HELD.KIND}'
        UNION ALL
        SELECT 'adjustment', j.id::text, j.recorded_at, 'adjustment', j.id::text, j.amount_inr_paise, false
        FROM {ADJUSTMENTS} j WHERE j.streamer_id = p_streamer
        UNION ALL
        SELECT 'moderation', a.id::text, a.created_at, 'donation', a.donation_id::text, 0, a.new_status = 'rejected'
        FROM public.moderation_actions a
        WHERE a.streamer_id = p_streamer
          AND (a.new_status = 'rejected') <> (a.previous_status IS NOT DISTINCT FROM 'rejected')
    $$
"""

# the donations whose newest change is a rejection
REJECTED_SQL = f"""
    CREATE FUNCTION {REJECTED.replace("(uuid)", "(p_streamer uuid)")} RETURNS uuid[]
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        SELECT ARRAY(SELECT n.o_item_id::uuid FROM (
            SELECT DISTINCT ON (f.o_item_id) f.o_item_id, f.o_rejected FROM public.ledger_creator_facts(p_streamer) f
            WHERE f.o_kind = 'moderation' ORDER BY f.o_item_id, f.o_at DESC, f.o_id COLLATE "C" DESC) n
            WHERE n.o_rejected)
    $$
"""

# The donations that did not count for a payout at p_at, whatever their rejection: not payable or not due yet by the rules
# of that moment, not approved for the first time yet, or withheld now (an open dispute, a hold, no final share, still in
# the held account). The last kind has no stored time, so every mark and every write-off keeps this list.
NOT_COUNTING_SQL = f"""
    CREATE FUNCTION public.ledger_not_counting(p_streamer uuid, p_at timestamptz) RETURNS uuid[]
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        SELECT ARRAY(
            SELECT b.o_donation_id
            FROM public.ledger_payout_donations(p_streamer, p_at) b
            JOIN public.donations x ON x.id = b.o_donation_id
            CROSS JOIN LATERAL (
                SELECT CASE WHEN count(*) = 0 THEN CASE WHEN x.moderation_status <> 'pending' THEN '-infinity'::timestamptz END
                            WHEN (array_agg(a.previous_status ORDER BY a.created_at, a.id)
                                  FILTER (WHERE a.previous_status IS NOT NULL))[1] IN {_HELD.APPROVED}
                                THEN '-infinity'::timestamptz
                            ELSE min(a.created_at) FILTER (WHERE a.new_status IN {_HELD.APPROVED}) END AS since
                FROM public.moderation_actions a WHERE a.donation_id = x.id AND a.new_status IS NOT NULL) f
            WHERE NOT b.o_due OR f.since IS NULL OR f.since > p_at
               OR (x.moderation_status IN {_HELD.APPROVED} AND b.o_held)
               OR EXISTS (SELECT 1 FROM public.donation_reversals pr WHERE pr.donation_id = x.id
                          AND (pr.hold IS NOT NULL OR 'F-OPEN' = ANY (pr.flags)))
               OR (EXISTS (SELECT 1 FROM public.ledger_entries l WHERE l.donation_id = x.id AND {_HELD._FX.CONVERTED.format("l")})
                   AND NOT EXISTS (SELECT 1 FROM public.ledger_fx_share_settlements fs
                                   WHERE fs.donation_id = x.id AND fs.settled_at <= p_at))
            ORDER BY b.o_donation_id)
    $$
"""

# A creator's debts at one moment, the oldest first, and how much of each their money covered. A debt is as old as its newest
# booking. A credit or a write-off first makes the debt it names smaller; what it does not need for it is money like any other.
#   p_gone    donations that did not count then. p_skip: leave this adjustment out. p_marked: only facts that have a mark
#   p_today   a loss that came back since counts as if it had never been, and a write-off counts less by the deductions
#             that name it, and again more by the credits that take those back, whenever either was recorded
DEBTS_SQL = f"""
    CREATE FUNCTION public.ledger_creator_debts(p_streamer uuid, p_at timestamptz, p_gone uuid[], p_skip bigint,
                                                p_marked boolean, p_today boolean)
    RETURNS TABLE (o_no bigint, o_debt_kind text, o_debt_id text, o_owed bigint, o_covered bigint, o_free bigint)
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        WITH c AS (
            SELECT f.o_item_kind AS kind, f.o_item_id AS id, max(f.o_at) FILTER (WHERE f.o_at <= p_at) AS age,
                   sum(f.o_amount) FILTER (WHERE f.o_at <= p_at) AS worth, sum(f.o_amount) AS worth_today
            FROM public.ledger_creator_facts(p_streamer) f
            WHERE f.o_kind <> 'moderation'
              AND (NOT p_marked OR (f.o_kind, f.o_id) IN (SELECT m.event_kind, m.event_id FROM {MARKS} m
                                                          WHERE m.streamer_id = p_streamer))
              AND (p_skip IS NULL OR f.o_item_kind <> 'adjustment' OR f.o_item_id <> p_skip::text)
            GROUP BY f.o_item_kind, f.o_item_id HAVING min(f.o_at) <= p_at),
        x AS (SELECT p.id, p.calculated_at FROM public.ledger_payout_instructions p
              WHERE p.streamer_id = p_streamer AND p.outcome = 'instructed' AND p.calculated_at <= p_at
                AND {_EXPORTED.format("p")}),
        s AS (SELECT h.item_kind AS kind, h.item_id AS id, sum(h.change_inr_paise) AS settled
              FROM {SHARES} h JOIN x ON x.id = h.instruction_id GROUP BY h.item_kind, h.item_id),
        cut AS (SELECT k.resolves_id::text AS id, sum(-v.amount_inr_paise) AS amount
                FROM {ADJUSTMENTS} k JOIN {ADJUSTMENTS} v ON v.id = k.id OR v.undoes_id = k.id
                WHERE p_today AND k.streamer_id = p_streamer AND k.resolves_id IS NOT NULL
                  AND v.recorded_at > p_at GROUP BY k.resolves_id),
        n AS (SELECT c.kind, c.id, c.age, CASE WHEN p_today THEN GREATEST(c.worth, c.worth_today) ELSE c.worth END
                                          - COALESCE(cut.amount, 0) - COALESCE(s.settled, 0) AS net
              FROM c LEFT JOIN s ON s.kind = c.kind AND s.id = c.id
              LEFT JOIN cut ON c.kind = 'adjustment' AND cut.id = c.id),
        u AS (SELECT n.kind, n.id, n.age, CASE WHEN n.id = ANY (p_gone::text[]) THEN LEAST(n.net, 0) ELSE n.net END AS net
              FROM n),
        named AS (
            SELECT z.kind, z.id, sum(z.amount) AS amount FROM (
                SELECT 'adjustment'::text AS kind, j.undoes_id::text AS id, u.net AS amount
                FROM u JOIN {ADJUSTMENTS} j ON u.kind = 'adjustment' AND j.id::text = u.id
                WHERE j.streamer_id = p_streamer AND j.undoes_id IS NOT NULL AND u.net > 0
                UNION ALL
                SELECT v.kind, v.id, v.amount
                FROM u JOIN {ADJUSTMENTS} j ON u.kind = 'adjustment' AND j.id::text = u.id
                CROSS JOIN LATERAL jsonb_to_recordset(j.covers) AS v(kind text, id text, amount bigint)
                WHERE j.streamer_id = p_streamer AND j.kind = 'write_off' AND u.net > 0
                  -- a payout since then settled the debt and the write-off together
                  AND NOT EXISTS (SELECT 1 FROM x WHERE x.calculated_at > j.recorded_at)) z
            GROUP BY z.kind, z.id),
        d AS (SELECT u.kind, u.id, row_number() OVER (ORDER BY u.age, u.kind, u.id COLLATE "C") AS no,
                     LEAST(-u.net, COALESCE(named.amount, 0)) AS used, -u.net - LEAST(-u.net, COALESCE(named.amount, 0)) AS owed
              FROM u LEFT JOIN named ON named.kind = u.kind AND named.id = u.id WHERE u.net < 0),
        g AS (SELECT COALESCE(sum(u.net), 0) AS free,
                     COALESCE(sum(GREATEST(u.net, 0)), 0) - COALESCE((SELECT sum(d.used) FROM d), 0) AS money FROM u)
        SELECT d.no, d.kind, d.id, d.owed::bigint,  -- without a debt: one row with the total only
               CASE WHEN d.no IS NOT NULL THEN GREATEST(LEAST(d.owed, g.money - COALESCE(sum(d.owed) OVER (
                         ORDER BY d.no ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0)), 0) END::bigint, g.free::bigint
        FROM g LEFT JOIN d ON true
    $$
"""

# What should stand, calculated again from the marked facts: for each rejection that stands, how much less of each debt was
# covered because of it, at its own moment. A donation approved again later counts as never rejected.
# A rejection from before the creator's first loss is left out: there was no debt yet that it could uncover.
# shortcut: reads the creator's whole history once per standing rejection since the first loss; keep a running state if a
# creator with thousands of them ever owes
DUE_SQL = f"""
    CREATE FUNCTION public.ledger_reinstatements_due(p_streamer uuid)
    RETURNS TABLE (o_rejection_id uuid, o_donation_id uuid, o_debt_kind text, o_debt_id text, o_amount bigint)
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        WITH f AS MATERIALIZED (
            SELECT x.*, m.mark_no, m.held_back FROM public.ledger_creator_facts(p_streamer) x
            JOIN {MARKS} m ON m.event_kind = x.o_kind AND m.event_id = x.o_id),
        r AS (
            SELECT n.* FROM (SELECT DISTINCT ON (f.o_item_id) f.* FROM f WHERE f.o_kind = 'moderation'
                             ORDER BY f.o_item_id, f.o_at DESC, f.o_id COLLATE "C" DESC) n
            WHERE n.o_rejected),
        g AS (
            SELECT r.o_id::uuid AS rejection, r.o_item_id::uuid AS donation, r.o_at,
                   r.held_back
                   || ARRAY(SELECT unnest(l.held_back) FROM f l WHERE l.o_kind = 'booking' AND l.mark_no > r.mark_no)
                   || ARRAY(SELECT e.o_item_id::uuid FROM r e
                            WHERE (e.o_at, e.o_id COLLATE "C") < (r.o_at, r.o_id COLLATE "C")) AS gone
            FROM r WHERE r.o_at >= (SELECT min(f.o_at) FROM f WHERE f.o_amount < 0))
        SELECT g.rejection, g.donation, a.o_debt_kind, a.o_debt_id, a.o_covered - COALESCE(b.o_covered, 0)
        FROM g
        CROSS JOIN LATERAL public.ledger_creator_debts(p_streamer, g.o_at, g.gone, NULL, true, false) a
        LEFT JOIN LATERAL public.ledger_creator_debts(p_streamer, g.o_at, g.gone || g.donation, NULL, true, false) b
            ON b.o_debt_kind = a.o_debt_kind AND b.o_debt_id = a.o_debt_id
        WHERE a.o_no IS NOT NULL AND a.o_covered > COALESCE(b.o_covered, 0)
    $$
"""

# what is missing between the stored notes and what should stand
MISSING_SQL = f"""
    CREATE FUNCTION public.ledger_reinstatements_missing(p_streamer uuid)
    RETURNS TABLE (o_rejection_id uuid, o_donation_id uuid, o_debt_kind text, o_debt_id text, o_amount bigint)
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        SELECT COALESCE(d.o_rejection_id, n.rejection_id), COALESCE(d.o_donation_id, n.donation_id),
               COALESCE(d.o_debt_kind, n.debt_kind), COALESCE(d.o_debt_id, n.debt_id),
               COALESCE(d.o_amount, 0) - COALESCE(n.amount, 0)
        FROM public.ledger_reinstatements_due(p_streamer) d
        FULL JOIN (SELECT t.rejection_id, t.donation_id, t.debt_kind, t.debt_id, sum(t.amount_inr_paise)::bigint AS amount
                   FROM {NOTES} t WHERE t.streamer_id = p_streamer
                   GROUP BY t.rejection_id, t.donation_id, t.debt_kind, t.debt_id) n
            ON n.rejection_id = d.o_rejection_id AND n.debt_kind = d.o_debt_kind AND n.debt_id = d.o_debt_id
        WHERE COALESCE(d.o_amount, 0) <> COALESCE(n.amount, 0)
    $$
"""

# a fact without a mark, for a creator whose facts are marked: those who ever had a loss
UNMARKED_SQL = f"""
    CREATE FUNCTION {UNMARKED.replace("(uuid)", "(p_streamer uuid)")} RETURNS boolean
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        WITH f AS MATERIALIZED (SELECT x.* FROM public.ledger_creator_facts(p_streamer) x)
        SELECT (EXISTS (SELECT 1 FROM {MARKS} m WHERE m.streamer_id = p_streamer) OR EXISTS (SELECT 1 FROM f WHERE f.o_amount < 0))
               AND EXISTS (SELECT 1 FROM f WHERE NOT EXISTS (SELECT 1 FROM {MARKS} m WHERE m.event_kind = f.o_kind
                                                                                       AND m.event_id = f.o_id))
    $$
"""

# Marks every fact not seen before, in the order of their own times. An event writes the difference it made, with itself as
# the event: a change of a rejection, or a booking or adjustment that became visible late (its time is earlier than a fact
# marked before). A note moves no money. The caller holds the creator's lock.
RECORD_SQL = f"""
    CREATE FUNCTION {RECORD.replace("(uuid)", "(p_streamer uuid)")} RETURNS void
    LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        e record;
        v_no bigint;
        v_top timestamptz;
        v_top_kind text;
        v_top_id text;
        v_late boolean;
        v_loss boolean;
        v_held uuid[];
    BEGIN
        IF NOT {UNMARKED.replace("(uuid)", "(p_streamer)")} THEN
            RETURN;
        END IF;
        SELECT max(m.mark_no) INTO v_no FROM {MARKS} m WHERE m.streamer_id = p_streamer;
        SELECT m.occurred_at, m.event_kind, m.event_id INTO v_top, v_top_kind, v_top_id FROM {MARKS} m
            WHERE m.streamer_id = p_streamer ORDER BY m.occurred_at DESC, m.event_kind DESC, m.event_id COLLATE "C" DESC LIMIT 1;
        v_no := COALESCE(v_no, 0);
        v_loss := v_no > 0;  -- marks exist: there was a loss before
        FOR e IN
            SELECT f.* FROM public.ledger_creator_facts(p_streamer) f
            WHERE NOT EXISTS (SELECT 1 FROM {MARKS} m WHERE m.event_kind = f.o_kind AND m.event_id = f.o_id)
            ORDER BY f.o_at, f.o_kind, f.o_id COLLATE "C"
        LOOP
            v_late := v_top IS NOT NULL
                      AND (e.o_at, e.o_kind, e.o_id COLLATE "C") < (v_top, v_top_kind, v_top_id COLLATE "C");
            v_held := '{{}}';
            IF e.o_rejected THEN
                v_held := public.ledger_not_counting(p_streamer, e.o_at);
            ELSIF e.o_kind = 'booking' AND (v_late OR EXISTS (SELECT 1 FROM {ADJUSTMENTS} j WHERE j.streamer_id = p_streamer
                                                              AND j.kind = 'write_off' AND j.recorded_at >= e.o_at))
                  AND e.o_item_id = ANY (public.ledger_not_counting(p_streamer, GREATEST(e.o_at, v_top))::text[])
                  AND NOT EXISTS (SELECT 1 FROM public.ledger_creator_facts(p_streamer) b WHERE b.o_kind = 'booking'
                                  AND b.o_item_id = e.o_item_id AND b.o_at < e.o_at) THEN
                v_held := ARRAY[e.o_item_id::uuid];  -- an earlier rejection or write-off could not know this one
            END IF;
            v_no := v_no + 1;
            INSERT INTO {MARKS} (streamer_id, mark_no, event_kind, event_id, occurred_at, held_back)
                VALUES (p_streamer, v_no, e.o_kind, e.o_id, e.o_at, v_held);
            v_loss := v_loss OR e.o_amount < 0;
            IF v_loss AND (e.o_kind = 'moderation' OR v_late) THEN
                INSERT INTO {NOTES} (streamer_id, event_kind, event_id, rejection_id, donation_id, debt_kind, debt_id,
                                     amount_inr_paise)
                    SELECT p_streamer, e.o_kind, e.o_id, d.o_rejection_id, d.o_donation_id, d.o_debt_kind, d.o_debt_id,
                           d.o_amount
                    FROM public.ledger_reinstatements_missing(p_streamer) d;
            END IF;
        END LOOP;
    END $$
"""

# Every write-off of a creator, the oldest first: how much of it was too much by what is known today, and what the owner has
# decided of that: deducted again (less the credits that took such a deduction back) or left with the creator.
WRITE_OFFS_SQL = f"""
    CREATE FUNCTION {WRITE_OFFS.replace("(uuid)", "(p_streamer uuid)")}
    RETURNS TABLE (o_write_off_id bigint, o_recorded_at timestamptz, o_amount bigint, o_too_much bigint, o_deducted bigint,
                   o_left bigint, o_open bigint)
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        SELECT j.id, j.recorded_at, j.amount_inr_paise, m.too_much, r.deducted, r.kept,
               GREATEST(m.too_much - r.deducted - r.kept, 0)
        FROM {ADJUSTMENTS} j
        CROSS JOIN LATERAL (
            SELECT GREATEST(j.amount_inr_paise - GREATEST(-max(d.o_free), 0), 0) AS too_much
            FROM public.ledger_creator_debts(
                p_streamer, j.recorded_at,
                COALESCE(j.held_back, '{{}}') || {REJECTED.replace("(uuid)", "(p_streamer)")}
                || ARRAY(SELECT unnest(m.held_back) FROM {MARKS} m WHERE m.streamer_id = p_streamer
                         AND m.event_kind = 'booking' AND m.mark_no > COALESCE(j.seen_mark, 0)),
                j.id, false, true) d) m
        CROSS JOIN LATERAL (
            SELECT COALESCE(sum(-k.amount_inr_paise - COALESCE((SELECT sum(b.amount_inr_paise) FROM {ADJUSTMENTS} b
                                                                WHERE b.undoes_id = k.id), 0)), 0)::bigint AS deducted,
                   COALESCE(sum(k.left_inr_paise), 0)::bigint AS kept
            FROM {ADJUSTMENTS} k WHERE k.resolves_id = j.id) r
        WHERE j.streamer_id = p_streamer AND j.kind = 'write_off'
        ORDER BY j.recorded_at, j.id
    $$
"""

# Everything known now, whatever period the payout is for. NULL, or why this creator stops:
#   records_differ        the stored notes are not what the facts give, and no late fact explains it
#   debt_not_explained    something is owed, and the dated facts give another amount (money paid for what does not count
#                         now, such as an open dispute, is an explanation of its own)
#   written_off_too_much  by what is known today, a write-off was larger than what was owed then, and the owner has not
#                         decided on all of it
DEBT_PROBLEM_SQL = f"""
    CREATE FUNCTION {DEBT_PROBLEM.replace("(uuid)", "(p_streamer uuid)")} RETURNS text
    LANGUAGE plpgsql STABLE SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        v_now timestamptz := clock_timestamp();
        v_rejected uuid[] := {REJECTED.replace("(uuid)", "(p_streamer)")};
        v_free bigint;
        v_paid bigint;
    BEGIN
        IF EXISTS (SELECT 1 FROM {MARKS} m WHERE m.streamer_id = p_streamer)
           AND EXISTS (SELECT 1 FROM public.ledger_reinstatements_missing(p_streamer)) THEN
            RETURN 'records_differ';
        END IF;
        SELECT max(s.o_free), COALESCE(sum(LEAST(s.o_worth, s.o_settled)) FILTER (WHERE s.o_withheld), 0)
            INTO v_free, v_paid FROM public.ledger_payout_shares(p_streamer, v_now, NULL, NULL) s;
        IF v_free < 0 AND v_free + v_paid IS DISTINCT FROM (
                SELECT max(d.o_free) FROM public.ledger_creator_debts(
                    p_streamer, v_now, public.ledger_not_counting(p_streamer, v_now) || v_rejected, NULL, false, false) d) THEN
            RETURN 'debt_not_explained';
        END IF;
        IF EXISTS (SELECT 1 FROM {WRITE_OFFS.replace("(uuid)", "(p_streamer)")} w WHERE w.o_open > 0) THEN
            RETURN 'written_off_too_much';
        END IF;
        RETURN NULL;
    END $$
"""

# ── the calculation ──────────────────────────────────────────────────────────────
OPEN_PAYOUT_SQL = f"""
    CREATE FUNCTION {OPEN_PAYOUT.replace("(uuid)", "(p_streamer uuid)")} RETURNS boolean
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        SELECT EXISTS (SELECT 1 FROM public.ledger_payout_instructions p
                       WHERE p.streamer_id = p_streamer AND p.outcome = 'instructed'
                         AND NOT {_VOIDED.format("p")} AND NOT {_EXPORTED.format("p")})
    $$
"""

# 0075's own reasons, in their order, and one more
_FIRST = "            IF (SELECT a.state FROM public.payment_accounting_state a) IS DISTINCT FROM 'active' THEN\n"
_CHAIN = _HELD.BUILD_SQL[_HELD.BUILD_SQL.index(_FIRST):_HELD.BUILD_SQL.index("            ELSE\n                SELECT g.*, ARRAY(")]
_CHAIN = _CHAIN.replace("v_block := '", "RETURN '").replace("\n    ", "\n")[4:]
STOP_SQL = f"""
    CREATE FUNCTION {STOP.replace("(uuid)", "(p_streamer uuid)")} RETURNS text
    LANGUAGE plpgsql STABLE SET search_path = pg_catalog, pg_temp AS $$
    DECLARE v_status text; v_user uuid;
    BEGIN
        SELECT s.status, s.user_id INTO v_status, v_user FROM public.streamers s WHERE s.id = p_streamer;
{_CHAIN}        ELSIF EXISTS (SELECT 1 FROM public.ledger_payout_instructions p WHERE p.streamer_id = p_streamer
                      AND p.outcome = 'instructed' AND {_VOIDED.format("p")} AND {_EXPORTED.format("p")}) THEN
            RETURN 'exported_payout_voided';  -- returned or cancelled: nothing here proves that it can no longer go through
        END IF;
        RETURN NULL;
    END $$
"""

_LOCK_LINE = "        PERFORM pg_advisory_xact_lock("
BUILD_SQL = _once(_HELD.BUILD_SQL, _LOCK_LINE, f"""\
        IF NOT {CONFIRMED} THEN  -- a restored database may lack a payout, a reserve or an adjustment
            RETURN QUERY SELECT 'restore_unconfirmed'::text, NULL::bigint; RETURN;
        END IF;
{_LOCK_LINE}""")
_INNER = "        BEGIN  -- OD-7:"
BUILD_SQL = _once(BUILD_SQL, _INNER, f"""\
        IF {OPEN_PAYOUT.replace("(uuid)", "(p_streamer)")} THEN  -- export, reject or expire it first
            RETURN QUERY SELECT 'earlier_payout_open'::text, NULL::bigint; RETURN;
        END IF;
{_INNER}""")
BUILD_SQL = _once(BUILD_SQL, _HELD.BUILD_SQL[_HELD.BUILD_SQL.index(_FIRST):_HELD.BUILD_SQL.index("                v_held := f.o_held;\n")], f"""\
            v_block := {STOP.replace("(uuid)", "(p_streamer)")};
            IF v_block IS NULL THEN
                LOOP
                    PERFORM {RECORD.replace("(uuid)", "(p_streamer)")};
                    -- one statement: the amount, its shares, the notes and the checks see one state
                    SELECT g.*, ARRAY(SELECT b.o_donation_id FROM public.ledger_payout_donations(p_streamer, p_as_of) b
                                      WHERE b.o_due AND NOT b.o_held) AS included,
                           (SELECT jsonb_build_object('left', COALESCE(max(s.o_left), 0), 'rows', jsonb_agg(to_jsonb(s))
                                       FILTER (WHERE s.o_change <> 0 OR s.o_held <> 0 OR s.o_creator_rate <> 0
                                               OR s.o_provider_rate <> 0 OR s.o_not_back <> 0))
                            FROM public.ledger_payout_shares(p_streamer, p_as_of, NULL, NULL) s) AS shares,
                           {DEBT_PROBLEM.replace("(uuid)", "(p_streamer)")} AS problem,
                           {UNMARKED.replace("(uuid)", "(p_streamer)")} AS unmarked
                        INTO f FROM public.ledger_payout_figures(p_streamer, p_as_of) g;
                    EXIT WHEN NOT f.unmarked;  -- something committed since it was recorded: record that too
                    v_round := v_round + 1;
                    IF v_round > 20 THEN
                        RAISE EXCEPTION 'the facts of this creator keep changing';
                    END IF;
                END LOOP;
""")
BUILD_SQL = _once(BUILD_SQL, "        v_held bigint := 0;\n", "        v_held bigint := 0;\n        v_round integer := 0;\n")
BUILD_SQL = _once(BUILD_SQL, "the 11 % hard ceiling\n                ELSE\n",
                  "the 11 % hard ceiling\n                ELSIF f.problem IS NOT NULL THEN\n"
                  "                    v_block := f.problem;\n                ELSE\n")
BUILD_SQL = _once(BUILD_SQL, "review_threshold_inr_paise, rules, donations_recorded)",
                  "review_threshold_inr_paise, rules, donations_recorded,\n                            "
                  "reserve_left_inr_paise, calculated_at)")
BUILD_SQL = _once(BUILD_SQL, "t.threshold_inr_paise, f.o_rules, true)", """\
t.threshold_inr_paise, f.o_rules, true,
                                (f.shares ->> 'left')::bigint,
                                clock_timestamp())  -- after everything it has read, whatever period it is for""")
_INCLUDED_LINE = "                    IF v_outcome = 'instructed' THEN  -- what this one adds to the unvoided ones before it\n"
BUILD_SQL = _once(BUILD_SQL, _INCLUDED_LINE, f"""{_INCLUDED_LINE}\
                        INSERT INTO {SHARES} (instruction_id, item_kind, item_id, counted_inr_paise, change_inr_paise,
                                              held_amount_inr_paise, held_creator_rate_inr_paise,
                                              held_provider_rate_inr_paise, not_back_inr_paise)
                            SELECT v_id, s.o_item_kind, s.o_item_id, s.o_counted, s.o_change, s.o_held, s.o_creator_rate,
                                   s.o_provider_rate, s.o_not_back
                            FROM jsonb_to_recordset(f.shares -> 'rows') AS s(o_item_kind text, o_item_id text,
                                o_counted bigint, o_change bigint, o_held bigint, o_creator_rate bigint,
                                o_provider_rate bigint, o_not_back bigint);
                        IF (SELECT sum(s.change_inr_paise) IS DISTINCT FROM f.o_balance
                                   OR sum(s.held_amount_inr_paise + s.held_creator_rate_inr_paise
                                          + s.held_provider_rate_inr_paise) IS DISTINCT FROM f.o_reserved
                            FROM {SHARES} s WHERE s.instruction_id = v_id) THEN
                            RAISE EXCEPTION 'the shares do not add up to the payout and the reserve';
                        END IF;
""")

# ── batches ──────────────────────────────────────────────────────────────────────
_CHANGED = "p.rules -> 'creator_reserve' IS DISTINCT FROM public.ledger_creator_reserve_steps(p.streamer_id)"
# Each creator is calculated once, without this batch's own instruction, and that calculation gives three answers. It stands
# after every earlier refusal, and one statement makes and uses it, so nothing is kept from an earlier look. Each answer is
# returned at its own place in the order.
#   v_short    less than was instructed is payable
#   v_gone     a donation that the payout included does not count any more, or it is not known what it included (before 0123)
#   v_smaller  paying it would take a part of the fixed amount: less is held by it when the instruction counts too. NULL for a
#              creator without a fixed amount above 0: nothing is held by it on either side
_ACCOUNTS = ("        ELSIF EXISTS (\n                SELECT 1 FROM public.ledger_payout_batch_lines l\n"
             "                LEFT JOIN LATERAL public.ledger_payout_account_fingerprint")
_AGAIN = "        ELSIF EXISTS (\n                -- re-evaluated now, "
_FIRST, _REST = _HELD.PROBLEM_SQL.split(_AGAIN)
_REST = _REST[_REST.index(_ACCOUNTS):]
PROBLEM_SQL = _once(_FIRST, "    DECLARE b public.ledger_payout_batches;\n", """\
    DECLARE b public.ledger_payout_batches; v_short boolean; v_gone boolean; v_smaller boolean;
""") + f"""\
        END IF;
        -- evaluated now, without this batch's own instruction: a refund, a new PAY-15 hold or an open dispute since the build
        -- leaves less than was instructed (OD-4 a, OD-7)
        SELECT bool_or(k.payable < k.amount_inr_paise), bool_or(k.gone), bool_or(k.smaller) INTO v_short, v_gone, v_smaller
        FROM (SELECT l.amount_inr_paise, w.payable,
                     NOT p.donations_recorded OR EXISTS (
                         SELECT i.donation_id::text FROM {_HELD.INCLUDED} i WHERE i.instruction_id = p.id
                         EXCEPT SELECT unnest(w.counting)) AS gone,
                     w.by_amount_with < w.by_amount AS smaller
              FROM public.ledger_payout_batch_lines l
              LEFT JOIN public.ledger_payout_instructions p ON p.id = l.instruction_id
              CROSS JOIN LATERAL (
                  SELECT COALESCE(max(s.o_free - s.o_by_rates - s.o_by_amount), 0) AS payable,
                         max(s.o_by_amount) AS by_amount, max(s.o_by_amount_with) AS by_amount_with,
                         array_agg(s.o_item_id) FILTER (WHERE s.o_item_kind = 'donation' AND NOT s.o_withheld) AS counting
                  FROM public.ledger_payout_shares(l.streamer_id, now(), l.instruction_id, NULL) s) w
              WHERE l.batch_id = p_batch AND l.excluded_reason IS NULL) k;
        IF v_short THEN
            RETURN 'balance_changed';
""" + _REST
_INCLUDED_CHECK = PROBLEM_SQL[PROBLEM_SQL.index("CASE WHEN EXISTS (\n            SELECT 1 FROM public.ledger_payout_batch_lines l\n"):]
PROBLEM_SQL = _once(PROBLEM_SQL, _INCLUDED_CHECK, f"""\
CASE WHEN v_gone THEN 'balance_changed' END,
            -- a donation it settles more of must still be approved, also one that an exported payout has settled in part
            CASE WHEN EXISTS (SELECT 1 FROM public.ledger_payout_batch_lines l
                              JOIN {SHARES} h ON h.instruction_id = l.instruction_id AND h.item_kind = 'donation'
                              JOIN public.donations x
                                  ON x.id = CASE WHEN h.item_kind = 'donation' THEN h.item_id::uuid END
                              WHERE l.batch_id = p_batch AND l.excluded_reason IS NULL AND h.change_inr_paise > 0
                                AND x.moderation_status NOT IN {_HELD.APPROVED}) THEN 'balance_changed' END,
            CASE WHEN v_smaller THEN 'reserve_smaller' END,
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

# ── the payment blocks, read once per payout step ────────────────────────────────
# The gate and payment_payout_block_rows() each read every paid donation, so a step asks each of them once, for all creators
# of the batch. Both are called, never copied: a later migration that replaces one of them changes this answer too. The
# blocks of one creator are the blocks of a list of one. Asked after ledger_payout_lock(), in a statement of its own, so no
# source changes before the step ends.
# jit = off: the estimate of these reads is far above the server's limit for just-in-time compilation, and compiling them
# takes longer than running them. The setting ends with the call and is for the functions called inside too.
# One read of the payment blocks reads the current evidence once, not once per paid donation: a filter on donation_id
# cannot reach below the view's windows (by provider_ref). Same rows, same fingerprints; the row order was never fixed.
# Later revisions that replace these two bodies build on these texts.
_ROWS_OLD = _RECONCILER.BLOCK_ROWS_NEW
_FP_OLD = _RECONCILER._M85.FP_NEW
_PENDING_HAS = "WHERE EXISTS (SELECT 1 FROM public.payment_integrity_current c WHERE c.donation_id = p.id)"
_SELECT_ROWS = "        SELECT p.id, p.streamer_id, p.provider, x.reason, x.amount, p.currency, x.ref, x.since\n"
_EV_BRANCHES = _ROWS_OLD[_ROWS_OLD.index("            SELECT CASE WHEN e.phase = 'retrieval'"):
                         _ROWS_OLD.index("            SELECT 'accounting_hold'")]
BLOCK_ROWS_SQL = _once(_ROWS_OLD, _EV_BRANCHES, "")
BLOCK_ROWS_SQL = _once(BLOCK_ROWS_SQL, "p.captured - r.applied_reversed_paise, 0), NULL, r.evaluated_at",
                       "p.captured - r.applied_reversed_paise, 0), NULL::text, r.evaluated_at")
BLOCK_ROWS_SQL = _once(BLOCK_ROWS_SQL, _PENDING_HAS,
                       "WHERE p.id IN (SELECT c.donation_id FROM public.payment_integrity_current c)")
BLOCK_ROWS_SQL = _once(BLOCK_ROWS_SQL, _SELECT_ROWS, f"""\
        SELECT p.id, p.streamer_id, p.provider,
               CASE WHEN e.phase = 'retrieval' THEN 'inquiry_open'
                    WHEN e.phase IN ('pre_arbitration', 'arbitration') THEN 'chargeback_appeal'
                    ELSE 'chargeback_open' END,
               CASE WHEN e.phase = 'retrieval' THEN 0::bigint ELSE p.captured END, p.currency, e.provider_ref,
               e.received_at
        FROM ev e JOIN paid p ON p.id = e.donation_id
        WHERE e.kind = 'dispute' AND e.status IN ('open', 'under_review', 'action_required')
        UNION ALL
        SELECT p.id, p.streamer_id, p.provider, 'refund_pending',
               LEAST(coalesce(e.amount_paise, p.captured), p.captured), p.currency, e.provider_ref, e.received_at
        FROM ev e JOIN paid p ON p.id = e.donation_id
        WHERE e.kind = 'refund' AND e.status = 'pending'
        UNION ALL
{_SELECT_ROWS}""")
# the donation's own provider_refs first: OFFSET 0 keeps the provider_ref filter inside, where it reaches the events
FP_SQL = _once(_FP_OLD, "FROM public.payment_integrity_current c WHERE c.donation_id = p_donation", """\
FROM (SELECT DISTINCT e.provider_ref FROM public.payment_integrity_events e
                          WHERE e.donation_id = p_donation) r
                   JOIN LATERAL (SELECT * FROM public.payment_integrity_current v
                                  WHERE v.provider_ref = r.provider_ref OFFSET 0) c ON true
                   WHERE c.donation_id = p_donation""")
BLOCKS_OF_SQL = f"""
    CREATE FUNCTION public.payout_blocks_of(p_streamers uuid[], p_as_of timestamptz)
    RETURNS TABLE (o_streamer uuid, o_scope text, o_donation_id uuid, o_reason text, o_since timestamptz, o_detail text)
    LANGUAGE plpgsql STABLE {SEC} SET jit = off AS $$
    BEGIN
        IF p_streamers IS NULL OR array_position(p_streamers, NULL) IS NOT NULL OR p_as_of IS NULL THEN
            RAISE EXCEPTION 'payout_blocks_of: creators and an as-of time are required'
                USING ERRCODE = 'invalid_parameter_value';
        END IF;
        RETURN QUERY
        WITH g AS MATERIALIZED (SELECT y.* FROM public.payment_payout_gate() y),
        s AS (SELECT DISTINCT u.id FROM unnest(p_streamers) AS u(id))
        -- no provider's gate is open: one row without a creator
        SELECT NULL::uuid, 'platform'::text, NULL::uuid, 'gate_closed'::text, now(), NULL::text
        WHERE NOT EXISTS (SELECT 1 FROM g WHERE g.ok)
        UNION ALL
        -- from here on 0122's text, for every creator of the list
        SELECT s.id, 'creator'::text, NULL::uuid, 'gate_closed'::text, g.as_of,
               pg_catalog.left(g.provider || ': ' || pg_catalog.array_to_string(g.reasons, ','), 200)
        FROM g CROSS JOIN s
        WHERE NOT g.ok
          AND EXISTS (SELECT 1 FROM public.donations d WHERE d.streamer_id = s.id
                        AND d.payment_provider::text = g.provider AND d.created_at <= p_as_of AND {_RECONCILER._M84.V2_PAID})
        UNION ALL
        SELECT s.id, 'creator'::text, h.o_donation_id, 'fx_unreconciled'::text, h.o_since, h.o_detail
        FROM s CROSS JOIN LATERAL public.ledger_fx_account_holds(s.id) h
        UNION ALL
        SELECT b.streamer_id, 'donation'::text, b.donation_id, b.reason, b.since,
               pg_catalog.left(b.provider || ' ' || coalesce(b.provider_ref, '-') || ' at risk '
                               || b.amount_at_risk_paise::text || ' ' || b.currency, 200)
        FROM public.payment_payout_block_rows() b JOIN s ON s.id = b.streamer_id JOIN public.donations d ON d.id = b.donation_id
        WHERE d.created_at <= p_as_of;
    END $$
"""
IN_FORCE_SQL = f"""
    CREATE OR REPLACE FUNCTION public.payout_blocks_in_force(p_streamer uuid, p_as_of timestamp with time zone)
    RETURNS TABLE (scope text, donation_id uuid, reason text, since timestamp with time zone, detail text)
    LANGUAGE plpgsql STABLE {SEC} AS $$
    BEGIN
        IF p_streamer IS NULL OR p_as_of IS NULL THEN
            RAISE EXCEPTION 'payout_blocks_in_force: a streamer and an as-of time are required'
                USING ERRCODE = 'invalid_parameter_value';
        END IF;
        RETURN QUERY SELECT f.o_scope, f.o_donation_id, f.o_reason, f.o_since, f.o_detail
        FROM public.payout_blocks_of(ARRAY[p_streamer], p_as_of) f WHERE f.o_streamer IS NOT NULL;
    END $$
"""
# the close: the same read answers for the gate and for every line
CLOSE_SQL = _once(CLOSE_SQL, "        v_batch bigint;\n", "        v_batch bigint;\n        v_blocks jsonb;\n")
CLOSE_SQL = _once(CLOSE_SQL, "        IF NOT EXISTS (SELECT 1 FROM public.payment_payout_gate() g WHERE g.ok) THEN\n", """\
        SELECT jsonb_agg(jsonb_build_object('creator', f.o_streamer, 'scope', f.o_scope, 'reason', f.o_reason)) INTO v_blocks
        FROM public.payout_blocks_of(ARRAY(SELECT p.streamer_id FROM public.ledger_payout_instructions p
                                           WHERE p.as_of = p_as_of AND p.outcome = 'instructed'), now()) f;
        IF v_blocks @> '[{"scope": "platform"}]' THEN
""")
CLOSE_SQL = _once(CLOSE_SQL, "            CROSS JOIN LATERAL (SELECT count(*) AS n,", "            LEFT JOIN (SELECT i.creator, count(*) AS n,")
CLOSE_SQL = _once(CLOSE_SQL, "FROM public.payout_blocks_in_force(p.streamer_id, now()) i) k",
                  "FROM jsonb_to_recordset(v_blocks) AS i(creator uuid, reason text)\n"
                  "                       GROUP BY i.creator) k ON k.creator = p.streamer_id")

# also asked before the same file is handed out again (0097)
PAYMENT_BLOCK_SQL = _once(_replace_fn(_EXPORT.BLOCK_SQL), "DECLARE v text;", "DECLARE v_closed boolean; v_gate boolean; v_n bigint;")
PAYMENT_BLOCK_SQL = _once(PAYMENT_BLOCK_SQL, "        IF NOT EXISTS (SELECT 1 FROM public.payment_payout_gate() g WHERE g.ok) THEN\n", """\
        SELECT COALESCE(bool_or(f.o_scope = 'platform'), false),
               COALESCE(bool_or(f.o_scope <> 'platform' AND f.o_reason = 'gate_closed'), false),
               count(*) FILTER (WHERE f.o_scope <> 'platform')
            INTO v_closed, v_gate, v_n
            FROM public.payout_blocks_of(ARRAY(SELECT l.streamer_id FROM public.ledger_payout_batch_lines l
                                               WHERE l.batch_id = p_batch AND l.excluded_reason IS NULL), now()) f;
        IF v_closed THEN
""")
_PER_CREATOR = PAYMENT_BLOCK_SQL[PAYMENT_BLOCK_SQL.index("        -- shortcut: one call per creator line"):]
PAYMENT_BLOCK_SQL = _once(PAYMENT_BLOCK_SQL, _PER_CREATOR, f"""\
        IF EXISTS (SELECT 1 FROM public.ledger_payout_batch_lines l
                   WHERE l.batch_id = p_batch AND l.excluded_reason IS NULL
                     AND EXISTS (SELECT 1 FROM public.ledger_payout_instruction_voids v
                                 WHERE v.instruction_id = l.instruction_id)) THEN
            RETURN 'instruction_voided';  -- one voided line stops the whole file
        END IF;
        RETURN CASE WHEN v_gate THEN 'payout_gate_closed' WHEN v_n > 0 THEN 'payout_block' END;
    END $$
""")
# for the batch reads and the manifest, which stay readable
STOPPED_SQL = f"""
    CREATE FUNCTION {STOPPED.replace("(bigint)", "(p_batch bigint)")} RETURNS boolean LANGUAGE sql STABLE {SEC} AS $$
        SELECT EXISTS (SELECT 1 FROM public.ledger_payout_batch_lines l
                       JOIN public.ledger_payout_instruction_voids v ON v.instruction_id = l.instruction_id
                       WHERE l.batch_id = p_batch AND l.excluded_reason IS NULL)
    $$
"""
# a line that was already voided by hand must not keep the batch from being rejected or from expiring
_LINES_VOIDED = "FROM public.ledger_payout_batch_lines l WHERE l.batch_id = p_batch AND l.excluded_reason IS NULL;"
REJECT_SQL = _once(_replace_fn(_EXPORT.REJECT_SQL), _LINES_VOIDED,
                   _LINES_VOIDED[:-1] + "\n            ON CONFLICT (instruction_id) DO NOTHING;")
PREPARE_SQL = _once(PREPARE_SQL, "                WHERE l.batch_id = v_stale.id AND l.excluded_reason IS NULL;",
                    "                WHERE l.batch_id = v_stale.id AND l.excluded_reason IS NULL\n"
                    "                ON CONFLICT (instruction_id) DO NOTHING;")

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
        p_review_on date, p_evidence_ref text, p_evidence_sha256 text, p_recorded_at timestamptz)
    RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_last {RESERVES}; v_result text; v_grant uuid; v_actor uuid; v_no bigint; v_sha text; v_id bigint;
    BEGIN
        IF (p_streamer IS NOT NULL AND p_kind IN ('amount', 'rate') AND p_step IN ('imposed', 'changed', 'released')
            AND {_text("p_reason", 10, 500)} AND {_text("p_evidence_ref", 1, 500)}
            AND p_evidence_sha256 ~ '^[0-9a-f]{{64}}$'
            AND CASE WHEN p_step = 'released'
                     THEN num_nonnulls(p_amount_inr_paise, p_rate_bp, p_creator_text, p_release_condition, p_review_on) = 0
                     ELSE {_text("p_creator_text", 10, 500)} AND {_text("p_release_condition", 10, 500)}
                          AND p_review_on >= CASE WHEN p_recorded_at IS NULL THEN {TODAY}
                                                  ELSE (p_recorded_at AT TIME ZONE 'UTC')::date END
                          AND CASE p_kind WHEN 'amount' THEN p_rate_bp IS NULL AND p_amount_inr_paise BETWEEN 1 AND {MAX_PAISE}
                                          ELSE p_amount_inr_paise IS NULL AND p_rate_bp BETWEEN 1 AND 10000 END
                END) IS NOT TRUE THEN
            RETURN jsonb_build_object('result', 'bad_request');
        END IF;
        PERFORM public.ledger_payout_lock();  -- READ COMMITTED only; every payout action and every other step waits
        IF NOT EXISTS (SELECT 1 FROM public.streamers t WHERE t.id = p_streamer) THEN
            RETURN jsonb_build_object('result', 'not_found');
        ELSIF p_recorded_at IS NOT NULL AND {CONFIRMED} THEN
            RETURN jsonb_build_object('result', 'already_confirmed');  -- an earlier time only before the confirmation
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
        ELSIF p_recorded_at > clock_timestamp() OR p_recorded_at <= v_last.recorded_at THEN
            RETURN jsonb_build_object('result', 'time_mismatch');
        END IF;
{_GRANT.format(f'''
            '{RESERVE_ACTION}', 'creator-reserve:' || p_streamer,
            jsonb_build_object('kind', p_kind, 'step', p_step, 'previous', p_previous, 'amount_inr_paise', p_amount_inr_paise,
                'rate_bp', p_rate_bp, 'reason', p_reason, 'creator_text', p_creator_text,
                'release_condition', p_release_condition, 'review_on', to_char(p_review_on, 'YYYY-MM-DD'),
                'evidence_ref', p_evidence_ref, 'evidence_sha256', p_evidence_sha256,
                'recorded_at', {_utc("p_recorded_at")} || 'Z'),
            'ledger_creator_reserve_events.record\'''')}\
        SELECT e.entry_no, {RESERVE_SHA} INTO v_no, v_sha FROM {RESERVES} e ORDER BY e.entry_no DESC LIMIT 1;
        INSERT INTO {RESERVES} (entry_no, previous_sha256, streamer_id, kind, step, previous_id, amount_inr_paise, rate_bp,
                                reason, creator_text, release_condition, review_on, evidence_ref, evidence_sha256,
                                actor_user_id, grant_id, recorded_at)
            VALUES (COALESCE(v_no, 0) + 1, v_sha, p_streamer, p_kind, p_step, p_previous, p_amount_inr_paise, p_rate_bp,
                    p_reason, p_creator_text, p_release_condition, p_review_on, p_evidence_ref, p_evidence_sha256,
                    v_actor, v_grant, COALESCE(p_recorded_at, clock_timestamp()))  -- after the lock: what has arrived is old
            RETURNING id INTO v_id;
        RETURN jsonb_build_object('result', 'recorded', 'id', v_id,
                                  'exported_batches', public.ledger_creator_exported_batches(p_streamer, now()));
    END $$
"""

ADJUST_SQL = f"""
    CREATE FUNCTION public.ledger_shadow_adjustment_record(p_streamer uuid, p_kind text, p_amount_inr_paise bigint,
        p_reason text, p_evidence_ref text, p_evidence_sha256 text, p_follows bigint, p_undoes bigint,
        p_recorded_at timestamptz, p_covers text, p_resolves bigint)
    RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_result text; v_grant uuid; v_actor uuid; v_no bigint; v_sha text; v_id bigint; v_same bigint[]; f record;
            v_left bigint; v_covers jsonb; v_held uuid[]; v_mark bigint; w record; v_round integer := 0;
    BEGIN
{_OWNER._isolation_guard("ledger_shadow_adjustment_record")}\
        IF (p_streamer IS NOT NULL AND p_kind IN ('adjustment', 'fee_waiver', 'write_off', 'write_off_left')
            AND p_amount_inr_paise BETWEEN -{MAX_PAISE} AND {MAX_PAISE} AND p_amount_inr_paise <> 0
            AND (p_kind = 'adjustment' OR p_amount_inr_paise > 0)
            AND (p_undoes IS NULL OR (p_kind = 'adjustment' AND p_amount_inr_paise > 0))
            -- a decision on a write-off: a deduction, or an amount that is left; the second always names the write-off
            AND CASE WHEN p_resolves IS NULL THEN p_kind <> 'write_off_left'
                     ELSE p_undoes IS NULL AND (p_kind = 'write_off_left' OR (p_kind = 'adjustment' AND p_amount_inr_paise < 0)) END
            -- only a write-off entered again names its debts; every other one gets them from the calculation
            AND (p_covers IS NOT NULL) = (p_kind = 'write_off' AND p_recorded_at IS NOT NULL)
            AND {_text("p_reason", 10, 500)} AND {_text("p_evidence_ref", 1, 500)}
            AND p_evidence_sha256 ~ '^[0-9a-f]{{64}}$') IS NOT TRUE THEN
            RETURN jsonb_build_object('result', 'bad_request');
        END IF;
        IF p_covers IS NOT NULL THEN  -- as the register holds them: {{"debts": [{{kind, id, amount}}], "held_back": [id]}}
            BEGIN
                SELECT jsonb_agg(jsonb_build_object('kind', d.kind, 'id', d.id, 'amount', d.amount)),
                       ARRAY(SELECT b.id::uuid FROM jsonb_array_elements_text(p_covers::jsonb -> 'held_back') AS b(id))
                    INTO STRICT v_covers, v_held
                    FROM jsonb_to_recordset(p_covers::jsonb -> 'debts') AS d(kind text, id text, amount bigint)
                    HAVING bool_and(COALESCE(d.kind IN ('donation', 'adjustment') AND d.id IS NOT NULL AND d.amount > 0, false))
                       AND count(DISTINCT (d.kind, d.id)) = count(*) AND sum(d.amount) = p_amount_inr_paise;
            EXCEPTION WHEN data_exception OR no_data_found THEN
                RETURN jsonb_build_object('result', 'bad_request');
            END;
        END IF;
        PERFORM {ADJUST_LOCK};  -- numbers and evidence are judged over all creators
        PERFORM pg_advisory_xact_lock({_PAYOUT.LOCK_SPACE}, hashtext(p_streamer::text));  -- as the payout calculation
        IF NOT EXISTS (SELECT 1 FROM public.streamers t WHERE t.id = p_streamer) THEN
            RETURN jsonb_build_object('result', 'not_found');
        ELSIF p_recorded_at IS NOT NULL AND {CONFIRMED} THEN
            RETURN jsonb_build_object('result', 'already_confirmed');  -- an earlier time only before the confirmation
        ELSIF p_recorded_at > clock_timestamp() THEN
            RETURN jsonb_build_object('result', 'time_mismatch');
        END IF;
        SELECT max(j.id) INTO v_id FROM {ADJUSTMENTS} j
        WHERE j.streamer_id = p_streamer AND j.kind = p_kind
          AND COALESCE(j.left_inr_paise, j.amount_inr_paise) = p_amount_inr_paise AND j.resolves_id IS NOT DISTINCT FROM p_resolves
          AND j.reason = p_reason AND j.evidence_ref = p_evidence_ref AND j.evidence_sha256 = p_evidence_sha256
          AND j.follows_id IS NOT DISTINCT FROM p_follows AND j.undoes_id IS NOT DISTINCT FROM p_undoes
          AND (p_recorded_at IS NULL OR j.recorded_at = p_recorded_at);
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
        IF p_undoes IS NOT NULL THEN
            -- all credits for one deduction and all write-offs of it together are never above it
            SELECT -j.amount_inr_paise - COALESCE((SELECT sum(c.amount_inr_paise) FROM {ADJUSTMENTS} c WHERE c.undoes_id = j.id), 0)
                   - COALESCE((SELECT sum(d.amount) FROM {ADJUSTMENTS} o
                               CROSS JOIN LATERAL jsonb_to_recordset(o.covers) AS d(kind text, id text, amount bigint)
                               WHERE o.streamer_id = p_streamer AND d.kind = 'adjustment' AND d.id = j.id::text), 0)
                INTO v_left FROM {ADJUSTMENTS} j
                WHERE j.id = p_undoes AND j.streamer_id = p_streamer AND j.kind = 'adjustment' AND j.amount_inr_paise < 0
                  AND j.recorded_at < COALESCE(p_recorded_at, 'infinity');
            IF v_left IS NULL THEN
                RETURN jsonb_build_object('result', 'deduction_mismatch');
            ELSIF p_amount_inr_paise > v_left THEN
                RETURN jsonb_build_object('result', 'above_deduction', 'left_inr_paise', v_left);
            END IF;
        ELSIF p_kind = 'fee_waiver' THEN
            SELECT * INTO f FROM public.ledger_payout_figures(p_streamer, clock_timestamp());
            IF f.o_waived + p_amount_inr_paise > f.o_retained_platform THEN
                RETURN jsonb_build_object('result', 'above_platform_share');  -- never below the commission
            END IF;
        ELSIF p_resolves IS NOT NULL THEN
            SELECT r.o_amount - r.o_deducted - r.o_left INTO v_left FROM {WRITE_OFFS.replace("(uuid)", "(p_streamer)")} r
                WHERE r.o_write_off_id = p_resolves AND r.o_recorded_at < COALESCE(p_recorded_at, 'infinity');
            IF v_left IS NULL THEN
                RETURN jsonb_build_object('result', 'write_off_mismatch');
            ELSIF p_recorded_at IS NOT NULL AND abs(p_amount_inr_paise) > v_left THEN  -- entered again: not measured, but capped
                RETURN jsonb_build_object('result', 'above_unresolved', 'unresolved_inr_paise', v_left);
            END IF;
        ELSIF EXISTS (SELECT 1 FROM jsonb_to_recordset(v_covers) AS d(kind text, id text)  -- a write-off entered again
                      WHERE d.kind = 'adjustment' AND NOT EXISTS (
                          SELECT 1 FROM {ADJUSTMENTS} j WHERE j.id::text = d.id AND j.streamer_id = p_streamer
                          AND j.kind = 'adjustment' AND j.amount_inr_paise < 0 AND j.recorded_at < p_recorded_at)) THEN
            RETURN jsonb_build_object('result', 'deduction_mismatch');  -- a deduction entered again has a new number
        END IF;
        IF p_recorded_at IS NULL AND (p_kind = 'write_off' OR p_resolves IS NOT NULL) THEN
            -- it rests on the calculation's own notes and checks, so it is refused whenever that one waits or stops
            IF NOT {CONFIRMED} THEN
                RETURN jsonb_build_object('result', 'restore_unconfirmed');
            ELSIF {OPEN_PAYOUT.replace("(uuid)", "(p_streamer)")} THEN
                RETURN jsonb_build_object('result', 'earlier_payout_open');
            END IF;
            v_result := {STOP.replace("(uuid)", "(p_streamer)")};
            IF v_result IS NOT NULL THEN
                RETURN jsonb_build_object('result', 'payouts_stopped', 'reason', v_result);
            END IF;
            LOOP
                PERFORM {RECORD.replace("(uuid)", "(p_streamer)")};
                WITH n AS MATERIALIZED (SELECT clock_timestamp() AS at),  -- one statement, one state
                b AS MATERIALIZED (SELECT n.at, public.ledger_not_counting(p_streamer, n.at) AS held FROM n),
                d AS (SELECT q.o_debt_kind AS kind, q.o_debt_id AS id, q.o_no AS no, q.o_owed - q.o_covered AS owed,
                             COALESCE(sum(q.o_owed - q.o_covered) OVER (ORDER BY q.o_no ROWS BETWEEN UNBOUNDED PRECEDING
                                                                        AND 1 PRECEDING), 0) AS older
                      FROM b CROSS JOIN LATERAL public.ledger_creator_debts(
                          p_streamer, b.at, b.held || {REJECTED.replace("(uuid)", "(p_streamer)")}, NULL, false, false) q
                      WHERE q.o_no IS NOT NULL),
                e AS (SELECT d.*, LEAST(d.owed, GREATEST(p_amount_inr_paise - d.older, 0)) AS part FROM d)
                SELECT {DEBT_PROBLEM.replace("(uuid)", "(p_streamer)")} AS problem,
                       {UNMARKED.replace("(uuid)", "(p_streamer)")} AS unmarked, b.held, g.o_max_fee_bp AS max_fee,
                       LEAST(GREATEST(-(g.o_balance + g.o_reserved), 0),  -- OD-L3: a real debt only, a reserve makes none
                             (SELECT COALESCE(sum(e.owed), 0) FROM e)) AS owed,
                       (SELECT jsonb_agg(jsonb_build_object('kind', e.kind, 'id', e.id, 'amount', e.part) ORDER BY e.no)
                        FROM e WHERE e.part > 0) AS covers,
                       (SELECT r.o_open FROM {WRITE_OFFS.replace("(uuid)", "(p_streamer)")} r
                        WHERE r.o_write_off_id = p_resolves) AS unresolved,
                       (SELECT r.o_write_off_id FROM {WRITE_OFFS.replace("(uuid)", "(p_streamer)")} r WHERE r.o_open > 0
                        ORDER BY r.o_recorded_at, r.o_write_off_id LIMIT 1) AS oldest
                    INTO w FROM b CROSS JOIN LATERAL public.ledger_payout_figures(p_streamer, b.at) g;
                EXIT WHEN NOT w.unmarked;
                v_round := v_round + 1;
                IF v_round > 20 THEN
                    RAISE EXCEPTION 'the facts of this creator keep changing';
                END IF;
            END LOOP;
            v_result := COALESCE(CASE WHEN w.max_fee > 1100 THEN 'fee_above_ceiling' END,
                                 CASE WHEN p_resolves IS NULL OR w.problem <> 'written_off_too_much' THEN w.problem END);
            IF v_result IS NOT NULL THEN
                RETURN jsonb_build_object('result', 'payouts_stopped', 'reason', v_result);
            ELSIF p_resolves IS NULL THEN
                IF p_amount_inr_paise > w.owed THEN
                    RETURN jsonb_build_object('result', 'above_outstanding');
                END IF;
                v_covers := w.covers;
                v_held := w.held;
            ELSIF w.unresolved > 0 AND w.oldest <> p_resolves THEN  -- a deduction there changes what is too much here
                RETURN jsonb_build_object('result', 'earlier_write_off_first', 'id', w.oldest);
            ELSIF abs(p_amount_inr_paise) > w.unresolved THEN
                RETURN jsonb_build_object('result', 'above_unresolved', 'unresolved_inr_paise', w.unresolved);
            END IF;
        END IF;
        IF p_kind = 'write_off' THEN
            SELECT COALESCE(max(m.mark_no), 0) INTO v_mark FROM {MARKS} m WHERE m.streamer_id = p_streamer;
        END IF;
{_GRANT.format(f'''
            '{ADJUST_ACTION}', 'creator-adjustment:' || p_streamer,
            jsonb_build_object('kind', p_kind, 'amount_inr_paise', p_amount_inr_paise, 'currency', 'INR', 'reason', p_reason,
                'evidence_ref', p_evidence_ref, 'evidence_sha256', p_evidence_sha256, 'follows', p_follows,
                'undoes', p_undoes, 'resolves', p_resolves, 'recorded_at', {_utc("p_recorded_at")} || 'Z',
                'covers_sha256', encode(sha256(convert_to(p_covers, 'UTF8')), 'hex')),
            'ledger_adjustments.record\'''')}\
        SELECT e.entry_no, {ADJUST_SHA} INTO v_no, v_sha FROM {ADJUSTMENTS} e WHERE e.entry_no IS NOT NULL
        ORDER BY e.entry_no DESC LIMIT 1;
        INSERT INTO {ADJUSTMENTS} (streamer_id, kind, amount_inr_paise, reason, evidence_ref, evidence_sha256, actor_user_id,
                                   actor_email, approval_ref, follows_id, grant_id, entry_no, previous_sha256, undoes_id,
                                   covers, held_back, seen_mark, resolves_id, left_inr_paise, recorded_at)
            SELECT p_streamer, p_kind, CASE WHEN p_kind = 'write_off_left' THEN 0 ELSE p_amount_inr_paise END, p_reason,
                   p_evidence_ref, p_evidence_sha256, v_actor,
                   u.email::text, CASE WHEN p_kind = 'write_off' THEN 'passkey ' || v_grant END, p_follows, v_grant,
                   COALESCE(v_no, 0) + 1, v_sha, p_undoes, v_covers, v_held, v_mark, p_resolves,
                   CASE WHEN p_kind = 'write_off_left' THEN p_amount_inr_paise END,
                   COALESCE(p_recorded_at, clock_timestamp())  -- after what it was measured with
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
# one creator's money now, or with another fixed amount
SUMMARY_SQL = f"""
    CREATE FUNCTION {SUMMARY.replace("(uuid, bigint)", "(p_streamer uuid, p_amount bigint)")} RETURNS jsonb
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        SELECT jsonb_build_object(
            'held_by_amount_inr_paise', COALESCE(max(s.o_by_amount), 0),
            'held_by_creator_rate_inr_paise', LEAST(COALESCE(sum(s.o_creator_rate), 0), COALESCE(max(s.o_by_rates), 0)
                - LEAST(COALESCE(sum(s.o_provider_rate), 0), COALESCE(max(s.o_by_rates), 0))),
            'held_by_provider_rate_inr_paise', LEAST(COALESCE(sum(s.o_provider_rate), 0), COALESCE(max(s.o_by_rates), 0)),
            'payable_inr_paise', GREATEST(COALESCE(max(s.o_free - s.o_by_rates - s.o_by_amount), 0), 0),
            'owed_inr_paise', GREATEST(-COALESCE(max(s.o_free), 0), 0))
        FROM public.ledger_payout_shares(p_streamer, clock_timestamp(), NULL, p_amount) s
    $$
"""
# why a fixed amount holds less than it says: every loss since it was set, what came back, and what is below 0 now
_WHY = f"""jsonb_build_object(
                'changes', COALESCE((SELECT jsonb_agg(c.item ORDER BY c.o_at DESC, c.o_id DESC) FROM (
                    SELECT f.o_at, f.o_id, jsonb_build_object('at', f.o_at, 'item_kind', f.o_item_kind, 'item_id', f.o_item_id,
                               'amount_inr_paise', f.o_amount,
                               'what', CASE WHEN f.o_kind = 'moderation' THEN CASE WHEN f.o_rejected THEN 'rejected'
                                                                                   ELSE 'approved_again' END
                                            WHEN f.o_kind = 'booking' THEN CASE WHEN f.o_amount < 0 THEN 'lost' ELSE 'came_back' END
                                            WHEN f.o_amount < 0 THEN 'deduction' WHEN j.kind = 'write_off' THEN 'write_off'
                                            ELSE 'credit_for_a_deduction' END) AS item
                    FROM public.ledger_creator_facts(p_streamer) f
                    LEFT JOIN {ADJUSTMENTS} j ON f.o_kind = 'adjustment' AND j.id::text = f.o_id
                    WHERE f.o_at > (SELECT max(r.recorded_at) FROM {RESERVES} r WHERE r.streamer_id = p_streamer
                                    AND r.kind = 'amount' AND r.step = 'imposed')
                      AND (f.o_amount < 0 OR f.o_kind = 'moderation' OR j.kind = 'write_off' OR j.undoes_id IS NOT NULL
                           OR CASE WHEN f.o_kind = 'booking' THEN EXISTS (  -- not the first booking of a donation
                               SELECT 1 FROM public.ledger_entries e WHERE e.donation_id = f.o_item_id::uuid
                               AND e.component = 'creator' AND e.id < f.o_id::bigint) ELSE false END)
                    ORDER BY f.o_at DESC, f.o_id DESC LIMIT 200) c), '[]'::jsonb),
                'below_zero', COALESCE((SELECT jsonb_agg(jsonb_build_object('item_kind', s.o_item_kind, 'item_id', s.o_item_id,
                               'amount_inr_paise', s.o_counted - s.o_settled, 'withheld_now', s.o_withheld)
                               ORDER BY s.o_item_kind, s.o_item_id)
                    FROM public.ledger_payout_shares(p_streamer, clock_timestamp(), NULL, NULL) s
                    WHERE s.o_counted < s.o_settled), '[]'::jsonb))"""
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
                ORDER BY h.entry_no DESC LIMIT p_limit OFFSET p_offset) p),
            -- of the one creator asked for
            'now', CASE WHEN p_streamer IS NOT NULL THEN public.ledger_creator_money(p_streamer, NULL) END,
            'amount_explained', CASE WHEN p_streamer IS NOT NULL THEN {_WHY} END)""")
PREVIEW_SQL = _admin_read("ledger_creator_reserve_preview", ", p_streamer uuid, p_amount bigint", f"""\
        IF (p_amount BETWEEN 1 AND {MAX_PAISE}) IS NOT TRUE THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::jsonb; RETURN;
        ELSIF NOT EXISTS (SELECT 1 FROM public.streamers s WHERE s.id = p_streamer) THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::jsonb; RETURN;
        END IF;
""", """jsonb_build_object('now', public.ledger_creator_money(p_streamer, NULL),
                                           'then', public.ledger_creator_money(p_streamer, p_amount))""")
# the notes and what is owed now stand apart: the second comes from the balance, never from the notes
REINSTATEMENTS_LIST_SQL = _admin_read("ledger_creator_reinstatements_list", _PAGE, _PAGE_CHECKS, f"""jsonb_build_object(
            'total', (SELECT count(*) FROM {NOTES} n WHERE p_streamer IS NULL OR n.streamer_id = p_streamer),
            'notes', COALESCE((SELECT jsonb_agg(p.item ORDER BY p.id DESC) FROM (
                SELECT n.id, jsonb_build_object('id', n.id, 'streamer_id', n.streamer_id, 'event_kind', n.event_kind,
                           'event_id', n.event_id, 'occurred_at', m.occurred_at, 'rejection_id', n.rejection_id,
                           'donation_id', n.donation_id, 'debt_kind', n.debt_kind, 'debt_id', n.debt_id,
                           'amount_inr_paise', n.amount_inr_paise, 'recorded_at', n.recorded_at) AS item
                FROM {NOTES} n JOIN {MARKS} m ON m.event_kind = n.event_kind AND m.event_id = n.event_id
                WHERE p_streamer IS NULL OR n.streamer_id = p_streamer
                ORDER BY n.id DESC LIMIT p_limit OFFSET p_offset) p), '[]'::jsonb),
            'owed_now_inr_paise', CASE WHEN p_streamer IS NOT NULL
                THEN public.ledger_creator_money(p_streamer, NULL) -> 'owed_inr_paise' END,
            -- rejected after a payout: what was paid of it, and what was not and is not booked anywhere
            'rejected_after_payout', CASE WHEN p_streamer IS NOT NULL THEN COALESCE((
                SELECT jsonb_agg(jsonb_build_object('donation_id', s.o_item_id, 'paid_inr_paise', s.o_settled,
                                                    'not_paid_inr_paise', GREATEST(s.o_worth - s.o_settled, 0)) ORDER BY s.o_item_id)
                FROM public.ledger_payout_shares(p_streamer, clock_timestamp(), NULL, NULL) s
                WHERE s.o_item_kind = 'donation' AND s.o_settled > 0 AND s.o_item_id = ANY (
                    {REJECTED.replace("(uuid)", "(p_streamer)")}::text[])), '[]'::jsonb) END)""")
# more was decided on a write-off than is too much by today's facts, for example after a rejection
DECIDED_ABOVE = "GREATEST(r.o_deducted + r.o_left - r.o_too_much, 0)"
ADJUSTMENTS_LIST_SQL = _admin_read("ledger_creator_adjustments_list", _PAGE, _PAGE_CHECKS, f"""jsonb_build_object(
            'total', (SELECT count(*) FROM {ADJUSTMENTS} j WHERE p_streamer IS NULL OR j.streamer_id = p_streamer),
            'adjustments', COALESCE((SELECT jsonb_agg(p.item ORDER BY p.id DESC) FROM (
                SELECT j.id, jsonb_build_object('id', j.id, 'streamer_id', j.streamer_id, 'kind', j.kind,
                           'amount_inr_paise', j.amount_inr_paise, 'currency', j.currency, 'reason', j.reason,
                           'evidence_ref', j.evidence_ref, 'evidence_sha256', j.evidence_sha256, 'follows_id', j.follows_id,
                           'undoes_id', j.undoes_id, 'resolves_id', j.resolves_id,
                           -- apart from every amount: it moves no money and is never added up
                           'left_with_creator', CASE WHEN j.kind = 'write_off_left' THEN jsonb_build_object(
                               'write_off_id', j.resolves_id, 'inr_paise', j.left_inr_paise, 'reason', j.reason) END,
                           'covers', j.covers, 'held_back', j.held_back,
                           'entered_at', j.entered_at,
                           'actor_user_id', j.actor_user_id, 'with_passkey', j.grant_id IS NOT NULL,
                           'recorded_at', j.recorded_at) AS item
                FROM {ADJUSTMENTS} j WHERE p_streamer IS NULL OR j.streamer_id = p_streamer
                ORDER BY j.id DESC LIMIT p_limit OFFSET p_offset) p), '[]'::jsonb),
            -- the oldest first, as they are decided
            'written_off_too_much', CASE WHEN p_streamer IS NOT NULL THEN COALESCE((
                SELECT jsonb_agg(jsonb_build_object('write_off_id', r.o_write_off_id, 'amount_inr_paise', r.o_amount,
                           'too_much_inr_paise', r.o_too_much, 'deducted_inr_paise', r.o_deducted, 'left_inr_paise', r.o_left,
                           'unresolved_inr_paise', r.o_open, 'decided_above_inr_paise', {DECIDED_ABOVE})
                           ORDER BY r.o_recorded_at, r.o_write_off_id)
                FROM {WRITE_OFFS.replace("(uuid)", "(p_streamer)")} r
                WHERE r.o_too_much + r.o_deducted + r.o_left > 0), '[]'::jsonb) END)""")
RESTORE_STATE_SQL = _admin_read("ledger_payout_restore_state", "", "", f"""(SELECT jsonb_build_object(
            'confirmed', {CONFIRMED}, 'database', {IDENTITY_SHA}, 'intact', t.o_intact, 'fingerprint_sha256', t.o_fingerprint,
            'reserve_steps', t.o_reserve_steps, 'adjustments', t.o_adjustments, 'exports', t.o_exports,
            'exported_voids', t.o_exported_voids,
            -- shown to the owner before the confirmation, and no reason to refuse it
            'decided_above', COALESCE((
                SELECT jsonb_agg(jsonb_build_object('streamer_id', c.streamer_id, 'write_off_id', r.o_write_off_id,
                           'too_much_inr_paise', r.o_too_much, 'deducted_inr_paise', r.o_deducted, 'left_inr_paise', r.o_left,
                           'decided_above_inr_paise', {DECIDED_ABOVE}) ORDER BY r.o_write_off_id)
                FROM (SELECT DISTINCT j.streamer_id FROM {ADJUSTMENTS} j WHERE j.resolves_id IS NOT NULL) c
                CROSS JOIN LATERAL {WRITE_OFFS.replace("(uuid)", "(c.streamer_id)")} r
                WHERE {DECIDED_ABOVE} > 0), '[]'::jsonb),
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
HISTORY_SQL = _once(_HISTORY.CLOSED_SQL, "\n    $$\n",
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

# The history reader holds CREATE for a few statements only (_new_history); asked at the end of both directions.
CREATE_GONE_SQL = f"""
    DO $$
    BEGIN
        IF has_schema_privilege('{_HISTORY.READER}', 'public', 'CREATE') THEN
            RAISE EXCEPTION '{revision} stopped: {_HISTORY.READER} still holds CREATE on the schema public';
        END IF;
    END $$
"""


def _excluded_check(reasons) -> None:
    name = "ledger_payout_batch_lines_excluded_reason_check"
    op.execute(f"ALTER TABLE public.ledger_payout_batch_lines DROP CONSTRAINT {name}, "
               f"ADD CONSTRAINT {name} CHECK (excluded_reason IN ({_q(reasons)}))")


def _blocks_check(reasons) -> None:
    name = "ledger_payout_instructions_block_reason_check"
    op.execute(f"ALTER TABLE public.ledger_payout_instructions DROP CONSTRAINT {name}, "
               f"ADD CONSTRAINT {name} CHECK (block_reason IN ({_q(reasons)}))")


def _new_history(sql: str) -> None:
    """0114's own steps with another body. Dropped first: replacing a function asks for EXECUTE, which 0114 took from its
    owner too. No CASCADE, so anything that depends on it stops this. CREATE lasts for these statements only."""
    op.execute(f"GRANT CREATE ON SCHEMA public TO {_HISTORY.READER}")
    op.execute(f"SET LOCAL ROLE {_HISTORY.READER}")
    op.execute(f"DROP FUNCTION {_HISTORY.CLOSED}")
    op.execute(sql)
    op.execute(f"REVOKE ALL ON FUNCTION {_HISTORY.CLOSED} FROM {_HISTORY.EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {_HISTORY.CLOSED} TO {APP}")
    op.execute("SET LOCAL ROLE hyperchat_owner")  # what env.py set; never RESET (that is the migrator)
    op.execute(f"REVOKE CREATE ON SCHEMA public FROM {_HISTORY.READER}")


def _kinds_check(left: bool) -> None:
    """0075's two CHECKs, and with `left` the kind that moves no money."""
    kinds = ("adjustment", "fee_waiver", "write_off", *(("write_off_left",) if left else ()))
    zero = "WHEN 'write_off_left' THEN amount_inr_paise = 0 " if left else ""
    op.execute(f"ALTER TABLE {ADJUSTMENTS} DROP CONSTRAINT ledger_adjustments_kind_check, "
               f"ADD CONSTRAINT ledger_adjustments_kind_check CHECK (kind IN ({_q(kinds)})), "
               "DROP CONSTRAINT ledger_adjustments_sign, ADD CONSTRAINT ledger_adjustments_sign CHECK (CASE kind "
               f"WHEN 'adjustment' THEN amount_inr_paise <> 0 {zero}ELSE amount_inr_paise > 0 END)")


def _action_check(actions, valid: bool = True) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    op.execute("ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check CHECK (action IN ("
               + _q(actions) + f")){'' if valid else ' NOT VALID'}")


def upgrade() -> None:
    op.execute(f"LOCK TABLE {', '.join(ALTERED)} IN ACCESS EXCLUSIVE MODE")
    op.execute(f"LOCK TABLE {', '.join(TRIGGERED)} IN SHARE ROW EXCLUSIVE MODE")  # nobody writes, everybody may read
    op.execute(f"""
        DO $$
        DECLARE v_open bigint; v_exported bigint;
        BEGIN
            SELECT count(*) FILTER (WHERE NOT q.exported), count(*) FILTER (WHERE q.exported) INTO v_open, v_exported
            FROM (SELECT {_EXPORTED.format("p")} AS exported FROM public.ledger_payout_instructions p
                  WHERE p.outcome = 'instructed' AND {_COUNTS.format("p")}) q;
            IF v_open + v_exported > 0 THEN
                RAISE EXCEPTION '{revision} refused: what a payout from before it settled per donation is not stored, and % not '
                                'voided (void these with the installed version first) and % exported (these count for good, a '
                                'void does not help: no installation while one exists) were found', v_open, v_exported;
            END IF;
        END $$
    """)
    _action_check(ACTIONS)
    _kinds_check(True)
    op.execute(TABLES_SQL)
    for table in NEW_TABLES:
        name = table.removeprefix("public.")
        op.execute(f"CREATE TRIGGER {name}_append_only BEFORE UPDATE OR DELETE ON {table} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {name}_append_only_truncate BEFORE TRUNCATE ON {table} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"REVOKE ALL ON {table} FROM {EVERYONE}")  # 0007's default privileges
        if table not in (SHARES, MARKS):  # these two have no number of their own
            op.execute(f"REVOKE ALL ON SEQUENCE {table}_id_seq FROM {EVERYONE}")
        op.execute(f"GRANT SELECT ON {table} TO {READER}")
    for table in FENCED:
        op.execute(f"CREATE TRIGGER {table.removeprefix('public.')}_payout_fence AFTER INSERT OR UPDATE OR DELETE "
                   f"OR TRUNCATE ON {table} FOR EACH STATEMENT EXECUTE FUNCTION public.payout_source_fence()")
    op.execute(f"DROP FUNCTION {_PAYOUT.ADJUST}")  # the form that took an administrator's id
    _blocks_check(BLOCKS)
    for sql in (STATE_SQL, ARRIVED_SQL, STEPS_SQL, PAID_SQL, SHARES_SQL, FIGURES_SQL, FACTS_SQL, REJECTED_SQL,
                NOT_COUNTING_SQL, DEBTS_SQL, DUE_SQL, MISSING_SQL, UNMARKED_SQL, RECORD_SQL, WRITE_OFFS_SQL,
                DEBT_PROBLEM_SQL,
                OPEN_PAYOUT_SQL, STOP_SQL, STOPPED_SQL, CONFIRMED_SQL, BLOCKS_OF_SQL,
                IN_FORCE_SQL, BUILD_SQL, PAYMENT_BLOCK_SQL, PROBLEM_SQL, REJECT_SQL,
                PREPARE_SQL, CLOSE_SQL, EXPORTED_WITH_SQL, RESERVE_SQL, ADJUST_SQL, GUARD_SQL, RESTORE_GUARD_SQL,
                CONFIRM_SQL, SUMMARY_SQL, RESERVES_LIST_SQL, PREVIEW_SQL, REINSTATEMENTS_LIST_SQL, ADJUSTMENTS_LIST_SQL,
                RESTORE_STATE_SQL, OWN_SQL, BLOCK_ROWS_SQL, FP_SQL):  # a replaced function keeps its owner and grants
        op.execute(sql)
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join((*OPEN, *READ_FNS, *CLOSED))} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(OPEN)} TO {APP}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(READ_FNS)} TO {READER}")
    for table in OWNER_TABLES:
        op.execute(f"CREATE TRIGGER {table.removeprefix('public.')}_owner_guard BEFORE INSERT ON {table} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_adjustments_guard()")
    for table in NEEDS_CONFIRMATION:  # sorts after 0123's _safeguard, whose answer comes first
        op.execute(f"CREATE TRIGGER {table.removeprefix('public.')}_unconfirmed BEFORE INSERT ON {table} "
                   f"FOR EACH ROW EXECUTE FUNCTION {RESTORE_GUARD}")
    _excluded_check(EXCLUDED)
    for table, columns in HISTORY_COLUMNS.items():
        op.execute(f"GRANT SELECT ({', '.join(columns)}) ON public.{table} TO {_HISTORY.READER}")
    _new_history(HISTORY_SQL)
    # last, so that the ledger's writers wait only for the build itself. No IF NOT EXISTS: this migration owns the index
    op.execute("CREATE INDEX ledger_entries_streamer_idx ON public.ledger_entries (streamer_id)")
    op.execute(SELF_CHECK_SQL)
    op.execute(CREATE_GONE_SQL)


def downgrade() -> None:
    tables = (*ALTERED, *TRIGGERED, "public.streamers", "public.payment_webhook_events", *NEW_TABLES, "public.ledger_entries")
    op.execute(f"LOCK TABLE {', '.join(tables)} IN ACCESS EXCLUSIVE MODE")
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {RESERVES}) OR EXISTS (SELECT 1 FROM {CONFIRMATIONS})
               OR EXISTS (SELECT 1 FROM {ADJUSTMENTS} WHERE grant_id IS NOT NULL)
               OR EXISTS (SELECT 1 FROM {SHARES}) OR EXISTS (SELECT 1 FROM {MARKS})
               OR EXISTS (SELECT 1 FROM public.ledger_payout_instructions WHERE calculated_at IS NOT NULL
                          OR block_reason IN ({_q(sorted(set(BLOCKS) - set(_PAYOUT.BLOCKS)))}))
               OR EXISTS (SELECT 1 FROM public.ledger_payout_batch_lines WHERE excluded_reason = 'reserve_changed') THEN
                RAISE EXCEPTION 'downgrade of {revision} refused: reserve steps, passkey adjustments, confirmations, payouts '
                                'calculated with it or their records exist (rollback of a deployed ledger is a restore)';
            END IF;
        END $$
    """)
    _new_history(_HISTORY.CLOSED_SQL)
    for table, columns in HISTORY_COLUMNS.items():
        op.execute(f"REVOKE SELECT ({', '.join(columns)}) ON public.{table} FROM {_HISTORY.READER}")
    _excluded_check(_EXPORT.EXCLUDED)
    for table in NEEDS_CONFIRMATION:
        op.execute(f"DROP TRIGGER {table.removeprefix('public.')}_unconfirmed ON {table}")
    for sql in (_HELD.FIGURES_SQL, _HELD.BUILD_SQL, _HELD.PROBLEM_SQL, _replace_fn(_HELD.PAID_SQL),
                _replace_fn(_EXPORT.BLOCK_SQL), _replace_fn(_EXPORT.REJECT_SQL), _replace_fn(_SHARES.CLOSE_SQL),
                _replace_fn(_EXPORT.PREPARE_SQL), _replace_fn(_PAYOUT.GUARD_SQL), _SHARES.BLOCKS_SQL, _ROWS_OLD, _FP_OLD):
        op.execute(sql)
    op.execute(f"DROP FUNCTION {', '.join((*OPEN, *READ_FNS, *CLOSED))}")
    op.execute(f"DROP TABLE {', '.join(NEW_TABLES)}")
    _blocks_check(_PAYOUT.BLOCKS)
    op.execute("ALTER TABLE public.ledger_payout_instructions DROP CONSTRAINT ledger_payout_instructions_shares_check, "
               "DROP COLUMN calculated_at, DROP COLUMN reserve_left_inr_paise")
    op.execute("DROP TRIGGER payment_recovery_events_payout_fence ON public.payment_recovery_events")
    op.execute("DROP INDEX public.payment_webhook_events_completed_idx, public.payment_recovery_events_recovered_idx, "
               "public.ledger_adjustments_evidence_idx, public.ledger_entries_streamer_idx")
    op.execute(f"ALTER TABLE {ADJUSTMENTS} DROP CONSTRAINT ledger_adjustments_owner_check, "
               "DROP CONSTRAINT ledger_adjustments_undoes_check, DROP CONSTRAINT ledger_adjustments_resolves_check, "
               "DROP COLUMN left_inr_paise, DROP COLUMN resolves_id, DROP COLUMN entered_at, DROP COLUMN seen_mark, "
               "DROP COLUMN held_back, DROP COLUMN covers, DROP COLUMN undoes_id, DROP COLUMN previous_sha256, "
               "DROP COLUMN entry_no, DROP COLUMN grant_id, DROP COLUMN follows_id, DROP COLUMN currency")
    _kinds_check(False)
    op.execute(_PAYOUT.ADJUST_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION {_PAYOUT.ADJUST} FROM {EVERYONE}")
    _action_check(OLD_ACTIONS, valid=False)  # challenges already issued stay as history (0113)
    op.execute(CREATE_GONE_SQL)
