"""Migration 0054 on PostgreSQL (scratch database, see tests/integration.py): the SEC-03 launch gate and SEC-06.

  * a stolen runtime credential (hyperchat_app, hyperchat_worker) can neither forge, rewind, silence nor replay an
    outbox event, a job or an operator alert, nor clear generated audio or re-arm a played alert
  * the writers keep every legitimate path working (the regressions are the existing suites: tests/realtime,
    tests/jobs, tests/alerts, tests/obs, tests/bots, tests/dashboard)
  * register tests 41 (readiness gate) and 42-45 (the captured-but-unfinalized monitor), with a fake Razorpay
    client only: no provider is ever contacted
"""

import asyncio
import secrets
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from app.alerts import Alerts
from app.dashboard.repository import DashboardRepository
from app.jobs.queue import JobQueue
from app.launch_gate import checkout_readiness
from app.obs.queue import AudioQueue, ReplayRateLimited
from app.payments.accounts import PaymentAccounts
from app.payments.razorpay import Payment, RazorpayAccount, RazorpayError
from app.paymonitor import Monitor
from app.realtime import outbox
from app.storage.memory import InMemoryObjectStore
from tests.integration import db, fixture_db, make_donation, make_streamer, requires_db, wipe_alerts
from tests.jobs.test_jobs_db import factory

pytestmark = requires_db
RUNTIME = ("hyperchat_app", "hyperchat_worker")
DENIED = psycopg.errors.InsufficientPrivilege
BASE = "https://pub.example.r2.dev"


def run(coro):
    return asyncio.run(coro)


def as_role(role: str) -> psycopg.Connection:
    return db(role)


@pytest.fixture
def clean(env):
    yield


@pytest.fixture
def quiet_alerts(env, strict_scratch_db):
    """system_alerts and the monitor's runs start empty (alert rows carry no synthetic marker)."""
    def wipe():
        wipe_alerts()
        with fixture_db() as conn:
            conn.execute("DELETE FROM public.payment_monitor_runs")
    wipe()
    yield
    wipe()


def paid(sid=None, **cols) -> tuple[str, str]:
    sid = sid or make_streamer("authtest-54-" + secrets.token_hex(4))
    did = make_donation(sid, 100, payment="success", moderation=cols.pop("moderation", "approved"))
    if cols:
        with fixture_db() as conn:
            sets = ", ".join(f"{k} = %({k})s" for k in cols)
            conn.execute(f"UPDATE public.donations SET {sets} WHERE id = %(id)s", {**cols, "id": did})
    return sid, did


def emit(sid, event, subject=None, facts=None, role="hyperchat_app") -> bool:
    with as_role(role) as conn:
        return conn.execute("SELECT public.realtime_emit(%s, %s, %s, %s)",
                            (sid, event, subject, Jsonb(facts or {}))).fetchone()[0]


def enqueue(kind, did, role="hyperchat_app", dedupe=None, delay=0.0):
    with as_role(role) as conn:
        return conn.execute("SELECT public.job_enqueue(%s, %s, %s, %s)",
                            (kind, dedupe or did, Jsonb({"donation_id": did}), delay)).fetchone()[0]


def outbox_row(sid, event="new-donation", status="pending") -> int:
    with fixture_db() as conn:  # a raw row in a given state (fixture)
        return conn.execute("INSERT INTO public.realtime_outbox (streamer_id, channel, event, status, locked_by, "
                            "locked_until, published_at) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                            (sid, outbox.EVENT_CHANNELS[event], event, status,
                             "w" if status == "publishing" else None,
                             datetime.now(UTC) + timedelta(seconds=30) if status == "publishing" else None,
                             datetime.now(UTC) if status == "published" else None)).fetchone()[0]


def job_row(did, status) -> str:
    with fixture_db() as conn:
        return conn.execute("INSERT INTO public.jobs (kind, dedupe_key, payload, status, attempts, max_attempts, "
                            "locked_by, locked_until, completed_at) VALUES ('donation_audio', %s, %s, %s, 1, 4, %s, %s, "
                            "%s) RETURNING id::text",
                            (did, Jsonb({"donation_id": did}), status, "w" if status == "running" else None,
                             datetime.now(UTC) + timedelta(minutes=3) if status == "running" else None,
                             datetime.now(UTC) if status in ("succeeded", "failed") else None)).fetchone()[0]


