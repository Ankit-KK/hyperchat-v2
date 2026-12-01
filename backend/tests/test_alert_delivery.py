"""app.alert_delivery's bot token (systemd credential or environment) and its startup bot check. No database, no
network: Discord is a fake client or an httpx.MockTransport."""

import asyncio
import logging
import traceback
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr, ValidationError

import app.alert_delivery as ad
from app.alert_delivery import Refused, bot_token, build_delivery, check_bot
from app.bots.clients import DiscordClient
from app.core.config import Settings
from app.jobs.retry import Permanent, Retryable

TOKEN = "TEST-ONLY.alert-bot.credential-0123456789"  # token-shaped, not a real token
ENV_TOKEN = "TEST-ONLY.api-bot.env-token-9876543210"  # stands in for the API bot's token left in the env file
BOT = "123456789012345678"
CHANNEL = "234567890123456789"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in ("CREDENTIALS_DIRECTORY", "HYPERCHAT_DISCORD_BOT_TOKEN", "HYPERCHAT_ALERT_DISCORD_BOT_ID",
                "HYPERCHAT_ALERT_DISCORD_CHANNEL_ID", "HYPERCHAT_BOT_RECIPIENT_ALLOWLIST"):
        monkeypatch.delenv(key, raising=False)


def settings(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


def creds(tmp_path, content: bytes | None = TOKEN.encode() + b"\n") -> dict[str, str]:
    if content is not None:
        (tmp_path / "discord-bot-token").write_bytes(content)
    return {"CREDENTIALS_DIRECTORY": str(tmp_path)}


@pytest.mark.parametrize("content", [TOKEN.encode() + b"\n", TOKEN.encode()])
def test_the_credential_is_read_with_one_trailing_newline_removed(tmp_path, content):
    assert bot_token(settings(), creds(tmp_path, content)) == TOKEN


def test_build_delivery_posts_with_the_credential(tmp_path):
    cfg = settings(alert_discord_channel_id=CHANNEL, bot_recipient_allowlist=CHANNEL)
    delivery = build_delivery(cfg, None, creds(tmp_path))
    assert delivery.enabled and not delivery.scan and delivery.discord._token == TOKEN


def _directory(tmp_path):
    (tmp_path / "discord-bot-token").mkdir()
    return {"CREDENTIALS_DIRECTORY": str(tmp_path)}


@pytest.mark.parametrize("make, reason", [
    (lambda p: creds(p, None), "credential_missing"),
    (_directory, "credential_not_regular"),
    (lambda p: creds(p, b""), "credential_empty"),
    (lambda p: creds(p, b"\n"), "credential_empty"),
    (lambda p: creds(p, TOKEN.encode() + b"\n\n"), "credential_multiline"),
    (lambda p: creds(p, TOKEN.encode() + b"\n" + TOKEN.encode() + b"\n"), "credential_multiline"),
    (lambda p: creds(p, TOKEN.encode() + b"\r\n"), "credential_multiline"),
    (lambda p: creds(p, b"Bot " + TOKEN.encode() + b"\n"), "credential_malformed"),
    (lambda p: creds(p, b"HYPERCHAT_DISCORD_BOT_TOKEN=" + TOKEN.encode()), "credential_malformed"),
    (lambda p: creds(p, b"short\n"), "credential_malformed"),
    (lambda p: creds(p, b"x" * 5000), "credential_malformed"),
    (lambda p: creds(p, "TEST-ONLY-token-ééééééé".encode()), "credential_malformed"),
    (lambda p: {"CREDENTIALS_DIRECTORY": "relative/dir"}, "credential_directory_invalid"),
    (lambda p: {"CREDENTIALS_DIRECTORY": ""}, "credential_directory_invalid"),
])
def test_each_bad_credential_refuses_with_its_own_reason(tmp_path, make, reason):
    with pytest.raises(Refused) as exc:
        bot_token(settings(), make(tmp_path))
    assert exc.value.reason == reason and str(exc.value) == reason
    assert TOKEN not in str(exc.value) and exc.value.__cause__ is None


@pytest.mark.parametrize("extra", [{"HYPERCHAT_DISCORD_BOT_TOKEN": ENV_TOKEN}, {"HYPERCHAT_DISCORD_BOT_TOKEN": ""},
                                   {"hyperchat_discord_bot_token": ENV_TOKEN}])
def test_the_credential_beside_an_environment_token_refuses(tmp_path, extra):
    with pytest.raises(Refused, match="^credential_and_env_token$"):
        bot_token(settings(), {**creds(tmp_path), **extra})


def test_the_credential_beside_a_token_setting_refuses(tmp_path):
    with pytest.raises(Refused, match="^credential_and_env_token$"):
        bot_token(settings(discord_bot_token=ENV_TOKEN), creds(tmp_path))
    with pytest.raises(Refused, match="^credential_and_env_token$"):  # before any allow-list or channel decision
        build_delivery(settings(discord_bot_token=ENV_TOKEN), None, creds(tmp_path))


def test_without_a_credentials_directory_the_environment_path_is_unchanged(tmp_path):
    assert bot_token(settings(discord_bot_token=f" {ENV_TOKEN} "), {}) == ENV_TOKEN
    assert bot_token(settings(), {}) == ""
    (tmp_path / "discord-bot-token").write_bytes(TOKEN.encode())  # never read without CREDENTIALS_DIRECTORY
    cfg = settings(discord_bot_token=ENV_TOKEN, alert_discord_channel_id=CHANNEL, bot_recipient_allowlist=CHANNEL)
    assert build_delivery(cfg, None, {}).discord._token == ENV_TOKEN
    assert build_delivery(settings(alert_discord_channel_id=CHANNEL, bot_recipient_allowlist=CHANNEL), None, {}) is None


def test_the_bot_id_setting_is_validated():
    assert settings().alert_discord_bot_id is None
    assert settings(alert_discord_bot_id=f" {BOT} ").alert_discord_bot_id == BOT
    assert settings(alert_discord_bot_id=" ").alert_discord_bot_id is None
    for bad in ("12", "@me", "bot-123456789012345678"):
        with pytest.raises(ValidationError):
            settings(alert_discord_bot_id=bad)


class FakeDiscord:
    def __init__(self, *outcomes):
        self.outcomes, self.calls = list(outcomes), []

    async def call(self, method, path, payload=None):
        self.calls.append((method, path))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def bot_check(client, expected=BOT):
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)

    asyncio.run(check_bot(client, expected, sleep=sleep))
    return sleeps


