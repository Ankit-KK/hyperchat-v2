"""ALERT-1 (migration 0107): no alert is lost because the Discord channel was wrong or down. Fakes only."""

import asyncio
import re
import secrets

import psycopg
import pytest
from psycopg.types.json import Jsonb

from app.alerts import Alerts
from app.jobs.retry import Permanent, Retryable
from app.launch_gate import checkout_readiness
from tests.alerts.test_alerts_db import A, DELIVERY_ROLE, FakeDiscord, alert, channel, notifier, run
from tests.integration import DOMAIN, db, fixture_db, requires_db, signed_in
from tests.jobs.test_jobs_db import factory

pytestmark = requires_db
KIND = {"critical": "captured_without_donation", "error": "job_failed"}


def add(severity: str = "critical", ago: str = "20 minutes", n: int = 1, kind: str | None = None, **context) -> list[str]:
    """Fixture: n alerts recorded `ago` (no runtime role writes a critical one)."""
    with fixture_db() as conn:
        return [conn.execute(
            "INSERT INTO public.system_alerts (source, severity, message, context, created_at) VALUES ('payments', %s, "
            "'refund_required', %s, now() - %s::interval) RETURNING id::text",
            (severity, Jsonb({"kind": kind or KIND[severity], "payment_id": "pay_RA107" + secrets.token_hex(4), **context}),
             ago)).fetchone()[0] for _ in range(n)]


def ids_sent(discord: FakeDiscord) -> list[str]:
    return [i for _, p in discord.sent for i in re.findall(r" id=([0-9a-f-]{36})", p["content"])]


def state(alert_id: str) -> str | None:
    return alert(alert_id)[3].get("delivery_state")


def drain(n, cycles: int = 10) -> int:
    """Run cycles until nothing is due; returns how many messages were accepted."""
    total = 0
    for _ in range(cycles):
        sent = run(n.run_once())["sent"]
        total += sent
        if not sent:
            break
    return total


def problems() -> list[str]:
    return run(checkout_readiness(factory()))[1]


def readiness() -> dict:
    with fixture_db() as conn:
        return conn.execute("SELECT public.payment_launch_readiness()").fetchone()[0]


def acknowledge(alert_id: str, operator="ops.owner", reason="refund made by hand, case 12") -> str:
    with fixture_db() as conn:  # the owner, through the migrator; no role holds EXECUTE
        return conn.execute("SELECT public.system_alert_acknowledge(%s, %s, %s)::text",
                            (alert_id, operator, reason)).fetchone()[0]


# ── the channel carries the fault ───────────────────────────────────────────────

@pytest.mark.parametrize("error", [Permanent("discord_unauthorized"), Permanent("discord_forbidden"),
                                   Permanent("discord_not_found"), Retryable("discord_rate_limited"),
                                   Retryable("discord_server_error"), Retryable("discord_timeout")],
                         ids=lambda e: e.reason)
def test_a_channel_wrong_for_a_minute_loses_nothing(alerts_clean, error):
    """The 12-03 alert: one discord_not_found ended it. Now every alert raised meanwhile arrives, once."""
    ids = add(n=2) + add("error", "1 minute")
    discord = FakeDiscord(error)
    n = notifier(discord)
    assert run(n.run_once()) == {"recorded": 0, "sent": 0, "retry": 1} and len(discord.sent) == 1  # one probe
    discord.error, discord.sent = None, []
    channel(last_failure_at="1 minute")
    assert drain(n) == 3 and sorted(ids_sent(discord)) == sorted(ids)
    assert all(alert(i)[4] is not None for i in ids)
    assert drain(n) == 0  # once


def test_while_the_channel_fails_one_alert_is_tried_per_wait_and_the_wait_grows_to_15_minutes(alerts_clean):
    add(n=30)
    discord = FakeDiscord(Permanent("discord_not_found"))
    n = notifier(discord)
    n.interval = 30
    for tries, wait in enumerate((30, 60, 120, 240, 480, 900, 900), start=1):
        run(n.run_once())
        assert len(discord.sent) == tries
        channel(last_failure_at=f"{wait - 5} seconds")
        run(n.run_once())
        assert len(discord.sent) == tries, f"tried before the {wait} s wait was over"
        channel(last_failure_at=f"{wait + 1} seconds")
    assert len(set(ids_sent(discord))) == 7  # the probes rotate: no single alert can hold the others up


