"""Housekeeping: delete authentication/security rows that are past their retention window, and donor uploads
that no donation uses (D9).

Counts only are reported; no row data, key or URL is ever printed or logged. Retention keeps a short grace period
for investigating recent incidents. Accepted invites are kept (who invited whom is an audit record).

Abandoned donor uploads (owner decision D9, 2026-10-15; access since 2026-12-05 is by signed URL, docs/media-access.md):
an upload that never became part of a donation is deleted once it is older than 24 hours. Fail-closed: only voice-messages/ and
donation-media/ are listed, only keys matching the server's upload pattern are considered, an object is kept when
it is younger than 24 hours by EITHER its LastModified or the time in its key, and when ANY donation's
voice_message_url or media_url ends in its key (whatever the host: a legacy or not-yet-rewritten URL protects its
object too). A failed listing, a failed reference query or an unusable public base deletes nothing. Paid or
otherwise referenced media is kept indefinitely (a pending or failed donation protects its file too: a late payment
can still complete it). Checkout refuses an upload older than 23 hours (app.payments.rules), and the references are
read again right before each delete.

Unreferenced soundboard objects (owner 2026-12-05): soundboards/<slug>/<uuid>.<ext> older than 24 hours that no
creator or platform slot and no donation names. Reported only, until the operator names this environment's bucket in
HYPERCHAT_SOUNDBOARD_CLEANUP_DELETE_BUCKET. Nothing is deleted when a slot references an object of this bucket that
the listing lacks, or when no slot references this bucket at all (a wrong, restored or not yet loaded database).
Media is not backed up: a deleted object is gone. Every media step only reports unless
HYPERCHAT_MEDIA_CLEANUP_HOLD=false.
"""

import re
import sys
from datetime import UTC, datetime, timedelta

from app.audio.silence import ensure_silence
from app.core.config import Settings
from app.core.errors import ApiError
from app.kyc.enforcement import EnforcementRepository, EnforcementService
from app.kyc.witness import KycWitness
from app.onboarding.images import cleanup_images
from app.security.audit import security_event
from app.soundboard.repository import REFERENCED_KEYS
from app.storage.r2 import (GENERATED_KEY, LEGACY_TTS_KEY, MAX_LISTED_UPLOADS, SOUNDBOARD_KEY, SOUNDBOARD_PREFIX,
                            UPLOAD_KEY, UPLOAD_PREFIXES, StorageError, build_object_store)

UPLOAD_RETENTION = timedelta(hours=24)
RECHECK_CHUNK = 100  # references are read again for this many objects at a time, right before deleting them
_KEY_TIME = re.compile(r"_([0-9]{13})_[0-9a-f]{32}\.[a-z]+\Z")
# The key at the end of a stored donation URL (optional query/fragment), whatever the host.
_REFERENCED = """
    SELECT k FROM unnest(%s::text[]) AS k
    WHERE k IN (SELECT substring(u FROM '((?:voice-messages|donation-media)/[^/?#]+)(?:[?#].*)?$')
                FROM (SELECT voice_message_url AS u FROM public.donations WHERE voice_message_url IS NOT NULL
                      UNION ALL
                      SELECT media_url FROM public.donations WHERE media_url IS NOT NULL) urls)
"""

# Slot URLs that point into THIS environment's bucket (the isolation / completeness check).
_SOUNDBOARD_SLOT_URLS = """
    SELECT u FROM (
        SELECT unnest(ARRAY[audio_url, image_url]) AS u FROM public.streamer_soundboard_slots
        UNION ALL
        SELECT unnest(ARRAY[audio_url, image_url]) FROM public.platform_soundboard_slots) slots
    WHERE starts_with(u, %s)
"""