def test_the_bot_check_passes_only_for_the_expected_bot():
    client = FakeDiscord({"id": BOT, "username": "alerts"})
    assert bot_check(client) == [] and client.calls == [("GET", "/users/@me")]
    for me in ({"id": "999999999999999999"}, {}, [], None):
        with pytest.raises(Refused, match="^wrong_bot$"):
            bot_check(FakeDiscord(me))


def test_the_bot_check_waits_out_429s_a_bounded_number_of_times():
    limited = Retryable("discord_rate_limited", 2.5)
    client = FakeDiscord(limited, limited, {"id": BOT})
    assert bot_check(client) == [2.5, 2.5] and len(client.calls) == 3
    client = FakeDiscord(*[Retryable("discord_rate_limited", 120.0)] * 3)
    sleeps = []
    with pytest.raises(Refused, match="^bot_check_unavailable$"):
        asyncio.run(check_bot(client, BOT, sleep=lambda s: asyncio.sleep(0, sleeps.append(s))))
    assert len(client.calls) == ad.BOT_CHECK_TRIES and sleeps == [ad.BOT_CHECK_MAX_WAIT] * (ad.BOT_CHECK_TRIES - 1)
    assert sum(sleeps) < 30  # within the unit's TimeoutStopSec
    with pytest.raises(Refused, match="^bot_check_unavailable$"):
        bot_check(FakeDiscord(*[Retryable("discord_timeout")] * 3))
    with pytest.raises(Refused, match="^bot_check_rejected$"):  # 401 etc.: no retry
        bot_check(FakeDiscord(Permanent("discord_unauthorized"), {"id": BOT}))


def test_the_bot_check_through_the_real_client_honours_discords_retry_after():
    seen = []

    def handler(request):
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(429, json={"retry_after": 1.5, "message": "You are being rate limited."})
        return httpx.Response(200, json={"id": BOT})

    sleeps = bot_check(DiscordClient(TOKEN, transport=httpx.MockTransport(handler)))
    assert sleeps == [1.5] and len(seen) == 2
    assert seen[0].method == "GET" and seen[0].url.path == "/api/v10/users/@me"
    assert seen[0].headers["authorization"] == f"Bot {TOKEN}"


def test_the_token_never_leaks_from_a_refused_bot_check(caplog):
    client = DiscordClient(TOKEN, transport=httpx.MockTransport(
        lambda r: httpx.Response(401, json={"message": "401: Unauthorized", "echo": TOKEN})))
    with caplog.at_level(logging.DEBUG), pytest.raises(Refused) as exc:
        bot_check(client)
    text = "".join(traceback.format_exception(exc.value))
    assert exc.value.reason == "bot_check_rejected" and TOKEN not in text and TOKEN not in repr(client)
    assert TOKEN not in caplog.text


