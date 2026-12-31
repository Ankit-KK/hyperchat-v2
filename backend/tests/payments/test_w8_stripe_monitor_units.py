"""W8 (migration 0088) without a database: the read-only key rule, the paginated listing and its page cap, and the
reconciler items."""

import asyncio
import json

import httpx
import pytest

from app import paymonitor
from app.core.config import get_settings
from app.payments import recover
from app.payments.stripe import StripeClient, StripeError, restricted_key
from app.payments.stripe_monitor import reconciler_items

LIVE, TEST = "rk_live_" + "a" * 20, "rk_test_" + "a" * 20


def _settings(env: str):
    return get_settings().model_copy(update={"db_user": "hyperchat_paymonitor", "app_env": env})


def test_s08_4_a_full_secret_key_is_refused_for_the_monitor_and_recovery(monkeypatch, capsys):
    assert restricted_key("sk_test_" + "a" * 20, "test") is None and restricted_key(LIVE, "live") == LIVE
    assert asyncio.run(paymonitor.run_stripe(_settings("development"), key="sk_test_" + "a" * 20)) == 2
    assert "rk_" in capsys.readouterr().err


@pytest.mark.parametrize("env,key", [("production", TEST), ("development", LIVE)])
def test_a_key_of_the_wrong_mode_is_refused_before_any_request_for_the_monitor_and_recovery(env, key, tmp_path,
                                                                                           capsys):
    """A test key in production would list an empty account and open the gate; a live key never leaves it."""
    assert restricted_key(key, "live" if env == "production" else "test") is None
    assert asyncio.run(paymonitor.run_stripe(_settings(env), key=key)) == 2  # no client, no connection was made
    assert ("live" if env == "production" else "test") + "-mode rk_" in capsys.readouterr().err
    key_file = tmp_path / "k"
    key_file.write_text(key, encoding="utf-8")
    args = type("A", (), {"reason": "a reason of enough length", "operator": "op", "order": "order_x",
                          "key_file": str(key_file)})()
    said = []

    def connect(_role):
        raise AssertionError("no database connection before the key is accepted")
    assert asyncio.run(recover.run_stripe(_settings(env), args, connect=connect, out=said.append)) == 2
    assert json.loads(said[0])["reason"] == "readonly_key_required"


def _client(pages: list[dict]) -> tuple[StripeClient, list]:
    seen = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json=pages[len(seen) - 1])
    return StripeClient("rk_test_" + "a" * 20, transport=httpx.MockTransport(answer)), seen


def test_list_created_follows_every_page_with_the_created_bounds():
    client, seen = _client([{"object": "list", "has_more": True, "data": [{"id": "re_A"}]},
                            {"object": "list", "has_more": False, "data": [{"id": "re_B"}]}])
    out = asyncio.run(client.list_created("refunds", 100, 200))
    assert [o["id"] for o in out] == ["re_A", "re_B"]
    assert seen == [{"created[gte]": "100", "created[lte]": "200", "limit": "100"},
                    {"created[gte]": "100", "created[lte]": "200", "limit": "100", "starting_after": "re_A"}]


def test_a_listing_past_the_page_cap_or_without_the_list_shape_is_incomplete_never_covered():
    client, _ = _client([{"object": "list", "has_more": True, "data": [{"id": f"re_{i}"}]} for i in range(3)])
    with pytest.raises(StripeError) as exc:
        asyncio.run(client.list_created("refunds", 1, 2, max_pages=2))
    assert exc.value.reason == "incomplete"
    client, _ = _client([{"object": "refund", "data": []}])
    with pytest.raises(StripeError):
        asyncio.run(client.list_created("refunds", 1, 2))


def test_reconciler_items_keep_ids_amounts_and_currency_and_refuse_a_malformed_object():
    items, skipped = reconciler_items(
        [{"id": "re_A", "payment_intent": "pi_A", "status": "succeeded", "amount": 500, "currency": "usd"},
         {"id": "re_B", "payment_intent": None, "status": "succeeded", "amount": 1, "currency": "usd"}],
        [{"id": "du_A", "payment_intent": {"id": "pi_B"}, "status": "lost", "amount": 7, "currency": "eur"}])
    assert skipped == 1 and json.loads(json.dumps(items)) == [
        {"kind": "refund", "provider_ref": "re_A", "payment_id": "pi_A", "status": "succeeded", "amount": 500,
         "currency": "usd"},
        {"kind": "dispute", "provider_ref": "du_A", "payment_id": "pi_B", "status": "lost", "amount": 7,
         "currency": "eur", "deducted": None}]  # Q92-G5: what the dispute took; None when Stripe does not say
    for bad in ({"id": "re_A", "payment_intent": "pi_A", "status": "succeeded", "amount": 1.5, "currency": "usd"},
                {"id": "du_A", "payment_intent": "pi_A", "status": "lost", "amount": 1, "currency": "usd"}):
        with pytest.raises(StripeError):
            reconciler_items([bad], [])


def test_reconciler_items_carry_the_keys_mode_and_refuse_an_object_of_the_other_mode():
    refund = {"id": "re_A", "payment_intent": "pi_A", "status": "succeeded", "amount": 500, "currency": "usd"}
    for said in ({}, {"livemode": False}):
        ((item,), _) = reconciler_items([refund | said], [], "test")
        assert item["mode"] == "test"
    with pytest.raises(StripeError):
        reconciler_items([refund | {"livemode": True}], [], "test")
    with pytest.raises(StripeError):
        reconciler_items([refund | {"livemode": False}], [], "live")
