"""A5 settlement sync (migration 0099) on PostgreSQL, run as hyperchat_settle against the synthetic fake providers
(settlement_sync_fixtures/; no network): settlements land in 0094's tables as API batches; a duplicate fetch is a no-op;
a run that fails part-way keeps what it applied and the next run resumes; a total mismatch or a changed line becomes a
discrepancy row and an alert, never a silent fix; a Stripe payout never writes a bank receipt (no India funds control);
hyperchat_settle can do nothing but its six writers; the manual request needs a step-up grant even in draft. The
owner's switch (0131) is on for these tests; test_settlement_sync_controls_db.py tests it.

Every row here is TEST-ONLY (provider ids ..._TEST...), removed after each test."""

import asyncio
import copy
import inspect
import re
import secrets
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.types.json import Jsonb

from app.core.config import Settings
from app.ledger import settlement_import, settlement_sync, settlement_sync_clients as clients
from app.ledger.settlement_sync import SettlementSync
from tests.integration import PG_HOST, db, fixture_db, requires_db, target
from tests.payments.settlement_sync_fakes import FakeProvider, Sleeps, load
from tests.stepup.test_stepup_db import enrolled, grant, verifier  # noqa: F401 (verifier: the fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env")]
SETTLE = "hyperchat_settle"
NOW = datetime(2026, 12, 3, tzinfo=UTC)
SYNC_TABLES = ("ledger_settlement_discrepancies", "ledger_settlement_sync_runs", "ledger_settlement_sync_requests",
               "ledger_settlement_sync_switches", "ledger_settlement_sync_config_reports")
DELETE_ORDER = SYNC_TABLES + ("ledger_settlement_reconciliations", "ledger_settlement_receipts",
                              "ledger_settlement_matches", "ledger_settlement_line_states", "ledger_settlement_lines",
                              "ledger_settlement_states", "ledger_settlements", "ledger_settlement_batches")
SETTLE_FUNCTIONS = {"ledger_settlement_sync_start(text,integer,integer,integer)",
                    "ledger_settlement_sync_apply(uuid,text,text,text,text,bigint,jsonb)",
                    "ledger_settlement_sync_report(uuid,text,text)",
                    "ledger_settlement_sync_finish(uuid,boolean,text,timestamp with time zone,integer)",
                    "ledger_settlement_sync_check_stale()",
                    "ledger_settlement_sync_config_report(text,boolean)"}  # 0131
ACTION = "ledger.settlement.sync"


@pytest.fixture(autouse=True)
def _small_pages(monkeypatch):
    monkeypatch.setattr(clients, "RAZORPAY_PAGE", 2)
    monkeypatch.setattr(clients, "RAZORPAY_RECON_PAGE", 2)
    monkeypatch.setattr(clients, "STRIPE_PAGE", 2)


def _switch(provider: str, enabled: bool) -> None:
    """The owner's switch as a fixture row (its writer needs the owner's passkey: test_settlement_sync_controls_db)."""
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.ledger_settlement_sync_switches (provider, enabled, reason, changed_by, "
                     "grant_id) VALUES (%s, %s, 'test: the owner switched it', gen_random_uuid(), gen_random_uuid())",
                     (provider, enabled))


@pytest.fixture(autouse=True)
def _switched_on():
    """0131: the sync is off by default; these tests run it switched on."""
    for provider in ("razorpay", "stripe"):
        _switch(provider, True)


@pytest.fixture(autouse=True)
def _clean():
    yield
    with fixture_db() as conn, conn.transaction():
        for t in DELETE_ORDER:
            conn.execute(f"ALTER TABLE public.{t} DISABLE TRIGGER {t}_append_only")
            conn.execute(f"DELETE FROM public.{t}")
            conn.execute(f"ALTER TABLE public.{t} ENABLE TRIGGER {t}_append_only")
        conn.execute("DELETE FROM public.system_alerts WHERE source = 'settlement_sync'")


