"""Phase 7 payments on PostgreSQL: the real app, repository and completion transaction against a migrated
scratch database (see tests/integration.py). Razorpay is the scripted FakeRazorpay and R2 the in-memory
store; every Razorpay key/secret is a random TEST-ONLY value per test.

Covers: checkout rows (donation + order_lookup + token hash, health), rollback on Razorpay failure, the
webhook/confirm/poll completion paths, every state transition, idempotency (event ids, duplicate payments),
real concurrency (webhook vs confirm, duplicate deliveries) and log safety."""

import asyncio
import hashlib
import secrets
import time

import httpx
import psycopg
import pytest

from app.cli import connection_factory
from app.core.config import Settings
from app.maintenance import cleanup
from app.payments.accounts import AccountHealth
from app.payments.models import CheckoutRequest
from app.soundboard.library import HypersoundLibrary
from app.storage.memory import InMemoryObjectStore, StoredObject
from tests.integration import (
    DOMAIN,
    ORIGIN,
    accept_soundboard_terms,
    creator_state,
    current_database,
    db,
    fixture_db,
    make_donation,
    make_streamer,
    make_user,
    provision_webhook_secret,
    requires_db,
    signed_in,
    update_streamer,
    webhook_complete,
)
from tests.payments.fakes import (
    OTHER_SECRET,
    PAYER_CONTACT,
    PAYER_EMAIL,
    FakeRazorpay,
    razorpay_env,
    sign,
    webhook_body,
)

pytestmark = requires_db
P = "/api/v1/public/streamers"
D = "/api/v1/public/donations"
W = "/api/v1/webhooks/razorpay"
HEX = "c" * 32


@pytest.fixture
def rz_env(monkeypatch):
    values = razorpay_env()
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    # 0053: the database verifies webhooks with its own secret: this test's TEST-ONLY one, as the owner provisions it
    provision_webhook_secret(values["HYPERCHAT_RAZORPAY_PRIMARY_WEBHOOK_SECRET"])
    return values


def wire(state, fake: FakeRazorpay, store: InMemoryObjectStore) -> None:
    payments = state.payments
    payments.client, payments.health = fake, AccountHealth(fake)
    payments.store, payments.library = store, HypersoundLibrary(store)


@pytest.fixture
def client(rz_env, app):
    fake, store = FakeRazorpay(), InMemoryObjectStore()
    wire(app.app_state, fake, store)
    app.fake, app.store, app.env, app.tokens = fake, store, rz_env, []
    yield app
    # Everything the server logged. The test client's own httpx request lines are skipped: they echo URLs the
    # TEST chose (e.g. a token deliberately put in a query string to prove the server ignores it).
    logs = "\n".join(r for r in app.app_state.log_capture.records
                     if not ("'name': 'httpx'" in r and "https://testserver/" in r))
    for value in (*rz_env.values(), *app.tokens, PAYER_EMAIL, PAYER_CONTACT):
        assert value not in logs, "a secret, status token or payer detail reached the logs"


def secret(client_or_env, name: str) -> str:
    env = client_or_env if isinstance(client_or_env, dict) else client_or_env.env
    return env[f"HYPERCHAT_RAZORPAY_{name}"]


def checkout(client, slug: str, **kw) -> dict:
    r = client.post(f"{P}/{slug}/donations", json={"name": "Ravi", "amount": 100, **kw}, headers=ORIGIN)
    assert r.status_code == 201, r.text
    client.tokens.append(r.json()["status_token"])
    return r.json()


def webhook(client, event: str, out: dict, payment_id: str, amount: int = 10000, *, event_id: str,
            account: str = "PRIMARY", currency: str = "INR", created_at: int = 1_800_000_000):
    """created_at: a different value makes a different signed body (0053 also deduplicates identical bytes)."""
    raw = webhook_body(event, out["razorpay_order_id"], payment_id, amount, currency,
                       "captured" if event == "payment.captured" else "failed", created_at)
    return client.post(W, content=raw, headers={"x-razorpay-signature": sign(secret(client, f"{account}_WEBHOOK_SECRET"),
                                                                             raw),
                                                "x-razorpay-event-id": event_id, "content-type": "application/json"})


def donation(order_id: str) -> dict:
    with db() as conn:
        cur = conn.execute("""
            SELECT d.payment_status, d.moderation_status, d.provider_payment_id, d.payment_account,
                   d.approved_by_label, d.approved_at IS NOT NULL AS approved,
                   EXTRACT(EPOCH FROM d.audio_scheduled_at - d.approved_at) AS audio_delay,
                   d.status_token_hash, d.upload_token_hash, d.amount, d.amount_inr, d.currency::text AS currency,
                   d.donor_name, d.message, d.media_type, d.provider_order_id, d.id::text AS id,
                   (SELECT count(*) FROM public.order_lookup o WHERE o.donation_id = d.id
                      AND o.razorpay_order_id = d.provider_order_id AND o.order_id = d.order_id) AS lookups
            FROM public.donations d WHERE d.order_id = %s""", (order_id,))
        row = cur.fetchone()
        return dict(zip([c.name for c in cur.description], row)) if row else None


def totals(streamer_id: str) -> list[tuple]:
    with db() as conn:
        return conn.execute("SELECT donator_name, total_amount, donation_count FROM public.streamer_donator_totals "
                            "WHERE streamer_id = %s", (streamer_id,)).fetchall()


def events(prefix: str = "authtest-") -> list[tuple]:
    with db() as conn:
        return conn.execute("SELECT event_id, event_type, account, outcome, provider_order_id, provider_payment_id, "
                            "donation_id IS NOT NULL FROM public.payment_webhook_events WHERE event_id LIKE %s "
                            "ORDER BY processed_at, event_id", (prefix + "%",)).fetchall()


# ── checkout ────────────────────────────────────────────────────────────────

def test_checkout_writes_donation_order_lookup_token_hash_and_health(client):
    sid = make_streamer("authtest-pay-co")
    out = checkout(client, "authtest-pay-co", amount="100.50", message="<b>Hi</b>")
    row = donation(out["order_id"])
    assert (row["payment_status"], row["moderation_status"], row["payment_account"]) == ("pending", "pending",
                                                                                          "primary")
    assert row["status_token_hash"] == hashlib.sha256(out["status_token"].encode()).hexdigest()
    assert row["upload_token_hash"] is None and row["provider_payment_id"] is None  # D5: no order-bound token
    assert (str(row["amount"]), str(row["amount_inr"]), row["currency"]) == ("100.50", "100.50", "INR")
    assert (row["donor_name"], row["message"], row["provider_order_id"]) == ("Ravi", "Hi", out["razorpay_order_id"])
    with db() as conn:  # migration 0049: the prefix the database assigned at creation, never the slug
        prefix = conn.execute("SELECT order_prefix FROM public.streamers WHERE id = %s", (sid,)).fetchone()[0]
    assert row["lookups"] == 1 and prefix.endswith("_rp_") and out["order_id"].startswith(prefix)
    with db() as conn:
        health = conn.execute("SELECT status, on_hold, error_message FROM public.streamer_payment_health "
                              "WHERE streamer_id = %s", (sid,)).fetchone()
        rate = conn.execute("SELECT request_count FROM public.rate_limits WHERE ip_address = 'ip:testclient' "
                            "AND endpoint = 'payment:checkout'").fetchone()
    assert health == ("ok", False, None) and rate == (1,)


def test_the_trigger_refuses_a_creator_that_became_ineligible_after_the_check(client):
    """Migration 0020: the API check passed (stubbed here), but the creator's owner had changed: the donations insert
    trigger refuses under the creator row lock. No donation, no order_lookup row; a generic 503."""
    sid = make_streamer("authtest-pay-race", user_id=make_user("pay-race-a@authtest.invalid"))
    update_streamer(sid, user_id=make_user("pay-race-b@authtest.invalid"))  # an unverified new owner

    async def stale_check(streamer_id):
        return None

    client.app_state.payments.public.repo.donation_block = stale_check
    r = client.post(f"{P}/authtest-pay-race/donations", json={"name": "Ravi", "amount": 100}, headers=ORIGIN)
    assert (r.status_code, r.json()) == (503, {"error": "Donations are temporarily unavailable"})
    assert len(client.fake.orders) == 1  # the order was created; it is never paid and expires
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.donations WHERE streamer_id = %s", (sid,)).fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM public.order_lookup WHERE razorpay_order_id = %s",
                            (client.fake.orders[0]["id"],)).fetchone() == (0,)


def test_razorpay_order_failure_writes_no_donation(client):
    sid = make_streamer("authtest-pay-fail")
    client.fake.fail["create_order"] = "network"
    r = client.post(f"{P}/authtest-pay-fail/donations", json={"name": "Ravi", "amount": 100}, headers=ORIGIN)
    assert (r.status_code, r.json()) == (502, {"error": "Payment provider unavailable. Please try again."})
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.donations WHERE streamer_id = %s", (sid,)).fetchone() == (0,)


