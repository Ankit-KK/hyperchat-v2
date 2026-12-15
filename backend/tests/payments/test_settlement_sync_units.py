"""A5 settlement sync (migration 0099) without a database or network: an API settlement and the file import of the same
settlement give identical lines (#345's own parser), a report the parser refuses becomes a refusal code, and the CLI
refuses to run (no network, no database) without its own role or a credential. The clients' own tests are in
test_settlement_sync_clients.py."""

import asyncio
from datetime import UTC, datetime

import httpx
import pytest

from app.ledger import settlement_sync, settlement_sync_clients as clients
from app.ledger.settlement_import import parse_stripe
from tests.payments.settlement_sync_fakes import FakeProvider, Sleeps, load

SINCE, UNTIL = datetime(2026, 11, 25, tzinfo=UTC), datetime(2026, 12, 3, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _small_pages(monkeypatch):
    monkeypatch.setattr(clients, "STRIPE_PAGE", 2)


def _stripe(fake: FakeProvider) -> list:
    async def run():
        client = clients.StripeSettlementClient("rk_test_TESTONLY", transport=fake.transport, sleep=Sleeps())
        return [s async for s in client.settlements(SINCE, UNTIL)]
    return asyncio.run(run())


class _Recorder(settlement_sync.SettlementSync):
    def __init__(self) -> None:
        super().__init__(lambda: None)
        self.calls: list[tuple] = []

    async def _call(self, sql: str, args: tuple) -> dict:
        self.calls.append((sql.split("(")[0].split(".")[-1], args))
        return {"result": "applied"}


def test_an_api_batch_and_a_file_batch_of_the_same_payout_give_identical_lines():
    """The register's acceptance criterion: the Stripe itemised report (major units, as downloaded) of po_TEST000000001
    and its API read produce the same rows."""
    report = ("automatic_payout_id,balance_transaction_id,reporting_category,currency,gross,fee,net,payment_intent_id,"
              "created,available_on\n"
              "po_TEST000000001,txn_TESTCH0000001,charge,usd,50.00,1.75,48.25,pi_TESTINTENT0001,1796083200,1796169600\n"
              "po_TEST000000001,txn_TESTRE0000001,refund,usd,-20.00,0.00,-20.00,pi_TESTINTENT0000,1796086800,1796169600\n"
              "po_TEST000000001,txn_TESTFE0000001,fee,usd,-1.50,0.00,-1.50,,1796090400,1796169600\n"
              "po_TEST000000001,txn_TESTAD0000001,other_adjustment,usd,-0.50,0.00,-0.50,,1796094000,1796169600\n")
    file_rows = parse_stripe(report.encode(), "major").rows
    first = _stripe(FakeProvider("stripe"))[0]
    sync = _Recorder()
    assert asyncio.run(sync._apply("run-1", first)) == "applied"
    (name, args), = sync.calls
    assert name == "ledger_settlement_sync_apply" and args[-1].obj == file_rows
    assert [(r["kind"], r["net_minor"]) for r in file_rows] == [("payment", 4825), ("refund", -2000), ("fee", -150),
                                                               ("adjustment", -50)]


def test_a_report_the_parser_refuses_is_reported_as_a_refusal_code():
    fake = FakeProvider("stripe")
    fake.data["balance_transactions:po_TEST000000001"][0]["data"][0]["reporting_category"] = "mystery_category"
    sync = _Recorder()
    asyncio.run(sync._apply("run-1", _stripe(fake)[0]))
    (name, args), = sync.calls
    assert name == "ledger_settlement_sync_report" and args[0] == "run-1" and args[1] == "po_TEST000000001"
    assert args[2] == "unknown_type" and "mystery" not in repr(args)


def test_recorded_stripe_dispute_transactions_become_dispute_lines():
    """Real (test-mode) balance transactions: a dispute is a positive fee on a negative amount, its reversal has no fee,
    and both name their payment through the expanded dispute."""
    settlement, = _stripe(FakeProvider("stripe", load("stripe_recorded")))
    rows = parse_stripe(settlement.report, "minor").rows
    assert [(r["kind"], r["gross_minor"], r["fee_minor"], r["net_minor"], r["currency"]) for r in rows] == [
        ("dispute", -481, 1500, -1981, "USD"), ("dispute", 481, 0, 481, "USD")]
    assert [r["provider_payment_id"] for r in rows] == ["pi_W3x04aa9242b273", "pi_W3x2f4f24cfde45"]
    assert sum(r["net_minor"] for r in rows) == settlement.reported_net_minor == -1500


@pytest.mark.parametrize(("rate", "stored"), [(0.000061, "0.000061"), (1.234, "1.234"), (83.5, "83.5")])
def test_a_stripe_exchange_rate_is_never_written_in_scientific_notation(rate, stored):
    fake = FakeProvider("stripe")
    fake.data["balance_transactions:po_TEST000000002"][0]["data"][0]["exchange_rate"] = rate
    rows = parse_stripe(_stripe(fake)[1].report, "minor").rows
    assert [r["exchange_rate"] for r in rows] == [stored]


def test_a_failed_refunds_returned_money_refuses_the_payout_and_is_reported():
    """No kind can hold it yet (a refund line must be negative): the payout is refused whole, never guessed."""
    fake = FakeProvider("stripe")
    txn = fake.data["balance_transactions:po_TEST000000001"][0]["data"][1]
    txn |= {"amount": 2000, "net": 2000, "type": "refund_failure", "reporting_category": "refund_failure"}
    sync = _Recorder()
    asyncio.run(sync._apply("run-1", _stripe(fake)[0]))
    assert sync.calls == [("ledger_settlement_sync_report", ("run-1", "po_TEST000000001", "unknown_type"))]


class _Settings:
    db_user = "hyperchat_settle"
    settlement_sync_razorpay_key_id = settlement_sync_razorpay_key_secret = settlement_sync_stripe_key = None
    settlement_sync_interval_hours, settlement_sync_lookback_days = 6, 7


def test_with_no_credential_the_sync_refuses_and_contacts_nobody(monkeypatch, capsys):
    def no_network(*a, **kw):
        raise AssertionError("a network client was built")
    monkeypatch.setattr(httpx, "AsyncClient", no_network)
    called = []

    def factory():
        called.append(1)
        raise AssertionError("the database was contacted")
    assert asyncio.run(settlement_sync.run_cli(_Settings(), factory)) == 2
    assert called == [] and "no settlement sync credential" in capsys.readouterr().err


def test_the_sync_refuses_any_role_but_its_own(capsys):
    settings = _Settings()
    settings.db_user = "hyperchat_app"
    assert asyncio.run(settlement_sync.run_cli(settings, lambda: None)) == 2
    assert "hyperchat_settle" in capsys.readouterr().err
