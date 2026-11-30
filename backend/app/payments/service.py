"""Payment use-cases: checkout, status polling, checkout confirmation and the Razorpay webhook.

Every path that can complete a donation (webhook, confirm, poll) ends in PaymentRepository.apply, the one
locked transaction that decides the transition, applies the auto-approve rule, credits the donor total
and (for a webhook) records the event id. A payment only completes a donation after it was fetched from
Razorpay server-side with the account the order was created on, and pays exactly that order's amount in
its currency. Nothing here talks to Pusher, TTS, OBS or the bots: later phases react to the stored state
(payment_status, moderation_status, audio_scheduled_at, mod_notified).

Logs carry reason codes, order ids and account names only: never a key, secret, signature, status token,
the webhook payload or anything about the payer.
"""

import hashlib
import logging
import re
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import psycopg

from app.audio.moderation import is_allowed_donor_name, moderate_for_tts, split_word_blocked
from app.audio.text import decode_html_entities
from app.core.errors import ApiError
from app.payments import integrity, rules, shadow
from app.payments.accounts import HEALTH_TTL_SECONDS, AccountHealth, PaymentAccounts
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
from app.payments.repository import PaymentRepository, WebhookEvent
from app.public import pricing
from app.public.service import PublicService, donations_unavailable
from app.security.audit import security_event
from app.soundboard.library import HypersoundLibrary
from app.storage.r2 import ObjectStore, StorageError

log = logging.getLogger("hyperchat.payments")

ON_HOLD = "Payments for this creator are on hold"
UNAVAILABLE = "Payment provider unavailable. Please try again."
NOT_FOUND = "Order not found"
CONTENT_REFUSED = "This message can't be sent. Please change it and try again."  # never says which word or field
INELIGIBLE = "HC001"  # SQLSTATE of the donations insert trigger (migration 0020): creator not eligible
RATE_RULES = {  # per client IP: (bucket, limit, window seconds)
    "checkout": ("payment:checkout", 10, 60),
    "status": ("payment:status", 60, 60),
    "confirm": ("payment:confirm", 10, 60),
}
POLL_COOLDOWN_SECONDS = 5  # at most one Razorpay lookup per order per 5 s, whoever polls
HANDLED_EVENTS = ("payment.captured", "payment.failed")
# Money may have moved: on an order with no V2 donation these raise a captured_without_donation alert
CAPTURE_EVENTS = ("payment.captured", "payment.authorized")
WEBHOOK_MAX_BYTES = 64 * 1024
_EVENT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")  # \Z: $ would also match before a trailing "\n"


def _not_found() -> ApiError:
    return ApiError(404, NOT_FOUND, "order_not_found")


def _payment_entity(payload: dict) -> dict:
    """payload.payment.entity of a Razorpay payment event, or {}."""
    node = payload
    for key in ("payload", "payment", "entity"):
        node = node.get(key) if isinstance(node, dict) else None
    return node if isinstance(node, dict) else {}


