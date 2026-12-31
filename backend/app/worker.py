"""The background worker: python -m app.worker (deploy/systemd/hyperchat-worker.service).

Reads the same environment as the API (EnvironmentFile), connects as the same DML-only role (hyperchat_app,
D6; the automatic invitations also open hyperchat_lifecycle, migration 0038) and processes donation_audio and voice_transcription jobs with HYPERCHAT_WORKER_CONCURRENCY slots.
Next to them, one loop publishes the realtime outbox to Pusher (Phase 9, app.realtime.publisher); while
HYPERCHAT_REALTIME_ENABLED is false it only marks events 'skipped'. A third loop records payment-hold alerts (app.alerts,
docs/alerting.md; delivery is app.alert_delivery under its own role, migration 0054); failed jobs are recorded too.
With HYPERCHAT_AUTO_INVITE_ENABLED=true and the `onboarding` email category active, a fourth loop invites
approved creator applicants (app.onboarding.auto_invite, docs/onboarding.md). With the lifecycle role configured, a
fifth loop activates creators that meet every onboarding condition, only while the database's operator switch is on
(app.onboarding.auto_activate, migration 0042). One loop always runs for the stored emails (activation, Partner
applications; app.email_delivery, migration 0112): without active onboarding email it only records. The ECB exchange
rates are no longer fetched here: since migration 0065 (F-1) only hyperchat_rates may record them, so they run as
their own unit (python -m app.public.exchange_rates, deploy/systemd/hyperchat-rates.*).
With HYPERCHAT_FRONTEND_REVALIDATE_URL and _SECRET set, a sixth loop asks the Next.js app to revalidate the pages of
creators that changed (G7, app.public.revalidate). A last loop asks the
database hourly whether the rates are stale (exchange_rates_check_stale, 0065), so a stopped rates unit is noticed; two more
do the same for settlement syncs (0099) and write down ended clearances of agency transfers (app.agency.clearance_ends).
Paid providers are only constructed when HYPERCHAT_AUDIO_PROVIDERS_ENABLED=true and their key is set (D7);
otherwise donation audio resolves to the silent fallback and transcription jobs fail as unavailable.
SIGTERM/SIGINT stop it gracefully (see app.jobs.runner). Logs carry names and reason codes only.
"""

import asyncio
import logging
import signal

import httpx

from app.admin.applications import ApplicationRepository
from app.agency.clearance_ends import ends_watch
from app.alerts import AlertNotifier, Alerts
from app.audio.handlers import DonationAudioHandler, VoiceTranscriptionHandler
from app.audio.providers import ElevenLabsProvider, MiniMaxProvider, SarvamProvider
from app.audio.repository import AudioRepository
from app.audio.silence import ensure_silence
from app.bots.clients import DiscordClient, TelegramClient
from app.bots.notify import ModeratorNotifyHandler
from app.auth.email import sender_from_settings
from app.bots.repository import BotRepository
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.db.pool import Database, single_connection_factory
from app.email_delivery import EmailDeliverer
from app.jobs.queue import JobQueue
from app.jobs.runner import Worker
from app.onboarding.auto_activate import AutoActivator
from app.onboarding.auto_invite import AutoInviter
from app.payments.accounts import PaymentAccounts
from app.ledger.settlement_sync import stale_watch as settlement_stale_watch
from app.public.exchange_rates import stale_watch
from app.public.revalidate import Revalidator
from app.realtime.outbox import OutboxQueue
from app.realtime.payloads import Renderer, RealtimeRepository
from app.realtime.publisher import OutboxPublisher
from app.realtime.pusher import PusherApps, PusherClient
from app.storage.r2 import StorageError, build_object_store

log = logging.getLogger("hyperchat.worker")


