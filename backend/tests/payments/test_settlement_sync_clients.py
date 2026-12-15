"""A5 settlement sync, the read-only clients, without a database or network: the synthetic fake providers (multi-page,
refunds, fees, adjustments, non-INR currencies, a mismatch), backoff, the GET-only path allowlist, the report columns
(no donor field), and the credential settings (default unset, unset means no client and no network call)."""

import asyncio
import csv
import inspect
import io
from datetime import UTC, datetime

import httpx
import pytest

from app.ledger import settlement_sync_clients as clients
from tests.payments.settlement_sync_fakes import FakeProvider, Sleeps

SINCE, UNTIL = datetime(2026, 11, 25, tzinfo=UTC), datetime(2026, 12, 3, tzinfo=UTC)
DONOR_TEXT = ("must never be copied", "must-never-be-copied")


@pytest.fixture(autouse=True)
def _small_pages(monkeypatch):
    monkeypatch.setattr(clients, "RAZORPAY_PAGE", 2)
    monkeypatch.setattr(clients, "RAZORPAY_RECON_PAGE", 2)
    monkeypatch.setattr(clients, "STRIPE_PAGE", 2)


def _client(provider: str, fake: FakeProvider, sleeps: Sleeps | None = None):
    kw = {"transport": fake.transport, "sleep": sleeps or Sleeps()}
    if provider == "razorpay":
        return clients.RazorpaySettlementClient("rzp_test_TESTONLY", "TEST-ONLY-secret", **kw)
    return clients.StripeSettlementClient("rk_test_TESTONLY", **kw)


async def _collect(client) -> list:
    return [s async for s in client.settlements(SINCE, UNTIL)]


def _all(provider: str, fake: FakeProvider, sleeps: Sleeps | None = None) -> list:
    return asyncio.run(_collect(_client(provider, fake, sleeps)))


def _report(s) -> list[dict]:
    return list(csv.DictReader(io.StringIO(s.report.decode())))


def test_razorpay_reads_every_page_and_reports_each_settlement():
    fake = FakeProvider("razorpay")
    out = _all("razorpay", fake)
    assert [s.ref for s in out] == ["setl_TEST0000000001", "setl_TEST0000000002", "setl_TEST0000000003"]
    first = out[0]
    assert (first.status, first.utr, first.currency, first.reported_net_minor, first.refusal) == (
        "processed", "TESTUTR000000001", "INR", 77140, None)
    rows = _report(first)
    assert [(r["entity_id"], r["type"], r["credit"], r["debit"], r["fee"], r["tax"]) for r in rows] == [
        ("pay_TESTPAY0000001", "payment", "97640", "0", "2000", "360"),
        ("rfnd_TESTRFD000001", "refund", "0", "20000", "0", "0"),
        ("adj_TESTADJ000001", "adjustment", "0", "500", "0", "0")]
    assert rows[1]["payment_id"] == "pay_TESTPAY0000000"  # the refund names its payment
    assert all(r["settlement_id"] == s.ref for s in out for r in _report(s))  # a day's other settlements filtered out
    net = sum(int(r["credit"]) - int(r["debit"]) for r in _report(out[2]))
    assert net == 29292 != out[2].reported_net_minor  # the fixture's mismatch reaches the matcher unchanged
    paths = [(m, p, q.get("skip")) for m, p, q in fake.requests]
    assert paths == [("GET", "/v1/settlements", "0"), ("GET", "/v1/settlements", "2"),
                     ("GET", "/v1/settlements/recon/combined", "0"), ("GET", "/v1/settlements/recon/combined", "2"),
                     ("GET", "/v1/settlements/recon/combined", "4")]  # one recon read for the day, three pages


