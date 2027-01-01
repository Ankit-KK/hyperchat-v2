"""Two administrators decide what a Razorpay dispute "closed" without an outcome meant. PLACEHOLDER NUMBER, local draft.

Revision ID: 9159
Revises: 0157

NOTHING HERE MOVES MONEY. A paid donation whose dispute is "closed" stays blocked until two people say what it meant.

* administrator_persons: which person an account belongs to (P1, P2). Only the database owner writes it, no runtime role
  reads it. provider_case_reports: one administrator says "won" or "lost in full", with the reason, where the proof is kept
  and its SHA-256. provider_case_answers: another person confirms or rejects, having checked it themselves, with the same
  file. provider_case_ends: a confirmation whose two people turned out to be one, before it had taken effect.
  All append-only. The guards on the tables check the passkey, the two persons and the file: a function cannot go round them.
* payment_provider_current is what the provider says: the text payment_integrity_current had. payment_case_current adds what
  two people confirmed. payment_integrity_current is what decides about money: the provider's word, or the confirmed
  outcome while it counts. Same columns as before. A comparison with the provider's own list reads the first one: a
  confirmed "lost" would else never agree with a listed "closed".
* A confirmed outcome counts only while the provider's messages say what both people saw: every one since then the same
  "closed", none without a time, none of a higher phase, no contradiction. When a "lost" stops counting and the provider has
  not named an outcome, the donation is held with its deduction: nothing comes back by a lapse.
* "Lost" is deducted at once. The block ends, and "won" counts, only when recovery_is_outside says that the record is kept
  outside this server. It answers "no" until a later migration replaces it: until then nothing is freed by two people.
* payment_owner_reversal_record also takes a "closed" Razorpay dispute without a finding, when the messages do not say
  clearly that it is closed and the provider's answer and the monitor's listing both do. It frees nothing.

LOCK ORDER: accounting state, donation, passkey approval, account, session, list of persons (shared), payout lock (by the
tables' triggers). The owner's command: list of persons, payout lock.

The downgrade refuses while a report, an entry of a person or a record without a finding exists.
"""

import importlib.util
import pathlib
import re

from alembic import op

revision = "9159"
down_revision = "0157"
branch_labels = None
depends_on = None

_HERE = pathlib.Path(__file__).parent


def _load(name: str):
    (path,) = _HERE.glob(f"{name}_*.py")
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name}_for_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _previous_actions() -> tuple:
    """The step-up action list of the newest earlier migration that defines one, whatever the chain (0099's rule)."""
    for path in sorted(_HERE.glob("[0-9]*_*.py"), reverse=True):
        if path.name[:4] < revision and re.search(r"^ACTIONS = ", path.read_text(encoding="utf-8"), re.M):
            return tuple(_load(path.name[:4]).ACTIONS)
    raise RuntimeError("no earlier step-up action list")


_M157 = _load("0157")
_M128, _M113 = _M157._M128, _M157._M113  # named here: what their helpers execute is this migration's own SQL
_once, EVERYONE, SEC = _M157._once, _M157.EVERYONE, _M157.SEC
OLD_ACTIONS = _previous_actions()
REPORT_ACTION, ANSWER_ACTION = "provider.case.report", "provider.case.answer"
ACTIONS = OLD_ACTIONS + (REPORT_ACTION, ANSWER_ACTION)  # app.stepup.canonical.ACTIONS

PERSONS, REPORTS, ANSWERS, ENDS = ("administrator_persons", "provider_case_reports", "provider_case_answers",
                                   "provider_case_ends")
NEW_TABLES = (PERSONS, REPORTS, ANSWERS, ENDS)
PROVIDER, CASE, CURRENT = "payment_provider_current", "payment_case_current", "payment_integrity_current"
PROOFS = "provider_case_proofs"  # the verifier reads through it: its statements call no public function
REPORT = "public.provider_case_report(text, text, text, text, text, text, boolean)"
ANSWER = "public.provider_case_answer(uuid, text, text, text, text, boolean)"
READ = "public.provider_case_read(uuid, text)"
PERSON_SET = "public.administrator_person_set(uuid, text, text)"
UNREAD = "public.provider_cases_unread(text[], integer)"
PROBLEM = "public.provider_case_persons_problem(uuid, uuid, timestamptz)"
AVAILABLE = "public.provider_case_person_available(uuid, timestamptz)"
FINGERPRINT = "public.provider_case_fingerprint(text)"
OUTSIDE, OUTSIDE_AT = "public.recovery_is_outside(uuid)", "public.recovery_outside_at(uuid)"  # replaced by the register
GUARDS = ("public.administrator_persons_record()", "public.provider_case_reports_record()",
          "public.provider_case_answers_record()")
APP_COLUMNS = {REPORTS: ("id", "donation_id", "dispute_ref", "statement", "actor_user_id", "recorded_at"),
               ANSWERS: ("id", "report_id", "answer", "actor_user_id", "recorded_at")}  # app.admin.audit_log
# app.payments.verify computes the outcome again from these: no text, no hash, no account of a person
READONLY_COLUMNS = {REPORTS: ("id", "donation_id", "dispute_ref", "payment_id", "phase", "statement", "amount_paise",
                              "currency", "deducted_paise", "provider_at", "recorded_at"),
                    ANSWERS: ("id", "report_id", "answer", "recorded_at"), ENDS: ("answer_id", "ended_at")}
COLUMNS = {"hyperchat_app": APP_COLUMNS, "hyperchat_readonly": READONLY_COLUMNS}
# the bodies this revision replaces, as registered at head 0157 (app.payments.verify HEAD_DELTAS)
PINS_BEFORE = {"payment_payout_block_rows": "04c3debd40379d0d8f6260eeb814ba19",
               "payment_reversal_monitor": "cf33cf6827e6212a1737edc9cac7646f",
               "payment_razorpay_reconciler_record": "b44b3d52e2fa453237e246292d664702",
               "payment_owner_reversal_record": "133febd66e441c2eb88444ca477efcda"}

_TEXT = "char_length({0}) BETWEEN {1} AND {2} AND {0} = btrim({0}) AND {0} !~ '[[:cntrl:]]'"
_HASH = "encode(sha256(convert_to({0}text_salt::text || '|{1}|' || {0}{1}, 'UTF8')), 'hex')"
_SHA = "~ '^[0-9a-f]{64}$'"
_PERSONS_LOCK = "hashtextextended('hyperchat:administrator-persons', 0)"


def _hashed(*fields: tuple[str, int, int]) -> str:
    """The columns of texts whose hashes can be proven outside: a random value in the row stops anyone guessing."""
    return "text_salt uuid NOT NULL DEFAULT gen_random_uuid(),\n        " + ",\n        ".join(
        f"{f} text NOT NULL CHECK ({_TEXT.format(f, low, high)}),\n        "
        f"{f}_sha256 text NOT NULL CHECK ({f}_sha256 = {_HASH.format('', f)})" for f, low, high in fields)