RULES: dict[str, tuple[str, str]] = {
    "sessions": ("public.sessions",
                 "revoked_at < now() - interval '7 days' OR absolute_expires_at < now() - interval '7 days' "
                 "OR idle_expires_at < now() - interval '7 days'"),
    "request_nonces": ("public.request_nonces", "expires_at < now()"),
    "rate_limits": ("public.rate_limits", "window_start < now() - interval '1 day'"),
    # Migration 0051: applications whose email was never confirmed 7 days after they were submitted (their links go
    # with them; an unconfirmed one has no events or invite).
    "signup_confirm_tokens": ("public.signup_confirm_tokens", "expires_at < now() - interval '1 day'"),
    "unconfirmed_signups": ("public.user_signups",
                            "email_confirmed_at IS NULL AND created_at < now() - interval '7 days'"),
    "user_invites": ("public.user_invites",
                     "accepted_at IS NULL AND (revoked_at < now() - interval '30 days' "
                     "OR expires_at < now() - interval '30 days')"),
    # Phase 8: the TTS moderation audit (legacy kept 90 days). Finished jobs: PURGES below.
    "tts_moderation_audit": ("public.tts_moderation_audit", "created_at < now() - interval '90 days'"),
    # Phase 7: the Razorpay order -> donation index (legacy cron cleanup-order-lookup: daily, 30 days). A webhook
    # for an older order still resolves through donations.provider_order_id (PaymentRepository.by_provider_order).
    "order_lookup": ("public.order_lookup", "created_at < now() - interval '30 days'"),
    # Phase 11: bot button rows a week after they expired; delivery records after 30 days.
    "telegram_callback_mapping": ("public.telegram_callback_mapping", "expires_at < now() - interval '7 days'"),
    "discord_callback_mapping": ("public.discord_callback_mapping", "expires_at < now() - interval '7 days'"),
    "moderator_notifications": ("public.moderator_notifications", "created_at < now() - interval '30 days'"),
}
# Migration 0054: the runtime roles cannot DELETE jobs or outbox rows; these definers apply the same rules as the owner.
# Finished jobs after 30 days (queued/running are never touched); finished realtime outbox rows 7 days after their
# creation (pending/publishing never; rows finish within minutes, so created_at dates them).
# Migration 0076 (OD-S01-3 a): the routing record's IP hash is cleared 90 days after the intent was created.
# Migration 0118: reset and verification links a day after they expired; this role cannot read or delete them.
PURGES = {"password_reset_tokens": "public.password_reset_tokens_purge",
          "user_email_tokens": "public.user_email_tokens_purge", "jobs": "public.jobs_purge",
          "realtime_outbox": "public.realtime_outbox_purge",
          "donation_intents_ip": "public.donation_intents_purge_ip"}


async def cleanup(connection_factory, *, dry_run: bool) -> dict[str, int]:
    """Delete (or with dry_run only count) expired rows, all in one transaction."""
    counts: dict[str, int] = {}
    async with connection_factory() as conn, conn.transaction(), conn.cursor() as cur:
        for name, (table, condition) in RULES.items():
            if dry_run:
                await cur.execute(f"SELECT count(*) FROM {table} WHERE {condition}")
                counts[name] = (await cur.fetchone())[0]
            else:
                if name == "sessions":  # one that an account's change holds waits for tomorrow, not the change for us
                    condition = f"id IN (SELECT id FROM {table} WHERE {condition} FOR UPDATE SKIP LOCKED)"
                await cur.execute(f"DELETE FROM {table} WHERE {condition}")
                counts[name] = cur.rowcount
        for name, function in PURGES.items():
            await cur.execute(f"SELECT {function}(%s)", (dry_run,))
            counts[name] = (await cur.fetchone())[0]
        # KYC PR3: Didit webhook receipts after 90 days, through the database (the API's role cannot DELETE them).
        await cur.execute("SELECT public.kyc_purge_webhook_receipts(%s)", (dry_run,))
        counts["kyc_webhook_events"] = (await cur.fetchone())[0]
        # KYC PR4: one audit row per grace grant that ran out (the expiry itself is the clock; nothing is deleted).
        await cur.execute("SELECT count(*) FROM public.kyc_grace_grants g WHERE g.revoked_at IS NULL "
                          "AND g.expires_at <= now() AND NOT EXISTS (SELECT 1 FROM public.kyc_enforcement_events e "
                          "WHERE e.grant_id = g.id AND e.action = 'grace_expired')" if dry_run
                          else "SELECT public.kyc_record_grace_expiries()")
        counts["kyc_grace_expiries"] = (await cur.fetchone())[0]
    return counts


async def _referenced(connection_factory, query: str, keys: list[str]) -> set[str]:
    async with connection_factory() as conn, conn.cursor() as cur:
        await cur.execute(query, (keys,))
        return {row[0] for row in await cur.fetchall()}


