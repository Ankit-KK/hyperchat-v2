"""Pure checkout and completion rules (no I/O; unit-tested).

Legacy sources: create-razorpay-order-unified (validation, sanitising, minimums, order ids) and the two
completion paths (razorpay-webhook, check-payment-status-unified), whose auto-approve rules disagreed; this
is the single approved rule: since migration 0046 one require-approval switch per donation mode (owner 2026-11-28).
"""

import hashlib
import hmac
import re
import secrets
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from app.core.errors import ApiError
from app.public import pricing

NAME_MAX = 100
MESSAGE_MAX = 500
# Sanity cap: Rs 5,00,000 per donation (in INR at the fixed rates), Razorpay's default per-payment ceiling.
AMOUNT_CAP_INR = Decimal("500000")
AUDIO_DELAY_SECONDS = 10  # auto-approved donations play 10 s after payment (legacy)
VAANI_CREATORS = frozenset({"ankit", "captain_vaani"})  # legacy default (HYPERCHAT_VAANI_CREATORS overrides)


def is_vaani_celebration(*, slug: str, message: str | None, has_voice: bool, has_hypersound: bool, has_media: bool,
                         creators: frozenset[str]) -> bool:
    """Legacy razorpay-webhook rule (P10-D13): the message is exactly "!vaani" (trimmed, any case), the donation has
    no voice message, hypersound or media, and the creator is one of the configured creators. Such a donation is
    a purely visual celebration: auto-approved whatever the moderation mode, no audio job, never queued."""
    return (slug in creators and (message or "").strip().lower() == "!vaani"
            and not (has_voice or has_hypersound or has_media))
VOICE_DURATION_TOLERANCE_MS = 100  # same slack as the Phase 6 upload check
STATUS_TOKEN = re.compile(r"^[0-9a-f]{64}\Z")  # \Z, not $: "$" also matches before a trailing newline
ORDER_REF = re.compile(r"^[A-Za-z0-9_-]{1,100}\Z")  # our order ids, as path parameters
_ORDER_SUFFIX = "abcdefghijklmnopqrstuvwxyz0123456789"
_CENT = Decimal("0.01")

# Unicode Extended_Pictographic (emoji-data), as legacy /\p{Extended_Pictographic}/u: emoji in donor names are
# read out by TTS and used to abuse alerts. Regional indicators, ZWJ and variation selectors are not in it.
_PICTOGRAPHIC = (
    (0x00A9, 0x00A9), (0x00AE, 0x00AE), (0x203C, 0x203C), (0x2049, 0x2049), (0x2122, 0x2122), (0x2139, 0x2139),
    (0x2194, 0x2199), (0x21A9, 0x21AA), (0x231A, 0x231B), (0x2328, 0x2328), (0x2388, 0x2388), (0x23CF, 0x23CF),
    (0x23E9, 0x23F3), (0x23F8, 0x23FA), (0x24C2, 0x24C2), (0x25AA, 0x25AB), (0x25B6, 0x25B6), (0x25C0, 0x25C0),
    (0x25FB, 0x25FE), (0x2600, 0x2605), (0x2607, 0x2612), (0x2614, 0x2685), (0x2690, 0x2705), (0x2708, 0x2712),
    (0x2714, 0x2714), (0x2716, 0x2716), (0x271D, 0x271D), (0x2721, 0x2721), (0x2728, 0x2728), (0x2733, 0x2734),
    (0x2744, 0x2744), (0x2747, 0x2747), (0x274C, 0x274C), (0x274E, 0x274E), (0x2753, 0x2755), (0x2757, 0x2757),
    (0x2763, 0x2767), (0x2795, 0x2797), (0x27A1, 0x27A1), (0x27B0, 0x27B0), (0x27BF, 0x27BF), (0x2934, 0x2935),
    (0x2B05, 0x2B07), (0x2B1B, 0x2B1C), (0x2B50, 0x2B50), (0x2B55, 0x2B55), (0x3030, 0x3030), (0x303D, 0x303D),
    (0x3297, 0x3297), (0x3299, 0x3299), (0x1F000, 0x1F0FF), (0x1F10D, 0x1F10F), (0x1F12F, 0x1F12F),
    (0x1F16C, 0x1F171), (0x1F17E, 0x1F17F), (0x1F18E, 0x1F18E), (0x1F191, 0x1F19A), (0x1F1AD, 0x1F1E5),
    (0x1F201, 0x1F20F), (0x1F21A, 0x1F21A), (0x1F22F, 0x1F22F), (0x1F232, 0x1F23A), (0x1F23C, 0x1F23F),
    (0x1F249, 0x1F3FA), (0x1F400, 0x1F53D), (0x1F546, 0x1F64F), (0x1F680, 0x1F6FF), (0x1F774, 0x1F77F),
    (0x1F7D5, 0x1F7FF), (0x1F80C, 0x1F80F), (0x1F848, 0x1F84F), (0x1F85A, 0x1F85F), (0x1F888, 0x1F88F),
    (0x1F8AE, 0x1F8FF), (0x1F90C, 0x1F93A), (0x1F93C, 0x1F945), (0x1F947, 0x1FAFF), (0x1FC00, 0x1FFFD),
)

