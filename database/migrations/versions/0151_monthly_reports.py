"""Monthly financial reports and agency statements (features 7.9 and 12.6; owner decisions A10, A12, Q-13, 2026-12-16).

Revision ID: 0151
Revises: 0150

INFORMATION ONLY. Nothing here moves, approves, exports or pays money, and no report is an invoice.

What is stored, and how (Q-13)
* A report is a month (or a custom range of whole days) in Asia/Kolkata, stored as exact UTC instants
  [00:00 IST of the first day, 00:00 IST of the day after the last day). IST has had no daylight saving since 1945, so
  the fixed offset +05:30 is used (no time-zone database is read).
* The server makes the figures once, in ONE SQL statement (one snapshot), as canonical JSON text, and a CSV from that
  same JSON. Both are stored as text with their own SHA-256 (CHECK = sha256(body)); the site builds the PDF from the
  stored version and prints the report id, version and hash. The site adds nothing up.
* Each version has a random report id. A restore that reissues a version number can never pass for the old one.
* Amounts count in the month their ledger entry is posted (ledger_entries.posted_at), so a late refund or a final rate
  never changes an older month; closing = next opening. A month is generated only after a grace period (24 h) past its
  end, and a monthly report whose opening differs from the previous month's stored closing is refused and alerted.
* A correction is a new version, never an edit: recorded owner account, passkey (step-up action report.correct),
  reason of 10-500 characters. The older versions stay and stay readable. The same figures again create nothing.
* A report that does not reconcile with the ledger is NOT stored: the code 'not_reconciled' is returned and an alert is
  written (source reports, kind report_not_reconciled).
* Single amounts carry their status: final, provisional (a foreign donation, and a rupee one paid through Stripe: Q-115,
  0122; the rows booked at the recorded rate stay so, the change to the final rate has rows of its own), exported (a payout line
  in an export file: never "paid"), recorded (an agency payment an administrator wrote down by hand, 0106: HyperChat's
  record, not the bank's confirmation), as_of (a position read at generation time) or unavailable. A source that is not
  on main yet is listed as unavailable with what it waits for, never as 0. The final rate (0122) and the held account
  (0123) ship switched off: until the first switch-on, record or move before the period's end they are unavailable too.
* fx_settlement_adjustment (0098) is a memo of the rate change that fx_final_share (0122) books in the shares: its note
  says not to add both.
* The final rate and held money (0122, 0123): a donation is settled when its shares are final (its record in
  ledger_fx_share_settlements), not when 0098 recorded a rate. Money moved to the held account leaves the creator's, the
  platform's and the TDS shares and stands in `held`, so a donation's gross equals the four together. More checks
  compare the held money and each share's change to the final rate with their own records, per donation, and want an
  accrual for every commission entry. Rejected donations whose
  money is still in the shares are counted apart (as_of: the moderation status is read when the version is made).

Objects
* report_settings    no row = off. The database owner writes it by hand; no runtime role can.
* report_versions    append-only for every role, the owner too. SELECT: hyperchat_readonly only.
* report_build_platform / report_build_agency  STABLE builders (internal, EXECUTE nobody). report_compose wraps them.
* report_generate_core (internal) and its two doors: report_generate_month (hyperchat_ledger, the timer; safe to run
  repeatedly) and report_request_range (hyperchat_app, a signed-in administrator, whole completed IST days, at most 366).
  report_due() lists the months that still lack a report (hyperchat_ledger).
* report_correct     hyperchat_app; owner + passkey.
* report_admin_list / report_admin_get   signed-in administrators. agency_statement_list / agency_statement_get   the
  signed-in agency's own statements only; agency_portal_access decides: full = all, restricted = periods that began
  before the closure, none = the same answer as not found.

The administrator named to report_request_range, report_admin_list and report_admin_get must be active, still an
administrator and hold a live session (owner decision 2026-12-23), read against the actual clock: a session that ended
while the calling transaction was open does not count. The three refuse any transaction that is not READ COMMITTED (an
older snapshot could miss a session that was ended). Every time a report stores or counts by stays as it was.
report_request_range checks again after its wait for the report's lock and, right before the insert, holds the account's
row and one live session of it until commit: a session or an account that ended while the request waited stores nothing.
Remaining risk: no session is named to these functions, so what is held is SOME live session of that administrator, not
necessarily the request's own; and a taken-over API can still name another administrator who is signed in at that
moment. Nothing here proves that this administrator asked for the report.

Agency payments count in the month they were RECORDED, a void in the month it was recorded (both tables are append-only),
so neither changes an older month.

Real, test and unclassified accounts (owner decision 2026-12-23), platform report only
* Every figure is printed for all_accounts (the only figures that were there before) and once per category. The marks
  are the stored ones and nothing else: a creator's newest creator_classification_events row (0110), an agency's
  agencies.classification (0108); no mark = unclassified, never real. No name, address or pattern is looked at.
* Donation money, provisional rates and exported payouts follow the creator's mark, agency payments the agency's. A
  commission entry belongs to both: where the two marks differ it stands in creator_and_agency_marks_differ alone.
* The marks are read when a version is made, not as they were at the donation: accounts are created unmarked, so a mark
  at donation time would leave a test account outside the test figures for good. A stored version never changes. The
  running figures per category are stored with it (opening_by_account, closing_by_account), and a later report whose
  opening differs from the stored closing, or a corrected version whose closing differs from version 1, prints both
  amounts (changed_since_an_earlier_report). A custom range has no previous report to compare with.
* The categories must add up to every total (a reconciliation check): otherwise nothing is stored and an alert is
  written. No ledger record is changed.
* An agency's own statement never shows or reads a mark.

An agency's opening and closing include what the final rate and rejected donations moved, each on a line of its own. The
commission_position and invoicing_position lines are 0080's and 0074's own figures: a rejected donation's commission stands
there as on_hold_donation_not_approved, also after its money was moved.

Agency statements never carry creator earnings, viewer data, fee_bp, applied_bp, streamer or donation ids. They list the
affiliated creators with their AGREED rate (names only) and show commission only as agency totals.

Downgrade refuses while any report exists. No role is created; the timer's login role is a later decision.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0151"
down_revision = "0150"
branch_labels = None
depends_on = None


def _load(name: str):
    path = (pathlib.Path(__file__).parent / name).resolve()
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem}_for_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _previous(name: str):
    """`name` as the newest earlier migration that defines it at module level, whatever the chain (a role or an
    action added in between is never missed)."""
    here = pathlib.Path(__file__)
    for path in sorted(here.parent.glob("[0-9]*_*.py"), reverse=True):
        if path.name[:4] >= revision[:4] or f"\n{name} = " not in path.read_text(encoding="utf-8"):
            continue
        return getattr(_load(path.name), name)
    raise RuntimeError(f"no earlier {name}")


M = _load("0090_ledger_payout_batches.py")
_ROLES = _load("../runtime_roles.py")  # the one role register (L-R1)
RUNTIME = _ROLES.ALL_RUNTIME
EVERYONE = _ROLES.everyone()
OLD_ACTIONS = tuple(_previous("ACTIONS"))
CORRECT_ACTION = "report.correct"
assert CORRECT_ACTION not in OLD_ACTIONS
ACTIONS = OLD_ACTIONS + (CORRECT_ACTION,)  # app.stepup.canonical.ACTIONS
DEFINER = M.DEFINER
POLICY_NOW = M.POLICY_NOW
GRACE = "24 hours"
MAX_DAYS = 366
FORMAT = "report-1"
SOURCE = "reports"

# what a report cannot show yet: the section and what it waits for, in words (never zero, never paid)
PLATFORM_WAITS = (
    # never a migration number: a stored report outlives the plan
    ("provider_fees", "a record of the fees of the payment providers"),
    ("international_transfer_expenses", "a record of the transfer expenses"),
    ("creator_reserves", "a record of the reserves per creator"),
    ("creator_payouts_paid", "the payout result import"),
    ("outstanding_creator_liabilities", "a record of what is owed to creators"),
    ("outstanding_agency_liabilities", "a record of what is owed to agencies"),
    ("unreconciled_transactions", "a record of transactions without a match"),
    ("net_platform_earnings", "the fees and expenses above"),
)

NEW_TABLES = ("report_settings", "report_versions")
INTERNAL = (
    "public.report_enabled()", "public.report_ist_start(date)", "public.report_csv_cell(text)",
    "public.report_csv_amount(text)", "public.report_csv(jsonb)", "public.report_build_platform(timestamptz, timestamptz)",
    "public.report_build_agency(uuid, timestamptz, timestamptz)",
    "public.report_compose(text, uuid, date, date)", "public.report_alert(text, text, text, jsonb)",
    "public.report_actor_ok(uuid)", "public.report_agency_cutoff(uuid)",
    "public.report_generate_core(text, uuid, date, date, timestamptz, text, uuid)",
)
LEDGER_FNS = ("public.report_generate_month(text, uuid, date)", "public.report_due(timestamptz)")
APP_FNS = ("public.report_request_range(uuid, text, uuid, date, date)", "public.report_correct(uuid, text)",
           "public.report_admin_list(uuid, text, uuid, integer, integer)", "public.report_admin_get(uuid, uuid)",
           "public.agency_statement_list(uuid, integer, integer)", "public.agency_statement_get(uuid, uuid)")
ALL_FNS = INTERNAL + LEDGER_FNS + APP_FNS


def _q(names) -> str:
    return ", ".join(f"'{n}'" for n in names)


def _action_check(actions, valid: bool = True) -> None:  # this module's own op (the head tests record it)
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    op.execute(f"ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({_q(actions)})){'' if valid else ' NOT VALID'}")


# the first statement of the three functions that name an administrator
READ_COMMITTED = """IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'an administrator session is checked in a READ COMMITTED transaction only'
                USING ERRCODE = 'invalid_transaction_state';
        END IF;"""


def _sql(text: str) -> str:
    return (text.replace("@@READ_COMMITTED@@", READ_COMMITTED).replace("@@DEFINER@@", DEFINER)
            .replace("@@POLICY_NOW@@", POLICY_NOW).replace("@@GRACE@@", GRACE))


TABLES_SQL = f"""
    CREATE TABLE public.report_settings (
        singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
        enabled boolean NOT NULL DEFAULT false,
        changed_at timestamptz NOT NULL DEFAULT now(),
        changed_by text NOT NULL DEFAULT session_user
    );
    CREATE TABLE public.report_versions (
        report_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        kind text NOT NULL CHECK (kind IN ('platform', 'agency')),
        agency_id uuid REFERENCES public.agencies(id) ON DELETE RESTRICT,
        from_date date NOT NULL,
        to_date date NOT NULL,
        period_start timestamptz NOT NULL,
        period_end timestamptz NOT NULL,
        period_kind text NOT NULL CHECK (period_kind IN ('month', 'range')),
        version integer NOT NULL CHECK (version >= 1),
        format_version text NOT NULL CHECK (format_version = '{FORMAT}'),
        data_json text NOT NULL CHECK (octet_length(data_json) BETWEEN 2 AND 4000000),
        data_sha256 text NOT NULL CHECK (data_sha256 ~ '^[0-9a-f]{{64}}$'),
        csv_body text NOT NULL CHECK (octet_length(csv_body) BETWEEN 1 AND 4000000),
        csv_sha256 text NOT NULL CHECK (csv_sha256 ~ '^[0-9a-f]{{64}}$'),
        ledger_high_water bigint NOT NULL CHECK (ledger_high_water >= 0),
        generated_by text NOT NULL CHECK (generated_by IN ('timer', 'admin', 'owner_correction')),
        actor_user_id uuid,
        grant_id uuid,
        reason text,
        generated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        recorded_by text NOT NULL DEFAULT session_user,
        CONSTRAINT report_versions_scope CHECK ((kind = 'agency') = (agency_id IS NOT NULL)),
        CONSTRAINT report_versions_days CHECK (to_date >= from_date AND to_date - from_date < {MAX_DAYS}),
        CONSTRAINT report_versions_bounds CHECK (
            period_start = (from_date::timestamp AT TIME ZONE 'UTC') - interval '5 hours 30 minutes'
            AND period_end = (((to_date + 1)::timestamp) AT TIME ZONE 'UTC') - interval '5 hours 30 minutes'),
        CONSTRAINT report_versions_month CHECK ((period_kind = 'month') = (
            extract(day FROM from_date) = 1 AND to_date = (from_date + interval '1 month')::date - 1)),
        CONSTRAINT report_versions_hash CHECK (
            data_sha256 = encode(sha256(convert_to(data_json, 'UTF8')), 'hex')
            AND csv_sha256 = encode(sha256(convert_to(csv_body, 'UTF8')), 'hex')),
        CONSTRAINT report_versions_origin CHECK (
            (version = 1 AND reason IS NULL AND generated_by IN ('timer', 'admin') AND grant_id IS NULL
             AND ((generated_by = 'admin') = (actor_user_id IS NOT NULL)))
            OR (version > 1 AND generated_by = 'owner_correction' AND actor_user_id IS NOT NULL
                AND grant_id IS NOT NULL AND reason IS NOT NULL
                AND char_length(btrim(reason)) BETWEEN 10 AND 500))
    );
    CREATE UNIQUE INDEX report_versions_identity ON public.report_versions
        (kind, COALESCE(agency_id, '00000000-0000-0000-0000-000000000000'::uuid), from_date, to_date, version);
    CREATE INDEX report_versions_agency_idx ON public.report_versions (agency_id, to_date DESC) WHERE agency_id IS NOT NULL
