"""Alert message format, the channel setting, the worker's delivery wiring and what the payment-hold scan remembers (no
database)."""

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pydantic import SecretStr, ValidationError

from app.alerts import AlertNotifier, discord_message
from app.core.config import Settings
from app.alert_delivery import build_delivery
from app.worker import build_notifier

CHANNEL = "123456789012345678"


def test_message_carries_codes_and_ids_and_never_pings():
    aid = str(uuid.uuid4())
    msg = discord_message({"id": aid, "kind": "job_failed", "source": "worker", "severity": "error",
                           "code": "provider_auth", "created_at": datetime(2026, 11, 25, 10, tzinfo=UTC),
                           "context": {"job_id": "j1", "delivery_attempts": 2, "delivery_error": "discord_timeout"}},
                          "development")
    assert msg["allowed_mentions"] == {"parse": []}
    assert msg["content"] == (f"HyperChat development alert: job_failed (worker, error) code=provider_auth job_id=j1 "
                              f"at=2026-11-25T10:00:00+00:00 id={aid}")


def test_channel_setting_is_validated_and_unset_by_default(monkeypatch):
    for key in ("HYPERCHAT_ALERT_DISCORD_CHANNEL_ID", "HYPERCHAT_ALERT_POLL_SECONDS"):
        monkeypatch.delenv(key, raising=False)
    s = Settings(_env_file=None)
    assert s.alert_discord_channel_id is None and s.alert_poll_seconds == 30
    assert Settings(_env_file=None, alert_discord_channel_id=f" {CHANNEL} ").alert_discord_channel_id == CHANNEL
    assert Settings(_env_file=None, alert_discord_channel_id=" ").alert_discord_channel_id is None
    for bad in ("12", "#ops", "1234567890123456789012"):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, alert_discord_channel_id=bad)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, alert_poll_seconds=1)


def settings(channel=CHANNEL, token="TEST-ONLY-token", recipients=frozenset({CHANNEL})):
    return SimpleNamespace(alert_discord_channel_id=channel, discord_bot_token=SecretStr(token) if token else None,
                           bot_recipients=recipients, app_env="development", alert_poll_seconds=30.0)


@pytest.mark.parametrize("cfg, enabled", [
    (settings(), True),
    (settings(recipients=None), True),                # production: no allow-list
    (settings(channel=None), False),                  # default: record only
    (settings(token=None), False),                    # no bot token
    (settings(recipients=frozenset()), False),        # outside production a channel must be allow-listed (D13)
])
def test_delivery_needs_a_channel_a_token_and_the_allow_list(cfg, enabled):
    delivery = build_delivery(cfg, connection_factory=None)
    assert (delivery is not None and delivery.enabled and not delivery.scan) is enabled
    worker = build_notifier(cfg, connection_factory=None)  # migration 0054: the worker never delivers
    assert worker.scan and not worker.enabled


class HoldAlerts:
    """Alerts for the scan: the holds now, and a recorder with an hourly limit that can fail on one creator."""

    def __init__(self, holds: dict[str, str], alerted: dict[str, str] | None = None, limit: int = 60, broken=None):
        self.on_hold, self.alerted, self.limit, self.broken, self.written = holds, alerted or {}, limit, broken, []

    async def holds(self):
        return [{"streamer_id": s, "status": code, "alerted": self.alerted.get(s)} for s, code in self.on_hold.items()]

    async def record(self, *, kind, source, code, streamer_id):
        if streamer_id == self.broken:
            raise ConnectionError("the database is gone")
        if len(self.written) >= self.limit:
            return None
        self.written.append((streamer_id, code))
        return "alert-id"


def hold_scan(alerts):
    notifier = AlertNotifier(alerts, discord=None, channel_id=None, app_env="development")
    return lambda: asyncio.run(notifier.scan_holds())


def test_a_hold_over_the_hourly_limit_is_alerted_once_the_limit_allows_it():
    alerts = HoldAlerts({f"c{n}": "invalid_key" for n in range(61)})
    scan = hold_scan(alerts)
    assert scan() == 60 and scan() == 0
    alerts.limit = 120
    assert scan() == 1 and alerts.written[60:] == [("c60", "invalid_key")]
    assert scan() == 0


def test_a_failed_write_repeats_no_alert_already_written():
    alerts = HoldAlerts(dict.fromkeys("abcd", "missing_key"), alerted={"d": "missing_key"}, broken="c")
    scan = hold_scan(alerts)
    for _ in range(2):
        with pytest.raises(ConnectionError):
            scan()
    alerts.broken = None
    assert scan() == 1  # d has its alert from before the restart
    assert [s for s, _ in alerts.written] == ["a", "b", "c"]


def test_a_changed_reason_over_the_limit_waits_and_a_hold_that_returns_is_alerted_again():
    alerts = HoldAlerts({"a": "invalid_key"}, limit=1)
    scan = hold_scan(alerts)
    assert scan() == 1
    alerts.on_hold["a"] = "missing_key"
    assert scan() == 0
    alerts.limit = 9
    assert scan() == 1 and alerts.written[-1] == ("a", "missing_key")
    alerts.on_hold.clear()
    assert scan() == 0
    alerts.on_hold["a"] = "missing_key"
    assert scan() == 1 and len(alerts.written) == 3