def _write_hashes(*fields: str) -> str:
    return "\n        ".join(f"NEW.{f}_sha256 := {_HASH.format('NEW.', f)};" for f in fields)


TABLES_SQL = f"""
    CREATE TABLE public.{PERSONS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        user_id uuid NOT NULL,  -- no FK: the entry outlives the account
        person text NOT NULL CHECK (person ~ '^P[1-9][0-9]{{0,3}}$'),  -- a neutral code, never a name
        {_hashed(("reason", 10, 500))},
        entered_by text NOT NULL DEFAULT session_user,
        entered_at timestamptz NOT NULL
    );
    CREATE INDEX {PERSONS}_user_idx ON public.{PERSONS} (user_id, entered_at);
    CREATE TABLE public.{REPORTS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),  -- no counter: a restored database would give a lost number again
        payment_id text NOT NULL,
        donation_id uuid NOT NULL REFERENCES public.donations (id) ON DELETE RESTRICT,
        dispute_ref text NOT NULL CHECK (dispute_ref ~ '^disp_[A-Za-z0-9]{{1,40}}$'),
        phase text NOT NULL,
        statement text NOT NULL CHECK (statement IN ('dispute_won', 'dispute_lost_in_full')),
        amount_paise bigint NOT NULL CHECK (amount_paise > 0),
        currency text NOT NULL CHECK (currency ~ '^[A-Z]{{3}}$'),
        deducted_paise bigint CHECK (deducted_paise >= 0),  -- as signed; none is not 0
        provider_at timestamptz NOT NULL,  -- of the "closed" both people saw
        money_moved boolean NOT NULL,  -- the ticked sentence: the document shows the money taken, or come back
        {_hashed(("reason", 20, 500), ("evidence_ref", 3, 200))},
        evidence_sha256 text NOT NULL CHECK (evidence_sha256 {_SHA}),  -- of the file; never shown
        fingerprint text NOT NULL CHECK (fingerprint {_SHA}),
        actor_user_id uuid NOT NULL,
        grant_id uuid NOT NULL UNIQUE,
        recorded_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT {REPORTS}_deduction CHECK (CASE statement
            WHEN 'dispute_won' THEN coalesce(deducted_paise, 0) = 0 OR money_moved
            ELSE coalesce(deducted_paise, 0) = amount_paise OR (coalesce(deducted_paise, 0) = 0 AND money_moved) END)
    );
    CREATE INDEX {REPORTS}_dispute_idx ON public.{REPORTS} (dispute_ref);
    CREATE INDEX {REPORTS}_donation_idx ON public.{REPORTS} (donation_id);
    CREATE TABLE public.{ANSWERS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        report_id uuid NOT NULL UNIQUE REFERENCES public.{REPORTS} (id),
        answer text NOT NULL CHECK (answer IN ('confirmed', 'rejected')),
        {_hashed(("reason", 20, 500), ("own_check", 3, 200))},  -- where the second person looked themselves
        evidence_sha256 text CHECK (evidence_sha256 {_SHA}),
        money_moved boolean NOT NULL,
        actor_user_id uuid NOT NULL,
        grant_id uuid NOT NULL UNIQUE,
        recorded_at timestamptz NOT NULL DEFAULT now(),
        CHECK (answer = 'rejected' OR evidence_sha256 IS NOT NULL)
    );
    CREATE TABLE public.{ENDS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        answer_id uuid NOT NULL UNIQUE REFERENCES public.{ANSWERS} (id),
        person_id uuid NOT NULL REFERENCES public.{PERSONS} (id),  -- the entry that ended it
        ended_at timestamptz NOT NULL DEFAULT now()
    )
"""

OUTSIDE_SQL = f"""
    CREATE FUNCTION public.recovery_is_outside(p_entry uuid) RETURNS boolean LANGUAGE sql STABLE {SEC} AS $$
        SELECT false  -- no register outside this server yet
    $$;
    CREATE FUNCTION public.recovery_outside_at(p_entry uuid) RETURNS timestamptz LANGUAGE sql STABLE {SEC} AS $$
        SELECT NULL::timestamptz  -- for ages and screens only, never evidence
    $$
"""

PROOFS_SQL = f"""
    CREATE VIEW public.{PROOFS} AS
    SELECT a.id AS answer_id, public.recovery_is_outside(a.id) IS TRUE AS outside,
           public.recovery_outside_at(a.id) AS outside_at
    FROM public.{ANSWERS} a
"""

# ── the two persons ──
# Everybody an account was from the moment of the report until now: the entry in force then, and every later one.
_WAS = f"""SELECT p.person FROM public.{PERSONS} p WHERE p.user_id = {{0}}
              AND p.entered_at >= (SELECT max(b.entered_at) FROM public.{PERSONS} b
                                   WHERE b.user_id = {{0}} AND b.entered_at <= p_since)"""
PROBLEM_SQL = f"""
    CREATE FUNCTION public.provider_case_persons_problem(p_first uuid, p_second uuid, p_since timestamptz) RETURNS text
    LANGUAGE sql STABLE {SEC} AS $$
        SELECT CASE WHEN p_first = p_second THEN 'own_report'
                    WHEN NOT EXISTS ({_WAS.format("p_first")}) OR NOT EXISTS ({_WAS.format("p_second")}) THEN 'no_person_entry'
                    WHEN EXISTS ({_WAS.format("p_first")} INTERSECT {_WAS.format("p_second")}) THEN 'same_person' END
    $$
"""
# available = somebody whom the answer itself would accept for a report made at p_since
AVAILABLE_SQL = f"""
    CREATE FUNCTION public.provider_case_person_available(p_reporter uuid, p_since timestamptz) RETURNS boolean
    LANGUAGE sql STABLE {SEC} AS $$
        SELECT EXISTS (SELECT 1 FROM public.users u WHERE u.role = 'admin' AND u.is_active
                       AND public.provider_case_persons_problem(p_reporter, u.id, p_since) IS NULL
                       AND EXISTS (SELECT 1 FROM public.webauthn_credentials w WHERE w.user_id = u.id AND w.status = 'active'))
    $$
"""


def _own_grant(action: str, target: str) -> str:
    """The row's own passkey approval, spent in this transaction (0124's guard); id and time of the transaction both,
    because a restored database reuses transaction ids (0117)."""
    return f"""IF NOT EXISTS (SELECT 1 FROM public.stepup_grants g
                       WHERE g.id = NEW.grant_id AND g.user_id = NEW.actor_user_id AND g.claimed_at IS NOT NULL
                         AND g.action = '{action}' AND g.target = {target} AND g.consumed_txid = pg_current_xact_id_if_assigned()
                         AND g.consumed_at = now()) THEN
            RAISE EXCEPTION 'a report or an answer needs the passkey of the person who gives it'
                USING ERRCODE = 'insufficient_privilege';
        END IF;"""


