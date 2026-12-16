"""Sealing a creator's OBS token so that its owner can be shown it again (Q-42, migration 9015).

AES-256-GCM with a random 96-bit nonce per value. The token's id, its creator and the key id are authenticated with it,
so a sealed value moved to another row does not open. The keys are the systemd credential `obs-link-keys`: one
"<id>:<base64 of 32 bytes>" per line, the highest id seals. They are never in the database, a backup or a log. Without
the credential the feature is off: links are made and work as before and cannot be shown again.
"""

import base64
import logging
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.payments.stripe import credential

log = logging.getLogger("hyperchat.obs")
NONCE = 12


def parse_keys(text: str | None) -> dict[int, bytes]:
    """{key id: key}; {} (the feature is off) without the credential, or when any line of it is malformed."""
    keys: dict[int, bytes] = {}
    try:
        for line in (text or "").split():
            number, _, value = line.partition(":")
            key = base64.b64decode(value, validate=True)
            if not (number.isascii() and number.isdigit() and 1 <= int(number) <= 32767) or len(key) != 32 \
                    or int(number) in keys:
                raise ValueError
            keys[int(number)] = key
    except ValueError:  # never the value itself
        log.error("the obs-link-keys credential is malformed: OBS links cannot be shown again")
        return {}
    return keys


def load_keys() -> dict[int, bytes]:
    return parse_keys(credential("obs-link-keys"))


def _bound_to(token_id: str, streamer_id: str, key_id: int) -> bytes:
    return f"hyperchat-obs-link:{token_id}:{streamer_id}:{key_id}".encode()


def seal(keys: dict[int, bytes], token: str, token_id: str, streamer_id: str) -> tuple[bytes, int] | tuple[None, None]:
    if not keys:
        return None, None
    key_id, nonce = max(keys), secrets.token_bytes(NONCE)
    sealed = AESGCM(keys[key_id]).encrypt(nonce, token.encode(), _bound_to(token_id, streamer_id, key_id))
    return nonce + sealed, key_id


def unseal(keys: dict[int, bytes], sealed: bytes, key_id: int, token_id: str, streamer_id: str) -> str | None:
    """The token, or None when its key is gone or the value does not belong to this row."""
    if key_id not in keys:
        return None
    try:
        return AESGCM(keys[key_id]).decrypt(sealed[:NONCE], sealed[NONCE:],
                                            _bound_to(token_id, streamer_id, key_id)).decode()
    except InvalidTag:
        return None
