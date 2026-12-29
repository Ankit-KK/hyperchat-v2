"""W1 / migration 0076: one donation intent, tracked payment attempts (Stripe and shared-ledger register 2026-12-05).

Every checkout creates a donation intent (public.donation_intents: the routing record, OD-S01-3 a) and its first
attempt; an attempt is a donations row. The database allows at most one open and at most one paid attempt per intent
(P-1). A donor who wants another way to pay calls POST /api/v1/public/donations/{order_id}/attempts:

  open Razorpay attempt, gateway razorpay   the SAME order again (OD-S01-1: Razorpay retries reuse the order)
  open Razorpay attempt, gateway stripe     409 switch_blocked: a Razorpay order cannot be proven closed (V-RZP)
  open Stripe attempt                       provider-level finality first (P-1 amended), then a new attempt:
      1. read the session with the read-only key (OD-S2); if it is open, expire it with the checkout key and read
         it again;
      2. it must be 'expired' with payment_status 'unpaid', and its PaymentIntent absent or 'canceled';
      3. public.payment_attempt_mark_final also requires the SIGNED checkout.session.expired event of that session,
         verified in PostgreSQL (a signed failure event alone is not enough, nor is the API's read alone);
      until the signed event arrives the answer is 409 attempt_closing (try again shortly).
  any attempt paid                          409 already_paid

The checks of PaymentService.recheck run before an open Razorpay order is handed back, before an open Stripe page is
closed, and again before a new order. PaymentService.ready (account and launch switch) runs before that page is closed
and again before the order. A provider that refuses or does not answer when the order is made cannot be known before.

What is relied on, and its status: Stripe documents that an expired Checkout Session can no longer be completed
(https://docs.stripe.com/api/checkout/sessions/expire) and that a canceled PaymentIntent cannot be confirmed. That an
expired session's PaymentIntent is canceled, and the restricted-key scopes, are UNCONFIRMED until the sandbox (W3).

Stripe eligibility (OD-F1, OD-G1) is configuration only: HYPERCHAT_STRIPE_CURRENCY_MINIMUMS lists the currencies Stripe
takes and each one's minimum; nothing is built in, so Stripe takes nothing until it is set (and Stripe stays disabled
until the commercial validation). The card-country risk signal (P-2) is stored on the attempt by
AttemptStore.record_card_country, called by record_card_signal after a signed Stripe completion: recorded only, never a
hold or a refusal.
"""

import hashlib
import hmac
import logging
import re
from decimal import Decimal

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.core.errors import ApiError
from app.payments import rules
from app.payments.stripe import CHARGE_ID, PAYMENT_INTENT, StripeError
from app.security.audit import security_event
from app.stepup.grants import Grant, consume

COUNTRY = re.compile(r"^[A-Z]{2}\Z")
logger = logging.getLogger(__name__)

OPEN_ATTEMPT_SQLSTATE = "HC075"  # donations_intent_guard: an earlier attempt is paid or may still be paid
OPEN_ATTEMPT_INDEX = "donations_one_open_attempt_per_intent"
ATTEMPT_FIELDS = ("donor_name", "amount", "currency", "message", "voice_message_url", "hypersound_url", "media_url",
                  "media_type", "ai_kind", "ai_prompt", "ai_seconds")


def attempt_open() -> ApiError:
    return ApiError(409, "This payment is still open. Finish it, or wait a moment and try again.", "attempt_open")


def ip_hash(pepper: str | None, client_ip: str | None) -> str | None:
    """OD-S01-3 (a): HMAC-SHA256 of the client IP under the configured pepper; the IP itself is never stored."""
    if not pepper or not client_ip:
        return None
    return hmac.new(pepper.encode(), client_ip.encode(), hashlib.sha256).hexdigest()