def test_discords_own_wait_is_honoured_also_by_another_process(alerts_clean):
    add(n=2)
    discord = FakeDiscord(Retryable("discord_rate_limited", retry_after=0.3))
    n = notifier(discord)

    async def scenario():
        await n.run_once()
        discord.error = None
        channel(last_failure_at="1 hour")  # our own wait is over, Discord's is not
        early = await notifier(discord).run_once()  # e.g. after a restart
        await asyncio.sleep(0.35)
        return early, await n.run_once()
    early, late = run(scenario())
    assert early["sent"] == 0 and late["sent"] == 2


def test_a_refused_message_is_sent_as_a_fixed_short_text_and_holds_nothing_up(alerts_clean):
    first, second = add(ago="30 minutes") + add(ago="20 minutes")

    class Picky(FakeDiscord):
        async def create_message(self, channel_id, payload):
            await super().create_message(channel_id, payload)
            if f"id={first}" in payload["content"] and "code=" in payload["content"]:
                raise Permanent("discord_rejected")
    discord = Picky()
    assert drain(notifier(discord)) == 2
    texts = [p["content"] for _, p in discord.sent]
    assert texts[1] == f"HyperChat development alert (critical) id={first}: see the admin alerts page"
    assert alert(first)[3]["delivery_note"] == "shortened" and alert(first)[4] and alert(second)[4]


def test_a_refused_short_text_is_the_channels_fault(alerts_clean):
    (aid,) = add()
    discord = FakeDiscord(Permanent("discord_rejected"))
    assert run(notifier(discord).run_once())["retry"] == 1 and len(discord.sent) == 2
    assert alert(aid)[4] is None and state(aid) is None


# ── critical alerts: each on its own, never expired ─────────────────────────────

def test_50_waiting_critical_alerts_arrive_as_50_messages(alerts_clean):
    ids = add(ago="3 hours", n=50)
    add("error", "3 hours", n=12)
    discord = FakeDiscord()
    assert drain(notifier(discord)) == 51
    assert sorted(ids_sent(discord)[:50]) == sorted(ids)  # every one, once, before anything else
    assert all(p["content"].count("pay_RA107") == 1 for _, p in discord.sent[:50])
    assert "12 x job_failed" in discord.sent[50][1]["content"]


def test_the_database_refuses_a_critical_alert_in_a_summary(alerts_clean):
    (critical,), (plain,) = add(), add("error")
    with db(DELIVERY_ROLE) as conn, pytest.raises(psycopg.errors.CheckViolation, match="only ever sent on its own"):
        conn.execute("SELECT public.system_alert_batch_delivered(%s::uuid[], 'sent', NULL)", ([plain, critical],))
    assert alert(critical)[4] is None and alert(plain)[4] is None


def test_a_critical_alert_past_7_days_stays_open_counts_and_is_announced_on_recovery(app, alerts_clean):
    old, young = add(ago="8 days", n=2), add(ago="6 days")
    (plain,) = add("error", "8 days")
    discord = FakeDiscord(Permanent("discord_not_found"))
    n = notifier(discord)
    run(n.run_once())
    assert [state(i) for i in (*old, *young, plain)] == [None] * 4  # the channel has failed for a moment only
    channel(failing_since="8 days", last_failure_at="1 hour")
    run(n.run_once())
    assert [state(i) for i in (*old, *young, plain)] == ["needs_manual_resolution"] * 2 + [None, "expired"]

    signed_in(app, "boss107" + DOMAIN, role="admin")

    def still_open():
        listed = {a["id"]: a for a in app.get(A, params={"delivered": "false"}).json()["alerts"]}
        assert {listed[i]["context"]["delivery_state"] for i in old} == {"needs_manual_resolution"}
        assert listed[plain]["context"]["delivery_state"] == "expired"
        assert "alerts_undelivered" in problems()
    still_open()

    discord.error, discord.sent = None, []
    channel(last_failure_at="1 hour")
    assert drain(n) == 4  # the outage notice, the two old ones and the young one; the expired one is not sent
    assert sorted(ids_sent(discord)) == sorted(old + young)
    for i in old:
        (text,) = [p["content"] for _, p in discord.sent if f"id={i}" in p["content"]]
        assert text.startswith("ACTION NEEDED") and "payment_id=" in text
    assert alert(young[0])[4] is not None
    assert all(alert(i)[4] is None and alert(i)[3]["delivery_announced_at"] for i in old)
    still_open()  # announcing it resolves nothing
    assert drain(n) == 0  # and it is announced once


