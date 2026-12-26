"""Payment use-cases: checkout, status polling, checkout confirmation and the Razorpay webhook.

Migration 0053 (SEC-02): a donation is completed ONLY by the signed webhook, verified inside PostgreSQL
(public.razorpay_webhook_receive, through PaymentRepository.receive), or by the operator's audited recovery
(app.payments.recover). Confirm and the status poll only read: they answer the donor states of
rules.donor_state (register §F) and never write. The webhook still fetches the payment from Razorpay with the
order's own account before a capture: that cross-check can refuse a capture, never grant one. Nothing here talks
to Pusher, TTS, OBS or the bots: later phases react to the stored state (payment_status, moderation_status,
audio_scheduled_at, mod_notified).

Logs carry reason codes, order ids and account names only: never a key, secret, signature, status token,
the webhook payload or anything about the payer.
"""

import contextlib
import logging
import re
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import psycopg

from app.audio.moderation import is_allowed_donor_name, moderate_for_tts, split_word_blocked
from app.auth.service import AuthError
from app.audio.text import decode_html_entities
from app.core.errors import ApiError
from app.payments import rules, shadow
from app.payments.accounts import HEALTH_TTL_SECONDS, AccountHealth, PaymentAccounts
from app.payments.attempts import (
    ATTEMPT_FIELDS,
    OPEN_ATTEMPT_INDEX,
    OPEN_ATTEMPT_SQLSTATE,
    AttemptStore,
    attempt_open,
    ip_hash,
    new_attempt,
    record_card_signal,
    stripe_refusal,
)
from app.payments.models import CheckoutRequest, ConfirmRequest
from app.payments.razorpay import (
    ORDER_ID,
    PAYMENT_ID,
    Payment,
    RazorpayAccount,
    RazorpayClient,
    RazorpayError,
    checkout_signature_matches,
    signature_matches,
    webhook_json,
)
from app.payments.repository import PaymentRepository
from app.payments.stripe import ACCOUNT as STRIPE_ACCOUNT
from app.payments.stripe import SESSION_ID, StaticCountry, StripeClient, StripeError, gateways, minor_units
from app.public import pricing
from app.public.exchange_rates import RATE_FRESH_DAYS
from app.public.service import PublicService, donations_unavailable
from app.security.audit import security_event
from app.security.refusals import anonymous_refusal
from app.soundboard.library import buyable_sounds, named_sound
from app.soundboard.library import HypersoundLibrary
from app.storage.r2 import ObjectStore, StorageError

log = logging.getLogger("hyperchat.payments")

ON_HOLD = "Payments for this creator are on hold"
UNAVAILABLE = "Payment provider unavailable. Please try again."
NOT_FOUND = "Order not found"
CONTENT_REFUSED = "This message can't be sent. Please change it and try again."  # never says which word or field
# a later attempt takes no new file, sound or text, so the checkout's own words would ask for something it cannot do
NOT_CONTINUED = "This donation can't be continued as it is. If you haven't paid yet, please start a new donation."
INELIGIBLE = "HC001"  # SQLSTATE of the donations insert trigger (migration 0020): creator not eligible
RATE_RULES = {  # per client IP: (bucket, limit, window seconds)
    "checkout": ("payment:checkout", 10, 60),
    "status": ("payment:status", 60, 60),
    "confirm": ("payment:confirm", 10, 60),
}
POLL_COOLDOWN_SECONDS = 5  # at most one Razorpay lookup per order per 5 s, whoever polls
WEBHOOK_MAX_BYTES = 64 * 1024
STRIPE_WEBHOOK_MAX_BYTES = 256 * 1024  # migration 0058's cap (Stripe events carry the whole session object)
STRIPE_COMPLETIONS = ("checkout.session.completed", "checkout.session.async_payment_succeeded")  # as 0058
GATEWAY_UNAVAILABLE = "This payment method isn't available for you. Please choose another."
_EVENT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")  # \Z: $ would also match before a trailing "\n"


def _with_token(answer: dict, token: str | None) -> dict:
    """A first attempt hands out the donor's status token; a later attempt keeps it (migration 0076)."""
    return {**answer, "status_token": token} if token else answer


def _not_found() -> ApiError:
    return ApiError(404, NOT_FOUND, "order_not_found")


def _payment_entity(payload: dict) -> dict:
    """payload.payment.entity of a Razorpay payment event, or {}."""
    node = payload
    for key in ("payload", "payment", "entity"):
        node = node.get(key) if isinstance(node, dict) else None
    return node if isinstance(node, dict) else {}


def moderation_hint(facts: dict, creators: frozenset[str]) -> dict:
    """The receive definer's p_moderation (OD-8): the !vaani celebration and the auto-approve rule over the donation
    and its creator's switches (PaymentRepository.moderation_facts). The database adds the ban hold."""
    vaani = rules.is_vaani_celebration(
        slug=facts["streamer_slug"], message=facts["message"], has_voice=facts["has_voice"],
        has_hypersound=facts["has_hypersound"], has_media=facts["has_media"], creators=creators)
    return {"vaani": vaani, "auto": not vaani and rules.auto_approves(
        has_hypersound=facts["has_hypersound"], has_voice=facts["has_voice"], has_media=facts["has_media"],
        text_approval_required=facts["text_approval_required"],
        voice_approval_required=facts["voice_approval_required"],
        media_approval_required=facts["media_approval_required"])}