# ── a runtime credential writes nothing directly ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("role", RUNTIME)
def test_runtime_roles_cannot_insert_delete_or_rewrite_the_three_tables(clean, role):
    sid, did = paid()
    oid, jid = outbox_row(sid, status="published"), job_row(did, "succeeded")
    attempts = [
        ("INSERT INTO public.realtime_outbox (streamer_id, channel, event) VALUES (%s, 'dashboard', 'new-donation')",
         (sid,)),
        ("INSERT INTO public.jobs (kind, dedupe_key, max_attempts) VALUES ('donation_audio', %s, 4)", (did,)),
        ("INSERT INTO public.system_alerts (source, severity, message, context) VALUES ('payments', 'critical', 'x', "
         "'{\"kind\": \"captured_without_donation\"}')", None),
        ("DELETE FROM public.realtime_outbox WHERE id = %s", (oid,)),
        ("DELETE FROM public.jobs WHERE id = %s", (jid,)),
        ("DELETE FROM public.system_alerts", None),
        ("UPDATE public.realtime_outbox SET event = 'vaani-celebration' WHERE id = %s", (oid,)),
        ("UPDATE public.realtime_outbox SET subject_id = %s WHERE id = %s", (did, oid)),
        ("UPDATE public.realtime_outbox SET facts = '{\"action\": \"approve\"}' WHERE id = %s", (oid,)),
        ("UPDATE public.jobs SET payload = '{}' WHERE id = %s", (jid,)),
        ("UPDATE public.jobs SET kind = 'moderator_notify' WHERE id = %s", (jid,)),
        ("UPDATE public.system_alerts SET notified_at = now()", None),
        ("UPDATE public.system_alerts SET context = '{}'", None),
        ("SELECT nextval('public.realtime_outbox_id_seq')", None),
        ("UPDATE public.moderation_actions SET action_type = 'approve' WHERE action_type = 'replay'", None),
        ("DELETE FROM public.moderation_actions WHERE action_type = 'replay'", None),
    ]
    for sql, params in attempts:
        with as_role(role) as conn, pytest.raises(DENIED):
            conn.execute(sql, params)


@pytest.mark.parametrize("role", RUNTIME)
def test_a_finished_or_skipped_state_is_never_rewound_or_skipped_to(clean, role):
    sid, did = paid()
    refused = [
        ("UPDATE public.realtime_outbox SET status = 'pending' WHERE id = %s", outbox_row(sid, status="published")),
        ("UPDATE public.realtime_outbox SET status = 'publishing', attempts = attempts + 1, locked_by = 'w', "
         "locked_until = now() + interval '30 seconds' WHERE id = %s", outbox_row(sid, status="expired")),
        ("UPDATE public.realtime_outbox SET status = 'published', published_at = now() WHERE id = %s",
         outbox_row(sid, status="pending")),  # never claimed: never published
        ("UPDATE public.realtime_outbox SET status = 'publishing', locked_by = 'w', "
         "locked_until = now() + interval '30 seconds' WHERE id = %s", outbox_row(sid, status="pending")),  # no +1
        ("UPDATE public.realtime_outbox SET attempts = 0 WHERE id = %s", outbox_row(sid, status="pending")),
        ("UPDATE public.jobs SET status = 'queued', locked_by = NULL, locked_until = NULL, completed_at = NULL "
         "WHERE id = %s", job_row(did, "succeeded")),
        ("UPDATE public.jobs SET status = 'queued', locked_by = NULL, locked_until = NULL WHERE id = %s",
         job_row(paid()[1], "failed")),
        ("UPDATE public.jobs SET status = 'succeeded', completed_at = now() WHERE id = %s",
         job_row(paid()[1], "queued")),  # never run
        ("UPDATE public.jobs SET attempts = 0 WHERE id = %s", job_row(paid()[1], "running")),
        ("UPDATE public.jobs SET status = 'running', attempts = attempts + 1 WHERE id = %s",
         job_row(paid()[1], "running")),  # the lease has not expired: no takeover
    ]
    for sql, row in refused:
        with as_role(role) as conn, pytest.raises(DENIED):
            conn.execute(sql, (row,))


# ── the writers' rules ────────────────────────────────────────────────────────────────────────────────────────────