def _settle_factory(role: str = SETTLE):
    name, port = target()

    @asynccontextmanager
    async def connect():
        async with await psycopg.AsyncConnection.connect(
                f"host={PG_HOST} port={port} dbname={name} user={role}", autocommit=True) as conn:
            yield conn
    return connect


def _client(provider: str, fake: FakeProvider):
    kw = {"transport": fake.transport, "sleep": Sleeps()}
    if provider == "razorpay":
        return clients.RazorpaySettlementClient("rzp_test_TESTONLY", "TEST-ONLY-secret", **kw)
    return clients.StripeSettlementClient("rk_test_TESTONLY", **kw)


def _sync(provider: str, fake: FakeProvider, interval: int = 6) -> str:
    return asyncio.run(SettlementSync(_settle_factory(), now=lambda: NOW).run_provider(
        provider, _client(provider, fake), interval, 7))


def _rows(sql: str, args=None) -> list:
    with fixture_db() as conn:
        return conn.execute(sql, args).fetchall()


def _age_runs(hours: float) -> None:
    """Move every run, and the switch's history (0131), `hours` into the past."""
    with fixture_db() as conn, conn.transaction():
        for t, column in (("ledger_settlement_sync_runs", "at"), ("ledger_settlement_sync_switches", "changed_at")):
            conn.execute(f"ALTER TABLE public.{t} DISABLE TRIGGER {t}_append_only")
            conn.execute(f"UPDATE public.{t} SET {column} = {column} - make_interval(secs => %s)", (hours * 3600,))
            conn.execute(f"ALTER TABLE public.{t} ENABLE TRIGGER {t}_append_only")


def test_both_providers_sync_every_page_into_api_batches_and_report_the_mismatch():
    rzp, stp = FakeProvider("razorpay"), FakeProvider("stripe")
    assert _sync("razorpay", rzp) == "succeeded"
    assert _sync("stripe", stp) == "succeeded"
    batches = _rows("SELECT source, provider, label, imported_by, grant_id, amount_unit FROM public.ledger_settlement_batches "
                    "ORDER BY id")
    assert [b[2] for b in batches] == ["api:setl_TEST0000000001", "api:setl_TEST0000000002", "api:setl_TEST0000000003",
                                       "api:po_TEST000000001", "api:po_TEST000000002"]
    assert {(b[0], b[1]) for b in batches} == {("razorpay_api", "razorpay"), ("stripe_api", "stripe")}
    assert all(b[3] is None and b[4] is None and b[5] == "minor" for b in batches)
    lines = dict(_rows("SELECT line_ref, net_minor FROM public.ledger_settlement_lines"))
    assert len(lines) == 5 + 5  # three pages of recon rows; two pages of balance transactions, the payout's own left out
    assert "txn_TESTPO0000001" not in lines and lines["txn_TESTRE0000001"] == -2000
    assert set(_rows("SELECT currency FROM public.ledger_settlement_lines WHERE line_ref LIKE 'txn_%'")) == {("USD",),
                                                                                                         ("EUR",)}
    # the mismatch: setl_TEST0000000003 reports 29000, its line nets 29292
    assert _rows("SELECT settlement_ref, reported_minor, computed_minor FROM public.ledger_settlement_discrepancies "
                 "WHERE code = 'total_mismatch'") == [("setl_TEST0000000003", 29000, 29292)]
    assert _rows("SELECT message, context->>'provider', context->>'settlement_ref' FROM public.system_alerts "
                 "WHERE source = 'settlement_sync' AND context->>'kind' = 'settlement_discrepancy' "
                 "AND message = 'total_mismatch'") == [("total_mismatch", "razorpay", "setl_TEST0000000003")]
    # no donation is posted in this database: the payment and refund lines are reported unmatched, never guessed
    unmatched = {r[0] for r in _rows("SELECT line_ref FROM public.ledger_settlement_discrepancies WHERE code = 'unmatched'")}
    assert unmatched == {"pay_TESTPAY0000001", "rfnd_TESTRFD000001", "pay_TESTPAY0000002", "pay_TESTPAY0000003",
                         "txn_TESTCH0000001", "txn_TESTRE0000001", "txn_TESTCH0000002"}
    assert _rows("SELECT provider, event, settlements FROM public.ledger_settlement_sync_runs WHERE event <> 'started' "
                 "ORDER BY id") == [("razorpay", "succeeded", 3), ("stripe", "succeeded", 2)]
    assert all(m == "GET" for m, _, _ in rzp.requests + stp.requests)


