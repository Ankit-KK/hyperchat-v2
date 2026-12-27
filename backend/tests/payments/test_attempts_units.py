"""W1 / migration 0076 units: the settings it adds (OD-F1, OD-G1, OD-S2, OD-S01-3), the Stripe reads and the expiry the
attempt flow uses (httpx MockTransport: no real Stripe call) and the attempt helpers. The flow itself, against the
database, is test_attempts_db."""

import asyncio
import hashlib
import hmac
from decimal import Decimal

import httpx
import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.payments import attempts, stripe
from tests.payments.test_stripe_units import LABEL, key

SID = "cs_test_" + "a1" * 10
PI = "pi_" + "TEST" + "b2" * 8


# ── settings ────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_stripe_minimums_are_configuration_only_and_never_inr():
    assert Settings(_env_file=None).stripe_currency_minimums == {}  # nothing built in: Stripe takes nothing
    ok = Settings(_env_file=None, stripe_currency_minimums={"USD": "25", "EUR": "40.50"})
    assert ok.stripe_currency_minimums == {"USD": Decimal("25"), "EUR": Decimal("40.50")}
    for bad in ({"INR": "100"}, {"JPY": "100"}, {"USD": "0"}, {"USD": "-1"}, {"usd": "5"}):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, stripe_currency_minimums=bad)


@pytest.mark.parametrize("env, good, bad", [("development", "test", "live"), ("production", "live", "test")])
def test_the_read_only_key_is_a_restricted_key_of_the_right_mode(env, good, bad):
    Settings(_env_file=None, app_env=env, db_label=LABEL[env], stripe_readonly_key=key(good, "rk"))
    for wrong in (key(bad, "rk"), key(good, "sk")):
        with pytest.raises(ValidationError) as caught:
            Settings(_env_file=None, app_env=env, db_label=LABEL[env], stripe_readonly_key=wrong)
        assert "TESTONLY" not in str(caught.value)


def test_the_ip_pepper_is_long_enough_or_unset():
    assert Settings(_env_file=None).routing_ip_pepper is None
    Settings(_env_file=None, routing_ip_pepper="p" * 32)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, routing_ip_pepper="p" * 31)


# ── helpers ─────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_ip_hash_is_an_hmac_and_nothing_without_a_pepper_or_an_ip():
    assert attempts.ip_hash("p" * 32, "203.0.113.7") == hmac.new(b"p" * 32, b"203.0.113.7", hashlib.sha256).hexdigest()
    assert attempts.ip_hash(None, "203.0.113.7") is None and attempts.ip_hash("p" * 32, None) is None


def test_stripe_refuses_an_unconfigured_currency_and_an_amount_below_its_minimum():
    minimums = {"USD": Decimal("25")}
    assert attempts.stripe_refusal(minimums, "USD", Decimal("25")) is None
    assert attempts.stripe_refusal(minimums, "USD", Decimal("24.99")).reason == "stripe_below_minimum"
    assert attempts.stripe_refusal(minimums, "EUR", Decimal("100")).reason == "stripe_currency"
    assert attempts.stripe_refusal({}, "USD", Decimal("100")).reason == "stripe_currency"


# ── the Stripe client ───────────────────────────────────────────────────────────────────────────────────────────────

def _client(answer):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer(request)
    return stripe.StripeClient(key("test", "rk"), transport=httpx.MockTransport(handler)), seen


def test_session_state_reads_the_session_and_refuses_another_or_a_malformed_one():
    body = {"id": SID, "object": "checkout.session", "status": "expired", "payment_status": "unpaid",
            "payment_intent": PI}
    client, seen = _client(lambda r: httpx.Response(200, json=body))
    assert asyncio.run(client.session_state(SID)) == stripe.SessionState(SID, "expired", "unpaid", PI)
    assert (seen[0].method, seen[0].url.path) == ("GET", f"/v1/checkout/sessions/{SID}")
    for over in ({"id": "cs_test_other"}, {"status": 5}, {"status": "Expired!"}, {"payment_intent": "ch_x"},
                 {"payment_status": 1}):
        client, _ = _client(lambda r, o=over: httpx.Response(200, json={**body, **o}))
        with pytest.raises(stripe.StripeError) as caught:
            asyncio.run(client.session_state(SID))
        assert caught.value.reason == "bad_response"