def test_realtime_emit_writes_donation_events_only_for_that_creators_paid_donation(clean):
    sid, did = paid()
    other, _ = paid()
    _, unpaid = paid(payment_status="pending")
    assert emit(sid, "new-donation", unpaid) is False
    assert emit(other, "new-donation", did) is False  # another creator's donation
    assert emit(sid, "new-donation", did) is True
    assert emit(sid, "new-donation", did) is False  # once per donation (re-sent events)
    assert emit(sid, "audio-now-playing", did, {"kind": "tts"}) is False  # no claim in this transaction
    assert emit(sid, "donation-updated", did, {"action": "approve", "previous_status": "pending"}) is True
    assert emit(sid, "donation-updated", did, {"kind": "tts"}) is False
    assert emit(sid, "audio-ready", did) is False  # no audio
    assert emit(sid, "goal-progress", did) is False  # coalesced events carry no subject
    assert emit(sid, "goal-progress") is True and emit(sid, "goal-progress") is False  # one pending per creator
    for bad in ({"message": "hi"}, {"action": "Approve!"}, {"action": 1}):
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            emit(sid, "donation-updated", did, bad)
    with pytest.raises(psycopg.errors.InvalidParameterValue):
        emit(sid, "stats-update")
    _, old = paid(sid, created_at=datetime.now(UTC) - timedelta(days=8))
    assert emit(sid, "new-donation", old) is False  # older than the outbox keeps rows: never again
    _, vaani = paid(sid, moderation="auto_approved")
    assert emit(sid, "vaani-celebration", vaani) is True and emit(sid, "vaani-celebration", vaani) is False


def test_audio_now_playing_only_with_the_claim_that_played_it(clean):
    slug = "authtest-54-np" + secrets.token_hex(3)
    sid = make_streamer(slug)
    _, did = paid(sid, audio_scheduled_at=datetime.now(UTC) - timedelta(minutes=1),
                  tts_audio_url=f"{BASE}/tts-audio/SID/DID.mp3")
    with fixture_db() as conn:  # the creator-and-donation keyed object name
        conn.execute("UPDATE public.donations SET tts_audio_url = %s WHERE id = %s",
                     (f"{BASE}/tts-audio/{sid}/{did}.mp3", did))
    r = run(AudioQueue(factory()).claim(sid, slug, BASE, InMemoryObjectStore(BASE)))
    assert r.item is not None and r.item.donation["id"] == did
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.realtime_outbox WHERE subject_id = %s AND "
                            "event = 'audio-now-playing'", (did,)).fetchone()[0] == 1
    assert emit(sid, "audio-now-playing", did, {"kind": "tts"}) is False  # a later forged one


def test_job_enqueue_spends_no_quota_twice_and_notifies_once(clean):
    sid, did = paid()
    _, unpaid = paid(payment_status="pending")
    assert enqueue("donation_audio", unpaid) is None
    _, has_audio = paid(tts_audio_url=f"{BASE}/x.mp3")
    assert enqueue("donation_audio", has_audio) is None  # generated already: no second TTS spend
    _, held = paid(moderation="pending")
    assert enqueue("donation_audio", held) is None
    assert enqueue("donation_audio", did) is not None and enqueue("donation_audio", did) is None  # active dedupe
    first = enqueue("moderator_notify", did, role="hyperchat_worker")
    assert first is not None
    with fixture_db() as conn:
        conn.execute("UPDATE public.jobs SET status = 'succeeded', completed_at = now() WHERE id = %s", (first,))
    assert enqueue("moderator_notify", did) is None  # never notified twice
    _, voice = paid(voice_message_url=f"{BASE}/voice-messages/a_1700000000000_{'0' * 32}.webm")
    assert enqueue("voice_transcription", voice) is None  # 0116: only transcription_request, which counts them
    for kind, dedupe, delay in (("donation_audio", "authtest-other", 0.0), ("donation_audio", None, -1.0),
                                ("donation_audio", None, 3601.0), ("donation_audio", None, float("nan")),
                                ("cleanup", None, 0.0), ("transcription", None, 0.0)):
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            enqueue(kind, did, dedupe=dedupe, delay=delay)


