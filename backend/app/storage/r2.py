"""Cloudflare R2 through its S3 API (boto3/botocore).

Credentials come from Settings as SecretStr and are only handed to botocore: they are never logged,
never part of an exception and never in a repr. A failed call raises StorageError whose message is a
short reason code (e.g. "r2_AccessDenied"); the API turns it into a generic 502. botocore is blocking,
so network calls run in a worker thread. Presigned URLs are computed locally and never logged.

Every operation is limited to the key patterns it needs, so a bug can never touch an unexpected object:
  write (put_object, presign_put)   server-generated donor upload and creator soundboard keys
  read (head_object, get_object)    creator soundboard keys
  metadata (head_upload)            donor upload keys (voice-messages/, donation-media/): existence, size,
                                    type and stored metadata only, never the bytes (Phase 7 checkout)
  write (put_object)                + generated donation audio tts-audio/<creator uuid>/<donation uuid>-<tag>.mp3
                                    and the silent fallback system/silence.mp3 (Phase 8 worker)
  metadata (head_generated)         generated audio + silence: lets a retried job reuse an existing object
  read (get_voice)                  donor voice messages only, size-capped (Phase 8 transcription)
  delete (delete_object)            creator soundboard keys ONLY (never hypersounds/, hypersound-thumbs/,
                                    voice-messages/, donation-media/ or anything else)
  list (list_keys)                  the platform library prefixes hypersounds/ and hypersound-thumbs/
  write (put_object)                + creator images creator-assets/<creator uuid>/<logo|background>/<sha256>.<ext>
                                    (S6 CREATOR_ASSET_KEY; onboarding Stage 4 writes .webp variants)
  metadata (head_creator_asset)     creator image keys: an upload skips a content-addressed object that exists
  delete (delete_creator_asset)     creator image .webp keys only; the caller deletes only objects its own failed
                                    upload created (never a legacy copy, never an object that existed before)
  list (list_uploads)               the donor upload prefixes voice-messages/ and donation-media/: keys and
                                    LastModified only (D9 abandoned-upload cleanup, CLI only)
  list (list_tts_audio)             tts-audio/: keys, LastModified and sizes (CLI legacy-tts-audio only)
  delete (delete_legacy_tts)        one pre-keyed tts-audio/<uuid>/<uuid>.mp3 object (audit run-4, CLI only, never a
                                    keyed name or anything else)
  delete (delete_upload)            one donor upload key matching the upload pattern (D9 cleanup, CLI only;
                                    the caller decides it is unreferenced and older than 24 hours)

Agency invoices (Partner Program, migration 0074) live in a SEPARATE PRIVATE store (build_invoice_store: its own
bucket and credentials, no public base URL). Only a private store answers these, and the public store never does:
  write (presign_invoice_put)       agency-invoices-quarantine/<agency uuid>/<document uuid>.pdf, application/pdf only
  metadata (head_invoice_upload)    the same quarantine keys: existence, size and type
  read (read_invoice_upload)        the same quarantine keys, size-capped: the server hashes the bytes itself
  read (presign_invoice_get)        agency-invoices/<agency uuid>/<document uuid>.pdf (the clean prefix) only, a short
                                    GET as an attachment; a validator moves documents from quarantine to clean (owner
                                    decision D2: none exists yet, so nothing is ever clean or served)
"""

import asyncio
import logging
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from urllib.parse import quote

import boto3
from botocore.config import Config
from pydantic import SecretStr

from app.core.config import Settings

# botocore logs request details (including signed headers) at DEBUG: keep it quiet whatever the app level.
for _name in ("boto3", "botocore", "s3transfer", "urllib3"):
    logging.getLogger(_name).setLevel(logging.WARNING)

_SLUG = r"[a-z0-9][a-z0-9_-]{0,63}"
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
# Creator soundboard objects (Phase 6): soundboards/<creator slug>/<uuid>.<ext>
SOUNDBOARD_KEY = re.compile(rf"^soundboards/(?P<slug>{_SLUG})/{_UUID}\.(?P<ext>mp3|jpg|png|webp|gif)\Z")
# Donor uploads (Phase 6): <prefix>/<slug>_<epoch ms>_<uuid4 hex>.<ext>
_UPLOAD = (rf"voice-messages/{_SLUG}_[0-9]{{13}}_[0-9a-f]{{32}}\.webm"
           rf"|donation-media/{_SLUG}_[0-9]{{13}}_[0-9a-f]{{32}}\.(jpg|png|webp|gif)")