# clock_timestamp() under the lock: an entry is before or after a report, never "at the same time". A restore loads its
# rows before the triggers exist.
GUARDS_SQL = f"""
    CREATE FUNCTION public.administrator_persons_record() RETURNS trigger LANGUAGE plpgsql {SEC} AS $$
    BEGIN
        PERFORM pg_advisory_xact_lock({_PERSONS_LOCK});
        NEW.entered_at := clock_timestamp();
        {_write_hashes("reason")}
        RETURN NEW;
    END $$;
    CREATE FUNCTION public.provider_case_reports_record() RETURNS trigger LANGUAGE plpgsql {SEC} AS $$
    BEGIN
        {_own_grant(REPORT_ACTION, "'provider-case:' || NEW.dispute_ref")}
        PERFORM pg_advisory_xact_lock_shared({_PERSONS_LOCK});
        NEW.recorded_at := clock_timestamp();
        {_write_hashes("reason", "evidence_ref")}
        RETURN NEW;
    END $$;
    CREATE FUNCTION public.provider_case_answers_record() RETURNS trigger LANGUAGE plpgsql {SEC} AS $$
    DECLARE r public.{REPORTS};
    BEGIN
        {_own_grant(ANSWER_ACTION, "'provider-case-report:' || NEW.report_id")}
        PERFORM pg_advisory_xact_lock_shared({_PERSONS_LOCK});
        SELECT * INTO r FROM public.{REPORTS} x WHERE x.id = NEW.report_id;
        IF public.provider_case_persons_problem(r.actor_user_id, NEW.actor_user_id, r.recorded_at) IS NOT NULL THEN
            RAISE EXCEPTION 'a report is answered by another person' USING ERRCODE = 'insufficient_privilege';
        ELSIF lower(NEW.own_check) = lower(r.evidence_ref)
              OR (NEW.answer = 'confirmed' AND (NEW.evidence_sha256, NEW.money_moved)
                                               IS DISTINCT FROM (r.evidence_sha256, r.money_moved)) THEN
            RAISE EXCEPTION 'a confirmation needs the reported file and a check of its own' USING ERRCODE = 'check_violation';
        END IF;
        NEW.recorded_at := clock_timestamp();
        {_write_hashes("reason", "own_check")}
        RETURN NEW;
    END $$
"""

# ── the three views ──
PROVIDER_SQL = _once(_M157.VIEW_NEW, f"CREATE OR REPLACE VIEW public.{CURRENT}", f"CREATE VIEW public.{PROVIDER}")
_RANK = "(CASE {} WHEN 'arbitration' THEN 3 WHEN 'pre_arbitration' THEN 2 WHEN 'chargeback' THEN 1 ELSE 0 END)"
_OF_REPORT = {"ref": "r.dispute_ref", "payment": "r.payment_id", "donation": "r.donation_id", "phase": "r.phase",
              "amount": "r.amount_paise", "currency": "r.currency", "deducted": "r.deducted_paise", "at": "r.provider_at"}
_OF_CURRENT = {"ref": "c.provider_ref", "payment": "c.provider_payment_id", "donation": "c.donation_id", "phase": "c.phase",
               "amount": "c.amount_paise", "currency": "c.currency", "deducted": "c.amount_deducted_paise",
               "at": "c.provider_event_at"}


def _clear(x: dict) -> str:
    """The provider's messages still say the "closed" of `x`; c: the dispute in payment_provider_current. Read from the
    messages: that view shows "closed" also above a newer "open"."""
    said = (f"(e.provider = 'razorpay' AND e.kind = 'dispute' AND e.status = 'closed' AND e.phase = {x['phase']} "
            f"AND e.account IS NOT DISTINCT FROM c.account AND e.provider_payment_id = {x['payment']} AND e.donation_id = {x['donation']} "
            f"AND e.amount_paise = {x['amount']} AND e.currency = {x['currency']} "
            f"AND e.amount_deducted_paise IS NOT DISTINCT FROM {x['deducted']})")
    rows = f"FROM public.{_M157.ROWS} e WHERE e.provider_ref = {x['ref']}"
    return f"""(c.status = 'closed' AND NOT c.conflicting AND c.phase = {x['phase']}
                AND EXISTS (SELECT 1 {rows} AND e.counts AND e.provider_event_at >= {x['at']} AND {said})
                AND NOT EXISTS (SELECT 1 {rows} AND e.counts
                                AND (e.provider_event_at IS NULL OR {_RANK.format("e.phase")} > {_RANK.format(x['phase'])}))
                -- also a message that an owner's record has replaced
                AND NOT EXISTS (SELECT 1 {rows} AND e.provider_event_at >= {x['at']} AND {said} IS NOT TRUE))"""


CASE_SQL = f"""
    CREATE VIEW public.{CASE} AS
    SELECT c.*,
           -- the confirmation that stands for this "closed", counting or waiting for its proof outside
           CASE WHEN k.stands THEN k.report_id END AS outcome_report_id,
           CASE WHEN k.stands AND (k.outcome = 'lost' OR k.secured) THEN k.outcome END AS outcome,
           k.stands AND k.secured AS outcome_secured,
           -- when the money's state last changed by people or by the proof; a missing time of the proof adds nothing
           GREATEST(CASE WHEN k.outcome = 'lost' THEN k.answered_at END, k.secured_at, k.ended_at) AS outcome_since,
           -- a confirmation that no longer counts still contradicts another outcome, and a lapse gives no money back
           coalesce(NOT k.stands AND CASE WHEN c.status IN ('won', 'lost')
               THEN {_RANK.format("c.phase")} <= {_RANK.format("k.phase")}
                    AND (c.status <> k.outcome OR (c.status = 'won' AND k.lost_before)
                         OR (c.status = 'lost' AND c.amount_deducted_paise IS DISTINCT FROM k.amount_paise))
               ELSE k.outcome = 'lost' OR k.lost_before END, false) AS outcome_contradicts,
           c.kind = 'dispute' AND c.provider_ref ~ '^disp_' AND c.status = 'closed'
               AND (c.phase = 'retrieval' AND c.amount_deducted_paise = 0) IS NOT TRUE
               AND k.stands IS NOT TRUE AS outcome_needed,
           c.kind = 'dispute' AND c.provider_ref ~ '^disp_' AND {_clear(_OF_CURRENT)} IS TRUE AS outcome_clear
    FROM public.{PROVIDER} c LEFT JOIN LATERAL (
        SELECT r.id AS report_id, r.phase, r.amount_paise, a.recorded_at AS answered_at, w.ended_at,
               CASE r.statement WHEN 'dispute_won' THEN 'won' ELSE 'lost' END AS outcome,
               public.recovery_is_outside(a.id) IS TRUE AS secured, public.recovery_outside_at(a.id) AS secured_at,
               b.lost_before,
               (w.id IS NULL AND NOT (r.statement = 'dispute_won' AND b.lost_before)
                -- after a restore: a report written meanwhile and not answered yet
                AND NOT EXISTS (SELECT 1 FROM public.{REPORTS} n WHERE n.dispute_ref = r.dispute_ref AND n.phase = r.phase
                                AND n.recorded_at > r.recorded_at
                                AND NOT EXISTS (SELECT 1 FROM public.{ANSWERS} y WHERE y.report_id = n.id))
                AND {_clear(_OF_REPORT)}) IS TRUE AS stands
        FROM public.{REPORTS} r JOIN public.{ANSWERS} a ON a.report_id = r.id AND a.answer = 'confirmed'
        LEFT JOIN public.{ENDS} w ON w.answer_id = a.id
        CROSS JOIN LATERAL (SELECT EXISTS (
            SELECT 1 FROM public.{REPORTS} o JOIN public.{ANSWERS} z ON z.report_id = o.id AND z.answer = 'confirmed'
            WHERE o.dispute_ref = r.dispute_ref AND o.id <> r.id
              AND o.statement = 'dispute_lost_in_full') AS lost_before) b
        WHERE r.dispute_ref = c.provider_ref ORDER BY a.recorded_at DESC, a.id DESC LIMIT 1
    ) k ON c.kind = 'dispute'
"""
CURRENT_SQL = f"""
    CREATE OR REPLACE VIEW public.{CURRENT} AS
    SELECT k.provider_ref, k.kind, k.account, k.provider_payment_id, k.provider_order_id, k.donation_id, k.match_type,
           k.phase, coalesce(k.outcome, k.status) AS status, k.amount_paise, k.currency,
           CASE WHEN k.outcome = 'lost' THEN k.amount_paise ELSE k.amount_deducted_paise END AS amount_deducted_paise,
           k.reason_code, k.respond_by, k.provider_event_at,
           -- the reversal monitor reads the newest seven days: an old dispute settled today is news
           CASE WHEN k.outcome IS NOT NULL THEN GREATEST(k.received_at, k.outcome_since) ELSE k.received_at END AS received_at,
           k.events, k.all_consistent, k.conflicting OR k.outcome_contradicts AS conflicting
    FROM public.{CASE} k
"""