def test_a_stripe_settlement_never_writes_a_receipt_or_india_funds_control():
    assert _sync("stripe", FakeProvider("stripe")) == "succeeded"
    assert _rows("SELECT count(*) FROM public.ledger_settlement_receipts") == [(0,)]
    assert _rows("SELECT count(*) FROM public.ledger_settlement_reconciliations WHERE stage = 'hyperchat_control'") == [(0,)]
    # the non-INR lines are never given an INR settled value (A1/A4 decide that), and the receipt writer is not ours
    assert _rows("SELECT count(*) FROM public.ledger_settlement_matches WHERE settled_inr_paise IS NOT NULL") == [(0,)]
    with db(SETTLE) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("SELECT public.ledger_settlement_receipt_record('stripe', 'hyperchat_control', 'po_TEST000000001', "
                     "'REF1', 'USD', 2625, current_date, NULL, NULL, NULL)")


def test_a_duplicate_fetch_is_a_no_op_and_the_next_run_waits_for_its_interval():
    assert _sync("razorpay", FakeProvider("razorpay")) == "succeeded"
    before = _rows("SELECT count(*) FROM public.ledger_settlement_batches")
    assert _sync("razorpay", FakeProvider("razorpay")) == "not_due"  # within six hours
    _age_runs(7)
    again = FakeProvider("razorpay")
    assert _sync("razorpay", again) == "succeeded"
    assert again.requests  # it did fetch everything again
    assert _rows("SELECT count(*) FROM public.ledger_settlement_batches") == before  # already_applied: nothing written
    assert _rows("SELECT count(*) FROM public.ledger_settlement_discrepancies WHERE code = 'total_mismatch'") == [(1,)]
    # the second run starts from the first run's watermark less the overlap
    starts = _rows("SELECT fetch_from FROM public.ledger_settlement_sync_runs WHERE event = 'started' ORDER BY id")
    assert starts[1][0] == NOW - timedelta(days=3)


def test_a_run_that_fails_part_way_keeps_what_it_applied_and_the_next_run_resumes():
    broken = FakeProvider("stripe", fail={"balance_transactions:po_TEST000000002": [503] * clients.MAX_TRIES})
    assert _sync("stripe", broken) == "failed"
    assert _rows("SELECT label FROM public.ledger_settlement_batches") == [("api:po_TEST000000001",)]
    assert _rows("SELECT event, error_code FROM public.ledger_settlement_sync_runs WHERE event <> 'started'") == [
        ("failed", "unavailable")]
    assert _rows("SELECT message, context->>'provider' FROM public.system_alerts WHERE source = 'settlement_sync' "
                 "AND context->>'kind' = 'settlement_sync_failed'") == [("unavailable", "stripe")]
    _age_runs(1)  # past the retry pause; the watermark did not move, so the window is the same
    assert _sync("stripe", FakeProvider("stripe")) == "succeeded"
    assert [r[0] for r in _rows("SELECT label FROM public.ledger_settlement_batches ORDER BY id")] == [
        "api:po_TEST000000001", "api:po_TEST000000002"]


def test_a_refetch_with_changed_money_facts_is_refused_whole_and_reported():
    assert _sync("stripe", FakeProvider("stripe")) == "succeeded"
    data = copy.deepcopy(load("stripe"))
    txn = data["balance_transactions:po_TEST000000002"][0]["data"][0]
    txn["fee"], txn["net"] = 118, 2882  # the provider now says a different fee for a stored line
    _age_runs(7)
    assert _sync("stripe", FakeProvider("stripe", data)) == "succeeded"
    assert _rows("SELECT settlement_ref, code FROM public.ledger_settlement_discrepancies WHERE code = 'line_conflict'") == [
        ("po_TEST000000002", "line_conflict")]
    assert _rows("SELECT fee_minor FROM public.ledger_settlement_lines WHERE line_ref = 'txn_TESTCH0000002'") == [(117,)]


