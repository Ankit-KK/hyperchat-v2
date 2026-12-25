"""Migration 0147, the 10,000-line limit and the answers of a failed settlement import (docs/ledger-settlements.md).

Each test has a copy of the empty database at the newest revision, with an invented ledger. The API and its functions run as
hyperchat_app with its own 15-second limit. Seconds are in junit.xml. Every row is invented (TEST-ONLY)."""

import hashlib
import logging
import os
import secrets
import tempfile
import threading
import time
from contextlib import asynccontextmanager, contextmanager

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from app.core.config import get_settings
from app.routers import ledger_settlements as route
from tests import integration
from tests.integration import db, fixture_db, make_donation, requires_db, set_accounting, target, webhook_complete
from tests.jobs.test_jobs_db import factory
from tests.payments.test_accounting_db import _creator
from tests.payments.test_ledger_db import LEDGER, POST, _paid_in, _post, as_role
from tests.payments.test_ledger_settlement_db import ACTION, _inr_donation, _line, _recon, record_owner
from tests.payments.test_ledger_settlement_routes_db import HEADER, _owner, _url
from tests.payments.test_ledger_settlement_routes_db import _post as _send
from tests.payments.test_settlement_history_0124_db import _administrator, _rows
from tests.stepup.test_mfa_api import _api, _verifier, ceremony, consumed
from tests.stepup.test_stepup_db import grant, make_verifier

pytestmark = [requires_db, pytest.mark.usefixtures("env")]
PAYMENT_INDEX, CREATOR_INDEX = "ledger_entries_payment_idx", "ledger_entries_streamer_idx"
WHEN = "2026-11-30T00:53:20Z"  # 1796000000 in a file
IMPORT = "SELECT public.ledger_settlement_import('razorpay', 'TEST-ONLY.csv', %s, 1000, 'razorpay-recon-1', 'minor', %s)"


# ── a database, a ledger, and imports into it ───────────────────────────────────

@pytest.fixture
def fresh(env, verify_db):
    """db(), fixture_db(), the step-up verifier and the API all open this test's own database."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(integration, "TARGET", f"{verify_db}:{target()[1]}")
        patch.setenv("HYPERCHAT_DB_NAME", verify_db)
        get_settings.cache_clear()
        set_accounting("active", "apply")
        yield verify_db
    get_settings.cache_clear()


def fill(payments: int, creators: int = 200) -> str:
    """One real donation of 100.00 INR, and its ledger rows once more for each invented payment pay_VOL<n>. The creator of
    the real one."""
    sid = _creator()
    did, _ = _inr_donation(sid)
    columns = ("entry_kind, component, currency, amount_minor, amount_inr_paise, provider, account, source_version, fee_bp, "
               "tds_bp, rate_id, rule_digest")
    with fixture_db() as conn:
        conn.execute(f"INSERT INTO public.ledger_entries (donation_id, streamer_id, provider_payment_id, {columns}) "
                     f"SELECT md5('volume' || n)::uuid, md5('creator' || mod(n, {creators}))::uuid, 'pay_VOL' || n, {columns} "
                     f"FROM public.ledger_entries e CROSS JOIN generate_series(1, {payments}) n WHERE e.donation_id = %s",
                     (did,))
        conn.execute("ANALYZE public.ledger_entries")
    return sid


def lines(first: int, last: int, settlement=lambda n: f"setl_VOL{(n - 1) // 100 + 1}") -> list[dict]:
    """New lines of the payments pay_VOL<first> to pay_VOL<last>, by default 100 to a settlement."""
    return [_line(f"line_VOL{n}", f"pay_VOL{n}", 10000, settlement=settlement(n), utr=None, fee=200, tax=36, when=WHEN)
            for n in range(first, last + 1)]


def scans(conn) -> dict[str, int]:
    """How often the ledger was read from end to end, and each new index searched, in this session so far."""
    return {name: conn.execute("SELECT COALESCE(pg_stat_get_xact_numscans(to_regclass(%s)), 0)", (f"public.{name}",)
                               ).fetchone()[0] for name in ("ledger_entries", PAYMENT_INDEX, CREATOR_INDEX)}


def _more(before: dict, after: dict) -> dict:
    return {name: after[name] - before[name] for name in before}


def approval(who: tuple, rows: list[dict], sha: str) -> dict:
    """The passkey approval of one file. An administrator gets ten in ten minutes, and each is valid for two minutes."""
    return grant(make_verifier(), *who, {"action": ACTION, "target": f"settlement-file:{sha}", "params": {
        "provider": "razorpay", "rows": str(len(rows)), "sha256": sha, "amount_unit": "minor"}})


def imported(who: tuple, rows: list[dict], *, sha: str | None = None, keep: bool = True, unlimited: bool = False,
             g: dict | None = None) -> tuple[dict, float, dict]:
    """(result, seconds, scans) of one import by `who`, as the API does it: the passkey and the import in one transaction.
    keep=False rolls it back. `g`: an approval that was not used yet."""
    uid, sid, _ = who
    sha = sha or secrets.token_hex(32)
    g = g or approval(who, rows, sha)
    with db() as conn, conn.transaction(force_rollback=not keep):
        if unlimited:
            conn.execute("SET LOCAL statement_timeout = 0")
        conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)",
                     (g["grant_id"], uid, sid, g["action"], g["target"], g["params_hash"]))
        before, started = scans(conn), time.monotonic()
        result = conn.execute(IMPORT, (sha, Jsonb(rows))).fetchone()[0]
        return result, round(time.monotonic() - started, 2), _more(before, scans(conn))


def owner(name: str) -> tuple:
    who = _administrator(name)
    record_owner(who[0])
    return who


@contextmanager
def _admin():
    """The test cluster's superuser in this test's database."""
    with psycopg.connect(make_conninfo(os.environ["HYPERCHAT_TEST_VERIFY_ADMIN"], dbname=target()[0]),
                         autocommit=True) as conn:
        yield conn


@pytest.fixture
def client(fresh, monkeypatch):
    """`client()` starts the real API and the step-up verifier on this test's database."""
    ended = []

    def start():
        path = os.path.join(tempfile.mkdtemp(prefix="stepup-"), "stepup.sock")
        server, thread = _verifier(path)
        api, capture = _api(monkeypatch, path)
        ended.append((api, capture, server, thread))
        return api
    yield start
    for api, capture, server, thread in ended:
        api.__exit__(None, None, None)
        logging.getLogger().removeHandler(capture)
        server.should_exit = True
        thread.join(10)


