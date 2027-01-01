"""Canonical step-up actions: the exact bytes a passkey signs (docs/admin-stepup.md).

A WebAuthn challenge here is not a random number: it is SHA-256 over a domain separator and the canonical JSON of
the action being approved, so the authenticator's signature covers WHO (administrator), WHERE (a hash of the
session id), WHAT (action, target, the exact parameters) and WHEN (expiry). The browser recomputes the challenge
from the canonical text it is shown and refuses to sign when it differs from the action the administrator asked
for; the database recomputes it too (migration 0025) before a challenge row can exist.

Canonical JSON (the frontend must reproduce it byte for byte; tests/stepup/canonical_vectors.json):
  * objects only with keys of [a-z0-9_], at most 32 characters; keys sorted (ASCII order); no whitespace;
  * strings without control characters (< U+0020) or unpaired surrogates, written as UTF-8, escaping only '"' and
    '\\'; at most 512 characters;
  * integers within +/- (2**53 - 1) (safe in JavaScript); no floats, no NaN; booleans and null as JSON;
  * nesting at most 4 deep.
"""

import base64
import hashlib
import json
import re
import secrets
import time
import uuid
from dataclasses import dataclass

VERSION = 1
DOMAIN = b"hyperchat-stepup-v1\n"
SAFE_INT = 2**53 - 1
GRANT_TTL = 120  # seconds a grant lives (the database caps it at 2 minutes)
CHALLENGE_TTL = 180  # seconds a challenge lives (the database caps it at 5 minutes)
SESSION_ASSURANCE_TTL = 12 * 3600

# purpose per action; S2/S3 bind each action to its route and its database write.
ACTIONS = {
    "session.aal2": "session",
    "mfa.register": "register",
    "creator.activate": "action",
    "creator.reactivate": "action",
    "creator.create": "action",
    "creator.owner.assign": "action",
    "creator.owner.transfer": "action",
    "application.approve": "action",
    "application.invite": "action",
    "admin.invite": "action",
    "admin.user.change": "action",
    "admin.user.email": "action",
    "partner_key.create": "action",
    "mfa.credential.revoke": "action",
    # SEC-A (migration 0037 adds them to the action CHECK and anchors their writes)
    "creator.soundboard": "action",
    "application.reopen": "action",
    # migration 0041: an administrator lifts a payout hold (owner decision 2026-11-27, option C)
    "kyc.payout_hold.clear": "action",
    # Partner Program (migration 0062): approving an agency application creates the agency
    "agency.application.approve": "action",
    # Partner Program (migration 0063): the agency owner's invitation
    "agency.owner.invite": "action",
    # Partner Program (migration 0064): an admin clears an ambiguous existing-creator match
    "agency.affiliation.clear": "action",
    # Shared ledger (migration 0067, L-FEE-1): an admin sets a creator's platform fee rate (prospective, audited)
    "creator.fee_rate.set": "action",
    # Partner Program (migration "agency commission rates"): an admin sets an affiliation's negotiated rate
    "agency.commission.set": "action",
    # Partner Program (migration 0070): an admin ends one partnership, or closes an agency as a whole
    "agency.affiliation.terminate": "action",
    "agency.close": "action",
    # Partner Program (migration 0074): an admin sets an agency's invoice threshold, or decides on an invoice
    "agency.invoice_threshold.set": "action",
    "agency.invoice.decide": "action",
    # Partner Program (migration 0080): an admin suspends or reinstates an agency (OD-P4)
    "agency.suspend": "action",
    "agency.reinstate": "action",
    # migration 0113: an admin releases commission held because a partnership ended normally (no money moves)
    "agency.commission.release": "action",
    # Partner Program 11.16 (migration 0120): an administrator refuses a request to end a partnership (approving one is
    # agency.affiliation.terminate, the termination itself)
    "agency.termination_request.refuse": "action",
    # migration 0082: the named reviewer resolves a PAN identity match case (owner 2026-12-08)
    "kyc.identity_match.resolve": "action",
    # Payout path (migration 0090): shadow payout batches; the definer takes the actor from the claimed grant
    "payout.batch.approve": "action",
    "payout.batch.reject": "action",
    "payout.manifest.export": "action",
    # migrations 0094 and 0124: the recorded owner imports a gateway settlement report, or records or withdraws a bank
    # receipt, as shadow evidence (no money moves). A transfer's record is refused by the database until gate P-14
    "ledger.settlement.import": "action",
    "ledger.settlement.receipt": "action",
    "ledger.settlement.transfer": "action",
    # migration 0150: the recorded owner sets, changes or releases a creator's reserve, records an adjustment, or confirms
    # the reserves and adjustments of this database after a restore
    "ledger.creator.reserve": "action",
    "ledger.creator.adjustment": "action",
    "ledger.payout.restore_confirm": "action",
    "payout.batch.export": "action",  # 0097: the neutral CSV export of a manifested batch
    # migration 0099 (A5): an admin asks for a read-only settlement sync now (the sync unit runs it; no money moves)
    "ledger.settlement.sync": "action",
    # Partner Program G7 (migration 0104): an admin records or revokes an agency's verification, or activates a
    # partnership
    "agency.verification.record": "action",
    "agency.affiliation.activate": "action",
    # Partner Program item 12 (migration 0106): an admin records an agency invoice's payment, or voids it
    "agency.invoice.pay": "action",
    "agency.invoice.payment.void": "action",
    "agency.invoice.payment.correct": "action",
    # migration 0108: an admin marks an agency real or test (public statistics only; no money moves)
    "agency.classify": "action",
    # migration 0110: an admin marks a list of creators real or test (public statistics only; no money moves)
    "creator.classify": "action",
    # migration 0136: an admin rejects a creator's or an agency's application, or renames a creator; needed in
    # draft too
    "application.reject": "action",
    "agency.application.reject": "action",
    "creator.rename": "action",
    # migration 0134 (Q-111): an administrator confirms a queued refund, or resolves a captured payment (no money moves)
    "payment.refund.confirm": "action",
    "payment.capture.resolve": "action",
    # migration 0151 (Q-13): the owner corrects a financial report (a new version; nothing is rewritten)
    "report.correct": "action",
    # migration 0157 (Q92-G5): the owner records a refund or dispute whose signed event cannot be delivered again
    "payment.reversal.record": "action",
    "provider.case.report": "action",  # 9159
    "provider.case.answer": "action",
    # migration 0156: the owner switches a provider's settlement sync on or off (owner only; nothing is contacted here)
    "ledger.settlement.sync.switch": "action",
}
_KEY = re.compile(r"^[a-z0-9_]{1,32}\Z")
_TARGET = re.compile(r"^[A-Za-z0-9._:@+\-]{1,200}\Z")