def test_a_stripe_payout_that_fails_days_after_it_was_paid_is_read_again_and_recorded():
    assert _sync("stripe", FakeProvider("stripe")) == "succeeded"
    _age_runs(7)
    data = copy.deepcopy(load("stripe"))
    payout = data["payouts"][0]["data"][0]
    payout["status"], payout["failure_balance_transaction"] = "failed", "txn_TESTPOFAIL001"
    page = data["balance_transactions:po_TEST000000001"][-1]["data"]
    page.append(page[-1] | {"id": "txn_TESTPOFAIL001", "amount": 2625, "net": 2625, "reporting_category": "payout_reversal"})
    assert _sync("stripe", FakeProvider("stripe", data)) == "succeeded"
    starts = _rows("SELECT fetch_from FROM public.ledger_settlement_sync_runs WHERE event = 'started' ORDER BY id")
    assert starts[1][0] == NOW - timedelta(days=14)  # 5 business days plus the payout's own travel time
    assert _rows("SELECT t.status FROM public.ledger_settlement_states t JOIN public.ledger_settlements s "
                 "ON s.id = t.settlement_id WHERE s.provider_ref = 'po_TEST000000001' AND t.status IS NOT NULL "
                 "ORDER BY t.id") == [("paid",), ("failed",)]
    assert _rows("SELECT count(*) FROM public.ledger_settlement_discrepancies WHERE settlement_ref = 'po_TEST000000001' "
                 "AND code = 'total_mismatch'") == [(0,)]


def test_recorded_stripe_disputes_are_stored_and_a_negative_payout_total_agrees():
    assert _sync("stripe", FakeProvider("stripe", load("stripe_recorded"))) == "succeeded"
    assert _rows("SELECT line_ref, kind, gross_minor, fee_minor, net_minor FROM public.ledger_settlement_lines "
                 "ORDER BY id") == [("txn_W3x936f15f420dd", "dispute", -481, 1500, -1981),
                                    ("txn_W3x7f178139efbe", "dispute", 481, 0, 481)]
    # the disputed donations are not in this database: unmatched is reported, and the total agrees
    assert _rows("SELECT code, count(*) FROM public.ledger_settlement_discrepancies GROUP BY code") == [("unmatched", 2)]


@pytest.mark.parametrize(("category", "code"), [("refund_failure", "unknown_type"), ("refund", "bad_row")])
def test_a_failed_refunds_returned_money_refuses_the_payout_whatever_stripe_calls_it(category, code):
    """No kind can hold it yet (a refund line must be negative). Stripe's category for it is not confirmed: both refuse."""
    data = copy.deepcopy(load("stripe"))
    data["balance_transactions:po_TEST000000001"][0]["data"][1] |= {"amount": 2000, "net": 2000,
                                                                    "reporting_category": category}
    assert _sync("stripe", FakeProvider("stripe", data)) == "succeeded"
    assert _rows("SELECT code FROM public.ledger_settlement_discrepancies WHERE settlement_ref = 'po_TEST000000001'") == [
        (code,)]
    assert _rows("SELECT count(*) FROM public.ledger_settlements WHERE provider_ref = 'po_TEST000000001'") == [(0,)]