# ── the replaced functions ──
_LOWER = f"FROM public.{PROVIDER} c"


def _on_provider(text: str, count: int) -> str:
    """The comparison with Razorpay's own list reads what Razorpay said."""
    assert text.count(f"FROM public.{CURRENT} c") == count, text[:80]
    return text.replace(f"FROM public.{CURRENT} c", _LOWER)


def _replaces(text: str) -> str:
    return _once(text, "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")


BLOCK_ROWS_NEW = _once(_M157.BLOCK_ROWS_NEW, _M157._rz_unmatched("rz"), _on_provider(_M157._rz_unmatched("rz"), 2))
_PENDING_SINCE = f"(SELECT max(i.recorded_at) FROM public.{_M157.ROWS} i WHERE i.donation_id = p.id)"
BLOCK_ROWS_NEW = _once(BLOCK_ROWS_NEW, _PENDING_SINCE, f"""GREATEST({_PENDING_SINCE},
                            (SELECT max(k.outcome_since) FROM public.{CASE} k WHERE k.donation_id = p.id))""")
_END = "        ) AS x(reason, amount, ref, since) ON true"
BLOCK_ROWS_NEW = _once(BLOCK_ROWS_NEW, _END, f"""            UNION ALL
            -- "closed" says no outcome: two people do, and their record is kept outside before anything is freed
            SELECT CASE WHEN k.outcome_needed THEN 'dispute_outcome_unconfirmed' ELSE 'dispute_outcome_unsecured' END,
                   p.captured, k.provider_ref, k.received_at
            FROM public.{CASE} k
            WHERE k.donation_id = p.id AND k.provider_payment_id = p.provider_payment_id
              AND (k.outcome_needed OR (k.outcome_report_id IS NOT NULL AND k.outcome_secured IS NOT TRUE))
{_END}""")
# The case view is read once: a filter on donation_id cannot reach below its windows, so the two reads above scanned the
# evidence once per paid donation (the same fault 0150 took out of the current evidence). Same rows, one read.
BLOCK_ROWS_PER_DONATION = BLOCK_ROWS_NEW  # what the same-rows test compares with
_PAID_EV = "AND c.provider_payment_id = p.provider_payment_id)\n"
BLOCK_ROWS_NEW = _once(BLOCK_ROWS_NEW, _PAID_EV, _PAID_EV[:-1] + f""",
        cs AS MATERIALIZED (
            SELECT donation_id, provider_payment_id, provider_ref, received_at, outcome_needed, outcome_report_id,
                   outcome_secured, outcome_since
            FROM public.{CASE}),
        cso AS MATERIALIZED (SELECT donation_id, max(outcome_since) AS since FROM cs GROUP BY donation_id)
""")
# looked up, not joined: the per-donation list keeps its form, which the reason coverage test reads
BLOCK_ROWS_NEW = _once(BLOCK_ROWS_NEW, f"(SELECT max(k.outcome_since) FROM public.{CASE} k WHERE k.donation_id = p.id)",
                       "(SELECT o.since FROM cso o WHERE o.donation_id = p.id)")
# the closed disputes become a branch of their own, directly before the per-donation list
_CLOSED_ARM = BLOCK_ROWS_NEW[BLOCK_ROWS_NEW.index('            UNION ALL\n            -- "closed" says no outcome'):
                             BLOCK_ROWS_NEW.index(_END)]
BLOCK_ROWS_NEW = _once(BLOCK_ROWS_NEW, _CLOSED_ARM + _END, _END)
_LIST = "        SELECT p.id, p.streamer_id, p.provider, x.reason,"
BLOCK_ROWS_NEW = _once(BLOCK_ROWS_NEW, _LIST, """\
        -- "closed" says no outcome: two people do, and their record is kept outside before anything is freed
        SELECT p.id, p.streamer_id, p.provider,
               CASE WHEN k.outcome_needed THEN 'dispute_outcome_unconfirmed' ELSE 'dispute_outcome_unsecured' END,
               p.captured, p.currency, k.provider_ref, k.received_at
        FROM cs k JOIN paid p ON p.id = k.donation_id AND p.provider_payment_id = k.provider_payment_id
        WHERE k.outcome_needed OR (k.outcome_report_id IS NOT NULL AND k.outcome_secured IS NOT TRUE)
        UNION ALL
""" + _LIST)
# The planner estimates this body far above the JIT limit, and compiling it costs more than running it (0150
# turned jit off on payout_blocks_of only; other readers call this function or its view). The downgrade's header
# has no such setting, so CREATE OR REPLACE takes it away again.
BLOCK_ROWS_NEW = _once(BLOCK_ROWS_NEW, "pg_temp AS $$", "pg_temp SET jit = off AS $$")
RZ_RECORD_NEW = _on_provider(_replaces(_M157.RZ_RECORD_SQL), 7)

_STANDS_NEW = _once(_M157.STANDS, _M157._rz_unmatched("f"), _on_provider(_M157._rz_unmatched("f"), 2))
OWNER_RECORD_NEW = _replaces(_M157.OWNER_RECORD_SQL).replace(_M157.STANDS, _STANDS_NEW)
assert OWNER_RECORD_NEW.count(_STANDS_NEW) == 2
_ALREADY = f"""        ELSIF NOT EXISTS (SELECT 1 FROM public.{CURRENT} c
                          WHERE c.provider_ref = v_ref"""
