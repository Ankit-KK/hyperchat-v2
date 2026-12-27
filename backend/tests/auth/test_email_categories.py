"""Transactional email by category (P0 of docs/email-architecture-proposal.md). No HTTP leaves the process: Resend
is an httpx.MockTransport, and every key below is a synthetic test value."""

import hashlib
import json
import logging

import httpx
import pytest
from pydantic import ValidationError

from app.auth.email import (
    TEMPLATE_CATEGORY,
    CategorySender,
    DisabledSender,
    Email,
    EmailCategoryInactive,
    EmailDeliveryError,
    ResendSender,
    render,
    sender_from_settings,
)
from app.core.config import EMAIL_DEV_DOMAINS, Settings

pytestmark = pytest.mark.anyio

ONB_KEY, AUTH_KEY = "re_TEST_onboarding_key_1", "re_TEST_authentication_key_2"
TO, LINK = "invitee@example.invalid", "https://front.invalid/invite?token=SECRET-TOKEN-123"
ONBOARDING = {"email_onboarding_from": "HyperChat <no-reply@onboarding.quicktestspace.site>",
              "email_onboarding_resend_api_key": ONB_KEY,
              "email_onboarding_verified_domain": "onboarding.quicktestspace.site"}
AUTHENTICATION = {"email_authentication_from": "HyperChat Security <no-reply@auth.quicktestspace.site>",
                  "email_authentication_resend_api_key": AUTH_KEY,
                  "email_authentication_verified_domain": "auth.quicktestspace.site"}


def settings(active="", app_env="test", **fields) -> Settings:
    if app_env != "production":  # the recipient allowlist has its own tests (test_email_allowlist.py)
        fields.setdefault("email_recipient_allowlist", TO)
    return Settings(app_env=app_env, email_backend="resend", email_active_categories=active, **fields)


class Resend:
    def __init__(self, status=200, body=None, error=None, content=None):
        self.seen, self.status, self.body, self.error = [], status, body or {"id": "msg_test_1"}, error
        self.content = content  # raw bytes instead of a JSON body

    def handler(self, request):
        self.seen.append(request)
        if self.error:
            raise self.error
        if self.content is not None:
            return httpx.Response(self.status, content=self.content)
        return httpx.Response(self.status, json=self.body)

    def client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


def sent(request):
    return request.headers["authorization"], json.loads(request.content)["from"]


# ── routing ─────────────────────────────────────────────────────────────────────

def test_every_template_has_exactly_one_known_category():
    assert TEMPLATE_CATEGORY == {"reset-password": "authentication", "invite": "onboarding",
                                 "verify-email": "authentication", "confirm-application": "onboarding",
                                 "agency-owner-invite": "onboarding", "confirm-application-agency": "onboarding",
                                 "agency-invitation-not-eligible": "onboarding",
                                 "agency-reset-password": "authentication", "creator-activated": "onboarding",
                                 "agency-application-status": "onboarding"}
    assert set(TEMPLATE_CATEGORY.values()) <= set(EMAIL_DEV_DOMAINS)


def test_the_default_configuration_sends_nothing():
    assert isinstance(sender_from_settings(Settings(app_env="test")), DisabledSender)
    assert Settings(app_env="test").email_categories == ()


async def test_inactive_category_is_refused_before_any_call_and_never_rerouted():
    resend = Resend()
    sender = sender_from_settings(settings("onboarding", **ONBOARDING), resend.client())
    with pytest.raises(EmailCategoryInactive):  # authentication is not active: the onboarding key is never used
        await sender.send(render("reset-password", TO, LINK))
    assert resend.seen == []
    await sender.send(render("invite", TO, LINK))
    assert [sent(r) for r in resend.seen] == [(f"Bearer {ONB_KEY}", ONBOARDING["email_onboarding_from"])]


async def test_resend_with_no_active_category_refuses_every_template():
    resend = Resend()
    sender = sender_from_settings(settings(**ONBOARDING), resend.client())  # configured but not activated
    for template in TEMPLATE_CATEGORY:
        with pytest.raises(EmailCategoryInactive):
            await sender.send(render(template, TO, LINK, AgencyName="Agency", Status="s", AsOf="t"))  # 0078: the agency template names one
    assert resend.seen == []


async def test_each_template_uses_only_its_own_categorys_key_and_sender():
    resend = Resend()
    sender = sender_from_settings(settings("onboarding, authentication", **ONBOARDING, **AUTHENTICATION),
                                  resend.client())
    await sender.send(render("reset-password", TO, LINK))
    await sender.send(render("invite", TO, LINK))
    assert [sent(r) for r in resend.seen] == [
        (f"Bearer {AUTH_KEY}", AUTHENTICATION["email_authentication_from"]),
        (f"Bearer {ONB_KEY}", ONBOARDING["email_onboarding_from"])]