def test_only_the_owner_ends_a_critical_alert_and_every_acknowledgement_is_recorded_and_counted(alerts_clean):
    (aid,), (waiting,) = add(ago="8 days", delivery_state="needs_manual_resolution"), add()
    assert readiness()["alerts_acknowledged"] == 0
    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_readonly", DELIVERY_ROLE):
        with db(role) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT public.system_alert_acknowledge(%s, 'x', 'a long enough reason')", (aid,))
    with fixture_db() as conn, pytest.raises(psycopg.errors.CheckViolation):  # a resend would close it by itself
        conn.execute("SELECT public.system_alert_rearm(%s, 'ops.owner', 'a long enough reason')", (aid,))
    with pytest.raises(psycopg.errors.CheckViolation):
        acknowledge(waiting)  # still being delivered
    with pytest.raises(psycopg.errors.InvalidParameterValue):
        acknowledge(aid, reason="short")
    audit = acknowledge(aid)
    source, severity, code, context, _ = alert(audit)
    assert (source, severity, code) == ("alerts", "warning", "acknowledged") and context == {
        "kind": "alert_acknowledged", "acknowledged_alert_id": aid, "acknowledged_kind": KIND["critical"],
        "acknowledged_state": "needs_manual_resolution", "operator": "ops.owner",
        "reason": "refund made by hand, case 12"}
    assert alert(aid)[4] is None and state(aid) == "needs_manual_resolution"  # not rewritten as delivered
    with pytest.raises(psycopg.errors.CheckViolation):
        acknowledge(aid)
    with fixture_db() as conn:
        conn.execute("UPDATE public.system_alerts SET notified_at = now() WHERE id = %s", (waiting,))
    assert "alerts_undelivered" not in problems() and readiness()["alerts_acknowledged"] == 1


def test_acknowledging_never_closes_the_refund_case(alerts_clean):
    (aid,) = add(ago="8 days", delivery_state="given_up_before_upgrade")
    before = run(Alerts(factory()).open_captures())
    acknowledge(aid)
    assert run(Alerts(factory()).open_captures()) == before and [c["id"] for c in before] == [aid]


def test_no_runtime_role_can_forge_a_delivery_state_or_touch_the_channel(alerts_clean):
    for key in ("delivery_state", "delivery_acknowledged_at", "delivery_announced_at"):
        with db("hyperchat_app") as conn, pytest.raises(psycopg.errors.InvalidParameterValue):
            conn.execute("SELECT public.system_alert_record('job_failed', 'worker', 'x', %s)", (Jsonb({key: "x"}),))
    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_readonly", DELIVERY_ROLE):
        for sql in ("SELECT * FROM public.alert_delivery_state", "UPDATE public.alert_delivery_state SET failures = 0",
                    "SELECT public.alert_channel_result(true, NULL)"):
            with db(role) as conn, pytest.raises(
                    (psycopg.errors.InsufficientPrivilege, psycopg.errors.ReadOnlySqlTransaction)):  # readonly's UPDATE
                conn.execute(sql)


# ── other alerts: one summary per kind, nothing hidden ──────────────────────────