_TAGS = re.compile(r"<[^>]*>")
_SCHEMES = re.compile(r"javascript:|vbscript:|data:", re.IGNORECASE)


def bad_request(error: str, reason: str) -> ApiError:
    return ApiError(400, error, reason)


# ── donor name and message ──────────────────────────────────────────────────

def has_pictograph(text: str) -> bool:
    for ch in text:
        cp = ord(ch)
        if cp >= 0xA9 and any(lo <= cp <= hi for lo, hi in _PICTOGRAPHIC):
            return True
    return False


def sanitize(text: str | None, limit: int = MESSAGE_MAX) -> str | None:
    """Legacy sanitizeInput, unchanged so stored text keeps the form every consumer expects: strip HTML tags
    and javascript:/vbscript:/data: schemes, entity-encode & < > " ', trim, cut to `limit` characters."""
    if not text:
        return None
    clean = _SCHEMES.sub("", _TAGS.sub("", text))
    clean = (clean.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
             .replace("'", "&#x27;").strip())
    return clean[:limit] or None


def donor_name(raw: str) -> str:
    if not raw or not raw.strip():
        raise bad_request("Name is required", "name_required")
    if has_pictograph(raw):
        raise bad_request("Name cannot contain emojis", "name_emoji")
    name = sanitize(raw, NAME_MAX)
    if not name:
        raise bad_request("Invalid name provided", "name_invalid")
    return name


# ── amounts ─────────────────────────────────────────────────────────────────

def to_inr(amount: Decimal, rate: Decimal) -> Decimal:
    """amount x the INR rate snapshotted on the donation, rounded half up: the 0050 CHECK's round(amount x rate, 2)."""
    return (amount * rate).quantize(_CENT, ROUND_HALF_UP)


def subunits(amount: Decimal) -> int:
    """Razorpay amounts are integers in the smallest unit; all 8 supported currencies have 2 decimals."""
    return int((amount * 100).to_integral_exact())


def checked_amount(value: Decimal, rate: Decimal) -> tuple[Decimal, Decimal]:
    """(amount with 2 decimals, amount in INR at `rate`, the INR per unit checkout snapshots). Positive, at most 2
    decimal places, below the cap."""
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise bad_request("Valid amount is required", "amount_invalid")
    if value > AMOUNT_CAP_INR * 1000:
        raise bad_request("Amount is too large", "amount_too_large")
    try:
        amount = value.quantize(_CENT)
    except InvalidOperation:
        raise bad_request("Valid amount is required", "amount_invalid") from None
    if amount != value:
        raise bad_request("Amount can have at most 2 decimal places", "amount_precision")
    inr = to_inr(amount, rate)
    if inr > AMOUNT_CAP_INR:
        raise bad_request("Amount is too large", "amount_too_large")
    return amount, inr