def test_system_alert_record_refuses_forgery_dedupes_captures_and_rate_limits(quiet_alerts):
    def record(kind, source, code, context, role="hyperchat_app"):
        with as_role(role) as conn:
            return conn.execute("SELECT public.system_alert_record(%s, %s, %s, %s)",
                                (kind, source, code, Jsonb(context))).fetchone()[0]
    for kind, source, code, ctx in (("payment_capture_unfinalized", "payments_monitor", "x", {}),  # monitor only
                                    ("alerts_rate_limited", "alerts", "x", {}), ("job_failed", "payments", "x", {}),
                                    ("job_failed", "worker", "Not A Code", {}),
                                    ("job_failed", "worker", "x", {"kind": "payment_on_hold"}),
                                    ("job_failed", "worker", "x", {"delivery_attempts": 5}),
                                    ("job_failed", "worker", "x", {"nested": {"a": 1}}),
                                    ("job_failed", "worker", "x", {"line": "a\nb"})):
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            record(kind, source, code, ctx)
    cap = {"payment_id": "pay_MON54" + secrets.token_hex(3), "order_id": "order_MON54", "account": "primary"}
    resolution = {"payment_id": cap["payment_id"], "reason": "refunded",
                  "actor_user_id": "00000000-0000-4000-8000-000000000000"}
    assert record("captured_without_donation_resolved", "payments", "refunded", resolution) is None  # nothing open
    # the payment-critical kinds are written only by the definer that observes the fact (0053's receive and
    # recovery definers, the monitor's): never through the runtime path, so never forged and their budget never spent
    for kind, source in (("captured_without_donation", "payments"), ("payment_recovered", "payments"),
                         ("payment_recovery_refused", "payments"), ("payment_capture_unfinalized", "payments_monitor"),
                         ("payment_monitor_failed", "payments_monitor"), ("alert_rearmed", "alerts")):
        for role in RUNTIME:
            with pytest.raises(psycopg.errors.InvalidParameterValue):
                record(kind, source, "refund_required", cap, role=role)
    with fixture_db() as conn:  # an open capture, as 0053's receive definer writes it
        conn.execute("INSERT INTO public.system_alerts (source, severity, message, context) VALUES ('payments', "
                     "'critical', 'refund_required', %s)", (Jsonb({"kind": "captured_without_donation", **cap}),))
    # NULL never slips through a refusal: a resolution without its actor
    assert record("captured_without_donation_resolved", "payments", "refunded",
                  {"payment_id": cap["payment_id"], "reason": "refunded"}) is None
    assert record("captured_without_donation_resolved", "payments", "refunded", resolution) is not None
    assert record("captured_without_donation_resolved", "payments", "refunded", resolution) is None  # once
    for _ in range(60):
        assert record("job_failed", "worker", "provider_auth", {"job_id": "x"}) is not None
    assert record("job_failed", "worker", "provider_auth", {"job_id": "x"}) is None  # over the rate
    assert record("job_failed", "worker", "provider_auth", {"job_id": "x"}) is None
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.system_alerts WHERE context->>'kind' = 'alerts_rate_limited' "
                            "AND context->>'limited_kind' = 'job_failed'").fetchone()[0] == 1  # said once


def test_only_the_delivery_role_claims_or_marks_an_alert_and_never_twice(quiet_alerts):
    aid = run(Alerts(factory()).record(kind="job_failed", source="worker", code="provider_auth", job_id="x"))
    for role in (*RUNTIME, "hyperchat_paymonitor", "hyperchat_readonly"):
        for sql in ("SELECT public.system_alert_claim(5, 1)",
                    f"SELECT public.system_alert_delivered('{aid}', 'sent', NULL)"):
            with as_role(role) as conn, pytest.raises(DENIED):
                conn.execute(sql)
    with as_role("hyperchat_alertdelivery") as conn:
        assert conn.execute("SELECT public.system_alert_delivered(%s, 'retryable', 'discord_timeout')",
                            (aid,)).fetchone()[0] == "retry"
        assert conn.execute("SELECT public.system_alert_delivered(%s, 'sent', NULL)", (aid,)).fetchone()[0] == "sent"
        assert conn.execute("SELECT public.system_alert_delivered(%s, 'sent', NULL)", (aid,)).fetchone()[0] is None
        assert conn.execute("SELECT public.system_alert_claim(5, 0)").fetchone()[0] is None  # not again
        with pytest.raises(DENIED):
            conn.execute("SELECT * FROM public.system_alerts")  # it reads only what it claims
    with fixture_db() as conn:
        assert conn.execute("SELECT notified_at IS NOT NULL, context->>'delivery_attempts' FROM public.system_alerts "
                            "WHERE id = %s", (aid,)).fetchone() == (True, "2")


# ── audio and replay ──────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("role", RUNTIME)
def test_generated_audio_is_never_cleared_and_a_played_alert_never_re_armed_directly(clean, role):
    sid, did = paid(tts_audio_url=f"{BASE}/tts-audio/a/b.mp3", audio_played_at=datetime.now(UTC))
    for sql in ("UPDATE public.donations SET tts_audio_url = NULL WHERE id = %s",
                "UPDATE public.donations SET tts_audio_url = 'https://evil.example/x.mp3' WHERE id = %s",
                "UPDATE public.donations SET audio_played_at = NULL WHERE id = %s",
                "UPDATE public.donations SET audio_played_at = now() - interval '1 day' WHERE id = %s",
                "UPDATE public.donations SET created_at = now() WHERE id = %s"):
        with as_role(role) as conn, pytest.raises(DENIED):
            conn.execute(sql, (did,))
    with as_role(role) as conn:  # maintenance's legacy repoint to the silence object stays possible
        conn.execute("UPDATE public.donations SET tts_audio_url = %s WHERE id = %s",
                     (f"{BASE}/system/silence.mp3", did))


