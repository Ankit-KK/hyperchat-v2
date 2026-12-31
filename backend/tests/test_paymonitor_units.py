"""SEC-06 units (no database, no network): RazorpayClient.captured_payments pages until a short page and fails closed
at its page cap; the monitor never runs with the API's database role, and fails closed (records the failure) on a
Razorpay error. The database side (alerts, the role, readiness) is tests/test_launch_hardening_0054_db.py."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from app import alert_delivery, paymonitor
from app.payments.accounts import PaymentAccounts
from app.payments.razorpay import RazorpayAccount, RazorpayClient, RazorpayError, ReadOnlyRazorpayClient

ACCOUNT = RazorpayAccount("primary", "rzp_test_U54", SecretStr("TEST-ONLY-secret"), None)


def item(n: int, status: str = "captured") -> dict:
    return {"id": f"pay_U54{n:06d}", "order_id": f"order_U54{n:06d}", "status": status, "amount": 100,
            "currency": "INR"}


def client(pages: list[list[dict]], kind=RazorpayClient):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        skip = int(request.url.params["skip"]) // int(request.url.params["count"])
        return httpx.Response(200, json={"items": pages[skip] if skip < len(pages) else []})
    return kind(transport=httpx.MockTransport(handler)), seen


def test_captured_payments_pages_until_a_short_page_and_keeps_only_captured():
    pages = [[item(i, "captured" if i % 2 else "failed") for i in range(p * 3, p * 3 + 3)] for p in range(2)]
    pages.append([item(99)])  # short page: the last
    c, seen = client(pages)
    got = asyncio.run(c.captured_payments(ACCOUNT, 1000, 2000, page_size=3))
    assert [p.id for p in got] == ["pay_U54000001", "pay_U54000003", "pay_U54000005", "pay_U54000099"]
    assert [(s["from"], s["to"], s["count"], s["skip"]) for s in seen] == [
        ("1000", "2000", "3", "0"), ("1000", "2000", "3", "3"), ("1000", "2000", "3", "6")]


def test_captured_payments_fails_closed_at_the_page_cap():
    c, seen = client([[item(i) for i in range(p * 2, p * 2 + 2)] for p in range(5)])
    with pytest.raises(RazorpayError, match="page_cap"):
        asyncio.run(c.captured_payments(ACCOUNT, 1, 2, page_size=2, max_pages=3))
    assert len(seen) == 3  # never a fourth request


def test_captured_payments_refuses_a_malformed_page():
    c = RazorpayClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"items": "x"})))
    with pytest.raises(RazorpayError, match="bad_response"):
        asyncio.run(c.captured_payments(ACCOUNT, 1, 2))


REFUND = {"id": "rfnd_U1", "payment_id": "pay_U1", "status": "processed", "amount": 100, "currency": "INR",
          "notes": {"email": "never kept"}}
DISPUTE = {"id": "disp_U1", "payment_id": "pay_U1", "status": "lost", "phase": "chargeback", "amount": 100,
           "currency": "INR"}


def answering(items):
    return ReadOnlyRazorpayClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"items": items})))


def test_reversals_page_keep_only_ids_and_state_and_fail_closed_at_the_page_cap():
    pages = [[REFUND | {"id": f"rfnd_U{p}{i}"} for i in range(2)] for p in range(2)] + [[REFUND | {"id": "rfnd_U00"}]]
    c, seen = client(pages, ReadOnlyRazorpayClient)
    got = asyncio.run(c.refunds(ACCOUNT, 1, 2, page_size=2))
    assert [g["provider_ref"] for g in got] == ["rfnd_U00", "rfnd_U01", "rfnd_U10", "rfnd_U11"]  # listed twice: once
    assert got[0] == {"kind": "refund", "provider_ref": "rfnd_U00", "payment_id": "pay_U1", "status": "processed",
                      "phase": None, "amount": 100, "currency": "INR"}
    assert seen == [{"from": "1", "to": "2", "count": "2", "skip": skip} for skip in ("0", "2", "4")]
    c, seen = client([[REFUND | {"id": f"rfnd_V{p}{i}"} for i in range(2)] for p in range(5)],
                     ReadOnlyRazorpayClient)
    with pytest.raises(RazorpayError, match="page_cap"):
        asyncio.run(c.refunds(ACCOUNT, 1, 2, page_size=2, max_pages=3))
    assert len(seen) == 3
    ((dispute),) = asyncio.run(answering([DISPUTE | {"status": "a_new_word"}]).disputes(ACCOUNT, 1, 2))
    assert (dispute["status"], dispute["phase"]) == ("a_new_word", "chargeback")  # kept: it becomes a finding


@pytest.mark.parametrize("kind, bad", [
    ("refunds", {"id": "disp_U1"}), ("refunds", {"payment_id": None}), ("refunds", {"amount": 1.5}),
    ("refunds", {"amount": -1}), ("refunds", {"currency": None}), ("refunds", {"status": None}),
    ("refunds", {"status": "Processed!"}), ("disputes", {"id": "rfnd_U1"}), ("disputes", {"phase": 7})])
def test_reversals_refuse_a_malformed_object(kind, bad):
    good = REFUND if kind == "refunds" else DISPUTE
    with pytest.raises(RazorpayError, match="bad_response"):
        c = answering([good | bad])
        asyncio.run((c.refunds if kind == "refunds" else c.disputes)(ACCOUNT, 1, 2))


@pytest.mark.parametrize("key, mode", [("rzp_live_U54", "test"), ("rzp_test_U54", "live"), ("rzp_other", None)])
def test_the_reconciler_lists_nothing_with_a_key_of_another_mode(key, mode):
    class Client:
        async def refunds(self, *a):
            raise AssertionError("asked with the wrong key")
    account = RazorpayAccount("primary", key, SecretStr("TEST-ONLY-secret"), None)
    monitor = paymonitor.Monitor(None, PaymentAccounts({"primary": account}), Client(), mode=mode)
    with pytest.raises(RazorpayError, match="key_mode"):
        asyncio.run(monitor._listed([account], {"refunds": 1}, 2))


class Cur:
    def __init__(self, log):
        self.log, self.last = log, None

    async def execute(self, sql, params=None):
        self.log.append((sql, params))
        self.last = sql

    async def fetchall(self):
        return []

    async def fetchone(self):
        return (None,)


def recording_factory(log):
    @asynccontextmanager
    async def connect():
        class Conn:
            def transaction(self):
                @asynccontextmanager
                async def t():
                    yield
                return t()

            def cursor(self):
                @asynccontextmanager
                async def c():
                    yield Cur(log)
                return c()
        yield Conn()
    return connect


class Failing:
    async def captured_payments(self, *a, **k):
        raise RazorpayError("network")

    async def refunds(self, *a, **k):
        raise RazorpayError("network")

    async def order_payments(self, *a, **k):
        raise AssertionError("never reached")


def test_a_razorpay_error_is_recorded_as_a_failed_run():
    log = []
    summary = asyncio.run(paymonitor.Monitor(recording_factory(log), PaymentAccounts({"primary": ACCOUNT}),
                                             Failing()).run_once())
    assert summary["error"] == "razorpay_network"
    ((sql, params),) = [x for x in log if "payment_monitor_heartbeat" in x[0]]
    assert params == (False, 0, 0, "razorpay_network")


@pytest.mark.parametrize("module", [paymonitor, alert_delivery])
def test_the_narrow_processes_refuse_the_api_role(module):
    settings = SimpleNamespace(db_user="hyperchat_app")
    assert asyncio.run(module.run(settings)) == 2


class ReversalFailing(Cur):
    async def execute(self, sql, params=None):
        if "payment_reversal_monitor(" in sql:
            raise RuntimeError("bug")
        await super().execute(sql, params)


def test_a_reversal_monitor_failure_is_its_own_run_never_a_failed_capture_run():
    """W4 B: checkout readiness reads only the capture monitor's run; a failed reversal monitor records its own."""
    log = []

    def factory():
        @asynccontextmanager
        async def connect():
            class Conn:
                def transaction(self):
                    @asynccontextmanager
                    async def t():
                        yield
                    return t()

                def cursor(self):
                    @asynccontextmanager
                    async def c():
                        yield ReversalFailing(log)
                    return c()
            yield Conn()
        return connect
    summary = asyncio.run(paymonitor.Monitor(factory(), PaymentAccounts({}), Failing()).run_once())
    assert summary["reversal_error"] == "reversal_monitor_error" and summary["error"] is None
    assert any("payment_reversal_monitor_failed" in sql for sql, _ in log)
    ((_, params),) = [x for x in log if "payment_monitor_heartbeat" in x[0]]
    assert params[0] is True and params[3] is None