def _display(value: float) -> str:
    return f"{value:g}"


MINIMUM_ERRORS = {
    "hypersound": ("min_hypersound", "HyperSounds require minimum {currency} {minimum}"),
    "voice": ("min_voice", "Voice messages require minimum {currency} {minimum}"),
    "media": ("min_media", "Media messages require minimum {currency} {minimum}"),
    "text": ("min_text", "Text messages require minimum {currency} {minimum}"),
    "ai_sfx": ("min_ai_sfx", "AI sound effects require minimum {currency} {minimum}"),
    "ai_music": ("min_ai_music", "AI music requires minimum {currency} {minimum}"),
}


def check_minimum(creator: dict, kind: str, amount: Decimal, currency: str, rates) -> None:
    """The minimum the donation page shows (Phase 4 pricing, in the donor's currency, at the same rates) for this
    kind."""
    key, message = MINIMUM_ERRORS[kind]
    minimum = pricing.minimums(creator, currency, rates)[key]
    if amount < Decimal(str(minimum)):
        raise bad_request(message.format(currency=currency, minimum=_display(minimum)), "below_minimum")


def message_char_limit(raw_tiers, amount_inr: Decimal) -> int | None:
    """Legacy: the highest message_char_tiers entry (INR) the amount reaches; None when no tier applies."""
    if not isinstance(raw_tiers, list):
        return None
    tiers = []
    for tier in raw_tiers:
        if not isinstance(tier, dict):
            continue
        minimum, chars = tier.get("min_amount"), tier.get("max_chars")
        if (isinstance(minimum, bool) or not isinstance(minimum, (int, float)) or isinstance(chars, bool)
                or not isinstance(chars, int)):
            continue
        tiers.append((Decimal(str(minimum)), chars))
    for minimum, chars in sorted(tiers, key=lambda t: t[0], reverse=True):
        if amount_inr >= minimum:
            return chars
    return None


def voice_max_seconds(own: list[tuple], platform: list[tuple], amount_inr: Decimal) -> float:
    """Legacy getVoiceMaxDuration: the highest tier the amount reaches, else the lowest tier."""
    source = own or platform or pricing.FALLBACK_VOICE_TIERS_INR
    tiers = sorted(((Decimal(str(a)), float(s)) for a, s in source), key=lambda t: t[0], reverse=True)
    for minimum, seconds in tiers:
        if amount_inr >= minimum:
            return seconds
    return tiers[-1][1]


# ── attachments (Phase 6 uploads, platform hypersounds) ─────────────────────

ATTACHMENT_ERRORS = {"voice": "Invalid voice message", "media": "Invalid media", "hypersound": "Invalid HyperSound"}


def upload_key(url: str, public_base: str, slug: str, kind: str) -> str:
    """The R2 key behind a donor upload URL, only if it is exactly a URL this API issued for THIS creator:
    <public base>/voice-messages/<slug>_<ms>_<hex>.webm or <public base>/donation-media/<slug>_<ms>_<hex>.<ext>.
    Other hosts, other creators, query strings, fragments and encoded or relative paths never match."""
    error = bad_request(ATTACHMENT_ERRORS[kind], f"{kind}_url_invalid")
    prefix = public_base.rstrip("/") + "/"
    if not isinstance(url, str) or not url.startswith(prefix):
        raise error
    key = url[len(prefix):]
    s = re.escape(slug)
    pattern = (rf"voice-messages/{s}_\d{{13}}_[0-9a-f]{{32}}\.webm" if kind == "voice"
               else rf"donation-media/{s}_\d{{13}}_[0-9a-f]{{32}}\.(?:jpg|png|webp|gif)")
    if not re.fullmatch(pattern, key):
        raise error
    return key


