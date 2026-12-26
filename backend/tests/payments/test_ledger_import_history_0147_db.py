"""TEMPORARY: 10,000 lines on top of a long match history, 10,000 Stripe lines and 10,000 foreign lines through Razorpay, before
and after migration 0147; and what overlapping parts and failed imports of such lines leave. Removed when main is merged in at
0147's turn; what stays is test_ledger_import_0147_db.

The figures and plans are the properties of these tests in junit.xml. "After" is 0147 under hyperchat_app's own 15 seconds,
"before" is the same database taken back to revision 0124, without a limit. Each import is rolled back and the tables are
vacuumed, so every run starts from the same rows; its seconds do not include the COMMIT. An import that takes more than the
target of 7.5 seconds, or is stopped by the 15 seconds, fails its test, after everything else was measured and compared. Only
test_only_recorded_... has no "before" and no limit: it records, and warns when the target is missed.
Every row is invented (TEST-ONLY)."""

import json
import re
import secrets
import time
import warnings
from collections import Counter
from contextlib import contextmanager

import psycopg
import pytest
from psycopg.types.json import Jsonb

from tests.integration import db, fixture_db, requires_db
from tests.payments.test_accounting_db import _creator
from tests.payments.test_ledger_import_0147_db import STOP, WHEN, _admin, _mixed, _more, fill, lines, scans, stopping
from tests.payments.test_ledger_db import _post
from tests.payments.test_ledger_fx_settlement_db import _rzp_usd
from tests.payments.test_ledger_settlement_db import ACTION, _line, _recon, _synced
from tests.payments.test_ledger_stripe_db import _rate, _spost, _stripe_paid
from tests.payments.test_payout_batches_db import record_approver
from tests.payments.test_settlement_history_0124_db import _administrator, _rows, _rows_of, old_db  # noqa: F401 (old_db: the fixture)
from tests.stepup.test_stepup_db import grant, make_verifier

pytestmark = [requires_db, pytest.mark.usefixtures("env"), pytest.mark.timeout(1500)]  # the "before" figures take minutes
TARGET_SECONDS = 7.5
FORMATS = {"razorpay": "razorpay-recon-1", "stripe": "stripe-itemised-1"}
IMPORT = "SELECT public.ledger_settlement_import(%s, 'TEST-ONLY.csv', %s, 1000, %s, 'minor', %s)"
WRITTEN = ("settlements", "states", "lines", "line_states", "matches", "reconciliations")
# what differs between two runs that store the same: the numbers and the times
OWN = ["id", "line_id", "batch_id", "first_batch_id", "settlement_id", "created_at", "observed_at", "matched_at",
       "computed_at"]

# what a new row belongs to, in place of the number that names it
_LINE = ("(SELECT concat(s.provider_ref, ' ', l.line_ref) FROM public.ledger_settlement_lines l "
         "JOIN public.ledger_settlements s ON s.id = l.settlement_id WHERE l.id = x.line_id)")
_SETTLEMENT = "(SELECT s.provider_ref FROM public.ledger_settlements s WHERE s.id = x.settlement_id)"
BELONGS_TO = {"states": _SETTLEMENT, "lines": _SETTLEMENT, "line_states": _LINE, "matches": _LINE}


@pytest.fixture
def at_0147(old_db):  # noqa: F811
    """(the migration by name, the recorded owner): a database of this test's own at 0147."""
    who = _administrator("history")
    record_approver(who[0])  # before 0123, which asks for the payout safeguards first
    old_db("0147")
    return old_db, who


def _vacuum() -> None:
    with fixture_db() as conn:
        for table in ("ledger_entries", "ledger_settlement_batches", *(f"ledger_settlement_{t}" for t in WRITTEN)):
            conn.execute(f"VACUUM ANALYZE public.{table}")


# ── the rows ────────────────────────────────────────────────────────────────────

def _history(record, payments: int = 12_000, files: int = 20, per: int = 10_000) -> None:
    """200,000 lines and matches of earlier settlements, stored as the settlement sync stores them: 20 settlements of 10,000
    lines. They name the ledger's payments again and again, so the ledger stays as large as in the earlier figures."""
    started = time.monotonic()
    for f in range(files):
        assert _synced([_line(f"line_HIS{n}", f"pay_VOL{n % payments + 1}", 10000, settlement=f"setl_HIS{f}",
                              utr=f"UTRHIS{f}", fee=200, tax=36, when=WHEN) for n in range(f * per, (f + 1) * per)],
                       receipt=False)["result"] == "applied"
        _vacuum()  # current statistics, as a database that grew over months has them
    with fixture_db() as conn:
        found = conn.execute("SELECT count(*), count(*) FILTER (WHERE class = 'exact') FROM public.ledger_settlement_matches"
                             ).fetchone()
    record("history_matches", found[0])
    record("history_build_seconds", round(time.monotonic() - started, 1))
    assert found == (files * per, files * per)