def test_replay_goes_through_its_definer_with_the_database_rate(clean):
    sid, did = paid(tts_audio_url=f"{BASE}/tts-audio/a/b.mp3", audio_played_at=datetime.now(UTC))
    q = AudioQueue(factory())
    run(q.replay(sid, did, actor_user_id=None, actor_label="Dashboard"))
    with db() as conn:
        assert conn.execute("SELECT audio_played_at FROM public.donations WHERE id = %s", (did,)).fetchone()[0] is None
    with fixture_db() as conn:  # 29 more replays inside the hour
        conn.execute("INSERT INTO public.moderation_actions (streamer_id, moderator_name, donation_id, action_type, "
                     "action_source, previous_status, new_status) SELECT %s, 'x', %s, 'replay', 'dashboard', "
                     "'approved', 'approved' FROM generate_series(1, 29)", (sid, did))
        # past the API's per-donation cooldown (REQ-P3), still inside the hour the database counts
        conn.execute("UPDATE public.moderation_actions SET created_at = created_at - interval '1 minute' "
                     "WHERE donation_id = %s", (did,))
    with pytest.raises(ReplayRateLimited):
        run(q.replay(sid, did, actor_user_id=None, actor_label="Dashboard"))


# ── SEC-06: the captured-but-unfinalized monitor (register tests 42-45) ───────────────────────────────────────────

ACCOUNTS = PaymentAccounts({"primary": RazorpayAccount("primary", "rzp_test_P54", SecretStr("TEST-ONLY"), None)})


class FakeRazorpay:
    """Razorpay, faked: the captured list and per-order payments. Never a network call."""

    def __init__(self, captured=(), orders=None, error=None):
        self.captured, self.orders, self.error, self.calls = list(captured), orders or {}, error, []
        self.refunds, self.disputes, self.reversal_error = [], [], None  # (created, item) each: Q92-G4

    async def captured_payments(self, account, from_ts, to_ts, *, max_pages):
        self.calls.append(("list", from_ts, to_ts))
        if self.error:
            raise RazorpayError(self.error)
        return self.captured

    async def reversals(self, account, kind, from_ts, to_ts):
        self.calls.append((kind, from_ts, to_ts))
        if self.reversal_error == kind:
            raise RazorpayError("page_cap")
        return [item for created, item in getattr(self, kind) if from_ts <= created <= to_ts]

    async def order_payments(self, account, order_id):
        self.calls.append(("order", order_id))
        return self.orders.get(order_id, [])


def pending_order(minutes_ago=20) -> tuple[str, str, str]:
    """A V2 checkout order still pending (its webhook never arrived): (donation id, order id, creator)."""
    sid = make_streamer("authtest-54m-" + secrets.token_hex(4))
    did = make_donation(sid, 100, payment="pending", moderation="pending", name="Private Donor", message="secret words")
    order = "order_P54" + secrets.token_hex(5)
    with fixture_db() as conn:
        conn.execute("UPDATE public.donations SET provider_order_id = %s, payment_account = 'primary', "
                     "created_at = now() - make_interval(mins => %s) WHERE id = %s", (order, minutes_ago, did))
    return did, order, sid


def monitor(client) -> Monitor:
    return Monitor(factory("hyperchat_paymonitor"), ACCOUNTS, client)


def monitor_alerts() -> list[tuple]:
    with fixture_db() as conn:
        return conn.execute("SELECT source, severity, message, context FROM public.system_alerts WHERE "
                            "context->>'kind' = 'payment_capture_unfinalized' ORDER BY created_at").fetchall()


def test_42_a_capture_with_no_webhook_is_found_by_the_monitor_alone(quiet_alerts):
    did, order, _ = pending_order()
    pid = "pay_P54" + secrets.token_hex(5)
    with fixture_db() as conn:
        events = conn.execute("SELECT count(*) FROM public.payment_webhook_events").fetchone()[0]
    summary = run(monitor(FakeRazorpay([Payment(pid, order, "captured", 10000, "INR")])).run_once())
    assert summary["error"] is None and summary["alerted"] == 1
    assert monitor_alerts() == [("payments_monitor", "critical", "capture_unfinalized",
                                 {"kind": "payment_capture_unfinalized", "order_id": order, "payment_id": pid,
                                  "account": "primary"})]
    with fixture_db() as conn:  # the receiver played no part, and the donation is untouched
        assert conn.execute("SELECT count(*) FROM public.payment_webhook_events").fetchone()[0] == events
        assert conn.execute("SELECT payment_status FROM public.donations WHERE id = %s", (did,)).fetchone()[0] == \
            "pending"
    # an order the list did not show (a later page, another window) is looked up on its own
    _, order2, _ = pending_order()
    pid2 = "pay_P54" + secrets.token_hex(5)
    summary = run(monitor(FakeRazorpay([], {order2: [Payment(pid2, order2, "captured", 10000, "INR")]})).run_once())
    assert summary["alerted"] == 1 and monitor_alerts()[-1][3]["payment_id"] == pid2


