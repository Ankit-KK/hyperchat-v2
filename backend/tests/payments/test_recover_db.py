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
from tests.integration import PG_HOST, db, fixture_db, make_streamer, requires_db, target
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


def test_above_the_threshold_one_operator_types_a_detailed_reason_and_the_amount(client):
    """Register tests 36 and 39: above Rs 5,000 a single operator gives a 100+ character reason and types the amount
    exactly; there is no second label, and dual control is never claimed. The alert is critical."""
    make_streamer("authtest-rec-big")
    r = client.post(f"/api/v1/public/streamers/authtest-rec-big/donations", json={"name": "Ravi", "amount": 6000},
                    headers={"origin": "https://hyperchat.space"})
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
