"""Test 41, the API side (no database): checkout opens an order only while the launch gate says ready; without a gate
(every environment but production, app.main) checkout is unchanged. The gate's own fail-closed rules and the SQL
readiness are tests/test_launch_hardening_0054_db.py."""

import pytest

from tests.payments.test_payments_api import checkout, client, world  # noqa: F401 - P4's checkout harness


def gate(answer):
    calls = []

    async def ready():
        calls.append(1)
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
    assert 'launch_gate=(lambda: checkout_readiness(app.state.db.connection))' in src
    assert 'if settings.app_env == "production" else None' in src