PAYMENT = {"stripe": "pi_VOL", "razorpay": "pay_FX"}  # pay_VOL are the rupee payments of fill()
PAYOUT = {"stripe": "po_VOL", "razorpay": "setl_VOL"}
# what the payouts take turns with: the currency that is paid out, and the amount of one payment. 889900 is 100.00 USD at
# another rate than the recorded one. Through Razorpay every payment is a dollar payment; through Stripe one in four is not
PAID_IN = {"stripe": (("INR", 10000), ("INR", 890740), ("INR", 889900), ("USD", 10000)),
           "razorpay": (("INR", 890740), ("INR", 890740), ("INR", 889900), ("USD", 10000))}


def _payout(provider: str, n: int, refunds: int, repeats: int, size: int = 100) -> list[dict]:
    """The lines of payout n. The first `refunds` payments are partly refunded, and the last `repeats` are paid out a second
    time with the same amount, which is the contradiction that the evidence rule alerts."""
    currency, gross = PAID_IN[provider][n % 4]
    payments = size - refunds - repeats
    each = [("payment", k) for k in range(payments)] + [("refund", k) for k in range(refunds)] + [
        ("payment", payments - 1 - k) for k in range(repeats)]
    state = {"utr": None, "settled": None, "status": "available"} if provider == "stripe" else {"utr": f"UTRVOL{n}"}
    return [_line(f"txn_VOL{n}x{number}", f"{PAYMENT[provider]}{n * 100 + k + 1}", gross if kind == "payment" else -gross // 2,
                  kind=kind, settlement=f"{PAYOUT[provider]}{n}", currency=currency, fee=300 if kind == "payment" else 0,
                  when=WHEN, **state) for number, (kind, k) in enumerate(each)]


def _paid_out(provider: str, payouts: list[list[dict]]) -> None:
    """Stored as the provider's API reported them, paid and complete: only that makes a settlement confirmed (0122)."""
    for rows in payouts:
        assert _synced(rows, provider=provider, status={"stripe": "paid", "razorpay": "processed"}[provider],
                       receipt=False)["result"] == "applied"


def _book(provider: str, payments: int) -> None:
    """The ledger rows of the payments 1 to <payments> of _payout, 100 to a payout."""
    sid = _creator()
    if provider == "stripe":
        rate = _rate("89.074")
        first, other = _stripe_paid(sid, "100", "INR"), _stripe_paid(sid, "100", "USD", rate_id=rate, rate="89.074")
        assert _spost(first) == _spost(other) == "recognized"
    else:
        first = other = _rzp_usd(sid)[0]
    columns = ("entry_kind, component, currency, amount_minor, amount_inr_paise, provider, account, exchange_rate_id, "
               "exchange_rate_inr, source_version, fee_bp, tds_bp, rate_id, rule_digest")
    with fixture_db() as conn:
        conn.execute(f"INSERT INTO public.ledger_entries (donation_id, streamer_id, provider_payment_id, {columns}) "
                     f"SELECT md5('{provider}' || n)::uuid, md5('creator' || mod(n, 200))::uuid, '{PAYMENT[provider]}' || n, "
                     f"{columns} FROM generate_series(1, {payments}) n JOIN public.ledger_entries e ON e.donation_id = "
                     "CASE WHEN mod((n - 1) / 100, 4) = 0 THEN %s::uuid ELSE %s::uuid END", (first, other))
    _vacuum()


def _confirmed(conn) -> int:
    return conn.execute("SELECT count(*) FROM public.ledger_settlements s WHERE s.provider_ref ~ '^(po|setl)_VOL' "
                        "AND public.ledger_settlement_confirmed(s.id)").fetchone()[0]