def _file(first: int, last: int, settlement: str) -> bytes:
    return (HEADER + "".join(f"pay_VOL{n},payment,0,10000,10000,INR,0,0,{settlement},,,1796000000\n"
                             for n in range(first, last + 1))).encode()


def _approved(b, headers, auth, body: bytes) -> str:
    sha = hashlib.sha256(body).hexdigest()
    return ceremony(b, headers, auth, ACTION, f"settlement-file:{sha}", {
        "provider": "razorpay", "rows": str(body.count(b"\n") - 1), "sha256": sha, "amount_unit": "minor"})["grant_id"]


# ── the searches ────────────────────────────────────────────────────────────────

def test_a_file_no_longer_reads_the_whole_ledger_for_every_line(fresh, record_property):
    fill(12_000)
    who = owner("scans")

    def checked(rows):
        with db() as conn, conn.transaction():
            before = scans(conn)
            result = conn.execute("SELECT public.ledger_settlement_preview(%s, 'razorpay', %s, %s)",
                                  (who[0], secrets.token_hex(32), Jsonb(rows))).fetchone()[0]
            return result, _more(before, scans(conn))
    few, _, few_scans = imported(who, lines(1, 300), keep=False)
    many, _, many_scans = imported(who, lines(1, 3_000), keep=False)
    check, check_scans = checked(lines(1, 300))
    with fixture_db() as conn:  # the same without the index: the count does see a full read
        conn.execute(f"DROP INDEX public.{PAYMENT_INDEX}")
    old, _, old_scans = imported(who, lines(1, 300), keep=False)
    old_check, old_check_scans = checked(lines(1, 300))
    for name, value in {"import_300": few_scans, "import_3000": many_scans, "check_300": check_scans,
                        "import_300_without": old_scans, "check_300_without": old_check_scans}.items():
        record_property(f"scans_{name}", str(value))
    assert few["classes"] == old["classes"] == check["classes"] == old_check["classes"] == {"exact": 300}
    assert many["classes"] == {"exact": 3_000}
    # a full read or two per file is no problem; one per line is
    for found, count in ((few_scans, 300), (many_scans, 3_000), (check_scans, 300)):
        assert found["ledger_entries"] <= 5 and found[PAYMENT_INDEX] >= count, found
    for found in (old_scans, old_check_scans):
        assert found["ledger_entries"] >= 300 and found[PAYMENT_INDEX] == 0, found