UPLOAD_KEY = re.compile(rf"^({_UPLOAD})\Z")
VOICE_KEY = re.compile(rf"^voice-messages/{_SLUG}_[0-9]{{13}}_[0-9a-f]{{32}}\.webm\Z")
# Generated donation audio (Phase 8): tts-audio/<creator uuid>/<donation uuid>-<keyed tag>.mp3 (app.audio.handlers
# audio_key), and the silent fallback. Both are written only by the worker, at keys it derives from database ids.
SILENCE_KEY = "system/silence.mp3"
_GENERATED = rf"tts-audio/{_UUID}/{_UUID}-[0-9a-f]{{32}}\.mp3|system/silence\.mp3"
GENERATED_KEY = re.compile(rf"^({_GENERATED})\Z")
# Audio generated before the keyed tag (#183): its name is derivable from the two ids an OBS token holder learns, so
# the legacy-tts-audio CLI lists and (with approval) deletes exactly these. Nothing writes this shape any more.
LEGACY_TTS_KEY = re.compile(rf"^tts-audio/{_UUID}/{_UUID}\.mp3\Z")
TTS_PREFIX = "tts-audio/"
# Creator images (S6 scheme, docs/operations/legacy-asset-migration-plan.md section 2): content-addressed by the
# object's own bytes, so a key is never rewritten with other content.
_CREATOR_ASSET = rf"creator-assets/{_UUID}/(logo|background)/[0-9a-f]{{64}}\.(jpg|png|webp|gif)"
CREATOR_ASSET_KEY = re.compile(rf"^{_CREATOR_ASSET}\Z")
# Deletable: pipeline output (.webp) only. Legacy copies keep their original extension; the caller additionally
# deletes only keys its own failed upload created.
CREATOR_ASSET_DELETABLE_KEY = re.compile(rf"^creator-assets/{_UUID}/(logo|background)/[0-9a-f]{{64}}\.webp\Z")
# Server-generated keys: donor uploads, soundboard objects, generated audio and creator images.
WRITABLE_KEY = re.compile(
    rf"^({_UPLOAD}|soundboards/{_SLUG}/{_UUID}\.(mp3|jpg|png|webp|gif)|{_GENERATED}|{_CREATOR_ASSET})\Z")
# Agency invoice documents (0074): server-generated keys in the private store only.
INVOICE_QUARANTINE_KEY = re.compile(rf"^agency-invoices-quarantine/{_UUID}/{_UUID}\.pdf\Z")
INVOICE_CLEAN_KEY = re.compile(rf"^agency-invoices/{_UUID}/{_UUID}\.pdf\Z")
INVOICE_CONTENT_TYPE = "application/pdf"
INVOICE_GET_SECONDS = 60
LISTABLE_PREFIXES = ("hypersounds/", "hypersound-thumbs/")
UPLOAD_PREFIXES = ("voice-messages/", "donation-media/")  # D9: listed (and pruned) only by the cleanup CLI
IMMUTABLE = "public, max-age=31536000, immutable"  # keys are unique and never rewritten
PRESIGN_SECONDS = 300
MAX_LISTED_KEYS = 10_000
MAX_LISTED_UPLOADS = 200_000  # per prefix; legacy holds a few thousand. The cleanup reports when it hits this.


class StorageError(Exception):
    """An object-store call failed. str() is a secret-free reason code, safe to log."""


@dataclass(frozen=True)
class ObjectHead:
    size: int
    content_type: str
    metadata: dict[str, str] = field(default_factory=dict)  # user metadata (head_upload only)


@dataclass(frozen=True)
class ListedObject:
    key: str
    last_modified: datetime  # timezone-aware, from the listing
    size: int = 0


