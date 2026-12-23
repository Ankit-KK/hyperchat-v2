"""Opaque identifiers for sounds and donor uploads (design: SRP-RAW-URLS r3).

An identifier only names a file: it proves nothing about who sends it. Every caller resolves it on the server and
then runs the same ownership, type, visibility and age checks as for a stored address.

  sound_id    keyed hash of the storage key. Resolved only by looking it up among the sounds a creator sells now.
  upload_id   <13-digit ms>.<32 hex random>.<ext>; the random part of the storage key is a keyed hash of it with the
              creator and the folder, so neither value gives the other away without the secret.

Every hashed field is written as "<byte length>:<bytes>,", so two different field lists never give the same message.
Upload grants are signed with the same secret; their message has no ":", so the two can never be confused.
"""

import re

from pydantic import SecretStr

from app.security.crypto import hmac_sha256_hex, random_hex

VERSION = "hyperchat-media-id-v1"
FOLDERS = {"voice": ("voice-messages", ("webm",)), "media": ("donation-media", ("jpg", "png", "webp", "gif"))}
_UPLOAD_ID = re.compile(r"([0-9]{13})\.([0-9a-f]{32})\.([a-z]{3,4})")


def encode(*fields: str) -> bytes:
    raw = [f.encode("utf-8") for f in fields]
    return b"".join(b"%d:%s," % (len(f), f) for f in raw)


class MediaIds:
    def __init__(self, secret: SecretStr | None) -> None:
        self._secret = secret.get_secret_value().strip() if secret is not None else ""

    def _hash(self, *fields: str) -> str:
        return hmac_sha256_hex(self._secret, encode(VERSION, *fields))[:32]

    def sound_id(self, key: str) -> str | None:
        """None without a secret: no identifier is offered or accepted then."""
        return self._hash("sound", key) if self._secret else None

    def find_sound(self, sound_id: str, keys) -> str | None:
        """The one of `keys` (what may be used here, already checked by the caller) that sound_id names."""
        return next((k for k in keys if self._secret and self.sound_id(k) == sound_id), None)

    def new_upload(self, kind: str, slug: str, now_ms: int, ext: str) -> tuple[str, str]:
        """(upload_id for the donor, storage key)."""
        upload_id = f"{now_ms:013d}.{random_hex(16)}.{ext}"
        key = self.upload_key(upload_id, slug, kind)
        if key is None:
            raise ValueError("no upload secret, or an unknown kind of file")
        return upload_id, key

    def upload_key(self, upload_id: str, slug: str, kind: str) -> str | None:
        """The storage key upload_id has for THIS creator and kind; for any other one it names no stored file."""
        folder, extensions = FOLDERS[kind]
        m = _UPLOAD_ID.fullmatch(upload_id)
        if m is None or m[3] not in extensions or not self._secret:
            return None
        return f"{folder}/{slug}_{m[1]}_{self._hash('upload', folder, slug, m[1], m[2], m[3])}.{m[3]}"