def test_creator_without_account_is_on_hold_and_recorded(client):
    sid = make_streamer("authtest-pay-hold")
    update_streamer(sid, razorpay_account=None)
    r = client.post(f"{P}/authtest-pay-hold/donations", json={"name": "Ravi", "amount": 100}, headers=ORIGIN)
    assert (r.status_code, r.json()) == (503, {"error": "Payments for this creator are on hold"})
    with db() as conn:
        assert conn.execute("SELECT status, on_hold, error_message FROM public.streamer_payment_health WHERE "
                            "streamer_id = %s", (sid,)).fetchone() == (
            "missing_key", True, "razorpay credentials are not configured")
    assert client.fake.calls == []


def test_secondary_is_retired_and_foreign_webhooks_are_refused(client):
    """D6: one account. The database refuses 'secondary'; a webhook signed by any other secret is refused and the
    order stays pending; the order records the primary account it was created on."""
    sid = make_streamer("authtest-pay-sec")
    with pytest.raises(psycopg.errors.CheckViolation):
        update_streamer(sid, razorpay_account="secondary")
    out = checkout(client, "authtest-pay-sec")
    assert out["razorpay_key_id"] == secret(client, "PRIMARY_KEY_ID")
    payment = client.fake.captured(out["razorpay_order_id"], 10000)
    raw = webhook_body("payment.captured", out["razorpay_order_id"], payment.id, 10000, "INR", "captured")
    r = client.post(W, content=raw, headers={"x-razorpay-signature": sign(OTHER_SECRET, raw),
                                             "x-razorpay-event-id": "authtest-sec-1",
                                             "content-type": "application/json"})
    assert r.status_code == 401 and donation(out["order_id"])["payment_status"] == "pending"
    assert webhook(client, "payment.captured", out, payment.id, event_id="authtest-sec-2").json() == {
        "status": "completed"}
    assert client.fake.calls[-1] == ("fetch_payment", "primary", payment.id)
    assert donation(out["order_id"])["payment_account"] == "primary"
    assert [e[2:4] for e in events("authtest-sec-")] == [("primary", "completed")]


# ── webhook transitions and idempotency ─────────────────────────────────────

def test_captured_webhook_completes_once_and_is_idempotent(client):
    sid = make_streamer("authtest-pay-wh")
    out = checkout(client, "authtest-pay-wh")
    payment = client.fake.captured(out["razorpay_order_id"], 10000)
    r = webhook(client, "payment.captured", out, payment.id, event_id="authtest-wh-1")
    assert (r.status_code, r.json()) == (200, {"status": "completed"})
    row = donation(out["order_id"])
    assert (row["payment_status"], row["moderation_status"], row["provider_payment_id"]) == (
        "success", "auto_approved", payment.id)
    assert (row["approved"], row["approved_by_label"], float(row["audio_delay"])) == (True, "system", 10.0)
    assert totals(sid) == [("Ravi", 100, 1)]
    fetches = client.fake.count("fetch_payment")
    r = webhook(client, "payment.captured", out, payment.id, event_id="authtest-wh-1")  # redelivery
    assert r.json() == {"status": "duplicate"} and client.fake.count("fetch_payment") == fetches
    r = webhook(client, "payment.captured", out, payment.id, event_id="authtest-wh-2")  # same bytes, new event id
    assert r.json() == {"status": "duplicate"}  # 0053: UNIQUE (signed_account, body_sha256)
    # a deduplicated delivery records nothing, so its event id is still free: a genuinely new body under it is
    # processed (same payment: already paid, nothing credited)
    r = webhook(client, "payment.captured", out, payment.id, event_id="authtest-wh-2", created_at=1_800_000_001)
    assert r.json() == {"status": "already_paid"}
    assert totals(sid) == [("Ravi", 100, 1)]  # credited exactly once
    assert events("authtest-wh-") == [
        ("authtest-wh-1", "payment.captured", "primary", "completed", out["razorpay_order_id"], payment.id, True),
        ("authtest-wh-2", "payment.captured", "primary", "already_paid", out["razorpay_order_id"], payment.id, True)]


# ── HyperEmotes are discontinued (owner decision 2026-11-13) ──────────────────

def _hyperemote(order_id: str) -> bool:
    with db() as conn:
        return conn.execute("SELECT is_hyperemote FROM public.donations WHERE order_id = %s", (order_id,)).fetchone()[0]


def test_checkout_never_creates_a_hyperemote(client):
    make_streamer("authtest-pay-noemote")
    out = checkout(client, "authtest-pay-noemote", message="an emote-only message")
    assert _hyperemote(out["order_id"]) is False  # the column default: no V2 path writes it
    r = client.post(f"{P}/authtest-pay-noemote/donations", json={"name": "Ravi", "amount": 100, "is_hyperemote": True},
                    headers=ORIGIN)
    assert r.status_code == 422 and client.fake.count("create_order") == 1  # refused before Razorpay


def test_an_imported_hyperemote_order_is_never_completed_by_a_late_capture(client):
    """An imported row may still carry is_hyperemote = true (history). NV3-1 (fresh-start cutover): a late capture of
    ANY imported order is recorded as unknown_order and applies nothing; the history flag is kept as it was."""
    sid = make_streamer("authtest-pay-oldemote")
    update_streamer(sid, text_approval_required=True)
    out = checkout(client, "authtest-pay-oldemote")
    with fixture_db() as conn:  # make it look imported (the ETL writes legacy_source_table and keeps the flag)
        conn.execute("UPDATE public.donations SET is_hyperemote = true, legacy_source_table = 'authtest_donations' "
                     "WHERE order_id = %s", (out["order_id"],))
    payment = client.fake.captured(out["razorpay_order_id"], 10000)
    r = webhook(client, "payment.captured", out, payment.id, event_id="authtest-wh-oldemote")
    assert (r.status_code, r.json()) == (200, {"status": "unknown_order"})
    row = donation(out["order_id"])
    assert (row["payment_status"], row["moderation_status"], row["approved"]) == ("pending", "pending", False)
    assert totals(sid) == []
    assert _hyperemote(out["order_id"]) is True  # history is kept as it was


def test_webhook_still_completes_after_the_order_lookup_row_was_cleaned_up(client):
    """maintenance deletes order_lookup rows after 30 days (legacy cleanup-order-lookup); a late webhook for such an
    order still finds its donation through donations.provider_order_id."""
    make_streamer("authtest-pay-oldlookup")
    out = checkout(client, "authtest-pay-oldlookup")
    with fixture_db() as conn:  # age the row (owner fixture: 0056 revoked UPDATE on order_lookup from the runtime roles)
        conn.execute("UPDATE public.order_lookup SET created_at = now() - interval '31 days' "
                     "WHERE razorpay_order_id = %s", (out["razorpay_order_id"],))
    assert asyncio.run(cleanup(connection_factory(Settings()), dry_run=False))["order_lookup"] >= 1
    assert donation(out["order_id"])["lookups"] == 0
    payment = client.fake.captured(out["razorpay_order_id"], 10000)
    r = webhook(client, "payment.captured", out, payment.id, event_id="authtest-wh-oldlookup")
    assert (r.status_code, r.json()) == (200, {"status": "completed"})
    assert donation(out["order_id"])["payment_status"] == "success"


def test_failed_then_captured_becomes_paid(client):
    sid = make_streamer("authtest-pay-fc")
    out = checkout(client, "authtest-pay-fc")
    r = webhook(client, "payment.failed", out, "pay_TESTfirst", event_id="authtest-fc-1")
    assert r.json() == {"status": "failed"}
    assert donation(out["order_id"])["payment_status"] == "failed"
    assert donation(out["order_id"])["moderation_status"] == "rejected"
    r = webhook(client, "payment.failed", out, "pay_TESTfirst", event_id="authtest-fc-2", created_at=1_800_000_001)
    assert r.json() == {"status": "already_failed"}
    retry = client.fake.captured(out["razorpay_order_id"], 10000)  # the donor retried and paid
    r = webhook(client, "payment.captured", out, retry.id, event_id="authtest-fc-3")
    assert r.json() == {"status": "completed"}
    row = donation(out["order_id"])
    assert (row["payment_status"], row["moderation_status"], row["provider_payment_id"]) == (
        "success", "auto_approved", retry.id)
    assert totals(sid) == [("Ravi", 100, 1)]


def test_captured_then_failed_stays_paid(client):
    sid = make_streamer("authtest-pay-cf")
    out = checkout(client, "authtest-pay-cf")
    payment = client.fake.captured(out["razorpay_order_id"], 10000)
    assert webhook(client, "payment.captured", out, payment.id, event_id="authtest-cf-1").json() == {
        "status": "completed"}
    before = creator_state(sid)
    r = webhook(client, "payment.failed", out, "pay_TESTlate", event_id="authtest-cf-2")
    assert r.json() == {"status": "already_paid"} and creator_state(sid) == before


@pytest.mark.parametrize("amount, currency, outcome", [(9999, "INR", "amount_mismatch"),
                                                       (10001, "INR", "amount_mismatch"),
                                                       (10000, "USD", "currency_mismatch")])
