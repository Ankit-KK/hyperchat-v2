"""Structured security events on the `hyperchat.security` logger.

Only log-safe fields are accepted: never tokens, signatures, nonces, secrets, keys or emails. Unknown names are dropped.
A name in _CHECKED also needs a value of its own shape; a refused value is dropped and its NAME goes to refused_fields.
docs/backup-recovery.md relies on these events after a restore (tests/security/test_audit_fields.py keeps them in step).
"""

import logging
import re

log = logging.getLogger("hyperchat.security")

# Field names that may be attached to a security event. Anything else is dropped.
_ALLOWED_FIELDS = frozenset({
    "reason", "status", "path", "method", "request_id", "client_ip", "user_id",
    "streamer_id", "streamer_slug", "partner_slug", "mechanism", "target_user_id", "invite_id", "count",
    "order_id", "account",  # payments: our order id and the Razorpay account NAME (never a key)
    "previous_user_id",  # D13: the creator's owner before a transfer (an id)
    "signup_id",  # 0051: the application a confirmation link belongs to (an id, never the address)
    "donation_id", "card_country", "routed_country",  # P-2: the card-country review signal (an id, two ISO codes)
})


def _text(pattern: str):
    compiled = re.compile(pattern)
    return lambda v: isinstance(v, str) and compiled.fullmatch(v) is not None


def _codes(*values: str):
    return lambda v: isinstance(v, str) and v in values


def _number(v) -> bool:  # at most 8 digits: never a bank account, card or phone number
    return type(v) is int and 0 <= v < 100_000_000


# Every code is listed: a pattern for "a short word" would let a name through.
_CHECKED = {
    **dict.fromkeys(("affiliation_id", "agency_account_id", "agency_id", "application_id", "case_id", "invitation_id",
                     "invoice_id", "rate_id", "threshold_id",
                     "termination_request_id", "report_id"), _text(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")),
    **dict.fromkeys(("batch_id", "delivery", "rows"), _number),
    "payment_id": _text(r"(pay|pi)_[A-Za-z0-9]{1,64}"),  # no second underscore: a Stripe client secret has one
    "sha256": _text(r"[0-9a-f]{64}"),  # an invite token has this shape too: the test pins which events may pass it
    "imported": lambda v: isinstance(v, bool),
    "enabled": lambda v: isinstance(v, bool),  # 0156: the settlement sync switch
    "action": _codes("review", "approve", "reject", "invalidate"),  # an agency invoice decision
    "step": _codes("imposed", "changed", "released"),  # a creator reserve (0150)
    "decision": _codes("same_person", "different_people"),  # an identity match (0082)
    "provider": _codes("razorpay", "stripe", "all"),
    "result": _codes("exported", "redelivered", "set", "kept", "not_unconfirmed"),  # payout export; agency link (0078)
    "agency_redemption": _codes("none", "not_confirmed", "not_named", "bad_token", "agency_not_active",
                                "bad_application", "email_mismatch", "refused", "needs_admin_review",
                                "pending_identity"),  # 0078, 0064
}


def security_event(event: str, *, level: int = logging.WARNING, **fields) -> None:
    fields = {k: v for k, v in fields.items() if v is not None}
    safe = {k: v for k, v in fields.items() if k in _ALLOWED_FIELDS or (k in _CHECKED and _CHECKED[k](v))}
    refused = sorted(k for k in fields if k in _CHECKED and k not in safe)
    if refused:
        safe["refused_fields"] = refused  # names only, all from _CHECKED
    log.log(level, event, extra={"security_event": event, **safe})
