"""TEMPORARY: 10,000 lines on top of a long match history, and 10,000 Stripe lines, before and after migration 0147. Removed
when main is merged in at 0147's turn; what stays is test_ledger_import_0147_db.

The figures and plans are the properties of these tests in junit.xml. "After" is 0147 under hyperchat_app's own 15 seconds,
"before" is the same database taken back to revision 0124, without a limit. Each import is rolled back and the tables are
vacuumed, so every run starts from the same rows; its seconds do not include the COMMIT. The target is 7.5 seconds: whether it
was met is recorded, not asserted; the 15 seconds are asserted. The last test has no "before" and no limit: it only records.
Every row is invented (TEST-ONLY)."""

import json
import re
import secrets
import time
from collections import Counter

import psycopg
import pytest
from psycopg.types.json import Jsonb

from tests.integration import db, fixture_db, requires_db
from tests.payments.test_accounting_db import _creator
from tests.payments.test_ledger_import_0147_db import WHEN, _admin, _mixed, _more, fill, lines, scans
from tests.payments.test_ledger_db import _post
from tests.payments.test_ledger_fx_settlement_db import _rzp_usd
from tests.payments.test_ledger_settlement_db import ACTION, _line, _synced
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


def _payout(n: int, refunds: int, repeats: int, size: int = 100) -> list[dict]:
    """The lines of payout n. The payouts take turns: rupee payments; dollar payments paid out in rupees at the recorded rate;
    at another rate; and paid out in dollars. The first `refunds` payments are partly refunded, and the last `repeats` are paid
    out a second time with the same amount, which is the contradiction that the evidence rule alerts."""
    currency, gross = (("INR", 10000), ("INR", 890740), ("INR", 889900), ("USD", 10000))[n % 4]
    payments = size - refunds - repeats
    each = [("payment", k) for k in range(payments)] + [("refund", k) for k in range(refunds)] + [
        ("payment", payments - 1 - k) for k in range(repeats)]
    return [_line(f"txn_VOL{n}x{number}", f"pi_VOL{n * 100 + k + 1}", gross if kind == "payment" else -gross // 2, kind=kind,
                  settlement=f"po_VOL{n}", currency=currency, fee=300 if kind == "payment" else 0, utr=None, settled=None,
                  status="available", when=WHEN) for number, (kind, k) in enumerate(each)]


def _paid_out(payouts: list[list[dict]]) -> None:
    """Stored as Stripe's API reported them, paid and complete: only that makes a settlement confirmed (0122)."""
    for rows in payouts:
        assert _synced(rows, provider="stripe", status="paid")["result"] == "applied"


def _book_stripe(payments: int) -> None:
    """The ledger rows of the payments pi_VOL1 to pi_VOL<payments>, 100 to a payout of _payout."""
    sid, rate = _creator(), _rate("89.074")
    rupee, dollar = _stripe_paid(sid, "100", "INR"), _stripe_paid(sid, "100", "USD", rate_id=rate, rate="89.074")
    assert _spost(rupee) == _spost(dollar) == "recognized"
    columns = ("entry_kind, component, currency, amount_minor, amount_inr_paise, provider, account, exchange_rate_id, "
               "exchange_rate_inr, source_version, fee_bp, tds_bp, rate_id, rule_digest")
    with fixture_db() as conn:
        conn.execute(f"INSERT INTO public.ledger_entries (donation_id, streamer_id, provider_payment_id, {columns}) "
                     f"SELECT md5('stripe' || n)::uuid, md5('creator' || mod(n, 200))::uuid, 'pi_VOL' || n, {columns} "
                     f"FROM generate_series(1, {payments}) n JOIN public.ledger_entries e ON e.donation_id = "
                     "CASE WHEN mod((n - 1) / 100, 4) = 0 THEN %s::uuid ELSE %s::uuid END", (rupee, dollar))
    _vacuum()


def _confirmed(conn) -> int:
    return conn.execute("SELECT count(*) FROM public.ledger_settlements s WHERE s.provider = 'stripe' "
                        "AND public.ledger_settlement_confirmed(s.id)").fetchone()[0]


def _stripe(refunds: int, repeats: int) -> tuple[list[dict], dict]:
    """A file of 100 payouts with 100 lines each, every one CONFIRMED, and the classes it must get. A confirmed settlement
    never gets a new line from a file: then it would not be confirmed (0122). So for all the work to fall on this import, the
    payouts were stored while the ledger did not have their payments yet; the import then classes all 10,000 lines anew, asks
    for the evidence of each payment with a second line, and writes the alerts."""
    payouts = [_payout(n, refunds, repeats) for n in range(100)]
    _paid_out(payouts)
    _book_stripe(10_000)
    with fixture_db() as conn:
        assert _confirmed(conn) == 100
        assert conn.execute("SELECT class, count(*) FROM public.ledger_settlement_matches m JOIN public.ledger_settlement_lines l "
                            "ON l.id = m.line_id WHERE l.line_ref LIKE 'txn_VOL%' GROUP BY 1").fetchall() == [("unmatched", 10_000)]
    paid = 100 - refunds  # payment lines of a payout
    return [row for rows in payouts for row in rows], {
        "exact": 50 * paid, "fx_difference": 25 * paid, "needs_fx_evidence": 25 * paid, "not_compared": 100 * refunds}


