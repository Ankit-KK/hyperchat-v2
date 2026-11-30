"""Operator alert delivery: python -m app.alert_delivery (deploy/systemd/hyperchat-alert-delivery.service).

Migration 0054: alerts are delivered by their own process, OS user and database role (HYPERCHAT_DB_USER=
hyperchat_alertdelivery), whose only rights are system_alert_claim and system_alert_delivered. The API and worker
credential (hyperchat_app) can therefore never mark an alert delivered, give it up or send it again. The worker keeps
recording alerts (app.alerts.AlertNotifier with scan=True, no delivery).

Delivered only with a channel and the Discord bot token; outside production only to a channel on
HYPERCHAT_BOT_RECIPIENT_ALLOWLIST (D13). Without them it exits 1: there is nothing for it to do.
"""

import asyncio
import logging
import signal

from app.alerts import AlertNotifier, Alerts
from app.bots.clients import DiscordClient
from app.bots.notify import allowed
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.db.pool import Database

log = logging.getLogger("hyperchat.alerts")
ROLE = "hyperchat_alertdelivery"


def build_delivery(settings: Settings, connection_factory) -> AlertNotifier | None:
    channel, token = settings.alert_discord_channel_id, settings.discord_bot_token
    token = token.get_secret_value().strip() if token is not None else ""
    if channel and not allowed(settings.bot_recipients, channel):
        log.warning("alert channel not allow-listed: nothing is delivered", extra={"reason": "not_allowlisted"})
        return None
    if not (channel and token):
        return None
    return AlertNotifier(Alerts(connection_factory), discord=DiscordClient(token), channel_id=channel,
                         app_env=settings.app_env, interval=settings.alert_poll_seconds, scan=False)


async def run(settings: Settings, stop: asyncio.Event | None = None) -> int:
    if settings.db_user != ROLE:  # fail closed: never deliver with the API's credential
        log.error("alert delivery needs its own role", extra={"reason": "wrong_db_user"})
        return 2
    stop = stop or asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    db = Database(settings)
    await db.open()
    if not db.enabled:
        log.error("alert delivery needs the database", extra={"reason": "database_disabled"})
        return 1
    try:
        delivery = build_delivery(settings, db.connection)
        if delivery is None:
            log.error("alert delivery not configured", extra={"reason": "no_channel_or_token"})
            return 1
        await delivery.run(stop)
    finally:
        await db.close()
    return 0


def main() -> int:
    settings = get_settings()
    configure_logging(settings.log_level)
    return asyncio.run(run(settings))


if __name__ == "__main__":
    raise SystemExit(main())