def test_a_creators_payout_figures_no_longer_read_the_whole_ledger(fresh, record_property):
    sid = fill(12_000)

    def read():
        with fixture_db() as conn, conn.transaction():
            before = scans(conn)
            rows = conn.execute("SELECT o_creator FROM public.ledger_payout_donations(%s, clock_timestamp())", (sid,)).fetchall()
            return rows, _more(before, scans(conn))
    rows, found = read()
    with fixture_db() as conn:
        conn.execute(f"DROP INDEX public.{CREATOR_INDEX}")
    old_rows, old = read()
    record_property("scans_creator", str(found))
    record_property("scans_creator_without", str(old))
    assert len(rows) == 1 and rows == old_rows
    assert found["ledger_entries"] == 0 and found[CREATOR_INDEX] >= 1, found
    assert old["ledger_entries"] >= 1, old


# ── 10,000 lines within the API's own limit ─────────────────────────────────────

def test_a_settlement_of_30000_lines_is_stored_in_three_files_within_the_limit(client, fresh, record_property):
    """Three files of 10,000 lines of ONE settlement: the work grows with what is stored, so the last is the hardest."""
    with db() as conn:  # the runtime role's own limit, not one of this test
        assert conn.execute("SHOW statement_timeout").fetchone()[0] == "15s"
        assert conn.execute("SELECT current_user::text, current_database()::text").fetchone() == ("hyperchat_app", fresh)
    fill(30_000)
    b, headers, auth = _owner(client(), "stl-parts")
    stored = []
    for part in range(3):
        body = _file(part * 10_000 + 1, (part + 1) * 10_000, "setl_TESTlarge")
        started = time.monotonic()
        check = _send(b, headers, body, _url(dry_run=True))
        record_property(f"check_{part + 1}_seconds", round(time.monotonic() - started, 2))
        assert check.status_code == 200 and check.json()["classes"] == {"exact": 10_000}, check.text[:500]
        g = _approved(b, headers, auth, body)
        started = time.monotonic()
        r = _send(b, headers, body, _url(), grant=g)
        record_property(f"import_{part + 1}_seconds", round(time.monotonic() - started, 2))
        assert r.status_code == 200, r.text[:500]
        out = r.json()
        assert (out["result"], out["lines_new"], out["lines_existing"], out["classes"]) == (
            "imported", 10_000, 0, {"exact": 10_000})
        stored.append(out["batch_id"])
    with fixture_db() as conn:
        assert [i for i, in conn.execute("SELECT id FROM public.ledger_settlement_batches ORDER BY id")] == stored
        assert conn.execute("SELECT count(*), count(DISTINCT provider_payment_id), count(DISTINCT settlement_id) "
                            "FROM public.ledger_settlement_lines").fetchone() == (30_000, 30_000, 1)
        assert conn.execute("SELECT count(*), count(DISTINCT line_id), count(DISTINCT donation_id), min(class), max(class) "
                            "FROM public.ledger_settlement_matches").fetchone() == (30_000, 30_000, 30_000, "exact", "exact")
    assert _recon("razorpay", "setl_TESTlarge") == [("bank_credit", "late", 300_000_000, None, None)]


# ── splitting cannot store anything twice ───────────────────────────────────────

def _mixed(name: str, first: int) -> list[dict]:
    """60 lines of one settlement: payments, some of another amount, some unknown to HyperChat, and refunds."""
    rows = []
    for n in range(1, 61):
        pid, ref = f"pay_VOL{first + n}", f"{name}_{n:02}"
        if n % 13 == 0:
            rows.append(_line(ref, pid, -4000, kind="refund", settlement=f"setl_{name}", utr=f"UTR{name}", when=WHEN))
        else:
            rows.append(_line(ref, "pay_NOTOURS" + ref if n % 11 == 0 else pid, 9000 if n % 7 == 0 else 10000,
                              settlement=f"setl_{name}", utr=f"UTR{name}", fee=200, tax=36, when=WHEN))
    return rows


def _stored(name: str) -> tuple:
    """All that is stored of a settlement, without its own name and numbers."""
    with fixture_db() as conn:
        found = conn.execute("""
            SELECT right(l.line_ref, 2), l.kind, l.currency::text, l.gross_minor, l.fee_minor, l.tax_minor, l.net_minor,
                   l.occurred_at,
                   (SELECT array_agg((t.settled, t.on_hold, t.settled_at)::text ORDER BY t.id)
                    FROM public.ledger_settlement_line_states t WHERE t.line_id = l.id),
                   (SELECT array_agg((m.class, m.expected_inr_paise, m.settled_inr_paise, m.diff_paise)::text ORDER BY m.id)
                    FROM public.ledger_settlement_matches m WHERE m.line_id = l.id)
            FROM public.ledger_settlement_lines l JOIN public.ledger_settlements s ON s.id = l.settlement_id
            WHERE s.provider_ref = %s ORDER BY 1""", (f"setl_{name}",)).fetchall()
        states = conn.execute("SELECT count(*) FROM public.ledger_settlement_states t JOIN public.ledger_settlements s "
                              "ON s.id = t.settlement_id WHERE s.provider_ref = %s", (f"setl_{name}",)).fetchone()
    return found, states, _recon("razorpay", f"setl_{name}")


