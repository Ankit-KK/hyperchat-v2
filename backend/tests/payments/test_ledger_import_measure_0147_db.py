"""ONE RUN ONLY: before and after migration 0147. The next push removes this file; what stays is test_ledger_import_0147_db.

The figures and plans are the properties of these tests in junit.xml. "Before" is revision 0124 without a statement limit,
"after" is 0147 under hyperchat_app's own 15 seconds. Each import is rolled back and the tables are vacuumed, so every run
starts from the same rows; its seconds do not include the COMMIT. Every line is new, 100 to a settlement, and matches a
payment of 100.00 INR in an invented ledger of 200 creators, 4 rows to a payment. Every row is invented (TEST-ONLY)."""

import json
import os
import secrets
import threading
import time

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from tests.integration import fixture_db, make_donation, requires_db, target, webhook_complete
from tests.jobs.test_jobs_db import factory
from tests.payments.test_accounting_db import _creator
from tests.payments.test_ledger_db import _paid_in, _post
from tests.payments.test_ledger_import_0147_db import ACTION, CREATOR_INDEX, IMPORT, PAYMENT_INDEX, fill, imported, lines
from tests.payments.test_payout_batches_db import record_approver
from tests.payments.test_settlement_history_0124_db import _administrator, old_db  # noqa: F401 (old_db: the fixture)
from tests.stepup.test_stepup_db import grant, make_verifier

pytestmark = [requires_db, pytest.mark.usefixtures("env"), pytest.mark.timeout(900)]  # the "before" figures take minutes
INDEXES = {
    PAYMENT_INDEX: f"CREATE INDEX {PAYMENT_INDEX} ON public.ledger_entries (provider, provider_payment_id, id) "
                   "WHERE entry_kind = 'gross_recognized'",
    CREATOR_INDEX: f"CREATE INDEX {CREATOR_INDEX} ON public.ledger_entries (streamer_id)"}
WRITTEN = ("batches", "lines", "line_states", "matches", "reconciliations")
SEARCHES = {
    "payment": "SELECT l.id FROM public.ledger_entries l WHERE l.provider = 'razorpay' AND l.provider_payment_id = "
               "'pay_VOL777' AND l.entry_kind = 'gross_recognized' ORDER BY l.id LIMIT 1",
    "rupee_payment": "SELECT EXISTS (SELECT 1 FROM public.ledger_entries r WHERE r.provider = 'razorpay' AND "
                     "r.provider_payment_id = 'pay_VOL777' AND r.entry_kind = 'gross_recognized' AND r.currency = 'INR')",
    "creator": "SELECT l.donation_id, sum(l.amount_inr_paise) FROM public.ledger_entries l WHERE l.streamer_id = "
               "md5('creator7')::uuid AND l.posted_at <= now() GROUP BY l.donation_id"}


def _vacuum() -> None:
    with fixture_db() as conn:
        conn.execute("VACUUM ANALYZE public.ledger_entries")
        for table in WRITTEN:
            conn.execute(f"VACUUM ANALYZE public.ledger_settlement_{table}")


def _timed(record, name: str, who: tuple, count: int, *, unlimited: bool) -> dict:
    """The figures are recorded first, so a run over the limit still shows how far it came."""
    started = time.monotonic()
    try:
        result, seconds, found = imported(who, lines(1, count), keep=False, unlimited=unlimited)
    except psycopg.errors.QueryCanceled:
        record(f"{name}_{count}_stopped_after_seconds", round(time.monotonic() - started, 2))
        raise
    record(f"{name}_{count}_seconds", seconds)
    record(f"{name}_{count}_scans", json.dumps(found))
    _vacuum()
    return {k: v for k, v in result.items() if k != "batch_id"}


def _plans(record, name: str, who: tuple) -> None:
    """The plans of the three searches alone, and those of an import of 50 lines from inside the functions."""
    with fixture_db() as conn:
        for search, sql in SEARCHES.items():
            record(f"plan_{name}_{search}", "\n".join(r[0] for r in conn.execute(f"EXPLAIN (ANALYZE, BUFFERS) {sql}")))
    uid, sid, auth = who
    rows, sha = lines(1, 50), secrets.token_hex(32)
    g = grant(make_verifier(), uid, sid, auth, {"action": ACTION, "target": f"settlement-file:{sha}", "params": {
        "provider": "razorpay", "rows": "50", "sha256": sha, "amount_unit": "minor"}})
    seen: dict[str, list] = {}

    def noted(diagnostic) -> None:
        text = diagnostic.message_primary or ""
        if "plan:" in text and " on ledger_entries" in text:
            plan = text.split("plan:", 1)[1].strip()
            seen.setdefault(plan.split("\n")[0][:200], [0, plan])[0] += 1
    try:
        with psycopg.connect(make_conninfo(os.environ["HYPERCHAT_TEST_VERIFY_ADMIN"], dbname=target()[0]),
                             autocommit=True) as conn, conn.transaction(force_rollback=True):
            conn.execute("LOAD 'auto_explain'")
            for setting in ("log_min_duration = 0", "log_nested_statements = on", "log_analyze = on", "log_level = notice"):
                conn.execute(f"SET LOCAL auto_explain.{setting}")
            conn.execute("SET LOCAL ROLE hyperchat_app")
            conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)",
                         (g["grant_id"], uid, sid, g["action"], g["target"], g["params_hash"]))
            conn.add_notice_handler(noted)
            conn.execute(IMPORT, (sha, Jsonb(rows)))
    except psycopg.Error as exc:  # the plans above and the scan counts remain
        record(f"plan_{name}_inside_unavailable", f"{exc.sqlstate} {type(exc).__name__}")
    for number, (times, plan) in enumerate(seen.values()):
        record(f"plan_{name}_inside_{number}_times_{times}", plan[:6000])