# The cleanup deletes an unreferenced donor upload once it is 24 hours old (app.maintenance). Checkout stops naming one
# an hour earlier, so a donation is never created for a file a running sweep may be deleting.
UPLOAD_ATTACH_MAX_AGE_MS = 23 * 3600 * 1000
_UPLOAD_TIME = re.compile(r"_([0-9]{13})_[0-9a-f]{32}\.[a-z]+\Z")


def check_upload_age(key_or_url: str, now_ms: int, kind: str) -> None:
    """400 when the upload's server-issued time is too old (or missing: fail closed)."""
    m = _UPLOAD_TIME.search(key_or_url)
    if m is None or now_ms - int(m.group(1)) > UPLOAD_ATTACH_MAX_AGE_MS:
        raise bad_request("This upload has expired. Please upload the file again.", f"{kind}_expired")


def media_type(key: str) -> str:
    """Server-side media type of an uploaded image (Phase 6 values): "gif" or "image"."""
    return "gif" if key.endswith(".gif") else "image"


# ── order ids and status tokens ─────────────────────────────────────────────

def new_order_id(prefix: str, now_ms: int) -> str:
    """Legacy format <creator order prefix><epoch ms>_<8 random [a-z0-9]>. The prefix is how the payout system attributes
    the payment to its creator (migration 0049 gives every creator one): there is no "<slug>_" fallback any more."""
    if not prefix:
        raise ValueError("order_prefix_missing")
    suffix = "".join(secrets.choice(_ORDER_SUFFIX) for _ in range(8))
    return f"{prefix}{now_ms}_{suffix}"


def receipt(order_id: str) -> str:
    return order_id[:40]  # Razorpay receipts are at most 40 characters


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_status_token() -> tuple[str, str]:
    """(token for the donor, SHA-256 hex stored in donations.status_token_hash). 32 random bytes as legacy."""
    token = secrets.token_hex(32)
    return token, token_hash(token)


def status_token_matches(stored_hash: str | None, presented: str | None) -> bool:
    """Rows without a hash (legacy) never match (D4). Compared in constant time."""
    if not stored_hash or not isinstance(presented, str) or not STATUS_TOKEN.match(presented):
        return False
    return hmac.compare_digest(token_hash(presented), stored_hash)


# ── completion ──────────────────────────────────────────────────────────────

# Donor-facing payment states (migration 0053, register §F, owner 2026-11-29). Only the signed webhook or the audited
# recovery marks a donation paid, so the copy claims only what the system knows: never a refund, a timeline or "not
# charged", and a new payment is offered only when Razorpay definitely lists no captured or authorized payment.
DONOR_COPY = {
    "pending": "Waiting for your payment to start.",
    "processing": "We're confirming your payment with Razorpay. Please don't pay again.",
    "delayed": "Confirmation is taking longer than usual. Please don't pay again. We'll keep checking.",
    "recovery": "Our team is checking this payment with Razorpay. Please don't pay again yet. We'll update the status "
                "once verification is complete.",
    "uncertain": "We can't check this payment right now. Please don't pay again yet. This page will update; you can "
                 "also contact support with reference {reference}.",
    "unsuccessful": "We couldn't confirm this payment. If your account was charged, please check its status or "
                    "contact support before trying again.",
    "confirmed": "Payment confirmed. Thank you!",
    "confirmed_sent": "Payment confirmed. Thank you! Your message has been sent to the creator.",
    "confirmed_waiting": "Payment confirmed. Thank you! Your message is waiting for the creator's approval.",
}
DELAYED_AFTER_SECONDS, RECOVERY_AFTER_SECONDS = 120, 900  # §F: delayed after 2 min, recovery once overdue (15 min)