def test_a_rate_with_more_than_eight_decimals_refuses_the_payout_and_is_reported():
    """The parser, 0094's row check and its numeric(18,8) column hold eight: refused whole, never rounded."""
    data = copy.deepcopy(load("stripe"))
    data["balance_transactions:po_TEST000000002"][0]["data"][0]["exchange_rate"] = 0.012065973
    assert _sync("stripe", FakeProvider("stripe", data)) == "succeeded"
    assert _rows("SELECT code FROM public.ledger_settlement_discrepancies WHERE settlement_ref = 'po_TEST000000002'") == [
        ("bad_row",)]
    assert _rows("SELECT count(*) FROM public.system_alerts WHERE source = 'settlement_sync' AND message = 'bad_row' "
                 "AND context->>'settlement_ref' = 'po_TEST000000002'") == [(1,)]
    assert _rows("SELECT count(*) FROM public.ledger_settlements WHERE provider_ref = 'po_TEST000000002'") == [(0,)]


def test_a_client_refusal_is_a_discrepancy_and_an_alert():
    data = copy.deepcopy(load("razorpay"))
    data["recon:2026-12-02"][2]["items"][0]["type"] = "dispute_reversal_new"  # a type the mapping does not know
    assert _sync("razorpay", FakeProvider("razorpay", data)) == "succeeded"
    assert _rows("SELECT settlement_ref, code FROM public.ledger_settlement_discrepancies WHERE code = 'unknown_type'") == [
        ("setl_TEST0000000003", "unknown_type")]
    assert _rows("SELECT count(*) FROM public.ledger_settlements WHERE provider_ref = 'setl_TEST0000000003'") == [(0,)]


def _razorpay(change) -> FakeProvider:
    data = copy.deepcopy(load("razorpay"))
    change(data)
    return FakeProvider("razorpay", data)


def _discrepancies(ref: str) -> list:
    return [r[0] for r in _rows("SELECT code FROM public.ledger_settlement_discrepancies WHERE settlement_ref = %s "
                                "AND line_ref IS NULL ORDER BY id", (ref,))]


def _set_hold(value: bool):
    def change(data):
        data["recon:2026-12-02"][0]["items"][0]["on_hold"] = value
    return change


def test_a_malformed_row_is_stored_as_a_discrepancy_and_alerted():
    def change(data):
        data["recon:2026-12-02"][0]["items"][0]["credit"] += 1  # not amount - fee - tax
    ref = load("razorpay")["recon:2026-12-02"][0]["items"][0]["settlement_id"]
    assert _sync("razorpay", _razorpay(change)) == "succeeded"
    assert _discrepancies(ref) == ["bad_row"]
    assert _rows("SELECT context->>'settlement_ref' FROM public.system_alerts WHERE source = 'settlement_sync' "
                 "AND message = 'bad_row'") == [(ref,)]


def test_every_code_the_parser_and_the_clients_can_emit_is_stored():
    """Read from the source, so a new refusal code the definer does not accept fails here."""
    source = inspect.getsource(settlement_import) + inspect.getsource(clients)
    codes = set(re.findall(r'SettlementFileError\("([a-z_]+)"', source)) | set(re.findall(r'refusal="([a-z_]+)"', source))
    codes |= {"payout_not_automatic"}  # passed by position
    codes -= {"bad_request"}  # parse_report's own arguments; the sync calls the two parsers directly
    assert {"bad_row", "unknown_type", "no_lines"} <= codes and "parse_report" not in inspect.getsource(settlement_sync)
    with db(SETTLE) as conn:
        run = conn.execute("SELECT public.ledger_settlement_sync_start('razorpay', 6, 7, 3)").fetchone()[0]["run_id"]
        for code in sorted(codes):
            assert conn.execute("SELECT public.ledger_settlement_sync_report(%s, %s, %s)", (run, f"setl_{code}", code)
                                ).fetchone()[0] == {"result": "refused", "code": code}
    assert {r[0] for r in _rows("SELECT code FROM public.ledger_settlement_discrepancies")} == codes


