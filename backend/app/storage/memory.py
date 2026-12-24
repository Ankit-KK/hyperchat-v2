"""In-memory ObjectStore for tests (same key rules as R2Store; nothing leaves the process).

presign_put records what the URL allows; client_put() plays the browser's PUT and, like R2 with a signed
content-type/content-length, refuses anything else or an expired URL.
"""

import hashlib
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import quote

from app.storage.r2 import (
    IMMUTABLE,
    INVOICE_CONTENT_TYPE,
    INVOICE_GET_SECONDS,
    LISTABLE_PREFIXES,
    PLAY_SECONDS,
    PRESIGN_SECONDS,
    SOUNDBOARD_PREFIX,
    TTS_PREFIX,
    ListedObject,
    ObjectHead,
    StorageError,
    check_agency_logo_key,
    check_creator_asset_deletable,
    check_creator_asset_key,
    check_listable_prefix,
    check_generated_key,
    check_invoice_clean_key,
    check_invoice_quarantine_key,
    check_legacy_tts_key,
    check_soundboard_key,
    check_upload_key,
    check_upload_prefix,
    check_voice_key,
    check_writable_key,
    playable_key,
    public_url_for,
)


@dataclass(frozen=True)
class StoredObject:
    data: bytes
    content_type: str
    cache_control: str
    metadata: dict[str, str]
    modified: float = 0.0  # epoch seconds (the listing's LastModified)


@dataclass(frozen=True)
class Presigned:
    content_type: str
    content_length: int
    expires_at: float