def stripe_refusal(minimums: dict[str, Decimal], currency: str, amount: Decimal) -> ApiError | None:
    """OD-F1 / OD-G1: Stripe takes a configured currency at or above its configured minimum, nothing else."""
    minimum = minimums.get(currency)
    if minimum is None:  # OD-F1: Settings refuses INR in HYPERCHAT_STRIPE_CURRENCY_MINIMUMS at startup
        return ApiError(400, "This currency isn't available with this payment method.", "stripe_currency")
    if amount < minimum:
        return ApiError(400, f"The minimum for this payment method is {minimum} {currency}.", "stripe_below_minimum")
    return None


class AttemptStore:
    """SQL of the attempt flow (runs as hyperchat_app)."""

    def __init__(self, connection_factory) -> None:
        self._conn = connection_factory

    async def _rows(self, sql: str, params: tuple) -> list[dict]:
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            return await cur.fetchall()

    async def source(self, order_id: str) -> dict | None:
        """The attempt the donor holds (its fields are the next attempt's), with its intent and creator."""
        rows = await self._rows(f"""
            SELECT d.id::text AS id, d.intent_id::text AS intent_id, d.status_token_hash, s.streamer_slug,
                   {', '.join('d.' + f for f in ATTEMPT_FIELDS if f != 'currency')}, d.currency::text AS currency
            FROM public.donations d JOIN public.streamers s ON s.id = d.streamer_id WHERE d.order_id = %s
        """, (order_id,))
        return rows[0] if rows else None

    async def attempts(self, intent_id: str) -> list[dict]:
        """Every attempt of the intent, newest first."""
        return await self._rows("""
            SELECT d.order_id, d.payment_provider, d.payment_status, d.provider_order_id, d.payment_account AS account,
                   d.amount, d.amount_inr, d.currency::text AS currency, d.attempt_finality IS NOT NULL AS final
            FROM public.donations d WHERE d.intent_id = %s ORDER BY d.created_at DESC, d.id DESC
        """, (intent_id,))

    async def mark_final(self, order_id: str, attested: dict) -> str:
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT public.payment_attempt_mark_final(%s, %s)", (order_id, Jsonb(attested)))
            row = await cur.fetchone()
        return row[0] if not isinstance(row, dict) else next(iter(row.values()))

    async def refund_case(self, payment_id: str) -> tuple[dict, dict] | None:
        """(what a passkey approval for this payment binds, where the case stands). The database reads the same values
        itself (0134), so an approval of anything else does not fit. Not known: None, never 0."""
        rows = await self._rows("""
            SELECT account, alert_id::text, captured_paise AS amount_minor, currency, donation_id, order_id, provider,
                   refunded_paise::bigint AS refunded_minor, state, resolved_at, operator_confirmed_at
            FROM public.payment_refund_queue WHERE payment_id = %s ORDER BY alerted_at, alert_id LIMIT 1
        """, (payment_id,))
        if not rows:
            return None
        return rows[0], {k: rows[0].pop(k) for k in ("state", "resolved_at", "operator_confirmed_at")}

    async def confirm_refund(self, payment_id: str, *, reason: str, reference: str, grant: Grant) -> dict:
        """OD-A3 (a): the grant's administrator confirms a queued refund (one append-only payment_refund_confirmations
        row, written only by the definer, 0134)."""
        return await self._approved("confirmed", "SELECT o_result AS result, o_confirmation_id::text AS id, o_created_at "
                                    "AS at, o_actor::text AS actor FROM public.payment_refund_confirm(%s, %s, %s)",
                                    (payment_id, reason, reference), grant)

    async def resolve_capture(self, payment_id: str, *, resolution: str, refund_id: str | None, grant: Grant) -> dict:
        """The grant's administrator marks an open captured-without-donation payment resolved: one append-only alert
        row, written only by the definer (0134)."""
        return await self._approved("resolved", "SELECT o_result AS result, o_resolution_id::text AS id, o_created_at "
                                    "AS at, o_actor::text AS actor FROM public.payment_capture_resolve(%s, %s, %s)",
                                    (payment_id, resolution, refund_id), grant)

    async def _approved(self, done: str, sql: str, params: tuple, grant: Grant) -> dict:
        """The grant and the record commit together; any other result rolls back, which leaves the grant unspent."""
        async with self._conn() as conn, conn.transaction() as tx, conn.cursor(row_factory=dict_row) as cur:
            await consume(cur, grant)
            await cur.execute(sql, params)
            row = await cur.fetchone()
            if row["result"] != done:
                raise psycopg.Rollback(tx)
        return row

    async def refund_queue(self, states: tuple[str, ...] | None, limit: int, offset: int) -> list[dict]:
        """B5: the payment_refund_queue view (0076) for the admin list, oldest alert first; states None = every row.
        A confirmed row stays listed with its state, who confirmed it and the reference until refunded."""
        return await self._rows(f"""
            SELECT alert_id::text, alerted_at, provider, payment_id, order_id, donation_id, captured_paise, currency,
                   state, refunded_paise::bigint AS refunded_paise, evidence_overdue, operator_confirmed_at,
                   operator_confirmed_by::text, refund_reference, operator_reason, resolved_at, resolved_reason,
                   resolved_by, resolved_refund_id, account
            FROM public.payment_refund_queue {"WHERE state = ANY(%s)" if states else ""}
            ORDER BY alerted_at, alert_id LIMIT %s OFFSET %s
        """, (*((list(states),) if states else ()), limit, offset))

    async def record_card_country(self, donation_id: str, country: str) -> dict | None:
        """P-2: the card's issuing country on a Stripe attempt, once (the guard refuses a second value). A signal for
        review only: nothing reads it to hold, refuse or exclude a payment. When recorded: the routing record's
        country (intent_country, for the mismatch signal); None when nothing was recorded."""
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("UPDATE public.donations d SET card_country = %s WHERE d.id = %s "
                              "AND d.card_country IS NULL AND d.payment_provider = 'stripe' "
                              "RETURNING (SELECT i.country FROM public.donation_intents i WHERE i.id = d.intent_id) "
                              "AS intent_country", (country, donation_id))
            return await cur.fetchone()