async def abandoned_soundboard(store, connection_factory, *, dry_run: bool,
                               now: datetime | None = None) -> dict[str, int]:
    """Delete (or with dry_run only count) soundboard objects older than 24 hours that nothing references. Raises
    (deleting nothing) when the public base is unusable, the listing fails or a first query fails. blocked = 1 means
    the database and the bucket do not match, so nothing was or would be deleted."""
    base = store.public_url("")
    if not (isinstance(base, str) and base.startswith("https://") and base.endswith("/") and len(base) > 9):
        raise StorageError("public_base_unusable")
    prefix = base + SOUNDBOARD_PREFIX
    # references first: an object a slot names now was written before this query, so the listing below holds it
    async with connection_factory() as conn, conn.cursor() as cur:
        await cur.execute(_SOUNDBOARD_SLOT_URLS, (prefix,))
        slot_keys = {row[0][len(base):] for row in await cur.fetchall()}
    listed = await store.list_soundboard()
    cutoff = (now or datetime.now(UTC)) - UPLOAD_RETENTION
    counts = {"scanned": len(listed), "kept_unrecognized": 0, "kept_too_new": 0, "kept_referenced": 0, "eligible": 0,
              "eligible_bytes": 0, "deleted": 0, "delete_failed": 0,
              "listing_capped": int(len(listed) >= MAX_LISTED_UPLOADS),
              "referenced_missing": len(slot_keys - {o.key for o in listed}), "blocked": 0}
    candidates = []
    for obj in listed:
        if not SOUNDBOARD_KEY.match(obj.key):
            counts["kept_unrecognized"] += 1
        elif obj.last_modified.tzinfo is None or obj.last_modified > cutoff:
            counts["kept_too_new"] += 1
        else:
            candidates.append(obj)
    referenced = (await _referenced(connection_factory, REFERENCED_KEYS, [o.key for o in candidates])
                  if candidates else set())
    eligible = [o for o in candidates if o.key not in referenced]
    counts["kept_referenced"] = len(candidates) - len(eligible)
    counts["eligible"] = len(eligible)
    counts["eligible_bytes"] = sum(o.size for o in eligible)
    counts["blocked"] = int(bool(eligible) and (not slot_keys or counts["referenced_missing"] > 0))
    if dry_run or counts["blocked"]:
        return counts
    for start in range(0, len(eligible), RECHECK_CHUNK):
        chunk = eligible[start:start + RECHECK_CHUNK]
        try:
            named = await _referenced(connection_factory, REFERENCED_KEYS, [o.key for o in chunk])
        except Exception:  # noqa: BLE001 - cannot tell: keep them; the run exits 1
            counts["delete_failed"] += len(chunk)
            continue
        for obj in chunk:
            if obj.key in named:  # named since the scan
                counts["eligible"] -= 1
                counts["eligible_bytes"] -= obj.size
                counts["kept_referenced"] += 1
                continue
            try:
                await store.delete_object(obj.key)
                counts["deleted"] += 1
            except (StorageError, ValueError):
                counts["delete_failed"] += 1
    return counts


async def abandoned_uploads(store, connection_factory, *, dry_run: bool,
                            now: datetime | None = None) -> dict[str, int]:
    """Delete (or with dry_run only count) donor uploads older than 24 hours that no donation references. Raises
    (deleting nothing) when the public base is unusable, a listing fails or the reference query fails. One failed
    delete does not stop the others: it is counted in delete_failed."""
    base = store.public_url("")
    if not (isinstance(base, str) and base.startswith("https://") and base.endswith("/") and len(base) > 9):
        raise StorageError("public_base_unusable")
    cutoff = (now or datetime.now(UTC)) - UPLOAD_RETENTION
    listed = []
    for prefix in UPLOAD_PREFIXES:  # every listing first: a failure here deletes nothing
        found = await store.list_uploads(prefix)
        listed.append((prefix, found))
    counts = {"scanned": 0, "kept_unrecognized": 0, "kept_too_new": 0, "kept_referenced": 0, "eligible": 0,
              "deleted": 0, "delete_failed": 0, "listing_capped": 0}
    candidates = []
    for _prefix, found in listed:
        counts["scanned"] += len(found)
        counts["listing_capped"] += len(found) >= MAX_LISTED_UPLOADS
        for obj in found:
            m = _KEY_TIME.search(obj.key) if UPLOAD_KEY.match(obj.key) else None
            if m is None:
                counts["kept_unrecognized"] += 1
                continue
            written = datetime.fromtimestamp(int(m.group(1)) / 1000, UTC)
            if obj.last_modified.tzinfo is None or obj.last_modified > cutoff or written > cutoff:
                counts["kept_too_new"] += 1
                continue
            candidates.append(obj.key)
    referenced: set[str] = set()
    if candidates:
        async with connection_factory() as conn, conn.cursor() as cur:
            await cur.execute(_REFERENCED, (candidates,))
            referenced = {row[0] for row in await cur.fetchall()}
    eligible = [key for key in candidates if key not in referenced]
    counts["kept_referenced"] = len(candidates) - len(eligible)
    counts["eligible"] = len(eligible)
    if dry_run:
        return counts
    for start in range(0, len(eligible), RECHECK_CHUNK):
        chunk = eligible[start:start + RECHECK_CHUNK]
        try:
            named = await _referenced(connection_factory, _REFERENCED, chunk)  # named since the scan: keep
        except Exception:  # noqa: BLE001 - cannot tell: keep them, and report the run as failed
            counts["delete_failed"] += len(chunk)
            continue
        for key in chunk:
            if key in named:
                counts["eligible"] -= 1
                counts["kept_referenced"] += 1
                continue
            try:
                await store.delete_upload(key)
                counts["deleted"] += 1
            except (StorageError, ValueError):
                counts["delete_failed"] += 1
    return counts