def test_ids_of_the_wrong_shape_never_reach_a_url():
    client, seen = _client(lambda r: httpx.Response(200, json={}))
    for call, value in ((client.session_state, "../x"), (client.expire_session, SID + "/x"),
                        (client.payment_intent_status, "pi_x?y")):
        with pytest.raises((stripe.StripeError, ValueError)):
            asyncio.run(call(value))
    assert seen == []


def test_expire_posts_to_the_session_and_a_refusal_is_rejected():
    client, seen = _client(lambda r: httpx.Response(200, json={"id": SID, "status": "expired"}))
    asyncio.run(client.expire_session(SID))
    assert (seen[0].method, seen[0].url.path) == ("POST", f"/v1/checkout/sessions/{SID}/expire")
    client, _ = _client(lambda r: httpx.Response(400, json={"error": {"message": "x"}}))
    with pytest.raises(stripe.StripeError) as caught:
        asyncio.run(client.expire_session(SID))
    assert caught.value.reason == "rejected"


def test_payment_intent_status():
    client, seen = _client(lambda r: httpx.Response(200, json={"id": PI, "status": "canceled"}))
    assert asyncio.run(client.payment_intent_status(PI)) == "canceled"
    assert seen[0].url.path == f"/v1/payment_intents/{PI}"



@pytest.mark.parametrize("routed, mismatch", [("US", False), ("GB", True), (None, False)])
def test_p2_a_card_country_is_recorded_and_a_mismatch_needs_a_routed_country(monkeypatch, routed, mismatch):
    """No intent or no routed country is not a mismatch: the country is recorded, nothing is logged as one."""
    events = []
    monkeypatch.setattr(attempts, "security_event", lambda name, **f: events.append((name, f)))

    class Reader:
        async def retrieve_raw(self, path):
            if path.startswith("/payment_intents/"):
                return {"latest_charge": "ch_TEST1234"}, ""
            return {"payment_method_details": {"card": {"country": "US"}}}, ""

    class Store:
        recorded = []

        async def record_card_country(self, donation_id, country):
            self.recorded.append((donation_id, country))
            return {"intent_country": routed}
    service = type("S", (), {"stripe_reader": Reader(), "attempts": Store()})()
    outcome = asyncio.run(attempts.record_card_signal(service, "d1", "pi_TEST1234"))
    assert service.attempts.recorded == [("d1", "US")]
    assert outcome == ("mismatch" if mismatch else "recorded")
    assert [n for n, _ in events] == (["payment_card_country_mismatch"] if mismatch else [])


@pytest.mark.parametrize("value", ["US" + chr(10), "us", "USA", None])
def test_p2_a_malformed_card_country_is_never_recorded(value):
    class Reader:
        async def retrieve_raw(self, path):
            if path.startswith("/payment_intents/"):
                return {"latest_charge": "ch_TEST1234"}, ""
            return {"payment_method_details": {"card": {"country": value}}}, ""

    class Store:
        async def record_card_country(self, donation_id, country):
            raise AssertionError("recorded")
    service = type("S", (), {"stripe_reader": Reader(), "attempts": Store()})()
    assert asyncio.run(attempts.record_card_signal(service, "d1", "pi_TEST1234")) == "card_country_missing"


@pytest.mark.parametrize("reader, payment_intent, reason", [
    (False, "pi_TEST1234", "no_reader"),
    (True, None, "payment_intent_missing"),
    (True, "pi_TEST1234/../x", "payment_intent_missing"),
])
def test_p2_a_card_country_that_cannot_be_read_is_logged_with_its_reason(monkeypatch, reader, payment_intent, reason):
    """No key or no usable PaymentIntent: one log line with the reason, no Stripe read, nothing recorded."""
    events = []
    monkeypatch.setattr(attempts, "security_event", lambda name, **f: events.append((name, f)))

    class Reader:
        async def retrieve_raw(self, path):
            raise AssertionError("read")

    class Store:
        async def record_card_country(self, donation_id, country):
            raise AssertionError("recorded")
    service = type("S", (), {"stripe_reader": Reader() if reader else None, "attempts": Store()})()
    assert asyncio.run(attempts.record_card_signal(service, "d1", payment_intent)) == reason
    assert events == [("payment_card_country_unavailable", {"donation_id": "d1", "reason": reason})]