# ── the measurements ────────────────────────────────────────────────────────────

def _begin(conn, who: tuple, provider: str, rows: list[dict], sha: str, g: dict) -> tuple:
    """Spends the passkey approval in this transaction, as the API does. What IMPORT is then called with."""
    uid, sid, _ = who
    conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)",
                 (g["grant_id"], uid, sid, g["action"], g["target"], g["params_hash"]))
    return provider, sha, FORMATS[provider], Jsonb(rows)


def _approval(who: tuple, provider: str, rows: list[dict]) -> tuple[str, dict]:
    sha = secrets.token_hex(32)
    return sha, grant(make_verifier(), *who, {"action": ACTION, "target": f"settlement-file:{sha}", "params": {
        "provider": provider, "rows": str(len(rows)), "sha256": sha, "amount_unit": "minor"}})


def _timed(record, name: str, who: tuple, provider: str, rows: list[dict], *, limit: bool) -> tuple[dict, bool]:
    """(the import's result, whether it ended within the API's limit). A stopped import is recorded, then measured again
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
        return _timed(record, f"{name}_unlimited", who, provider, rows, limit=False)[0], False
    _vacuum()
    del result["batch_id"]
    record(f"{name}_result", json.dumps(result, sort_keys=True))
    return result, True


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


def _before_and_after(record, migrate, who: tuple, provider: str, rows: list[dict]) -> tuple[dict, dict, int]:
    """After 0147, then at 0124 on the same rows: the same answer and the same stored rows. (the answer, stored, evidence
    asked)."""
    with fixture_db() as conn:
        record("ledger_rows", conn.execute("SELECT count(*) FROM public.ledger_entries").fetchone()[0])
    after, in_time = _timed(record, "after", who, provider, rows, limit=True)
    after_stored, asked = _plans(record, "after", who, provider, rows)
    down = migrate("0124", down=True)
    assert down.returncode == 0, down.stderr[-1500:]
    _vacuum()
    before, _ = _timed(record, "before", who, provider, rows, limit=False)
    before_stored, before_asked = _plans(record, "before", who, provider, rows)
    assert after == before  # the same lines, classes and reconciliations
    assert (after_stored, asked) == (before_stored, before_asked)
    assert in_time, "stopped by the API's own limit: the figures are in junit.xml"
    return after, after_stored, asked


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
    payouts = [_payout(n, 2, 2, size=20) for n in range(12)]
    for n in (1, 5):  # the second payment of the same donation has another amount
        payouts[n][-1] |= {"gross_minor": 890840, "net_minor": 890540}
    payouts[2][5]["provider_payment_id"] = "pi_NOTOURS"
    _paid_out(payouts[:4])
    _book_stripe(1_200)
    _paid_out(payouts[4:8])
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


# ── 10,000 lines ────────────────────────────────────────────────────────────────

def test_10000_lines_on_top_of_200000_stored_matches(at_0147, record_property):
    migrate, who = at_0147
    fill(12_000)
    _history(record_property)
    result, stored, _ = _before_and_after(record_property, migrate, who, "razorpay", lines(1, 10_000))
    assert result == {"result": "imported", "lines_new": 10_000, "lines_existing": 0, "reconciliations_written": 100,
                      "classes": {"exact": 10_000}}
    assert stored["matches"][0] == 10_000


def test_10000_confirmed_stripe_lines_with_their_evidence_and_alerts(at_0147, record_property):
    migrate, who = at_0147
    fill(2_000)
    rows, classes = _stripe(refunds=4, repeats=1)
    result, stored, asked = _before_and_after(record_property, migrate, who, "stripe", rows)
    assert result == {"result": "imported", "lines_new": 0, "lines_existing": 10_000, "reconciliations_written": 0,
                      "classes": classes}
    # the steps did run: every line classed anew, the evidence of the five payments of each payout that have a second line,
    # and an alert for each one paid out twice in rupees (in dollars nothing is compared)
    assert (stored["matches"][0], stored["confirmed"], asked) == (10_000, 100, 500)
    assert stored["alert_messages"] == {"refused_duplicate_evidence": 75}


@pytest.mark.parametrize(("history", "refunds", "repeats"), [(False, 48, 2), (True, 4, 1)],
                         ids=["every_payment_has_a_second_line", "long_history"])
def test_only_recorded_10000_confirmed_stripe_lines_in_harder_cases(at_0147, record_property, history, refunds, repeats):
    """No limit and nothing asserted about the time: one case beyond a normal file, and both cases above together."""
    _, who = at_0147
    fill(12_000)
    if history:
        _history(record_property)
    rows, classes = _stripe(refunds, repeats)
    result, _ = _timed(record_property, "after", who, "stripe", rows, limit=False)
    stored, asked = _plans(record_property, "after", who, "stripe", rows)
    assert (result["lines_existing"], result["classes"], stored["confirmed"], asked) == (
        10_000, classes, 100, 100 * (refunds + repeats))
    assert stored["alert_messages"] == {"refused_duplicate_evidence": 75 * repeats}