def _late(provider: str, refunds: int, repeats: int, confirmed: int = 100) -> tuple[list[dict], dict]:
    """A file of 100 payouts with 100 lines each, the first `confirmed` of them CONFIRMED, the others known from the file alone,
    and the classes it must get. A confirmed settlement never gets a new line from a file: then it would not be confirmed
    (0122). So for all the work to fall on this import, these payouts were stored while the ledger did not have their payments
    yet; the import then classes all 10,000 lines anew, asks for the evidence of each payment with a second line, and writes
    the alerts."""
    payouts = [_payout(provider, n, refunds, repeats) for n in range(100)]
    _paid_out(provider, payouts[:confirmed])
    _book(provider, 10_000)
    with fixture_db() as conn:
        assert _confirmed(conn) == confirmed
        assert conn.execute("SELECT class, count(*) FROM public.ledger_settlement_matches m JOIN public.ledger_settlement_lines l "
                            "ON l.id = m.line_id WHERE l.line_ref LIKE 'txn_VOL%' GROUP BY 1").fetchall() == [
                                ("unmatched", 100 * confirmed)]
    paid = 100 - refunds  # payment lines of a payout
    classes = {"exact": confirmed // 2 * paid, "fx_difference": confirmed // 4 * paid, "needs_fx_evidence": confirmed // 4 * paid,
               "pending": (100 - confirmed) * paid, "not_compared": 100 * refunds}
    return [row for rows in payouts for row in rows], {name: n for name, n in classes.items() if n}


# ── the measurements ────────────────────────────────────────────────────────────

def _begin(conn, who: tuple, provider: str, rows: list[dict], sha: str, g: dict) -> tuple:
    """Spends the passkey approval in this transaction, as the API does. What IMPORT is then called with."""
    uid, sid, _ = who
    conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)",
                 (g["grant_id"], uid, sid, g["action"], g["target"], g["params_hash"]))
    return provider, sha, FORMATS[provider], Jsonb(rows)


def _approval(who: tuple, provider: str, rows: list[dict], sha: str | None = None) -> tuple[str, dict]:
    sha = sha or secrets.token_hex(32)
    return sha, grant(make_verifier(), *who, {"action": ACTION, "target": f"settlement-file:{sha}", "params": {
        "provider": provider, "rows": str(len(rows)), "sha256": sha, "amount_unit": "minor"}})


def _timed(record, name: str, who: tuple, provider: str, rows: list[dict], *, limit: bool) -> tuple[dict, list[str]]:
    """(the import's result, what it missed: the target or the API's limit). A stopped import is recorded, then measured again
    without the limit, so the report has its real figure too."""
    sha, g = _approval(who, provider, rows)
    started = time.monotonic()
    try:
        with db() as conn, conn.transaction(force_rollback=True):
            if limit:
                assert conn.execute("SHOW statement_timeout").fetchone()[0] == "15s"
            else:
                conn.execute("SET LOCAL statement_timeout = 0")
            args = _begin(conn, who, provider, rows, sha, g)
            before, started = scans(conn), time.monotonic()
            result = conn.execute(IMPORT, args).fetchone()[0]
            took = round(time.monotonic() - started, 2)
            record(f"{name}_seconds", took)
            record(f"{name}_meets_7_5_seconds", took <= TARGET_SECONDS)
            record(f"{name}_scans", json.dumps(_more(before, scans(conn))))
    except psycopg.errors.QueryCanceled:
        record(f"{name}_stopped_after_seconds", round(time.monotonic() - started, 2))
        record(f"{name}_meets_7_5_seconds", False)
        _vacuum()
        result, missed = _timed(record, f"{name}_unlimited", who, provider, rows, limit=False)
        return result, [f"{name}: stopped by the limit of 15 seconds", *missed]
    _vacuum()
    del result["batch_id"]
    record(f"{name}_result", json.dumps(result, sort_keys=True))
    return result, [] if took <= TARGET_SECONDS else [f"{name}: {took} seconds, the target is {TARGET_SECONDS}"]