async def legacy_tts_audio(store, connection_factory, *, delete: bool) -> dict[str, int]:
    """Generated audio still at the pre-keyed name tts-audio/<creator>/<donation>.mp3 (security audit run-4 NV4-6):
    derivable from two ids an OBS token holder learns, on a public bucket. Counts them (and their bytes) and the
    donations whose tts_audio_url names one in this bucket; never reads an object. With delete: first points those
    donations at the silence object (an alert replay plays silence, never a 404), then deletes exactly the listed
    pre-keyed objects. Keyed (#183) and unrecognized names are never touched. Raises (changing nothing) when the
    public base is unusable or the listing fails."""
    base = store.public_url("")
    if not (isinstance(base, str) and base.startswith("https://") and base.endswith("/") and len(base) > 9):
        raise StorageError("public_base_unusable")
    listed = await store.list_tts_audio()  # the whole listing first: a failure here changes nothing
    legacy = [o for o in listed if LEGACY_TTS_KEY.match(o.key)]
    counts = {"scanned": len(listed), "keyed_kept": sum(1 for o in listed if GENERATED_KEY.match(o.key)),
              "unrecognized_kept": 0, "legacy": len(legacy), "legacy_bytes": sum(o.size for o in legacy),
              "referencing_donations": 0, "repointed_to_silence": 0, "deleted": 0, "delete_failed": 0,
              "listing_capped": int(len(listed) >= MAX_LISTED_UPLOADS)}
    counts["unrecognized_kept"] = counts["scanned"] - counts["keyed_kept"] - counts["legacy"]
    urls = [store.public_url(o.key) for o in legacy]
    async with connection_factory() as conn, conn.cursor() as cur:
        await cur.execute("SELECT count(*) FROM public.donations WHERE tts_audio_url = ANY(%s::text[])", (urls,))
        counts["referencing_donations"] = (await cur.fetchone())[0]
    if not delete or not legacy:
        return counts
    silence = await ensure_silence(store)
    async with connection_factory() as conn, conn.transaction(), conn.cursor() as cur:  # references, then objects
        await cur.execute("UPDATE public.donations SET tts_audio_url = %s WHERE tts_audio_url = ANY(%s::text[])",
                          (silence, urls))
        counts["repointed_to_silence"] = cur.rowcount
    for obj in legacy:
        try:
            await store.delete_legacy_tts(obj.key)
            counts["deleted"] += 1
        except (StorageError, ValueError):
            counts["delete_failed"] += 1
    return counts


_UPLOAD_USAGE = """
    SELECT r.endpoint, r.request_count, s.streamer_slug FROM public.rate_limits r
    LEFT JOIN public.streamers s ON r.ip_address = 'creator:' || s.id::text
    WHERE r.endpoint = %s AND r.window_start > now() - make_interval(secs => %s)
    ORDER BY r.request_count DESC
"""


async def upload_usage(settings: Settings, connection_factory) -> int:
    """Read-only: the current report-only upload quota windows (app.uploads.service.UploadLimits)."""
    windows = (("upload:all:hour", 3600, settings.upload_global_hourly_quota, "uploads, all creators, hour"),
               ("upload:creator:hour", 3600, settings.upload_creator_hourly_quota, "uploads per creator, hour"),
               ("upload:creator:day-kib", 86400, settings.upload_creator_daily_mb_quota * 1024,
                "KiB per creator, day"))
    print(f"upload usage ({settings.db_label}); quotas are report-only")
    async with connection_factory() as conn, conn.cursor() as cur:
        for bucket, window, limit, label in windows:
            await cur.execute(_UPLOAD_USAGE, (bucket, window))
            rows = await cur.fetchall()
            print(f"{label}: quota {limit}, active windows {len(rows)}, over quota {sum(r[1] > limit for r in rows)}")
            for _bucket, count, slug in rows[:10]:
                print(f"  {slug or 'all'}: {count}")
    return 0