def donor_state(payment_status: str, seen: str | None, age_seconds: float) -> str:
    """The §F state. seen: what an authoritative Razorpay lookup of the order listed just now: "money" (a captured or
    authorized payment, or a valid checkout signature), "none" (no such payment), "error" (the lookup failed), or None
    (no lookup this time)."""
    if payment_status == "success":
        return "confirmed"
    if seen == "money":
        return ("recovery" if age_seconds >= RECOVERY_AFTER_SECONDS
                else "delayed" if age_seconds >= DELAYED_AFTER_SECONDS else "processing")
    if seen == "none":
        return "unsuccessful" if payment_status == "failed" else "pending"
    if seen is None and payment_status == "pending":
        return "pending"  # continuing in Razorpay pays this same order, which Razorpay never captures twice
    return "uncertain"  # a lookup failed, or a failed donation not checked this time: never "unsuccessful" unseen


def donor_view(state: str, moderation_status: str | None, reference: str | None) -> dict:
    """state, the donor copy and whether a NEW payment may be offered (only "unsuccessful": Razorpay lists nothing)."""
    key = state
    if state == "confirmed":
        key = {"approved": "confirmed_sent", "auto_approved": "confirmed_sent",
               "pending": "confirmed_waiting"}.get(moderation_status, "confirmed")
    return {"state": state, "message": DONOR_COPY[key].format(reference=reference or "-"),
            "can_retry": state == "unsuccessful"}


# Verified mismatches between Razorpay's payment and our order: the donation is treated as failed (legacy).
MISMATCHES = ("amount_mismatch", "currency_mismatch", "payment_mismatch", "payment_not_found")


def payment_mismatch(payment, *, provider_order_id: str | None, amount: Decimal, currency: str) -> str | None:
    """Why a captured payment fetched from Razorpay does not pay exactly this order, or None. Exact match:
    our order was created for exactly subunits(amount) in `currency`."""
    if payment.order_id != provider_order_id or payment.status != "captured":
        return "payment_mismatch"
    if payment.currency != currency:
        return "currency_mismatch"
    if payment.amount != subunits(amount):
        return "amount_mismatch"
    return None


# The donation modes with a require-approval switch (streamers.<mode>_approval_required, migration 0046). A HyperSound
# has none: it is always auto-approved. Room for later modes (e.g. sound effects, music): add the column and the mode.
MODERATED_MODES = ("text", "voice", "media")
MESSAGE_MODES = frozenset({"text"})  # owner 2026-11-28: every other mode carries only the donor's name
# Migration 0047 (owner 2026-11-29): the AI kinds inside the HyperSound option. The donor gives a prompt (its own column,
# never a message); always auto-approved like a HyperSound (the prompt is moderated before generation). Limits per
# donor per creator per hour, one in flight (legacy !sfx / !testmusic): checked at checkout and again by the audio job.
AI_KINDS = ("sfx", "music")
AI_PROMPT_MAX = 500
AI_HOURLY_LIMITS = {"sfx": 10, "music": 5}
AI_WINDOW_MINUTES = 60
AI_DISABLED = {"sfx": "AI sound effects are not enabled for this creator",
               "music": "AI music is not enabled for this creator"}


def auto_approves(*, has_hypersound: bool, has_voice: bool, has_media: bool, text_approval_required: bool,
                  voice_approval_required: bool, media_approval_required: bool) -> bool:
    """The single auto-approve rule applied when a payment completes (migration 0046, owner 2026-11-28).

    A HyperSound is always auto-approved. Every other donation follows its own mode's switch (False approves,
    anything else waits for a moderator): a voice message voice_approval_required, image/GIF media
    media_approval_required, a text message (or a plain donation) text_approval_required. Only a text donation
    carries a message (checkout refuses one on the other modes; the donations CHECK of 0046 too), so no unmoderated
    text rides on an auto-approved mode. An imported (legacy) order never completes in V2 (NV3-1: the webhook records
    it as unknown_order).
    """
    if has_hypersound:
        return True
    required = (voice_approval_required if has_voice else media_approval_required if has_media
                else text_approval_required)
    return required is False