def test_verified_mismatch_fails_the_donation_and_answers_200(client, amount, currency, outcome):
    sid = make_streamer("authtest-pay-mm")
    out = checkout(client, "authtest-pay-mm")
    payment = client.fake.captured(out["razorpay_order_id"], amount, currency)
    r = webhook(client, "payment.captured", out, payment.id, amount, event_id="authtest-mm-1", currency=currency)
    assert (r.status_code, r.json()) == (200, {"status": "failed"})
    row = donation(out["order_id"])
    assert (row["payment_status"], row["moderation_status"], row["provider_payment_id"]) == (
        "failed", "rejected", None)
    assert totals(sid) == [] and events("authtest-mm-")[0][3] == outcome
    # coordinator Q3: money was captured and nothing credited for it: the refund alert, naming the donation
    (alert,) = capture_alerts(payment.id)
    assert (alert["donation_id"], alert["code"], alert["event_type"]) == (row["id"], "refund_required",
                                                                          "payment.captured")


def test_a_transiently_failed_settle_rolls_back_the_completion_too(client, monkeypatch):
    """Coordinator Q1(a): the receive definer and the API's accounting settle are ONE transaction; if the settle fails
    transiently nothing is committed (no paid donation with unsettled accounting) and Razorpay's redelivery completes
    it. Since 0084 (OD-7) any other settle error keeps the delivery and blocks the donation instead
    (tests/payments/test_reversals_b_db.py)."""
    sid = make_streamer("authtest-pay-settle")
    out = checkout(client, "authtest-pay-settle")
    payment = client.fake.captured(out["razorpay_order_id"], 10000)

    from app.payments.repository import PaymentRepository
    original = PaymentRepository._settle_accounting

    async def broken(self, cur, donation_id):
        raise psycopg.errors.SerializationFailure("injected transient settle failure")
    monkeypatch.setattr(PaymentRepository, "_settle_accounting", broken)
    with pytest.raises(psycopg.Error):
        webhook(client, "payment.captured", out, payment.id, event_id="authtest-settle-1")
    row = donation(out["order_id"])
    assert (row["payment_status"], row["provider_payment_id"]) == ("pending", None)
    assert totals(sid) == [] and events("authtest-settle-") == []
    monkeypatch.setattr(PaymentRepository, "_settle_accounting", original)  # (undo() would drop rz_env too)
    r = webhook(client, "payment.captured", out, payment.id, event_id="authtest-settle-1")  # the redelivery
    assert r.json() == {"status": "completed"} and totals(sid) == [("Ravi", 100, 1)]


def test_unknown_order_answers_200_and_is_recorded(client):
    raw = webhook_body("payment.captured", "order_TESTnotours", "pay_TESTx", 10000)
    r = client.post(W, content=raw, headers={"x-razorpay-signature": sign(secret(client, "PRIMARY_WEBHOOK_SECRET"), raw),
                                             "x-razorpay-event-id": "authtest-unk-1"})
    assert (r.status_code, r.json()) == (200, {"status": "unknown_order"})
    assert events("authtest-unk-") == [("authtest-unk-1", "payment.captured", "primary", "unknown_order",
                                        "order_TESTnotours", "pay_TESTx", False)]


def test_a_webhook_never_completes_or_fails_an_imported_legacy_order(client):
    """NV3-1 (defence in depth behind the ETL): a signed, provider-confirmed capture or failure for an imported
    (legacy_source_table) order is recorded as unknown_order and changes nothing: no credit, no alert, no job."""
    sid = make_streamer("authtest-pay-legacy")
    did = make_donation(sid, 100, payment="pending", moderation="pending", name="Legacy")
    order = "order_TESTlegacy" + secrets.token_hex(3)
    with fixture_db() as conn:
        conn.execute("UPDATE public.donations SET legacy_source_table = 'authtest_donations', provider_order_id = %s "
                     "WHERE id = %s", (order, did))
        conn.execute("INSERT INTO public.order_lookup (razorpay_order_id, order_id, donation_id) SELECT %s, order_id, "
                     "id FROM public.donations WHERE id = %s", (order, did))
    payment = client.fake.captured(order, 10000)
    before = creator_state(sid)
    for n, event in enumerate(("payment.captured", "payment.failed")):
        raw = webhook_body(event, order, payment.id, 10000, "INR", "captured" if n == 0 else "failed")
        r = client.post(W, content=raw, headers={"x-razorpay-signature": sign(secret(client, "PRIMARY_WEBHOOK_SECRET"),
                                                                              raw),
                                                 "x-razorpay-event-id": f"authtest-legacy-{n}"})
        assert (r.status_code, r.json()) == (200, {"status": "unknown_order"})
    assert creator_state(sid) == before and totals(sid) == []
    assert [e[3:] for e in events("authtest-legacy-")] == [("unknown_order", order, payment.id, True)] * 2
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.jobs WHERE payload->>'donation_id' = %s",
                            (did,)).fetchone()[0] == 0
    # the capture moved money: ONE refund alert naming the imported donation; the failure moved none
    assert [(c["donation_id"], c["amount_paise"]) for c in capture_alerts(payment.id)] == [(did, 10000)]


def capture_alerts(payment_id: str) -> list[dict]:
    with db() as conn:
        return [r[0] for r in conn.execute(
            "SELECT context || jsonb_build_object('severity', severity, 'code', message) FROM public.system_alerts "
            "WHERE context->>'kind' = 'captured_without_donation' AND context->>'payment_id' = %s", (payment_id,))]


def captured_body(event: str, order: str, payment_id: str, amount: int = 10000,
                  created_at: int = 1_800_000_000) -> bytes:
    return webhook_body(event, order, payment_id, amount, "INR", "authorized" if event == "payment.authorized"
                        else "captured", created_at)


def post_signed(client, raw: bytes, event_id: str):
    return client.post(W, content=raw, headers={"x-razorpay-signature": sign(secret(client, "PRIMARY_WEBHOOK_SECRET"),
                                                                             raw), "x-razorpay-event-id": event_id})


def refund_queue(payment_id: str) -> tuple:
    with db("hyperchat_readonly") as conn:
        return conn.execute("SELECT state, resolved_reason, resolved_by, resolved_refund_id FROM "
                            "public.payment_refund_queue WHERE payment_id = %s", (payment_id,)).fetchone()


def test_money_captured_with_no_v2_donation_is_recorded_alerted_once_and_resolved_by_an_admin(client):
    """A late-approved legacy payment (auto-capture, same Razorpay account) arrives for an order V2 has no donation
    for: recorded as unknown_order with its ids, never applied, ONE critical refund alert (deduplicated by payment id
    across payment.authorized, payment.captured and redeliveries under new event ids). Admins see it in the
    captured-without-donation list and the integrity report until one marks it resolved (audited, append-only)."""
    order, pid = "order_TESTcwd" + secrets.token_hex(4), "pay_TESTcwd" + secrets.token_hex(4)
    for n, event in enumerate(("payment.authorized", "payment.captured", "payment.captured")):
        r = post_signed(client, captured_body(event, order, pid, 25000, created_at=1_800_000_000 + n),
                        f"authtest-cwd-{pid}-{n}")
        assert (r.status_code, r.json()) == (200, {"status": "unknown_order"})
    assert [e[3:] for e in events(f"authtest-cwd-{pid}-")] == [("unknown_order", order, pid, False)] * 3
    (alert,) = capture_alerts(pid)
    assert {k: alert[k] for k in ("order_id", "account", "amount_paise", "currency", "event_type", "severity",
                                  "code")} == {"order_id": order, "account": "primary", "amount_paise": 25000,
                                               "currency": "INR", "event_type": "payment.authorized",
                                               "severity": "critical", "code": "refund_required"}
    assert "donation_id" not in alert
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.donations WHERE provider_payment_id = %s",
                            (pid,)).fetchone()[0] == 0

    A = "/api/v1/admin/payments/captured-without-donation"
    plain = signed_in(client, "plain-cwd" + secrets.token_hex(3) + DOMAIN)
    assert client.get(A).status_code == 403
    assert client.post(f"{A}/{pid}/resolve", json={"reason": "not_charged"}, headers=plain).status_code == 403
    headers = signed_in(client, "boss-cwd" + secrets.token_hex(3) + DOMAIN, role="admin")
    listed = [c for c in client.get(A).json()["captured_without_donation"] if c["payment_id"] == pid]
    assert [(c["order_id"], c["amount_paise"], c["account"]) for c in listed] == [(order, 25000, "primary")]
    report = client.get("/api/v1/admin/payments/integrity").json()
    assert pid in {c["payment_id"] for c in report["captured_without_donation"]} and report["needs_attention"] is True
    for body, status in (({"reason": "refunded"}, 400), ({"reason": "not_charged", "refund_id": "rfnd_TEST1"}, 400),
                         ({"reason": "refunded", "refund_id": "nope"}, 422), ({"reason": "other"}, 422)):
        assert client.post(f"{A}/{pid}/resolve", json=body, headers=headers).status_code == status, body
    assert client.post(f"{A}/{pid}/resolve", json={"reason": "refunded", "refund_id": "rfnd_TESTcwd1"}).status_code \
        == 403  # no CSRF token
    assert refund_queue(pid)[0] == "queued"
    r = client.post(f"{A}/{pid}/resolve", json={"reason": "refunded", "refund_id": "rfnd_TESTcwd1"}, headers=headers)
    assert r.status_code == 200 and (r.json()["reason"], r.json()["refund_id"]) == ("refunded", "rfnd_TESTcwd1")
    assert pid not in {c["payment_id"] for c in client.get(A).json()["captured_without_donation"]}
    # 0076 (W1): the refund queue reads the older route's resolution and refuses a second, conflicting confirmation
    who = client.get("/api/v1/auth/session").json()["user"]["id"]
    assert refund_queue(pid) == ("resolved", "refunded", who, "rfnd_TESTcwd1")
    r = client.post(f"/api/v1/admin/payments/refund-queue/{pid}/confirm",
                    json={"reason": "refunded again", "reference": "rfnd_TESTcwd2"}, headers=headers)
    assert r.status_code == 409 and "already confirmed, resolved or refunded" in r.json()["error"]
    assert client.post(f"{A}/{pid}/resolve", json={"reason": "duplicate"}, headers=headers).status_code == 404
    assert client.post(f"{A}/pay_TESTnever1/resolve", json={"reason": "duplicate"}, headers=headers).status_code \
        == 404
    with db() as conn:  # the audit: one append-only resolution row with the admin's id; the alert itself unchanged
        rows = conn.execute("SELECT context->>'reason', context->>'refund_id', context->>'actor_user_id' IS NOT NULL "
                            "FROM public.system_alerts WHERE context->>'kind' = 'captured_without_donation_resolved' "
                            "AND context->>'payment_id' = %s", (pid,)).fetchall()
    assert rows == [("refunded", "rfnd_TESTcwd1", True)] and len(capture_alerts(pid)) == 1
    # a later redelivery of the same capture never re-opens or re-alerts it
    assert post_signed(client, captured_body("payment.captured", order, pid, 25000, created_at=1_800_000_009),
                       f"authtest-cwd-{pid}-late").json() == {"status": "unknown_order"}
    assert len(capture_alerts(pid)) == 1
    assert pid not in {c["payment_id"] for c in client.get(A).json()["captured_without_donation"]}


