"""Operator alert delivery: python -m app.alert_delivery (deploy/systemd/hyperchat-alert-delivery.service).

Migration 0054: alerts are delivered by their own process, OS user and database role (HYPERCHAT_DB_USER=
hyperchat_alertdelivery), whose only rights are the claim and delivered definers (0054, 0107). The API and worker
credential (hyperchat_app) can therefore never mark an alert delivered, give it up or send it again. The worker keeps
recording alerts (app.alerts.AlertNotifier with scan=True, no delivery).

Delivered only with a channel and the Discord bot token; outside production only to a channel on
HYPERCHAT_BOT_RECIPIENT_ALLOWLIST (D13). Without them it exits 1: there is nothing for it to do.

The bot token: under systemd LoadCredential= (CREDENTIALS_DIRECTORY set; the DEV drop-in
deploy/systemd/hyperchat-alert-delivery.service.d/payment-alert-bot.conf) ONLY from the credential discord-bot-token,
and HYPERCHAT_DISCORD_BOT_TOKEN must then be absent, so a leftover copy of the API bot's token can never post alerts.
Otherwise HYPERCHAT_DISCORD_BOT_TOKEN, as before. With HYPERCHAT_ALERT_DISCORD_BOT_ID set, startup asks Discord
(GET /users/@me) whose token it is and refuses any other bot; while Discord cannot be reached the process stays up,
sends nothing and asks again. Every refusal exits 2 with a reason code, never the value.
"""

import asyncio
import logging
import os
import re
import signal
import stat

from app.alerts import AlertNotifier, Alerts
from app.bots.clients import DiscordClient
from app.bots.notify import allowed
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.db.pool import Database
from app.jobs.retry import Permanent, Retryable

log = logging.getLogger("hyperchat.alerts")
ROLE = "hyperchat_alertdelivery"
CREDENTIAL = "discord-bot-token"  # the name in LoadCredential=discord-bot-token:<file>
ENV_TOKEN = "HYPERCHAT_DISCORD_BOT_TOKEN"
TOKEN_SHAPE = re.compile(r"[A-Za-z0-9._-]{20,200}")  # one word in Discord's token alphabet; never echoed
BOT_CHECK_FIRST_WAIT, BOT_CHECK_MAX_WAIT = 1.0, 300.0  # seconds between two checks: doubled up to the second value
BOT_CHECK_MAX_ASKED = 3600.0  # the longest wait a 429 may ask for (as 0107's channel wait)


class Refused(Exception):
    """Startup refused (exit 2). Carries a reason code only: never a token, a file's content or a response body."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def bot_token(settings: Settings, environ=os.environ) -> str:
    """The bot token: from the systemd credential when CREDENTIALS_DIRECTORY is set, otherwise from the setting."""
    directory = environ.get("CREDENTIALS_DIRECTORY")
    if directory is None:
        token = settings.discord_bot_token
        return token.get_secret_value().strip() if token is not None else ""
    # fail closed: with the credential, any environment copy (e.g. the API bot's, left in the env file) is an error
    if settings.discord_bot_token is not None or any(key.upper() == ENV_TOKEN for key in environ):
        raise Refused("credential_and_env_token")
    if not os.path.isabs(directory):
        raise Refused("credential_directory_invalid")
    path = os.path.join(directory, CREDENTIAL)
    try:
        info = os.stat(path)
    except FileNotFoundError:
        raise Refused("credential_missing") from None
    except OSError:
        raise Refused("credential_unreadable") from None
    if not stat.S_ISREG(info.st_mode):
        raise Refused("credential_not_regular")
    try:
        with open(path, "rb") as f:
            raw = f.read(4097)
    except OSError:
        raise Refused("credential_unreadable") from None
    try:
        value = raw.decode("ascii")
    except UnicodeDecodeError:
        raise Refused("credential_malformed") from None
    value = value.removesuffix("\n")  # exactly one trailing newline, as the owner's file has
    if not value:
        raise Refused("credential_empty")
    if "\n" in value or "\r" in value:
        raise Refused("credential_multiline")
    if len(raw) > 4096 or not TOKEN_SHAPE.fullmatch(value):
        raise Refused("credential_malformed")
    return value


async def _wait(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except TimeoutError:
        pass


async def check_bot(discord: DiscordClient, expected_id: str, stop: asyncio.Event, wait=_wait) -> bool:
    """Refuse (wrong_bot) unless the token belongs to bot expected_id: GET /users/@me, repeated with a growing pause
    while Discord cannot be reached (429, 5xx, timeout, network); any other error refuses too. False: stopped before Discord
    answered."""
    pause = BOT_CHECK_FIRST_WAIT
    while not stop.is_set():
        try:
            me = await discord.call("GET", "/users/@me")
        except Retryable as exc:
            # pause first: max() then ignores a NaN
            seconds = max(pause, min(exc.retry_after or 0.0, BOT_CHECK_MAX_ASKED))
            log.warning("alert delivery waits: Discord did not confirm the bot", extra={"reason": exc.reason,
                                                                                       "wait_s": seconds})
            await wait(stop, seconds)
            pause = min(pause * 2, BOT_CHECK_MAX_WAIT)
        except Permanent:
            raise Refused("bot_check_rejected") from None
        else:
            if not isinstance(me, dict) or str(me.get("id", "")) != expected_id:
                raise Refused("wrong_bot")
            return True
    return False


def build_delivery(settings: Settings, connection_factory, environ=os.environ) -> AlertNotifier | None:
    token = bot_token(settings, environ)  # first: a refused credential exits 2 whatever else is configured
    channel = settings.alert_discord_channel_id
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
        if not settings.alert_discord_bot_id or await check_bot(delivery.discord, settings.alert_discord_bot_id, stop):
            await delivery.run(stop)
    except Refused as exc:
        log.error("alert delivery refused to start", extra={"reason": exc.reason})
        return 2
    finally:
        await db.close()
    return 0


def main() -> int:
    settings = get_settings()
    configure_logging(settings.log_level)
    return asyncio.run(run(settings))


if __name__ == "__main__":
    raise SystemExit(main())