OWNER_RECORD_NEW = _once(OWNER_RECORD_NEW, _ALREADY, f"""        ELSIF NOT v_stripe AND v_kind = 'dispute' AND v_status = 'closed' AND EXISTS (
                SELECT 1 FROM public.{CASE} k WHERE k.provider_ref = v_ref AND k.donation_id = d.id
                AND k.provider_payment_id = d.payment AND k.outcome_needed AND NOT k.outcome_clear) THEN
            -- no finding: the view shows "closed" already, but the messages do not say it clearly. Two sources again
            SELECT s.mode, s.phase, s.amount, s.currency, s.deducted INTO v_f FROM public.{_M157.LAST_SEEN} s
                WHERE s.provider_ref = v_ref AND s.kind = 'dispute' AND s.provider_payment_id = d.payment
                  AND s.provider_status = 'closed'
                  AND s.seen_at > (SELECT max(e.provider_event_at) FROM public.{_M157.ROWS} e WHERE e.provider_ref = v_ref);
            IF NOT FOUND THEN
                o_result := 'finding_missing'; RETURN;
            ELSIF (v_f.mode, v_f.phase, v_f.amount, v_f.currency, v_f.deducted)
                  IS DISTINCT FROM (v_mode, v_phase, v_amount, x ->> 'currency', v_deducted) THEN
                o_result := 'finding_differs'; RETURN;
            END IF;
            IF o_recorded = 0 THEN
                {_M157.SAME_SESSION}
            END IF;
            INSERT INTO public.{_M157.RECORDS} (donation_id, provider, account, mode, kind, provider_ref,
                provider_payment_id, provider_status, phase, status, amount_paise, currency, amount_deducted_paise,
                shown_at, evidence_sha256, actor_user_id, grant_id, reason)
            VALUES (d.id, 'razorpay', d.account, v_f.mode, 'dispute', v_ref, d.payment, 'closed', v_f.phase, 'closed',
                    v_f.amount, v_f.currency, v_f.deducted, p_shown_at, p_digest, v_actor, v_grant, v_reason);
            o_recorded := o_recorded + 1;
        ELSIF NOT EXISTS (SELECT 1 FROM public.{PROVIDER} c
                          WHERE c.provider_ref = v_ref""")

_DAY = "to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD')"


def _missing_alert(ref: str, phase: str, payment: str) -> str:
    """Nobody can answer: once a day for each case. No amount, no name, no reason."""
    return _M157._M84._alert("second_person_missing", f"({ref} || ':' || {phase} || ':' || {_DAY})", "'critical'",
                             "'second_person_missing'",
                             f"jsonb_build_object('provider', 'razorpay', 'provider_ref', {ref}, 'payment_id', {payment})")


_RUN = "        INSERT INTO public.payment_reversal_monitor_runs (ok) VALUES (true);"
MONITOR_NEW = _once(_M157.MONITOR_NEW, _RUN, f"""        FOR r IN SELECT k.provider_ref, k.phase, k.provider_payment_id
                 FROM public.{CASE} k CROSS JOIN LATERAL (
                     SELECT n.id, n.actor_user_id, n.recorded_at FROM public.{REPORTS} n
                     WHERE n.dispute_ref = k.provider_ref AND n.phase = k.phase ORDER BY n.recorded_at DESC LIMIT 1) n
                 WHERE k.outcome_needed AND NOT public.provider_case_person_available(n.actor_user_id, n.recorded_at)
                   AND NOT EXISTS (SELECT 1 FROM public.{ANSWERS} y WHERE y.report_id = n.id)
        LOOP
            {_missing_alert("r.provider_ref", "r.phase", "r.provider_payment_id")}
        END LOOP;
{_RUN}""")


# ── report, answer, read, persons ──
def _answer(name: str) -> str:
    return f"RETURN jsonb_build_object('result', '{name}');"


# the dispute of a paid V2 donation's own payment
_FIND = f"""SELECT k.* INTO c FROM public.{CASE} k JOIN public.donations d ON d.id = k.donation_id
        WHERE k.kind = 'dispute' AND k.provider_ref = {{}} AND k.provider_ref ~ '^disp_'
          AND k.provider_payment_id = d.provider_payment_id AND {_M157._M84.V2_PAID}"""
# account, session, persons; then a statement of its own, which reads what was committed during every wait
_PRESENT = f"""SELECT g.user_id, g.session_id INTO v_actor, v_session FROM public.stepup_grants g WHERE g.id = v_grant;
        PERFORM 1 FROM public.users u WHERE u.id = v_actor FOR SHARE;
        PERFORM 1 FROM public.sessions live WHERE live.id = v_session FOR SHARE;
        PERFORM pg_advisory_xact_lock_shared({_PERSONS_LOCK});
        IF NOT EXISTS (SELECT 1 FROM public.users u JOIN public.sessions live ON live.user_id = u.id
                       WHERE u.id = v_actor AND live.id = v_session AND u.role = 'admin' AND u.is_active
                         AND live.revoked_at IS NULL AND live.idle_expires_at > clock_timestamp()
                         AND live.absolute_expires_at > clock_timestamp()) THEN
            {_answer("not_authorized")}  -- the caller rolls back: the grant stays unspent
        END IF;"""
_TWICE = "encode(sha256(convert_to(p_evidence_sha256, 'UTF8')), 'hex')"  # what the approval names, so the file's hash is in none

FINGERPRINT_SQL = f"""
    CREATE FUNCTION public.provider_case_fingerprint(p_ref text) RETURNS text LANGUAGE sql STABLE {SEC} AS $$
        -- the provider's facts, and the earlier reports by content: no number or time that a restore would change
        SELECT encode(sha256(convert_to(concat_ws('|', c.provider_ref, c.provider_payment_id, c.donation_id, c.phase, c.status,
                   c.amount_paise, c.currency, coalesce(c.amount_deducted_paise::text, 'none'),
                   coalesce(extract(epoch FROM c.provider_event_at)::text, 'none'), c.conflicting, c.outcome_clear)
               || coalesce((SELECT string_agg(E'\\n' || concat_ws('|', r.phase, r.statement, r.amount_paise, r.currency,
                                coalesce(r.deducted_paise::text, 'none'), extract(epoch FROM r.provider_at), r.reason_sha256,
                                coalesce(a.answer, 'open'), w.id IS NOT NULL), '' ORDER BY r.recorded_at, r.id)
                            FROM public.{REPORTS} r LEFT JOIN public.{ANSWERS} a ON a.report_id = r.id
                            LEFT JOIN public.{ENDS} w ON w.answer_id = a.id WHERE r.dispute_ref = c.provider_ref), ''),
               'UTF8')), 'hex')
        FROM public.{CASE} c WHERE c.provider_ref = p_ref AND c.kind = 'dispute'
    $$
"""