"""

# ── internal helpers ─────────────────────────────────────────────────────────────────────────────────────────────

HELPERS_SQL = r"""
    CREATE FUNCTION public.report_enabled() RETURNS boolean LANGUAGE sql STABLE @@DEFINER@@ AS $$
        SELECT COALESCE((SELECT s.enabled FROM public.report_settings s LIMIT 1), false)
    $$;
    CREATE FUNCTION public.report_ist_start(p_day date) RETURNS timestamptz LANGUAGE sql IMMUTABLE @@DEFINER@@ AS $$
        SELECT (p_day::timestamp AT TIME ZONE 'UTC') - interval '5 hours 30 minutes'
    $$;
    -- administrators only: active, still an administrator, and signed in now (a live session of that same account).
    -- The timer never comes here (it names nobody) and neither does an agency. Asked only by the functions that write a
    -- report, which are VOLATILE; the two STABLE reads ask admin_session_present (0122), or they could still answer a
    -- session that ended while their statement ran.
    CREATE FUNCTION public.report_actor_ok(p_actor uuid) RETURNS boolean LANGUAGE sql STABLE @@DEFINER@@ AS $$
        SELECT p_actor IS NOT NULL AND EXISTS (
            SELECT 1 FROM public.sessions live JOIN public.users person ON person.id = live.user_id
            WHERE person.id = p_actor AND person.role = 'admin' AND person.is_active
              AND live.revoked_at IS NULL
              AND live.idle_expires_at > clock_timestamp()
              AND live.absolute_expires_at > clock_timestamp())
    $$;
    -- CSV cell of free text: line breaks to a space, a leading = + - @ tab becomes text (apostrophe), always quoted
    CREATE FUNCTION public.report_csv_cell(p_text text) RETURNS text LANGUAGE sql IMMUTABLE @@DEFINER@@ AS $$
        SELECT '"' || replace(CASE WHEN c ~ '^[=+@\t-]' THEN '''' || c ELSE c END, '"', '""') || '"'
        FROM (SELECT regexp_replace(COALESCE(p_text, ''), '[\r\n]+', ' ', 'g') AS c) s
    $$;
    CREATE FUNCTION public.report_csv_amount(p_text text) RETURNS text LANGUAGE plpgsql IMMUTABLE @@DEFINER@@ AS $$
    BEGIN
        IF p_text IS NULL THEN RETURN ''; END IF;
        IF p_text !~ '^-?[0-9]{1,18}$' THEN
            RAISE EXCEPTION 'a report amount is an integer' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        RETURN p_text;
    END $$;
    CREATE FUNCTION public.report_csv(p_data jsonb) RETURNS text LANGUAGE sql IMMUTABLE @@DEFINER@@ AS $$
        SELECT E'# HYPERCHAT REPORT - INFORMATION ONLY - NOT AN INVOICE - THIS REPORT MAKES NO PAYMENT - format=report-1\n'
            || E'section,key,currency,status,amount_minor,amount_inr_paise,note\n'
            || COALESCE(string_agg(
                   public.report_csv_cell(l.value ->> 'section') || ',' || public.report_csv_cell(l.value ->> 'key') || ','
                   || public.report_csv_cell(l.value ->> 'currency') || ',' || public.report_csv_cell(l.value ->> 'status')
                   || ',' || public.report_csv_amount(l.value ->> 'amount_minor')
                   || ',' || public.report_csv_amount(l.value ->> 'amount_inr_paise')
                   || ',' || public.report_csv_cell(l.value ->> 'note') || E'\n', '' ORDER BY l.ordinality), '')
        FROM jsonb_array_elements(p_data -> 'lines') WITH ORDINALITY AS l(value, ordinality)
    $$;
    -- one alert per kind and key (the caller holds the report's lock): ids, codes and counts only
    CREATE FUNCTION public.report_alert(p_kind text, p_key text, p_severity text, p_context jsonb) RETURNS void
    LANGUAGE plpgsql @@DEFINER@@ AS $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.source = 'reports'
                       AND a.context ->> 'kind' = p_kind AND a.context ->> 'key' = p_key) THEN
            INSERT INTO public.system_alerts (source, severity, message, context)
            VALUES ('reports', p_severity, p_kind,
                    jsonb_strip_nulls(p_context || jsonb_build_object('kind', p_kind, 'key', p_key)));
        END IF;
    END $$
"""

# 0122's CONVERTED: the INR of a foreign donation, and of every one paid through Stripe, waits for the final rate (Q-115)
_CONVERTED = "({0}.currency <> 'INR' OR {0}.provider = 'stripe')"
_FINAL_KINDS = "('fx_settlement_adjustment', 'fx_final_share', 'fx_refund_difference')"  # 0083 / 0098, 0122


def _wait_lines(waits) -> str:
    rows = ", ".join(f"('{section}', '{wait}')" for section, wait in waits)
    return (f"SELECT jsonb_build_object('section', w.section, 'key', w.section, 'currency', '', 'status', 'unavailable', "
            f"'amount_minor', NULL, 'amount_inr_paise', NULL, 'note', 'not available yet - waits for ' || w.wait) AS line, "
            f"w.section AS sort_key FROM (VALUES {rows}) AS w(section, wait)")


# agency payment records (0106) up to the period's end; INR is always listed, so "none" is a real zero
_PAID_CTES = r"""pc AS (
            SELECT 'INR' AS currency
            UNION SELECT p.currency FROM public.agency_invoice_payments p WHERE p.recorded_at < p_end@@ONLY@@
        ), paid AS (
            SELECT pc.currency,
                   COALESCE(sum(p.amount_minor) FILTER (WHERE p.recorded_at >= p_start), 0)::bigint AS recorded,
                   COALESCE(sum(p.amount_minor) FILTER (WHERE v.voided_at >= p_start AND v.voided_at < p_end), 0)::bigint AS voided,
                   COALESCE(sum(p.amount_minor) FILTER (WHERE v.voided_at IS NULL OR v.voided_at >= p_end), 0)::bigint AS standing
            FROM pc LEFT JOIN public.agency_invoice_payments p ON p.currency = pc.currency AND p.recorded_at < p_end@@ONLY@@
            LEFT JOIN public.agency_invoice_payment_voids v ON v.payment_id = p.id
            GROUP BY pc.currency
        ), """
_PAID_LINES = r"""SELECT jsonb_build_object('section', 'agency_payments', 'key', k.key, 'currency', paid.currency,
                       'status', 'recorded', 'amount_minor', k.minor::text, 'amount_inr_paise', NULL,
                       'note', 'recorded by hand - not confirmed by the bank'), @@ORD@@ || paid.currency || '/' || k.ord
            FROM paid CROSS JOIN LATERAL (VALUES
                ('recorded_in_period', paid.recorded, 1), ('voided_in_period', paid.voided, 2),
                ('recorded_and_not_voided_at_period_end', paid.standing, 3)) AS k(key, minor, ord)"""


# what the final rate and rejected donations moved, once over all accounts and once per category (alias e)
_MOVED = {  # column -> (section, key, the entries, only the period's own)
    "fx_in": ("fx_adjustments_final", "gross_changed_by_the_final_rate_in_period", "fx_final_share", "gross", True),
    "fx_all": ("fx_adjustments_final", "gross_changed_by_the_final_rate_cumulative", "fx_final_share", "gross", False),
    "rd_in": ("fx_adjustments_final", "refund_difference_in_period", "fx_refund_difference", "fx", True),
    "rd_all": ("fx_adjustments_final", "refund_difference_cumulative", "fx_refund_difference", "fx", False),
    "held_in": ("held_funds_rejected_donations", "moved_in_period", "held_move", "held", True),
    "held_all": ("held_funds_rejected_donations", "held_at_period_end", "held_move", "held", False),
}
_MOVED_COLUMNS = ", ".join(
    f"COALESCE(sum(e.amount_inr_paise) FILTER (WHERE e.entry_kind = '{kind}' AND e.component = '{component}'"
    f"{' AND NOT e.opening' if period else ''}), 0)::bigint AS {name}"
    for name, (_, _, kind, component, period) in _MOVED.items())
_MOVED_KEYS = ", ".join(
    f"('{section}', '{key}', COALESCE(mv.{name}, 0), av.{'held' if section.startswith('held') else 'rate'}, {n})"
    for n, (name, (section, key, *_)) in enumerate(_MOVED.items(), 1))


def _moved_line(whose: str, order: str) -> str:
    return (f"jsonb_build_object('section', k.section || '/' || {whose}, 'key', k.key, 'currency', 'INR', 'status', "
            "CASE k.section WHEN 'fx_adjustments_final' THEN 'final_settlement_adjustment' ELSE 'held' END, "
            "'amount_minor', NULL, 'amount_inr_paise', k.inr::text, 'note', CASE k.section WHEN 'fx_adjustments_final' "
            "THEN 'can be negative' ELSE 'kept apart from every share - a refund lowers it at the next move' END), " + order)


_REJECTED_NOTE = ("'donations ' || count(rj.donation_id)::text || ' - of these already exported for payment ' || "
                  "count(rj.donation_id) FILTER (WHERE rj.paid)::text || "
                  "' - negative while a refund of held money is not moved yet - read when the report was made'")
_NOTE_G = ("CASE g.entry_kind WHEN 'component_reversal' THEN 'reversal - subtract from the recognized row of this component' "
           "WHEN 'fx_settlement_adjustment' THEN 'memo - fx_final_share books the same rate change, do not add both' "
           "WHEN 'fx_final_share' THEN 'add to the recognized row of this component - can be negative' "
           "WHEN 'held_move' THEN 'add to the recognized row of this component - negative when moved out of a share' "
           "ELSE '' END")

BUILD_PLATFORM_SQL = r"""
    CREATE FUNCTION public.report_build_platform(p_start timestamptz, p_end timestamptz) RETURNS jsonb
    LANGUAGE plpgsql STABLE @@DEFINER@@ AS $$
    DECLARE v jsonb;
    BEGIN
        WITH e AS MATERIALIZED (
            SELECT l.id, l.donation_id, l.streamer_id, l.agreement_id, l.provider, l.currency::text AS currency,
                   l.entry_kind, l.component, l.amount_minor, l.amount_inr_paise, l.source_version,
                   (l.posted_at < p_start) AS opening
            FROM public.ledger_entries l WHERE l.posted_at < p_end
        ), whose(cat, ord) AS (
            VALUES ('real_accounts', 1), ('test_accounts', 2), ('unclassified_accounts', 3),
                   ('creator_and_agency_marks_differ', 4)  -- commission only: it belongs to a creator and an agency
        ), cm AS MATERIALIZED (  -- a creator's mark is its newest event (0110); no event = unclassified
            SELECT DISTINCT ON (ev.streamer_id) ev.streamer_id, ev.classification || '_accounts' AS cat
            FROM public.creator_classification_events ev ORDER BY ev.streamer_id, ev.id DESC
        ), am AS MATERIALIZED (  -- an agency's mark is agencies.classification (0108); NULL = unclassified
            SELECT ag.id AS agency_id, COALESCE(ag.classification, 'unclassified') || '_accounts' AS cat
            FROM public.agencies ag
        ), ec AS MATERIALIZED (  -- each entry in exactly one category (the totals below read e, never this)
            SELECT e.*, CASE WHEN e.component <> 'commission' THEN w.creator WHEN w.creator = w.agency THEN w.creator
                             ELSE 'creator_and_agency_marks_differ' END AS cat
            FROM e LEFT JOIN cm ON cm.streamer_id = e.streamer_id
            LEFT JOIN public.agency_affiliations af ON af.id = e.agreement_id  -- 0073: a commission's agreement
            LEFT JOIN am ON am.agency_id = af.agency_id
            CROSS JOIN LATERAL (SELECT COALESCE(cm.cat, 'unclassified_accounts') AS creator,
                                       COALESCE(am.cat, 'unclassified_accounts') AS agency) w
        ), gs AS (
            SELECT ec.provider, ec.currency, ec.entry_kind, ec.component, ec.cat,
                   COALESCE(sum(ec.amount_minor) FILTER (WHERE ec.opening), 0)::bigint AS o_minor,
                   COALESCE(sum(ec.amount_minor) FILTER (WHERE NOT ec.opening), 0)::bigint AS m_minor,
                   COALESCE(sum(ec.amount_minor), 0)::bigint AS c_minor,
                   COALESCE(sum(ec.amount_inr_paise) FILTER (WHERE ec.opening), 0)::bigint AS o_inr,
                   COALESCE(sum(ec.amount_inr_paise) FILTER (WHERE NOT ec.opening), 0)::bigint AS m_inr,
                   COALESCE(sum(ec.amount_inr_paise), 0)::bigint AS c_inr
            FROM ec GROUP BY ec.provider, ec.currency, ec.entry_kind, ec.component, ec.cat
        ), g AS (
            SELECT e.provider, e.currency, e.entry_kind, e.component, count(*) AS n,
                   COALESCE(sum(e.amount_minor) FILTER (WHERE e.opening), 0)::bigint AS o_minor,
                   COALESCE(sum(e.amount_minor) FILTER (WHERE NOT e.opening), 0)::bigint AS m_minor,
                   COALESCE(sum(e.amount_minor), 0)::bigint AS c_minor,
                   COALESCE(sum(e.amount_inr_paise) FILTER (WHERE e.opening), 0)::bigint AS o_inr,
                   COALESCE(sum(e.amount_inr_paise) FILTER (WHERE NOT e.opening), 0)::bigint AS m_inr,
                   COALESCE(sum(e.amount_inr_paise), 0)::bigint AS c_inr,
                   count(*) FILTER (WHERE e.opening) AS n_open
            FROM e GROUP BY e.provider, e.currency, e.entry_kind, e.component
        ), i AS (  -- L1 per donation (not netted across donations): gross = creator + tds + platform, and in the reversal;
                   -- 0123: what a held_move takes out of the three stands in `held`, so the first sum has it too
            SELECT COALESCE(sum(e.amount_minor) FILTER (WHERE e.entry_kind <> 'component_reversal' AND e.component = 'gross'), 0) AS gm,
                   COALESCE(sum(e.amount_minor) FILTER (WHERE e.entry_kind <> 'component_reversal'
                                                        AND e.component IN ('creator', 'tds', 'platform', 'held')), 0) AS pm,
                   COALESCE(sum(e.amount_inr_paise) FILTER (WHERE e.entry_kind <> 'component_reversal' AND e.component = 'gross'), 0) AS gi,
                   COALESCE(sum(e.amount_inr_paise) FILTER (WHERE e.entry_kind <> 'component_reversal'
                                                            AND e.component IN ('creator', 'tds', 'platform', 'held')), 0) AS pinr,
                   COALESCE(sum(e.amount_minor) FILTER (WHERE e.entry_kind = 'component_reversal' AND e.component = 'gross'), 0) AS rgm,
                   COALESCE(sum(e.amount_minor) FILTER (WHERE e.entry_kind = 'component_reversal'
                                                        AND e.component IN ('creator', 'tds', 'platform')), 0) AS rpm,
                   COALESCE(sum(e.amount_inr_paise) FILTER (WHERE e.entry_kind = 'component_reversal' AND e.component = 'gross'), 0) AS rgi,
                   COALESCE(sum(e.amount_inr_paise) FILTER (WHERE e.entry_kind = 'component_reversal'
                                                            AND e.component IN ('creator', 'tds', 'platform')), 0) AS rpinr
            FROM e GROUP BY e.donation_id
        ), chk AS (
            SELECT COALESCE((SELECT bool_and(i.gm = i.pm AND i.gi = i.pinr AND i.rgm = i.rpm AND i.rgi = i.rpinr) FROM i), true)
                  AS identity_ok
        ), dn AS (  -- an independent source (L4): each recognized gross is its donation's own amount_inr
            SELECT COALESCE(bool_and((q.gi = (d.amount_inr * 100)::bigint) IS TRUE), true) AS ok
            FROM (SELECT e.donation_id, sum(e.amount_inr_paise) AS gi FROM e
                  WHERE e.entry_kind = 'gross_recognized' GROUP BY e.donation_id) q
            LEFT JOIN public.donations d ON d.id = q.donation_id
        ), hm AS (  -- 0123's own record of each step: the held money of a donation is what its newest record says
            SELECT COALESCE(bool_and((q.minor = r.held_minor AND q.inr = r.held_inr_paise) IS TRUE), true)
                   AND NOT EXISTS (SELECT 1 FROM public.ledger_held_moves m WHERE m.moved_at < p_end  -- a step without entries
                                   AND NOT EXISTS (SELECT 1 FROM e WHERE e.donation_id = m.donation_id
                                                   AND e.entry_kind = 'held_move' AND e.source_version = m.id)) AS ok
            FROM (SELECT e.donation_id, max(e.source_version) AS step,
                         COALESCE(sum(e.amount_minor) FILTER (WHERE e.component = 'held'), 0) AS minor,
                         COALESCE(sum(e.amount_inr_paise) FILTER (WHERE e.component = 'held'), 0) AS inr
                  FROM e WHERE e.entry_kind = 'held_move' GROUP BY e.donation_id) q
            LEFT JOIN public.ledger_held_moves r ON r.id = q.step AND r.donation_id = q.donation_id
        ), fr AS (  -- 0122's own record: the change of the gross and of each share to the final rate
            SELECT COALESCE(bool_and((COALESCE(q.g, 0) = r.gross_change_paise AND COALESCE(q.c, 0) = r.creator_change_paise
                                      AND COALESCE(q.t, 0) = r.tds_change_paise AND COALESCE(q.p, 0) = r.platform_change_paise
                                      AND COALESCE(q.k, 0) = r.commission_change_paise) IS TRUE), true) AS ok
            FROM (SELECT e.donation_id, sum(e.amount_inr_paise) FILTER (WHERE e.component = 'gross') AS g,
                         sum(e.amount_inr_paise) FILTER (WHERE e.component = 'creator') AS c,
                         sum(e.amount_inr_paise) FILTER (WHERE e.component = 'tds') AS t,
                         sum(e.amount_inr_paise) FILTER (WHERE e.component = 'platform') AS p,
                         sum(e.amount_inr_paise) FILTER (WHERE e.component = 'commission') AS k
                  FROM e WHERE e.entry_kind = 'fx_final_share' GROUP BY e.donation_id) q
            FULL JOIN (SELECT f.* FROM public.ledger_fx_share_settlements f
                       WHERE f.settled_at < p_end) r ON r.donation_id = q.donation_id  -- a record without entries too
        ), ca AS (  -- every commission entry has an accrual of its donation and partnership, also of an unknown one
            SELECT NOT EXISTS (SELECT 1 FROM e WHERE e.component = 'commission'
                               AND NOT EXISTS (SELECT 1 FROM public.agency_commission_accruals a
                                               WHERE a.donation_id = e.donation_id
                                                 AND a.affiliation_id = e.agreement_id)) AS ok
        ), av AS (  -- both ship switched off: before the first switch-on, record or move there is no figure, not a 0
            SELECT EXISTS (SELECT 1 FROM public.ledger_fx_shares_switch w WHERE w.enabled AND w.changed_at < p_end)
                   OR EXISTS (SELECT 1 FROM public.ledger_fx_share_settlements w WHERE w.settled_at < p_end)
                   OR EXISTS (SELECT 1 FROM e WHERE e.entry_kind IN ('fx_final_share', 'fx_refund_difference')) AS rate,
                   EXISTS (SELECT 1 FROM public.ledger_held_funds_switch w WHERE w.enabled AND w.changed_at < p_end)
                   OR EXISTS (SELECT 1 FROM e WHERE e.entry_kind = 'held_move') AS held
        ), mv AS (
            SELECT @@MOVED_E@@ FROM e
        ), mvs AS (
            SELECT e.cat, @@MOVED_E@@ FROM ec e GROUP BY e.cat
        ), rj AS MATERIALIZED (  -- rejected now, its money still in the shares (0123's walker is off, or it does not move it)
            SELECT q.*, public.ledger_payout_exported(q.donation_id, p_end) AS paid
            FROM (SELECT ec.donation_id, ec.cat,
                         sum(CASE ec.entry_kind WHEN 'component_reversal' THEN -ec.amount_inr_paise
                                                ELSE ec.amount_inr_paise END)::bigint AS inr
                  FROM ec JOIN public.donations d ON d.id = ec.donation_id AND d.moderation_status = 'rejected'
                  WHERE ec.component IN ('creator', 'tds', 'platform') GROUP BY ec.donation_id, ec.cat) q
            WHERE q.inr <> 0
        ), fx AS (
            -- every recognized donation of 0122's CONVERTED is provisional until its shares are final (the same rule as
            -- ledger_fx_unsettled, which reads 0098's record); ledger_fx_provisional holds Stripe's alone
            SELECT COALESCE(sum(x.amount_inr_paise) FILTER (WHERE NOT x.opening), 0)::bigint AS prov_inr,
                   count(*) FILTER (WHERE NOT EXISTS (SELECT 1 FROM public.ledger_fx_share_settlements s
                                                      WHERE s.donation_id = x.donation_id
                                                        AND s.settled_at < p_end)) AS unsettled
            FROM e x WHERE x.entry_kind = 'gross_recognized' AND @@CONVERTED_X@@
        ), fxs AS (
            SELECT x.cat, COALESCE(sum(x.amount_inr_paise) FILTER (WHERE NOT x.opening), 0)::bigint AS prov_inr,
                   count(*) FILTER (WHERE NOT EXISTS (SELECT 1 FROM public.ledger_fx_share_settlements s
                                                      WHERE s.donation_id = x.donation_id
                                                        AND s.settled_at < p_end)) AS unsettled
            FROM ec x WHERE x.entry_kind = 'gross_recognized' AND @@CONVERTED_X@@ GROUP BY x.cat
        ), act AS (
            SELECT count(DISTINCT e.donation_id) AS n, count(DISTINCT e.streamer_id) AS who
            FROM e WHERE e.entry_kind = 'gross_recognized' AND NOT e.opening
        ), acts AS (
            SELECT ec.cat, count(DISTINCT ec.donation_id) AS n, count(DISTINCT ec.streamer_id) AS who
            FROM ec WHERE ec.entry_kind = 'gross_recognized' AND NOT ec.opening GROUP BY ec.cat
        ), pxs AS (  -- an export's total is the sum of its batch's lines without an exclusion (0090, 0097: append-only)
            SELECT COALESCE(cm.cat, 'unclassified_accounts') AS cat,
                   COALESCE(sum(bl.amount_inr_paise) FILTER (WHERE p.recorded_at >= p_start), 0)::bigint AS in_period,
                   COALESCE(sum(bl.amount_inr_paise), 0)::bigint AS cumulative
            FROM public.ledger_payout_exports p
            JOIN public.ledger_payout_batch_lines bl ON bl.batch_id = p.batch_id AND bl.excluded_reason IS NULL
            LEFT JOIN cm ON cm.streamer_id = bl.streamer_id
            WHERE p.recorded_at < p_end GROUP BY 1
        ), paids AS (
            SELECT p.currency, COALESCE(am.cat, 'unclassified_accounts') AS cat,
                   COALESCE(sum(p.amount_minor) FILTER (WHERE p.recorded_at >= p_start), 0)::bigint AS recorded,
                   COALESCE(sum(p.amount_minor) FILTER (WHERE v.voided_at >= p_start AND v.voided_at < p_end), 0)::bigint AS voided,
                   COALESCE(sum(p.amount_minor) FILTER (WHERE v.voided_at IS NULL OR v.voided_at >= p_end), 0)::bigint AS standing
            FROM public.agency_invoice_payments p LEFT JOIN am ON am.agency_id = p.agency_id
            LEFT JOIN public.agency_invoice_payment_voids v ON v.payment_id = p.id
            WHERE p.recorded_at < p_end GROUP BY 1, 2
        ), splits AS (  -- every running figure per category, at the period's start and end (for the next report)
            SELECT 'ledger/' || gs.provider || '/' || gs.currency || '/' || gs.entry_kind || '/' || gs.component || '/'
                   || gs.cat AS k, gs.o_minor, gs.o_inr, gs.c_minor, gs.c_inr FROM gs
            UNION ALL
            SELECT 'payouts_exported/INR/' || pxs.cat, 0, pxs.cumulative - pxs.in_period, 0, pxs.cumulative FROM pxs
            UNION ALL
            SELECT 'agency_payments/' || paids.currency || '/' || paids.cat,
                   paids.standing - paids.recorded + paids.voided, 0, paids.standing, 0 FROM paids
        ), px AS (
            SELECT COALESCE(sum(p.total_inr_paise) FILTER (WHERE p.recorded_at >= p_start), 0)::bigint AS in_period,
                   COALESCE(sum(p.total_inr_paise), 0)::bigint AS cumulative,
                   count(*) FILTER (WHERE p.recorded_at >= p_start) AS n_period
            FROM public.ledger_payout_exports p WHERE p.recorded_at < p_end
        ), @@PAID_CTES@@ls AS (
            SELECT l.line, l.ord FROM (
                SELECT jsonb_build_object('section', 'ledger/all_accounts',
                           'key', g.provider || '/' || g.entry_kind || '/' || g.component || '/' || ph.phase,
                           'currency', g.currency, 'status', @@STATUS_G@@,
                           'amount_minor', (CASE ph.phase WHEN 'opening' THEN g.o_minor WHEN 'movement' THEN g.m_minor
                                            ELSE g.c_minor END)::text,
                           'amount_inr_paise', (CASE ph.phase WHEN 'opening' THEN g.o_inr WHEN 'movement' THEN g.m_inr
                                                ELSE g.c_inr END)::text,
                           'note', @@NOTE_G@@) AS line,
                       g.provider || '/' || g.currency || '/' || g.entry_kind || '/' || g.component || '/' || ph.ord AS ord
                FROM g CROSS JOIN (VALUES ('opening', 1), ('movement', 2), ('closing', 3)) AS ph(phase, ord)
            ) l
        ), extra AS (
            SELECT jsonb_build_object('section', 'activity/all_accounts', 'key', 'donations_recognized_in_period',
                       'currency', '', 'status', 'info', 'amount_minor', NULL, 'amount_inr_paise', NULL,
                       'note', 'donations ' || act.n::text || ' - creators ' || act.who::text) AS line, 'a0' AS ord
            FROM act
            UNION ALL
            SELECT jsonb_build_object('section', 'fx_provisional/all_accounts', 'key', 'provisional_inr_recognized_in_period',
                       'currency', 'INR', 'status', 'provisional', 'amount_minor', NULL,
                       'amount_inr_paise', (SELECT prov_inr FROM fx)::text, 'note', '') AS line, 'a1' AS ord
            UNION ALL
            SELECT jsonb_build_object('section', 'fx_provisional/all_accounts', 'key', 'records_not_yet_settled_at_period_end',
                       'currency', '', 'status', 'provisional', 'amount_minor', NULL, 'amount_inr_paise', NULL,
                       'note', 'records ' || (SELECT unsettled FROM fx)::text), 'a2'
            UNION ALL
            SELECT jsonb_build_object('section', 'payouts_exported/all_accounts', 'key', 'exported_in_period', 'currency', 'INR',
                       'status', 'exported', 'amount_minor', NULL, 'amount_inr_paise', (SELECT in_period FROM px)::text,
                       'note', 'files ' || (SELECT n_period FROM px)::text
                               || ' - exported for payment, payment is not confirmed'), 'a3'
            UNION ALL
            SELECT jsonb_build_object('section', 'payouts_exported/all_accounts', 'key', 'exported_cumulative', 'currency', 'INR',
                       'status', 'exported', 'amount_minor', NULL, 'amount_inr_paise', (SELECT cumulative FROM px)::text,
                       'note', 'exported for payment, payment is not confirmed'), 'a4'
            UNION ALL
            SELECT @@MOVED_LINE_ALL@@
            FROM mv CROSS JOIN av CROSS JOIN LATERAL (VALUES @@MOVED_KEYS_ALL@@) AS k(section, key, inr, shown, ord) WHERE k.shown
            UNION ALL
            SELECT jsonb_build_object('section', x.section, 'key', x.section, 'currency', '', 'status', 'unavailable',
                       'amount_minor', NULL, 'amount_inr_paise', NULL, 'note', x.note), 'y' || x.section
            FROM av CROSS JOIN LATERAL (VALUES
                ('fx_adjustments_final', av.rate, 'not available yet - no final rate is applied'),
                ('held_funds_rejected_donations', av.held, 'not available yet - the held account is not in use')
                ) AS x(section, shown, note) WHERE NOT x.shown
            UNION ALL
            SELECT jsonb_build_object('section', 'rejected_not_in_held_account/all_accounts', 'key', 'still_in_the_shares',
                       'currency', 'INR', 'status', 'as_of', 'amount_minor', NULL,
                       'amount_inr_paise', COALESCE(sum(rj.inr), 0)::text, 'note', @@REJECTED_NOTE@@), 'a7'
            FROM rj
            UNION ALL
            @@PAID_LINES@@
            UNION ALL
            @@WAITS@@
        ), sp AS (  -- the same lines once per category; a category without a figure is a real 0
            SELECT jsonb_build_object('section', 'ledger/' || w.cat,
                       'key', g.provider || '/' || g.entry_kind || '/' || g.component || '/' || ph.phase,
                       'currency', g.currency, 'status', @@STATUS_G@@,
                       'amount_minor', COALESCE(CASE ph.phase WHEN 'opening' THEN gs.o_minor WHEN 'movement' THEN gs.m_minor
                                                ELSE gs.c_minor END, 0)::text,
                       'amount_inr_paise', COALESCE(CASE ph.phase WHEN 'opening' THEN gs.o_inr WHEN 'movement' THEN gs.m_inr
                                                    ELSE gs.c_inr END, 0)::text,
                       'note', @@NOTE_G@@) AS line,
                   w.ord || '/1/' || g.provider || '/' || g.currency || '/' || g.entry_kind || '/' || g.component || '/'
                   || ph.ord AS ord
            FROM g CROSS JOIN (VALUES ('opening', 1), ('movement', 2), ('closing', 3)) AS ph(phase, ord) CROSS JOIN whose w
            LEFT JOIN gs ON gs.provider = g.provider AND gs.currency = g.currency AND gs.entry_kind = g.entry_kind
                        AND gs.component = g.component AND gs.cat = w.cat
            WHERE w.ord < 4 OR g.component = 'commission'
            UNION ALL
            SELECT jsonb_build_object('section', 'activity/' || w.cat, 'key', 'donations_recognized_in_period',
                       'currency', '', 'status', 'info', 'amount_minor', NULL, 'amount_inr_paise', NULL,
                       'note', 'donations ' || COALESCE(acts.n, 0)::text || ' - creators ' || COALESCE(acts.who, 0)::text),
                   w.ord || '/2'
            FROM whose w LEFT JOIN acts ON acts.cat = w.cat WHERE w.ord < 4
            UNION ALL
            SELECT jsonb_build_object('section', 'fx_provisional/' || w.cat, 'key', k.key, 'currency', k.currency,
                       'status', 'provisional', 'amount_minor', NULL, 'amount_inr_paise', k.inr, 'note', k.note),
                   w.ord || '/3/' || k.ord
            FROM whose w LEFT JOIN fxs ON fxs.cat = w.cat CROSS JOIN LATERAL (VALUES
                ('provisional_inr_recognized_in_period', 'INR', COALESCE(fxs.prov_inr, 0)::text, '', 1),
                ('records_not_yet_settled_at_period_end', '', NULL, 'records ' || COALESCE(fxs.unsettled, 0)::text, 2)
                ) AS k(key, currency, inr, note, ord) WHERE w.ord < 4
            UNION ALL
            SELECT jsonb_build_object('section', 'payouts_exported/' || w.cat, 'key', k.key, 'currency', 'INR',
                       'status', 'exported', 'amount_minor', NULL, 'amount_inr_paise', k.inr::text,
                       'note', 'one file can pay creators of several categories, so files are not split'
                               || ' - exported for payment, payment is not confirmed'),
                   w.ord || '/4/' || k.ord
            FROM whose w LEFT JOIN pxs ON pxs.cat = w.cat CROSS JOIN LATERAL (VALUES
                ('exported_in_period', COALESCE(pxs.in_period, 0), 1),
                ('exported_cumulative', COALESCE(pxs.cumulative, 0), 2)) AS k(key, inr, ord) WHERE w.ord < 4
            UNION ALL
            SELECT jsonb_build_object('section', 'agency_payments/' || w.cat, 'key', k.key, 'currency', paid.currency,
                       'status', 'recorded', 'amount_minor', k.minor::text, 'amount_inr_paise', NULL,
                       'note', 'recorded by hand - not confirmed by the bank'),
                   w.ord || '/5/' || paid.currency || '/' || k.ord
            FROM paid CROSS JOIN whose w LEFT JOIN paids ON paids.currency = paid.currency AND paids.cat = w.cat
            CROSS JOIN LATERAL (VALUES
                ('recorded_in_period', COALESCE(paids.recorded, 0), 1), ('voided_in_period', COALESCE(paids.voided, 0), 2),
                ('recorded_and_not_voided_at_period_end', COALESCE(paids.standing, 0), 3)) AS k(key, minor, ord)
            WHERE w.ord < 4
            UNION ALL
            SELECT @@MOVED_LINE_CAT@@
            FROM whose w CROSS JOIN av LEFT JOIN mvs mv ON mv.cat = w.cat
            CROSS JOIN LATERAL (VALUES @@MOVED_KEYS_CAT@@) AS k(section, key, inr, shown, ord) WHERE k.shown AND w.ord < 4
            UNION ALL
            SELECT jsonb_build_object('section', 'rejected_not_in_held_account/' || w.cat, 'key', 'still_in_the_shares',
                       'currency', 'INR', 'status', 'as_of', 'amount_minor', NULL,
                       'amount_inr_paise', COALESCE(sum(rj.inr), 0)::text, 'note', @@REJECTED_NOTE@@), w.ord || '/7'
            FROM whose w LEFT JOIN rj ON rj.cat = w.cat WHERE w.ord < 4 GROUP BY w.cat, w.ord
        ), adds AS (  -- the printed categories add up to every printed total, and so do the counts in the notes
            SELECT COALESCE(bool_and(s.n IS NOT NULL
                                     AND s.minor IS NOT DISTINCT FROM (z.line ->> 'amount_minor')::numeric
                                     AND s.inr IS NOT DISTINCT FROM (z.line ->> 'amount_inr_paise')::numeric), true)
                   AND (SELECT fx.unsettled FROM fx) = (SELECT COALESCE(sum(fxs.unsettled), 0) FROM fxs)
                   AND (SELECT act.n FROM act) = (SELECT COALESCE(sum(acts.n), 0) FROM acts)
                   AND (SELECT act.who FROM act) = (SELECT COALESCE(sum(acts.who), 0) FROM acts) AS ok
            FROM (SELECT ls.line FROM ls UNION ALL SELECT extra.line FROM extra) z
            LEFT JOIN (SELECT split_part(sp.line ->> 'section', '/', 1) AS section, sp.line ->> 'key' AS key,
                              sp.line ->> 'currency' AS currency, count(*) AS n,
                              sum((sp.line ->> 'amount_minor')::numeric) AS minor,
                              sum((sp.line ->> 'amount_inr_paise')::numeric) AS inr
                       FROM sp GROUP BY 1, 2, 3) s
                   ON s.section || '/all_accounts' = z.line ->> 'section' AND s.key = z.line ->> 'key'
                      AND s.currency = z.line ->> 'currency'
            WHERE z.line ->> 'status' <> 'unavailable'
        )
        SELECT jsonb_build_object(
            'ledger_high_water', COALESCE((SELECT max(e.id) FROM e), 0),
            'opening', COALESCE((SELECT jsonb_object_agg(g.provider || '/' || g.currency || '/' || g.entry_kind || '/'
                                                          || g.component,
                                    jsonb_build_object('minor', g.o_minor::text, 'inr', g.o_inr::text))
                          FILTER (WHERE g.n_open > 0) FROM g), '{}'::jsonb),
            'closing', COALESCE((SELECT jsonb_object_agg(g.provider || '/' || g.currency || '/' || g.entry_kind || '/'
                                                          || g.component,
                                    jsonb_build_object('minor', g.c_minor::text, 'inr', g.c_inr::text)) FROM g), '{}'::jsonb),
            'opening_by_account', COALESCE((SELECT jsonb_object_agg(q.k, jsonb_build_object('minor', q.o_minor::text,
                                                                                            'inr', q.o_inr::text))
                          FILTER (WHERE q.o_minor <> 0 OR q.o_inr <> 0) FROM splits q), '{}'::jsonb),
            'closing_by_account', COALESCE((SELECT jsonb_object_agg(q.k, jsonb_build_object('minor', q.c_minor::text,
                                                                                            'inr', q.c_inr::text))
                          FILTER (WHERE q.c_minor <> 0 OR q.c_inr <> 0) FROM splits q), '{}'::jsonb),
            'reconciliation', jsonb_build_object(
                'ok', (SELECT identity_ok FROM chk) AND (SELECT ok FROM dn) AND (SELECT ok FROM adds)
                      AND (SELECT ok FROM hm) AND (SELECT ok FROM fr) AND (SELECT ok FROM ca),
                'checks', jsonb_build_array(
                    jsonb_build_object('name', 'gross_equals_creator_tds_platform_and_held_per_donation',
                                       'ok', (SELECT identity_ok FROM chk)),
                    jsonb_build_object('name', 'held_money_equals_its_records', 'ok', (SELECT ok FROM hm)),
                    jsonb_build_object('name', 'final_rate_changes_equal_their_records', 'ok', (SELECT ok FROM fr)),
                    jsonb_build_object('name', 'every_commission_entry_has_its_accrual', 'ok', (SELECT ok FROM ca)),
                    jsonb_build_object('name', 'recognized_gross_equals_the_donation_amount_inr',
                                       'ok', (SELECT ok FROM dn)),
                    jsonb_build_object('name', 'real_test_and_unclassified_add_up_to_every_total',
                                       'ok', (SELECT ok FROM adds)))),
            'lines', COALESCE((SELECT jsonb_agg(u.line ORDER BY u.src, u.ord COLLATE "C") FROM (
                                   SELECT line, ord, 1 AS src FROM ls UNION ALL SELECT line, ord, 2 FROM extra
                                   UNION ALL SELECT line, ord, 3 FROM sp) u), '[]'::jsonb))
        INTO v;
        RETURN v;
    END $$
"""

BUILD_AGENCY_SQL = r"""
    CREATE FUNCTION public.report_build_agency(p_agency uuid, p_start timestamptz, p_end timestamptz) RETURNS jsonb
    LANGUAGE plpgsql STABLE @@DEFINER@@ AS $$
    DECLARE v jsonb;
    BEGIN
        WITH a AS MATERIALIZED (
            SELECT x.donation_id, x.affiliation_id, x.streamer_id, x.currency::text AS currency, x.amount_minor,
                   x.amount_inr_paise, x.state, x.hold_reason, x.ledger_entry_id, (x.posted_at < p_start) AS opening
            FROM public.agency_commission_accruals x WHERE x.agency_id = p_agency AND x.posted_at < p_end
        ), r AS MATERIALIZED (
            -- every later commission entry of these donations: a reversal is stored positive and counts against the rest
            SELECT l.id, l.donation_id, l.currency::text AS currency, l.entry_kind, l.amount_minor, l.amount_inr_paise,
                   CASE l.entry_kind WHEN 'component_reversal' THEN -1 ELSE 1 END AS sign, (l.posted_at < p_start) AS opening
            FROM public.ledger_entries l
            WHERE l.entry_kind <> 'agency_commission_accrued' AND l.component = 'commission' AND l.posted_at < p_end
              AND l.donation_id IN (SELECT a.donation_id FROM a)
        ), cur AS (
            SELECT c.currency FROM (SELECT a.currency FROM a UNION SELECT r.currency FROM r) c
        ), m AS (
            SELECT cur.currency,
                   COALESCE((SELECT sum(a.amount_minor) FROM a WHERE a.currency = cur.currency AND a.opening), 0)
                     + COALESCE((SELECT sum(r.sign * r.amount_minor) FROM r WHERE r.currency = cur.currency AND r.opening), 0) AS o_minor,
                   COALESCE((SELECT sum(a.amount_inr_paise) FROM a WHERE a.currency = cur.currency AND a.opening), 0)
                     + COALESCE((SELECT sum(r.sign * r.amount_inr_paise) FROM r WHERE r.currency = cur.currency AND r.opening), 0) AS o_inr,
                   COALESCE((SELECT sum(a.amount_minor) FROM a WHERE a.currency = cur.currency AND NOT a.opening), 0) AS acc_minor,
                   COALESCE((SELECT sum(a.amount_inr_paise) FROM a WHERE a.currency = cur.currency AND NOT a.opening), 0) AS acc_inr,
                   COALESCE((SELECT sum(r.amount_minor) FROM r WHERE r.currency = cur.currency AND NOT r.opening
                             AND r.entry_kind = 'component_reversal'), 0) AS rev_minor,
                   COALESCE((SELECT sum(r.amount_inr_paise) FROM r WHERE r.currency = cur.currency AND NOT r.opening
                             AND r.entry_kind = 'component_reversal'), 0) AS rev_inr,
                   COALESCE((SELECT sum(r.amount_minor) FROM r WHERE r.currency = cur.currency AND NOT r.opening
                             AND r.entry_kind = 'fx_final_share'), 0) AS fin_minor,
                   COALESCE((SELECT sum(r.amount_inr_paise) FROM r WHERE r.currency = cur.currency AND NOT r.opening
                             AND r.entry_kind = 'fx_final_share'), 0) AS fin_inr,
                   COALESCE((SELECT sum(r.amount_minor) FROM r WHERE r.currency = cur.currency AND NOT r.opening
                             AND r.entry_kind = 'held_move'), 0) AS mov_minor,
                   COALESCE((SELECT sum(r.amount_inr_paise) FROM r WHERE r.currency = cur.currency AND NOT r.opening
                             AND r.entry_kind = 'held_move'), 0) AS mov_inr,
                   (SELECT count(*) FROM a JOIN public.ledger_entries g ON g.donation_id = a.donation_id  -- 0122: not final yet
                                                                       AND g.entry_kind = 'gross_recognized'
                    WHERE a.currency = cur.currency AND @@CONVERTED_G@@
                      AND NOT EXISTS (SELECT 1 FROM public.ledger_fx_share_settlements s
                                      WHERE s.donation_id = a.donation_id AND s.settled_at < p_end)) AS unsettled,
                   (SELECT count(*) FROM a WHERE a.currency = cur.currency AND a.opening)
                     + (SELECT count(*) FROM r WHERE r.currency = cur.currency AND r.opening) AS n_open,
                   COALESCE((SELECT sum(a.amount_minor) FROM a WHERE a.currency = cur.currency), 0)
                     + COALESCE((SELECT sum(r.sign * r.amount_minor) FROM r WHERE r.currency = cur.currency), 0) AS c_minor,
                   COALESCE((SELECT sum(a.amount_inr_paise) FROM a WHERE a.currency = cur.currency), 0)
                     + COALESCE((SELECT sum(r.sign * r.amount_inr_paise) FROM r WHERE r.currency = cur.currency), 0) AS c_inr
            FROM cur
        ), chk AS (  -- every accrual has its own ledger entry, and every commission entry of these donations an accrual
            SELECT (NOT EXISTS (SELECT 1 FROM a LEFT JOIN public.ledger_entries l ON l.id = a.ledger_entry_id
                                WHERE (l.amount_minor = a.amount_minor AND l.currency::text = a.currency
                                       AND l.amount_inr_paise = a.amount_inr_paise AND l.donation_id = a.donation_id
                                       AND l.component = 'commission' AND l.entry_kind = 'agency_commission_accrued'
                                       AND l.agreement_id = a.affiliation_id) IS NOT TRUE)  -- no entry: NULL, so it fails
                    AND NOT EXISTS (SELECT 1 FROM public.ledger_entries l
                                    WHERE l.component = 'commission' AND l.posted_at < p_end  -- of every kind
                                      AND l.agreement_id IN (SELECT f.id FROM public.agency_affiliations f
                                                             WHERE f.agency_id = p_agency)  -- 0073: the affiliation
                                      AND NOT EXISTS (SELECT 1 FROM a WHERE a.donation_id = l.donation_id
                                                      AND a.affiliation_id = l.agreement_id
                                                      AND (a.ledger_entry_id = l.id
                                                           OR l.entry_kind <> 'agency_commission_accrued')))) AS ledger_ok
        ), pos AS (  -- the live block reason (0080, as the admin reads use it): a released hold is no longer on hold
            SELECT a.currency, CASE WHEN br.r IS NOT NULL THEN 'on_hold_' || br.r
                                    WHEN a.state = 'on_hold' THEN 'released_from_hold' ELSE a.state END AS st,
                   sum(public.agency_commission_net_minor(a.donation_id))::bigint AS net
            FROM a CROSS JOIN LATERAL (SELECT public.agency_commission_block_reason(a.donation_id) AS r) br
            GROUP BY a.currency, 2
        ), bal AS (
            SELECT b.currency, b.eligible_minor, b.reserved_minor, b.paid_minor, b.available_minor
            FROM public.agency_invoice_balance(p_agency) b
        ), @@PAID_CTES@@inv AS (
            SELECT i.currency, i.state, sum(i.amount_minor)::bigint AS amt, count(*) AS n
            FROM public.agency_invoices i
            WHERE i.agency_id = p_agency AND i.created_at >= p_start AND i.created_at < p_end GROUP BY i.currency, i.state
        ), crs AS (
            SELECT s.streamer_name AS name, rt.rate_bp
            FROM (SELECT DISTINCT a.affiliation_id, a.streamer_id FROM a) d
            JOIN public.streamers s ON s.id = d.streamer_id
            LEFT JOIN LATERAL (SELECT q.rate_bp FROM public.agency_commission_rates q
                               WHERE q.affiliation_id = d.affiliation_id AND q.effective_from < p_end
                               ORDER BY q.effective_from DESC LIMIT 1) rt ON true
        ), ls AS (
            SELECT jsonb_build_object('section', 'commission', 'key', k.key, 'currency', m.currency,
                       'status', @@STATUS_M@@, 'amount_minor', k.minor::text, 'amount_inr_paise', k.inr::text,
                       'note', CASE k.ord WHEN 3 THEN 'subtract'
                                          WHEN 5 THEN 'add - negative when a donation was rejected, positive when it was approved again or refunded'
                                          WHEN 4 THEN 'add - can be negative'
                                          WHEN 2 THEN '' ELSE 'can be negative while a refund of a rejected donation is not moved yet'
                                          END) AS line, m.currency || '/1/' || k.ord AS ord
            FROM m CROSS JOIN LATERAL (VALUES
                ('opening_net', m.o_minor, m.o_inr, 1), ('accrued_in_period', m.acc_minor, m.acc_inr, 2),
                ('reversed_in_period', m.rev_minor, m.rev_inr, 3), ('changed_by_the_final_rate_in_period', m.fin_minor, m.fin_inr, 4),
                ('moved_for_rejected_donations_in_period', m.mov_minor, m.mov_inr, 5), ('closing_net', m.c_minor, m.c_inr, 6)
            ) AS k(key, minor, inr, ord)
            UNION ALL
            SELECT jsonb_build_object('section', 'commission_position', 'key', pos.st, 'currency', pos.currency,
                       'status', 'as_of', 'amount_minor', pos.net::text, 'amount_inr_paise', NULL,
                       'note', 'net of reversals, read when the statement was made'
                               || CASE pos.st WHEN 'on_hold_donation_not_approved'
                                              THEN ' - may already be taken out of closing_net' ELSE '' END), pos.currency || '/2/' || pos.st
            FROM pos
            UNION ALL
            SELECT jsonb_build_object('section', 'invoicing_position', 'key', k.key, 'currency', bal.currency,
                       'status', 'as_of', 'amount_minor', k.minor::text, 'amount_inr_paise', NULL,
                       'note', 'read when the statement was made'), bal.currency || '/3/' || k.ord
            FROM bal CROSS JOIN LATERAL (VALUES ('eligible', bal.eligible_minor, 1), ('reserved_by_invoices', bal.reserved_minor, 2),
                                                ('paid', bal.paid_minor, 3), ('available_to_invoice', bal.available_minor, 4)) AS k(key, minor, ord)
            UNION ALL
            SELECT jsonb_build_object('section', 'invoices', 'key', 'submitted_in_period_' || inv.state,
                       'currency', inv.currency, 'status', 'as_of', 'amount_minor', inv.amt::text,
                       'amount_inr_paise', NULL, 'note', 'invoices ' || inv.n::text), inv.currency || '/4/' || inv.state
            FROM inv
            UNION ALL
            SELECT jsonb_build_object('section', 'creators', 'key', crs.name, 'currency', '', 'status', 'agreed',
                       'amount_minor', NULL, 'amount_inr_paise', NULL,
                       'note', 'agreed rate ' || COALESCE(crs.rate_bp::text, 'unknown') || ' basis points'), '~/5/' || crs.name
            FROM crs
            UNION ALL
            @@PAID_LINES@@
        )
        SELECT jsonb_build_object(
            'ledger_high_water', GREATEST(COALESCE((SELECT max(a.ledger_entry_id) FROM a), 0),
                                          COALESCE((SELECT max(r.id) FROM r), 0)),
            'opening', COALESCE((SELECT jsonb_object_agg(m.currency, jsonb_build_object('minor', m.o_minor::text,
                                                                                         'inr', m.o_inr::text))
                                 FILTER (WHERE m.n_open > 0) FROM m), '{}'::jsonb),
            'closing', COALESCE((SELECT jsonb_object_agg(m.currency, jsonb_build_object('minor', m.c_minor::text,
                                                                                         'inr', m.c_inr::text)) FROM m), '{}'::jsonb),
            'reconciliation', jsonb_build_object(
                'ok', (SELECT ledger_ok FROM chk),
                'checks', jsonb_build_array(
                    jsonb_build_object('name', 'accruals_equal_their_ledger_entries', 'ok', (SELECT ledger_ok FROM chk)))),
            'lines', COALESCE((SELECT jsonb_agg(u.line ORDER BY u.ord COLLATE "C") FROM ls u), '[]'::jsonb))
        INTO v;
        RETURN v;
    END $$
"""


def _paid(body: str, only: str, order: str) -> str:
    return (body.replace("@@PAID_CTES@@", _PAID_CTES.replace("@@ONLY@@", only))
            .replace("@@PAID_LINES@@", _PAID_LINES.replace("@@ORD@@", order)))


def _platform_sql() -> str:
    return _paid(_sql(BUILD_PLATFORM_SQL), "", "'a5'").replace(
        "'section', 'agency_payments', ", "'section', 'agency_payments/all_accounts', ").replace(
        "@@STATUS_G@@", f"CASE WHEN g.entry_kind IN {_FINAL_KINDS} THEN 'final_settlement_adjustment' "
        f"WHEN {_CONVERTED.format('g')} THEN 'provisional' ELSE 'final' END").replace(
        "@@CONVERTED_X@@", _CONVERTED.format("x")).replace("@@MOVED_E@@", _MOVED_COLUMNS).replace(
        "@@MOVED_KEYS_ALL@@", _MOVED_KEYS).replace("@@MOVED_KEYS_CAT@@", _MOVED_KEYS).replace(
        "@@MOVED_LINE_ALL@@", _moved_line("'all_accounts'", "'a6' || k.ord")).replace(
        "@@MOVED_LINE_CAT@@", _moved_line("w.cat", "w.ord || '/6/' || k.ord")).replace(
        "@@REJECTED_NOTE@@", _REJECTED_NOTE).replace("@@NOTE_G@@", _NOTE_G).replace(
        "@@WAITS@@", _wait_lines(PLATFORM_WAITS).replace(" AS sort_key", "").replace("AS line, w.section", "AS line, 'z' || w.section"))


def _agency_sql() -> str:
    return _paid(_sql(BUILD_AGENCY_SQL), " AND p.agency_id = p_agency", "'~/6/'").replace(
        "@@STATUS_M@@", "CASE WHEN m.unsettled = 0 THEN 'final' ELSE 'provisional' END").replace(
        "@@CONVERTED_G@@", _CONVERTED.format("g"))


COMPOSE_SQL = r"""
    -- the whole report as one value (one statement = one snapshot): the builder's figures and the identity of the period
    CREATE FUNCTION public.report_compose(p_kind text, p_agency uuid, p_from date, p_to date) RETURNS jsonb
    LANGUAGE plpgsql STABLE @@DEFINER@@ AS $$
    DECLARE
        v_start timestamptz := public.report_ist_start(p_from);
        v_end timestamptz := public.report_ist_start(p_to + 1);
        v_b jsonb;
        v_meta jsonb;
        v_moved jsonb := '[]'::jsonb;
        v_split jsonb := '{}'::jsonb;
    BEGIN
        IF p_kind = 'platform' THEN
            v_b := public.report_build_platform(v_start, v_end);
            v_split := jsonb_build_object('opening_by_account', v_b -> 'opening_by_account',
                                          'closing_by_account', v_b -> 'closing_by_account');
            v_meta := jsonb_build_array(jsonb_build_object('section', 'meta', 'key', 'report', 'currency', '', 'status', 'info',
                                            'amount_minor', NULL, 'amount_inr_paise', NULL, 'note', 'platform financial report'),
                jsonb_build_object('section', 'meta', 'key', 'accounts', 'currency', '', 'status', 'info',
                    'amount_minor', NULL, 'amount_inr_paise', NULL,
                    'note', 'all_accounts holds real, test and unclassified accounts together. The categories follow the '
                            || 'marks administrators had recorded when this version was made, not when a donation was made.'));
            -- a mark (or an entry) recorded since an earlier stored report moves figures between the categories: both
            -- amounts are printed. A month's opening is compared with the previous month's stored closing (its newest
            -- version), a corrected version's closing with version 1 (it never changes, so the same figures compose the
            -- same text again). A custom range has no previous report.
            SELECT COALESCE(jsonb_agg(jsonb_build_object('section', 'changed_since_an_earlier_report/' || q.phase,
                       'key', q.k, 'currency', split_part(q.k, '/', CASE WHEN q.k LIKE 'ledger/%' THEN 3 ELSE 2 END),
                       'status', x.status, 'amount_minor', x.fig ->> 'minor', 'amount_inr_paise', x.fig ->> 'inr',
                       'note', x.note) ORDER BY q.phase DESC, q.k COLLATE "C", x.ord), '[]'::jsonb)
            INTO v_moved
            FROM (SELECT f.phase, f.note, d.k, COALESCE(f.was -> d.k, '{"minor": "0", "inr": "0"}'::jsonb) AS was,
                         COALESCE(f.is_now -> d.k, '{"minor": "0", "inr": "0"}'::jsonb) AS is_now
                  FROM ((SELECT 'opening'::text AS phase, 'the closing stored in the report of the previous month, version '
                                || r.version::text AS note, (r.data_json::jsonb) -> 'closing_by_account' AS was,
                                v_b -> 'opening_by_account' AS is_now
                         FROM public.report_versions r
                         WHERE r.kind = 'platform' AND extract(day FROM p_from) = 1
                           AND p_to = (p_from + interval '1 month')::date - 1 AND r.to_date = p_from - 1
                           AND r.from_date = (date_trunc('month', (p_from - 1)::timestamp))::date
                         ORDER BY r.version DESC LIMIT 1)
                        UNION ALL
                        (SELECT 'closing', 'the closing stored in version 1 of this report',
                                (r.data_json::jsonb) -> 'closing_by_account', v_b -> 'closing_by_account'
                         FROM public.report_versions r
                         WHERE r.kind = 'platform' AND r.from_date = p_from AND r.to_date = p_to AND r.version = 1)) f
                  CROSS JOIN LATERAL (SELECT jsonb_object_keys(f.was) AS k UNION SELECT jsonb_object_keys(f.is_now)) d) q
            CROSS JOIN LATERAL (VALUES ('before', q.was, q.note, 1), ('now', q.is_now, 'in this report', 2))
                AS x(status, fig, note, ord)
            WHERE q.was IS DISTINCT FROM q.is_now;
        ELSE
            v_b := public.report_build_agency(p_agency, v_start, v_end);
            v_meta := jsonb_build_array(jsonb_build_object('section', 'meta', 'key', 'agency', 'currency', '', 'status', 'info',
                                            'amount_minor', NULL, 'amount_inr_paise', NULL,
                                            'note', COALESCE((SELECT g.name FROM public.agencies g WHERE g.id = p_agency), '')));
        END IF;
        v_meta := v_meta || jsonb_build_array(
            jsonb_build_object('section', 'meta', 'key', 'period_from', 'currency', '', 'status', 'info',
                'amount_minor', NULL, 'amount_inr_paise', NULL, 'note', to_char(p_from::timestamp, 'YYYY-MM-DD') || ' 00.00 IST'),
            jsonb_build_object('section', 'meta', 'key', 'period_to', 'currency', '', 'status', 'info',
                'amount_minor', NULL, 'amount_inr_paise', NULL, 'note', to_char(p_to::timestamp, 'YYYY-MM-DD') || ' 24.00 IST'));
        RETURN jsonb_build_object(
            'format', 'report-1', 'kind', p_kind,
            'period', jsonb_build_object('from', to_char(p_from::timestamp, 'YYYY-MM-DD'), 'to', to_char(p_to::timestamp, 'YYYY-MM-DD'),
                                         'timezone', 'Asia/Kolkata +05:30',
                                         'start_utc', to_char(v_start AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'),
                                         'end_utc', to_char(v_end AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
            'ledger_high_water', v_b -> 'ledger_high_water', 'opening', v_b -> 'opening', 'closing', v_b -> 'closing',
            'reconciliation', v_b -> 'reconciliation', 'lines', v_meta || v_moved || (v_b -> 'lines')) || v_split;
    END $$
"""

CORE_SQL = r"""
    -- the one place a report is made. Returns a code, never raises on a business refusal (an alert must survive).
    -- p_by: 'timer' or 'admin'. p_as_of is the clock for the grace rule: callers pass now().
    CREATE FUNCTION public.report_generate_core(p_kind text, p_agency uuid, p_from date, p_to date, p_as_of timestamptz,
                                                p_by text, p_actor uuid)
    RETURNS TABLE (o_result text, o_report uuid, o_version integer) LANGUAGE plpgsql @@DEFINER@@ AS $$
    DECLARE
        v_start timestamptz;
        v_end timestamptz;
        v_month boolean;
        v_key text;
        v_data jsonb;
        v_json text;
        v_csv text;
        v_id uuid;
        v_prev jsonb;
        v_held uuid;
    BEGIN
        IF p_kind IS NULL OR p_kind NOT IN ('platform', 'agency') OR p_from IS NULL OR p_to IS NULL OR p_to < p_from
           OR p_to - p_from >= @@MAXDAYS@@ OR (p_kind = 'agency') <> (p_agency IS NOT NULL)
           OR p_by NOT IN ('timer', 'admin') OR (p_by = 'admin') <> (p_actor IS NOT NULL) THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::uuid, NULL::integer; RETURN;
        END IF;
        IF NOT public.report_enabled() THEN
            RETURN QUERY SELECT 'disabled'::text, NULL::uuid, NULL::integer; RETURN;
        END IF;
        IF p_kind = 'agency' AND NOT EXISTS (SELECT 1 FROM public.agencies g WHERE g.id = p_agency) THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::uuid, NULL::integer; RETURN;
        END IF;
        v_start := public.report_ist_start(p_from);
        v_end := public.report_ist_start(p_to + 1);
        IF p_as_of < v_end + interval '@@GRACE@@' THEN  -- only whole completed days, after the grace period
            RETURN QUERY SELECT 'too_early'::text, NULL::uuid, NULL::integer; RETURN;
        END IF;
        v_month := extract(day FROM p_from) = 1 AND p_to = (p_from + interval '1 month')::date - 1;
        v_key := p_kind || '/' || COALESCE(p_agency::text, '-') || '/' || to_char(p_from::timestamp, 'YYYY-MM-DD') || '/'
                 || to_char(p_to::timestamp, 'YYYY-MM-DD');
        PERFORM pg_advisory_xact_lock(hashtextextended('report/' || v_key, 0));
        -- the wait may have been long: everything answered or written from here on needs an administrator still signed in
        IF p_by = 'admin' AND NOT public.report_actor_ok(p_actor) THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::uuid, NULL::integer; RETURN;
        END IF;
        SELECT r.report_id, r.version INTO v_id, o_version FROM public.report_versions r
            WHERE r.kind = p_kind AND COALESCE(r.agency_id, '00000000-0000-0000-0000-000000000000'::uuid)
                  = COALESCE(p_agency, '00000000-0000-0000-0000-000000000000'::uuid)
              AND r.from_date = p_from AND r.to_date = p_to ORDER BY r.version DESC LIMIT 1;
        IF FOUND THEN  -- a later run of the same report: nothing new (a correction has its own door)
            RETURN QUERY SELECT 'exists'::text, v_id, o_version; RETURN;
        END IF;
        v_data := public.report_compose(p_kind, p_agency, p_from, p_to);  -- one statement, one snapshot
        IF NOT COALESCE((v_data -> 'reconciliation' ->> 'ok')::boolean, false) THEN
            PERFORM public.report_alert('report_not_reconciled', v_key || '/' || to_char(p_as_of AT TIME ZONE 'UTC', 'YYYY-MM-DD'),
                'critical', jsonb_build_object('report_kind', p_kind, 'agency_id', p_agency, 'from', to_char(p_from::timestamp, 'YYYY-MM-DD'), 'to', to_char(p_to::timestamp, 'YYYY-MM-DD')));
            RETURN QUERY SELECT 'not_reconciled'::text, NULL::uuid, NULL::integer; RETURN;
        END IF;
        IF v_month THEN  -- this opening must be the previous month's stored closing (a late commit would show here)
            SELECT (r.data_json::jsonb) -> 'closing' INTO v_prev FROM public.report_versions r
                WHERE r.kind = p_kind AND COALESCE(r.agency_id, '00000000-0000-0000-0000-000000000000'::uuid)
                      = COALESCE(p_agency, '00000000-0000-0000-0000-000000000000'::uuid)
                  AND r.to_date = p_from - 1 AND r.from_date = (date_trunc('month', (p_from - 1)::timestamp))::date
                ORDER BY r.version DESC LIMIT 1;
            IF FOUND AND v_prev IS DISTINCT FROM (v_data -> 'opening') THEN
                PERFORM public.report_alert('report_opening_mismatch', v_key || '/' || to_char(p_as_of AT TIME ZONE 'UTC', 'YYYY-MM-DD'),
                    'error', jsonb_build_object('report_kind', p_kind, 'agency_id', p_agency, 'from', to_char(p_from::timestamp, 'YYYY-MM-DD'), 'to', to_char(p_to::timestamp, 'YYYY-MM-DD')));
                RETURN QUERY SELECT 'opening_mismatch'::text, NULL::uuid, NULL::integer; RETURN;
            END IF;
        END IF;
        v_json := v_data::text;
        v_csv := public.report_csv(v_data);
        IF p_by = 'admin' THEN
            -- the account, then one live session of it, held until commit (users before sessions, as every other path);
            -- the last statement is a NEW one, so it reads what was committed while this waited for the two locks.
            -- No session is named to this function: it holds some live session of that account, not the request's own.
            PERFORM 1 FROM public.users person WHERE person.id = p_actor FOR SHARE;
            SELECT live.id INTO v_held FROM public.sessions live
                WHERE live.user_id = p_actor AND live.revoked_at IS NULL
                  AND live.idle_expires_at > clock_timestamp() AND live.absolute_expires_at > clock_timestamp()
                ORDER BY live.absolute_expires_at DESC, live.id LIMIT 1 FOR SHARE;
            IF NOT EXISTS (SELECT 1 FROM public.sessions live JOIN public.users person ON person.id = live.user_id
                           WHERE live.id = v_held AND person.id = p_actor AND person.role = 'admin' AND person.is_active
                             AND live.revoked_at IS NULL
                             AND live.idle_expires_at > clock_timestamp()
                             AND live.absolute_expires_at > clock_timestamp()) THEN
                RETURN QUERY SELECT 'not_authorized'::text, NULL::uuid, NULL::integer; RETURN;
            END IF;
        END IF;
        INSERT INTO public.report_versions (kind, agency_id, from_date, to_date, period_start, period_end, period_kind,
                version, format_version, data_json, data_sha256, csv_body, csv_sha256, ledger_high_water, generated_by,
                actor_user_id)
            VALUES (p_kind, p_agency, p_from, p_to, v_start, v_end, CASE WHEN v_month THEN 'month' ELSE 'range' END, 1,
                    'report-1', v_json, encode(sha256(convert_to(v_json, 'UTF8')), 'hex'), v_csv,
                    encode(sha256(convert_to(v_csv, 'UTF8')), 'hex'), (v_data ->> 'ledger_high_water')::bigint, p_by, p_actor)
            RETURNING report_id INTO v_id;
        RETURN QUERY SELECT 'created'::text, v_id, 1;
    END $$
"""

DOORS_SQL = r"""
    -- the timer: a whole IST month; safe to run again and again
    CREATE FUNCTION public.report_generate_month(p_kind text, p_agency uuid, p_month date)
    RETURNS TABLE (o_result text, o_report uuid, o_version integer) LANGUAGE plpgsql @@DEFINER@@ AS $$
    BEGIN
        IF p_month IS NULL OR extract(day FROM p_month) <> 1 THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::uuid, NULL::integer; RETURN;
        END IF;
        RETURN QUERY SELECT * FROM public.report_generate_core(p_kind, p_agency, p_month,
                                      (p_month + interval '1 month')::date - 1, now(), 'timer', NULL);
    END $$;
    -- months that still lack a report, newest last: both kinds, at most 12 months back, at most 200 rows
    CREATE FUNCTION public.report_due(p_as_of timestamptz DEFAULT now())
    RETURNS TABLE (o_kind text, o_agency uuid, o_month date) LANGUAGE sql STABLE @@DEFINER@@ AS $$
        WITH cur AS (SELECT date_trunc('month', (p_as_of AT TIME ZONE 'UTC') + interval '5 hours 30 minutes')::date AS m0),
        months AS (
            SELECT g::date AS m FROM cur, generate_series((cur.m0 - interval '12 months')::timestamp,
                                                         (cur.m0 - interval '1 month')::timestamp, interval '1 month') g
            WHERE public.report_enabled()
              AND public.report_ist_start((g::date + interval '1 month')::date) + interval '@@GRACE@@' <= p_as_of
        ), first_ledger AS (
            SELECT date_trunc('month', (min(l.posted_at) AT TIME ZONE 'UTC') + interval '5 hours 30 minutes')::date AS m
            FROM public.ledger_entries l
        )
        SELECT 'platform'::text, NULL::uuid, months.m
        FROM months, first_ledger WHERE months.m >= first_ledger.m
          AND NOT EXISTS (SELECT 1 FROM public.report_versions r WHERE r.kind = 'platform' AND r.from_date = months.m
                          AND r.to_date = (months.m + interval '1 month')::date - 1)
        UNION ALL
        SELECT 'agency'::text, g.id, months.m
        FROM months CROSS JOIN public.agencies g
        WHERE public.report_agency_cutoff(g.id) > public.report_ist_start(months.m)
          AND (EXISTS (SELECT 1 FROM public.agency_commission_accruals x WHERE x.agency_id = g.id
                       AND x.posted_at < public.report_ist_start((months.m + interval '1 month')::date))
               OR EXISTS (SELECT 1 FROM public.agency_invoices i WHERE i.agency_id = g.id
                          AND i.created_at < public.report_ist_start((months.m + interval '1 month')::date)))
          AND NOT EXISTS (SELECT 1 FROM public.report_versions r WHERE r.kind = 'agency' AND r.agency_id = g.id
                          AND r.from_date = months.m AND r.to_date = (months.m + interval '1 month')::date - 1)
        ORDER BY 3, 1, 2 LIMIT 200
    $$;
    -- an administrator asks for a custom range of whole completed IST days
    CREATE FUNCTION public.report_request_range(p_actor uuid, p_kind text, p_agency uuid, p_from date, p_to date)
    RETURNS TABLE (o_result text, o_report uuid, o_version integer) LANGUAGE plpgsql @@DEFINER@@ AS $$
    BEGIN
        @@READ_COMMITTED@@
        IF NOT public.report_actor_ok(p_actor) THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::uuid, NULL::integer; RETURN;
        END IF;
        RETURN QUERY SELECT * FROM public.report_generate_core(p_kind, p_agency, p_from, p_to, now(), 'admin', p_actor);
    END $$
"""

ACCESS_SQL = r"""
    -- the newest instant an agency's statements may reach: always for a full portal, the closure for a restricted one,
    -- never (NULL) for none: 0080's agency_portal_access decides
    CREATE FUNCTION public.report_agency_cutoff(p_agency uuid) RETURNS timestamptz LANGUAGE sql STABLE @@DEFINER@@ AS $$
        SELECT CASE public.agency_portal_access(p_agency)
                 WHEN 'full' THEN 'infinity'::timestamptz
                 WHEN 'restricted' THEN (SELECT max(e.created_at) FROM public.agency_status_events e
                                         WHERE e.agency_id = p_agency AND e.action = 'closed')
               END
    $$;
    CREATE FUNCTION public.report_admin_list(p_actor uuid, p_kind text, p_agency uuid, p_limit integer, p_offset integer)
    RETURNS TABLE (o_result text, o_report uuid, o_kind text, o_agency uuid, o_from date, o_to date, o_version integer,
                   o_period_kind text, o_generated_at timestamptz, o_by text, o_data_sha256 text, o_csv_sha256 text)
    LANGUAGE plpgsql STABLE @@DEFINER@@ AS $$
    BEGIN
        @@READ_COMMITTED@@
        IF NOT public.admin_session_present(p_actor) THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::uuid, NULL::text, NULL::uuid, NULL::date, NULL::date,
                                NULL::integer, NULL::text, NULL::timestamptz, NULL::text, NULL::text, NULL::text; RETURN;
        END IF;
        IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 200 OR p_offset IS NULL OR p_offset NOT BETWEEN 0 AND 100000
           OR (p_kind IS NOT NULL AND p_kind NOT IN ('platform', 'agency')) THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::uuid, NULL::text, NULL::uuid, NULL::date, NULL::date,
                                NULL::integer, NULL::text, NULL::timestamptz, NULL::text, NULL::text, NULL::text; RETURN;
        END IF;
        RETURN QUERY SELECT 'ok'::text, r.report_id, r.kind, r.agency_id, r.from_date, r.to_date, r.version, r.period_kind,
                            r.generated_at, r.generated_by, r.data_sha256, r.csv_sha256
            FROM public.report_versions r
            WHERE (p_kind IS NULL OR r.kind = p_kind) AND (p_agency IS NULL OR r.agency_id = p_agency)
            ORDER BY r.to_date DESC, r.kind, r.agency_id, r.version DESC LIMIT p_limit OFFSET p_offset;
    END $$;
    CREATE FUNCTION public.report_admin_get(p_actor uuid, p_report uuid)
    RETURNS TABLE (o_result text, o_report uuid, o_kind text, o_agency uuid, o_from date, o_to date, o_version integer,
                   o_generated_at timestamptz, o_reason text, o_data text, o_data_sha256 text, o_csv text, o_csv_sha256 text)
    LANGUAGE plpgsql STABLE @@DEFINER@@ AS $$
    BEGIN
        @@READ_COMMITTED@@
        IF NOT public.admin_session_present(p_actor) THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::uuid, NULL::text, NULL::uuid, NULL::date, NULL::date,
                NULL::integer, NULL::timestamptz, NULL::text, NULL::text, NULL::text, NULL::text, NULL::text; RETURN;
        END IF;
        RETURN QUERY SELECT 'ok'::text, r.report_id, r.kind, r.agency_id, r.from_date, r.to_date, r.version, r.generated_at,
                            r.reason, r.data_json, r.data_sha256, r.csv_body, r.csv_sha256
            FROM public.report_versions r WHERE r.report_id = p_report;
        IF NOT FOUND THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::uuid, NULL::text, NULL::uuid, NULL::date, NULL::date,
                NULL::integer, NULL::timestamptz, NULL::text, NULL::text, NULL::text, NULL::text, NULL::text;
        END IF;
    END $$;
    -- the signed-in agency's own statements (the route passes the session's agency, never a client value). A closed
    -- agency for cause, an unknown agency and a statement of another agency all answer exactly the same: no rows.
    CREATE FUNCTION public.agency_statement_list(p_agency uuid, p_limit integer, p_offset integer)
    RETURNS TABLE (o_report uuid, o_from date, o_to date, o_version integer, o_period_kind text, o_generated_at timestamptz,
                   o_data_sha256 text, o_csv_sha256 text)
    LANGUAGE sql STABLE @@DEFINER@@ AS $$
        SELECT r.report_id, r.from_date, r.to_date, r.version, r.period_kind, r.generated_at, r.data_sha256, r.csv_sha256
        FROM public.report_versions r
        WHERE r.kind = 'agency' AND r.agency_id = p_agency AND p_agency IS NOT NULL
          AND p_limit BETWEEN 1 AND 200 AND p_offset BETWEEN 0 AND 100000
          AND r.period_start < public.report_agency_cutoff(p_agency)
        ORDER BY r.to_date DESC, r.version DESC LIMIT p_limit OFFSET p_offset
    $$;
    CREATE FUNCTION public.agency_statement_get(p_agency uuid, p_report uuid)
    RETURNS TABLE (o_report uuid, o_from date, o_to date, o_version integer, o_generated_at timestamptz, o_reason text,
                   o_data text, o_data_sha256 text, o_csv text, o_csv_sha256 text)
    LANGUAGE sql STABLE @@DEFINER@@ AS $$
        SELECT r.report_id, r.from_date, r.to_date, r.version, r.generated_at, r.reason, r.data_json, r.data_sha256,
               r.csv_body, r.csv_sha256
        FROM public.report_versions r
        WHERE r.report_id = p_report AND r.kind = 'agency' AND r.agency_id = p_agency AND p_agency IS NOT NULL
          AND r.period_start < public.report_agency_cutoff(p_agency)
    $$
"""

CORRECT_SQL = r"""
    -- a correction is a NEW version: the recorded owner account, a passkey grant for exactly this report, a reason.
    -- The same figures again create nothing ('unchanged'). Only the newest version of a report can be corrected.
    CREATE FUNCTION public.report_correct(p_report uuid, p_reason text)
    RETURNS TABLE (o_result text, o_report uuid, o_version integer) LANGUAGE plpgsql @@DEFINER@@ AS $$
    DECLARE
        rep public.report_versions;
        v_owner uuid;
        v_grant uuid;
        v_actor uuid;
        v_data jsonb;
        v_json text;
        v_csv text;
        v_id uuid;
        v_latest integer;
    BEGIN
        IF p_report IS NULL OR p_reason IS NULL OR char_length(btrim(p_reason)) NOT BETWEEN 10 AND 500 THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::uuid, NULL::integer; RETURN;
        END IF;
        IF NOT public.report_enabled() THEN
            RETURN QUERY SELECT 'disabled'::text, NULL::uuid, NULL::integer; RETURN;
        END IF;
        v_owner := (@@POLICY_NOW@@);
        IF v_owner IS NULL THEN
            RETURN QUERY SELECT 'owner_unset'::text, NULL::uuid, NULL::integer; RETURN;
        ELSIF NOT EXISTS (SELECT 1 FROM public.users u WHERE u.id = v_owner AND u.is_active AND u.role = 'admin') THEN
            RETURN QUERY SELECT 'owner_inactive'::text, NULL::uuid, NULL::integer; RETURN;
        END IF;
        SELECT * INTO rep FROM public.report_versions x WHERE x.report_id = p_report;
        IF NOT FOUND THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::uuid, NULL::integer; RETURN;
        END IF;
        PERFORM pg_advisory_xact_lock(hashtextextended('report/' || rep.kind || '/' || COALESCE(rep.agency_id::text, '-') || '/'
                                                       || to_char(rep.from_date::timestamp, 'YYYY-MM-DD') || '/'
                                                       || to_char(rep.to_date::timestamp, 'YYYY-MM-DD'), 0));
        SELECT max(x.version) INTO v_latest FROM public.report_versions x
            WHERE x.kind = rep.kind AND COALESCE(x.agency_id, '00000000-0000-0000-0000-000000000000'::uuid)
                  = COALESCE(rep.agency_id, '00000000-0000-0000-0000-000000000000'::uuid)
              AND x.from_date = rep.from_date AND x.to_date = rep.to_date;
        IF rep.version <> v_latest THEN
            RETURN QUERY SELECT 'not_latest'::text, NULL::uuid, NULL::integer; RETURN;
        END IF;
        v_grant := public.stepup_authorize('report.correct', 'report:' || p_report::text, '{}'::jsonb, 'report_versions.insert');
        IF v_grant IS NULL THEN  -- a grant is required whatever stepup_enforcement says
            RETURN QUERY SELECT 'step_up_required'::text, NULL::uuid, NULL::integer; RETURN;
        END IF;
        SELECT g.user_id INTO v_actor FROM public.stepup_grants g WHERE g.id = v_grant;
        IF v_actor IS DISTINCT FROM v_owner THEN  -- refusals after the claim roll back at the caller
            RETURN QUERY SELECT 'not_owner'::text, NULL::uuid, NULL::integer; RETURN;
        END IF;
        v_data := public.report_compose(rep.kind, rep.agency_id, rep.from_date, rep.to_date);
        IF NOT COALESCE((v_data -> 'reconciliation' ->> 'ok')::boolean, false) THEN
            PERFORM public.report_alert('report_not_reconciled', 'correct/' || p_report::text || '/' || to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD'),
                'critical', jsonb_build_object('report_kind', rep.kind, 'agency_id', rep.agency_id, 'from', to_char(rep.from_date::timestamp, 'YYYY-MM-DD'), 'to', to_char(rep.to_date::timestamp, 'YYYY-MM-DD')));
            RETURN QUERY SELECT 'not_reconciled'::text, NULL::uuid, NULL::integer; RETURN;
        END IF;
        v_json := v_data::text;
        IF encode(sha256(convert_to(v_json, 'UTF8')), 'hex') = rep.data_sha256 THEN
            RETURN QUERY SELECT 'unchanged'::text, rep.report_id, rep.version; RETURN;
        END IF;
        v_csv := public.report_csv(v_data);
        INSERT INTO public.report_versions (kind, agency_id, from_date, to_date, period_start, period_end, period_kind,
                version, format_version, data_json, data_sha256, csv_body, csv_sha256, ledger_high_water, generated_by,
                actor_user_id, grant_id, reason)
            VALUES (rep.kind, rep.agency_id, rep.from_date, rep.to_date, rep.period_start, rep.period_end, rep.period_kind, rep.version + 1,
                    'report-1', v_json, encode(sha256(convert_to(v_json, 'UTF8')), 'hex'), v_csv,
                    encode(sha256(convert_to(v_csv, 'UTF8')), 'hex'), (v_data ->> 'ledger_high_water')::bigint,
                    'owner_correction', v_actor, v_grant, btrim(p_reason))
            RETURNING report_id INTO v_id;
        RETURN QUERY SELECT 'corrected'::text, v_id, rep.version + 1;
    END $$
"""

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; p text; t text; f text; bad text[] := '{{}}';
    BEGIN
        FOREACH g IN ARRAY ARRAY[{_q(sorted({*RUNTIME, 'hyperchat_readonly', 'hyperchat_ledger'}))}, 'public'] LOOP
            FOREACH t IN ARRAY ARRAY[{_q(NEW_TABLES)}] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                    IF has_table_privilege(g, 'public.' || t, p) <> (p = 'SELECT' AND g = 'hyperchat_readonly') THEN
                        bad := bad || format('%s %s on %s', g, p, t);
                    END IF;
                END LOOP;
            END LOOP;
            FOREACH f IN ARRAY ARRAY[{_q(ALL_FNS)}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE')
                   <> ((g = 'hyperchat_ledger' AND f IN ({_q(LEDGER_FNS)})) OR (g = 'hyperchat_app' AND f IN ({_q(APP_FNS)}))) THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0151 stopped: unexpected rights: %', bad;
        END IF;
    END $$
"""


def upgrade() -> None:
    _action_check(ACTIONS)
    op.execute(TABLES_SQL)
    for table in ("report_versions",):  # append-only for every role, the owner too (0067's guard, unchanged)
        op.execute(f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON public.{table} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {table}_append_only_truncate BEFORE TRUNCATE ON public.{table} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(_sql(HELPERS_SQL))
    op.execute(_platform_sql())
    op.execute(_agency_sql())
    op.execute(_sql(COMPOSE_SQL))
    op.execute(_sql(CORE_SQL).replace("@@MAXDAYS@@", str(MAX_DAYS)))
    op.execute(_sql(ACCESS_SQL))  # report_agency_cutoff before report_due (a LANGUAGE sql body is checked at creation)
    op.execute(_sql(DOORS_SQL))
    op.execute(_sql(CORRECT_SQL))
    for table in NEW_TABLES:
        op.execute(f"REVOKE ALL ON public.{table} FROM {EVERYONE}")
        op.execute(f"GRANT SELECT ON public.{table} TO hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(ALL_FNS)} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(LEDGER_FNS)} TO hyperchat_ledger")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(APP_FNS)} TO hyperchat_app")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.report_versions) THEN
                RAISE EXCEPTION 'downgrade of 0151 stopped: reports exist (they are issued documents; rollback of a '
                                'deployed report store is a restore)';
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {', '.join(reversed(ALL_FNS))}")
    op.execute("DROP TABLE public.report_versions, public.report_settings")
    _action_check(OLD_ACTIONS, valid=False)