def test_stripe_reads_every_page_and_leaves_the_payouts_own_transaction_out():
    fake = FakeProvider("stripe")
    out = _all("stripe", fake)
    assert [(s.ref, s.currency, s.status, s.reported_net_minor) for s in out] == [
        ("po_TEST000000001", "USD", "paid", 2625), ("po_TEST000000002", "EUR", "in_transit", 2883)]
    rows = _report(out[0])
    assert [(r["balance_transaction_id"], r["reporting_category"], r["payment_intent_id"], r["gross"], r["fee"],
             r["net"], r["currency"]) for r in rows] == [
        ("txn_TESTCH0000001", "charge", "pi_TESTINTENT0001", "5000", "175", "4825", "USD"),
        ("txn_TESTRE0000001", "refund", "pi_TESTINTENT0000", "-2000", "0", "-2000", "USD"),
        ("txn_TESTFE0000001", "fee", "", "-150", "0", "-150", "USD"),
        ("txn_TESTAD0000001", "other_adjustment", "", "-50", "0", "-50", "USD")]
    assert sum(int(r["net"]) for r in rows) == out[0].reported_net_minor
    assert all(r["automatic_payout_id"] == "po_TEST000000001" for r in rows)
    afters = [q.get("starting_after") for _, p, q in fake.requests]
    assert afters == [None, "po_TEST000000001", None, "txn_TESTRE0000001", None]
    assert all(q.get("expand[]") == "data.source" for _, p, q in fake.requests if p == "/v1/balance_transactions")


def test_only_the_whitelisted_columns_are_written_and_no_donor_field_is_copied():
    for provider, columns in (("razorpay", clients.RAZORPAY_COLUMNS), ("stripe", clients.STRIPE_COLUMNS)):
        for s in _all(provider, FakeProvider(provider)):
            assert not any(t in s.report.decode() for t in DONOR_TEXT)
            assert tuple(csv.reader(io.StringIO(s.report.decode())).__next__()) == columns


def test_429_and_5xx_are_retried_with_backoff_and_retry_after_wins():
    sleeps = Sleeps()
    out = _all("razorpay", FakeProvider("razorpay", fail={"settlements": [429, 503]}), sleeps)
    assert len(out) == 3
    assert len(sleeps.calls) == 2 and sleeps.calls[0] >= 2.0  # Retry-After: 2
    assert all(0 < s <= clients.BACKOFF.cap_seconds for s in sleeps.calls)


def test_retries_are_bounded_and_other_4xx_are_never_retried():
    sleeps = Sleeps()
    with pytest.raises(clients.SyncError) as e:
        _all("stripe", FakeProvider("stripe", fail={"payouts": [500] * clients.MAX_TRIES}), sleeps)
    assert e.value.reason == "unavailable" and len(sleeps.calls) == clients.MAX_TRIES - 1
    for status, reason in ((400, "rejected"), (404, "rejected"), (401, "auth"), (403, "auth")):
        sleeps, fake = Sleeps(), FakeProvider("stripe", fail={"payouts": [status]})
        with pytest.raises(clients.SyncError) as e:
            _all("stripe", fake, sleeps)
        assert e.value.reason == reason and sleeps.calls == [] and len(fake.requests) == 1


def test_a_failure_mid_window_leaves_the_earlier_settlements_delivered():
    """Resume after a partial failure: settlements stream one at a time, so po_TEST000000001 is delivered before the
    reads of po_TEST000000002 fail; the persistence step applies it and the next pass re-reads the rest."""
    fake = FakeProvider("stripe", fail={"balance_transactions:po_TEST000000002": [503] * clients.MAX_TRIES})
    got = []

    async def run():
        async for s in _client("stripe", fake).settlements(SINCE, UNTIL):
            got.append(s.ref)
    with pytest.raises(clients.SyncError) as e:
        asyncio.run(run())
    assert e.value.reason == "unavailable" and got == ["po_TEST000000001"]


def test_a_path_outside_the_allowlist_is_never_requested():
    for provider, path in (("razorpay", "/v1/payments/pay_TEST1/refund"), ("razorpay", "/v1/settlements/ondemand"),
                           ("stripe", "/v1/refunds"), ("stripe", "/v1/payouts/po_TEST1/cancel"),
                           ("stripe", "/v1/transfers")):
        fake = FakeProvider(provider)
        with pytest.raises(clients.SyncError) as e:
            asyncio.run(_client(provider, fake)._get(path, {}))
        assert e.value.reason == "path_not_allowed" and fake.requests == []


