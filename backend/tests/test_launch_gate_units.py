"""Test 41, the API side (no database): checkout opens an order only while the launch gate says ready; without a gate
(every environment but production, app.main) checkout is unchanged. The gate's own fail-closed rules and the SQL
readiness are tests/test_launch_hardening_0054_db.py."""

import pytest

from tests.payments.test_payments_api import checkout, client, world  # noqa: F401 - P4's checkout harness


def gate(answer):
    calls = []

    async def ready(gateway="razorpay"):
        calls.append(1 if gateway == "razorpay" else gateway)  # W8: the gateway is passed (Razorpay: 1, as before)
        return answer
    ready.calls = calls
    return ready


@pytest.mark.parametrize("answer", [(False, ["readiness_unavailable"]), (False, ["monitor_stale"]),
                                    (False, ["write:hyperchat_app:public.jobs"])])
def test_a_production_checkout_is_refused_while_not_ready(client, world, answer):  # noqa: F811
    client.app.state.payments.launch_gate = g = gate(answer)
    r = checkout(client)
    assert (r.status_code, r.json()) == (503, {"error": "Payments for this creator are on hold"})
    assert g.calls == [1] and [c for c in world.razorpay.calls if c[0] != "probe"] == []  # no order
    assert world.repo.donations == []


def test_a_ready_gate_and_no_gate_leave_checkout_as_it_was(client, world):  # noqa: F811
    client.app.state.payments.launch_gate = g = gate((True, []))
    assert checkout(client).status_code == 201 and g.calls == [1]
    client.app.state.payments.launch_gate = None
    assert checkout(client).status_code == 201 and len(world.repo.donations) == 2


def test_main_wires_the_gate_in_production_only():
    import inspect

    import app.main
    src = inspect.getsource(app.main)
    assert ('launch_gate=(lambda gateway="razorpay": launch_readiness(app.state.db.connection, gateway))'
            in src)
    assert 'if settings.app_env == "production" else None' in src



def test_w8_readiness_is_read_per_gateway_and_stripe_fails_closed_without_its_entry():
    import asyncio
    from contextlib import asynccontextmanager

    from app.launch_gate import checkout_readiness

    def factory(answer):
        @asynccontextmanager
        async def conn():
            class Cur:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *exc):
                    return False

                async def execute(self, sql):
                    return None

                async def fetchone(self):
                    return (answer,)

            class Conn:
                def cursor(self):
                    return Cur()
            yield Conn()
        return conn
    both = {"ready": True, "problems": [], "providers": {
        "razorpay": {"ready": True, "problems": []},
        "stripe": {"ready": False, "problems": ["stripe_monitor_missing"]}}}
    assert asyncio.run(checkout_readiness(factory(both))) == (True, [])  # top-level ready, exactly as before
    assert asyncio.run(checkout_readiness(factory(both), "stripe")) == (False, ["stripe_monitor_missing"])
    old = {"ready": True, "problems": []}  # 0054's answer (0088 not applied): never ready for Stripe
    assert asyncio.run(checkout_readiness(factory(old), "stripe")) == (False, ["readiness_malformed"])


@pytest.mark.parametrize("gateway", ["razorpay", "stripe"])
def test_launch_readiness_forwards_the_gateway(monkeypatch, gateway):
    import asyncio

    import app.launch_gate as gate

    seen = []

    async def checkout(connection_factory, gateway="razorpay"):
        seen.append(gateway)
        return True, []

    async def current(connection_factory):
        return {"viewer_version": "2026-10-24", "required": True}

    monkeypatch.setattr(gate, "checkout_readiness", checkout)
    monkeypatch.setattr(gate.viewer, "current", current)
    assert asyncio.run(gate.launch_readiness(None, gateway)) == (True, [])
    assert seen == [gateway]