def test_a_settlement_in_overlapping_parts_is_stored_as_in_one_file(fresh):
    fill(200)
    who = owner("split")
    whole, _, _ = imported(who, _mixed("WHOLE", 0))
    assert (whole["lines_new"], whole["lines_existing"]) == (60, 0)
    assert set(whole["classes"]) == {"exact", "unexplained", "unmatched", "not_compared"}
    rows, sha = _mixed("PARTS", 100), secrets.token_hex(32)
    # not in order, 10 lines in two files, and the first file once more as another export
    parts = [imported(who, part, sha=name)[0] for part, name in (
        (rows[45:], sha), (rows[:25], None), (rows[15:45], None), (rows[45:], None))]
    assert [(p["lines_new"], p["lines_existing"]) for p in parts] == [(15, 0), (25, 0), (20, 10), (0, 15)]
    assert imported(who, rows[45:], sha=sha)[0]["result"] == "already_imported"
    assert _stored("PARTS") == _stored("WHOLE")
    # the same line with another amount is no second line: the whole file is refused
    other = [*rows[:5], {**rows[5], "gross_minor": 8000, "net_minor": 7764}]
    assert imported(who, other, keep=False)[0] == {"result": "conflict", "conflicts": 1}


# ── a failed import leaves nothing, and says only what is certain ───────────────

STOP = """
    CREATE FUNCTION public.test_stop() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE here text := COALESCE(to_jsonb(NEW) ->> 'line_ref', to_jsonb(NEW) ->> 'sha256',
        (SELECT l.line_ref FROM public.ledger_settlement_lines l WHERE l.id = (to_jsonb(NEW) ->> 'line_id')::bigint),
        (SELECT count(*)::text FROM public.ledger_settlement_reconciliations));
    BEGIN
        IF here IS NOT DISTINCT FROM TG_ARGV[0] THEN
            IF TG_ARGV[1] = 'wait' THEN PERFORM pg_sleep(60);
            ELSE RAISE EXCEPTION 'TEST-ONLY' USING ERRCODE = TG_ARGV[1]; END IF;
        END IF;
        RETURN NEW;
    END $$
"""


@contextmanager
def stopping(table: str, at: str, how: str):
    """An import fails when it writes this row: its line, or for a reconciliation the number of those before it."""
    table = f"public.ledger_settlement_{table}"
    with fixture_db() as conn:
        conn.execute(f"CREATE TRIGGER zz_test_stop BEFORE INSERT ON {table} FOR EACH ROW "
                     f"EXECUTE FUNCTION public.test_stop('{at}', '{how}')")
    try:
        yield
    finally:
        with fixture_db() as conn:
            conn.execute(f"DROP TRIGGER zz_test_stop ON {table}")


def test_an_import_that_fails_anywhere_leaves_every_table_as_it_was(fresh):
    """Every row of every table. An error of the database and a stop by it, at each point. The approval stays unused: the
    same one is presented again after each failure."""
    fill(400)
    who = owner("atomic")
    with fixture_db() as conn:
        conn.execute(STOP)
    assert imported(who, lines(301, 400))[0]["result"] == "imported"  # one settlement and its reconciliation are there
    rows, sha = lines(1, 200, lambda n: f"setl_STOP{(n - 1) // 40}"), secrets.token_hex(32)  # five settlements
    each = ("line_VOL1", "line_VOL100", "line_VOL200")
    points = {"batches": (sha,), "lines": each, "line_states": each, "matches": each,
              "reconciliations": ("1", "3", "5")}  # the first, the third and the last of them
    for table, places in points.items():
        g = approval(who, rows, sha)
        before = _rows()
        for at in places:
            for how in ("53100", "57014"):  # disk full; stopped, as by the statement limit
                with stopping(table, at, how), pytest.raises(psycopg.Error) as failed:
                    imported(who, rows, sha=sha, g=g)
                assert failed.value.sqlstate == how, (table, at)
                assert _rows() == before, (table, at, how)
    done, _, _ = imported(who, rows, sha=sha, g=g)  # the same file and approval afterwards
    assert (done["result"], done["lines_new"], done["reconciliations_written"]) == ("imported", 200, 5)


REQUEST_TABLES = {"sessions", "rate_limits"}  # what any signed-in request may write: the last use, the request count