def test_a_redirected_order_is_recorded_as_order_mismatch_alerted_once_and_never_credited(client):
    """0057 (FU-1), the order_lookup redirect end to end: a genuine signed capture of A's order, whose lookup row was
    repointed at a forged donation B (as a runtime role could before 0056), credits neither donation. The event is
    recorded as order_mismatch against B, ONE refund alert names the payment (deduplicated across redeliveries), and
    the route answers 200 so Razorpay stops redelivering. Before 0057 the outcome CHECK refused order_mismatch, so
    the whole call rolled back: no event, no alert, and an error answer Razorpay retried forever."""
    sid = make_streamer("authtest-pay-redir")
    a, b = checkout(client, "authtest-pay-redir"), checkout(client, "authtest-pay-redir")
    with fixture_db() as conn:  # the repoint (owner: 0056 revoked UPDATE on order_lookup from the runtime roles)
        conn.execute("UPDATE public.order_lookup SET donation_id = (SELECT id FROM public.donations WHERE order_id = %s) "
                     "WHERE razorpay_order_id = %s", (b["order_id"], a["razorpay_order_id"]))
    payment = client.fake.captured(a["razorpay_order_id"], 10000)
    for n in range(2):  # a delivery and a redelivery under a new event id (a different signed body)
        r = webhook(client, "payment.captured", a, payment.id, event_id=f"authtest-redir-{n}",
                    created_at=1_800_000_000 + n)
        assert (r.status_code, r.json()) == (200, {"status": "order_mismatch"})
    b_id = donation(b["order_id"])["id"]
    assert [e[3:] for e in events("authtest-redir-")] == [
        ("order_mismatch", a["razorpay_order_id"], payment.id, True)] * 2
    with db() as conn:
        assert conn.execute("SELECT DISTINCT donation_id::text FROM public.payment_webhook_events "
                            "WHERE event_id LIKE 'authtest-redir-%%'").fetchall() == [(b_id,)]
    (alert,) = capture_alerts(payment.id)
    assert {k: alert[k] for k in ("order_id", "donation_id", "amount_paise", "event_type", "severity", "code")} == {
        "order_id": a["razorpay_order_id"], "donation_id": b_id, "amount_paise": 10000,
        "event_type": "payment.captured", "severity": "critical", "code": "refund_required"}
    for out in (a, b):
        row = donation(out["order_id"])
        assert (row["payment_status"], row["provider_payment_id"]) == ("pending", None)
    assert totals(sid) == []
    assert [r for r in client.app_state.log_capture.records if "'reason': 'order_mismatch'" in r]


def test_a_second_capture_on_a_paid_donation_raises_the_refund_alert_once_and_credits_nothing(client):
    """0057 (F8): a different captured payment for an already-paid donation credits nothing (already_paid, the
    donation keeps its first payment) and raises ONE refund alert naming it, deduplicated across redeliveries. A
    redelivery of the payment that paid the donation is not a second capture and raises nothing."""
    sid = make_streamer("authtest-pay-2nd")
    out = checkout(client, "authtest-pay-2nd")
    first = client.fake.captured(out["razorpay_order_id"], 10000)
    assert webhook(client, "payment.captured", out, first.id, event_id="authtest-2nd-0").json() == {
        "status": "completed"}
    second = "pay_TEST2nd" + secrets.token_hex(4)
    for n in (1, 2):
        r = webhook(client, "payment.captured", out, second, event_id=f"authtest-2nd-{n}", created_at=1_800_000_000 + n)
        assert (r.status_code, r.json()) == (200, {"status": "already_paid"})
    r = webhook(client, "payment.captured", out, first.id, event_id="authtest-2nd-3", created_at=1_800_000_003)
    assert r.json() == {"status": "already_paid"}
    row = donation(out["order_id"])
    assert (row["payment_status"], row["provider_payment_id"]) == ("success", first.id)
    assert totals(sid) == [("Ravi", 100, 1)]  # credited exactly once
    assert [e[3] for e in events("authtest-2nd-")] == ["completed", "already_paid", "already_paid", "already_paid"]
    (alert,) = capture_alerts(second)
    assert {k: alert[k] for k in ("order_id", "donation_id", "amount_paise", "severity", "code")} == {
        "order_id": out["razorpay_order_id"], "donation_id": row["id"], "amount_paise": 10000,
        "severity": "critical", "code": "refund_required"}
    assert capture_alerts(first.id) == []


def test_a_legacy_order_id_can_never_be_presented_in_a_v2_confirm(client):
    """V2 checkout creates its own Razorpay order (CheckoutRequest has no order id); confirm is keyed by the V2 order
    and its status token, and the Checkout signature is checked against THAT donation's own provider order id. A
    payment made on a legacy order, signed for the legacy order id, is refused (bad_signature) and changes nothing."""
    make_streamer("authtest-pay-reuse")
    out = checkout(client, "authtest-pay-reuse")
    legacy_order = "order_TESTlegacyR" + secrets.token_hex(3)
    payment = client.fake.captured(legacy_order, 10000)
    legacy_sig = sign(secret(client, "PRIMARY_KEY_SECRET"), f"{legacy_order}|{payment.id}".encode())
    r = confirm(client, out, payment.id, signature=legacy_sig)
    assert (r.status_code, r.json()) == (400, {"error": "Invalid payment signature"}), r.text
    row = donation(out["order_id"])
    assert (row["payment_status"], row["provider_payment_id"], row["provider_order_id"]) == (
        "pending", None, out["razorpay_order_id"])
    assert "order_id" not in CheckoutRequest.model_fields and "razorpay_order_id" not in CheckoutRequest.model_fields


def test_bad_signature_changes_nothing(client):
    sid = make_streamer("authtest-pay-sig")
    out = checkout(client, "authtest-pay-sig")
    payment = client.fake.captured(out["razorpay_order_id"], 10000)
    before = creator_state(sid)
    raw = webhook_body("payment.captured", out["razorpay_order_id"], payment.id, 10000)
    for sig in ("0" * 64, sign("TEST-ONLY-wrong", raw), sign(secret(client, "PRIMARY_KEY_SECRET"), raw), None):
        headers = {"x-razorpay-event-id": "authtest-sig-1", **({"x-razorpay-signature": sig} if sig else {})}
        assert client.post(W, content=raw, headers=headers).status_code == 401
    tampered = raw.replace(b'"amount": 10000', b'"amount": 1')
    assert client.post(W, content=tampered, headers={
        "x-razorpay-signature": sign(secret(client, "PRIMARY_WEBHOOK_SECRET"), raw)}).status_code == 401
    assert creator_state(sid) == before and events("authtest-sig-") == []
    assert client.fake.count("fetch_payment") == 0


def test_provider_error_is_502_and_the_redelivery_completes(client):
    sid = make_streamer("authtest-pay-502")
    out = checkout(client, "authtest-pay-502")
    payment = client.fake.captured(out["razorpay_order_id"], 10000)
    client.fake.fail["fetch_payment"] = "network"
    r = webhook(client, "payment.captured", out, payment.id, event_id="authtest-502-1")
    assert r.status_code == 502 and events("authtest-502-") == []
    assert donation(out["order_id"])["payment_status"] == "pending"
    del client.fake.fail["fetch_payment"]
    r = webhook(client, "payment.captured", out, payment.id, event_id="authtest-502-1")  # Razorpay retries
    assert r.json() == {"status": "completed"} and totals(sid) == [("Ravi", 100, 1)]


