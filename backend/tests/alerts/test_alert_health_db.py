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
                    "needs_manual_resolution": 1, "expired": 1, "given_up_before_upgrade": 0, "acknowledged": 1,
                    "critical_unsendable": 1}


def test_every_critical_alert_nothing_sends_any_more_is_counted_until_it_is_acknowledged(alerts_clean):
    """12-15 review (owner requirement): no unresolved critical alert disappears from the banner's count, whatever the
    reason it ended: given up by 0054 before the upgrade, a row without a kind, or one with no context at all. A
    non-critical one is not counted; an acknowledged one leaves the count."""
    from tests.integration import fixture_db
    given_up = add(ago="12 days", delivery_state="given_up_before_upgrade", delivery_attempts=5)[0]
    add("error", "12 days", delivery_state="given_up_before_upgrade", delivery_attempts=5)  # not critical
    add()  # still waiting: sendable, not counted here
    with fixture_db() as conn:
        for context in ("'{}'::jsonb", "NULL"):  # an old row without a kind, and one with no context
            conn.execute("INSERT INTO public.system_alerts (source, severity, message, context) VALUES "
                         f"('payments', 'critical', 'refund_required', {context})")

    def counts() -> tuple:
        with fixture_db() as conn:
            h = conn.execute("SELECT public.alert_delivery_health()").fetchone()[0]
        return h["critical_unsendable"], h["given_up_before_upgrade"], h["waiting"], h["waiting_critical"]

    assert counts() == (3, 2, 1, 1)
    acknowledge(given_up)
    # it leaves both counts; the one new waiting row is the acknowledgement's own audit alert (non-critical), never
    # the acknowledged alert coming back
    assert counts() == (2, 1, 2, 1)
    with fixture_db() as conn:
        waiting = conn.execute(
            "SELECT id::text, source, severity, message, context ->> 'kind', context ->> 'acknowledged_alert_id' "
            "FROM public.system_alerts WHERE notified_at IS NULL AND public.system_alert_delivery_status(notified_at, "
            "context) IN ('pending_delivery', 'scheduled_retry') ORDER BY created_at").fetchall()
        status = conn.execute("SELECT public.system_alert_delivery_status(notified_at, context) FROM "
                              "public.system_alerts WHERE id = %s", (given_up,)).fetchone()[0]
    assert [w[1:] for w in waiting[1:]] == [("alerts", "warning", "acknowledged", "alert_acknowledged", given_up)]
    assert given_up not in [w[0] for w in waiting] and status == "manually_resolved"