async def test_a_template_without_a_category_is_never_sent():
    with pytest.raises(KeyError):
        await CategorySender({"onboarding": DisabledSender()}).send(Email(TO, "unknown", "s", "h", "t"))


# ── startup validation ──────────────────────────────────────────────────────────

@pytest.mark.parametrize(("active", "fields", "refusal"), [
    ("marketing", {}, "unknown HYPERCHAT_EMAIL_ACTIVE_CATEGORIES entries: ['marketing']"),
    ("onboarding", {**ONBOARDING, "email_onboarding_resend_api_key": None}, "ONBOARDING_RESEND_API_KEY is missing"),
    ("onboarding", {**ONBOARDING, "email_onboarding_resend_api_key": "sk_live_not_resend"},
     "ONBOARDING_RESEND_API_KEY is missing or not a Resend key"),
    ("onboarding", {**ONBOARDING, "email_onboarding_verified_domain": ""}, "ONBOARDING_VERIFIED_DOMAIN must be"),
    ("onboarding", {**ONBOARDING, "email_onboarding_verified_domain": "auth.quicktestspace.site"},
     "ONBOARDING_VERIFIED_DOMAIN must be onboarding.quicktestspace.site"),
    ("onboarding", {**ONBOARDING, "email_onboarding_from": "HyperChat <no-reply@auth.quicktestspace.site>"},
     "ONBOARDING_FROM must be an address on onboarding.quicktestspace.site"),
    ("onboarding", {**ONBOARDING, "email_onboarding_from": "no-reply@evil.onboarding.quicktestspace.site.invalid"},
     "ONBOARDING_FROM must be"),
    ("onboarding", {**ONBOARDING, "email_onboarding_from": "@onboarding.quicktestspace.site"}, "ONBOARDING_FROM"),
    ("authentication", {**AUTHENTICATION, "email_authentication_from": ONBOARDING["email_onboarding_from"]},
     "AUTHENTICATION_FROM must be an address on auth.quicktestspace.site"),
    ("onboarding,authentication", {**ONBOARDING, **AUTHENTICATION, "email_authentication_resend_api_key": ONB_KEY},
     "AUTHENTICATION_RESEND_API_KEY is the same key as HYPERCHAT_EMAIL_ONBOARDING_RESEND_API_KEY"),
])
def test_misconfigured_categories_refuse_to_start_without_echoing_values(active, fields, refusal):
    with pytest.raises(ValidationError, match="Refusing to start") as exc:
        settings(active, **fields)
    text = str(exc.value)
    assert refusal in text
    assert ONB_KEY not in text and AUTH_KEY not in text and "sk_live_not_resend" not in text


# Production (LB-2): the approved domain of each category comes from configuration. Example domains only.
PRODUCTION = {"db_label": "PROD example", "frontend_url": "https://front.example.com",
              "email_onboarding_from": "HyperChat <no-reply@onboarding.example.com>",
              "email_onboarding_resend_api_key": ONB_KEY, "email_onboarding_verified_domain": "Onboarding.Example.com",
              "email_authentication_from": "HyperChat Security <no-reply@auth.example.com>",
              "email_authentication_resend_api_key": AUTH_KEY,
              "email_authentication_verified_domain": "auth.example.com"}


async def test_production_sends_from_the_configured_approved_domains():
    s = settings("onboarding,authentication", app_env="production", **PRODUCTION)
    assert [s.email_category(c)[2] for c in s.email_categories] == ["onboarding.example.com", "auth.example.com"]
    resend = Resend()
    sender = sender_from_settings(s, resend.client())
    await sender.send(render("invite", TO, LINK))
    await sender.send(render("reset-password", TO, LINK))
    assert [sent(r) for r in resend.seen] == [(f"Bearer {ONB_KEY}", PRODUCTION["email_onboarding_from"]),
                                              (f"Bearer {AUTH_KEY}", PRODUCTION["email_authentication_from"])]