def test_43_one_alert_past_the_threshold_with_no_secret_or_donor_data_and_never_repeated(quiet_alerts):
    _, fresh, _ = pending_order(minutes_ago=5)  # within the threshold: not looked up, never alerted
    _, order, _ = pending_order()
    pid = "pay_P54" + secrets.token_hex(5)
    client = FakeRazorpay([Payment(pid, order, "captured", 10000, "INR")])
    for _ in range(3):
        run(monitor(client).run_once())
    alerts = monitor_alerts()
    assert len(alerts) == 1 and set(alerts[0][3]) == {"kind", "order_id", "payment_id", "account"}
    text = repr(alerts)
    assert "Private Donor" not in text and "secret words" not in text and "TEST-ONLY" not in text
    assert ("order", fresh) not in client.calls
    (_, from_ts, to_ts) = client.calls[0]
    assert to_ts - from_ts == 3 * 86400 - 15 * 60  # the list window ends at the threshold
    with fixture_db() as conn:  # once the donation is paid by a payment, that payment is never alerted again
        conn.execute("UPDATE public.donations SET payment_status = 'success', provider_payment_id = %s "
                     "WHERE provider_order_id = %s", (pid, order))
    run(monitor(FakeRazorpay([Payment(pid, order, "captured", 10000, "INR")])).run_once())
    assert len(monitor_alerts()) == 1  # (a second, different capture on it is: test_t_gp_12 below)


def test_t_gp_12_a_second_capture_on_a_paid_order_is_alerted_once_and_the_paying_one_never(quiet_alerts):
    """F8, monitor half: the receiver is not involved at all (a lost delivery). The definer and the run both compare
    by payment id, never by "the order is paid"."""
    did, order, _ = pending_order()
    paying, second = "pay_P54" + secrets.token_hex(5), "pay_P54" + secrets.token_hex(5)
    with fixture_db() as conn:
        conn.execute("UPDATE public.donations SET payment_status = 'success', provider_payment_id = %s "
                     "WHERE id = %s", (paying, did))
    client = FakeRazorpay([Payment(paying, order, "captured", 10000, "INR"),
                           Payment(second, order, "captured", 10000, "INR")])
    for _ in range(3):  # repeated runs add nothing
        summary = run(monitor(client).run_once())
        assert summary["error"] is None
    alerts = monitor_alerts()
    assert [a[3]["payment_id"] for a in alerts] == [second]
    assert alerts[0][3] == {"kind": "payment_capture_unfinalized", "order_id": order, "payment_id": second,
                            "account": "primary"}
    # the definer alone (called as the monitor role) applies the same rule
    with as_role("hyperchat_paymonitor") as conn:
        assert conn.execute("SELECT public.payment_monitor_alert('razorpay', %s, %s, 'primary')",
                            (order, paying)).fetchone()[0] is None
        third = "pay_P54" + secrets.token_hex(5)
        assert conn.execute("SELECT public.payment_monitor_alert('razorpay', %s, %s, 'primary')",
                            (order, third)).fetchone()[0] is not None
    with fixture_db() as conn:  # nothing about the donation changed
        assert conn.execute("SELECT payment_status, provider_payment_id FROM public.donations WHERE id = %s",
                            (did,)).fetchone() == ("success", paying)