async def run_cleanup(settings: Settings, connection_factory, *, dry_run: bool, store=None) -> int:
    try:
        counts = await cleanup(connection_factory, dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001 - report the failure class only, never connection details
        print(f"cleanup failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    witness_failed = False
    if not dry_run and settings.kyc_witness_path:  # KYC PR4: witness changes committed but not yet recorded
        try:
            await EnforcementService(EnforcementRepository(connection_factory),
                                     KycWitness(settings.kyc_witness_path)).sync_witness(action="daily_sync")
        except ApiError as exc:  # recorded as a security event; the rest of the cleanup still runs, exit code 1
            print(f"kyc witness: not written ({exc.reason})", file=sys.stderr)
            witness_failed = True
    verb = "would delete" if dry_run else "deleted"
    print(f"cleanup ({settings.db_label}): " + ", ".join(f"{name} {verb} {n}" for name, n in counts.items()))
    if not dry_run:
        security_event("maintenance_cleanup", level=20, count=sum(counts.values()))
    store = store or build_object_store(settings)
    if store is None:
        print("abandoned uploads: skipped (R2 not configured)")
        return 1 if witness_failed else 0
    if settings.media_cleanup_hold and not dry_run:
        print("media cleanup: HELD (HYPERCHAT_MEDIA_CLEANUP_HOLD is not false): reporting only, no object is deleted")
    media_dry_run = dry_run or settings.media_cleanup_hold
    try:
        uploads = await abandoned_uploads(store, connection_factory, dry_run=media_dry_run)
    except Exception as exc:  # noqa: BLE001 - nothing was deleted; the failure class only
        reason = str(exc)[:64] if isinstance(exc, StorageError) else type(exc).__name__  # reason codes only
        print(f"abandoned uploads: failed before deleting anything ({reason})", file=sys.stderr)
        return 1
    label = "dry run" if media_dry_run else "done"
    print(f"abandoned uploads ({label}): " + ", ".join(f"{k} {v}" for k, v in uploads.items())
          + (f", would delete {uploads['eligible']}" if media_dry_run else ""))
    if not media_dry_run:
        security_event("maintenance_upload_cleanup", level=20 if not uploads["delete_failed"] else 30,
                       count=uploads["deleted"], reason=f"failed={uploads['delete_failed']}")
    soundboard_failed = False
    enabled = bool(settings.soundboard_cleanup_delete_bucket) \
        and settings.soundboard_cleanup_delete_bucket == settings.r2_bucket
    delete = enabled and not media_dry_run
    try:
        sounds = await abandoned_soundboard(store, connection_factory, dry_run=not delete)
    except Exception as exc:  # noqa: BLE001 - nothing was deleted; the later steps still run
        reason = str(exc)[:64] if isinstance(exc, StorageError) else type(exc).__name__
        print(f"soundboard cleanup: failed before deleting anything ({reason})", file=sys.stderr)
        soundboard_failed = True
    else:
        mode = "done" if delete else "report only" if enabled else "report only, deletion not enabled"
        print(f"soundboard cleanup ({mode}): " + ", ".join(f"{k} {v}" for k, v in sounds.items()))
        if delete:
            security_event("maintenance_soundboard_cleanup", level=30 if sounds["delete_failed"] or sounds["blocked"]
                           else 20, count=sounds["deleted"],
                           reason=f"failed={sounds['delete_failed']} blocked={sounds['blocked']}")
        soundboard_failed = bool(sounds["delete_failed"] or sounds["listing_capped"] or (delete and sounds["blocked"]))
    try:  # migration 0039: superseded (after 30 days) and failed creator image objects, tracked by their rows
        images = await cleanup_images(store, connection_factory, dry_run=media_dry_run)
    except Exception as exc:  # noqa: BLE001 - the failure class only; rows not reached stay for the next run
        print(f"creator images: failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    print(f"creator images ({label}): " + ", ".join(f"{k} {v}" for k, v in images.items()))
    if not media_dry_run:
        security_event("maintenance_creator_image_cleanup", level=20 if not images["delete_failed"] else 30,
                       count=images["deleted"], reason=f"failed={images['delete_failed']}")
    return 1 if witness_failed or soundboard_failed or uploads["delete_failed"] or uploads["listing_capped"] or images["delete_failed"] else 0