@pytest.mark.parametrize(("fields", "refusal"), [
    *[({"email_onboarding_verified_domain": d}, "ONBOARDING_VERIFIED_DOMAIN is missing or not a domain name")
      for d in ("", "  ", "localhost", "onboarding.example.com.", "*.example.com", "a@example.com", "exa mple.com",
                "https://example.com", "-x.example.com")],
    *[({"email_onboarding_verified_domain": d, "email_onboarding_from": f"no-reply@{d}"},
       "ONBOARDING_VERIFIED_DOMAIN is a DEV domain")
      for d in (*EMAIL_DEV_DOMAINS.values(), "quicktestspace.site", "new.quicktestspace.site",
                "ONBOARDING.QuickTestSpace.site")],
    *[({"email_onboarding_from": f}, "ONBOARDING_FROM must be an address on HYPERCHAT_EMAIL_ONBOARDING_VERIFIED_DOMAIN")
      for f in ("", "no-reply@example.com", "no-reply@auth.example.com", "no-reply@onboarding.example.com.invalid",
                "@onboarding.example.com", ONBOARDING["email_onboarding_from"])],
    ({"email_onboarding_resend_api_key": None}, "ONBOARDING_RESEND_API_KEY is missing"),
    ({"email_onboarding_resend_api_key": "sk_live_not_resend"}, "ONBOARDING_RESEND_API_KEY is missing or not a Resend"),
    ({"email_authentication_resend_api_key": ONB_KEY}, "AUTHENTICATION_RESEND_API_KEY is the same key as"),
])
def test_production_refuses_an_unapproved_or_mismatched_configuration(fields, refusal):
    with pytest.raises(ValidationError, match="Refusing to start") as exc:
        settings("onboarding,authentication", app_env="production", **{**PRODUCTION, **fields})
    text = str(exc.value)
    assert refusal in text
    assert ONB_KEY not in text and AUTH_KEY not in text and "sk_live_not_resend" not in text


@pytest.mark.parametrize("app_env", ["development", "test"])
def test_a_production_domain_is_refused_outside_production(app_env):
    with pytest.raises(ValidationError, match="VERIFIED_DOMAIN must be onboarding.quicktestspace.site"):
        settings("onboarding", app_env=app_env, **PRODUCTION)


def test_a_valid_category_is_accepted_and_others_stay_inactive():
    s = settings("Onboarding", **ONBOARDING, **AUTHENTICATION)  # authentication configured, not activated
    assert s.email_categories == ("onboarding",)
    assert s.email_category("onboarding")[2] == "onboarding.quicktestspace.site"


# ── provider results, idempotency, leaks ────────────────────────────────────────

@pytest.mark.parametrize(("status", "reason"), [(401, "refused_auth"), (403, "refused_auth"), (400, "rejected"),
                                                (422, "rejected"), (429, "transient"), (500, "transient"),
                                                (503, "transient")])
async def test_provider_errors_are_classified(status, reason):
    sender = sender_from_settings(settings("onboarding", **ONBOARDING), Resend(status).client())
    with pytest.raises(EmailDeliveryError) as exc:
        await sender.send(render("invite", TO, LINK))
    assert exc.value.reason == reason


@pytest.mark.parametrize(("status", "body", "outcome"), [
    (401, {"name": "restricted_api_key"}, "channel"), (403, {"name": "validation_error"}, "channel"),
    (429, {"name": "daily_quota_exceeded"}, "channel"), (404, None, "channel"),
    (422, {"name": "invalid_from_address"}, "channel"),
    (422, {"name": "validation_error"}, "refused"), (400, None, "refused"), (413, None, "refused"),
    (409, {"name": "concurrent_idempotent_requests"}, "unclear"),
    (409, {"name": "invalid_idempotent_request"}, "conflict"), (409, ["odd"], "conflict"),
    (408, None, "unclear"), (500, None, "unclear"), (503, None, "unclear"), (302, None, "unclear"),
])
async def test_a_stored_delivery_learns_what_the_answer_says_about_its_message(status, body, outcome):
    sender = sender_from_settings(settings("onboarding", **ONBOARDING), Resend(status, body).client())
    with pytest.raises(EmailDeliveryError) as exc:
        await sender.send(render("invite", TO, LINK))
    assert (exc.value.outcome, exc.value.code) == (outcome, f"http_{status}")


async def test_a_stored_delivery_uses_its_own_key_and_gets_the_message_id():
    resend = Resend()
    sender = sender_from_settings(settings("onboarding", **ONBOARDING), resend.client())
    assert await sender.send(render("invite", TO, LINK, idempotency_key="email-delivery-1")) == "msg_test_1"
    assert [r.headers["idempotency-key"] for r in resend.seen] == ["email-delivery-1"]


async def test_network_errors_are_transient():
    resend = Resend(error=httpx.ConnectTimeout("timed out"))
    sender = sender_from_settings(settings("onboarding", **ONBOARDING), resend.client())
    with pytest.raises(EmailDeliveryError) as exc:
        await sender.send(render("invite", TO, LINK))
    assert exc.value.reason == "transient" and exc.value.outcome == "unclear"