def test_the_page_cap_stops_a_runaway_listing(monkeypatch):
    monkeypatch.setattr(clients, "MAX_PAGES", 2)
    with pytest.raises(clients.SyncError) as e:
        _all("razorpay", FakeProvider("razorpay"))
    assert e.value.reason == "page_cap"


def test_the_clients_have_one_request_call_and_it_is_a_get():
    """Static proof that no write-capable call exists: exactly one HTTP call in the module, `request("GET", ...)`,
    and every allowlisted path is a read endpoint."""
    source = inspect.getsource(clients)
    assert source.count(".request(") == 1 and 'client.request("GET", path' in source
    for verb in (".post(", ".put(", ".patch(", ".delete(", ".send(", ".stream(", '"POST"', '"PUT"', '"DELETE"'):
        assert verb not in source
    assert clients.RazorpaySettlementClient.PATHS == {"/v1/settlements", "/v1/settlements/recon/combined"}
    assert clients.StripeSettlementClient.PATHS == {"/v1/payouts", "/v1/balance_transactions"}


def test_a_full_fake_sync_sends_only_gets_to_allowlisted_paths():
    for provider in ("razorpay", "stripe"):
        fake = FakeProvider(provider)
        client = _client(provider, fake)
        _ = asyncio.run(_collect(client))
        assert fake.requests and all(m == "GET" and p in client.PATHS for m, p, _ in fake.requests)


def test_a_payout_that_is_not_automatic_is_refused_not_guessed():
    fake = FakeProvider("stripe")
    fake.data["payouts"][0]["data"][0]["automatic"] = False
    out = _all("stripe", fake)
    assert (out[0].report, out[0].refusal) == (None, "payout_not_automatic")
    assert not any(q.get("payout") == "po_TEST000000001" for _, _, q in fake.requests)


def test_a_failed_payout_leaves_out_both_of_its_own_transactions():
    fake = FakeProvider("stripe")
    payout, txns = fake.data["payouts"][1]["data"][0], fake.data["balance_transactions:po_TEST000000002"][0]["data"]
    payout["status"], payout["failure_balance_transaction"] = "failed", "txn_TESTPOFAIL002"
    txns.append(txns[1] | {"id": "txn_TESTPOFAIL002", "amount": 2883, "net": 2883, "type": "payout_failure",
                           "reporting_category": "payout_reversal"})
    failed = _all("stripe", fake)[1]
    assert failed.status == "failed"
    assert [r["balance_transaction_id"] for r in _report(failed)] == ["txn_TESTCH0000002"]
    assert sum(int(r["net"]) for r in _report(failed)) == failed.reported_net_minor  # no false total_mismatch


def test_a_line_without_an_id_reaches_the_parser_and_is_never_dropped():
    fake = FakeProvider("stripe")
    del fake.data["payouts"][1]["data"][0]["balance_transaction"]
    del fake.data["balance_transactions:po_TEST000000002"][0]["data"][0]["id"]
    assert "" in [r["balance_transaction_id"] for r in _report(_all("stripe", fake)[1])]


def test_the_clients_never_show_a_credential():
    for client in (_client("razorpay", FakeProvider("razorpay")), _client("stripe", FakeProvider("stripe"))):
        assert "TEST" not in repr(client) and "<redacted>" in repr(client)