def test_a_settlement_the_database_refuses_to_take_fails_the_run_and_keeps_the_watermark():
    def change(data):
        data["settlements"][0]["items"][0]["utr"] = "not a utr!"
    bad = load("razorpay")["settlements"][0]["items"][0]["id"]
    assert _sync("razorpay", _razorpay(change)) == "failed"
    assert _rows("SELECT event, error_code, fetched_to FROM public.ledger_settlement_sync_runs "
                 "WHERE event <> 'started'") == [("failed", "bad_request", None)]
    assert _rows("SELECT message FROM public.system_alerts WHERE source = 'settlement_sync' "
                 "AND context->>'kind' = 'settlement_sync_failed'") == [("bad_request",)]
    stored = {r[0] for r in _rows("SELECT provider_ref FROM public.ledger_settlements")}
    assert bad not in stored and len(stored) == 2  # the others in the window are still applied


def test_a_run_the_database_will_not_close_is_not_a_success():
    ahead = SettlementSync(_settle_factory(), now=lambda: datetime.now(UTC) + timedelta(hours=1))
    assert asyncio.run(ahead.run_provider("razorpay", _client("razorpay", FakeProvider("razorpay")), 6, 7)) == "failed"
    assert _rows("SELECT event FROM public.ledger_settlement_sync_runs") == [("started",)]


@pytest.mark.parametrize("states", [(True, False, True), (False, True, False)])
def test_a_hold_that_returns_to_an_earlier_value_is_stored_as_the_newest(states):
    line = load("razorpay")["recon:2026-12-02"][0]["items"][0]["entity_id"]
    for hold in states:
        assert _sync("razorpay", _razorpay(_set_hold(hold))) == "succeeded"
        _age_runs(7)
    held = "SELECT t.on_hold FROM public.ledger_settlement_line_states t JOIN public.ledger_settlement_lines l " \
           "ON l.id = t.line_id WHERE l.line_ref = %s ORDER BY t.id"
    assert [r[0] for r in _rows(held, (line,))] == list(states)
    batches = _rows("SELECT count(*) FROM public.ledger_settlement_batches")
    assert _sync("razorpay", _razorpay(_set_hold(states[-1]))) == "succeeded"  # unchanged since: nothing is written
    assert _rows("SELECT count(*) FROM public.ledger_settlement_batches") == batches
    assert len(_rows(held, (line,))) == 3


def test_a_status_that_returns_to_an_earlier_value_is_stored_as_the_newest():
    ref = load("razorpay")["settlements"][0]["items"][0]["id"]
    for status in ("processed", "failed", "processed"):
        def change(data, status=status):
            data["settlements"][0]["items"][0]["status"] = status
        assert _sync("razorpay", _razorpay(change)) == "succeeded"
        _age_runs(7)
    assert [r[0] for r in _rows("SELECT t.status FROM public.ledger_settlement_states t JOIN public.ledger_settlements s "
                                "ON s.id = t.settlement_id WHERE s.provider_ref = %s AND t.status IS NOT NULL "
                                "ORDER BY t.id", (ref,))] == ["processed", "failed", "processed"]


def test_a_utr_that_first_appears_on_the_lines_is_stored():
    def without(data, lines_too):
        data["settlements"][0]["items"][0]["utr"] = None
        for page in data["recon:2026-12-02"] if lines_too else []:
            for row in page["items"]:
                row["settlement_utr"] = None
    utrs = ("SELECT t.utr FROM public.ledger_settlement_states t JOIN public.ledger_settlements s "
            "ON s.id = t.settlement_id WHERE s.provider_ref = 'setl_TEST0000000001' AND t.utr IS NOT NULL")
    assert _sync("razorpay", _razorpay(lambda d: without(d, True))) == "succeeded"
    assert _rows(utrs) == []
    _age_runs(7)
    assert _sync("razorpay", _razorpay(lambda d: without(d, False))) == "succeeded"
    assert _rows(utrs) == [("TESTUTR000000001",)]


def test_a_changed_provider_total_over_unchanged_lines_is_reported():
    ref = load("razorpay")["settlements"][0]["items"][0]["id"]
    assert _sync("razorpay", FakeProvider("razorpay")) == "succeeded"
    assert _discrepancies(ref) == []
    _age_runs(7)

    def change(data):
        data["settlements"][0]["items"][0]["amount"] += 1
    assert _sync("razorpay", _razorpay(change)) == "succeeded"
    assert _discrepancies(ref) == ["total_mismatch"]