def test_500_waiting_alerts_become_one_summary_per_kind_and_each_stays_listed(app, alerts_clean):
    failed, invites = add("error", "2 hours", n=498), add("error", "1 hour", n=2, kind="invite_failed")
    (fresh,) = add("error", "1 minute")
    discord = FakeDiscord()
    assert drain(notifier(discord)) == 3
    first, second, third = (p["content"] for _, p in discord.sent)
    assert "498 x job_failed" in first and "and 478 more" in first and len(first) <= 2000
    assert "2 x invite_failed" in second and all(i in second for i in invites) and f"id={fresh}" in third
    assert {alert(i)[3]["delivery_note"] for i in (failed[0], failed[-1], *invites)} == {"summary"}
    signed_in(app, "boss107" + DOMAIN, role="admin")
    listed = {a["id"] for o in (0, 200, 400) for a in app.get(A, params={"limit": 200, "offset": o}).json()["alerts"]}
    assert {*failed, *invites, fresh} <= listed


def test_a_failed_summary_marks_nothing_and_is_sent_again(app, alerts_clean):
    signed_in(app, "boss107" + DOMAIN, role="admin")
    ids = add("error", "1 hour", n=3)
    discord = FakeDiscord(Retryable("discord_server_error"))
    n = notifier(discord)
    run(n.run_once())
    assert all(alert(i)[4] is None and delivery(app, i)["status"] == "scheduled_retry" for i in ids)  # all were tried
    discord.error, discord.sent = None, []
    channel(last_failure_at="1 hour")
    drain(n)
    assert all(alert(i)[4] is not None for i in ids)


def test_a_long_outage_is_reported_once_and_a_short_one_not_at_all(alerts_clean):
    discord = FakeDiscord(Permanent("discord_forbidden"))
    n = notifier(discord)
    for minutes, notices in ((2, 0), (30, 1)):
        add(n=2)
        discord.error, discord.sent = Permanent("discord_forbidden"), []
        run(n.run_once())
        channel(failing_since=f"{minutes} minutes", last_failure_at="1 hour")
        discord.error, discord.sent = None, []
        assert drain(n) == 2 + notices
        assert sum("delivery works again" in p["content"] for _, p in discord.sent) == notices
    assert "Still to send: 1." in discord.sent[1][1]["content"]


# ── the one status (what the admin screen shows) ────────────────────────────────

def delivery(app, alert_id: str) -> dict:
    (row,) = [a for a in app.get(A, params={"limit": 200}).json()["alerts"] if a["id"] == alert_id]
    return row["delivery"]


def test_the_status_from_first_try_to_delivery(app, alerts_clean):
    signed_in(app, "boss107" + DOMAIN, role="admin")
    (aid,) = add()
    nothing = {"attempts": 0, "next_attempt_at": None, "last_error": None, "ended_because": None, "resolved_at": None,
               "resolved_by": None, "resolved_reason": None}
    assert delivery(app, aid) == {"status": "pending_delivery", **nothing}
    discord = FakeDiscord(Permanent("discord_not_found"))
    n = notifier(discord)
    n.interval = 30
    for tries in range(1, 8):  # past 5 tries, where 0054 stopped: still a retry, with the time the claim waits for
        run(n.run_once())
        shown = delivery(app, aid)
        assert (shown["status"], shown["attempts"], shown["last_error"]) == ("scheduled_retry", tries, "discord_not_found")
        with fixture_db() as conn:
            wait = conn.execute("SELECT extract(epoch FROM %s::timestamptz - last_failure_at)::float "
                                "FROM public.alert_delivery_state", (shown["next_attempt_at"],)).fetchone()[0]
        assert wait == pytest.approx(min(900, 30 * 2 ** (tries - 1)), abs=0.01)
        channel(last_failure_at="1 hour")
    discord.error = None
    assert run(n.run_once())["sent"] >= 1
    assert delivery(app, aid) == {"status": "delivered", **nothing, "attempts": 8}