REPORT_SQL = f"""
    CREATE FUNCTION public.provider_case_report(p_ref text, p_statement text, p_fingerprint text, p_reason text,
        p_evidence_ref text, p_evidence_sha256 text, p_money_moved boolean) RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
    DECLARE c record; v_donation uuid; v_grant uuid; v_actor uuid; v_session uuid; v_id uuid;
    BEGIN
        {_M157.READ_COMMITTED}
        IF (p_statement IN ('dispute_won', 'dispute_lost_in_full') AND p_fingerprint {_SHA} AND p_evidence_sha256 {_SHA}
            AND {_TEXT.format("p_reason", 20, 500)} AND {_TEXT.format("p_evidence_ref", 3, 200)}
            AND p_money_moved IS NOT NULL) IS NOT TRUE THEN
            {_answer("bad_request")}
        END IF;
        PERFORM public.payment_accounting_lock_state();  -- lock order L-1: the accounting state, then the donation
        SELECT k.donation_id INTO v_donation FROM public.{PROVIDER} k WHERE k.provider_ref = p_ref;
        PERFORM 1 FROM public.donations d WHERE d.id = v_donation FOR UPDATE;
        {_FIND.format("p_ref")};
        IF NOT FOUND THEN
            {_answer("not_found")}
        ELSIF c.outcome_report_id IS NOT NULL THEN
            {_answer("case_settled")}
        ELSIF NOT c.outcome_needed OR NOT c.outcome_clear THEN
            {_answer("case_not_clear")}
        ELSIF p_fingerprint IS DISTINCT FROM public.provider_case_fingerprint(p_ref) THEN
            {_answer("case_changed")}
        ELSIF c.currency IS DISTINCT FROM (SELECT d.currency::text FROM public.donations d WHERE d.id = c.donation_id) THEN
            {_answer("currency_differs")}
        ELSIF (CASE p_statement WHEN 'dispute_won' THEN coalesce(c.amount_deducted_paise, 0) = 0 OR p_money_moved
                    ELSE coalesce(c.amount_deducted_paise, 0) = c.amount_paise
                         OR (coalesce(c.amount_deducted_paise, 0) = 0 AND p_money_moved) END) IS NOT TRUE THEN
            {_answer("deduction_unclear")}
        ELSIF p_statement = 'dispute_won' AND EXISTS (
                SELECT 1 FROM public.{REPORTS} r JOIN public.{ANSWERS} a ON a.report_id = r.id AND a.answer = 'confirmed'
                WHERE r.dispute_ref = p_ref AND r.statement = 'dispute_lost_in_full') THEN
            {_answer("won_after_lost")}  -- in every phase: a correction needs a decision of its own
        END IF;
        v_grant := public.stepup_authorize('{REPORT_ACTION}', 'provider-case:' || p_ref, jsonb_build_object(
            'statement', p_statement, 'fingerprint', p_fingerprint, 'reason', p_reason, 'evidence_ref', p_evidence_ref,
            'evidence', {_TWICE}, 'money_moved', p_money_moved), '{REPORTS}.insert');
        IF v_grant IS NULL THEN  -- required whatever stepup_enforcement says (0082's rule)
            {_answer("step_up_required")}
        END IF;
        {_PRESENT}
        INSERT INTO public.{REPORTS} (payment_id, donation_id, dispute_ref, phase, statement, amount_paise, currency,
            deducted_paise, provider_at, money_moved, reason, evidence_ref, evidence_sha256, fingerprint, actor_user_id, grant_id)
        VALUES (c.provider_payment_id, c.donation_id, p_ref, c.phase, p_statement, c.amount_paise, c.currency,
                c.amount_deducted_paise, c.provider_event_at, p_money_moved, p_reason, p_evidence_ref, p_evidence_sha256,
                p_fingerprint, v_actor, v_grant) RETURNING id INTO v_id;
        IF NOT public.provider_case_person_available(v_actor, (SELECT x.recorded_at FROM public.{REPORTS} x WHERE x.id = v_id)) THEN
            {_missing_alert("p_ref", "c.phase", "c.provider_payment_id")}
        END IF;
        RETURN jsonb_build_object('result', 'reported', 'report_id', v_id, 'donation_id', c.donation_id,
                                  'second_person_available', public.provider_case_person_available(
                                      v_actor, (SELECT x.recorded_at FROM public.{REPORTS} x WHERE x.id = v_id)));
    END $$
"""

ANSWER_SQL = f"""
    CREATE FUNCTION public.provider_case_answer(p_report uuid, p_answer text, p_reason text, p_own_check text,
        p_evidence_sha256 text, p_money_moved boolean) RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
    DECLARE r public.{REPORTS}; c record; v_grant uuid; v_actor uuid; v_session uuid; v_problem text; v_id uuid;
    BEGIN
        {_M157.READ_COMMITTED}
        IF (p_answer IN ('confirmed', 'rejected') AND {_TEXT.format("p_reason", 20, 500)}
            AND {_TEXT.format("p_own_check", 3, 200)} AND p_money_moved IS NOT NULL
            AND (p_evidence_sha256 {_SHA} OR (p_answer = 'rejected' AND p_evidence_sha256 IS NULL))) IS NOT TRUE THEN
            {_answer("bad_request")}
        END IF;
        SELECT * INTO r FROM public.{REPORTS} x WHERE x.id = p_report;
        IF NOT FOUND THEN
            {_answer("not_found")}
        END IF;
        PERFORM public.payment_accounting_lock_state();
        PERFORM 1 FROM public.donations d WHERE d.id = r.donation_id FOR UPDATE;
        IF EXISTS (SELECT 1 FROM public.{ANSWERS} a WHERE a.report_id = p_report) THEN
            {_answer("already_answered")}
        ELSIF EXISTS (SELECT 1 FROM public.{REPORTS} n WHERE n.dispute_ref = r.dispute_ref AND n.phase = r.phase
                      AND n.recorded_at > r.recorded_at) THEN
            {_answer("replaced")}
        ELSIF lower(p_own_check) = lower(r.evidence_ref) THEN
            {_answer("own_check_missing")}  -- the reporter's text is no check of one's own
        END IF;
        IF p_answer = 'confirmed' THEN
            {_FIND.format("r.dispute_ref")};
            IF (c.outcome_report_id IS NULL AND {_clear(_OF_REPORT)}) IS NOT TRUE THEN
                {_answer("case_changed")}
            ELSIF p_evidence_sha256 <> r.evidence_sha256 THEN
                {_answer("other_file")}
            ELSIF p_money_moved <> r.money_moved THEN
                {_answer("sentence_differs")}
            END IF;
        END IF;
        v_grant := public.stepup_authorize('{ANSWER_ACTION}', 'provider-case-report:' || p_report, jsonb_build_object(
            'answer', p_answer, 'reason', p_reason, 'own_check', p_own_check, 'evidence', {_TWICE},
            'money_moved', p_money_moved), '{ANSWERS}.insert');
        IF v_grant IS NULL THEN
            {_answer("step_up_required")}
        END IF;
        {_PRESENT}
        v_problem := public.provider_case_persons_problem(r.actor_user_id, v_actor, r.recorded_at);
        IF v_problem IS NOT NULL THEN
            RETURN jsonb_build_object('result', v_problem);
        END IF;
        INSERT INTO public.{ANSWERS} (report_id, answer, reason, own_check, evidence_sha256, money_moved, actor_user_id, grant_id)
        VALUES (p_report, p_answer, p_reason, p_own_check, p_evidence_sha256, p_money_moved, v_actor, v_grant)
        RETURNING id INTO v_id;
        IF p_answer = 'confirmed' THEN  -- written here: no hourly limit drops it, and without it nothing is confirmed
            INSERT INTO public.system_alerts (source, severity, message, context)
            VALUES ('{_M157._M84.SOURCE}', 'info', 'second_person_confirmed', jsonb_build_object(
                'kind', 'second_person_confirmed', 'key', p_report::text, 'report_id', p_report, 'payment_id', r.payment_id,
                'provider', 'razorpay', 'provider_ref', r.dispute_ref, 'statement', r.statement));
        END IF;
        RETURN jsonb_build_object('result', 'answered', 'answer', p_answer, 'answer_id', v_id, 'donation_id', r.donation_id,
                                  'outside', public.recovery_is_outside(v_id) IS TRUE);
    END $$
"""