def _plans(record, name: str, who: tuple, provider: str, rows: list[dict]) -> tuple[dict, int]:
    """One more run of the same import, by the test cluster's superuser acting as hyperchat_app: the whole plan of every
    statement of 0.1 seconds or more, what the import stored in each table, and how often it asked for a payment's settlement
    evidence. (stored, asked)."""
    sha, g = _approval(who, provider, rows)
    plans: list[str] = []

    def noted(diagnostic) -> None:
        text = diagnostic.message_primary or ""
        if "plan:" in text:
            plans.append(text)
    with _admin() as conn, conn.transaction(force_rollback=True):
        last = {t: conn.execute(f"SELECT COALESCE(max(id), 0) FROM public.ledger_settlement_{t}").fetchone()[0]
                for t in WRITTEN}
        conn.execute("LOAD 'auto_explain'")
        for setting in ("log_min_duration = 100", "log_nested_statements = on", "log_analyze = on", "log_buffers = on",
                        "log_timing = off", "log_level = notice", "log_parameter_max_length = 0"):
            conn.execute(f"SET LOCAL auto_explain.{setting}")
        conn.execute("SET LOCAL track_functions = 'all'")
        conn.execute("SET LOCAL ROLE hyperchat_app")
        args = _begin(conn, who, provider, rows, sha, g)
        conn.add_notice_handler(noted)
        assert conn.execute(IMPORT, args).fetchone()[0]["result"] == "imported"
        conn.remove_notice_handler(noted)
        conn.execute("RESET ROLE")
        def content(table: str, where: str, value: str, *args) -> tuple:
            return conn.execute(f"SELECT count(*), md5(string_agg(q.r, '' ORDER BY q.r)) FROM (SELECT concat({value}) AS r "
                                f"FROM public.{table} x WHERE {where}) q", args).fetchone()
        new = "(to_jsonb(x) #- '{context,match_id}') - %s::text[]"
        stored = {t: content(f"ledger_settlement_{t}", "x.id > %s", f"{new}, ' ', {BELONGS_TO.get(t, 'NULL')}", OWN, last[t])
                  for t in WRITTEN}
        for t in WRITTEN:  # the rows that were there already, whole
            stored[f"{t}_before"] = content(f"ledger_settlement_{t}", "x.id <= %s", "to_jsonb(x)", last[t])
        stored["alerts"] = content("system_alerts", "x.created_at = now()", new, OWN)  # its transaction's start is its time
        stored["alert_messages"] = dict(conn.execute("SELECT x.message, count(*) FROM public.system_alerts x "
                                                     "WHERE x.created_at = now() GROUP BY 1").fetchall())
        stored["confirmed"] = _confirmed(conn)
        asked = conn.execute("SELECT COALESCE(sum(calls), 0)::int FROM pg_stat_xact_user_functions "
                             "WHERE funcname = 'ledger_fx_evidence_state'").fetchone()[0]
    for number, plan in enumerate(plans):
        record(f"plan_{name}_{number}", plan)
    record(f"{name}_stored", json.dumps(stored))
    record(f"{name}_evidence_asked", asked)
    _vacuum()
    return stored, asked


def _before_and_after(record, migrate, who: tuple, provider: str, rows: list[dict]
                      ) -> tuple[dict, dict, int, list[str]]:
    """After 0147, then at 0124 on the same rows: the same answer and the same stored rows. (the answer, stored, evidence
    asked, what the import after 0147 missed: each test ends with that, so a miss hides nothing else)."""
    with fixture_db() as conn:
        record("ledger_rows", conn.execute("SELECT count(*) FROM public.ledger_entries").fetchone()[0])
    after, missed = _timed(record, "after", who, provider, rows, limit=True)
    after_stored, asked = _plans(record, "after", who, provider, rows)
    down = migrate("0124", down=True)
    assert down.returncode == 0, down.stderr[-1500:]
    _vacuum()
    before, _ = _timed(record, "before", who, provider, rows, limit=False)
    before_stored, before_asked = _plans(record, "before", who, provider, rows)
    assert after == before  # the same lines, classes and reconciliations
    assert (after_stored, asked) == (before_stored, before_asked)
    return after, after_stored, asked, missed


# ── every stored row, for a smaller file ────────────────────────────────────────

def _plain(value, names: dict, began: str, key: str = ""):
    """The value without what differs between two runs: a row's own number, the transaction's number in the spent approval, a
    number that names another settlement row (that row's own content instead), and the time of the import."""
    if key in names and value is not None:
        return names[key][value]
    if isinstance(value, dict):
        return {k: _plain(v, names, began, k) for k, v in value.items() if k not in ("id", "consumed_txid")}
    if isinstance(value, str) and re.match(r"\d{4}-\d\d-\d\dT", value) and value >= began:
        return "during the import"
    return value