async def test_the_same_message_keeps_its_idempotency_key_and_another_link_gets_a_new_one():
    resend = Resend()
    sender = sender_from_settings(settings("onboarding", **ONBOARDING), resend.client())
    await sender.send(render("invite", TO, LINK))
    await sender.send(render("invite", TO, LINK))
    await sender.send(render("invite", TO, LINK + "x"))
    keys = [r.headers["idempotency-key"] for r in resend.seen]
    assert keys[0] == keys[1] != keys[2] and len(keys[0]) == 64 and "SECRET-TOKEN" not in keys[0]


@pytest.mark.parametrize("status", [200, 401, 500])
async def test_nothing_secret_is_logged_or_raised(caplog, status):
    caplog.set_level(logging.DEBUG)
    sender = sender_from_settings(settings("onboarding", **ONBOARDING), Resend(status).client())
    try:
        await sender.send(render("invite", TO, LINK))
        raised = ""
    except EmailDeliveryError as exc:
        raised = str(exc)
    logged = "\n".join(r.getMessage() + str(r.__dict__) for r in caplog.records)
    assert "onboarding" in logged and "invite" in logged
    unkeyed = hashlib.sha256(TO.encode()).hexdigest()  # no recipient identifier at all in P0 (owner review)
    body = render("invite", TO, LINK).html
    for secret in (ONB_KEY, TO, "SECRET-TOKEN-123", LINK, unkeyed, body[:200], "recipient"):
        assert secret not in logged and secret not in raised
    if status == 200:
        assert "msg_test_1" in logged


# ── provider success metadata ───────────────────────────────────────────────────

@pytest.mark.parametrize("response", [
    {"content": b"not json"}, {"content": b""}, {"content": b"\xff\xfe"}, {"body": ["msg_x"]}, {"body": {"x": 1}},
    {"content": b'"msg_x"'}, {"content": b"null"}, {"body": {"id": 12345}}, {"body": {"id": None}},
    {"body": {"id": "abc\ninjected log line"}}, {"body": {"id": "a" * 101}}, {"body": {"id": "<script>"}},
])
async def test_an_accepted_message_is_never_a_failure_whatever_its_metadata(caplog, response):
    """A 2xx means Resend accepted the message: unreadable or odd metadata is logged as no id, never raised."""
    caplog.set_level(logging.DEBUG)
    sender = sender_from_settings(settings("onboarding", **ONBOARDING), Resend(**response).client())
    await sender.send(render("invite", TO, LINK))  # no exception
    sent = [r for r in caplog.records if r.getMessage() == "email sent"]
    assert len(sent) == 1 and sent[0].provider_message_id == "" and sent[0].status == 200
    assert "injected" not in caplog.text and "<script>" not in caplog.text


@pytest.mark.parametrize("message_id", ["4ef9a417-02e9-4d39-ad75-9611e0fcc33c", "msg_test_1", "a" * 100])
async def test_a_plain_message_id_is_logged(caplog, message_id):
    caplog.set_level(logging.DEBUG)
    sender = sender_from_settings(settings("onboarding", **ONBOARDING), Resend(body={"id": message_id}).client())
    await sender.send(render("invite", TO, LINK))
    assert [r.provider_message_id for r in caplog.records if r.getMessage() == "email sent"] == [message_id]


# ── client lifecycle ────────────────────────────────────────────────────────────

async def test_owned_clients_are_closed_and_injected_ones_are_left_open():
    injected = Resend().client()
    shared = sender_from_settings(settings("onboarding,authentication", **ONBOARDING, **AUTHENTICATION), injected)
    await shared.aclose()
    assert not injected.is_closed  # the caller's client: the caller closes it
    await injected.aclose()

    owned = sender_from_settings(settings("onboarding,authentication", **ONBOARDING, **AUTHENTICATION))
    clients = [s._client for s in owned._senders.values()]
    assert len(clients) == 2 and clients[0] is not clients[1] and not any(c.is_closed for c in clients)
    await owned.aclose()
    assert all(c.is_closed for c in clients)


async def test_closing_is_safe_for_every_sender_kind():
    await DisabledSender().aclose()
    await sender_from_settings(Settings(app_env="test")).aclose()  # disabled backend
    await sender_from_settings(settings(**ONBOARDING)).aclose()  # resend, nothing active

    class NoClose:
        async def send(self, email):
            pass

    await CategorySender({"onboarding": NoClose()}).aclose()
    alone = ResendSender(ONB_KEY, ONBOARDING["email_onboarding_from"], allowed_recipients=frozenset())
    await alone.aclose()
    assert alone._client.is_closed