READ_SQL = f"""
    CREATE FUNCTION public.provider_case_read(p_actor uuid, p_ref text) RETURNS jsonb LANGUAGE plpgsql STABLE {SEC} AS $$
    DECLARE c record;
    BEGIN
        IF NOT public.admin_session_present(p_actor) THEN
            {_answer("not_authorized")}
        END IF;
        {_FIND.format("p_ref")};
        IF NOT FOUND THEN
            {_answer("not_found")}
        END IF;
        RETURN jsonb_build_object('result', 'found', 'dispute_ref', c.provider_ref, 'payment_id', c.provider_payment_id,
            'donation_id', c.donation_id, 'phase', c.phase, 'status', c.status, 'amount_paise', c.amount_paise,
            'currency', c.currency, 'deducted_paise', c.amount_deducted_paise, 'provider_at', c.provider_event_at,
            'outcome', c.outcome, 'outcome_needed', c.outcome_needed, 'clear', c.outcome_clear,
            'fingerprint', public.provider_case_fingerprint(p_ref),
            -- never the file's hash: whoever could read it would not need the file
            'reports', coalesce((SELECT jsonb_agg(jsonb_build_object('report_id', r.id, 'statement', r.statement, 'phase', r.phase,
                    'amount_paise', r.amount_paise, 'currency', r.currency, 'deducted_paise', r.deducted_paise,
                    'provider_at', r.provider_at, 'money_moved', r.money_moved, 'reason', r.reason,
                    'evidence_ref', r.evidence_ref, 'reported_by', r.actor_user_id, 'reported_at', r.recorded_at,
                    'second_person_available', public.provider_case_person_available(r.actor_user_id, r.recorded_at),
                    'answer', a.answer, 'answer_reason', a.reason, 'own_check', a.own_check, 'answered_by', a.actor_user_id,
                    'answered_at', a.recorded_at, 'ended_at', w.ended_at, 'counts', r.id IS NOT DISTINCT FROM c.outcome_report_id,
                    'outside', a.id IS NOT NULL AND public.recovery_is_outside(a.id) IS TRUE) ORDER BY r.recorded_at DESC, r.id)
                FROM public.{REPORTS} r LEFT JOIN public.{ANSWERS} a ON a.report_id = r.id
                LEFT JOIN public.{ENDS} w ON w.answer_id = a.id WHERE r.dispute_ref = p_ref), '[]'::jsonb));
    END $$
"""

PERSON_SET_SQL = f"""
    CREATE FUNCTION public.administrator_person_set(p_user uuid, p_person text, p_reason text) RETURNS uuid
    LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_id uuid; r record; v_effective boolean;
    BEGIN
        {_M157.READ_COMMITTED}
        PERFORM pg_advisory_xact_lock({_PERSONS_LOCK});  -- waits for every report, answer and settling that reads the list
        IF NOT EXISTS (SELECT 1 FROM public.users u WHERE u.id = p_user) THEN
            RAISE EXCEPTION 'administrator_person_set: no such account' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        INSERT INTO public.{PERSONS} (user_id, person, reason) VALUES (p_user, p_person, p_reason) RETURNING id INTO v_id;
        FOR r IN SELECT a.id AS answer_id, x.id AS report_id, x.donation_id, x.dispute_ref, x.payment_id
                 FROM public.{REPORTS} x JOIN public.{ANSWERS} a ON a.report_id = x.id AND a.answer = 'confirmed'
                 WHERE p_user IN (x.actor_user_id, a.actor_user_id)
                   AND NOT EXISTS (SELECT 1 FROM public.{ENDS} w WHERE w.answer_id = a.id)
                   AND public.provider_case_persons_problem(x.actor_user_id, a.actor_user_id, x.recorded_at) IS NOT NULL
        LOOP
            -- settled and freed: it stays, a correction needs a decision of its own. Anything less ends here
            v_effective := public.recovery_is_outside(r.answer_id) IS TRUE AND EXISTS (
                SELECT 1 FROM public.donation_accounting_evaluations e
                WHERE e.donation_id = r.donation_id AND e.evidence_fp = public.payment_evidence_fp(r.donation_id));
            IF NOT v_effective THEN
                INSERT INTO public.{ENDS} (answer_id, person_id) VALUES (r.answer_id, v_id);
            END IF;
            {_M157._M84._alert("second_person_same", "r.answer_id::text", "'critical'", "'second_person_same'",
                               "jsonb_build_object('provider', 'razorpay', 'provider_ref', r.dispute_ref, 'payment_id', "
                               "r.payment_id, 'report_id', r.report_id, 'ended', NOT v_effective)")}
        END LOOP;
        RETURN v_id;
    END $$
"""

UNREAD_SQL = f"""
    CREATE FUNCTION public.provider_cases_unread(p_listed text[], p_limit integer)
    RETURNS TABLE(provider_ref text, account text) LANGUAGE sql STABLE {SEC} AS $$
        -- the disputes that wait for people and are not in today's listing (older than it reaches): longest unread first
        SELECT k.provider_ref, k.account
        FROM public.{CASE} k JOIN public.donations d ON d.id = k.donation_id AND d.provider_payment_id = k.provider_payment_id
        LEFT JOIN public.{_M157.LAST_SEEN} s ON s.provider_ref = k.provider_ref
        WHERE k.outcome_needed AND k.provider_ref <> ALL (p_listed) AND {_M157._M84.V2_PAID}
        ORDER BY s.seen_at NULLS FIRST, k.provider_ref LIMIT p_limit
    $$
"""