def _changes(who: tuple, provider: str, rows: list[dict], sha: str, g: dict) -> tuple[dict, dict]:
    """The import's answer, and what it changed in the whole database: table -> (rows gone, rows new). Rolled back."""
    with _admin() as conn, conn.transaction(force_rollback=True):
        began = conn.execute("SELECT to_jsonb(now()) #>> '{}'").fetchone()[0]
        before = _rows_of(conn)
        conn.execute("SET LOCAL ROLE hyperchat_app")
        result = conn.execute(IMPORT, _begin(conn, who, provider, rows, sha, g)).fetchone()[0]
        conn.execute("RESET ROLE")
        after = _rows_of(conn)
    found = {t: {row["id"]: row for row in map(json.loads, after[f"ledger_settlement{t}"])}
             for t in ("s", "_batches", "_lines", "_matches")}
    settlement = {i: row["provider_ref"] for i, row in found["s"].items()}
    batch = {i: row["sha256"] for i, row in found["_batches"].items()}
    line = {i: f"{settlement[row['settlement_id']]} {row['line_ref']}" for i, row in found["_lines"].items()}
    # an alert names the newest match of its payment: which of two lines came last is the plan's order, not a result
    payment = {i: f"{settlement[row['settlement_id']]} {row['provider_payment_id']}" for i, row in found["_lines"].items()}
    names = {"settlement_id": settlement, "batch_id": batch, "first_batch_id": batch, "line_id": line,
             "match_id": {i: payment[row["line_id"]] for i, row in found["_matches"].items()}}
    changed = {}
    for table in after:
        old, new = Counter(before[table]), Counter(after[table])
        if old != new:
            changed[table] = tuple(sorted(json.dumps(_plain(json.loads(row), names, began), sort_keys=True)
                                          for row in part.elements()) for part in (old - new, new - old))
    del result["batch_id"]
    return result, changed


def test_a_smaller_mixed_file_stores_the_same_rows_in_every_table(at_0147, record_property):
    """Not only the answer: every row of every table, before and after 0147, and across the migration itself. One file per
    provider, with rupee and foreign payments and every class that each can get, partly stored already."""
    migrate, who = at_0147
    fill(2_000)
    razorpay = _mixed("SMALL", 100)
    assert _synced(razorpay[:20], receipt=False)["result"] == "applied"
    # dollar donations through Razorpay: paid out in rupees, at another rate, twice, in dollars, and known from the file alone
    foreign = [_rzp_usd(_creator(), post=False) for _ in range(5)]
    paid = [pid for _, pid in foreign]
    late = [[_line("FX_1", paid[0], 890740, settlement="setl_FXINR"), _line("FX_2", paid[1], 889900, settlement="setl_FXINR"),
             _line("FX_3", paid[2], 890740, settlement="setl_FXINR"), _line("FX_4", paid[2], 890740, settlement="setl_FXINR")],
            [_line("FX_5", paid[3], 10000, settlement="setl_FXUSD", currency="USD")]]
    for rows in late:
        assert _synced(rows, receipt=False)["result"] == "applied"
    assert [_post(did) for did, _ in foreign] == ["recognized"] * 5
    razorpay += [*late[0], *late[1], _line("FX_6", paid[4], 890740, settlement="setl_FXFILE")]
    # 12 payouts of 20 lines: 4 confirmed and booked late, 4 confirmed and compared already, 4 known from the file alone
    payouts = [_payout("stripe", n, 2, 2, size=20) for n in range(12)]
    for n in (1, 5):  # the second payment of the same donation has another amount
        payouts[n][-1] |= {"gross_minor": 890840, "net_minor": 890540}
    payouts[2][5]["provider_payment_id"] = "pi_NOTOURS"
    _paid_out("stripe", payouts[:4])
    _book("stripe", 1_200)
    _paid_out("stripe", payouts[4:8])
    files = {"razorpay": razorpay, "stripe": [row for rows in payouts for row in rows]}
    approved = {provider: _approval(who, provider, rows) for provider, rows in files.items()}  # unused: each run is undone
    stored = _rows()
    after = {provider: _changes(who, provider, rows, *approved[provider]) for provider, rows in files.items()}
    down = migrate("0124", down=True)
    assert down.returncode == 0, down.stderr[-1500:]
    assert _rows() == stored  # neither the migration nor an import that was undone changed a row
    before = {provider: _changes(who, provider, rows, *approved[provider]) for provider, rows in files.items()}
    migrate("0147")
    assert _rows() == stored
    for provider, (result, changed) in after.items():
        record_property(f"small_{provider}_result", json.dumps(result, sort_keys=True))
        record_property(f"small_{provider}_rows_gone_and_new", json.dumps({t: [len(x) for x in c] for t, c in changed.items()}))
    assert after == before
    result, changed = after["razorpay"]
    assert (result["lines_new"], result["lines_existing"]) == (41, 25)
    assert result["classes"] == {"exact": 46, "fx_difference": 1, "needs_fx_evidence": 1, "pending": 1, "unexplained": 8,
                                 "unmatched": 5, "not_compared": 4}
    assert len(changed["ledger_settlement_lines"][1]) == 41
    assert len(changed["ledger_settlement_matches"][1]) == 46  # 41 new lines and 5 booked late
    assert [json.loads(row)["message"] for row in changed["system_alerts"][1]] == ["refused_duplicate_evidence"]
    result, changed = after["stripe"]
    assert (result["lines_new"], result["lines_existing"]) == (80, 160)
    assert result["classes"] == {"exact": 70, "fx_difference": 37, "needs_fx_evidence": 36, "pending": 72, "unmatched": 1,
                                 "not_compared": 24}
    assert len(changed["ledger_settlement_lines"][1]) == 80
    assert len(changed["ledger_settlement_matches"][1]) == 159  # 80 new lines and 80 booked late, one of them not ours
    # one alert for each contradiction that the import found; those of the payouts compared before were written then
    assert Counter(json.loads(row)["message"] for row in changed["system_alerts"][1]) == {
        "refused_duplicate_evidence": 5, "refused_evidence_conflict": 1}


