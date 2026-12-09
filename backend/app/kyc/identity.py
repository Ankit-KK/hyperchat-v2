"""PAN identity matching (migration 0082, owner OD-P9), prepared and DISABLED by default.

The key is the owner's, outside PostgreSQL and the repository: a root-only credential file (systemd LoadCredential or
equivalent) named by HYPERCHAT_PAN_IDENTITY_KEY_FILE, with its label in HYPERCHAT_PAN_IDENTITY_KEY_ID. Without both, nothing is read
from a webhook body. With a key configured, an applied approval's PAN is hashed in memory and only the digest goes to
the database, which stores nothing while its policy is disabled. A new key makes every older fingerprint
stop matching: the verdict is 'unavailable' until re-verification or the controlled backfill.

Never logged, alerted, stored or returned: the PAN and its digest. Gate before enabling: Didit's document_number field
and its PAN format are not yet confirmed by a real result (docs/kyc.md).
"""

import hashlib
import hmac
import re
from dataclasses import dataclass
from pathlib import Path

CONTEXT = b"hyperchat/pan-identity/v1:"  # the key serves this purpose only
_PAN = re.compile(r"[A-Z]{5}[0-9]{4}[A-Z]\Z")
_KEY_ID = re.compile(r"[a-z0-9_-]{1,32}\Z")


def normalize_pan(value) -> str | None:
    """Trimmed, upper-cased, of the strict form AAAAA9999A; anything else is None (refused)."""
    if not isinstance(value, str):
        return None
    pan = value.strip().upper()
    return pan if _PAN.match(pan) else None


def pan_from_decision(body: dict) -> str | None:
    """The one PAN of a signed Approved decision: document_number of its Approved id_verifications, all agreeing.
    shortcut: the field is Didit's document_number as the test fixtures carry it; confirm on a real PAN result (D7)
    before enabling."""
    decision = body.get("decision") if isinstance(body.get("decision"), dict) else body
    if not isinstance(decision, dict) or decision.get("status") != "Approved":
        return None
    items = decision.get("id_verifications")
    if not isinstance(items, list):
        return None
    found = {normalize_pan(i.get("document_number")) for i in items
             if isinstance(i, dict) and i.get("status") == "Approved"}
    return found.pop() if len(found) == 1 and None not in found else None


@dataclass(frozen=True)
class IdentityKey:
    key_id: str
    key: bytes

    def digest(self, pan: str) -> str:
        normalized = normalize_pan(pan)
        if normalized is None:
            raise ValueError("not a PAN")
        return hmac.new(self.key, CONTEXT + normalized.encode("ascii"), hashlib.sha256).hexdigest()

    def __repr__(self) -> str:  # never the key
        return f"IdentityKey(key_id={self.key_id!r})"


def load_key(path: str | None, key_id: str | None) -> IdentityKey | None:
    """The configured key, or None (matching inert). A key file under 32 bytes or a bad label refuses to start."""
    if not path and not key_id:
        return None
    if not path or not key_id or not _KEY_ID.match(key_id):
        raise ValueError("Refusing to start: HYPERCHAT_PAN_IDENTITY_KEY_FILE and a valid "
                         "HYPERCHAT_PAN_IDENTITY_KEY_ID go together")
    key = Path(path).read_bytes().strip()
    if len(key) < 32:
        raise ValueError("Refusing to start: the PAN identity key needs at least 32 bytes")
    return IdentityKey(key_id, key)