def _builds(record, name: str) -> None:
    """Each index alone, before the migration builds both."""
    with fixture_db() as conn:
        record(f"{name}_ledger_rows", conn.execute("SELECT count(*) FROM public.ledger_entries").fetchone()[0])
        record(f"{name}_table_bytes", conn.execute("SELECT pg_table_size('public.ledger_entries')").fetchone()[0])
        record(f"{name}_indexes_bytes_before", conn.execute("SELECT pg_indexes_size('public.ledger_entries')").fetchone()[0])
        for index, sql in INDEXES.items():
            started = time.monotonic()
            conn.execute(sql)
            record(f"{name}_{index}_build_seconds", round(time.monotonic() - started, 3))
            record(f"{name}_{index}_bytes", conn.execute("SELECT pg_relation_size(%s::regclass)", (f"public.{index}",)
                                                         ).fetchone()[0])
            conn.execute(f"DROP INDEX public.{index}")


@pytest.fixture
def at_0124(old_db):  # noqa: F811
    who = _administrator("measure")
    record_approver(who[0])  # before 0123, which asks for the payout safeguards first
    old_db("0124")
    return old_db, who


def test_3000_and_10000_lines_against_48000_ledger_rows(at_0124, record_property):
    migrate, who = at_0124
    fill(12_000)
    _vacuum()
    before = {n: _timed(record_property, "before", who, n, unlimited=True) for n in (3_000, 10_000)}
    _plans(record_property, "before", who)
    _builds(record_property, "ledger48000")
    record_property("upgrade_0147_seconds_with_start", round(migrate("0147"), 2))
    _vacuum()
    _plans(record_property, "after", who)
    after = {n: _timed(record_property, "after", who, n, unlimited=False) for n in (3_000, 10_000)}
    assert after == before  # the same lines, classes and reconciliations
    assert after[10_000]["classes"] == {"exact": 10_000}


def test_1000_and_10000_lines_against_240000_ledger_rows(at_0124, record_property):
    migrate, who = at_0124
    fill(60_000)
    _vacuum()
    before = _timed(record_property, "before", who, 1_000, unlimited=True)
    _builds(record_property, "ledger240000")
    record_property("upgrade_0147_seconds_with_start", round(migrate("0147"), 2))
    _vacuum()
    assert _timed(record_property, "after", who, 1_000, unlimited=False) == before
    assert _timed(record_property, "after", who, 10_000, unlimited=False)["classes"] == {"exact": 10_000}


def test_how_long_confirmations_and_ledger_writes_wait_for_the_migration(at_0124, record_property):
    """One payment confirmed and one donation posted, over and over, while the migration runs on 240,000 ledger rows."""
    migrate, _ = at_0124
    fill(60_000)
    _vacuum()
    sid, count = _creator(), 250
    pending = [make_donation(sid, 100, payment="pending") for _ in range(count)]
    paid = [_paid_in(sid, "100", "100", "INR")[0] for _ in range(count)]
    took: dict[str, list] = {"confirmation": [], "ledger_write": []}
    stop, errors = threading.Event(), []

    def repeat(name, work, items):
        try:
            for item in items:
                if stop.is_set():
                    return
                started = time.monotonic()
                assert work(item)
                took[name].append((started, time.monotonic()))
                time.sleep(0.02)
        except BaseException as exc:  # noqa: BLE001 (reported by the test itself)
            errors.append(repr(exc)[:300])
    threads = [threading.Thread(target=repeat, args=a) for a in (
        ("confirmation", lambda d: webhook_complete(factory(), d, accounting=True).payment_status == "success", pending),
        ("ledger_write", lambda d: _post(d) == "recognized", paid))]
    for t in threads:
        t.start()
    time.sleep(2)
    began = time.monotonic()
    migrate("0147")
    ended = time.monotonic()
    time.sleep(1)
    stop.set()
    for t in threads:
        t.join(60)
    for name, runs in took.items():
        for when, inside in (("during", True), ("otherwise", False)):
            waits = sorted(b - a for a, b in runs if (a < ended and b > began) == inside)
            record_property(f"{name}_{when}_count", len(waits))
            if waits:
                record_property(f"{name}_{when}_median_ms", round(waits[len(waits) // 2] * 1000, 1))
                record_property(f"{name}_{when}_longest_ms", round(waits[-1] * 1000, 1))
    record_property("migration_seconds_with_start", round(ended - began, 2))
    assert errors == []
    assert all(any(a < ended and b > began for a, b in runs) for runs in took.values())
