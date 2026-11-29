"""Donation minimums (E2). Pure functions; no I/O.

Same rules as the legacy get-streamer-pricing (decision D4): effective minimum = max(platform floor,
creator minimum), converted with the exchange rates the caller read (app.public.exchange_rates: the newest stored ECB
rates since migration 0050, else the built-in table below) and rounded "nicely" for display. The rates are a required
argument everywhere, so no caller can price with the built-in table by accident.
Voice tiers: active creator tiers, else active platform tiers, else the built-in fallback.
Unlike legacy, unsupported currencies are rejected instead of silently priced as INR.

Checkout (Phase 7) enforces exactly these minimums. The text floor is Rs 40 (Phase 7 decision D3): legacy
showed 20 here but charged 40 at checkout; every creator's own minimum was already >= 40.
"""

import math
from collections.abc import Mapping
from decimal import Decimal

# ai_sfx / ai_music: the AI kinds inside HyperSound (migration 0047, owner 2026-11-29); the creator's own minimum
# is never below them (the streamers CHECKs too)
PLATFORM_FLOORS_INR = {"text": 40, "tts": 40, "voice": 0, "hypersound": 30, "media": 0, "ai_sfx": 50, "ai_music": 150}
# The supported currencies, and the first-boot rates until the worker's first successful fetch (migration 0050)
EXCHANGE_RATES_TO_INR: dict[str, float] = {
    "INR": 1, "USD": 89, "EUR": 94, "GBP": 113, "AED": 24, "AUD": 57, "CAD": 64, "PHP": 1.5,
}
INR_ONLY = {"INR": Decimal(1)}  # for INR-only conversions (an INR amount stays INR at any rates)
FALLBACK_VOICE_TIERS_INR = [(0, 8), (150, 12), (300, 15)]


class UnsupportedCurrency(ValueError):
    pass


def normalize_currency(value: str | None) -> str:
    currency = (value or "INR").strip().upper()
    if currency not in EXCHANGE_RATES_TO_INR:
        raise UnsupportedCurrency(currency)
    return currency


def round_nice(value: float, currency: str) -> float:
    if currency == "INR":
        return float(math.ceil(value / 10) * 10)
    if currency == "AED":
        return float(math.ceil(value))
    return math.ceil(value * 2) / 2


def convert(amount_inr: float, currency: str, rates: Mapping[str, Decimal]) -> float:
    return round_nice(amount_inr / float(rates[currency]), currency)


def _num(value) -> float:
    if value is None:
        return 0.0
    return float(value) if isinstance(value, (int, float, Decimal)) else 0.0


def minimums(streamer: dict, currency: str, rates: Mapping[str, Decimal]) -> dict[str, float]:
    effective = {
        "text": max(PLATFORM_FLOORS_INR["text"], _num(streamer["min_text_amount_inr"])),
        "tts": max(PLATFORM_FLOORS_INR["tts"], _num(streamer["min_tts_amount_inr"])),
        "voice": max(PLATFORM_FLOORS_INR["voice"], _num(streamer["min_voice_amount_inr"])),
        "hypersound": max(PLATFORM_FLOORS_INR["hypersound"], _num(streamer["min_hypersound_amount_inr"])),
        "media": max(PLATFORM_FLOORS_INR["media"], _num(streamer["media_min_amount"])),
        "ai_sfx": max(PLATFORM_FLOORS_INR["ai_sfx"], _num(streamer.get("ai_sfx_min_amount_inr"))),
        "ai_music": max(PLATFORM_FLOORS_INR["ai_music"], _num(streamer.get("ai_music_min_amount_inr"))),
    }
    return {f"min_{k}": convert(v, currency, rates) for k, v in effective.items()}


def message_char_tiers(raw, currency: str, rates: Mapping[str, Decimal]) -> list[dict] | None:
    """Convert the creator's {min_amount (INR), max_chars} tiers; malformed entries are skipped."""
    if not isinstance(raw, list):
        return None
    tiers = []
    for tier in raw:
        if not isinstance(tier, dict):
            continue
        amount, chars = tier.get("min_amount"), tier.get("max_chars")
        if isinstance(amount, bool) or not isinstance(amount, (int, float)) or isinstance(chars, bool) \
                or not isinstance(chars, int):
            continue
        tiers.append({"min_amount": convert(float(amount), currency, rates), "max_chars": chars})
    return tiers


def voice_tiers(streamer_tiers: list[tuple], platform_tiers: list[tuple], currency: str,
                rates: Mapping[str, Decimal]) -> list[dict]:
    source = streamer_tiers or platform_tiers or FALLBACK_VOICE_TIERS_INR
    return [{"min_amount": convert(float(amount), currency, rates), "max_duration_seconds": int(seconds)}
            for amount, seconds in source]