def test_44_the_monitor_can_alert_but_never_finalize_credit_or_record_evidence(quiet_alerts):
    did, order, _ = pending_order()
    with as_role("hyperchat_paymonitor") as conn:
        for sql in ("UPDATE public.donations SET payment_status = 'success' WHERE id = %s",
                    "DELETE FROM public.donations WHERE id = %s",
                    "SELECT donor_name FROM public.donations WHERE id = %s",
                    "SELECT message FROM public.donations WHERE id = %s",
                    "INSERT INTO public.payment_webhook_events SELECT * FROM public.payment_webhook_events "
                    "WHERE id::text = %s",
                    "INSERT INTO public.payment_integrity_events SELECT * FROM public.payment_integrity_events "
                    "WHERE id::text = %s",
                    "SELECT public.realtime_emit(NULL, 'new-donation', %s::uuid, '{}')",
                    "SELECT public.job_enqueue('moderator_notify', %s, '{}', 0)",
                    "SELECT public.system_alert_record('job_failed', 'worker', 'x', jsonb_build_object('id', %s::text))",
                    "SELECT public.donation_accounting_apply(%s::uuid, 0, NULL, '{}', '{}')",
                    "SELECT * FROM public.payment_monitor_runs WHERE ok = (%s::text IS NULL)"):
            with pytest.raises(DENIED):
                conn.execute(sql, (did,))
        rights = conn.execute("""
            SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'public' AND has_function_privilege('hyperchat_paymonitor', p.oid, 'EXECUTE')
              AND p.prosecdef ORDER BY 1""").fetchall()
    # 0084 (W4 B): the payout gate (read) and the reversal monitor's alerts and run record; 0088 (W8): the Stripe
    # monitor's expiry alerts, the reconciler's findings and the coverage (read); 9023 (Q92-G4): the same for Razorpay
    assert [r[0] for r in rights] == ["payment_monitor_alert", "payment_monitor_expiry_alerts",
                                      "payment_monitor_heartbeat", "payment_payout_gate",
                                      "payment_razorpay_coverage", "payment_razorpay_reconciler_record",
                                      "payment_reconciler_record",
                                      "payment_reversal_monitor", "payment_reversal_monitor_failed",
                                      "payment_stripe_coverage"]


def test_45_and_41_checkout_readiness_refuses_while_the_monitor_or_0054_is_missing(quiet_alerts):
    def ready():
        return run(checkout_readiness(factory()))
    assert ready() == (False, ["monitor_missing"])  # 0054 in place, but no monitor run yet
    run(monitor(FakeRazorpay(error="auth")).run_once())  # a failing monitor (e.g. a revoked key)
    assert ready() == (False, ["monitor_failing"])
    with fixture_db() as conn:
        failed = conn.execute("SELECT severity, message FROM public.system_alerts WHERE context->>'kind' = "
                              "'payment_monitor_failed'").fetchall()
    assert failed == [("error", "razorpay_auth")]
    run(monitor(FakeRazorpay()).run_once())
    assert ready() == (True, [])
    with fixture_db() as conn:
        conn.execute("UPDATE public.payment_monitor_runs SET finished_at = now() - interval '16 minutes'")
    assert ready() == (False, ["monitor_stale"])
    run(monitor(FakeRazorpay()).run_once())
    # test 41: any 0054 piece removed or a write right restored -> not ready; moderation keeps working meanwhile
    sid, did = paid(moderation="pending")
    for broken, repair in (
            ("ALTER TABLE public.jobs DISABLE TRIGGER jobs_state_guard",
             "ALTER TABLE public.jobs ENABLE TRIGGER jobs_state_guard"),
            ("GRANT INSERT ON public.realtime_outbox TO hyperchat_worker",
             "REVOKE INSERT ON public.realtime_outbox FROM hyperchat_worker"),
            ("ALTER FUNCTION public.job_enqueue(text, text, jsonb, double precision) SECURITY INVOKER",
             "ALTER FUNCTION public.job_enqueue(text, text, jsonb, double precision) SECURITY DEFINER")):
        with fixture_db() as conn:
            conn.execute(broken)
        try:
            ok, problems = ready()
            assert not ok and problems and not any(p.startswith("monitor_") for p in problems), broken
            if broken.startswith("ALTER TABLE"):  # authorized moderation is not gated
                assert run(DashboardRepository(factory()).moderate(
                    sid, did, "approve", actor_user_id=None, actor_label="Dashboard", notes=None)) is not None
        finally:
            with fixture_db() as conn:
                conn.execute(repair)
    assert ready() == (True, [])


def test_41_readiness_fails_closed_without_0054():
    """The gate itself: a database without payment_launch_readiness (0054 not applied), an error, or a malformed
    answer is never ready."""
    from contextlib import asynccontextmanager

    def answering(value=None, error=None):
        class Cur:
            async def execute(self, sql, params=None):
                if error:
                    raise error

            async def fetchone(self):
                return (value,)

        class Conn:
            def cursor(self):
                @asynccontextmanager
                async def c():
                    yield Cur()
                return c()

        @asynccontextmanager
        async def connect():
            yield Conn()
        return connect
    missing = psycopg.errors.UndefinedFunction("function public.payment_launch_readiness() does not exist")
    assert run(checkout_readiness(answering(error=missing))) == (False, ["readiness_unavailable"])
    assert run(checkout_readiness(answering({"ready": True}))) == (False, ["readiness_malformed"])
    assert run(checkout_readiness(answering({"ready": "yes", "problems": []}))) == (False, [])
    assert run(checkout_readiness(answering({"ready": True, "problems": ["write:x"]}))) == (False, ["write:x"])
    assert run(checkout_readiness(answering({"ready": True, "problems": []}))) == (True, [])