def test_the_status_at_the_end_of_the_seven_days_and_after_the_owner_resolved_it(app, alerts_clean):
    signed_in(app, "boss107" + DOMAIN, role="admin")
    (critical,), (plain,) = add(ago="8 days"), add("error", "8 days")
    discord = FakeDiscord(Permanent("discord_not_found"))
    n = notifier(discord)
    run(n.run_once())
    channel(failing_since="6 days 23 hours", last_failure_at="1 hour")
    run(n.run_once())
    assert (delivery(app, critical)["status"], delivery(app, plain)["status"]) == ("scheduled_retry", "pending_delivery")
    channel(failing_since="7 days 1 minute", last_failure_at="1 hour")
    run(n.run_once())
    for aid, why in ((critical, "needs_manual_resolution"), (plain, "expired")):
        shown = delivery(app, aid)
        assert (shown["status"], shown["ended_because"]) == ("manual_resolution_required", why)
        assert shown["next_attempt_at"] is None and shown["resolved_at"] is None
    discord.error = None
    channel(last_failure_at="1 hour")
    drain(n)
    assert delivery(app, critical)["status"] == "manual_resolution_required"  # announced: still not resolved
    before = run(Alerts(factory()).open_captures())
    acknowledge(critical)
    shown = delivery(app, critical)
    assert (shown["status"], shown["resolved_by"], shown["resolved_reason"]) == (
        "manually_resolved", "ops.owner", "refund made by hand, case 12") and shown["resolved_at"]
    assert run(Alerts(factory()).open_captures()) == before != []  # the payment case itself is still open


def test_resolving_the_payment_case_does_not_resolve_the_delivery(app, alerts_clean):
    signed_in(app, "boss107" + DOMAIN, role="admin")
    (aid,) = add(delivery_state="needs_manual_resolution")
    payment = alert(aid)[3]["payment_id"]
    with fixture_db() as conn:  # the row payment_capture_resolve writes (0134)
        conn.execute("INSERT INTO public.system_alerts (source, severity, message, context) VALUES ('payments', 'info', "
                     "'refunded', jsonb_build_object('kind', 'captured_without_donation_resolved', 'payment_id', %s::text))",
                     (payment,))
    assert run(Alerts(factory()).open_captures()) == []
    assert delivery(app, aid)["status"] == "manual_resolution_required"


@pytest.mark.parametrize("context, expected", [
    ({"delivery_attempts": 5, "delivery_error": "discord_not_found", "delivery_state": "given_up_before_upgrade"},
     "manual_resolution_required"),
    ({"delivery_attempts": 3, "delivery_error": "discord_timeout"}, "scheduled_retry")], ids=["given-up", "waiting"])
def test_an_alert_from_before_the_upgrade_is_never_lost_from_view(app, alerts_clean, context, expected):
    signed_in(app, "boss107" + DOMAIN, role="admin")
    (aid,) = add(**context)
    assert delivery(app, aid)["status"] == expected


def test_a_resent_alert_is_a_retry_again(app, alerts_clean):
    signed_in(app, "boss107" + DOMAIN, role="admin")
    (aid,) = add("error", delivery_attempts=5, delivery_error="discord_not_found", delivery_state="given_up_before_upgrade")
    with fixture_db() as conn:
        conn.execute("SELECT public.system_alert_rearm(%s, 'ops.owner', 'a long enough reason')", (aid,))
    assert delivery(app, aid)["status"] == "scheduled_retry"
    (record,) = alert(aid)[3]["delivery_history"]  # what ended before stays on the alert
    assert record == {"delivery_attempts": 5, "delivery_error": "discord_not_found",
                      "delivery_state": "given_up_before_upgrade"}
    assert alert(aid)[3]["delivery_attempts"] == 0


def test_only_the_owner_could_remove_an_alert_and_no_function_does(alerts_clean):
    (aid,) = add()
    for role in ("hyperchat_app", "hyperchat_worker", DELIVERY_ROLE):
        for sql in ("DELETE FROM public.system_alerts", "TRUNCATE public.system_alerts"):
            with db(role) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)
    with fixture_db() as conn:
        assert conn.execute("SELECT r.rolname FROM pg_roles r WHERE r.rolname LIKE 'hyperchat%' AND NOT r.rolsuper AND "
                            "r.rolname NOT IN ('hyperchat_owner', 'hyperchat_migrator') AND "
                            "has_table_privilege(r.oid, 'public.system_alerts', 'DELETE, TRUNCATE')").fetchall() == []
        assert conn.execute("SELECT proname FROM pg_proc WHERE prosrc ~* "
                            "'(delete\\s+from|truncate)\\s+(table\\s+)?(public\\.)?system_alerts'").fetchall() == []
    assert alert(aid)[4] is None


# ── the process ─────────────────────────────────────────────────────────────────