_CLOSED = (PROBLEM, AVAILABLE, FINGERPRINT, PERSON_SET, *GUARDS)
_VIEW_READERS = ("hyperchat_app", "hyperchat_readonly")  # who reads payment_integrity_current runs the functions in it
_FOR_APP = (REPORT, ANSWER, READ)
EXECUTORS = {**dict.fromkeys(_CLOSED, ()), **dict.fromkeys(_FOR_APP, ("hyperchat_app",)),
             **dict.fromkeys((OUTSIDE, OUTSIDE_AT), _VIEW_READERS), UNREAD: ("hyperchat_paymonitor",)}


def _q(names) -> str:
    return ", ".join(f"'{n}'" for n in names)


SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; t text; f text; p text; bad text[] := ARRAY[]::text[];
    BEGIN
        FOREACH g IN ARRAY ARRAY[{_q((*_M157._M128._ROLES.ALL_RUNTIME, "public"))}] LOOP
            FOREACH t IN ARRAY ARRAY[{_q(NEW_TABLES)}] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                    IF has_table_privilege(g, 'public.' || t, p) THEN
                        bad := bad || format('%s %s on %s', g, p, t);
                    END IF;
                END LOOP;
            END LOOP;
            FOREACH f IN ARRAY ARRAY[{_q(EXECUTORS)}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE')
                   <> (g || ' ' || f IN ({_q(f"{g} {f}" for f, gs in EXECUTORS.items() for g in gs)})) THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
            FOREACH t IN ARRAY ARRAY[{_q((PROVIDER, CASE, PROOFS))}] LOOP
                IF has_table_privilege(g, 'public.' || t, 'SELECT') <> (g IN ({_q(_VIEW_READERS)}))
                   OR has_table_privilege(g, 'public.' || t, 'INSERT, UPDATE, DELETE, TRUNCATE') THEN
                    bad := bad || format('%s on %s', g, t);
                END IF;
            END LOOP;
        END LOOP;
        FOR g, t, p IN SELECT r.name, c.relname, a.attname FROM (VALUES ('hyperchat_app'), ('hyperchat_readonly')) r (name), pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
                WHERE a.attrelid = ANY (ARRAY[{_q(f"public.{n}" for n in NEW_TABLES)}]::regclass[]) AND a.attnum > 0
                  AND NOT a.attisdropped AND has_column_privilege(r.name, a.attrelid, a.attnum, 'SELECT')
                      <> (r.name || ' ' || c.relname || '.' || a.attname
                          IN ({_q(f"{g} {n}.{c}" for g, ts in COLUMNS.items() for n, cs in ts.items() for c in cs)})) LOOP
            bad := bad || format('%s on column %s.%s', g, t, p);
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '{revision} stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    _M128._pins_are(PINS_BEFORE, f"{revision} stopped")
    _M113._action_check(ACTIONS)
    op.execute(TABLES_SQL)
    for table in NEW_TABLES:
        _M157._append_only(table)
        op.execute(f"REVOKE ALL ON public.{table} FROM {EVERYONE}")  # 0007's default privileges
    for table in (REPORTS, ANSWERS, ENDS):  # the block rows read them
        _M157._fenced(table)
    for role, tables in COLUMNS.items():
        for table, columns in tables.items():
            op.execute(f"GRANT SELECT ({', '.join(columns)}) ON public.{table} TO {role}")
    op.execute(OUTSIDE_SQL)
    op.execute(PROVIDER_SQL)
    op.execute(CASE_SQL)
    op.execute(CURRENT_SQL)
    op.execute(PROOFS_SQL)
    for view in (PROVIDER, CASE, PROOFS):
        op.execute(f"REVOKE ALL ON public.{view} FROM {EVERYONE}")
        op.execute(f"GRANT SELECT ON public.{view} TO {', '.join(_VIEW_READERS)}")
    for sql in (PROBLEM_SQL, AVAILABLE_SQL, FINGERPRINT_SQL, GUARDS_SQL, REPORT_SQL, ANSWER_SQL, READ_SQL, PERSON_SET_SQL,
                UNREAD_SQL):
        op.execute(sql)
    for table, guard in zip((PERSONS, REPORTS, ANSWERS), GUARDS, strict=True):
        op.execute(f"CREATE TRIGGER {table}_record BEFORE INSERT ON public.{table} FOR EACH ROW EXECUTE FUNCTION {guard}")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(EXECUTORS)} FROM {EVERYONE}")
    for function, roles in EXECUTORS.items():
        if roles:
            op.execute(f"GRANT EXECUTE ON FUNCTION {function} TO {', '.join(roles)}")
    op.execute(f"ALTER TABLE public.{_M157.RECORDS} ALTER COLUMN finding_id DROP NOT NULL, "
               f"ADD CONSTRAINT {_M157.RECORDS}_finding CHECK (finding_id IS NOT NULL "
               "OR (provider = 'razorpay' AND kind = 'dispute' AND status = 'closed'))")
    for sql in (BLOCK_ROWS_NEW, MONITOR_NEW, RZ_RECORD_NEW, OWNER_RECORD_NEW):
        op.execute(sql)
    _M157._definers_intact(f"{revision} stopped", (_M157.BLOCK_ROWS, _M157.MONITOR, _M157.RZ_RECORD, _M157.OWNER_RECORD))
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(f"LOCK TABLE {', '.join(f'public.{t}' for t in (*NEW_TABLES, _M157.RECORDS))} IN ACCESS EXCLUSIVE MODE")
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.{REPORTS}) OR EXISTS (SELECT 1 FROM public.{PERSONS})
               OR EXISTS (SELECT 1 FROM public.{_M157.RECORDS} WHERE finding_id IS NULL) THEN
                RAISE EXCEPTION 'downgrade of {revision} refused: a report, a person''s entry or a record without a finding '
                                'exists (nothing was changed)';
            END IF;
        END $$
    """)
    for sql in (_M157.BLOCK_ROWS_NEW, _M157.MONITOR_NEW, _replaces(_M157.RZ_RECORD_SQL), _replaces(_M157.OWNER_RECORD_SQL),
                _M157.VIEW_NEW):
        op.execute(sql)
    op.execute(f"ALTER TABLE public.{_M157.RECORDS} DROP CONSTRAINT {_M157.RECORDS}_finding, "
               "ALTER COLUMN finding_id SET NOT NULL")
    op.execute(f"DROP FUNCTION {UNREAD}")
    op.execute(f"DROP VIEW public.{PROOFS}")
    op.execute(f"DROP VIEW public.{CASE}")
    op.execute(f"DROP VIEW public.{PROVIDER}")
    op.execute(f"DROP FUNCTION {', '.join((*_FOR_APP, FINGERPRINT, PERSON_SET, AVAILABLE, OUTSIDE, OUTSIDE_AT))}")
    op.execute(f"DROP TABLE {', '.join(f'public.{t}' for t in (ENDS, ANSWERS, REPORTS, PERSONS))}")
    op.execute(f"DROP FUNCTION {', '.join((PROBLEM, *GUARDS))}")
    _M113._action_check(OLD_ACTIONS, valid=False)  # challenges already issued for the actions stay as history (0113)
