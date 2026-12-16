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
from app.payments.razorpay import RazorpayAccount, RazorpayClient, RazorpayError

ACCOUNT = RazorpayAccount("primary", "rzp_test_U54", SecretStr("TEST-ONLY-secret"), None)


def item(n: int, status: str = "captured") -> dict:
    return {"id": f"pay_U54{n:06d}", "order_id": f"order_U54{n:06d}", "status": status, "amount": 100,
            "currency": "INR"}


def client(pages: list[list[dict]]):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        skip = int(request.url.params["skip"]) // int(request.url.params["count"])
        return httpx.Response(200, json={"items": pages[skip] if skip < len(pages) else []})
    return RazorpayClient(transport=httpx.MockTransport(handler)), seen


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