# ── confirm and polling ─────────────────────────────────────────────────────

def confirm(client, out, payment_id, signature=None):
    good = sign(secret(client, "PRIMARY_KEY_SECRET"), f"{out['razorpay_order_id']}|{payment_id}".encode())
    return client.post(f"{D}/{out['order_id']}/confirm",
                       json={"razorpay_payment_id": payment_id, "razorpay_signature": signature or good},
                       headers={**ORIGIN, "x-status-token": out["status_token"]})


def test_confirm_never_completes_only_the_signed_webhook_does(client):
    """0053 (SEC-02): a valid checkout signature is reported as "processing" (no Razorpay call, no write); the signed
    webhook completes the donation; confirm then answers confirmed from the database."""
    sid = make_streamer("authtest-pay-cfm")
    out = checkout(client, "authtest-pay-cfm")
    payment = client.fake.captured(out["razorpay_order_id"], 10000)
    r = confirm(client, out, payment.id, signature="1" * 64)
    assert (r.status_code, r.json()) == (400, {"error": "Invalid payment signature"})
    r = confirm(client, out, payment.id)
    assert (r.json()["payment_status"], r.json()["state"], r.json()["can_retry"]) == ("pending", "processing", False)
    assert donation(out["order_id"])["payment_status"] == "pending" and totals(sid) == []
    assert client.fake.count("fetch_payment") == 0
    r = webhook(client, "payment.captured", out, payment.id, event_id="authtest-cfm-1")
    assert r.json() == {"status": "completed"} and totals(sid) == [("Ravi", 100, 1)]
    r = confirm(client, out, payment.id)
    assert (r.json()["payment_status"], r.json()["state"]) == ("success", "confirmed")
    assert donation(out["order_id"])["provider_payment_id"] == payment.id


def test_confirm_after_webhook_first_checks_the_signature_and_changes_nothing(client):
    """S-1 on real rows: the webhook completed the order; a forged confirm is refused, a valid repeat writes nothing."""
    sid = make_streamer("authtest-pay-s1")
    out = checkout(client, "authtest-pay-s1")
    payment = client.fake.captured(out["razorpay_order_id"], 10000)
    r = webhook(client, "payment.captured", out, payment.id, event_id="authtest-s1-1")
    assert r.json() == {"status": "completed"}

    def state():
        with db() as conn:
            jobs = conn.execute("SELECT kind, status FROM public.jobs WHERE dedupe_key = %s ORDER BY kind",
                                (donation(out["order_id"])["id"],)).fetchall()
            outbox = conn.execute("SELECT channel, event FROM public.realtime_outbox WHERE streamer_id = %s "
                                  "ORDER BY id", (sid,)).fetchall()
        return (donation(out["order_id"]), totals(sid), events("authtest-s1-"), jobs, outbox,
                client.fake.count("fetch_payment"))

    before = state()
    assert before[1] == [("Ravi", 100, 1)] and len(before[3]) >= 1 and before[4]
    for pid, sig in ((payment.id, "0" * 64), ("pay_TESTforged1", None)):
        r = confirm(client, out, pid, signature=sig or sign(secret(client, "PRIMARY_KEY_SECRET"),
                                                            f"{out['razorpay_order_id']}|{payment.id}".encode()))
        assert (r.status_code, r.json()) == (400, {"error": "Invalid payment signature"})
    for _ in range(2):
        r = confirm(client, out, payment.id)
        assert (r.status_code, r.json()["payment_status"]) == (200, "success")
    assert state() == before  # no credit, webhook row, job, outbox event or Razorpay call from any confirm


# ── Step G1 reconciliation on real rows ─────────────────────────────────────

def reconciler(client):
    from app.payments.accounts import PaymentAccounts
    from app.payments.reconcile import Reconciler
    from app.payments.repository import PaymentRepository

    async def no_wait(_):
        pass
    return Reconciler(PaymentRepository(connection_factory(Settings())), PaymentAccounts.from_settings(Settings()),
                      client.fake, sleep=no_wait)


def aged(order_id: str, minutes: int = 60) -> None:
    with fixture_db() as conn:
        conn.execute("UPDATE public.donations SET created_at = now() - make_interval(mins => %s) WHERE order_id = %s",
                     (minutes, order_id))


def outcomes(report, *order_ids) -> dict:
    return {o["order_id"]: (o["outcome"], o.get("result")) for o in report.orders if o["order_id"] in order_ids}


def side_effects(sid: str, order_id: str):
    with db() as conn:
        did = conn.execute("SELECT id FROM public.donations WHERE order_id = %s", (order_id,)).fetchone()[0]
        jobs = conn.execute("SELECT kind, status FROM public.jobs WHERE dedupe_key = %s ORDER BY kind", (str(did),)).fetchall()
        outbox = conn.execute("SELECT channel, event FROM public.realtime_outbox WHERE streamer_id = %s ORDER BY id",
                              (sid,)).fetchall()
    return donation(order_id), totals(sid), jobs, outbox


def test_reconcile_reports_a_lost_capture_and_never_completes_it(client):
    """0053: reconciliation is report-only; the lost capture stays pending until the signed webhook lands (or the
    operator recovers it), and the late webhook completes it exactly once."""
    sid = make_streamer("authtest-pay-rec")
    out = checkout(client, "authtest-pay-rec")
    payment = client.fake.captured(out["razorpay_order_id"], 10000)  # captured, but the webhook never came
    aged(out["order_id"])
    before = side_effects(sid, out["order_id"])
    report = asyncio.run(reconciler(client).run())
    assert outcomes(report, out["order_id"]) == {out["order_id"]: ("verified", None)}
    assert side_effects(sid, out["order_id"]) == before and before[0]["payment_status"] == "pending"
    r = webhook(client, "payment.captured", out, payment.id, event_id="authtest-rec-late")  # the webhook finally lands
    assert r.json() == {"status": "completed"} and totals(sid) == [("Ravi", 100, 1)]
    other = client.fake.captured(out["razorpay_order_id"], 10000)  # a genuinely second capture
    r = webhook(client, "payment.captured", out, other.id, event_id="authtest-rec-dup")
    assert r.json() == {"status": "already_paid"} and totals(sid) == [("Ravi", 100, 1)]
    assert "\n".join(client.app_state.log_capture.records).count("payment_duplicate_capture") >= 1


def test_reconcile_only_selects_v2_rows_in_the_window_and_counts_the_rest(client):
    sid = make_streamer("authtest-pay-recsel")
    fresh = checkout(client, "authtest-pay-recsel")                       # younger than 15 min
    old = checkout(client, "authtest-pay-recsel")
    aged(old["order_id"], 8 * 1440)                                       # older than 7 days
    legacy, ambiguous = make_donation(sid, payment="pending"), make_donation(sid, payment="pending")
    both = make_donation(sid, payment="failed")  # both markers: ambiguous too, whichever guard alone is removed
    with fixture_db() as conn:
        conn.execute("UPDATE public.donations SET legacy_source_table = 'authtest_donations', payment_account = 'primary', "
                     "provider_order_id = 'order_TESTboth0001', created_at = now() - interval '1 hour' WHERE id = %s",
                     (both,))
        conn.execute("UPDATE public.donations SET legacy_source_table = 'authtest_donations', provider_order_id = "
                     "'order_TESTlegacy01', created_at = now() - interval '1 hour' WHERE id = %s", (legacy,))
        conn.execute("UPDATE public.donations SET provider_order_id = 'order_TESTambig001', "
                     "created_at = now() - interval '1 hour' WHERE id = %s", (ambiguous,))  # neither marker
        legacy_order = conn.execute("SELECT order_id FROM public.donations WHERE id = %s", (legacy,)).fetchone()[0]
    for order in ("order_TESTlegacy01", "order_TESTambig001", "order_TESTboth0001", fresh["razorpay_order_id"],
                  old["razorpay_order_id"]):
        client.fake.captured(order, 10000)
    base = asyncio.run(reconciler(client).repo.reconcile_candidates(15 * 60, 7 * 86400, 200))[1]
    report = asyncio.run(reconciler(client).run())
    examined = {o["order_id"] for o in report.orders}
    assert not examined & {fresh["order_id"], old["order_id"], legacy_order}
    assert not [c for c in client.fake.calls if c[0] == "order_payments" and c[2] in (
        "order_TESTlegacy01", "order_TESTambig001", "order_TESTboth0001", fresh["razorpay_order_id"],
        old["razorpay_order_id"])]
    assert base["too_recent"] >= 1 and base["too_old"] >= 1 and base["legacy_excluded"] >= 1
    assert base["ambiguous_provenance"] >= 2 and report.exit_code() == 1  # ambiguous rows are a finding
    assert {donation(o["order_id"])["payment_status"] for o in (fresh, old)} == {"pending"}


def test_reconcile_limit_counts_what_was_left(client):
    make_streamer("authtest-pay-reclim")
    orders = [checkout(client, "authtest-pay-reclim") for _ in range(3)]
    for o in orders:
        aged(o["order_id"], 30)
    rows, counts = asyncio.run(reconciler(client).repo.reconcile_candidates(15 * 60, 7 * 86400, 1))
    assert len(rows) == 1 and counts["beyond_limit"] >= 2