def test_settings_default_unset_mean_no_client_and_no_network_call(monkeypatch):
    from app.core.config import Settings

    def no_network(*a, **kw):
        raise AssertionError("a network client was built")
    monkeypatch.setattr(httpx, "AsyncClient", no_network)
    s = Settings(_env_file=None)
    assert s.settlement_sync_stripe_key is None and s.settlement_sync_razorpay_key_id is None
    assert s.settlement_sync_razorpay_key_secret is None
    assert (s.settlement_sync_interval_hours, s.settlement_sync_lookback_days) == (6, 7)
    assert clients.configured_clients(s) == {}
    only_id = Settings(_env_file=None, settlement_sync_razorpay_key_id="rzp_test_TESTONLY")
    assert clients.configured_clients(only_id) == {}  # an id without its secret is not a credential
    both = Settings(_env_file=None, settlement_sync_razorpay_key_id="rzp_test_TESTONLY",
                    settlement_sync_razorpay_key_secret="TEST-ONLY", settlement_sync_stripe_key="rk_test_TESTONLY")
    assert set(clients.configured_clients(both)) == {"razorpay", "stripe"}  # built, not yet called


def test_settings_refuse_a_write_capable_or_wrong_mode_key():
    from pydantic import ValidationError

    from app.core.config import Settings
    for kw in ({"settlement_sync_stripe_key": "sk_test_TESTONLY"},  # a secret key can write: refused
               {"settlement_sync_stripe_key": "rk_live_TESTONLY"},
               {"settlement_sync_razorpay_key_id": "rzp_live_TESTONLY"},
               {"settlement_sync_interval_hours": 0}):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **kw)


# ── the Razorpay recon day: UTC or IST, whichever Razorpay uses ──────────────────────────────────────────────────
MIDNIGHT_REF = "setl_TESTMIDNIGHT1"
LATE = 1796254200  # 2026-12-02 23:30 UTC = 2026-12-03 05:00 IST


def _midnight(days: dict) -> dict:
    line = {"entity_id": "pay_TESTMIDNIGHT1", "type": "payment", "debit": 0, "credit": 9764, "amount": 10000,
            "currency": "INR", "fee": 200, "tax": 36, "settlement_id": MIDNIGHT_REF, "settled_at": LATE}
    data = {"settlements": [{"entity": "collection", "count": 1, "items": [
        {"id": MIDNIGHT_REF, "entity": "settlement", "amount": 9764, "status": "processed", "utr": "TESTUTRMIDNIGHT",
         "created_at": LATE}]}]}
    for day in days:
        data[f"recon:{day}"] = [{"entity": "collection", "count": 1, "items": [dict(line)]}]
    return data


def test_the_recon_days_cover_utc_and_ist_and_the_neighbour_near_ist_midnight():
    from datetime import date
    at = lambda h, m: datetime(2026, 12, 2, h, m, tzinfo=UTC)  # noqa: E731
    d2, d3 = date(2026, 12, 2), date(2026, 12, 3)
    assert clients.recon_days(at(23, 30)) == [d2, d3]  # 05:00 IST on the 3rd
    assert clients.recon_days(at(5, 30)) == [d2]  # 11:00 IST: both zones agree, far from midnight
    assert clients.recon_days(at(18, 0)) == [d2, d3]  # 23:30 IST: the next IST day too
    assert clients.recon_days(at(18, 40)) == [d2, d3]  # 00:10 IST on the 3rd
    assert clients.recon_days(at(0, 10)) == [d2]  # 05:40 IST


@pytest.mark.parametrize("listed_under", [("2026-12-03",), ("2026-12-02",), ("2026-12-02", "2026-12-03")],
                         ids=["IST day", "UTC day", "both days"])
def test_a_settlement_created_near_midnight_finds_its_lines_once_whichever_day_lists_them(listed_under):
    fake = FakeProvider("razorpay", data=_midnight(listed_under))
    (s,) = _all("razorpay", fake)
    assert (s.ref, s.refusal) == (MIDNIGHT_REF, None)
    assert [r["entity_id"] for r in _report(s)] == ["pay_TESTMIDNIGHT1"]  # found, and never doubled
    days = [(q["year"], q["month"], q["day"]) for _, p, q in fake.requests if p == "/v1/settlements/recon/combined"]
    assert days == [("2026", "12", "02"), ("2026", "12", "03")]  # each candidate day read once