# ── coordinator 2026-11-30: delivery must run (alerts_undelivered) and a given-up alert is re-armed, audited ─────

def _critical(minutes_ago: int, attempts: int | None = None) -> str:
    """A captured_without_donation alert recorded `minutes_ago`, optionally with its delivery given up (fixture)."""
    with fixture_db() as conn:
        ctx = {"kind": "captured_without_donation", "payment_id": "pay_RA54" + secrets.token_hex(4),
               "order_id": "order_RA54", "account": "primary"}
        if attempts is not None:
            ctx |= {"delivery_attempts": attempts, "delivery_error": "discord_forbidden"}
        if attempts == 5:  # what 0107 made of an alert 0054 had given up
            ctx["delivery_state"] = "given_up_before_upgrade"
        return conn.execute("INSERT INTO public.system_alerts (source, severity, message, context, created_at) "
                            "VALUES ('payments', 'critical', 'refund_required', %s, now() - make_interval(mins => %s)) "
                            "RETURNING id::text", (Jsonb(ctx), minutes_ago)).fetchone()[0]


def test_readiness_refuses_while_a_critical_alert_reached_nobody(quiet_alerts):
    run(monitor(FakeRazorpay()).run_once())
    ready = lambda: run(checkout_readiness(factory()))  # noqa: E731
    fresh = _critical(5)
    assert ready() == (True, [])  # within 15 minutes: delivery may still be on its way
    with fixture_db() as conn:
        conn.execute("UPDATE public.system_alerts SET created_at = now() - interval '16 minutes' WHERE id = %s",
                     (fresh,))
    assert ready() == (False, ["alerts_undelivered"])
    with as_role("hyperchat_alertdelivery") as conn:
        conn.execute("SELECT public.system_alert_delivered(%s, 'sent', NULL)", (fresh,))
    assert ready() == (True, [])
    _critical(30, attempts=5)  # given up: still nobody was told
    assert ready() == (False, ["alerts_undelivered"])


def _rearm(alert_id, operator="ops.ankit", reason="discord channel permissions fixed"):
    with fixture_db() as conn:  # the owner (through the migrator); no role holds EXECUTE
        return conn.execute("SELECT public.system_alert_rearm(%s, %s, %s)::text", (alert_id, operator, reason)).fetchone()[0]


def test_only_the_owner_re_arms_only_a_given_up_alert_audited_and_rate_limited(quiet_alerts):
    given_up, pending = _critical(30, attempts=5), _critical(30, attempts=2)
    for role in (*RUNTIME, "hyperchat_alertdelivery", "hyperchat_paymonitor", "hyperchat_readonly"):
        with as_role(role) as conn, pytest.raises(DENIED):
            conn.execute("SELECT public.system_alert_rearm(%s, 'x', 'a long enough reason')", (given_up,))
    with pytest.raises(psycopg.errors.CheckViolation):
        _rearm(pending)  # not given up: nothing to re-arm
    with pytest.raises(psycopg.errors.InvalidParameterValue):
        _rearm(given_up, reason="short")
    audit = _rearm(given_up)
    with fixture_db() as conn:
        ctx = conn.execute("SELECT context FROM public.system_alerts WHERE id = %s", (given_up,)).fetchone()[0]
        assert ctx["delivery_attempts"] == 0 and ctx["rearmed_count"] == 1 and ctx["delivery_error"] == "discord_forbidden"
        assert ctx["payment_id"].startswith("pay_RA54") and not {"delivery_attempted_at", "delivery_state"} & set(ctx)  # nothing else changed
        assert conn.execute("SELECT source, severity, message, context FROM public.system_alerts WHERE id = %s",
                            (audit,)).fetchone() == (
            "alerts", "warning", "rearmed", {"kind": "alert_rearmed", "rearmed_alert_id": given_up,
                                             "rearmed_kind": "captured_without_donation", "operator": "ops.ankit",
                                             "reason": "discord channel permissions fixed"})
    with as_role("hyperchat_alertdelivery") as conn:  # it is claimable again, and is delivered once
        assert conn.execute("SELECT public.system_alert_claim(5, 0) ->> 'id'").fetchone()[0] in (given_up, audit)
    with pytest.raises(psycopg.errors.CheckViolation):
        _rearm(given_up)  # no longer given up
    with fixture_db() as conn:  # the hourly cap
        conn.execute("INSERT INTO public.system_alerts (source, severity, message, context) SELECT 'alerts', 'warning', "
                     "'rearmed', jsonb_build_object('kind', 'alert_rearmed') FROM generate_series(1, 9)")
    with pytest.raises(psycopg.errors.CheckViolation):
        _rearm(_critical(30, attempts=5))