# ── the same line twice, and a failed import ─────────────────────────────────────

BOTH = pytest.mark.parametrize("provider", ["razorpay", "stripe"])


def _eight(provider: str, first: int) -> list[dict]:
    """160 lines: eight payouts of 20, four confirmed (book their payments afterwards) and four known from the file alone."""
    payouts = [_payout(provider, n, 2, 2, size=20) for n in range(first, first + 8)]
    _paid_out(provider, payouts[:4])
    return [row for rows in payouts for row in rows]


def _imported(who: tuple, provider: str, rows: list[dict], *, sha: str | None = None, g: dict | None = None,
              keep: bool = True) -> dict:
    """One import as the API does it, stored unless keep=False. `g`: an approval of this file that was not used yet."""
    if g is None:
        sha, g = _approval(who, provider, rows, sha)
    with db() as conn, conn.transaction(force_rollback=not keep):
        return conn.execute(IMPORT, _begin(conn, who, provider, rows, sha, g)).fetchone()[0]


def _kept(provider: str, first: int) -> tuple[list, list, list, list]:
    """All that is stored of the eight payouts, without their own numbers: the lines with every state and match and whether the
    match names the payment's own donation; the settlement states; the newest reconciliations; and the alerts."""
    refs = [f"{PAYOUT[provider]}{first + n}" for n in range(8)]
    with fixture_db() as conn:
        found = conn.execute("""
            SELECT array_position(%(refs)s::text[], s.provider_ref), substring(l.line_ref FROM '[0-9]+$')::int AS number, l.kind,
                   l.currency::text, l.gross_minor, l.fee_minor, l.tax_minor, l.net_minor, l.occurred_at, p.n - %(first)s * 100,
                   (SELECT array_agg((t.settled, t.on_hold, t.provider_status, t.settled_at)::text ORDER BY t.id)
                    FROM public.ledger_settlement_line_states t WHERE t.line_id = l.id),
                   (SELECT array_agg((m.class, m.donation_id = md5(%(provider)s::text || p.n)::uuid, m.expected_inr_paise,
                                      m.settled_inr_paise, m.diff_paise)::text ORDER BY m.id)
                    FROM public.ledger_settlement_matches m WHERE m.line_id = l.id)
            FROM public.ledger_settlement_lines l JOIN public.ledger_settlements s ON s.id = l.settlement_id
            CROSS JOIN LATERAL (SELECT substring(l.provider_payment_id FROM '[0-9]+$')::int AS n) p
            WHERE s.provider = %(provider)s AND s.provider_ref = ANY(%(refs)s::text[]) ORDER BY 1, 2""",
                             {"refs": refs, "first": first, "provider": provider}).fetchall()
        states = conn.execute("SELECT array_position(%s::text[], s.provider_ref), t.status, t.utr IS NOT NULL "
                              "FROM public.ledger_settlement_states t JOIN public.ledger_settlements s ON s.id = t.settlement_id "
                              "WHERE s.provider = %s AND s.provider_ref = ANY(%s::text[]) ORDER BY 1, 2, 3",
                              (refs, provider, refs)).fetchall()
        alerts = conn.execute("SELECT p.n - %(first)s * 100, a.message FROM generate_series(%(first)s * 100 + 1, "
                              "%(first)s * 100 + 800) p (n) JOIN public.system_alerts a "
                              "ON a.context ->> 'donation_id' = md5(%(provider)s::text || p.n)::uuid::text ORDER BY 1, 2",
                              {"first": first, "provider": provider}).fetchall()
    return found, states, [_recon(provider, ref) for ref in refs], alerts