class PaymentService:
    def __init__(self, *, public: PublicService, repo: PaymentRepository, accounts: PaymentAccounts,
                 client: RazorpayClient, health: AccountHealth, library: HypersoundLibrary,
                 store: ObjectStore | None, limiter, alerts, now_ms=None, db_shadow: bool = False) -> None:
        self.public, self.repo, self.accounts, self.client, self.health = public, repo, accounts, client, health
        self.alerts = alerts  # app.alerts.Alerts: captured-without-donation operator alerts
        self.library, self.store, self.limiter = library, store, limiter
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))
        self.db_shadow = db_shadow  # migration 0052 shadow comparison (app.payments.shadow); off by default

    async def check_rate(self, action: str, client_ip: str | None) -> None:
        bucket, limit, window = RATE_RULES[action]
        if not await self.limiter.hit_rate_limit(f"ip:{client_ip}", bucket, limit, window):
            security_event("payment_rejected", reason=f"{action}_rate_limited", client_ip=client_ip)
            raise ApiError(429, "Too many requests. Please try again shortly.", "payment_rate_limited")

    # ── POST /api/v1/public/streamers/{slug}/donations ──────────────────────
    async def checkout(self, slug: str, body: CheckoutRequest) -> dict:
        creator = await self.public.donation_creator(slug)
        try:
            currency = pricing.normalize_currency(body.currency)
        except pricing.UnsupportedCurrency:
            raise rules.bad_request("Unsupported currency", "unsupported_currency") from None
        name = rules.donor_name(body.name)
        # migration 0050: one read of the newest rates prices this whole checkout, and the donation keeps that rate
        rates = await self.public.repo.exchange_rates()
        rate = rates.to_inr[currency]
        amount, amount_inr = rules.checked_amount(body.amount, rate)
        if body.ai_prompt is not None and body.ai_kind is None:
            raise rules.bad_request("An AI prompt needs ai_kind (sfx or music)", "ai_kind_required")
        attached = [k for k, v in (("voice", body.voice_message_url), ("hypersound", body.hypersound_url),
                                   ("media", body.media_url), (f"ai_{body.ai_kind}", body.ai_kind)) if v]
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

        settings = await self.repo.payment_settings(creator["id"])
        account = await self._checkout_account(creator, settings)
        if not settings["order_prefix"]:  # never expected since migration 0049; the payout system could not match it
            security_event("payment_on_hold", reason="order_prefix_missing", streamer_slug=creator["streamer_slug"])
            raise ApiError(503, ON_HOLD, "payments_on_hold")
        order_id = rules.new_order_id(settings["order_prefix"], self._now_ms())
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
        token, token_hash = rules.new_status_token()
        try:
            await self.repo.create_donation({
                "streamer_id": creator["id"], "order_id": order_id, "provider_order_id": order.id,
                "payment_account": account.name, "donor_name": name, "amount": amount, "currency": currency,
                "amount_inr": amount_inr, "message": message, "voice_message_url": attachment.get("voice_message_url"),
                "hypersound_url": attachment.get("hypersound_url"), "media_url": attachment.get("media_url"),
                "media_type": attachment.get("media_type"), "ai_kind": attachment.get("ai_kind"),
                "ai_prompt": attachment.get("ai_prompt"), "ai_seconds": attachment.get("ai_seconds"),
                "status_token_hash": token_hash, "exchange_rate_inr": rate, "exchange_rate_id": rates.id})
        except psycopg.Error as exc:
            if exc.sqlstate != INELIGIBLE:
                raise
            # Became ineligible after the check above (status change, owner transfer): the unpaid order expires.
            security_event("payment_rejected", reason="creator_ineligible", streamer_slug=creator["streamer_slug"])
            raise donations_unavailable() from None
        return {"order_id": order_id, "razorpay_order_id": order.id, "razorpay_key_id": account.key_id,
                "amount": float(amount), "amount_subunits": order.amount, "currency": currency,
                "status_token": token}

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
                          donor: str) -> dict:
        if kind == "text":
            return {}
        if kind.startswith("ai_"):
            return await self._ai_request(creator, kind.removeprefix("ai_"), body.ai_prompt, donor)
        if kind == "hypersound":
            if not creator["hypersound_enabled"]:
                raise ApiError(403, "HyperSounds are not enabled for this creator", "hypersound_disabled")
            sounds = (await self.library.sounds()).sounds
            if body.hypersound_url not in {s.audio_url for s in sounds}:
                raise rules.bad_request(rules.ATTACHMENT_ERRORS["hypersound"], "hypersound_url_invalid")
            return {"hypersound_url": body.hypersound_url}
        if self.store is None:
            raise ApiError(503, "Uploads are not available", "uploads_not_configured")
        url = body.voice_message_url if kind == "voice" else body.media_url
        key = rules.upload_key(url, self.store.public_url(""), creator["streamer_slug"], kind)
        if kind == "media" and not creator["media_upload_enabled"]:
            raise ApiError(403, "Media uploads are not enabled for this creator", "media_disabled")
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

    async def _ai_request(self, creator: dict, ai: str, raw_prompt: str | None, donor: str) -> dict:
        """Migration 0047: the AI sound effect / music request. The creator's switch, the prompt (sanitised like a
        message, 1-500 characters) and, before any order exists, the per-donor hourly limit and one in flight (the
        audio job checks them again, as the race backstop). The length is the creator's, snapshotted on the row."""
        if not creator[f"ai_{ai}_enabled"]:
            raise ApiError(403, rules.AI_DISABLED[ai], f"ai_{ai}_disabled")
        prompt = rules.sanitize(raw_prompt, limit=5000)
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
    def _status(row: dict, payment_status: str | None = None) -> dict:
        return {"order_id": row["order_id"], "payment_status": payment_status or row["payment_status"],
                "amount": float(row["amount"]), "currency": row["currency"]}

    # ── GET /api/v1/public/donations/{order_id}/status ──────────────────────
    async def status(self, order_id: str, token: str | None, client_ip: str | None) -> dict:
        row = await self._donation(order_id, token, client_ip)
        if row["payment_status"] == "success":
            return self._status(row)
        if not await self.limiter.hit_rate_limit(f"order:{order_id}", "payment:poll", 1, POLL_COOLDOWN_SECONDS):
            return self._status(row)  # someone looked at Razorpay for this order less than 5 s ago
        account = self.accounts.for_payments(row["account"])
        if account is None:
            return self._status(row)
        try:
            payments = await self.client.order_payments(account, row["provider_order_id"])
        except RazorpayError as exc:
            log.warning("razorpay poll failed", extra={"reason": str(exc), "account": account.name,
                                                       "order_id": order_id})
            return self._status(row)
        captured = [p for p in payments if p.status == "captured"]
        for payment in captured:
            if self._mismatch(row, payment) is None:
                applied = self._captured(row, await self.repo.apply(row["id"], "captured", payment.id), payment.id)
                return self._status(row, applied.payment_status)
        if captured:  # captured, but not exactly this order's amount/currency
            outcome = self._mismatch(row, captured[0])
            security_event("payment_mismatch", reason=outcome, order_id=order_id, account=account.name)
            return self._status(row, (await self.repo.apply(row["id"], outcome, None)).payment_status)
        return self._status(row)

    @staticmethod
    def _captured(row: dict, applied, payment_id: str | None):
        """G3: a captured payment other than the one stored on an already-paid donation is a second charge for one
        donation. Nothing changes (no credit, same answer), but it is logged for manual investigation. The stored id
        comes from apply's row lock, so a race of two paths with the SAME payment never counts."""
        if applied.result == "already_paid" and payment_id and applied.paid_with != payment_id:
            security_event("payment_duplicate_capture", order_id=row["order_id"], account=row["account"])
        return applied

    @staticmethod
    def _mismatch(row: dict, payment: Payment) -> str | None:
        return rules.payment_mismatch(payment, provider_order_id=row["provider_order_id"], amount=row["amount"],
                                      currency=row["currency"])

    # ── POST /api/v1/public/donations/{order_id}/confirm ────────────────────
    async def confirm(self, order_id: str, token: str | None, body: ConfirmRequest, client_ip: str | None) -> dict:
        row = await self._donation(order_id, token, client_ip)
        account = self.accounts.for_payments(row["account"])
        if account is None:
            raise ApiError(503, "Payment verification unavailable", "razorpay_not_configured")
        payment_id = body.razorpay_payment_id
        # S-1: the signature is checked in every state, an already-paid order included (signature first)
        if not PAYMENT_ID.match(payment_id) or not checkout_signature_matches(
                account.key_secret.get_secret_value(), row["provider_order_id"], payment_id, body.razorpay_signature):
            security_event("payment_confirm_rejected", reason="bad_signature", order_id=order_id, client_ip=client_ip)
            raise rules.bad_request("Invalid payment signature", "bad_signature")
        if row["payment_status"] == "success":
            return self._status(row)  # a valid repeat: no Razorpay call, no write
        try:
            payment = await self.client.fetch_payment(account, payment_id)
        except RazorpayError as exc:
            log.warning("razorpay fetch failed", extra={"reason": str(exc), "account": account.name,
                                                        "order_id": order_id})
            raise ApiError(502, "Could not verify the payment. Please try again.", "razorpay_unavailable") from None
        if payment.order_id == row["provider_order_id"] and payment.status in ("created", "authorized"):
            return self._status(row)  # not captured yet: the page keeps polling
        outcome = "failed" if payment.status == "failed" and payment.order_id == row["provider_order_id"] \
            else (self._mismatch(row, payment) or "captured")
        if outcome in rules.MISMATCHES:
            security_event("payment_mismatch", reason=outcome, order_id=order_id, account=account.name)
        captured_id = payment.id if outcome == "captured" else None
        applied = self._captured(row, await self.repo.apply(row["id"], outcome, captured_id), captured_id)
        return self._status(row, applied.payment_status)

    # ── POST /api/v1/webhooks/razorpay ──────────────────────────────────────
    def _webhook_accounts(self, body: bytes, signature: str | None) -> list[str]:
        """Accounts whose webhook secret signed this body. Every secret is checked (no early exit)."""
        return [name for name, secret in self.accounts.webhook_secrets() if signature_matches(secret, body, signature)]

    async def webhook(self, body: bytes, signature: str | None, event_id: str | None,
                      received_at: datetime) -> dict:
        signed_by = self._webhook_accounts(body, signature)
        if self.db_shadow:  # compares only: the answer below is unchanged whatever it finds
            await shadow.compare(self.repo, self.alerts, body, signature, signed_by,
                                 event_id if isinstance(event_id, str) and _EVENT_ID.match(event_id) else None)
        if not signed_by:
            security_event("webhook_rejected", reason="bad_signature" if signature else "no_signature")
            raise ApiError(401, "Invalid signature", "webhook_bad_signature")
        try:
            payload = webhook_json(body)
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "Malformed payload", "webhook_malformed") from None
        if not isinstance(payload, dict):
            raise ApiError(400, "Malformed payload", "webhook_malformed")
        if not (isinstance(event_id, str) and _EVENT_ID.match(event_id)):
            event_id = "sha256:" + hashlib.sha256(body).hexdigest()  # same body, same id
        if await self.repo.event_seen(event_id):
            return {"status": "duplicate"}
        event_type = payload.get("event") if isinstance(payload.get("event"), str) else "unknown"
        entity = _payment_entity(payload)
        order_ref, payment_ref = entity.get("order_id"), entity.get("id")
        event = WebhookEvent(event_id, event_type[:64], signed_by[0],
                             order_ref if isinstance(order_ref, str) and ORDER_ID.match(order_ref) else None,
                             payment_ref if isinstance(payment_ref, str) and PAYMENT_ID.match(payment_ref) else None,
                             received_at)
        if event_type in integrity.INTEGRITY_EVENTS:  # C1: disputes / provider refunds: evidence only (0029)
            return {"status": await integrity.record(self.repo, event, integrity.parse(event_type, payload), signed_by)}
        if event_type not in HANDLED_EVENTS and event_type not in CAPTURE_EVENTS:
            return await self._record(event, "ignored")
        if event.provider_order_id is None or event.provider_payment_id is None:
            return await self._record(event, "no_order" if event_type in HANDLED_EVENTS else "ignored")
        row = await self.repo.by_provider_order(event.provider_order_id)
        if row is not None and row.get("imported"):
            # NV3-1: an imported legacy order is history, never completed or failed by a webhook (no creator / KYC
            # check, no PAY-15 reversal path for it): recorded as an order V2 does not know, nothing applied
            security_event("webhook_rejected", reason="imported_order", order_id=row["order_id"],
                           account=signed_by[0])
        if row is None or row.get("imported"):
            if event_type in CAPTURE_EVENTS:  # the donor may have been charged: an operator must refund it
                await self._captured_without_donation(event, entity, row)
            return await self._record(event, "unknown_order", row["id"] if row else None)
        if event_type not in HANDLED_EVENTS:  # payment.authorized of a known V2 order: captured follows, as before
            return await self._record(event, "ignored")
        if row["account"] not in signed_by:  # signed only by another account's secret: never trusted here
            security_event("webhook_rejected", reason="account_mismatch", order_id=row["order_id"],
                           account=signed_by[0])
            return await self._record(event, "account_mismatch", row["id"])
        account_name = row["account"]
        event = replace(event, account=account_name)
        if event_type == "payment.failed":
            return self._result(await self.repo.apply(row["id"], "failed", None, event))
        account = self.accounts.for_payments(account_name)
        if account is None:
            log.warning("webhook cannot verify payment", extra={"reason": "razorpay_not_configured",
                                                                "account": account_name})
            raise ApiError(502, "Payment verification unavailable", "razorpay_not_configured")
        try:
            payment = await self.client.fetch_payment(account, event.provider_payment_id)
        except RazorpayError as exc:
            if exc.reason != "not_found":  # transient or our credentials: 502 so Razorpay redelivers
                log.warning("razorpay fetch failed", extra={"reason": str(exc), "account": account_name,
                                                            "order_id": row["order_id"]})
                raise ApiError(502, "Payment verification unavailable", "razorpay_unavailable") from None
            outcome = "payment_not_found"
        else:
            outcome = self._mismatch(row, payment) or "captured"
        if outcome in rules.MISMATCHES:
            security_event("payment_mismatch", reason=outcome, order_id=row["order_id"], account=account_name)
        captured_id = event.provider_payment_id if outcome == "captured" else None
        applied = await self.repo.apply(row["id"], outcome, captured_id, event)
        return self._result(self._captured(row, applied, captured_id))

    async def _captured_without_donation(self, event: WebhookEvent, entity: dict, row: dict | None) -> None:
        """Razorpay captured (auto-capture: also a late-approved UPI / bank payment) or authorized money on an order
        V2 has no donation for: a stale legacy order created before the cutover freeze (same Razorpay account), or
        any unknown order. Nothing is applied; one operator alert per payment id says it must be refunded. Recorded
        BEFORE the event row, so a failure answers 502 and Razorpay redelivers instead of the alert being lost."""
        amount, currency = entity.get("amount"), entity.get("currency")
        try:
            new = await self.alerts.captured_without_donation(
                payment_id=event.provider_payment_id, order_id=event.provider_order_id, account=event.account,
                event_type=event.event_type,
                amount_paise=amount if type(amount) is int and amount >= 0 else None,
                currency=currency if isinstance(currency, str) and re.fullmatch(r"[A-Z]{3}", currency) else None,
                donation_id=row["id"] if row else None)
        except Exception as exc:  # noqa: BLE001 - never lose it: Razorpay retries a 5xx
            log.warning("captured-without-donation alert not recorded", extra={"error": type(exc).__name__})
            raise ApiError(502, "Payment event could not be recorded", "alert_unavailable") from None
        if new:
            security_event("payment_without_donation", order_id=event.provider_order_id, account=event.account,
                           payment_id=event.provider_payment_id, imported=row is not None)

    async def _record(self, event: WebhookEvent, outcome: str, donation_id: str | None = None) -> dict:
        return {"status": outcome if await self.repo.record_event(event, outcome, donation_id) else "duplicate"}

    @staticmethod
    def _result(applied) -> dict:
        return {"status": applied.result}