def test_reconcile_reports_a_failed_order_paid_by_a_later_attempt_and_survives_a_pruned_lookup(client):
    sid = make_streamer("authtest-pay-recfail")
    out = checkout(client, "authtest-pay-recfail")
    client.fake.captured(out["razorpay_order_id"], 10000, status="failed")
    assert webhook(client, "payment.failed", out, "pay_TESTrecfail1", event_id="authtest-recf-1").json() == {"status": "failed"}
    client.fake.captured(out["razorpay_order_id"], 10000)  # D-F1 shape: a second attempt, webhook lost
    aged(out["order_id"])
    with fixture_db() as conn:
        conn.execute("DELETE FROM public.order_lookup WHERE order_id = %s", (out["order_id"],))  # the 30-day prune
    report = asyncio.run(reconciler(client).run())
    assert outcomes(report, out["order_id"]) == {out["order_id"]: ("verified", None)}
    assert donation(out["order_id"])["payment_status"] == "failed" and totals(sid) == []


def test_reconcile_never_credits_mismatched_or_multiple_captures(client):
    sid = make_streamer("authtest-pay-recbad")
    bad, two = checkout(client, "authtest-pay-recbad"), checkout(client, "authtest-pay-recbad")
    client.fake.captured(bad["razorpay_order_id"], 9999)
    client.fake.captured(two["razorpay_order_id"], 10000)
    client.fake.captured(two["razorpay_order_id"], 10000)
    for o in (bad, two):
        aged(o["order_id"])
    before = [side_effects(sid, o["order_id"]) for o in (bad, two)]
    report = asyncio.run(reconciler(client).run())
    assert outcomes(report, bad["order_id"], two["order_id"]) == {
        bad["order_id"]: ("mismatch", None), two["order_id"]: ("multiple", None)}
    assert [side_effects(sid, o["order_id"]) for o in (bad, two)] == before


def test_reconcile_interrupted_then_rerun_finishes_the_rest(client):
    sid = make_streamer("authtest-pay-recint")
    orders = [checkout(client, "authtest-pay-recint") for _ in range(2)]
    for o in orders:
        client.fake.captured(o["razorpay_order_id"], 10000)
        aged(o["order_id"])
    first = reconciler(client)
    original = client.fake.order_payments

    async def stop_after_one(account, order_id):
        first.request_stop()
        return await original(account, order_id)
    client.fake.order_payments = stop_after_one
    report = asyncio.run(first.run())
    client.fake.order_payments = original
    assert report.stopped == "interrupted" and len(report.orders) == 1
    report = asyncio.run(reconciler(client).run())
    assert {o["order_id"] for o in report.orders} >= {o["order_id"] for o in orders}
    assert {donation(o["order_id"])["payment_status"] for o in orders} == {"pending"} and totals(sid) == []


def test_reconcile_cli_refuses_the_retired_apply_and_never_overwrites_a_report(client, tmp_path, capsys):
    import argparse
    import json
    import os

    from app.cli import payment_reconcile
    make_streamer("authtest-pay-reccli")
    out = checkout(client, "authtest-pay-reccli")
    client.fake.captured(out["razorpay_order_id"], 10000)
    aged(out["order_id"])

    def args(**kw):
        return argparse.Namespace(**{"apply": False, "confirm_database": None, "min_age_minutes": 15, "max_age_days": 7,
                                     "limit": 200, "report_file": None, **kw})
    run = lambda **kw: asyncio.run(payment_reconcile(Settings(), args(**kw), client=client.fake))  # noqa: E731
    assert run(apply=True) == 2 and run(apply=True, confirm_database="not_this_one") == 2
    assert run(min_age_minutes=5) == 2 and run(max_age_days=30) == 2 and run(limit=500) == 2
    assert donation(out["order_id"])["payment_status"] == "pending"
    path = tmp_path / "report.json"
    capsys.readouterr()
    assert run(report_file=str(path)) == 1  # report mode with a verified capture: a finding, nothing applied
    assert os.stat(path).st_mode & 0o777 == 0o600 and json.loads(path.read_text())["mode"] == "report"
    assert run(report_file=str(path)) == 2  # never overwritten
    assert donation(out["order_id"])["payment_status"] == "pending"
    assert run(apply=True, confirm_database=current_database()) == 2  # 0053: --apply is retired, whatever is typed
    assert donation(out["order_id"])["payment_status"] == "pending"
    assert "retired" in capsys.readouterr().err


def test_polling_only_reports_with_a_cooldown(client):
    """0053: the poll reads; a captured payment at Razorpay is "processing" for the donor, the donation stays pending
    (only the signed webhook or the recovery completes it)."""
    sid = make_streamer("authtest-pay-poll")
    out = checkout(client, "authtest-pay-poll")
    url, headers = f"{D}/{out['order_id']}/status", {"x-status-token": out["status_token"]}
    assert client.get(url, headers=headers).json()["state"] == "pending"
    client.fake.captured(out["razorpay_order_id"], 10000)
    assert client.get(url, headers=headers).json()["state"] == "pending"  # within the 5 s cooldown: not looked up
    assert client.fake.count("order_payments") == 1
    with db() as conn:
        conn.execute("UPDATE public.rate_limits SET window_start = now() - interval '6 seconds' "
                     "WHERE ip_address = %s AND endpoint = 'payment:poll'", (f"order:{out['order_id']}",))
    got = client.get(url, headers=headers).json()
    assert (got["payment_status"], got["state"], got["can_retry"]) == ("pending", "processing", False)
    assert totals(sid) == [] and donation(out["order_id"])["payment_status"] == "pending"


def test_status_tokens_on_real_rows(client):
    sid = make_streamer("authtest-pay-tok")
    out = checkout(client, "authtest-pay-tok")
    url = f"{D}/{out['order_id']}/status"
    for headers in ({}, {"x-status-token": "0" * 64}):
        assert client.get(url, headers=headers).status_code == 404
    assert client.get(f"{url}?status_token={out['status_token']}").status_code == 404
    legacy = make_donation(sid, payment="pending")  # a legacy row: no status_token_hash (D4)
    with db() as conn:
        order_id = conn.execute("SELECT order_id FROM public.donations WHERE id = %s", (legacy,)).fetchone()[0]
    assert client.get(f"{D}/{order_id}/status", headers={"x-status-token": out["status_token"]}).status_code == 404


# ── the auto-approve rule on real creator settings ──────────────────────────

def upload(client, slug: str, kind: str) -> str:
    if kind == "voice":
        key = f"voice-messages/{slug}_{int(time.time() * 1000)}_{HEX}.webm"
        client.store.objects[key] = StoredObject(b"v", "audio/webm", "", {"duration-ms": "5000"})
    else:
        key = f"donation-media/{slug}_{int(time.time() * 1000)}_{HEX}.png"
        client.store.objects[key] = StoredObject(b"m", "image/png", "", {})
    return client.store.public_url(key)


MODES = ("text", "voice", "media")


def _cases():
    """Migration 0046: each mode x auto/manual, the other two modes set the other way; a HyperSound with every mode
    manual (always auto-approved)."""
    for mode in MODES:
        for setting in ("auto", "manual"):
            other = "manual" if setting == "auto" else "auto"
            cols = {f"{m}_approval_required": (setting if m == mode else other) == "manual" for m in MODES}
            auto = setting == "auto"
            yield cols, None if mode == "text" else mode, "auto_approved" if auto else "pending", auto
    yield {f"{m}_approval_required": True for m in MODES}, "hypersound", "auto_approved", True


@pytest.mark.parametrize("cols, attach, status, credited", list(_cases()))
def test_auto_approve_rule_on_completion(client, cols, attach, status, credited):
    slug = "authtest-pay-rule"
    sid = make_streamer(slug)
    update_streamer(sid, media_upload_enabled=True, **cols)
    kw = {"amount": 200}
    if attach in ("voice", "media"):
        kw[f"{attach}_message_url" if attach == "voice" else "media_url"] = upload(client, slug, attach)
    elif attach == "hypersound":
        client.store.seed_library("hypersounds/Horn.mp3")
        kw["hypersound_url"] = client.store.public_url("hypersounds/Horn.mp3")
    out = checkout(client, slug, **kw)
    payment = client.fake.captured(out["razorpay_order_id"], 20000)
    assert webhook(client, "payment.captured", out, payment.id, 20000, event_id="authtest-rule-1").json() == {
        "status": "completed"}
    row = donation(out["order_id"])
    assert (row["payment_status"], row["moderation_status"]) == ("success", status)
    assert (row["audio_delay"] is not None, row["approved"]) == (credited, credited)
    assert totals(sid) == ([("Ravi", 200, 1)] if credited else [])
    if attach == "media":
        assert row["media_type"] == "image"


# ── owner decision 2026-11-29 (audit run-5 NV5-7): a banned name's later donations are held for approval ──