class FakeDatabase:
    enabled = True

    def __init__(self, settings):
        pass

    async def open(self):
        pass

    async def close(self):
        pass

    def connection(self):
        raise AssertionError("no database work in these tests")


def run_delivery(monkeypatch, caplog, capsys, cfg, *, me=None):
    """app.alert_delivery.run with a fake database and Discord; returns (exit code, every logged and printed text)."""
    monkeypatch.setattr(ad, "Database", FakeDatabase)
    clients = []

    def fake_client(token):
        clients.append(FakeDiscord(me if me is not None else {"id": BOT}))
        return clients[-1]

    monkeypatch.setattr(ad, "DiscordClient", fake_client)

    async def no_loop(self, stop):
        pass

    monkeypatch.setattr(ad.AlertNotifier, "run", no_loop)
    with caplog.at_level(logging.DEBUG):
        code = asyncio.run(ad.run(cfg))
    out = capsys.readouterr()
    records = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    return code, records + out.out + out.err + repr(cfg), clients


def alert_settings(**kw) -> Settings:
    return settings(db_user=ad.ROLE, alert_discord_channel_id=CHANNEL, bot_recipient_allowlist=CHANNEL, **kw)


@pytest.mark.parametrize("env_token", [True, False])
def test_run_refuses_with_exit_2_and_never_shows_a_token(tmp_path, monkeypatch, caplog, capsys, env_token):
    (tmp_path / "discord-bot-token").write_bytes(TOKEN.encode() + (b"\n" if env_token else b"\nsecond-line\n"))
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    if env_token:
        monkeypatch.setenv("HYPERCHAT_DISCORD_BOT_TOKEN", ENV_TOKEN)
    cfg = alert_settings()
    code, shown, clients = run_delivery(monkeypatch, caplog, capsys, cfg)
    reason = "credential_and_env_token" if env_token else "credential_multiline"
    assert code == 2 and clients == []
    assert any(getattr(r, "reason", None) == reason for r in caplog.records)
    assert TOKEN not in shown and ENV_TOKEN not in shown and "second-line" not in shown


def test_run_refuses_wrong_bot_and_starts_for_the_right_one(tmp_path, monkeypatch, caplog, capsys):
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(creds(tmp_path)["CREDENTIALS_DIRECTORY"]))
    code, shown, clients = run_delivery(monkeypatch, caplog, capsys, alert_settings(alert_discord_bot_id=BOT),
                                        me={"id": "999999999999999999"})
    assert code == 2 and clients[0].calls == [("GET", "/users/@me")]
    assert any(getattr(r, "reason", None) == "wrong_bot" for r in caplog.records) and TOKEN not in shown
    caplog.clear()
    code, shown, clients = run_delivery(monkeypatch, caplog, capsys, alert_settings(alert_discord_bot_id=BOT))
    assert code == 0 and clients[0].calls == [("GET", "/users/@me")] and TOKEN not in shown
    code, _, clients = run_delivery(monkeypatch, caplog, capsys, alert_settings())  # no bot id: no check
    assert code == 0 and clients[0].calls == []


DEPLOY = Path(__file__).resolve().parents[2] / "deploy"


def directives(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith(("#", ";"))]


def test_the_drop_in_only_loads_the_credential_and_the_example_holds_no_token():
    path = DEPLOY / "systemd/hyperchat-alert-delivery.service.d/payment-alert-bot.conf"
    text = path.read_bytes().decode()
    assert directives(text) == ["[Service]", f"LoadCredential={ad.CREDENTIAL}:/etc/hyperchat-alerts/payment-alert-bot.token"]
    assert "\r" not in text and text.endswith("\n")
    assert not (DEPLOY / "systemd/hyperchat-prod-alert-delivery.service.d").exists()  # DEV only, for now
    example = (DEPLOY / "alert-delivery.env.example").read_text()
    assert not any("HYPERCHAT_DISCORD_BOT_TOKEN" in line for line in directives(example))
    assert "HYPERCHAT_DISCORD_BOT_TOKEN=" not in example and "# HYPERCHAT_ALERT_DISCORD_BOT_ID=" in example


def test_the_settings_never_show_the_environment_token(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_DISCORD_BOT_TOKEN", ENV_TOKEN)
    cfg = settings()
    assert isinstance(cfg.discord_bot_token, SecretStr) and ENV_TOKEN not in repr(cfg) and ENV_TOKEN not in str(cfg)