def test_a_manual_request_needs_a_step_up_grant_and_makes_the_next_pass_due(verifier):  # noqa: F811
    with db() as conn:  # hyperchat_app without a grant: refused even in draft, nothing written
        assert conn.execute("SELECT public.ledger_settlement_sync_request('razorpay')").fetchone()[0] == {
            "result": "step_up_required"}
    assert _sync("razorpay", FakeProvider("razorpay")) == "succeeded"
    assert _sync("razorpay", FakeProvider("razorpay")) == "not_due"
    uid, sid, auth = enrolled(verifier, "s2-" + secrets.token_hex(4))
    g = grant(verifier, uid, sid, auth, {"action": ACTION, "target": "settlement-sync:razorpay",
                                         "params": {"provider": "razorpay"}})
    with db() as conn, conn.transaction():
        conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)",
                     (g["grant_id"], uid, sid, g["action"], g["target"], g["params_hash"]))
        result = conn.execute("SELECT public.ledger_settlement_sync_request('razorpay')").fetchone()[0]
    assert result["result"] == "requested" and len(result["request_ids"]) == 1
    with db() as conn:  # a pending request answers before any step-up is spent
        assert conn.execute("SELECT public.ledger_settlement_sync_request('razorpay')").fetchone()[0] == {
            "result": "already_requested"}
    assert _sync("razorpay", FakeProvider("razorpay")) == "succeeded"  # manual: due at once
    assert _rows("SELECT trigger, request_id IS NOT NULL FROM public.ledger_settlement_sync_runs "
                 "WHERE event = 'started' ORDER BY id DESC LIMIT 1") == [("manual", True)]
    with db() as conn:
        overview = conn.execute("SELECT o_provider, o_request_pending, o_last_outcome "
                                "FROM public.ledger_settlement_sync_overview()").fetchall()
    assert overview == [("razorpay", False, "succeeded"), ("stripe", False, None)]


def _watch() -> int:
    """One pass of the worker's own hourly watch, logged in as the worker process is: the API's role, the default of
    HYPERCHAT_DB_USER (app.worker opens its database with it; SR-A3-16). Returns the number of alerts it wrote."""
    alerts = "SELECT count(*) FROM public.system_alerts WHERE context->>'kind' = 'settlement_sync_stale'"
    before = _rows(alerts)[0][0]
    refused: list = []

    async def once():
        stop = asyncio.Event()

        @asynccontextmanager
        async def connect():
            try:
                async with _settle_factory(Settings.model_fields["db_user"].default)() as conn:
                    yield conn
            except psycopg.Error as exc:  # the watch only logs it, which is how the refusal stayed unseen
                refused.append(type(exc).__name__)
                raise
            finally:
                stop.set()
        await settlement_sync.stale_watch(connect, stop)
    asyncio.run(once())
    assert refused == []
    return _rows(alerts)[0][0] - before


def test_staleness_alerts_only_an_enabled_provider():
    _switch("stripe", False)  # 0131: off, so never stale, however long ago it last ran
    assert _watch() == 0  # just enabled
    assert _sync("razorpay", FakeProvider("razorpay")) == "succeeded"
    _age_runs(25)
    assert (_watch(), _watch()) == (1, 0)  # once a day
    assert _rows("SELECT message, context->>'provider' FROM public.system_alerts WHERE source = 'settlement_sync' "
                 "AND context->>'kind' = 'settlement_sync_stale'") == [("not_current", "razorpay")]


