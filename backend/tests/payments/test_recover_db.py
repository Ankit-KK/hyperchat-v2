"""Single-operator recovery end to end on PostgreSQL (migration 0053 SEC-04; register tests 17, 18, 36, 39, 40): a real
checkout whose capture webhook never came, the CLI's three (scripted) Razorpay lookups, the typed confirmations, and
public.payment_recover_captured as hyperchat_payrecovery. Synthetic rows only (authtest-*)."""

import argparse
import asyncio
import json
from contextlib import asynccontextmanager

import psycopg
import pytest

from app.core.config import Settings
from app.payments import recover
from tests.integration import FRONT, PG_HOST, db, fixture_db, make_streamer, requires_db, target
from tests.payments.test_payments_db import (  # noqa: F401 (fixtures)
    D,
    aged,
    checkout,
    client,
    donation,
    rz_env,
    totals,
    webhook,
)

pytestmark = requires_db
REASON = "authtest: webhook delivery log shows no attempt; resend did not arrive"


@asynccontextmanager
async def connect(role: str):
    name, port = target()
    async with await psycopg.AsyncConnection.connect(f"host={PG_HOST} port={port} dbname={name} user={role}",
                                                     autocommit=True) as conn:
        yield conn


def recover_cli(client, order_id: str, answers, reason: str = REASON):
    printed, asked = [], list(answers)
    args = argparse.Namespace(order=order_id, operator="authtest-op", reason=reason)
    code = asyncio.run(recover.run(Settings(), args, client=client.fake, connect=connect,
                                   ask=lambda prompt: asked.pop(0), out=printed.append))
    return code, [json.loads(p) for p in printed]


def audit(order_id: str) -> list[tuple]:
    with fixture_db() as conn:
        return conn.execute("SELECT result, refusal, operator, enhanced_review FROM public.payment_recovery_events "
                            "WHERE order_id = %s ORDER BY id", (order_id,)).fetchall()


def test_a_lost_capture_is_recovered_once_by_one_operator_and_audited(client):
    sid = make_streamer("authtest-rec-ok")
    out = checkout(client, "authtest-rec-ok")
    payment = client.fake.captured(out["razorpay_order_id"], 10000)
    code, printed = recover_cli(client, out["order_id"], [out["order_id"]])
    assert code == 1 and printed[-1]["refusal"] == "too_recent"  # never a faster path than the webhook
    assert audit(out["order_id"]) == [("refused", "too_recent", "authtest-op", False)]
    aged(out["order_id"], 20)
    code, printed = recover_cli(client, out["order_id"], ["not-the-order"])  # the typed confirmation
    assert (code, printed[-1]) == (2, {"result": "stopped", "reason": "not_confirmed"})
    assert len(audit(out["order_id"])) == 1  # stopped in the tool: the database was not asked
    code, printed = recover_cli(client, out["order_id"], [out["order_id"]])
    assert code == 0 and printed[-1]["result"] == "recovered"
    row = donation(out["order_id"])
    assert (row["payment_status"], row["provider_payment_id"], row["moderation_status"]) == (
        "success", payment.id, "auto_approved")
    assert totals(sid) == [("Ravi", 100, 1)]
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.jobs WHERE dedupe_key = %s", (row["id"],)).fetchone()[0] == 2
    with fixture_db() as conn:
        (alert,) = conn.execute("SELECT context FROM public.system_alerts WHERE context->>'kind' = 'payment_recovered' "
                                "AND context->>'order_id' = %s", (out["order_id"],)).fetchone()
    assert alert["operator"] == "authtest-op" and alert["payment_id"] == payment.id and "Ravi" not in json.dumps(alert)
    code, printed = recover_cli(client, out["order_id"], [out["order_id"]])
    assert (code, printed[-1]) == (2, {"result": "stopped", "reason": "payment_status_success"})  # the tool sees it
    r = webhook(client, "payment.captured", out, payment.id, event_id="authtest-rec-late")  # the late webhook
    assert r.json() == {"status": "already_paid"} and totals(sid) == [("Ravi", 100, 1)]
    status = client.get(f"{D}/{out['order_id']}/status", headers={"x-status-token": out["status_token"]}).json()
    assert (status["state"], status["can_retry"]) == ("confirmed", False)