def state_rows() -> int:
    with fixture_db() as conn:
        return conn.execute("SELECT count(*) FROM public.alert_delivery_state").fetchone()[0]


def test_the_channel_state_is_empty_until_the_first_claim_or_result_creates_it(app, alerts_clean):
    """The migration writes no row (a fresh-start data load refuses a target with rows): reads work without it."""
    signed_in(app, "boss107" + DOMAIN, role="admin")
    (aid,) = add(delivery_error="discord_timeout", delivery_attempts=1)
    shown = delivery(app, aid)
    assert shown["status"] == "scheduled_retry" and shown["next_attempt_at"]  # due now
    with fixture_db() as conn:
        health = conn.execute("SELECT public.alert_delivery_health()").fetchone()[0]
    assert (health["waiting_critical"], health["failing_since"], health["last_active_at"]) == (1, None, None)
    assert state_rows() == 0
    with db(DELIVERY_ROLE) as conn:  # a result without a claim: the failure is still recorded
        conn.execute("SELECT public.system_alert_delivered(%s, 'retryable', 'discord_timeout')", (aid,))
        conn.commit()
    with fixture_db() as conn:
        assert conn.execute("SELECT failures, last_error FROM public.alert_delivery_state").fetchall() == [
            (1, "discord_timeout")]
        conn.execute("DELETE FROM public.alert_delivery_state")
    discord = FakeDiscord()
    assert drain(notifier(discord)) == 1 and ids_sent(discord) == [aid] and state_rows() == 1


def test_two_processes_never_send_the_same_alert(alerts_clean):
    ids = add(n=8) + add("error", "1 minute", n=4)

    class Slow(FakeDiscord):
        async def create_message(self, channel_id, payload):
            await asyncio.sleep(0.01)
            return await super().create_message(channel_id, payload)
    discord = Slow()

    async def both():
        for _ in range(60):
            await asyncio.gather(notifier(discord).run_once(), notifier(discord).run_once())
    run(both())
    assert sorted(ids_sent(discord)) == sorted(ids)


def test_a_crash_before_the_commit_repeats_only_the_message_in_progress(alerts_clean):
    ids = add(n=3)

    class Crashing(FakeDiscord):
        async def create_message(self, channel_id, payload):
            await super().create_message(channel_id, payload)
            if len(self.sent) == 2:
                raise RuntimeError("killed after Discord accepted it")
    discord = Crashing()
    n = notifier(discord)
    with pytest.raises(RuntimeError):
        run(n.run_once())
    drain(n)
    sent = ids_sent(discord)
    assert len(sent) == 4 and set(sent) == set(ids)


def test_an_earlier_releases_delivery_process_works_on_this_schema(alerts_clean):
    """Its two calls, as it makes them: 'permanent' no longer ends an alert, and a backlog goes out one by one."""
    ids = add(n=1) + add("error", "1 hour", n=3)
    with db(DELIVERY_ROLE) as conn:
        first = conn.execute("SELECT public.system_alert_claim(5, 30) ->> 'id'").fetchone()[0]
        assert first == ids[0] and conn.execute("SELECT public.system_alert_delivered(%s, 'permanent', 'discord_not_found')",
                                                (first,)).fetchone()[0] == "retry"
        assert conn.execute("SELECT public.system_alert_claim(5, 30)").fetchone()[0] is None
        conn.commit()
    channel(last_failure_at="1 minute")
    with db(DELIVERY_ROLE) as conn:
        for _ in ids:
            claimed = conn.execute("SELECT public.system_alert_claim(5, 30) ->> 'id'").fetchone()[0]
            assert conn.execute("SELECT public.system_alert_delivered(%s, 'sent', NULL)", (claimed,)).fetchone()[0] == "sent"
        conn.commit()
    assert all(alert(i)[4] is not None for i in ids)


def test_an_alert_given_up_before_the_upgrade_is_not_sent_but_still_counts(alerts_clean):
    (aid,) = add(ago="12 days", delivery_state="given_up_before_upgrade", delivery_attempts=5)
    discord = FakeDiscord()
    assert drain(notifier(discord)) == 0 and discord.sent == [] and "alerts_undelivered" in problems()