def build_handlers(settings: Settings, connection_factory, store) -> dict:
    enabled = settings.audio_providers_enabled
    minimax_key, el_key, sarvam_key = (settings.provider_key(n) for n in ("minimax", "elevenlabs", "sarvam"))
    elevenlabs = ElevenLabsProvider(el_key) if enabled and el_key else None
    speech = {}
    if enabled and minimax_key:
        speech["minimax"] = MiniMaxProvider(minimax_key)
    if elevenlabs:
        speech["elevenlabs"] = elevenlabs
    moderation_key = settings.tts_moderation_hash_key.get_secret_value().strip() \
        if settings.tts_moderation_hash_key is not None else ""
    repo = AudioRepository(connection_factory)
    handlers = {
        "voice_transcription": VoiceTranscriptionHandler(
            repo, store, SarvamProvider(sarvam_key) if enabled and sarvam_key else None),
    }
    # Phase 11: moderator notifications. Clients only exist when bots are enabled and the platform is configured
    # (D13); otherwise every job finishes as skipped (bots_disabled) without sending anything.
    telegram = (TelegramClient(settings.telegram_bot_token.get_secret_value().strip())
                if settings.bots_enabled and settings.telegram_configured else None)
    discord = (DiscordClient(settings.discord_bot_token.get_secret_value().strip())
               if settings.bots_enabled and settings.discord_configured else None)
    handlers["moderator_notify"] = ModeratorNotifyHandler(
        BotRepository(connection_factory), telegram=telegram, discord=discord,
        enabled=settings.bots_enabled and (telegram is not None or discord is not None),
        recipients=settings.bot_recipients, frontend_url=settings.dashboard_link_url,
        public_base=settings.r2_public_base if store is not None else None, creators=settings.bot_creators,
        store=store)
    if store is not None:  # donation audio needs R2 (generated audio and the silence object)
        handlers["donation_audio"] = DonationAudioHandler(
            repo, store, speech=speech, sound_effects=elevenlabs, music=elevenlabs, moderation_key=moderation_key,
            default_voice=settings.minimax_default_voice_id, providers_enabled=enabled)
    return handlers


def build_auto_inviter(settings: Settings, connection_factory) -> AutoInviter | None:
    """The automatic invitation loop, or None while it is off or could not send (docs/onboarding.md)."""
    if not settings.auto_invite_enabled:
        return None
    if settings.email_backend != "resend" or "onboarding" not in settings.email_categories:
        log.warning("automatic invitations not started", extra={"reason": "onboarding_email_inactive"})
        return None
    if not settings.db_lifecycle_user:  # migration 0038: the invitation is issued on hyperchat_lifecycle
        log.warning("automatic invitations not started", extra={"reason": "lifecycle_role_unset"})
        return None
    lifecycle = single_connection_factory(settings.db_conninfo(role="lifecycle"))
    return AutoInviter(ApplicationRepository(connection_factory, lifecycle), sender_from_settings(settings),
                       Alerts(connection_factory),
                       frontend_url=settings.auth_link_url, ttl_days=settings.invite_ttl_days,
                       poll_seconds=settings.auto_invite_poll_seconds)


def build_auto_activator(settings: Settings, connection_factory) -> AutoActivator | None:
    """The automatic activation loop (migration 0042), or None without the lifecycle role. It runs always and does
    nothing while the database's operator switch is off."""
    if not settings.db_lifecycle_user:
        log.warning("automatic activation not started", extra={"reason": "lifecycle_role_unset"})
        return None
    accounts = frozenset(PaymentAccounts.from_settings(settings).summary()["payments"])  # as admin activation checks
    return AutoActivator(connection_factory, single_connection_factory(settings.db_conninfo(role="lifecycle")),
                         accounts, poll_seconds=settings.auto_activation_poll_seconds)


def build_email_deliverer(settings: Settings, connection_factory) -> EmailDeliverer:
    """The stored emails (migration 0112): always collected, sent only while the onboarding category is active."""
    return EmailDeliverer(connection_factory, sender_from_settings(settings),
                          active=settings.email_backend == "resend" and "onboarding" in settings.email_categories,
                          hash_key=settings.auth_secret.get_secret_value() if settings.auth_secret else "",
                          dashboard_url=settings.dashboard_link_url, public_url=settings.public_link_url)


def build_notifier(settings: Settings, connection_factory) -> AlertNotifier:
    """Operator alerts (docs/alerting.md): the worker records payment-hold alerts only. Delivery is app.alert_delivery,
    under its own database role (migration 0054): this role cannot mark an alert delivered."""
    return AlertNotifier(Alerts(connection_factory), discord=None, channel_id=None, app_env=settings.app_env,
                         interval=settings.alert_poll_seconds, scan=True)