async def record_card_signal(service, donation_id: str, payment_intent) -> str:
    """P-2 (register 2026-12-05): after a signed Stripe completion, the card's issuing country from the charge, read
    with the read-only key (OD-S2), stored once on the attempt; a country other than the routing record's is logged
    for targeted review (GP-03, GP-26: never a hold, a refusal or a payout exclusion). It runs after the webhook's
    response is sent (the route's BackgroundTasks), so a slow Stripe read never delays it. Best effort: every failure is
    logged by reason and changes nothing; it never touches the webhook's answer. shortcut: a failed read is not
    retried, so that attempt keeps no card country; a later reader (e.g. the monitor) would be the upgrade.
    The outcome (a reason code) is returned for tests and the log."""
    reader = service.stripe_reader
    if reader is None:
        return _signal(donation_id, "no_reader")
    if not isinstance(payment_intent, str) or not PAYMENT_INTENT.match(payment_intent):
        return _signal(donation_id, "payment_intent_missing")
    try:
        intent, _ = await reader.retrieve_raw(f"/payment_intents/{payment_intent}")
        charge_id = intent.get("latest_charge")
        charge_id = charge_id.get("id") if isinstance(charge_id, dict) else charge_id
        if not isinstance(charge_id, str) or not CHARGE_ID.match(charge_id):
            return _signal(donation_id, "charge_missing")
        charge, _ = await reader.retrieve_raw(f"/charges/{charge_id}")
    except StripeError as exc:  # e.g. stripe_auth: a 403, the read-only key has no Charges read (W3 F-1 scope)
        return _signal(donation_id, f"stripe_{exc.reason}")
    except Exception:  # noqa: BLE001 - the payment is already complete; a signal must never surface as an error
        logger.exception("card country not read")
        return _signal(donation_id, "read_failed")
    details = charge.get("payment_method_details")
    card = details.get("card") if isinstance(details, dict) else None
    country = card.get("country") if isinstance(card, dict) else None
    if not isinstance(country, str) or not COUNTRY.match(country):
        return _signal(donation_id, "card_country_missing")
    try:
        row = await service.attempts.record_card_country(donation_id, country)
    except Exception:  # noqa: BLE001 - the payment is already complete; a signal must never surface as an error
        logger.exception("card country not recorded")
        return _signal(donation_id, "record_failed")
    if row is None:
        return "already_recorded"
    if row["intent_country"] is not None and row["intent_country"] != country:  # no routed country: no mismatch
        security_event("payment_card_country_mismatch", donation_id=donation_id, card_country=country,
                       routed_country=row["intent_country"])
        return "mismatch"
    return "recorded"