class CanonicalError(ValueError):
    pass


def _check(value, depth: int = 0, max_string: int = 512):
    if depth > 4:
        raise CanonicalError("nested too deep")
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, int):
        if abs(value) > SAFE_INT:
            raise CanonicalError("integer out of the safe range")
        return
    if isinstance(value, str):
        if len(value) > max_string or any(ord(ch) < 0x20 or 0xD800 <= ord(ch) <= 0xDFFF for ch in value):
            raise CanonicalError("string not allowed")
        return
    if isinstance(value, list):
        if len(value) > 64:
            raise CanonicalError("list too long")
        for item in value:
            _check(item, depth + 1, max_string)
        return
    if isinstance(value, dict):
        if len(value) > 64:
            raise CanonicalError("object too large")
        for key, item in value.items():
            if not isinstance(key, str) or not _KEY.match(key):
                raise CanonicalError(f"key not allowed: {key!r}")
            _check(item, depth + 1, max_string)
        return
    raise CanonicalError(f"type not allowed: {type(value).__name__}")


def canonical_json(value, max_string: int = 512) -> str:
    """`max_string` is raised only for a value whose HASH is signed, never for the signed text itself."""
    _check(value, max_string=max_string)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def challenge_bytes(canonical: str) -> bytes:
    return hashlib.sha256(DOMAIN + canonical.encode("utf-8")).digest()


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def session_ref(session_id: str) -> str:
    """The session as the browser sees it: a hash of the id (the raw id is never exposed)."""
    return sha256_hex(str(uuid.UUID(session_id)))


@dataclass(frozen=True)
class CanonicalAction:
    canonical: str
    challenge: bytes
    purpose: str
    action: str
    target: str
    params_hash: str
    expires_at: int


def build(*, rp_id: str, admin_id: str, session_id: str, action: str, target: str, params: dict,
          now: int | None = None, nonce: str | None = None, ttl: int = CHALLENGE_TTL) -> CanonicalAction:
    """The canonical action for one ceremony. Unknown actions, malformed targets or parameters are refused."""
    purpose = ACTIONS.get(action)
    if purpose is None:
        raise CanonicalError(f"unknown action: {action!r}")
    if not isinstance(target, str) or not _TARGET.match(target):
        raise CanonicalError("target not allowed")
    if not isinstance(params, dict):
        raise CanonicalError("params must be an object")
    issued = int(time.time()) if now is None else now
    params_hash = sha256_hex(canonical_json(params))
    body = {
        "v": VERSION, "purpose": purpose, "rp_id": rp_id, "admin": str(uuid.UUID(admin_id)),
        "session": session_ref(session_id), "action": action, "target": target, "params": params,
        "params_hash": params_hash, "nonce": nonce or b64url(secrets.token_bytes(32)),
        "issued_at": issued, "expires_at": issued + ttl,
    }
    text = canonical_json(body)
    return CanonicalAction(text, challenge_bytes(text), purpose, action, target, params_hash, issued + ttl)