class InMemoryObjectStore:
    def __init__(self, public_base: str = "https://media.example.test", clock=time.time, private: bool = False) -> None:
        self.public_base = public_base.rstrip("/")
        self.private = private  # True: the invoice store (as R2Config.private)
        self.objects: dict[str, StoredObject] = {}
        self.presigned: dict[str, Presigned] = {}
        self.deleted: list[str] = []
        self.fail_with: str | None = None  # set to a reason code to simulate an R2 failure (every operation)
        self.fail_ops: set[str] = set()     # or only for these operations ("put", "head", "get", "delete", "list")
        self.signed_images: dict[str, tuple[str, float]] = {}
        self.can_sign = True
        self.clock = clock

    def _maybe_fail(self, op: str) -> None:
        if self.fail_with is not None and (not self.fail_ops or op in self.fail_ops):
            raise StorageError(self.fail_with)

    def public_url(self, key: str) -> str:
        if self.private:
            raise ValueError("the private invoice store has no public URL")
        return public_url_for(self.public_base, key)

    def _private(self) -> None:
        if not self.private:
            raise ValueError("invoice documents are only in the private invoice store")

    def presign_invoice_put(self, key: str, *, content_length: int, expires_in: int = PRESIGN_SECONDS) -> str:
        self._private()
        check_invoice_quarantine_key(key)
        self._maybe_fail("presign")
        self.presigned[key] = Presigned(INVOICE_CONTENT_TYPE, content_length, self.clock() + expires_in)
        return f"https://r2.example.test/private/{key}?X-Amz-Expires={expires_in}&X-Amz-Signature=test"

    async def head_invoice_upload(self, key: str) -> ObjectHead | None:
        self._private()
        check_invoice_quarantine_key(key)
        self._maybe_fail("head")
        obj = self.objects.get(key)
        return ObjectHead(len(obj.data), obj.content_type) if obj else None

    async def read_invoice_upload(self, key: str, *, max_bytes: int) -> bytes:
        self._private()
        check_invoice_quarantine_key(key)
        self._maybe_fail("get")
        obj = self.objects.get(key)
        if obj is None:
            raise StorageError("r2_NoSuchKey")
        if len(obj.data) > max_bytes:
            raise StorageError("too_large")
        return obj.data

    async def put_invoice_clean(self, key: str, data: bytes) -> None:
        self._private()
        check_invoice_clean_key(key)
        self._maybe_fail("put")
        self.objects[key] = StoredObject(bytes(data), INVOICE_CONTENT_TYPE, "private, no-store", {}, self.clock())

    def presign_invoice_get(self, key: str, *, filename: str, expires_in: int = INVOICE_GET_SECONDS) -> str:
        self._private()
        check_invoice_clean_key(key)
        self._maybe_fail("presign")
        return f"https://r2.example.test/private/{key}?X-Amz-Expires={expires_in}&response-content-disposition=attachment"

    async def put_object(self, key: str, data: bytes, *, content_type: str, cache_control: str = IMMUTABLE,
                         metadata: dict[str, str] | None = None) -> None:
        check_writable_key(key)
        self._maybe_fail("put")
        self.objects[key] = StoredObject(bytes(data), content_type, cache_control, dict(metadata or {}),
                                         self.clock())

    def presign_get(self, url: str, *, expires_in: int = PLAY_SECONDS) -> str:
        key = playable_key(url, self.public_base)
        if not self.can_sign:
            raise StorageError("r2_read_credential_missing")
        self._maybe_fail("sign")
        return (f"https://r2.example.test/bucket/{quote(key, safe='/')}?X-Amz-Expires={expires_in}"
                f"&X-Amz-Signature=test")

    def presign_put(self, key: str, *, content_type: str, content_length: int,
                    expires_in: int = PRESIGN_SECONDS) -> str:
        check_writable_key(key)
        self._maybe_fail("presign")
        self.presigned[key] = Presigned(content_type, content_length, self.clock() + expires_in)
        return (f"https://r2.example.test/bucket/{key}?X-Amz-Expires={expires_in}"
                f"&X-Amz-SignedHeaders=content-length%3Bcontent-type%3Bhost&X-Amz-Signature=test")

    def client_put(self, key: str, data: bytes, content_type: str) -> int:
        """The browser's PUT to a presigned URL: HTTP status as R2 would answer."""
        p = self.presigned.get(key)
        if p is None or self.clock() > p.expires_at:
            return 403
        if content_type != p.content_type or len(data) != p.content_length:
            return 403  # signature mismatch
        self.objects[key] = StoredObject(bytes(data), content_type, "", {}, self.clock())
        return 200

    async def head_object(self, key: str) -> ObjectHead | None:
        check_soundboard_key(key)
        self._maybe_fail("head")
        obj = self.objects.get(key)
        return ObjectHead(len(obj.data), obj.content_type,
                          modified=datetime.fromtimestamp(obj.modified, UTC)) if obj else None

    async def head_media(self, url: str) -> ObjectHead | None:
        key = playable_key(url, self.public_base)
        self._maybe_fail("head")
        obj = self.objects.get(key)
        return ObjectHead(len(obj.data), obj.content_type,
                          etag=f'"{hashlib.sha256(obj.data).hexdigest()}"') if obj else None

    async def head_upload(self, key: str) -> ObjectHead | None:
        check_upload_key(key)
        self._maybe_fail("head")
        obj = self.objects.get(key)
        return ObjectHead(len(obj.data), obj.content_type, dict(obj.metadata)) if obj else None

    async def head_generated(self, key: str) -> ObjectHead | None:
        check_generated_key(key)
        self._maybe_fail("head")
        obj = self.objects.get(key)
        return ObjectHead(len(obj.data), obj.content_type) if obj else None

    async def head_creator_asset(self, key: str) -> ObjectHead | None:
        check_creator_asset_key(key)
        self._maybe_fail("head")
        obj = self.objects.get(key)
        return ObjectHead(len(obj.data), obj.content_type) if obj else None

    async def delete_creator_asset(self, key: str) -> None:
        check_creator_asset_deletable(key)
        self._maybe_fail("delete")
        self.deleted.append(key)
        self.objects.pop(key, None)

    async def delete_agency_logo(self, key: str) -> None:
        check_agency_logo_key(key)
        self._maybe_fail("delete")
        self.deleted.append(key)
        self.objects.pop(key, None)

    async def get_voice(self, key: str, *, max_bytes: int) -> bytes:
        check_voice_key(key)
        return await self._get(key, max_bytes)

    async def get_object(self, key: str, *, max_bytes: int) -> bytes:
        check_soundboard_key(key)
        return await self._get(key, max_bytes)

    async def _get(self, key: str, max_bytes: int) -> bytes:
        self._maybe_fail("get")
        obj = self.objects.get(key)
        if obj is None:
            raise StorageError("r2_NoSuchKey")
        if len(obj.data) > max_bytes:
            raise StorageError("too_large")
        return obj.data

    async def delete_object(self, key: str) -> None:
        check_soundboard_key(key)
        self._maybe_fail("delete")
        self.deleted.append(key)
        self.objects.pop(key, None)

    async def list_keys(self, prefix: str) -> list[str]:
        check_listable_prefix(prefix)
        self._maybe_fail("list")
        return sorted(k for k in self.objects if k.startswith(prefix))

    async def list_uploads(self, prefix: str) -> list[ListedObject]:
        check_upload_prefix(prefix)
        self._maybe_fail("list")
        return [ListedObject(k, datetime.fromtimestamp(o.modified, UTC))
                for k, o in sorted(self.objects.items()) if k.startswith(prefix)]

    async def delete_upload(self, key: str) -> None:
        check_upload_key(key)
        self._maybe_fail("delete")
        self.deleted.append(key)
        self.objects.pop(key, None)

    async def list_soundboard(self) -> list[ListedObject]:
        self._maybe_fail("list")
        return [ListedObject(k, datetime.fromtimestamp(o.modified, UTC), len(o.data))
                for k, o in sorted(self.objects.items()) if k.startswith(SOUNDBOARD_PREFIX)]

    async def list_tts_audio(self) -> list[ListedObject]:
        self._maybe_fail("list")
        return [ListedObject(k, datetime.fromtimestamp(o.modified, UTC), len(o.data))
                for k, o in sorted(self.objects.items()) if k.startswith(TTS_PREFIX)]

    async def delete_legacy_tts(self, key: str) -> None:
        check_legacy_tts_key(key)
        self._maybe_fail("delete")
        self.deleted.append(key)
        self.objects.pop(key, None)

    def seed_object(self, key: str, *, age_seconds: float = 0.0, data: bytes = b"x") -> None:
        """Test helper: any object as if written `age_seconds` ago (bypasses the write rules on purpose, so tests
        can place objects under prefixes the app never writes)."""
        self.objects[key] = StoredObject(data, "application/octet-stream", "", {}, self.clock() - age_seconds)

    def seed_library(self, key: str, data: bytes = b"x", content_type: str = "audio/mpeg") -> None:
        """Test helper: platform library objects (hypersounds/, hypersound-thumbs/) as an operator uploads them."""
        assert key.startswith(LISTABLE_PREFIXES)
        self.objects[key] = StoredObject(data, content_type, "", {})
