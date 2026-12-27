"""Security audit run-5 (4.1): every role, deactivation and linked-account change and every D11 email recovery raises
an authority_changed alert (ids and codes only), the off-server record docs/backup-recovery.md re-applies from after a
restore. The alert is best effort: a failure to record it never fails the admin's change."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from app.admin.service import AdminService
from app.alerts import KINDS, discord_message

ADMIN = SimpleNamespace(user=SimpleNamespace(id="00000000-0000-0000-0000-00000000000a"),
                        session=SimpleNamespace(id="00000000-0000-0000-0000-00000000000b"))
TARGET = "00000000-0000-0000-0000-0000000000b1"
CREATOR = "00000000-0000-0000-0000-0000000000c1"
NOW = datetime(2026, 11, 29, tzinfo=timezone.utc)


def _row(**over) -> dict:
    return {"id": TARGET, "email": "target@example.test", "role": "streamer", "is_active": True, "streamer_id": None,
            "last_login_at": None, "created_at": NOW, **over}


class FakeRepo:
    def __init__(self, row: dict, changed: list[str]) -> None:
        self.row, self.changed = row, changed

    async def user(self, user_id):
        return self.row

    async def update_user(self, by, user_id, changes, grant):
        return self.row, self.changed, 2

    async def change_email(self, by, user_id, email, grant):
        return "ok", self.row, {"sessions_revoked": 1, "reset_tokens_burned": 1, "identities_removed": 1}

    async def set_soundboard_eligibility(self, by, streamer_id, enabled, grant):
        return self.row.get("soundboard_enabled", True)  # the previous value


class FakeAlerts:
    def __init__(self, fail: bool = False) -> None:
        self.calls, self.fail = [], fail

    async def record(self, **kwargs):
        if self.fail:
            raise RuntimeError("database unavailable")
        self.calls.append(kwargs)
        return "alert-id"


def _service(row: dict, changed: list[str], alerts) -> AdminService:
    svc = AdminService(FakeRepo(row, changed))
    svc.alerts = alerts
    return svc


def test_the_kind_is_registered():
    assert "authority_changed" in KINDS


def test_a_deactivation_and_an_unlink_raise_one_alert_with_the_new_values():
    alerts = FakeAlerts()
    svc = _service(_row(is_active=False, streamer_id=None), ["is_active", "streamer_id"], alerts)
    out = asyncio.run(svc.update_user(ADMIN, TARGET, {"is_active": False, "streamer_id": None}))
    assert out["changed"] == ["is_active", "streamer_id"]
    assert alerts.calls == [{"kind": "authority_changed", "source": "admin", "code": "user_updated",
                             "target_user_id": TARGET, "changed": "is_active+streamer_id",
                             "is_active": "False", "streamer_id": "None"}]


def test_a_link_to_a_creator_carries_the_creator_id():
    alerts = FakeAlerts()
    svc = _service(_row(streamer_id=CREATOR), ["streamer_id"], alerts)
    asyncio.run(svc.update_user(ADMIN, TARGET, {"streamer_id": CREATOR}))
    assert alerts.calls[0]["streamer_id"] == CREATOR and "is_active" not in alerts.calls[0]


def test_no_change_raises_no_alert():
    alerts = FakeAlerts()
    asyncio.run(_service(_row(), [], alerts).update_user(ADMIN, TARGET, {"is_active": True}))
    assert alerts.calls == []


def test_an_email_recovery_raises_an_alert_without_either_address():
    alerts = FakeAlerts()
    svc = _service(_row(email="new@example.test"), [], alerts)
    asyncio.run(svc.change_email(ADMIN, TARGET, "new@example.test", None))
    assert alerts.calls == [{"kind": "authority_changed", "source": "admin", "code": "email_recovered",
                             "target_user_id": TARGET}]
    assert "@" not in repr(alerts.calls)


def test_the_discord_message_shows_ids_and_codes_only():
    alert = {"id": "a1", "kind": "authority_changed", "source": "admin", "severity": "error", "code": "email_recovered",
             "context": {"target_user_id": TARGET}, "created_at": NOW}
    text = discord_message(alert, "production")["content"]
    assert "authority_changed" in text and f"target_user_id={TARGET}" in text and "@" not in text


def test_a_failed_alert_never_fails_the_change():
    svc = _service(_row(is_active=False), ["is_active"], FakeAlerts(fail=True))
    out = asyncio.run(svc.update_user(ADMIN, TARGET, {"is_active": False}))
    assert out["changed"] == ["is_active"]
    out = asyncio.run(_service(_row(), [], FakeAlerts(fail=True)).change_email(ADMIN, TARGET, "x@example.test", None))
    assert out["changed"] is True


def test_without_an_alerts_object_nothing_is_recorded():
    svc = AdminService(FakeRepo(_row(is_active=False), ["is_active"]))
    assert asyncio.run(svc.update_user(ADMIN, TARGET, {"is_active": False}))["changed"] == ["is_active"]


def test_a_soundboard_revocation_raises_an_alert_and_a_grant_or_no_change_does_not():
    # Security audit run-6 5.2: a restore puts a revoked eligibility back; the alert is the off-host record.
    alerts = FakeAlerts()
    asyncio.run(_service(_row(soundboard_enabled=True), [], alerts).set_soundboard_eligibility(ADMIN, CREATOR, False))
    assert alerts.calls == [{"kind": "authority_changed", "source": "admin", "code": "soundboard_revoked",
                             "streamer_id": CREATOR}]
    alerts = FakeAlerts()
    asyncio.run(_service(_row(soundboard_enabled=False), [], alerts).set_soundboard_eligibility(ADMIN, CREATOR, True))
    asyncio.run(_service(_row(soundboard_enabled=False), [], alerts).set_soundboard_eligibility(ADMIN, CREATOR, False))
    assert alerts.calls == []
    out = asyncio.run(_service(_row(soundboard_enabled=True), [], FakeAlerts(fail=True))
                      .set_soundboard_eligibility(ADMIN, CREATOR, False))
    assert out["changed"] is True  # a failed alert never fails the revocation


# ── creator_created (migration 0049, owner 2026-11-29 "Yes, alert me") ──────────────────────────────────────────

CREATED = {"id": CREATOR, "slug": "ankit", "name": "Ankit Plays", "order_prefix": "ankit_rp_"}


def test_a_creation_alert_carries_name_slug_and_prefix_and_reaches_the_discord_text():
    assert "creator_created" in KINDS
    alerts = FakeAlerts()
    asyncio.run(_service(_row(), [], alerts).creator_created_alert(CREATED, "application_approve"))
    assert alerts.calls == [{"kind": "creator_created", "source": "admin", "code": "application_approve",
                             "streamer_id": CREATOR, "slug": "ankit", "name": "Ankit Plays",
                             "order_prefix": "ankit_rp_"}]
    ctx = {k: v for k, v in alerts.calls[0].items() if k not in ("kind", "source", "code")}
    alert = {"id": "a2", "kind": "creator_created", "source": "admin", "severity": "error",
             "code": "application_approve", "context": ctx, "created_at": NOW}
    text = discord_message(alert, "production")["content"]
    assert all(s in text for s in ("creator_created", "slug=ankit", "name=Ankit Plays", "order_prefix=ankit_rp_"))


def test_a_failed_creation_alert_never_fails_the_creation():
    asyncio.run(_service(_row(), [], FakeAlerts(fail=True)).creator_created_alert(CREATED, "admin_create"))