def test_two_captures_or_a_mismatch_stop_in_the_tool_and_write_nothing(client):
    make_streamer("authtest-rec-bad")
    two, bad = checkout(client, "authtest-rec-bad"), checkout(client, "authtest-rec-bad")
    client.fake.captured(two["razorpay_order_id"], 10000)
    client.fake.captured(two["razorpay_order_id"], 10000)
    client.fake.captured(bad["razorpay_order_id"], 9999)
    for out, reason in ((two, "captured_payments_2"), (bad, "amount_mismatch")):
        aged(out["order_id"], 20)
        code, printed = recover_cli(client, out["order_id"], [out["order_id"]])
        assert (code, printed[-1]) == (2, {"result": "stopped", "reason": reason})
        assert audit(out["order_id"]) == [] and donation(out["order_id"])["payment_status"] == "pending"


def test_a_partly_refunded_payment_is_not_recovered_and_nothing_is_written(client):
    """Q92-G3: the capture and a partial refund were both lost. The signed event, sent again, completes it."""
    sid = make_streamer("authtest-rec-refunded")
    out = checkout(client, "authtest-rec-refunded")
    payment = client.fake.captured(out["razorpay_order_id"], 10000)
    client.fake.refunded[payment.id] = 2500
    aged(out["order_id"], 20)
    for _ in range(2):
        code, printed = recover_cli(client, out["order_id"], [out["order_id"]])
        assert (code, printed) == (2, [{"result": "stopped", "reason": "payment_refunded"}])  # before any question
    assert audit(out["order_id"]) == [] and donation(out["order_id"])["payment_status"] == "pending"
    assert totals(sid) == []
    late = webhook(client, "payment.captured", out, payment.id, event_id="authtest-rec-refunded")
    assert late.json() == {"status": "completed"}


def test_a_fully_refunded_payment_is_not_recovered_and_nothing_is_written(client):
    """Razorpay then calls the payment 'refunded', no longer 'captured': no captured payment is left to recover."""
    sid = make_streamer("authtest-rec-fullref")
    out = checkout(client, "authtest-rec-fullref")
    payment = client.fake.captured(out["razorpay_order_id"], 10000, status="refunded")
    client.fake.refunded[payment.id] = 10000
    aged(out["order_id"], 20)
    for _ in range(2):
        code, printed = recover_cli(client, out["order_id"], [out["order_id"]])
        assert (code, printed) == (2, [{"result": "stopped", "reason": "captured_payments_0"}])
    assert audit(out["order_id"]) == [] and donation(out["order_id"])["payment_status"] == "pending"
    assert totals(sid) == []


def test_above_the_threshold_one_operator_types_a_detailed_reason_and_the_amount(client):
    """Register tests 36 and 39: above Rs 5,000 a single operator gives a 100+ character reason and types the amount
    exactly; there is no second label, and dual control is never claimed. The alert is critical."""
    make_streamer("authtest-rec-big")
    r = client.post(f"/api/v1/public/streamers/authtest-rec-big/donations", json={"name": "Ravi", "amount": 6000},
                    headers={"origin": FRONT})
    assert r.status_code == 201, r.text
    out = r.json()
    client.tokens.append(out["status_token"])
    client.fake.captured(out["razorpay_order_id"], 600000)
    aged(out["order_id"], 20)
    code, printed = recover_cli(client, out["order_id"], [out["order_id"]])
    assert (code, printed[-1]) == (2, {"result": "stopped", "reason": "enhanced_reason_too_short"})
    long_reason = REASON + "; the operator re-checked the Razorpay dashboard order page and payment page by hand."
    assert len(long_reason) >= 100
    code, printed = recover_cli(client, out["order_id"], [out["order_id"], "6000 INR"], long_reason)
    assert (code, printed[-1]) == (2, {"result": "stopped", "reason": "amount_not_acknowledged"})
    code, printed = recover_cli(client, out["order_id"], [out["order_id"], "6000.00 INR"], long_reason)
    assert code == 0 and (printed[-1]["result"], printed[-1]["enhanced_review"]) == ("recovered", True)
    assert audit(out["order_id"]) == [("recovered", None, "authtest-op", True)]
    with fixture_db() as conn:
        assert conn.execute("SELECT severity FROM public.system_alerts WHERE context->>'kind' = 'payment_recovered' "
                            "AND context->>'order_id' = %s", (out["order_id"],)).fetchone()[0] == "critical"


def test_the_api_role_cannot_recover_or_read_the_audit(client):
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with db() as conn:
            conn.execute("SELECT public.payment_recover_captured('x', '{}'::jsonb, 'x', 'xxxxxxxxxx', NULL)")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with db() as conn:
            conn.execute("SELECT 1 FROM public.payment_recovery_events")