@BOTH
def test_stripe_and_foreign_lines_in_overlapping_parts_are_stored_as_in_one_file(at_0147, provider):
    _, who = at_0147
    whole, rows = _eight(provider, 0), _eight(provider, 8)
    _book(provider, 1_600)
    done = _imported(who, provider, whole)
    assert (done["result"], done["lines_new"], done["lines_existing"]) == ("imported", 80, 80)
    assert done["classes"] == {"exact": 36, "fx_difference": 18, "needs_fx_evidence": 18, "pending": 72, "not_compared": 16}
    # not in order, lines in two files, one settlement cut in two
    sha = secrets.token_hex(32)
    parts = [_imported(who, provider, part, sha=name) for part, name in ((rows[110:], sha), (rows[:70], None), (rows[60:115], None))]
    assert [(p["result"], p["lines_new"], p["lines_existing"]) for p in parts] == [
        ("imported", 50, 0), ("imported", 0, 70), ("imported", 30, 25)]
    stored = _kept(provider, 8)
    assert stored == _kept(provider, 0)
    assert len(stored[0]) == 160
    # two payments of each confirmed payout in rupees were paid out twice: one alert each, however many files name them
    assert [message for _, message in stored[3]] == ["refused_duplicate_evidence"] * 6
    # the first part once more, then everything once more as another export: no line, match or alert is added
    assert _imported(who, provider, rows[110:], sha=sha)["result"] == "already_imported"
    again = _imported(who, provider, rows)
    assert (again["lines_new"], again["lines_existing"], again["reconciliations_written"]) == (0, 160, 0)
    assert _kept(provider, 8) == stored
    # another amount is no second line, whether the API or a file stored the first: the whole file is refused
    for n in (5, 85):
        other = [*rows[n - 5:n], {**rows[n], "gross_minor": rows[n]["gross_minor"] + 100, "net_minor": rows[n]["net_minor"] + 100}]
        assert _imported(who, provider, other, keep=False) == {"result": "conflict", "conflicts": 1}


# the alerts of one import are one statement: the trigger sees those written before its own row
ALERT_STOP = """
    CREATE FUNCTION public.test_stop_alert() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF (SELECT count(*)::text FROM public.system_alerts) = TG_ARGV[0] THEN
            RAISE EXCEPTION 'TEST-ONLY' USING ERRCODE = TG_ARGV[1];
        END IF;
        RETURN NEW;
    END $$
"""


@contextmanager
def _stopping(table: str, at: str, how: str):
    """As `stopping`, and for "alerts" the alert that is written when there are `at` of them."""
    if table != "alerts":
        with stopping(table, at, how):
            yield
        return
    with fixture_db() as conn:
        conn.execute("CREATE TRIGGER zz_test_stop BEFORE INSERT ON public.system_alerts FOR EACH ROW "
                     f"EXECUTE FUNCTION public.test_stop_alert('{at}', '{how}')")
    try:
        yield
    finally:
        with fixture_db() as conn:
            conn.execute("DROP TRIGGER zz_test_stop ON public.system_alerts")


