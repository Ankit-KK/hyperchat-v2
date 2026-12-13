"""L-C (migration 0092) on the checkout API, without a database (P4's checkout harness, a fake repository): the
confirmation is refused before any provider order unless it names the current version and hash, it is required only
while the operator switch is on, and it reaches the intent insert. The database rule itself: tests/legal/
test_viewer_terms_db.py."""

import pytest

from tests.payments.test_payments_api import checkout, client, world  # noqa: F401 - P4's checkout harness

V, H = "2026-10-24", "c" * 64


def orders(world):  # noqa: F811
    return [c for c in world.razorpay.calls if c[0] != "probe"]


def test_switch_off_without_a_confirmation_is_checkout_as_before(client, world):  # noqa: F811
    r = checkout(client)
    assert r.status_code == 201, r.text
    assert world.repo.donations[0]["routing"]["viewer_terms"] is None


def test_switch_on_refuses_a_checkout_without_the_confirmation_before_any_order(client, world):  # noqa: F811
    world.repo.viewer = {"required": True, "viewer_version": V, "viewer_sha256": H}
    r = checkout(client)
    assert (r.status_code, r.json()["code"]) == (409, "viewer_terms_required")
    assert orders(world) == [] and world.repo.donations == []
    r = checkout(client, viewer_terms={"version": V, "sha256": H})
    assert r.status_code == 201, r.text
    confirmed = world.repo.donations[0]["routing"]["viewer_terms"]
    assert (confirmed.version, confirmed.sha256) == (V, H)


@pytest.mark.parametrize("required", [True, False])
@pytest.mark.parametrize("sent", [{"version": "2025-01-01", "sha256": "c" * 64}, {"version": V, "sha256": "d" * 64}])
def test_another_version_or_hash_is_refused_switch_on_or_off(client, world, required, sent):  # noqa: F811
    world.repo.viewer = {"required": required, "viewer_version": V, "viewer_sha256": H}
    r = checkout(client, viewer_terms=sent)
    assert (r.status_code, r.json()["code"]) == (409, "viewer_terms_version_mismatch")
    assert orders(world) == [] and world.repo.donations == []


def test_a_confirmation_with_nothing_published_is_refused(client, world):  # noqa: F811
    r = checkout(client, viewer_terms={"version": V, "sha256": H})
    assert (r.status_code, r.json()["code"]) == (409, "viewer_terms_version_mismatch")


@pytest.mark.parametrize("sent", [{"version": V}, {"version": V, "sha256": "C" * 64}, {"version": "", "sha256": H},
                                  {"version": V, "sha256": H, "accepted_at": "2026-01-01"}, "yes", True])
def test_the_confirmation_shape_is_strict(client, world, sent):  # noqa: F811
    assert checkout(client, viewer_terms=sent).status_code == 422
    assert world.repo.donations == []


# ── the production launch gate (app.launch_gate.launch_readiness) ────────────────────────────────────────────

@pytest.mark.parametrize(("terms", "want"), [
    ({"required": True, "viewer_version": V}, (True, [])),
    ({"required": False, "viewer_version": V}, (False, ["viewer_terms_not_required"])),
    ({"required": False, "viewer_version": None}, (False, ["viewer_terms_not_published", "viewer_terms_not_required"])),
    (RuntimeError("down"), (False, ["viewer_terms_unavailable"])),
])
def test_production_checkout_also_needs_the_switch_on_and_a_version_in_effect(monkeypatch, terms, want):
    import asyncio

    from app import launch_gate

    async def ready(factory, gateway="razorpay"):
        return True, []

    async def current(factory):
        if isinstance(terms, Exception):
            raise terms
        return terms
    monkeypatch.setattr(launch_gate, "checkout_readiness", ready)
    monkeypatch.setattr(launch_gate.viewer, "current", current)
    assert asyncio.run(launch_gate.launch_readiness(None)) == want


def test_the_0054_problems_are_kept(monkeypatch):
    import asyncio

    from app import launch_gate

    async def not_ready(factory, gateway="razorpay"):
        return False, ["monitor_stale"]

    async def current(factory):
        return {"required": True, "viewer_version": V}
    monkeypatch.setattr(launch_gate, "checkout_readiness", not_ready)
    monkeypatch.setattr(launch_gate.viewer, "current", current)
    assert asyncio.run(launch_gate.launch_readiness(None)) == (False, ["monitor_stale"])
