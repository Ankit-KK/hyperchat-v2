"""TEMPORARY: 10,000 lines on top of a long match history, and 10,000 Stripe lines, before and after migration 0147. Removed
when main is merged in at 0147's turn; what stays is test_ledger_import_0147_db.

The figures and plans are the properties of these tests in junit.xml. "After" is 0147 under hyperchat_app's own 15 seconds,
"before" is the same database taken back to revision 0124, without a limit. Each import is rolled back and the tables are
vacuumed, so every run starts from the same rows; its seconds do not include the COMMIT. The last test has no "before" and no
limit: it only records. Every row is invented (TEST-ONLY)."""

import json
import secrets
import time

import psycopg
import pytest
from psycopg.types.json import Jsonb

from tests.integration import db, fixture_db, requires_db
from tests.payments.test_accounting_db import _creator
from tests.payments.test_ledger_import_0147_db import WHEN, _admin, _more, fill, lines, scans
from tests.payments.test_ledger_settlement_db import ACTION, _line, _synced
from tests.payments.test_ledger_stripe_db import _rate, _spost, _stripe_paid
from tests.payments.test_payout_batches_db import record_approver
from tests.payments.test_settlement_history_0124_db import _administrator, old_db  # noqa: F401 (old_db: the fixture)
from tests.stepup.test_stepup_db import grant, make_verifier

pytestmark = [requires_db, pytest.mark.usefixtures("env"), pytest.mark.timeout(1500)]  # the "before" figures take minutes
FORMATS = {"razorpay": "razorpay-recon-1", "stripe": "stripe-itemised-1"}
IMPORT = "SELECT public.ledger_settlement_import(%s, 'TEST-ONLY.csv', %s, 1000, %s, 'minor', %s)"
WRITTEN = ("settlements", "states", "lines", "line_states", "matches", "reconciliations")
# what differs between two runs that store the same: the numbers and the times
OWN = ["id", "line_id", "batch_id", "first_batch_id", "settlement_id", "created_at", "observed_at", "matched_at",
       "computed_at"]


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


