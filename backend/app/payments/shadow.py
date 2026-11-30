"""Payment authenticity P3: the shadow comparison (migration 0052; design rev2 §6 "Cutover out of api.env", step 1).

OFF by default (HYPERCHAT_PAYMENT_DB_SHADOW_ENABLED). When it is on, each webhook is also checked by the database:
* public.razorpay_webhook_signer(raw, signature), compared as a set with the accounts whose api.env secret signed it;
* public.razorpay_integrity_parse(raw), compared field by field with integrity.parse (None and NULL included).
Any difference is one security event plus one payment_shadow_divergence operator alert (reason codes and the event
id only: never the body, a secret or donor data). A body api.env does not sign is only run through the signer, and
alerts only when the database would accept it. The webhook's answer is always today's env-secret path: the shadow
can neither accept nor refuse a webhook, and any error inside it is logged and swallowed.
A signed body nested deeper than razorpay.MAX_DEPTH (512) is refused by the route (400) and reported here as a
parser divergence (the SQL parser has no depth rule of its own); Razorpay never sends one.
"""

import logging

from app.payments import integrity
from app.payments.razorpay import webhook_json
from app.security.audit import security_event

log = logging.getLogger("hyperchat.payments")

FIELDS = ("kind", "event_type", "provider_ref", "payment_id", "order_id", "phase", "status", "amount_paise",
          "currency", "amount_deducted_paise", "reason_code", "respond_by", "provider_event_at", "complete",
          "payment_amount_refunded_paise")


def python_evidence(body: bytes) -> dict | None:
    """integrity.parse over the body exactly as the webhook route reads it, in razorpay_integrity_parse's shape
    (times as epoch seconds), or None (malformed, not an integrity event, unusable reference)."""
    try:
        payload = webhook_json(body)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    event_type = payload.get("event") if isinstance(payload.get("event"), str) else "unknown"
    evidence = integrity.parse(event_type, payload)
    if evidence is None:
        return None
    out = {f: getattr(evidence, f) for f in FIELDS}
    for f in ("respond_by", "provider_event_at"):
        out[f] = int(out[f].timestamp()) if out[f] is not None else None
    return out


def divergences(env_signers: list[str], db_signers: list[str] | None, py: dict | None, db: dict | None) -> list[str]:
    """Reason codes of every difference ([] = the database agrees)."""
    out = []
    if db_signers is None:
        out.append("signer_not_configured")
    elif set(db_signers) != set(env_signers):
        out.append("signer_mismatch")
    if (py is None) != (db is None):
        out.append("parse_presence")
    elif py is not None:
        out += [f"parse_field_{f}" for f in FIELDS if py.get(f) != db.get(f) or type(py.get(f)) is not type(db.get(f))]
    return out


async def compare(repo, alerts, body: bytes, signature: str | None, env_signers: list[str],
                  event_id: str | None) -> list[str]:
    """Run the shadow for one webhook; returns the reasons found (logged and alerted). Never raises.
    A body no api.env secret signs (anyone can send one) is only run through the signer, and only the database
    accepting it is a divergence: an unsigned caller can cause neither a parser run nor any other alert."""
    try:
        signed = bool(env_signers)
        db_signers, db_parsed = await repo.db_shadow(body, signature, parse=signed)
        if signed:
            reasons = divergences(env_signers, db_signers, python_evidence(body), db_parsed)
        else:
            reasons = ["signer_mismatch"] if db_signers else []
        if reasons:
            security_event("payment_shadow_divergence", reason=",".join(reasons)[:200])
            await alerts.record(kind="payment_shadow_divergence", source="payments", code=reasons[0],
                                reasons=",".join(reasons), event_id=event_id)
        return reasons
    except Exception as exc:  # noqa: BLE001 - the shadow never changes the webhook's answer
        log.warning("payment shadow comparison failed", extra={"error": type(exc).__name__})
        return ["shadow_error"]
