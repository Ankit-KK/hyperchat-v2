"""GET /api/v1/admin/alert-delivery (migration 0107's alert_delivery_health): the admin banner's counts."""

from app.jobs.retry import Permanent
from tests.alerts.test_alert_reliability_db import acknowledge, add
from tests.alerts.test_alerts_db import FakeDiscord, notifier, run
from tests.integration import DOMAIN, new_browser, requires_db, signed_in

pytestmark = requires_db
HEALTH = "/api/v1/admin/alert-delivery"


def test_the_admin_health_route_gives_counts_only(app, alerts_clean):
    assert new_browser(app).get(HEALTH).status_code == 401
    plain = new_browser(app)
    signed_in(plain, "plain107" + DOMAIN)
    assert plain.get(HEALTH).status_code == 403
    add(n=2)
    add(ago="8 days", delivery_state="needs_manual_resolution")
    add("error", "9 days", delivery_state="expired")
    acknowledge(add("error", "9 days", delivery_state="given_up_before_upgrade")[0])  # its audit row waits, too
    run(notifier(FakeDiscord(Permanent("discord_not_found"))).run_once())
    signed_in(app, "boss107" + DOMAIN, role="admin")
    r = app.get(HEALTH)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store" and "pay_RA107" not in r.text
    body = r.json()
    assert body.pop("failing_since") and body.pop("last_active_at") and body.pop("oldest_waiting_at")
    assert body == {"last_error": "discord_not_found", "last_success_at": None, "waiting": 3, "waiting_critical": 2,
                    "needs_manual_resolution": 1, "expired": 1, "given_up_before_upgrade": 0, "acknowledged": 1}