def _changed(before: dict) -> set[str]:
    after = _rows()
    return {table for table in after if after[table] != before[table]}


def test_the_answer_to_a_failed_import(client, fresh, monkeypatch):
    with _admin() as conn:  # in this database only: the limit stops an import after two seconds
        conn.execute(f'ALTER ROLE hyperchat_app IN DATABASE "{fresh}" SET statement_timeout = \'2s\'')
    fill(200)
    with fixture_db() as conn:
        conn.execute(STOP)
    b, headers, auth = _owner(client(), "stl-answers")
    body = _file(1, 200, "setl_TESTanswer")

    def failed(grant_id):
        before = _rows()
        r = _send(b, headers, body, _url(), grant=grant_id)
        assert _changed(before) <= REQUEST_TABLES and not consumed(grant_id)
        assert _send(b, headers, body, _url(dry_run=True)).json()["result"] == "preview"
        return r.status_code, r.json()["code"], r.json()["error"]

    g = _approved(b, headers, auth, body)
    with stopping("matches", "pay_VOL200", "53100"):
        assert failed(g) == (503, *route._FAILED)
    with stopping("matches", "pay_VOL200", "wait"):  # the database's own limit ends it
        assert failed(g) == (503, *route._STOPPED)

    def disconnect():  # as a restart or a lost connection: the API gets no word from the database
        with _admin() as conn:
            for _ in range(200):
                if conn.execute("SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity WHERE datname = %s "
                                "AND wait_event = 'PgSleep'", (fresh,)).fetchone()[0]:
                    return
                time.sleep(0.02)
    with stopping("matches", "pay_VOL200", "wait"):
        ending = threading.Thread(target=disconnect)
        ending.start()
        assert failed(g) == (503, *route._UNKNOWN)
        ending.join()

    # stored, but the answer to the COMMIT never arrives
    armed, consume, transaction = [], route.consume, psycopg.AsyncConnection.transaction

    async def consumed_now(cur, grant_):
        await consume(cur, grant_)
        armed.append(True)

    @asynccontextmanager
    async def lost(self, *args, **kwargs):
        async with transaction(self, *args, **kwargs) as tx:
            yield tx
        if armed:
            armed.clear()
            raise psycopg.OperationalError("TEST-ONLY: no answer to the COMMIT")
    with monkeypatch.context() as patch:
        patch.setattr(route, "consume", consumed_now)
        patch.setattr(psycopg.AsyncConnection, "transaction", lost)
        r = _send(b, headers, body, _url(), grant=g)
    assert (r.status_code, r.json()["code"], r.json()["error"]) == (503, *route._UNKNOWN) and consumed(g)
    # what the answer tells the owner to do gives the truth, and a second try stores nothing twice
    assert _send(b, headers, body, _url(dry_run=True)).json()["result"] == "already_imported"
    again, before = _approved(b, headers, auth, body), _rows()
    assert _send(b, headers, body, _url(), grant=again).json()["result"] == "already_imported" and not consumed(again)
    assert _changed(before) <= REQUEST_TABLES
    with fixture_db() as conn:
        assert conn.execute("SELECT (SELECT count(*) FROM public.ledger_settlement_batches), "
                            "(SELECT count(*) FROM public.ledger_settlement_lines)").fetchone() == (1, 200)


# ── building the indexes ────────────────────────────────────────────────────────

def test_a_payment_is_confirmed_while_an_index_is_being_built_and_only_the_ledger_waits(fresh):
    """CREATE INDEX holds SHARE on ledger_entries until its transaction ends; the same lock stands in for it here."""
    with _admin() as conn:  # a confirmation that did wait would fail after five seconds, not hang
        conn.execute(f'ALTER ROLE hyperchat_app IN DATABASE "{fresh}" SET lock_timeout = \'5s\'')
    sid = _creator()
    pending = make_donation(sid, 100, payment="pending")
    paid, _ = _inr_donation(sid)
    late, _ = _paid_in(sid, "100", "100", "INR")  # paid, not in the ledger yet
    with fixture_db() as building, building.transaction():
        building.execute("LOCK TABLE public.ledger_entries IN SHARE MODE")
        assert webhook_complete(factory(), pending, accounting=True).payment_status == "success"
        with db("hyperchat_readonly") as conn:  # reading goes on too
            assert conn.execute("SELECT count(*) FROM public.ledger_entries WHERE donation_id = %s", (paid,)).fetchone()[0]
        with as_role(LEDGER) as conn, pytest.raises(psycopg.errors.LockNotAvailable):
            conn.execute("SET lock_timeout = '300ms'")
            conn.execute(POST, (late,))
    assert _post(late) == "recognized"