def _ban(streamer_id: str, name: str, *, active: bool = True) -> None:
    with db() as conn:
        conn.execute("INSERT INTO public.banned_donors (streamer_id, donor_name, banned_by_name, reason, is_active) "
                     "VALUES (%s, %s, 'Dashboard', 'authtest', %s)", (streamer_id, name, active))


def _completed(client, slug: str, event_id: str, **kw) -> dict:
    out = checkout(client, slug, **kw)
    payment = client.fake.captured(out["razorpay_order_id"], kw.get("amount", 100) * 100)
    assert webhook(client, "payment.captured", out, payment.id, kw.get("amount", 100) * 100,
                   event_id=event_id).json() == {"status": "completed"}
    return out


def _jobs(order_id: str) -> list[str]:
    with db() as conn:
        return [r[0] for r in conn.execute(
            "SELECT j.kind FROM public.jobs j JOIN public.donations d ON d.id::text = j.dedupe_key "
            "WHERE d.order_id = %s ORDER BY j.kind", (order_id,)).fetchall()]


@pytest.mark.parametrize("cols, attach, status, credited", list(_cases()))
def test_a_banned_name_is_never_auto_approved_in_any_mode(client, cols, attach, status, credited):
    slug = "authtest-pay-ban"
    sid = make_streamer(slug)
    update_streamer(sid, media_upload_enabled=True, **{c: False for c in cols})  # every mode set to auto-approve
    _ban(sid, "RAVI")  # bans compare lower(name): the checkout name is "Ravi"
    kw = {"amount": 200}
    if attach in ("voice", "media"):
        kw[f"{attach}_message_url" if attach == "voice" else "media_url"] = upload(client, slug, attach)
    elif attach == "hypersound":
        client.store.seed_library("hypersounds/Horn.mp3")
        kw["hypersound_url"] = client.store.public_url("hypersounds/Horn.mp3")
    out = _completed(client, slug, "authtest-ban-1", **kw)
    row = donation(out["order_id"])
    assert (row["payment_status"], row["moderation_status"]) == ("success", "pending")
    assert (row["approved"], row["audio_delay"]) == (False, None)
    assert totals(sid) == []  # not credited until approved
    assert "donation_audio" not in _jobs(out["order_id"])


def test_a_banned_names_hypersound_does_not_play_until_a_moderator_approves_it(client):
    from app.obs.queue import AudioQueue
    from tests.jobs.test_jobs_db import factory, run
    slug = "authtest-pay-ban-hs"
    sid = make_streamer(slug)
    _ban(sid, "Ravi")
    client.store.seed_library("hypersounds/Horn.mp3")
    out = _completed(client, slug, "authtest-ban-hs", amount=200,
                     hypersound_url=client.store.public_url("hypersounds/Horn.mp3"))
    base = client.store.public_url("").rstrip("/")
    assert run(AudioQueue(factory()).claim(sid, slug, base, client.store)).item is None  # nothing to play
    with fixture_db() as conn:  # a moderator approves it (owner fixture; the audit path is tested in dashboard tests)
        conn.execute("UPDATE public.donations d SET moderation_status = 'approved', approved_at = now(), "
                     "approved_by_label = 'Dashboard', audio_scheduled_at = now() - interval '1 second' "
                     "WHERE d.order_id = %s", (out["order_id"],))
    assert run(AudioQueue(factory()).claim(sid, slug, base, client.store)).item is not None


def test_a_lifted_ban_or_another_creators_ban_does_not_hold(client):
    slug, other = "authtest-pay-ban-off", "authtest-pay-ban-elsewhere"
    sid, oid = make_streamer(slug), make_streamer(other)
    update_streamer(sid, text_approval_required=False)
    _ban(sid, "Ravi", active=False)  # unbanned
    _ban(oid, "Ravi")                # banned by another creator only
    out = _completed(client, slug, "authtest-ban-off")
    assert donation(out["order_id"])["moderation_status"] == "auto_approved"


# ── migration 0046: only a text donation carries a message (the donations CHECK) ──

ATTACHMENTS = {"voice_message_url": "https://media.example.test/voice-messages/x.webm",
               "hypersound_url": "https://media.example.test/hypersounds/Horn.mp3",
               "media_url": "https://media.example.test/donation-media/x.png"}


def _insert(sid: str, *, message: str | None, at: str | None = None, **attachment) -> str:
    cols = {"streamer_id": sid, "order_id": "authtest-chk-" + secrets.token_hex(6), "donor_name": "Chk",
            "amount": 100, "currency": "INR", "amount_inr": 100, "payment_status": "pending",
            "moderation_status": "pending", "message": message, **attachment}
    if at is not None:
        cols["created_at"] = at
    with fixture_db() as conn:  # as the migrator: the CHECK holds for every role, the owner included
        return conn.execute(f"INSERT INTO public.donations ({', '.join(cols)}) VALUES "
                            f"({', '.join(['%s'] * len(cols))}) RETURNING id::text", list(cols.values())).fetchone()[0]


@pytest.mark.parametrize("column", list(ATTACHMENTS))
def test_the_database_refuses_a_new_donation_with_a_message_and_an_attachment(client, column):
    sid = make_streamer("authtest-pay-chk")
    with pytest.raises(psycopg.errors.CheckViolation, match="donations_attachment_without_message"):
        _insert(sid, message="hello", **{column: ATTACHMENTS[column]})
    _insert(sid, message=None, **{column: ATTACHMENTS[column]})  # the attachment alone
    _insert(sid, message="", **{column: ATTACHMENTS[column]})    # an empty message is no message
    did = _insert(sid, message="hello")                           # the message alone (a text donation)
    with pytest.raises(psycopg.errors.CheckViolation):  # nor added to a new row later
        with fixture_db() as conn:
            conn.execute(f"UPDATE public.donations SET {column} = %s WHERE id = %s", (ATTACHMENTS[column], did))


def test_an_older_donation_with_both_still_completes_and_is_approved(client):
    """Rows created before 0046 are exempt (its cutoff literal): a pending legacy-shaped row with a message and a
    voice message still completes, and an approval (the 0031 credit writer runs in the same UPDATE) still works."""
    slug = "authtest-pay-old-both"
    sid = make_streamer(slug)
    update_streamer(sid, voice_approval_required=True)
    did = _insert(sid, message="old message", at="2026-01-01T00:00:00+00",
                  voice_message_url=ATTACHMENTS["voice_message_url"])
    applied = webhook_complete(connection_factory(Settings()), did)  # 0053: the signed path
    assert applied.result == "completed" and not applied.auto_approved  # voice: manual
    from app.dashboard.repository import DashboardRepository
    step = asyncio.run(DashboardRepository(connection_factory(Settings())).moderate(
        sid, did, "approve", actor_user_id=None, actor_label="Dashboard", notes=None))
    assert step is not None
    with db() as conn:
        assert conn.execute("SELECT payment_status, moderation_status, message FROM public.donations WHERE id = %s",
                            (did,)).fetchone() == ("success", "approved", "old message")
        assert conn.execute("SELECT total_amount FROM public.streamer_donator_totals WHERE streamer_id = %s",
                            (sid,)).fetchone() is not None  # credited
    with fixture_db() as conn:  # the row write PAY-15's donation_accounting_apply (0032) makes on an evaluation
        assert conn.execute("UPDATE public.donations SET updated_at = now() WHERE id = %s", (did,)).rowcount == 1


# ── concurrency: one completion, one credit ─────────────────────────────────

def race(slug: str, rz: dict, build_requests, fetchers: int | None = None):
    """Run the real app in this test's own event loop (its own pool) and send requests concurrently.
    The fake's barrier holds every payment fetch until all requests have fetched, so they reach the
    completion transaction together."""
    async def scenario():
        from app.main import create_app

        application = create_app()
        async with application.router.lifespan_context(application):
            fake, store = FakeRazorpay(), InMemoryObjectStore()
            wire(application.state, fake, store)
            transport = httpx.ASGITransport(app=application, client=("203.0.113.9", 4000))
            async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as c:
                r = await c.post(f"{P}/{slug}/donations", json={"name": "Ravi", "amount": 100}, headers=ORIGIN)
                assert r.status_code == 201, r.text
                out = r.json()
                payment = fake.captured(out["razorpay_order_id"], 10000)
                requests = build_requests(out, payment)
                fake.barrier = asyncio.Barrier(fetchers or len(requests))  # the requests that fetch the payment
                responses = await asyncio.gather(*(c.request(m, u, **kw) for m, u, kw in requests))
                return out, payment, responses, fake
    return asyncio.run(scenario())


def signed(rz: dict, raw: bytes, event_id: str) -> dict:
    return {"content": raw, "headers": {"x-razorpay-signature": sign(rz["HYPERCHAT_RAZORPAY_PRIMARY_WEBHOOK_SECRET"],
                                                                     raw), "x-razorpay-event-id": event_id}}


