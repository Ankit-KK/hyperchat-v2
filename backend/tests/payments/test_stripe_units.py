"""Stripe payments (migration 0058) without a database: the routing rule, the settings refusals, the HTTPS client
(httpx MockTransport: no real Stripe call) and the constants the migration repeats."""

import asyncio
import importlib.util
import secrets
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.payments import service, stripe
from app.public import pricing

LABEL = {"development": "DEV", "test": "DEV", "production": "PRODUCTION"}
VERSIONS = Path(__file__).resolve().parents[3] / "database" / "migrations" / "versions"


def _m0058():
    (path,) = VERSIONS.glob("0058_*.py")
    spec = importlib.util.spec_from_file_location("_m0058u", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def key(mode: str, kind: str = "sk") -> str:
    return f"{kind}_{mode}_" + "TESTONLY" + secrets.token_hex(12)  # concatenated: never a literal key


# ── routing ─────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_india_and_an_unknown_country_get_razorpay_only_and_elsewhere_stripe_comes_first():
    assert stripe.gateways("IN") == ("razorpay",)
    assert stripe.gateways(None) == ("razorpay",)
    assert stripe.gateways("US") == stripe.gateways("GB") == ("stripe", "razorpay")


@pytest.mark.parametrize("country", ["IN", None, "US"])
@pytest.mark.parametrize("preferred", ["stripe", "razorpay", "paypal", None])
def test_a_preference_only_reorders_and_never_unlocks_a_gateway(country, preferred):
    allowed = stripe.gateways(country)
    got = stripe.gateways(country, preferred)
    assert sorted(got) == sorted(allowed)
    if preferred in allowed:
        assert got[0] == preferred


def test_the_country_stub_never_reads_the_request():
    assert asyncio.run(stripe.StaticCountry().country("203.0.113.9")) is None
    assert asyncio.run(stripe.StaticCountry("US").country(None)) == "US"


# ── settings ────────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("env, good, bad", [("development", "test", "live"), ("test", "test", "live"),
                                            ("production", "live", "test")])
def test_stripe_keys_of_the_wrong_mode_refuse_to_start(env, good, bad):
    for kind in ("sk", "rk"):
        Settings(_env_file=None, app_env=env, db_label=LABEL[env], stripe_secret_key=key(good, kind))
        with pytest.raises(ValidationError) as caught:
            Settings(_env_file=None, app_env=env, db_label=LABEL[env], stripe_secret_key=key(bad, kind))
        assert "TESTONLY" not in str(caught.value)  # the refusal never echoes the value
    with pytest.raises(ValidationError):
        Settings(_env_file=None, app_env=env, db_label=LABEL[env], stripe_secret_key="pk_" + good + "_x" * 8)  # publishable


def test_a_fixed_country_is_refused_in_production():
    assert Settings(_env_file=None, app_env="development", payment_static_country="US").payment_static_country == "US"
    with pytest.raises(ValidationError):
        Settings(_env_file=None, app_env="production", db_label="PRODUCTION", payment_static_country="US")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, payment_static_country="us")


# ── the client ──────────────────────────────────────────────────────────────────────────────────────────────────────

def _client(answer):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer(request)
    return stripe.StripeClient(key("test"), transport=httpx.MockTransport(handler)), seen


def _session(request, **over):
    form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
    body = {"id": "cs_test_" + "a1" * 10, "url": "https://checkout.stripe.com/c/pay/x", "client_reference_id":
            form["client_reference_id"], "amount_total": int(form["line_items[0][price_data][unit_amount]"]),
            "currency": form["line_items[0][price_data][currency]"], **over}
    return httpx.Response(200, json=body)


def _create(client):
    return asyncio.run(client.create_session(order_id="ab_rp_1800000000000_abcdefgh", amount=12345, currency="USD",
                                             description="Donation to X", success_url="https://h/x?order_id=1",
                                             cancel_url="https://h/x?order_id=2"))


def test_create_session_sends_a_card_only_bound_session_with_an_idempotency_key():
    client, seen = _client(_session)
    s = _create(client)
    assert (s.amount_total, s.currency, s.id.startswith("cs_test_")) == (12345, "USD", True)
    (req,) = seen
    form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
    assert req.url.path == "/v1/checkout/sessions"
    assert req.headers["idempotency-key"] == "hyperchat-ab_rp_1800000000000_abcdefgh"
    assert req.headers["authorization"].startswith("Bearer sk_test_")
    assert (form["mode"], form["payment_method_types[0]"], form["client_reference_id"]) == (
        "payment", "card", "ab_rp_1800000000000_abcdefgh")
    assert (form["line_items[0][price_data][currency]"], form["line_items[0][price_data][unit_amount]"]) == (
        "usd", "12345")
    assert "TESTONLY" not in repr(client)


@pytest.mark.parametrize("over", [{"amount_total": 12346}, {"currency": "eur"}, {"client_reference_id": "other"},
                                  {"id": "pi_x"}, {"url": "http://insecure"}, {"amount_total": 12345.0}])
def test_a_session_other_than_the_one_requested_is_refused(over):
    client, _ = _client(lambda r: _session(r, **over))
    with pytest.raises(stripe.StripeError) as caught:
        _create(client)
    assert caught.value.reason == "bad_response"


@pytest.mark.parametrize("status, reason", [(401, "auth"), (403, "auth"), (400, "rejected"), (402, "rejected"),
                                            (409, "network"), (429, "network"), (500, "network"),
                                            (302, "bad_response")])
def test_failures_are_one_secret_free_reason(status, reason):
    client, _ = _client(lambda r: httpx.Response(status, json={"error": {"message": "x"}}))
    with pytest.raises(stripe.StripeError) as caught:
        _create(client)
    assert caught.value.reason == reason and "TESTONLY" not in str(caught.value)


def test_minor_units_only_for_two_decimal_currencies():
    assert stripe.minor_units(Decimal("100.50"), "USD") == 10050
    for zero_decimal in ("JPY", "KRW", "VND"):  # Stripe zero-decimal currencies: refused, never scaled by 100
        with pytest.raises(ValueError):
            stripe.minor_units(Decimal("100"), zero_decimal)


# ── constants the migration repeats ─────────────────────────────────────────────────────────────────────────────────

def test_the_migration_and_the_app_agree():
    m = _m0058()
    assert set(m.TWO_DECIMAL) == stripe.TWO_DECIMAL == set(pricing.EXCHANGE_RATES_TO_INR)
    assert m.TOLERANCE_SECONDS == stripe.TOLERANCE_SECONDS == 300
    assert m.WEBHOOK_MAX_BYTES == service.STRIPE_WEBHOOK_MAX_BYTES
    assert m.ACCOUNT == stripe.ACCOUNT
    assert m.COMPLETIONS == service.STRIPE_COMPLETIONS
    assert "stripe_webhook_receive" in m.COMPLETION_DEFINERS