class ObjectStore(Protocol):
    def public_url(self, key: str) -> str: ...

    async def put_object(self, key: str, data: bytes, *, content_type: str, cache_control: str = IMMUTABLE,
                         metadata: dict[str, str] | None = None) -> None: ...

    def presign_put(self, key: str, *, content_type: str, content_length: int,
                    expires_in: int = PRESIGN_SECONDS) -> str: ...

    async def head_object(self, key: str) -> ObjectHead | None: ...

    async def head_upload(self, key: str) -> ObjectHead | None: ...

    async def head_generated(self, key: str) -> ObjectHead | None: ...

    async def head_creator_asset(self, key: str) -> ObjectHead | None: ...

    async def delete_creator_asset(self, key: str) -> None: ...

    async def get_voice(self, key: str, *, max_bytes: int) -> bytes: ...

    async def get_object(self, key: str, *, max_bytes: int) -> bytes: ...

    async def delete_object(self, key: str) -> None: ...

    async def list_keys(self, prefix: str) -> list[str]: ...

    async def list_uploads(self, prefix: str) -> list[ListedObject]: ...

    async def delete_upload(self, key: str) -> None: ...

    async def list_tts_audio(self) -> list[ListedObject]: ...

    async def delete_legacy_tts(self, key: str) -> None: ...

    def presign_invoice_put(self, key: str, *, content_length: int, expires_in: int = PRESIGN_SECONDS) -> str: ...

    async def head_invoice_upload(self, key: str) -> ObjectHead | None: ...

    async def read_invoice_upload(self, key: str, *, max_bytes: int) -> bytes: ...

    def presign_invoice_get(self, key: str, *, filename: str, expires_in: int = INVOICE_GET_SECONDS) -> str: ...


def check_invoice_quarantine_key(key: str) -> None:
    if not isinstance(key, str) or not INVOICE_QUARANTINE_KEY.match(key):
        raise ValueError("refusing an invoice object outside agency-invoices-quarantine/<uuid>/<uuid>.pdf")


def check_invoice_clean_key(key: str) -> None:
    if not isinstance(key, str) or not INVOICE_CLEAN_KEY.match(key):
        raise ValueError("refusing to serve an invoice object outside agency-invoices/<uuid>/<uuid>.pdf")


def check_writable_key(key: str) -> None:
    if not isinstance(key, str) or not WRITABLE_KEY.match(key):
        raise ValueError("refusing to write an object key outside the server-generated patterns")


def check_soundboard_key(key: str) -> None:
    """Read and delete are only ever allowed on creator soundboard objects."""
    if not isinstance(key, str) or not SOUNDBOARD_KEY.match(key):
        raise ValueError("refusing to read or delete an object outside soundboards/<slug>/<uuid>.<ext>")


def check_upload_key(key: str) -> None:
    """head_upload only ever looks at donor upload objects."""
    if not isinstance(key, str) or not UPLOAD_KEY.match(key):
        raise ValueError("refusing to inspect an object outside the donor upload patterns")


def check_generated_key(key: str) -> None:
    if not isinstance(key, str) or not GENERATED_KEY.match(key):
        raise ValueError("refusing to inspect an object outside the generated audio patterns")


def check_creator_asset_key(key: str) -> None:
    if not isinstance(key, str) or not CREATOR_ASSET_KEY.match(key):
        raise ValueError("refusing to inspect an object outside creator-assets/<uuid>/<kind>/<sha256>.<ext>")


def check_creator_asset_deletable(key: str) -> None:
    if not isinstance(key, str) or not CREATOR_ASSET_DELETABLE_KEY.match(key):
        raise ValueError("refusing to delete an object outside creator-assets/<uuid>/<kind>/<sha256>.webp")


def check_voice_key(key: str) -> None:
    """get_voice only ever reads donor voice messages."""
    if not isinstance(key, str) or not VOICE_KEY.match(key):
        raise ValueError("refusing to read an object outside voice-messages/<slug>_<ms>_<hex>.webm")


def check_legacy_tts_key(key: str) -> None:
    if not isinstance(key, str) or not LEGACY_TTS_KEY.match(key):
        raise ValueError("not a pre-keyed generated audio key")


def check_upload_prefix(prefix: str) -> None:
    if prefix not in UPLOAD_PREFIXES:
        raise ValueError("refusing to list outside the donor upload prefixes")


def check_listable_prefix(prefix: str) -> None:
    if prefix not in LISTABLE_PREFIXES:
        raise ValueError("refusing to list outside the platform library prefixes")


def public_url_for(base: str, key: str) -> str:
    return f"{base}/{quote(key, safe='/')}"