def build_revalidator(settings: Settings, connection_factory) -> Revalidator | None:
    """The frontend revalidation loop (G7), or None while it is not configured."""
    if not settings.frontend_revalidate_configured:
        return None
    client = httpx.AsyncClient(timeout=httpx.Timeout(connect=3.0, read=5.0, write=3.0, pool=3.0), trust_env=False,
                               headers={"User-Agent": "HyperChat-revalidate/1.0"})  # run-6: never a proxy (Bearer)
    return Revalidator(connection_factory, client, url=settings.frontend_revalidate_url,
                       secret=settings.frontend_revalidate_secret.get_secret_value().strip(),
                       poll_seconds=settings.frontend_revalidate_poll_seconds)


def build_publisher(settings: Settings, connection_factory) -> OutboxPublisher:
    return OutboxPublisher(OutboxQueue(connection_factory),
                           Renderer(RealtimeRepository(connection_factory),
                                    admin_session_hours=(settings.admin_session_idle_hours,
                                                         settings.admin_session_absolute_hours)),
                           PusherClient(), PusherApps.from_settings(settings), enabled=settings.realtime_enabled,
                           rate=settings.realtime_publish_rate)


async def run(settings: Settings, stop: asyncio.Event | None = None) -> int:
    stop = stop or asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):  # e.g. Windows development machines
            pass
    db = Database(settings)
    await db.open()
    if not db.enabled:
        log.error("worker needs the database", extra={"reason": "database_disabled"})
        return 1
    try:
        store = build_object_store(settings)
        if store is not None:
            try:
                await ensure_silence(store)
            except StorageError as exc:  # retried by the jobs themselves; never fatal at start
                log.warning("silence object not ensured", extra={"reason": str(exc)})
        handlers = build_handlers(settings, db.connection, store)
        log.info("worker configuration", extra={
            "release": settings.release, "db_label": settings.db_label, "concurrency": settings.worker_concurrency,
            "providers_enabled": settings.audio_providers_enabled, "providers": settings.audio_provider_names(),
            "r2_configured": store is not None, "r2_signing_configured": settings.r2_signing_configured, "moderation_key_set": bool(settings.tts_moderation_hash_key),
            "kinds": sorted(handlers), "bots_enabled": settings.bots_enabled,
            "telegram_configured": settings.telegram_configured, "discord_configured": settings.discord_configured})
        publisher = build_publisher(settings, db.connection)
        log.info("realtime configuration", extra={
            "realtime_enabled": settings.realtime_enabled, "pusher_groups": settings.pusher_groups_configured,
            "pusher_invalid": settings.pusher_config_problems()})
        inviter = build_auto_inviter(settings, db.connection)
        activator = build_auto_activator(settings, db.connection)
        deliverer = build_email_deliverer(settings, db.connection)
        log.info("onboarding configuration", extra={"auto_invite_enabled": inviter is not None,
                                                    "auto_activation_loop": activator is not None})
        revalidator = build_revalidator(settings, db.connection)
        log.info("frontend revalidation configuration", extra={"revalidation_enabled": revalidator is not None})
        try:
            await asyncio.gather(
                Worker(JobQueue(db.connection), handlers, concurrency=settings.worker_concurrency,
                       on_failure=Alerts(db.connection).job_failed).run(stop),
                publisher.run(stop), build_notifier(settings, db.connection).run(stop), deliverer.run(stop),
                *([inviter.run(stop)] if inviter else []), *([activator.run(stop)] if activator else []),
                *([revalidator.run(stop)] if revalidator else []),
                stale_watch(db.connection, stop),  # migration 0065: the database alerts stale rates itself
                settlement_stale_watch(db.connection, stop),  # migration 0099 (A5): stale settlement syncs
                ends_watch(db.connection, stop))  # 9144: ended clearances of agency transfers, for the audit
        finally:
            if inviter is not None:
                await inviter.sender.aclose()
            await deliverer.sender.aclose()
            if revalidator is not None:
                await revalidator.client.aclose()
    finally:
        await db.close()
    return 0


def main() -> int:
    settings = get_settings()
    configure_logging(settings.log_level)
    return asyncio.run(run(settings))


if __name__ == "__main__":
    raise SystemExit(main())