def _stripe(refunds: int) -> tuple[list[dict], dict]:
    """A file of 100 payouts with 100 lines each, `refunds` of them a partial refund of a payment of the same payout, and the
    classes it must get. The payouts take turns: rupee payments; dollar payments paid out in rupees at the recorded rate; at
    another rate; and paid out in dollars. The first 80 payouts are already stored as Stripe's API reported them, paid, which
    is the evidence a foreign payment needs; the last 20 are known from the file alone."""
    sid, rate = _creator(), _rate("89.074")
    rupee, dollar = _stripe_paid(sid, "100", "INR"), _stripe_paid(sid, "100", "USD", rate_id=rate, rate="89.074")
    assert _spost(rupee) == _spost(dollar) == "recognized"
    columns = ("entry_kind, component, currency, amount_minor, amount_inr_paise, provider, account, exchange_rate_id, "
               "exchange_rate_inr, source_version, fee_bp, tds_bp, rate_id, rule_digest")
    with fixture_db() as conn:
        conn.execute(f"INSERT INTO public.ledger_entries (donation_id, streamer_id, provider_payment_id, {columns}) "
                     f"SELECT md5('stripe' || n)::uuid, md5('creator' || mod(n, 200))::uuid, 'pi_VOL' || n, {columns} "
                     "FROM generate_series(1, 10000) n JOIN public.ledger_entries e ON e.donation_id = "
                     "CASE WHEN mod((n - 1) / 100, 4) = 0 THEN %s::uuid ELSE %s::uuid END", (rupee, dollar))
    _vacuum()
    rows, payments = [], 100 - refunds
    for payout in range(100):
        currency, gross = (("INR", 10000), ("INR", 890740), ("INR", 889900), ("USD", 10000))[payout % 4]
        ref = f"po_VOL{payout}"
        own = [_line(f"txn_VOL{payout * 100 + k}", f"pi_VOL{payout * 100 + k % payments + 1}",
                     gross if k < payments else -gross // 2, kind="payment" if k < payments else "refund", settlement=ref,
                     currency=currency, fee=300 if k < payments else 0, utr=None, settled=None, status="available",
                     when=WHEN) for k in range(100)]
        if payout < 80:
            assert _synced(own, provider="stripe", status="paid")["result"] == "applied"
        rows += own
    _vacuum()
    return rows, {"exact": 40 * payments, "fx_difference": 20 * payments, "needs_fx_evidence": 20 * payments,
                  "pending": 20 * payments, "not_compared": 100 * refunds}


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
            record(f"{name}_seconds", round(time.monotonic() - started, 2))
            record(f"{name}_scans", json.dumps(_more(before, scans(conn))))
    except psycopg.errors.QueryCanceled:
        record(f"{name}_stopped_after_seconds", round(time.monotonic() - started, 2))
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
        alerts = conn.execute("SELECT count(*) FROM public.system_alerts").fetchone()[0]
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
        stored = {t: conn.execute(f"SELECT count(*), md5(string_agg(q.r, '' ORDER BY q.r)) FROM (SELECT (to_jsonb(x) - "
                                  f"%s::text[])::text AS r FROM public.ledger_settlement_{t} x WHERE x.id > %s) q",
                                  (OWN, last[t])).fetchone() for t in WRITTEN}
        stored["alerts"] = conn.execute("SELECT count(*) FROM public.system_alerts").fetchone()[0] - alerts
        asked = conn.execute("SELECT COALESCE(sum(calls), 0)::int FROM pg_stat_xact_user_functions "
                             "WHERE funcname = 'ledger_fx_evidence_state'").fetchone()[0]
    for number, plan in enumerate(plans):
        record(f"plan_{name}_{number}", plan)
    record(f"{name}_stored", json.dumps(stored))
    record(f"{name}_evidence_asked", asked)
    _vacuum()
    return stored, asked


def _before_and_after(record, migrate, who: tuple, provider: str, rows: list[dict]) -> tuple[dict, int]:
    """After 0147, then at 0124 on the same rows: the same answer and the same stored rows. (the answer, evidence asked)."""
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
    return after, asked


def test_10000_lines_on_top_of_200000_stored_matches(at_0147, record_property):
    migrate, who = at_0147
    fill(12_000)
    _history(record_property)
    result, _ = _before_and_after(record_property, migrate, who, "razorpay", lines(1, 10_000))
    assert result == {"result": "imported", "lines_new": 10_000, "lines_existing": 0, "reconciliations_written": 100,
                      "classes": {"exact": 10_000}}


def test_10000_stripe_lines_with_foreign_payments_and_their_evidence(at_0147, record_property):
    migrate, who = at_0147
    fill(2_000)
    rows, classes = _stripe(refunds=5)
    result, asked = _before_and_after(record_property, migrate, who, "stripe", rows)
    assert result == {"result": "imported", "lines_new": 2_000, "lines_existing": 8_000, "reconciliations_written": 20,
                      "classes": classes}
    assert asked == 500  # every payment that has a second line: the evidence rule did run


@pytest.mark.parametrize(("history", "refunds"), [(False, 50), (True, 5)], ids=["every_payment_refunded", "long_history"])
def test_only_recorded_10000_stripe_lines_in_harder_cases(at_0147, record_property, history, refunds):
    """No limit and nothing asserted about the time: one case beyond a normal file, and both cases above together."""
    _, who = at_0147
    fill(12_000)
    if history:
        _history(record_property)
    rows, classes = _stripe(refunds)
    result, _ = _timed(record_property, "after", who, "stripe", rows, limit=False)
    _, asked = _plans(record_property, "after", who, "stripe", rows)
    assert (result["lines_new"], result["classes"], asked) == (2_000, classes, 100 * refunds)