@dataclass(frozen=True, repr=False)
class R2Config:
    endpoint_url: str
    bucket: str
    public_base: str
    access_key_id: SecretStr
    secret_access_key: SecretStr
    private: bool = False  # the invoice store: no public URL, and the only store that answers invoice keys

    def __repr__(self) -> str:
        return "R2Config(<redacted>)"

    @classmethod
    def from_settings(cls, settings: Settings) -> "R2Config | None":
        if not settings.r2_configured:
            return None
        return cls(settings.r2_endpoint_url, settings.r2_bucket, settings.r2_public_base,
                   settings.r2_access_key_id, settings.r2_secret_access_key)

    @classmethod
    def invoices_from_settings(cls, settings: Settings) -> "R2Config | None":
        if not settings.invoice_store_configured:
            return None
        return cls(settings.r2_endpoint_url, settings.invoice_store_bucket, "",
                   settings.invoice_store_access_key_id, settings.invoice_store_secret_access_key, private=True)


def _reason(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
    raw = f"r2_{code}" if code else f"r2_{type(exc).__name__}"
    return re.sub(r"[^A-Za-z0-9_]", "", raw)[:64]


def _not_found(exc: Exception) -> bool:
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    code = str(response.get("Error", {}).get("Code", ""))
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return code in ("404", "NoSuchKey", "NotFound") or status == 404


class R2Store:
    """ObjectStore on one R2 bucket. The boto3 client is created on first use and reused (thread-safe)."""

    def __init__(self, config: R2Config, client=None) -> None:
        self._config = config
        self._client = client
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return "R2Store(<redacted>)"

    def public_url(self, key: str) -> str:
        if self._config.private:
            raise ValueError("the private invoice store has no public URL")
        return public_url_for(self._config.public_base, key)

    def _private(self) -> None:
        if not self._config.private:
            raise ValueError("invoice documents are only in the private invoice store")

    def _s3(self):
        if self._client is None:
            with self._lock:
                if self._client is None:
                    self._client = boto3.session.Session().client(
                        "s3",
                        endpoint_url=self._config.endpoint_url,
                        region_name="auto",
                        aws_access_key_id=self._config.access_key_id.get_secret_value(),
                        aws_secret_access_key=self._config.secret_access_key.get_secret_value(),
                        config=Config(
                            signature_version="s3v4",
                            s3={"addressing_style": "path"},
                            retries={"max_attempts": 3, "mode": "standard"},
                            connect_timeout=5,
                            read_timeout=30,
                            # R2 does not need the newer default CRC trailers; only send checksums when required.
                            request_checksum_calculation="when_required",
                            response_checksum_validation="when_required",
                        ),
                    )
        return self._client

    async def _call(self, fn):
        try:
            return await asyncio.to_thread(fn)
        except Exception as exc:  # noqa: BLE001 - every failure becomes a secret-free StorageError
            raise StorageError(_reason(exc)) from None

    async def put_object(self, key: str, data: bytes, *, content_type: str, cache_control: str = IMMUTABLE,
                         metadata: dict[str, str] | None = None) -> None:
        check_writable_key(key)
        params = {"Bucket": self._config.bucket, "Key": key, "Body": data, "ContentType": content_type,
                  "CacheControl": cache_control}
        if metadata:
            params["Metadata"] = metadata
        await self._call(lambda: self._s3().put_object(**params))

    def presign_put(self, key: str, *, content_type: str, content_length: int,
                    expires_in: int = PRESIGN_SECONDS) -> str:
        """A PUT URL valid `expires_in` seconds whose signature covers host, content-type and content-length:
        the client must send exactly that type and size. Computed locally (no network); never log it."""
        check_writable_key(key)
        try:
            return self._s3().generate_presigned_url(
                "put_object", ExpiresIn=expires_in, HttpMethod="PUT",
                Params={"Bucket": self._config.bucket, "Key": key, "ContentType": content_type,
                        "ContentLength": content_length})
        except Exception as exc:  # noqa: BLE001
            raise StorageError(_reason(exc)) from None

    async def head_object(self, key: str) -> ObjectHead | None:
        check_soundboard_key(key)

        def head():
            try:
                r = self._s3().head_object(Bucket=self._config.bucket, Key=key)
            except Exception as exc:  # noqa: BLE001
                if _not_found(exc):
                    return None
                raise
            return ObjectHead(int(r.get("ContentLength", 0)), str(r.get("ContentType", "")))
        return await self._call(head)

    async def head_upload(self, key: str) -> ObjectHead | None:
        """Size, type and user metadata of a donor upload; None when it does not exist."""
        check_upload_key(key)

        def head():
            try:
                r = self._s3().head_object(Bucket=self._config.bucket, Key=key)
            except Exception as exc:  # noqa: BLE001
                if _not_found(exc):
                    return None
                raise
            meta = r.get("Metadata") or {}
            return ObjectHead(int(r.get("ContentLength", 0)), str(r.get("ContentType", "")),
                              {str(k).lower(): str(v) for k, v in meta.items()})
        return await self._call(head)

    async def head_generated(self, key: str) -> ObjectHead | None:
        """Size and type of generated audio / the silence object; None when it does not exist."""
        check_generated_key(key)

        def head():
            try:
                r = self._s3().head_object(Bucket=self._config.bucket, Key=key)
            except Exception as exc:  # noqa: BLE001
                if _not_found(exc):
                    return None
                raise
            return ObjectHead(int(r.get("ContentLength", 0)), str(r.get("ContentType", "")))
        return await self._call(head)

    async def head_creator_asset(self, key: str) -> ObjectHead | None:
        """Size and type of a creator image; None when it does not exist."""
        check_creator_asset_key(key)

        def head():
            try:
                r = self._s3().head_object(Bucket=self._config.bucket, Key=key)
            except Exception as exc:  # noqa: BLE001
                if _not_found(exc):
                    return None
                raise
            return ObjectHead(int(r.get("ContentLength", 0)), str(r.get("ContentType", "")))
        return await self._call(head)

    async def delete_creator_asset(self, key: str) -> None:
        check_creator_asset_deletable(key)
        await self._call(lambda: self._s3().delete_object(Bucket=self._config.bucket, Key=key))

    async def get_voice(self, key: str, *, max_bytes: int) -> bytes:
        """A donor voice message's bytes; StorageError("too_large") above max_bytes (never read past it)."""
        check_voice_key(key)
        return await self._read(key, max_bytes)

    async def get_object(self, key: str, *, max_bytes: int) -> bytes:
        """The object's bytes; StorageError("too_large") if it is bigger than max_bytes (never read past it)."""
        check_soundboard_key(key)
        return await self._read(key, max_bytes)

    async def _read(self, key: str, max_bytes: int) -> bytes:
        def get():
            r = self._s3().get_object(Bucket=self._config.bucket, Key=key, Range=f"bytes=0-{max_bytes}")
            body = r["Body"]
            try:
                return body.read(max_bytes + 1)
            finally:
                body.close()
        data = await self._call(get)
        if len(data) > max_bytes:
            raise StorageError("too_large")
        return data

    async def delete_object(self, key: str) -> None:
        check_soundboard_key(key)
        await self._call(lambda: self._s3().delete_object(Bucket=self._config.bucket, Key=key))

    async def list_keys(self, prefix: str) -> list[str]:
        check_listable_prefix(prefix)

        def list_all():
            keys, token = [], None
            while len(keys) < MAX_LISTED_KEYS:
                kwargs = {"Bucket": self._config.bucket, "Prefix": prefix, "MaxKeys": 1000}
                if token:
                    kwargs["ContinuationToken"] = token
                r = self._s3().list_objects_v2(**kwargs)
                keys += [o["Key"] for o in r.get("Contents", []) if o.get("Key")]
                if not r.get("IsTruncated"):
                    break
                token = r.get("NextContinuationToken")
            return keys[:MAX_LISTED_KEYS]
        return await self._call(list_all)

    async def list_uploads(self, prefix: str) -> list[ListedObject]:
        """Every object under one donor upload prefix (key + LastModified), at most MAX_LISTED_UPLOADS. A failed
        page fails the whole listing (StorageError): the cleanup then deletes nothing."""
        check_upload_prefix(prefix)

        def list_all():
            found, token = [], None
            while len(found) < MAX_LISTED_UPLOADS:
                kwargs = {"Bucket": self._config.bucket, "Prefix": prefix, "MaxKeys": 1000}
                if token:
                    kwargs["ContinuationToken"] = token
                r = self._s3().list_objects_v2(**kwargs)
                found += [ListedObject(o["Key"], o["LastModified"]) for o in r.get("Contents", [])
                          if o.get("Key") and isinstance(o.get("LastModified"), datetime)]
                if not r.get("IsTruncated"):
                    break
                token = r.get("NextContinuationToken")
            return found[:MAX_LISTED_UPLOADS]
        return await self._call(list_all)

    async def delete_upload(self, key: str) -> None:
        check_upload_key(key)
        await self._call(lambda: self._s3().delete_object(Bucket=self._config.bucket, Key=key))

    async def list_tts_audio(self) -> list[ListedObject]:
        """Every object under tts-audio/ (key, LastModified, size), at most MAX_LISTED_UPLOADS. A failed page fails
        the whole listing (StorageError): nothing is then deleted."""
        def list_all():
            found, token = [], None
            while len(found) < MAX_LISTED_UPLOADS:
                kwargs = {"Bucket": self._config.bucket, "Prefix": TTS_PREFIX, "MaxKeys": 1000}
                if token:
                    kwargs["ContinuationToken"] = token
                r = self._s3().list_objects_v2(**kwargs)
                found += [ListedObject(o["Key"], o["LastModified"], int(o.get("Size") or 0))
                          for o in r.get("Contents", []) if o.get("Key") and isinstance(o.get("LastModified"), datetime)]
                if not r.get("IsTruncated"):
                    break
                token = r.get("NextContinuationToken")
            return found[:MAX_LISTED_UPLOADS]
        return await self._call(list_all)

    async def delete_legacy_tts(self, key: str) -> None:
        check_legacy_tts_key(key)
        await self._call(lambda: self._s3().delete_object(Bucket=self._config.bucket, Key=key))


    def presign_invoice_put(self, key: str, *, content_length: int, expires_in: int = PRESIGN_SECONDS) -> str:
        """A quarantine PUT URL whose signature covers application/pdf and the exact size. Never log it."""
        self._private()
        check_invoice_quarantine_key(key)
        try:
            return self._s3().generate_presigned_url(
                "put_object", ExpiresIn=expires_in, HttpMethod="PUT",
                Params={"Bucket": self._config.bucket, "Key": key, "ContentType": INVOICE_CONTENT_TYPE,
                        "ContentLength": content_length})
        except Exception as exc:  # noqa: BLE001
            raise StorageError(_reason(exc)) from None

    async def head_invoice_upload(self, key: str) -> ObjectHead | None:
        self._private()
        check_invoice_quarantine_key(key)

        def head():
            try:
                r = self._s3().head_object(Bucket=self._config.bucket, Key=key)
            except Exception as exc:  # noqa: BLE001
                if _not_found(exc):
                    return None
                raise
            return ObjectHead(int(r.get("ContentLength", 0)), str(r.get("ContentType", "")))
        return await self._call(head)

    async def read_invoice_upload(self, key: str, *, max_bytes: int) -> bytes:
        """A quarantined upload's bytes (StorageError "too_large" above max_bytes, never read past it)."""
        self._private()
        check_invoice_quarantine_key(key)
        return await self._read(key, max_bytes)

    def presign_invoice_get(self, key: str, *, filename: str, expires_in: int = INVOICE_GET_SECONDS) -> str:
        """A short GET of a validated (clean) document, served as an attachment. Never stored, never logged."""
        self._private()
        check_invoice_clean_key(key)
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", filename)[:100] or "invoice.pdf"
        try:
            return self._s3().generate_presigned_url(
                "get_object", ExpiresIn=expires_in, HttpMethod="GET",
                Params={"Bucket": self._config.bucket, "Key": key,
                        "ResponseContentDisposition": f'attachment; filename="{safe}"',
                        "ResponseContentType": INVOICE_CONTENT_TYPE})
        except Exception as exc:  # noqa: BLE001
            raise StorageError(_reason(exc)) from None


def build_object_store(settings: Settings) -> R2Store | None:
    config = R2Config.from_settings(settings)
    return R2Store(config) if config else None


def build_invoice_store(settings: Settings) -> R2Store | None:
    """The private agency invoice store, or None (invoice routes then answer 503; never the public store)."""
    config = R2Config.invoices_from_settings(settings)
    return R2Store(config) if config else None