def test_concurrent_webhook_and_confirm_complete_exactly_once_through_the_webhook(rz_env, env):
    sid = make_streamer("authtest-pay-race")

    def requests(out, payment):
        raw = webhook_body("payment.captured", out["razorpay_order_id"], payment.id, 10000)
        good = sign(rz_env["HYPERCHAT_RAZORPAY_PRIMARY_KEY_SECRET"], f"{out['razorpay_order_id']}|{payment.id}".encode())
        return [("POST", W, signed(rz_env, raw, "authtest-race-1")),
                ("POST", f"{D}/{out['order_id']}/confirm",
                 {"json": {"razorpay_payment_id": payment.id, "razorpay_signature": good},
                  "headers": {**ORIGIN, "x-status-token": out["status_token"]}})]
    out, payment, (wh, cf), fake = race("authtest-pay-race", rz_env, requests, fetchers=1)
    assert fake.count("fetch_payment") == 1  # 0053: only the webhook asks Razorpay; confirm only reports
    assert wh.status_code == 200 and cf.status_code == 200
    assert cf.json()["payment_status"] in ("pending", "success") and wh.json()["status"] == "completed"
    assert totals(sid) == [("Ravi", 100, 1)]
    row = donation(out["order_id"])
    assert (row["payment_status"], row["provider_payment_id"]) == ("success", payment.id)
    assert [e[3] for e in events("authtest-race-")] == [wh.json()["status"]]


def test_concurrent_duplicate_deliveries_process_once(rz_env, env):
    sid = make_streamer("authtest-pay-dup")

    def requests(out, payment):
        raw = webhook_body("payment.captured", out["razorpay_order_id"], payment.id, 10000)
        return [("POST", W, signed(rz_env, raw, "authtest-dup-1")) for _ in range(3)]
    out, payment, responses, fake = race("authtest-pay-dup", rz_env, requests)
    assert fake.count("fetch_payment") == 3  # all three passed the seen-check before any committed
    assert sorted(r.json()["status"] for r in responses) == ["completed", "duplicate", "duplicate"]
    assert totals(sid) == [("Ravi", 100, 1)]
    assert [e[3] for e in events("authtest-dup-")] == ["completed"]


# ── a usable Custom Soundboard limits what can be bought ──────────────────────

def test_a_usable_board_limits_hypersounds_to_its_visible_slots(client):
    sid = make_streamer("authtest-pay-board", user_id=make_user("board-pay" + DOMAIN))
    update_streamer(sid, soundboard_enabled=True)
    accept_soundboard_terms(sid)
    key, loose = "hypersounds/authtest-board.mp3", "hypersounds/authtest-loose.mp3"
    for k in (key, loose):
        client.store.seed_library(k)
    url = client.store.public_url(key)
    with db() as conn:
        platform = conn.execute(
            "INSERT INTO public.platform_soundboard_slots (display_name, audio_key, audio_url, audio_duration_s, "
            "image_key, image_url, image_type, default_order_index) VALUES ('Board', %s, %s, 1, %s, %s, 'png', 43) "
            "RETURNING id::text", (key, url, "authtest-board-img", "https://cdn.example.test/b.png")).fetchone()[0]
        conn.execute("INSERT INTO public.streamer_soundboard_slots (streamer_slug, platform_slot_id, source, "
                     "is_visible) VALUES ('authtest-pay-board', %s, 'platform', false)", (platform,))

    def buy(sound: str):
        return client.post(f"{P}/authtest-pay-board/donations", headers=ORIGIN,
                           json={"name": "Ravi", "amount": 100, "hypersound_url": sound})

    for refused in (url, client.store.public_url(loose)):  # hidden, then not on the board
        r = buy(refused)
        assert (r.status_code, r.json()) == (400, {"error": "Invalid HyperSound"})
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.donations WHERE streamer_id = %s", (sid,)).fetchone() == (0,)
        conn.execute("UPDATE public.streamer_soundboard_slots SET is_visible = true, order_index = 0 "
                     "WHERE streamer_slug = 'authtest-pay-board'")
    assert client.fake.calls == []
    out = checkout(client, "authtest-pay-board", hypersound_url=url)
    assert donation(out["order_id"])["payment_status"] == "pending"
    old = url.replace(client.store.public_url(""), "https://old-media.example.test/")  # a slot from before a base change
    with db() as conn:
        conn.execute("UPDATE public.platform_soundboard_slots SET audio_url = %s WHERE id = %s", (old, platform))
    out = checkout(client, "authtest-pay-board", hypersound_url=old)
    with db() as conn:
        assert conn.execute("SELECT hypersound_url FROM public.donations WHERE order_id = %s",
                            (out["order_id"],)).fetchone() == (url,)


# ── a creator's own sound: sold while visible, refused when removed mid-checkout ──

def own_sound(client, slug: str) -> tuple[str, str, str]:
    """A creator with a usable board and one visible custom sound: (creator id, object key, URL)."""
    sid = make_streamer(slug, user_id=make_user(slug + DOMAIN))
    update_streamer(sid, soundboard_enabled=True)
    accept_soundboard_terms(sid)
    sound = f"soundboards/{slug}/0f8fad5b-d9cb-469f-a165-70867728950e.mp3"
    client.store.objects[sound] = StoredObject(b"a", "audio/mpeg", "", {})
    url = client.store.public_url(sound)
    with db() as conn:
        conn.execute("INSERT INTO public.streamer_soundboard_slots (streamer_slug, source, display_name, audio_key, "
                     "audio_url, audio_duration_s, image_key, image_url, image_type, is_visible, order_index) VALUES "
                     "(%s, 'custom', 'C', %s, %s, 2, 'authtest-i', 'https://cdn.example.test/i.png', 'png', true, 0)",
                     (slug, sound, url))
    return sid, sound, url


def buy(client, slug: str, url: str):
    return client.post(f"{P}/{slug}/donations", headers=ORIGIN,
                       json={"name": "Ravi", "amount": 100, "hypersound_url": url})


def hide(conn, slug: str) -> None:
    conn.execute("UPDATE public.streamer_soundboard_slots SET is_visible = false, order_index = NULL "
                 "WHERE streamer_slug = %s", (slug,))


def donations_of(sid: str) -> int:
    with db() as conn:
        return conn.execute("SELECT count(*) FROM public.donations WHERE streamer_id = %s", (sid,)).fetchone()[0]


def test_a_paid_custom_sound_plays(client):
    from app.obs.queue import AudioQueue
    from tests.jobs.test_jobs_db import factory, run

    sid, key, url = own_sound(client, "authtest-pay-own")
    out = checkout(client, "authtest-pay-own", hypersound_url=url)
    payment = client.fake.captured(out["razorpay_order_id"], 10000)
    assert webhook(client, "payment.captured", out, payment.id, event_id="authtest-own-1").json() == {
        "status": "completed"}
    with fixture_db() as conn:
        conn.execute("UPDATE public.donations SET audio_scheduled_at = now() WHERE order_id = %s", (out["order_id"],))
    item = run(AudioQueue(factory()).claim(sid, "authtest-pay-own", client.store.public_url("").rstrip("/"),
                                           client.store)).item
    assert (item.kind, item.audio_url) == ("hypersound", client.store.presign_get(url))


def test_a_sound_removed_while_the_order_is_made_is_not_recorded(client):
    """The provider order exists by then. It stays unpaid and unknown to us: the donor never gets its id, and a
    capture on it anyway raises the one refund alert."""
    slug = "authtest-pay-gone"
    sid, _, url = own_sound(client, slug)
    make_order = client.fake.create_order
    with db() as conn:
        slot = conn.execute("SELECT id::text FROM public.streamer_soundboard_slots WHERE streamer_slug = %s",
                            (slug,)).fetchone()[0]

    async def remove_then_order(*args, **kw):
        from app.soundboard.repository import SoundboardRepository
        from tests.jobs.test_jobs_db import factory

        await SoundboardRepository(factory()).delete_custom(sid, slug, slot)
        return await make_order(*args, **kw)

    client.fake.create_order = remove_then_order
    r = buy(client, slug, url)
    assert (r.status_code, r.json()) == (400, {"error": "Invalid HyperSound"})
    assert donations_of(sid) == 0 and len(client.fake.orders) == 1
    order = client.fake.orders[0]["id"]
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.order_lookup WHERE razorpay_order_id = %s",
                            (order,)).fetchone() == (0,)
    payment = client.fake.captured(order, 10000)
    r = webhook(client, "payment.captured", {"razorpay_order_id": order}, payment.id, event_id="authtest-gone-1")
    assert (r.status_code, r.json()) == (200, {"status": "unknown_order"})
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.system_alerts WHERE context->>'kind' = "
                            "'captured_without_donation' AND context->>'payment_id' = %s",
                            (payment.id,)).fetchone() == (1,)


def test_checkout_waits_for_a_removal_in_progress_and_then_refuses(client):
    """Truly concurrent: the removal holds the creator's soundboard lock, uncommitted, when checkout reaches the
    insert."""
    import threading

    slug = "authtest-pay-lock"
    sid, _, url = own_sound(client, slug)
    result: list = []
    with db() as conn, conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s::text, 0))", (f"hyperchat:soundboard:{sid}",))
        hide(conn, slug)
        buyer = threading.Thread(target=lambda: result.append(buy(client, slug, url)))
        buyer.start()
        buyer.join(timeout=3)
        assert buyer.is_alive(), "checkout did not wait for the removal"
    buyer.join(timeout=30)
    assert (result[0].status_code, result[0].json()) == (400, {"error": "Invalid HyperSound"})
    assert donations_of(sid) == 0