def test_a_late_recovery_skips_the_event_and_notification_but_stays_in_the_moderation_queue(client):
    """T37 (coordinator 2026-12-02): a donation recovered 30+ days after checkout gets no new-donation event and no
    moderator_notify job (the writers' retention rules, as for a late webhook). The CLI result and the payment_recovered
    alert say both were skipped, and a donation held for moderation still sits in the dashboard's moderation queue
    and its pending count, which have no age bound."""
    from app.cli import connection_factory
    from app.dashboard.repository import DashboardRepository

    sid = make_streamer("authtest-rec-late")
    with fixture_db() as conn:
        conn.execute("UPDATE public.streamers SET text_approval_required = true WHERE id = %s", (sid,))
    out = checkout(client, "authtest-rec-late")
    client.fake.captured(out["razorpay_order_id"], 10000)
    aged(out["order_id"], 31 * 24 * 60)
    code, printed = recover_cli(client, out["order_id"], [out["order_id"]])
    assert code == 0 and printed[-1]["result"] == "recovered"
    assert (printed[-1]["new_donation_event"], printed[-1]["moderator_notify"]) == ("skipped_retention",
                                                                                 "skipped_retention")
    row = donation(out["order_id"])
    assert (row["payment_status"], row["moderation_status"]) == ("success", "pending")
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.realtime_outbox WHERE subject_id = %s",
                            (row["id"],)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM public.jobs WHERE dedupe_key = %s", (row["id"],)).fetchone()[0] == 0
        (alert,) = conn.execute("SELECT context FROM public.system_alerts WHERE context->>'kind' = 'payment_recovered' "
                                "AND context->>'order_id' = %s", (out["order_id"],)).fetchone()
    assert (alert["new_donation_event"], alert["moderator_notify"]) == ("skipped_retention", "skipped_retention")
    repo = DashboardRepository(connection_factory(Settings()))
    queue = asyncio.run(repo.donations(sid, statuses=("pending",), limit=50, after=None, queue=True))
    assert [d["donation_id"] for d in queue] == [row["id"]]
    assert asyncio.run(repo.pending_count(sid)) == 1


def _follow_ups(sid: str, did: str) -> dict:
    """The realtime and job rows a completion wrote, ids and times normalised (the app path vs the recovery SQL)."""
    with fixture_db() as conn:
        outbox = conn.execute(
            "SELECT channel, event, subject_id IS NOT NULL, facts, replace(coalesce_key, streamer_id::text, '<sid>'), "
            "max_attempts, status FROM public.realtime_outbox WHERE streamer_id = %s ORDER BY event", (sid,)).fetchall()
        jobs = conn.execute(
            "SELECT kind, payload = jsonb_build_object('donation_id', %s::text), max_attempts, status, "
            "round(extract(epoch FROM available_at - created_at)) FROM public.jobs WHERE dedupe_key = %s "
            "ORDER BY kind", (did, did)).fetchall()
    return {"outbox": outbox, "jobs": jobs}


def test_recovery_writes_the_same_follow_ups_as_a_webhook_completion(client):
    """Coordinator Q2 / T37: the recovery definer's follow-ups (through 0054's realtime_emit and job_enqueue since
    0060) equal what the API writes after a signed completion (an auto-approved text donation of an identically
    configured creator)."""
    hook_sid, rec_sid = make_streamer("authtest-rec-eqw"), make_streamer("authtest-rec-eqr")
    hook, rec = checkout(client, "authtest-rec-eqw"), checkout(client, "authtest-rec-eqr")
    for out in (hook, rec):
        client.fake.captured(out["razorpay_order_id"], 10000)
    pid = client.fake.order_payment_lists[hook["razorpay_order_id"]][0].id
    assert webhook(client, "payment.captured", hook, pid, event_id="authtest-rec-eq").json() == {"status": "completed"}
    aged(rec["order_id"], 20)
    assert recover_cli(client, rec["order_id"], [rec["order_id"]])[0] == 0
    a = _follow_ups(hook_sid, donation(hook["order_id"])["id"])
    b = _follow_ups(rec_sid, donation(rec["order_id"])["id"])
    assert a == b and [e[1] for e in a["outbox"]] == ["goal-progress", "leaderboard-updated", "new-donation"]
    assert [j[0] for j in a["jobs"]] == ["donation_audio", "moderator_notify"]