def test_hyperchat_settle_can_do_nothing_but_its_writers():
    with fixture_db() as conn:
        tables = conn.execute(
            "SELECT c.relname FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace "
            "AND c.relkind IN ('r','v','m','p','S') AND has_table_privilege('hyperchat_settle', c.oid, "
            "'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')").fetchall()
        functions = {r[0] for r in conn.execute(
            "SELECT p.oid::regprocedure::text FROM pg_proc p "
            "WHERE p.pronamespace = 'public'::regnamespace AND p.prorettype <> 'trigger'::regtype "
            "AND has_function_privilege('hyperchat_settle', p.oid, 'EXECUTE') "
            "AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid "
            "AND d.deptype = 'e')").fetchall()}
        member = conn.execute("SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid IN (m.member, m.roleid) "
                              "WHERE r.rolname = 'hyperchat_settle'").fetchone()[0]
    assert tables == [] and member == 0
    assert functions == SETTLE_FUNCTIONS
    with db(SETTLE) as conn:
        for sql in ("SELECT 1 FROM public.ledger_settlement_batches", "SELECT 1 FROM public.donations",
                    "SELECT 1 FROM public.ledger_entries", "SELECT 1 FROM public.system_alerts",
                    "INSERT INTO public.ledger_settlement_sync_runs (run_id, provider, event) "
                    "VALUES (gen_random_uuid(), 'stripe', 'failed')",
                    "SELECT public.ledger_settlement_sync_request('stripe')",
                    "SELECT public.ledger_settlement_import('stripe', 'x', repeat('a', 64), 1, 'abc', 'minor', '[]')",
                    "SELECT public.ledger_settlement_sync_alert('settlement_sync_failed', 'x', '{}')"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)


def test_apply_refuses_a_closed_or_unknown_run():
    assert _sync("razorpay", FakeProvider("razorpay")) == "succeeded"
    run = _rows("SELECT run_id FROM public.ledger_settlement_sync_runs LIMIT 1")[0][0]
    with db(SETTLE) as conn:
        for r in (run, "00000000-0000-0000-0000-000000000000"):
            assert conn.execute("SELECT public.ledger_settlement_sync_apply(%s, 'setl_TESTX', 'processed', NULL, 'INR', "
                                "0, %s)", (r, Jsonb([]))).fetchone()[0] == {"result": "bad_run"}


SYNC_EXECUTE = {  # function -> exactly the roles (PUBLIC included) that may EXECUTE it
    **{fn: {SETTLE} for fn in SETTLE_FUNCTIONS - {"ledger_settlement_sync_check_stale()"}},
    "ledger_settlement_sync_check_stale()": {SETTLE, "hyperchat_app"},  # 0131: the worker process logs in as the API role
    "ledger_settlement_sync_request(text)": {"hyperchat_app"},
    "ledger_settlement_sync_switch_set(text,boolean,text)": {"hyperchat_app"},  # 0131: the owner's switch
    "ledger_settlement_sync_overview()": {"hyperchat_app"},
    "ledger_settlement_discrepancies_list(text)": {"hyperchat_app"},
    "ledger_settlement_sync_alert(text,text,jsonb)": set(),  # owner-only
}


def test_0099s_functions_are_exactly_these_definers_with_the_standard_search_path_and_exact_execute():
    """The 0099 half of 0094's definer check (test_ledger_settlement_db excludes 0099's names): the exact function
    set, every one SECURITY DEFINER with search_path pg_catalog, pg_temp, and exactly the roles above may EXECUTE."""
    with fixture_db() as conn:
        rows = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT p.oid::regprocedure::text, p.prosecdef, p.proconfig FROM pg_catalog.pg_proc p "
            "WHERE p.pronamespace = 'public'::regnamespace "
            "AND p.proname ~ '^ledger_settlement_(sync_|discrepancies_list$)'")}
        assert set(rows) == set(SYNC_EXECUTE)
        assert all(definer and config == ["search_path=pg_catalog, pg_temp"] for definer, config in rows.values()), rows
        roles = [r[0] for r in conn.execute("SELECT rolname FROM pg_roles WHERE rolname LIKE 'hyperchat\\_%' "
                                            "AND rolname <> 'hyperchat_owner'")] + ["public"]
        for fn, allowed in SYNC_EXECUTE.items():
            executes = {r for r in roles if conn.execute(
                "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (r, f"public.{fn}")).fetchone()[0]}
            assert executes == allowed, (fn, executes)