def _signal(donation_id: str, reason: str) -> str:
    security_event("payment_card_country_unavailable", donation_id=donation_id, reason=reason)
    return reason


async def close_stripe_attempt(service, attempt: dict) -> None:
    """Provider-level finality of an open Stripe attempt (P-1 amended), or ApiError. Never trusts the expire call."""
    reader = service.stripe_reader
    if reader is None or service.stripe is None:
        raise ApiError(503, "This payment method can't be switched right now.", "stripe_not_configured")
    sid = attempt["provider_order_id"]
    try:
        state = await reader.session_state(sid)
        if state.status == "open":
            try:
                await service.stripe.expire_session(sid)
            except StripeError as exc:
                if exc.reason != "rejected":  # rejected: no longer open (completed or expired meanwhile)
                    raise
            state = await reader.session_state(sid)
        if state.status != "expired" or state.payment_status != "unpaid":
            raise attempt_open()
        pi_status = await reader.payment_intent_status(state.payment_intent) if state.payment_intent else None
    except StripeError:
        raise ApiError(502, "Payment provider unavailable. Please try again.", "stripe_unavailable") from None
    if pi_status not in (None, "canceled"):
        raise attempt_open()
    result = await service.attempts.mark_final(attempt["order_id"], {
        "session_id": sid, "session_status": state.status, "payment_status": state.payment_status,
        "payment_intent": state.payment_intent, "payment_intent_status": pi_status})
    if result in ("no_signed_expiry", "not_failed"):  # Stripe's signed expiry has not arrived yet
        raise ApiError(409, "Your previous payment is being closed. Please try again in a moment.", "attempt_closing")
    if result not in ("final", "already_final"):
        raise attempt_open()


async def new_attempt(service, order_id: str, token: str | None, gateway: str, client_ip: str | None) -> dict:
    """POST /api/v1/public/donations/{order_id}/attempts (status token required): see the module doc."""
    await service._donation(order_id, token, client_ip)  # the same 404 as status for a wrong order or token
    src = await service.attempts.source(order_id)
    if src is None or src["intent_id"] is None:
        raise ApiError(409, "This donation can't be paid another way. Please start a new one.", "no_intent")
    attempts = await service.attempts.attempts(src["intent_id"])
    if any(a["payment_status"] == "success" for a in attempts):
        raise ApiError(409, "This donation is already paid.", "already_paid")
    current = next((a for a in attempts if not a["final"]), None)  # at most one (the open-attempt index)
    if current is not None and current["payment_provider"] == "razorpay":
        if gateway != "razorpay":  # P-1: Razorpay to Stripe stays blocked until V-RZP
            raise ApiError(409, "This payment can't be switched to another method.", "switch_blocked")
        account = service.accounts.for_payments(current["account"])
        if account is None:
            raise ApiError(503, "Payments for this creator are on hold", "payments_on_hold")
        await service.recheck(src, current["amount_inr"])  # its own stored amount: this order keeps its rate
        return {"order_id": current["order_id"], "razorpay_order_id": current["provider_order_id"],
                "razorpay_key_id": account.key_id, "amount": float(current["amount"]),
                "amount_subunits": rules.subunits(current["amount"]), "currency": current["currency"],
                "reused": True}  # OD-S01-1: the same order; the donor's status token is unchanged
    if current is not None:
        creator, _ = await service.next_fields(src, gateway, client_ip)  # a refusal must leave the donor's page open
        await service.ready(creator, gateway)
        await close_stripe_attempt(service, current)
    return await service.next_attempt(src, gateway, client_ip)
