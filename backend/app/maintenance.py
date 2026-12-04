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
otherwise referenced media is kept indefinitely. A checkout naming an upload more than 24 hours old could race
with the cleanup; uploads are used within minutes (the grant lives 10), so this is accepted.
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
from app.storage.r2 import (GENERATED_KEY, LEGACY_TTS_KEY, MAX_LISTED_UPLOADS, UPLOAD_KEY, UPLOAD_PREFIXES, StorageError,
                            build_object_store)

UPLOAD_RETENTION = timedelta(hours=24)
_KEY_TIME = re.compile(r"_([0-9]{13})_[0-9a-f]{32}\.[a-z]+\Z")
# The key at the end of a stored donation URL (optional query/fragment), whatever the host.
_REFERENCED = """
    SELECT k FROM unnest(%s::text[]) AS k
    WHERE k IN (SELECT substring(u FROM '((?:voice-messages|donation-media)/[^/?#]+)(?:[?#].*)?$')
                FROM (SELECT voice_message_url AS u FROM public.donations WHERE voice_message_url IS NOT NULL
                      UNION ALL
                      SELECT media_url FROM public.donations WHERE media_url IS NOT NULL) urls)
"""

RULES: dict[str, tuple[str, str]] = {
    "sessions": ("public.sessions",
                 "revoked_at < now() - interval '7 days' OR absolute_expires_at < now() - interval '7 days' "
                 "OR idle_expires_at < now() - interval '7 days'"),
    "password_reset_tokens": ("public.password_reset_tokens", "expires_at < now() - interval '1 day'"),
    "request_nonces": ("public.request_nonces", "expires_at < now()"),
    "rate_limits": ("public.rate_limits", "window_start < now() - interval '1 day'"),
    # Migration 0051: verification links a day after they expired; applications whose email was never confirmed
    # 7 days after they were submitted (their links go with them; an unconfirmed one has no events or invite).
    "user_email_tokens": ("public.user_email_tokens", "expires_at < now() - interval '1 day'"),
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
PURGES = {"jobs": "public.jobs_purge", "realtime_outbox": "public.realtime_outbox_purge"}


async def cleanup(connection_factory, *, dry_run: bool) -> dict[str, int]:
    """Delete (or with dry_run only count) expired rows, all in one transaction."""
    counts: dict[str, int] = {}
    async with connection_factory() as conn, conn.transaction(), conn.cursor() as cur:
        for name, (table, condition) in RULES.items():
            if dry_run:
                await cur.execute(f"SELECT count(*) FROM {table} WHERE {condition}")
                counts[name] = (await cur.fetchone())[0]
            else:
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
    for key in candidates:
        if key in referenced:
            counts["kept_referenced"] += 1
            continue
        counts["eligible"] += 1
        if dry_run:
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
    try:
        uploads = await abandoned_uploads(store, connection_factory, dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001 - nothing was deleted; the failure class only
        reason = str(exc)[:64] if isinstance(exc, StorageError) else type(exc).__name__  # reason codes only
        print(f"abandoned uploads: failed before deleting anything ({reason})", file=sys.stderr)
        return 1
    label = "dry run" if dry_run else "done"
    print(f"abandoned uploads ({label}): " + ", ".join(f"{k} {v}" for k, v in uploads.items())
          + (f", would delete {uploads['eligible']}" if dry_run else ""))
    if not dry_run:
        security_event("maintenance_upload_cleanup", level=20 if not uploads["delete_failed"] else 30,
                       count=uploads["deleted"], reason=f"failed={uploads['delete_failed']}")
    try:  # migration 0039: superseded (after 30 days) and failed creator image objects, tracked by their rows
        images = await cleanup_images(store, connection_factory, dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001 - the failure class only; rows not reached stay for the next run
        print(f"creator images: failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    print(f"creator images ({label}): " + ", ".join(f"{k} {v}" for k, v in images.items()))
    if not dry_run:
        security_event("maintenance_creator_image_cleanup", level=20 if not images["delete_failed"] else 30,
                       count=images["deleted"], reason=f"failed={images['delete_failed']}")
    return 1 if witness_failed or uploads["delete_failed"] or uploads["listing_capped"] or images["delete_failed"] else 0