# Migration 0092 (L-C): the Viewer Interaction Terms refusals, with a machine-readable code for the donor page.
VIEWER_TERMS_SQLSTATES = {"HCL02": "viewer_terms_required", "HCL03": "viewer_terms_version_mismatch"}
_VIEWER_TERMS_MESSAGES = {
    "viewer_terms_required": "Please confirm the Viewer Interaction Terms to continue",
    "viewer_terms_version_mismatch": "The Viewer Interaction Terms have changed. Please review them again",
}


def viewer_terms_refused(code: str) -> AuthError:
    return AuthError(409, _VIEWER_TERMS_MESSAGES[code], code, code=code)

class PaymentService:
    def __init__(self, *, public: PublicService, repo: PaymentRepository, accounts: PaymentAccounts,
                 client: RazorpayClient, health: AccountHealth, library: HypersoundLibrary,
                 store: ObjectStore | None, limiter, alerts, now_ms=None, db_shadow: bool = False,
                 launch_gate=None, stripe: StripeClient | None = None, countries=None,
                 frontend_url: str = "", stripe_reader: StripeClient | None = None,
                 stripe_minimums: dict | None = None, ip_pepper: str | None = None) -> None:
        self.public, self.repo, self.accounts, self.client, self.health = public, repo, accounts, client, health
        # migration 0058: the Stripe client (None: Stripe not configured) and the trusted country resolver (never a
        # request value; app.payments.stripe.StaticCountry until a geo-IP vendor is chosen)
        self.stripe, self.countries = stripe, countries or StaticCountry()
        # W1 / migration 0076 (app.payments.attempts): the read-only key's client (OD-S2), the Stripe currencies and
        # minimums (OD-F1, OD-G1; empty = none) and the routing record's IP pepper (OD-S01-3)
        self.stripe_reader, self.stripe_minimums, self.ip_pepper = stripe_reader, stripe_minimums or {}, ip_pepper
        self.attempts = AttemptStore(getattr(repo, "_conn", None))  # unit-test fakes replace it
        self.frontend_url = frontend_url.rstrip("/")
        self.alerts = alerts  # app.alerts.Alerts: the shadow comparison's divergence alerts (0053: the definer writes refund alerts)
        self.library, self.store, self.limiter = library, store, limiter
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))
        self.db_shadow = db_shadow  # migration 0052 shadow comparison (app.payments.shadow); off by default
        # migration 0054 (test 41) and 0092 (L-C): production only, app.launch_gate.launch_readiness (0054's
        # checkout_readiness plus the Viewer Interaction Terms switch and version); None elsewhere
        self.launch_gate = launch_gate

    async def check_rate(self, action: str, client_ip: str | None) -> None:
        bucket, limit, window = RATE_RULES[action]
        if not await self.limiter.hit_rate_limit(f"ip:{client_ip}", bucket, limit, window):
            anonymous_refusal("payment_rejected", f"{action}_rate_limited", client_ip)
            raise ApiError(429, "Too many requests. Please try again shortly.", "payment_rate_limited")

    # ── POST /api/v1/public/streamers/{slug}/donations ──────────────────────
    async def checkout(self, slug: str, body: CheckoutRequest, client_ip: str | None = None) -> dict:
        creator = await self.public.donation_creator(slug)
        country = await self.countries.country(client_ip)  # migration 0058: a trusted country only, never the request's
        if body.gateway == "stripe":
            self._stripe_allowed(creator, country)
        try:
            currency = pricing.normalize_currency(body.currency)
        except pricing.UnsupportedCurrency:
            raise rules.bad_request("Unsupported currency", "unsupported_currency") from None
        name = rules.donor_name(body.name)
        rates = await self._rates(creator, currency)
        rate = rates.to_inr[currency]
        amount, amount_inr = rules.checked_amount(body.amount, rate)
        if body.gateway == "stripe" and (refusal := stripe_refusal(self.stripe_minimums, currency, amount)):
            raise refusal  # OD-F1 / OD-G1: configured currencies and minimums only
        if body.ai_prompt is not None and body.ai_kind is None:
            raise rules.bad_request("An AI prompt needs ai_kind (sfx or music)", "ai_kind_required")
        # an identifier and a URL together are two attachments: the server never picks one of two files
        attached = [k for k, v in (("voice", body.voice_message_url), ("voice", body.voice_upload_id),
                                   ("hypersound", body.hypersound_url), ("hypersound", body.sound_id),
                                   ("media", body.media_url), ("media", body.media_upload_id),
                                   (f"ai_{body.ai_kind}", body.ai_kind)) if v]
        if len(attached) > 1:
            raise rules.bad_request("Only one attachment per donation", "too_many_attachments")
        kind = attached[0] if attached else "text"
        rules.check_minimum(creator, kind, amount, currency, rates.to_inr)
        message = rules.sanitize(body.message)  # None for an empty one: stored NULL, never ''
        if message is not None and kind not in rules.MESSAGE_MODES:  # owner 2026-11-28 (and the 0046 CHECK)
            raise rules.bad_request("Only a text donation carries a message", "message_not_allowed")
        limit = rules.message_char_limit(creator["message_char_tiers"], amount_inr)
        if limit is not None and message and len(message) > limit:
            raise rules.bad_request(f"Message exceeds {limit} character limit for this donation amount",
                                    "message_too_long")
        prompt = rules.sanitize(body.ai_prompt, limit=5000) if kind.startswith("ai_") else None
        self._refuse_offensive(creator, name, message or prompt)
        attachment = await self._attachment(creator, kind, body, amount_inr, name)
        await self._viewer_terms(creator, body.viewer_terms)  # migration 0092 (L-C), before any provider call
        routing = {"country": country, "country_source": getattr(self.countries, "source", "unknown"),
                   "ip_hash": ip_hash(self.ip_pepper, client_ip),  # OD-S01-3 (a): the intent's routing record
                   "viewer_terms": body.viewer_terms}
        return await self._start_attempt(creator, body.gateway, {
            "donor_name": name, "amount": amount, "currency": currency, "amount_inr": amount_inr, "message": message,
            **self._attached(attachment), "exchange_rate_inr": rate, "exchange_rate_id": rates.id}, routing=routing)

    async def _viewer_terms(self, creator: dict, confirmed) -> None:
        """Migration 0092: a confirmation must name the current version and hash; none is needed only while the
        operator switch is off. The intents trigger checks the same again at insert (the authority)."""
        terms = await self.repo.viewer_terms()
        if confirmed is None:
            if terms["required"]:
                security_event("payment_rejected", reason="viewer_terms_required",
                               streamer_slug=creator["streamer_slug"])
                raise viewer_terms_refused("viewer_terms_required")
        elif (confirmed.version, confirmed.sha256) != (terms["viewer_version"], terms["viewer_sha256"]):
            raise viewer_terms_refused("viewer_terms_version_mismatch")

    def _stripe_allowed(self, creator: dict, country: str | None) -> None:
        if "stripe" not in gateways(country):  # migration 0058: routing decides
            security_event("payment_rejected", reason="gateway_not_allowed", streamer_slug=creator["streamer_slug"])
            raise ApiError(403, GATEWAY_UNAVAILABLE, "gateway_unavailable")
        if self.stripe is None:
            raise ApiError(503, GATEWAY_UNAVAILABLE, "stripe_not_configured")

    async def _rates(self, creator: dict, currency: str):
        # migration 0050: one read of the newest rates prices this whole checkout, and the donation keeps that rate
        rates = await self.public.repo.exchange_rates()
        # SEC (finding 5): a non-INR donation needs a real, fresh fetched rate (not the built-in table): the webhook
        # credits amount_inr, and migration 0056's guard refuses a forged one, so checkout must not create one it would
        # reject. INR is 1:1 and unaffected.
        if currency != "INR" and (rates.id is None or rates.rate_date is None
                                  or rates.rate_date < datetime.now(UTC).date() - timedelta(days=RATE_FRESH_DAYS)):
            security_event("payment_rejected", reason="exchange_rate_stale", streamer_slug=creator["streamer_slug"])
            raise ApiError(503, "This currency isn't available right now. Please try again later or donate in INR.",
                           "exchange_rate_unavailable")
        return rates

    async def _start_attempt(self, creator: dict, gateway: str, fields: dict, *, routing: dict | None = None,
                             intent_id: str | None = None, token_hash: str | None = None) -> dict:
        """The provider order and the pending donation: a checkout's first attempt (routing: a new intent) or a later
        attempt of an intent (intent_id and the donor's existing token hash; migration 0076)."""
        amount, currency = fields["amount"], fields["currency"]
        stripe = gateway == "stripe"
        order_prefix, account = await self.ready(creator, gateway)
        order_id = rules.new_order_id(order_prefix, self._now_ms())
        row = {"streamer_id": creator["id"], "order_id": order_id, **fields, "routing": routing, "intent_id": intent_id}
        if stripe:
            return await self._stripe_checkout(creator, order_id, amount, currency, row, token_hash)
        try:
            order = await self.client.create_order(account, amount=rules.subunits(amount), currency=currency,
                                                   receipt=rules.receipt(order_id))
        except RazorpayError as exc:
            log.warning("razorpay order failed", extra={"reason": str(exc), "account": account.name,
                                                        "streamer_slug": creator["streamer_slug"]})
            if exc.reason == "auth":
                self.health.mark(account.name, "invalid_key")
                await self.repo.record_health(creator["id"], "invalid_key")
                raise ApiError(503, ON_HOLD, "payments_on_hold") from None
            if exc.reason == "rejected":
                raise rules.bad_request("This amount or currency cannot be paid", "razorpay_rejected") from None
            raise ApiError(502, UNAVAILABLE, "razorpay_unavailable") from None
        token = await self._create_donation(creator, {
            **row, "provider_order_id": order.id, "payment_account": account.name}, token_hash)
        return _with_token({"order_id": order_id, "razorpay_order_id": order.id, "razorpay_key_id": account.key_id,
                            "amount": float(amount), "amount_subunits": order.amount, "currency": currency}, token)

    async def ready(self, creator: dict, gateway: str) -> tuple[str, RazorpayAccount | None]:
        """The creator's order prefix and Razorpay account (None for Stripe), or the refusal: the account, the prefix
        and the launch switch. new_attempt asks it before it closes an open Stripe page, _start_attempt before every
        order."""
        settings = await self.repo.payment_settings(creator["id"])
        account = None if gateway == "stripe" else await self._checkout_account(creator, settings)
        if not settings["order_prefix"]:  # never expected since migration 0049; the payout system could not match it
            security_event("payment_on_hold", reason="order_prefix_missing", streamer_slug=creator["streamer_slug"])
            raise ApiError(503, ON_HOLD, "payments_on_hold")
        if self.launch_gate is not None and not (await self.launch_gate(gateway))[0]:  # 0054 / SEC-06 / W8
            security_event("payment_on_hold", reason="checkout_not_ready", streamer_slug=creator["streamer_slug"])
            raise ApiError(503, ON_HOLD, "checkout_not_ready")
        return settings["order_prefix"], account

    @staticmethod
    def _attached(attachment: dict) -> dict:
        return {k: attachment.get(k) for k in ("voice_message_url", "hypersound_url", "media_url", "media_type",
                                               "ai_kind", "ai_prompt", "ai_seconds")}

    async def _create_donation(self, creator: dict, row: dict, token_hash: str | None = None) -> str | None:
        """The pending donation (one insert path for both gateways, so 0053's guard and 0056's rate and timestamp
        binding apply unchanged); returns the donor's new status token, or None for a later attempt of an intent
        (migration 0076: it keeps the donor's token)."""
        token = None
        if token_hash is None:
            token, token_hash = rules.new_status_token()
            for kind, column in (("voice", "voice_message_url"), ("media", "media_url")):
                if row.get(column):  # again, right before the insert: the provider call above may have been slow
                    rules.check_upload_age(row[column], self._now_ms(), kind)
        try:
            await self.repo.create_donation({**row, "status_token_hash": token_hash})
        except psycopg.Error as exc:
            diag = getattr(exc, "diag", None)
            if exc.sqlstate in VIEWER_TERMS_SQLSTATES:  # 0092: the terms changed or the switch went on meanwhile
                raise viewer_terms_refused(VIEWER_TERMS_SQLSTATES[exc.sqlstate]) from None
            if exc.sqlstate == OPEN_ATTEMPT_SQLSTATE or (
                    exc.sqlstate == "23505" and getattr(diag, "constraint_name", None) == OPEN_ATTEMPT_INDEX):
                raise attempt_open() from None  # migration 0076: a concurrent attempt of the same intent won
            if exc.sqlstate != INELIGIBLE:
                raise
            # Became ineligible after the check above (status change, owner transfer): the unpaid order expires.
            security_event("payment_rejected", reason="creator_ineligible", streamer_slug=creator["streamer_slug"])
            raise donations_unavailable() from None
        return token

    async def _stripe_checkout(self, creator: dict, order_id: str, amount: Decimal, currency: str, row: dict,
                               token_hash: str | None = None) -> dict:
        """Migration 0058: a hosted Checkout Session bound to our order id, then the pending Stripe donation (its
        session id in provider_order_id and order_lookup). Only the signed webhook completes it. The return pages carry
        the order id only, never the status token (the page already holds it)."""
        try:
            subunits = minor_units(amount, currency)
        except ValueError:
            raise rules.bad_request("This currency cannot be paid with Stripe", "stripe_currency") from None
        page = f"{self.frontend_url}/{creator['streamer_slug']}?order_id={order_id}"
        try:
            session = await self.stripe.create_session(
                order_id=order_id, amount=subunits, currency=currency,
                description=f"Donation to {creator.get('streamer_name') or creator['streamer_slug']}"[:200],
                success_url=f"{page}&payment=stripe", cancel_url=f"{page}&payment=cancelled")
        except StripeError as exc:
            log.warning("stripe session failed", extra={"reason": str(exc), "streamer_slug": creator["streamer_slug"]})
            if exc.reason == "auth":
                raise ApiError(503, ON_HOLD, "payments_on_hold") from None
            if exc.reason == "rejected":
                raise rules.bad_request("This amount or currency cannot be paid", "stripe_rejected") from None
            raise ApiError(502, UNAVAILABLE, "stripe_unavailable") from None
        try:
            token = await self._create_donation(creator, {
                **row, "payment_provider": "stripe", "provider_order_id": session.id, "payment_account": STRIPE_ACCOUNT},
                token_hash)
        except ApiError:  # no donation row: the session must not stay payable (best effort; it expires in 24 h anyway)
            with contextlib.suppress(StripeError):
                await self.stripe.expire_session(session.id)
            raise
        return _with_token({"order_id": order_id, "gateway": "stripe", "checkout_url": session.url,
                            "amount": float(amount), "amount_subunits": session.amount_total, "currency": currency},
                           token)

    # ── migration 0076: payment options and later attempts of an intent ─────
    async def payment_options(self, slug: str, client_ip: str | None) -> dict:
        """GET /api/v1/public/streamers/{slug}/payment-options: what the donor may choose before the first attempt
        (P-1: an international donor picks either eligible provider), and Stripe's currencies and minimums."""
        creator = await self.public.donation_creator(slug)
        # GP-07: the creator's preference only reorders what the donor's country allows (gateways never adds one);
        # every eligibility filter below still applies to it
        allowed = [g for g in gateways(await self.countries.country(client_ip), creator.get("preferred_gateway"))
                   if g != "stripe" or self.stripe]
        if "stripe" in allowed and self.launch_gate is not None and not (await self.launch_gate("stripe"))[0]:
            allowed.remove("stripe")  # W8 (T-GP-33): Stripe is offered only while its own readiness holds
        stripe = {c: str(m) for c, m in sorted(self.stripe_minimums.items())} if "stripe" in allowed else {}
        return {"gateways": allowed, "stripe_minimums": stripe}

    async def attempt(self, order_id: str, token: str | None, gateway: str, client_ip: str | None) -> dict:
        """POST /api/v1/public/donations/{order_id}/attempts (app.payments.attempts.new_attempt)."""
        return await new_attempt(self, order_id, token, gateway, client_ip)

    async def next_attempt(self, src: dict, gateway: str, client_ip: str | None) -> dict:
        """A new attempt of src's intent with src's fields, priced at today's rate, the donor's token unchanged."""
        creator, fields = await self.next_fields(src, gateway, client_ip)
        return await self._start_attempt(creator, gateway, fields, intent_id=src["intent_id"],
                                         token_hash=src["status_token_hash"])

    async def next_fields(self, src: dict, gateway: str, client_ip: str | None) -> tuple[dict, dict]:
        """The creator and the fields of a new attempt, or the refusal. It writes nothing and calls no payment
        provider: new_attempt asks it before it closes an open Stripe page, and next_attempt asks it again."""
        creator = await self.public.donation_creator(src["streamer_slug"])
        currency, amount = src["currency"], src["amount"]
        if gateway == "stripe":
            self._stripe_allowed(creator, await self.countries.country(client_ip))
            if refusal := stripe_refusal(self.stripe_minimums, currency, amount):
                raise refusal
        rates = await self._rates(creator, currency)
        rate = rates.to_inr[currency]
        amount, amount_inr = rules.checked_amount(amount, rate)
        rules.check_minimum(creator, self._stored_kind(src), amount, currency, rates.to_inr)
        await self.recheck(src, amount_inr, creator)
        return creator, {**{f: src[f] for f in ATTEMPT_FIELDS}, "amount": amount, "amount_inr": amount_inr,
                         "exchange_rate_inr": rate, "exchange_rate_id": rates.id}

    @staticmethod
    def _stored_kind(src: dict) -> str:
        return next((k for k, c in (("voice", "voice_message_url"), ("hypersound", "hypersound_url"),
                                    ("media", "media_url")) if src[c]), f"ai_{src['ai_kind']}" if src["ai_kind"]
                    else "text")

    async def recheck(self, src: dict, amount_inr: Decimal, creator: dict | None = None) -> None:
        """The checkout's word filter and attachment checks on the stored values of an earlier attempt, before a
        payment of it is started or handed back. The stored values themselves are never changed."""
        creator = creator or await self.public.donation_creator(src["streamer_slug"])
        try:
            self._refuse_offensive(creator, src["donor_name"], src["message"] or src["ai_prompt"])
            await self._attachment(creator, self._stored_kind(src),
                                   CheckoutRequest.model_construct(**{f: src[f] for f in ATTEMPT_FIELDS}), amount_inr,
                                   src["donor_name"], stored=True)
        except ApiError as exc:
            if exc.status not in (400, 403, 422):  # storage unreachable, an AI limit: trying again later works
                raise
            raise ApiError(exc.status, NOT_CONTINUED, exc.reason) from None

    @staticmethod
    def _refuse_offensive(creator: dict, name: str, text: str | None) -> None:
        """Owner 2026-11-30 (option A): the word filter runs on what the overlay would show, before any order or
        donation row exists, so no money is taken for a message that would be hidden. The donor name, the message
        (or AI prompt) and both together; a block or a filter failure is the same neutral 422 (fails closed). The
        security event carries a reason code only: never the text, the name, the field or the matched rule."""
        streamer = creator.get("streamer_name") or creator["streamer_slug"]
        name, text = decode_html_entities(name), decode_html_entities(text) if text else None
        if is_allowed_donor_name(name):  # owner 2026-11-30: a real given name, as the whole donor name only
            checks = [(None, text)] if text else []
            if text and split_word_blocked(name, text):  # the name glued to the message's first word
                checks.insert(0, (name, text))
        else:
            checks = [(name, None)] + ([(None, text), (name, text)] if text else [])
        for donor, content in checks:
            decision = moderate_for_tts(donor, content, streamer, at_checkout=True)
            if not decision.allowed:
                failed = decision.invalid or decision.category == "engine_error"
                security_event("payment_rejected", reason="content_check_failed" if failed else "content_blocked",
                               streamer_slug=creator["streamer_slug"])
                raise ApiError(422, CONTENT_REFUSED, "content_refused")

    async def _attachment(self, creator: dict, kind: str, body: CheckoutRequest, amount_inr: Decimal,
                          donor: str, *, stored: bool = False) -> dict:
        """stored: `body` holds what an earlier attempt's row holds (recheck), never anything the donor sent."""
        if kind == "text":
            return {}
        if kind.startswith("ai_"):
            return await self._ai_request(creator, kind.removeprefix("ai_"), body.ai_prompt, donor, stored)
        if kind == "hypersound":
            if not creator["hypersound_enabled"]:
                raise ApiError(403, "HyperSounds are not enabled for this creator", "hypersound_disabled")
            allowed = await buyable_sounds(creator, self.library, self.public.repo)  # also what a preview allows
            key = named_sound(allowed, self.library.ids, sound_id=body.sound_id, sound_url=body.hypersound_url)
            if key is None:
                raise rules.bad_request(rules.ATTACHMENT_ERRORS["hypersound"], "hypersound_url_invalid")
            return {"hypersound_url": self.library.store.public_url(key)}  # recorded under the current base
        if self.store is None:
            raise ApiError(503, "Uploads are not available", "uploads_not_configured")
        upload_id = body.voice_upload_id if kind == "voice" else body.media_upload_id
        if upload_id:
            key = self.library.ids.upload_key(upload_id, creator["streamer_slug"], kind)
            if key is None:
                raise rules.bad_request(rules.ATTACHMENT_ERRORS[kind], f"{kind}_url_invalid")
        else:
            key = rules.upload_key(body.voice_message_url if kind == "voice" else body.media_url,
                                   self.store.public_url(""), creator["streamer_slug"], kind)
        url = self.store.public_url(key)  # what is stored is always the server's own value
        if kind == "media" and not creator["media_upload_enabled"]:
            raise ApiError(403, "Media uploads are not enabled for this creator", "media_disabled")
        if not stored:  # the clean-up never deletes a file that a donation row names, however old it is
            rules.check_upload_age(key, self._now_ms(), kind)
        try:
            head = await self.store.head_upload(key)
        except StorageError as exc:
            log.warning("attachment check failed", extra={"reason": str(exc)})
            raise ApiError(502, "Could not check the attachment. Please try again.", "storage_failed") from None
        if head is None:
            raise rules.bad_request("Attachment not found", f"{kind}_missing")
        if kind == "media":
            return {"media_url": url, "media_type": rules.media_type(key)}
        own, platform = await self.public.repo.voice_tiers(creator["id"])
        max_seconds = rules.voice_max_seconds(own, platform, amount_inr)
        duration = head.metadata.get("duration-ms", "")
        if not duration.isascii() or not duration.isdigit():
            raise rules.bad_request(rules.ATTACHMENT_ERRORS["voice"], "voice_duration_unknown")
        if int(duration) > max_seconds * 1000 + rules.VOICE_DURATION_TOLERANCE_MS:
            raise rules.bad_request(f"Voice message is too long for this amount. Maximum is {max_seconds:g} seconds.",
                                    "voice_too_long")
        return {"voice_message_url": url}

    async def _ai_request(self, creator: dict, ai: str, raw_prompt: str | None, donor: str,
                          stored: bool = False) -> dict:
        """Migration 0047: the AI sound effect / music request. The creator's switch, the prompt (sanitised like a
        message, 1-500 characters) and, before any order exists, the per-donor hourly limit and one in flight (the
        audio job checks them again, as the race backstop). The length is the creator's, snapshotted on the row."""
        if not creator[f"ai_{ai}_enabled"]:
            raise ApiError(403, rules.AI_DISABLED[ai], f"ai_{ai}_disabled")
        prompt = raw_prompt if stored else rules.sanitize(raw_prompt, limit=5000)  # a stored one is sanitised already
        if prompt is None:
            raise rules.bad_request("An AI sound needs a prompt", "ai_prompt_required")
        if len(prompt) > rules.AI_PROMPT_MAX:
            raise rules.bad_request(f"The prompt is limited to {rules.AI_PROMPT_MAX} characters", "ai_prompt_too_long")
        count, in_flight = await self.repo.recent_ai(creator["id"], donor, ai)
        if count >= rules.AI_HOURLY_LIMITS[ai]:
            raise ApiError(409, "Too many AI sounds from you for this creator in the last hour", "ai_rate_limited")
        if in_flight:
            raise ApiError(409, "Your previous AI sound is still being made", "ai_in_flight")
        return {"ai_kind": ai, "ai_prompt": prompt, "ai_seconds": creator[f"ai_{ai}_seconds"]}

    async def _checkout_account(self, creator: dict, settings: dict) -> RazorpayAccount:
        """The creator's account if its credentials work (cached per account), else ON_HOLD (missing or refused
        keys) or UNAVAILABLE (Razorpay unreachable: transient, re-probed next time). The result is
        written to the creator's streamer_payment_health row when it changed or is older than the cache."""
        account = self.accounts.for_payments(settings["razorpay_account"])
        status = "missing_key" if account is None else await self.health.status(account)
        checked = settings["health_checked_at"]
        stale = checked is None or datetime.now(UTC) - checked > timedelta(seconds=HEALTH_TTL_SECONDS)
        if stale or settings["health_status"] != status or settings["health_on_hold"] != (status != "ok"):
            await self.repo.record_health(creator["id"], status)
        if status == "network_error":  # transient: the same answer as an unreachable order creation, not a hold
            security_event("payment_unavailable", reason=status, streamer_slug=creator["streamer_slug"])
            raise ApiError(502, UNAVAILABLE, "razorpay_unavailable")
        if status != "ok":
            security_event("payment_on_hold", reason=status, streamer_slug=creator["streamer_slug"])
            raise ApiError(503, ON_HOLD, "payments_on_hold")
        return account

    # ── status token ────────────────────────────────────────────────────────
    async def _donation(self, order_id: str, token: str | None, client_ip: str | None) -> dict:
        """The order's donation when the X-Status-Token matches. Unknown order, missing or wrong token and
        legacy rows without a token (D4) all get the same 404."""
        row = await self.repo.by_order_id(order_id) if rules.ORDER_REF.match(order_id or "") else None
        if row is None:
            raise _not_found()
        if not rules.status_token_matches(row["status_token_hash"], token):
            security_event("payment_status_rejected", reason="bad_status_token" if token else "no_status_token",
                           order_id=order_id, client_ip=client_ip)
            raise _not_found()
        return row

    @staticmethod
    def _status(row: dict, seen: str | None) -> dict:
        """The stored payment status (only the signed webhook or the recovery changes it) and the §F donor state."""
        age = (datetime.now(UTC) - row["created_at"]).total_seconds() if row.get("created_at") else 0
        state = rules.donor_state(row["payment_status"], seen, age)
        return {"order_id": row["order_id"], "payment_status": row["payment_status"],
                "amount": float(row["amount"]), "currency": row["currency"],
                **rules.donor_view(state, row.get("moderation_status"), row["provider_order_id"])}

    # ── GET /api/v1/public/donations/{order_id}/status ──────────────────────
    async def status(self, order_id: str, token: str | None, client_ip: str | None) -> dict:
        """Status only (0053): the database first; at most one Razorpay look per order per 5 s decides whether money
        may exist for the order, which only changes what the donor is told, never the donation."""
        row = await self._donation(order_id, token, client_ip)
        if row["payment_status"] == "success" or row["payment_provider"] != "razorpay":
            return self._status(row, None)  # 0058: a Stripe donation has no Razorpay order to look at
        if not await self.limiter.hit_rate_limit(f"order:{order_id}", "payment:poll", 1, POLL_COOLDOWN_SECONDS):
            return self._status(row, None)  # someone looked at Razorpay for this order less than 5 s ago
        account = self.accounts.for_payments(row["account"])
        if account is None:
            return self._status(row, None)
        try:
            payments = await self.client.order_payments(account, row["provider_order_id"])
        except RazorpayError as exc:
            log.warning("razorpay poll failed", extra={"reason": str(exc), "account": account.name,
                                                       "order_id": order_id})
            return self._status(row, "error")
        money = any(p.status in ("captured", "authorized") for p in payments)
        return self._status(row, "money" if money else "none")

    # ── POST /api/v1/public/donations/{order_id}/confirm ────────────────────
    async def confirm(self, order_id: str, token: str | None, body: ConfirmRequest, client_ip: str | None) -> dict:
        """Status only (0053): a valid checkout signature says Razorpay's checkout reported success to the browser, so
        the donor is told it is being confirmed; the signed webhook completes it. No Razorpay call, no write."""
        row = await self._donation(order_id, token, client_ip)
        if row["payment_provider"] != "razorpay":  # 0058: Stripe Checkout has no browser-side confirmation
            raise rules.bad_request("This order is confirmed by its payment provider", "confirm_not_applicable")
        account = self.accounts.for_payments(row["account"])
        if account is None:
            raise ApiError(503, "Payment verification unavailable", "razorpay_not_configured")
        payment_id = body.razorpay_payment_id
        # S-1: the signature is checked in every state, an already-paid order included (signature first)
        if not PAYMENT_ID.match(payment_id) or not checkout_signature_matches(
                account.key_secret.get_secret_value(), row["provider_order_id"], payment_id, body.razorpay_signature):
            security_event("payment_confirm_rejected", reason="bad_signature", order_id=order_id, client_ip=client_ip)
            raise rules.bad_request("Invalid payment signature", "bad_signature")
        return self._status(row, "money")

    # ── POST /api/v1/webhooks/razorpay ──────────────────────────────────────
    def _webhook_accounts(self, body: bytes, signature: str | None) -> list[str]:
        """The shadow comparison only (off by default): accounts whose api.env webhook secret signed this body."""
        return [name for name, secret in self.accounts.webhook_secrets() if signature_matches(secret, body, signature)]

    async def webhook(self, body: bytes, signature: str | None, event_id: str | None,
                      received_at: datetime) -> dict:
        event_id = event_id if isinstance(event_id, str) and _EVENT_ID.match(event_id) else None
        if self.db_shadow:  # compares only: the answer below is unchanged whatever it finds
            await shadow.compare(self.repo, self.alerts, body, signature, self._webhook_accounts(body, signature),
                                 event_id)
        signers = await self.repo.signers(body, signature)  # the database's secrets (0052), never api.env's
        if signers is None:
            security_event("webhook_rejected", reason="webhook_secret_missing")
            raise ApiError(503, "Webhook verification unavailable", "webhook_secret_missing")
        if not signers:
            security_event("webhook_rejected", reason="bad_signature" if signature else "no_signature")
            raise ApiError(401, "Invalid signature", "webhook_bad_signature")
        try:
            payload = webhook_json(body)
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "Malformed payload", "webhook_malformed") from None
        if not isinstance(payload, dict):
            raise ApiError(400, "Malformed payload", "webhook_malformed")
        moderation = await self._capture_hint(payload, signers)
        result = await self.repo.receive(body, signature, event_id, received_at, moderation)
        return self._answer(result)

    async def _capture_hint(self, payload: dict, signers: list[str]) -> dict:
        """For a payment.captured of a known, unpaid V2 order of a signing account: the moderation hint (OD-8: the
        auto-approve and !vaani rules; the database adds the ban hold) and the fetch_payment cross-check. The
        definer re-checks everything against the signed body and the locked row; this can refuse, never grant."""
        if payload.get("event") != "payment.captured":
            return {}
        entity = _payment_entity(payload)
        order_ref, payment_ref = entity.get("order_id"), entity.get("id")
        if not (isinstance(order_ref, str) and ORDER_ID.match(order_ref) and isinstance(payment_ref, str)
                and PAYMENT_ID.match(payment_ref)):
            return {}
        row = await self.repo.by_provider_order(order_ref)
        if row is None or row.get("imported") or row["account"] not in signers or row["payment_status"] == "success":
            return {}
        account = self.accounts.for_payments(row["account"])
        if account is None:
            log.warning("webhook cannot verify payment", extra={"reason": "razorpay_not_configured",
                                                                "account": row["account"]})
            raise ApiError(502, "Payment verification unavailable", "razorpay_not_configured")
        try:
            check = self._mismatch(row, await self.client.fetch_payment(account, payment_ref))
        except RazorpayError as exc:
            if exc.reason != "not_found":  # transient or our credentials: 502 so Razorpay redelivers
                log.warning("razorpay fetch failed", extra={"reason": str(exc), "account": row["account"],
                                                            "order_id": row["order_id"]})
                raise ApiError(502, "Payment verification unavailable", "razorpay_unavailable") from None
            check = "payment_not_found"
        facts = await self.repo.moderation_facts(row["id"])
        hint = moderation_hint(facts, self.repo.vaani_creators) if facts else {}
        return {**hint, **({"app_check": check} if check else {})}

    # ── POST /api/v1/webhooks/stripe (migration 0058) ──────────────────────
    async def stripe_webhook(self, body: bytes, header: str | None, received_at: datetime, defer=None) -> dict:
        """Verified by the database's secrets first (503 / 401 as Razorpay's), then the moderation hint, then the
        receive definer, which re-verifies and binds everything from the signed body."""
        signed = await self.repo.stripe_signers(body, header)
        if signed is None:
            security_event("webhook_rejected", reason="stripe_webhook_secret_missing")
            raise ApiError(503, "Webhook verification unavailable", "webhook_secret_missing")
        if not signed["signers"]:
            security_event("webhook_rejected", reason=f"stripe_{signed['reason'] if header else 'no_signature'}")
            raise ApiError(401, "Invalid signature", "webhook_bad_signature")
        try:
            payload = webhook_json(body)
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "Malformed payload", "webhook_malformed") from None
        if not isinstance(payload, dict):
            raise ApiError(400, "Malformed payload", "webhook_malformed")
        result = await self.repo.stripe_receive(body, header, received_at, await self._stripe_hint(payload))
        answer = self._answer(result)
        # P-2: only a committed paid completion, and only after the response is sent (`defer` is the route's
        # BackgroundTasks.add_task: two Stripe GETs must never hold Stripe's delivery); without `defer`, no signal
        if defer is not None and result.get("result") == "completed" and result.get("donation_id"):
            data = payload.get("data")
            session = data.get("object") if isinstance(data, dict) else None
            pi = session.get("payment_intent") if isinstance(session, dict) else None
            defer(record_card_signal, self, result["donation_id"], pi.get("id") if isinstance(pi, dict) else pi)
        return answer

    async def _stripe_hint(self, payload: dict) -> dict:
        """For a paid completion of a known, unpaid Stripe donation: the moderation hint (OD-8; the database adds the
        ban hold and binds everything else). It can only shape moderation, never complete anything."""
        data = payload.get("data")
        session = data.get("object") if isinstance(data, dict) else None
        if payload.get("type") not in STRIPE_COMPLETIONS or not isinstance(session, dict) \
                or session.get("payment_status") != "paid":
            return {}
        sid = session.get("id")
        row = await self.repo.by_provider_order(sid) if isinstance(sid, str) and SESSION_ID.match(sid) else None
        if row is None or row["payment_provider"] != "stripe" or row["payment_status"] == "success":
            return {}
        facts = await self.repo.moderation_facts(row["id"])
        return moderation_hint(facts, self.repo.vaani_creators) if facts else {}

    @staticmethod
    def _mismatch(row: dict, payment: Payment) -> str | None:
        return rules.payment_mismatch(payment, provider_order_id=row["provider_order_id"], amount=row["amount"],
                                      currency=row["currency"])

    @staticmethod
    def _answer(result: dict) -> dict:
        """The HTTP answer for the receive definer's result, and the security events (ids and codes only)."""
        code = result["result"]
        if code == "no_secret":  # a secret was removed between the two checks: never 401, Razorpay retries
            raise ApiError(503, "Webhook verification unavailable", "webhook_secret_missing")
        if code == "bad_signature":  # e.g. the timestamp went stale, or a secret was retired, between the two checks
            raise ApiError(401, "Invalid signature", "webhook_bad_signature")
        if code == "malformed":
            raise ApiError(400, "Malformed payload", "webhook_malformed")
        outcome, account = result.get("outcome"), result.get("account")
        if outcome == "unknown_order" and result.get("imported"):
            security_event("webhook_rejected", reason="imported_order", order_id=result.get("order_id"),
                           account=account)
        elif outcome in ("account_mismatch", "order_mismatch"):  # order_mismatch: the order_lookup redirect (0056)
            security_event("webhook_rejected", reason=outcome, order_id=result.get("order_id"), account=account)
        elif outcome in rules.MISMATCHES:
            security_event("payment_mismatch", reason=outcome, order_id=result.get("order_id"), account=account)
        if code == "already_paid" and result.get("event_type") == "payment.captured" \
                and result.get("paid_with") != result.get("provider_payment_id"):
            # G3: a second captured payment for one paid donation: nothing changes, logged for investigation (0057:
            # the definer also records the refund alert for it, logged below as payment_without_donation)
            security_event("payment_duplicate_capture", order_id=result.get("order_id"), account=account)
        if result.get("alerted"):
            # the definer recorded the one refund alert for this payment (an order V2 has no donation for, an imported
            # one, or a mismatched capture): money moved and nothing was credited
            security_event("payment_without_donation", order_id=result.get("provider_order_id"), account=account,
                           payment_id=result.get("provider_payment_id"), imported=result.get("imported") is True)
        if result.get("integrity"):
            security_event("payment_integrity_mismatch" if outcome == "integrity_mismatch" else
                           "payment_integrity_event", reason=f"{result.get('event_type')}:{result.get('match_type')}",
                           status=result.get("evidence_status"), order_id=result.get("order_id"), account=account)
        return {"status": code}