@BOTH
def test_a_failed_import_of_stripe_or_foreign_lines_leaves_every_table_as_it_was(at_0147, provider):
    """Every row of every table, for an error of the database and a stop by it, at the first and the last row of each step, the
    alerts included. The approval stays unused: the last one then stores the same file."""
    _, who = at_0147
    rows, sha = _eight(provider, 0), secrets.token_hex(32)
    _book(provider, 800)

    def count(table: str) -> int:
        with fixture_db() as conn:
            return conn.execute(f"SELECT count(*) FROM public.{table}").fetchone()[0]
    with fixture_db() as conn:
        conn.execute(STOP)
        conn.execute(ALERT_STOP)
    alerts, recon = count("system_alerts"), count("ledger_settlement_reconciliations")
    new = ("txn_VOL4x0", "txn_VOL7x19")
    points = {"batches": (sha,), "lines": new, "line_states": new, "matches": ("txn_VOL0x0", "txn_VOL7x19"),
              "alerts": (str(alerts), str(alerts + 5)), "reconciliations": (str(recon), str(recon + 3))}
    before = None
    for table, places in points.items():
        _, g = _approval(who, provider, rows, sha)
        before = _rows()
        for at in places:
            for how in ("53100", "57014"):  # disk full; stopped, as by the statement limit
                with _stopping(table, at, how), pytest.raises(psycopg.Error) as failed:
                    _imported(who, provider, rows, sha=sha, g=g)
                assert failed.value.sqlstate == how, (table, at)
                assert _rows() == before, (table, at, how)
    done = _imported(who, provider, rows, sha=sha, g=g)
    assert (done["result"], done["lines_new"], done["lines_existing"], done["reconciliations_written"]) == ("imported", 80, 80, 4)
    assert count("system_alerts") == alerts + 6


# ── 10,000 lines ────────────────────────────────────────────────────────────────

def test_10000_lines_on_top_of_200000_stored_matches(at_0147, record_property):
    migrate, who = at_0147
    fill(12_000)
    _history(record_property)
    result, stored, _, missed = _before_and_after(record_property, migrate, who, "razorpay", lines(1, 10_000))
    assert result == {"result": "imported", "lines_new": 10_000, "lines_existing": 0, "reconciliations_written": 100,
                      "classes": {"exact": 10_000}}
    assert stored["matches"][0] == 10_000
    assert missed == []


@pytest.mark.parametrize("history", [False, True], ids=["alone", "on_top_of_200000_stored_matches"])
def test_10000_confirmed_stripe_lines_with_their_evidence_and_alerts(at_0147, record_property, history):
    migrate, who = at_0147
    fill(12_000 if history else 2_000)
    if history:
        _history(record_property)
    rows, classes = _late("stripe", refunds=4, repeats=1)
    result, stored, asked, missed = _before_and_after(record_property, migrate, who, "stripe", rows)
    assert result == {"result": "imported", "lines_new": 0, "lines_existing": 10_000, "reconciliations_written": 0,
                      "classes": classes}
    # the steps did run: every line classed anew, the evidence of the five payments of each payout that have a second line,
    # and an alert for each one paid out twice in rupees (in dollars nothing is compared)
    assert (stored["matches"][0], stored["confirmed"], asked) == (10_000, 100, 500)
    assert stored["alert_messages"] == {"refused_duplicate_evidence": 75}
    assert missed == []


def test_10000_foreign_lines_through_razorpay_on_top_of_200000_stored_matches(at_0147, record_property):
    """Every line belongs to a dollar payment. 8,000 lines are of confirmed settlements, 2,000 are new and still pending."""
    migrate, who = at_0147
    fill(12_000)
    _history(record_property)
    rows, classes = _late("razorpay", refunds=4, repeats=1, confirmed=80)
    result, stored, asked, missed = _before_and_after(record_property, migrate, who, "razorpay", rows)
    assert result == {"result": "imported", "lines_new": 2_000, "lines_existing": 8_000, "reconciliations_written": 20,
                      "classes": classes}
    assert (stored["matches"][0], stored["confirmed"], asked) == (10_000, 80, 500)
    assert stored["alert_messages"] == {"refused_duplicate_evidence": 60}  # of the 80 payouts, the 60 in rupees
    assert missed == []


def test_only_recorded_10000_stripe_lines_where_every_payment_has_a_second_line(at_0147, record_property):
    """Beyond a normal file, so no limit and no failure for its time: a missed target is a warning of the run."""
    _, who = at_0147
    fill(12_000)
    rows, classes = _late("stripe", refunds=48, repeats=2)
    result, missed = _timed(record_property, "after", who, "stripe", rows, limit=False)
    stored, asked = _plans(record_property, "after", who, "stripe", rows)
    assert (result["lines_existing"], result["classes"], stored["confirmed"], asked) == (10_000, classes, 100, 5_000)
    assert stored["alert_messages"] == {"refused_duplicate_evidence": 150}
    if missed:
        warnings.warn(f"MISSED: {missed}", stacklevel=1)
