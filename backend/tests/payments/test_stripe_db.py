"""Stripe payments (migration 0058) on PostgreSQL: attack tests against the real app, repository and definers.

Stripe itself is a fake (FakeStripe): no real Stripe call is ever made. Every secret is a random TEST-ONLY value per
test, built by concatenation; the database holds it as the owner provisions it (etl.stripe_webhook_secret's write).

Refused with no state change: a forged signature, a wrong secret, an expired or future timestamp, a malformed header,
a replayed event id, an amount / currency / session / client-reference mismatch, a livemode mismatch, a runtime-role
UPDATE to success, a Stripe checkout from India or from an unknown country. Works: a signed completion completes the
donation exactly once with the same outbox and job rows as a Razorpay completion; rotation through the next secret."""

import hashlib
import hmac
import json
import secrets
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import psycopg
import pytest

from app.cli import connection_factory
from app.core.config import Settings
from app.payments.service import GATEWAY_UNAVAILABLE
from app.payments.stripe import CloudflareCountry, Session, StaticCountry
from app.soundboard.library import HypersoundLibrary
from app.storage.memory import InMemoryObjectStore, StoredObject
from tests.integration import (
    ORIGIN,
    DOMAIN,
    FRONT,
    STRIPE_TEST_EVENT_PREFIX,
    accept_soundboard_terms,
    assert_test_redirect,
    db,
    fixture_db,
    make_donation,
    make_streamer,
    make_user,
    requires_db,
    update_streamer,
    webhook_complete,
)

pytestmark = requires_db
P = "/api/v1/public/streamers"
W = "/api/v1/webhooks/stripe"
PAYER_EMAIL = "stripe-payer" + "@authtest.invalid"


def new_secret() -> str:
    return "wh" + "sec_" + "TESTONLY" + secrets.token_hex(16)  # concatenated: never a literal key in the source


class FakeStripe:
    """StripeClient.create_session, scripted: a test-mode session for exactly what was asked."""

    def __init__(self) -> None:
        self.sessions: list[dict] = []

    async def create_session(self, *, order_id, amount, currency, description, success_url, cancel_url):
        assert_test_redirect(success_url)  # every Stripe session any DB test creates (W3 F-6)
        assert_test_redirect(cancel_url)
        sid = "cs_test_" + secrets.token_hex(12)
        self.sessions.append({"id": sid, "order_id": order_id, "amount": amount, "currency": currency,
                              "success_url": success_url, "cancel_url": cancel_url})
        return Session(sid, "https://checkout.stripe.com/c/pay/" + sid, amount, currency)


def provision(current: str | None, nxt: str | None = None, environment: str = "test") -> None:
    with fixture_db() as conn, conn.transaction():
        conn.execute("SELECT set_config('hyperchat.operator', 'authtest-fixture', true)")
        conn.execute("DELETE FROM public.stripe_webhook_secrets")
        for slot, value in (("current", current), ("next", nxt)):
            if value is not None:
                conn.execute("INSERT INTO public.stripe_webhook_secrets (account, slot, secret, environment, "
                             "created_by) VALUES ('stripe', %s, %s, %s, 'authtest-fixture')", (slot, value, environment))


@pytest.fixture
def stripe(app):
    """The real app with a fake Stripe, a trusted country outside India, and one provisioned TEST-ONLY secret."""
    fake = FakeStripe()
    app.app_state.payments.stripe, app.app_state.payments.countries = fake, StaticCountry("US")
    # test-only: INR keeps these webhook and reversal tests on the fixtures they had before migration 0076; Settings
    # refuses INR in HYPERCHAT_STRIPE_CURRENCY_MINIMUMS (OD-F1), so a deployment can never configure this
    app.app_state.payments.stripe_minimums = {"INR": Decimal("1"), "USD": Decimal("1")}
    app.fake_stripe, app.secret = fake, new_secret()
    provision(app.secret)
    yield app
    with fixture_db() as conn, conn.transaction():
        conn.execute("SELECT set_config('hyperchat.operator', 'authtest-fixture', true)")
        conn.execute("DELETE FROM public.stripe_webhook_secrets")
    logs = "\n".join(app.app_state.log_capture.records)
    assert app.secret not in logs and PAYER_EMAIL not in logs


def header(secret: str, raw: bytes, t: int | None = None, *more: str) -> str:
    t = int(time.time()) if t is None else t
    v1 = hmac.new(secret.encode(), f"{t}.".encode() + raw, hashlib.sha256).hexdigest()
    return ",".join((f"t={t}", f"v1={v1}", *more))


def event(session: str, order_id: str, amount_total: int = 10000, *, kind: str = "checkout.session.completed",
          currency: str = "inr", paid: str = "paid", livemode: bool = False, intent: str | None = None,
          event_id: str | None = None) -> bytes:
    return json.dumps({
        "id": event_id or STRIPE_TEST_EVENT_PREFIX + secrets.token_hex(8), "object": "event", "type": kind,
        "livemode": livemode, "created": int(time.time()), "api_version": "2024-06-20",
        "data": {"object": {"id": session, "object": "checkout.session", "client_reference_id": order_id,
                            "amount_total": amount_total, "currency": currency, "payment_status": paid,
                            "status": "complete", "mode": "payment",
                            "payment_intent": intent or "pi_" + "TEST" + secrets.token_hex(8),
                            "customer_details": {"email": PAYER_EMAIL}}}}).encode()


def post(client, raw: bytes, sig: str | None):
    return client.post(W, content=raw, headers={"content-type": "application/json",
                                                **({"stripe-signature": sig} if sig is not None else {})})


def checkout(client, slug: str, **kw) -> dict:
    r = client.post(f"{P}/{slug}/donations", json={"name": "Ravi", "amount": 100, "gateway": "stripe", **kw},
                    headers=ORIGIN)
    assert r.status_code == 201, r.text
    return r.json()


def state(order_id: str) -> tuple:
    with db() as conn:
        return conn.execute("SELECT d.payment_status, d.moderation_status, d.provider_payment_id, d.payment_provider, "
                            "d.payment_account, d.provider_order_id, d.id::text FROM public.donations d "
                            "WHERE d.order_id = %s", (order_id,)).fetchone()


def stripe_events(session: str) -> list[tuple]:
    with db() as conn:
        return conn.execute("SELECT event_type, outcome, account, signed_account FROM public.payment_webhook_events "
                            "WHERE provider = 'stripe' AND provider_order_id = %s ORDER BY processed_at",
                            (session,)).fetchall()


def followups(donation_id: str) -> tuple:
    with db() as conn:
        outbox = conn.execute("SELECT event, channel FROM public.realtime_outbox WHERE subject_id = %s ORDER BY event",
                              (donation_id,)).fetchall()
        jobs = conn.execute("SELECT kind, payload, max_attempts FROM public.jobs WHERE dedupe_key = %s ORDER BY kind",
                            (donation_id,)).fetchall()
    return outbox, [(k, p == {"donation_id": donation_id}, m) for k, p, m in jobs]


def new_order(client, slug: str) -> tuple[dict, str]:
    make_streamer(slug)
    out = checkout(client, slug)
    return out, client.fake_stripe.sessions[-1]["id"]


# ── checkout and routing ───────────────────────────────────────────────────────────────────────────────────────────

def test_stripe_checkout_writes_a_pending_stripe_donation_bound_through_order_lookup(stripe):
    out, session = new_order(stripe, "authtest-st-co")
    assert out["gateway"] == "stripe" and out["checkout_url"].endswith(session) and out["amount_subunits"] == 10000
    assert state(out["order_id"])[:6] == ("pending", "pending", None, "stripe", "stripe", session)
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.order_lookup WHERE razorpay_order_id = %s AND order_id = %s",
                            (session, out["order_id"])).fetchone() == (1,)
    made = stripe.fake_stripe.sessions[-1]
    assert (made["order_id"], made["amount"], made["currency"]) == (out["order_id"], 10000, "INR")
    assert out["status_token"] not in made["success_url"] + made["cancel_url"]
    for url in (made["success_url"], made["cancel_url"]):  # W3 F-6: the app under test redirects to the test frontend
        assert url.startswith(f"{FRONT}/authtest-st-co?order_id={out['order_id']}&payment=")


@pytest.mark.parametrize("country", ["IN", None])
def test_stripe_checkout_from_india_or_an_unknown_country_is_refused_before_anything_is_written(stripe, country):
    sid = make_streamer("authtest-st-route")
    stripe.app_state.payments.countries = StaticCountry(country)
    r = stripe.post(f"{P}/authtest-st-route/donations", json={"name": "Ravi", "amount": 100, "gateway": "stripe"},
                    headers={**ORIGIN, "cf-ipcountry": "US", "x-country": "US"})  # request values are never read
    assert (r.status_code, r.json()) == (403, {"error": GATEWAY_UNAVAILABLE})
    assert stripe.fake_stripe.sessions == []
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.donations WHERE streamer_id = %s", (sid,)).fetchone() == (0,)


def test_a_spoofed_cloudflare_country_never_opens_stripe(stripe):
    """Register P-3 (W2): with the Cloudflare provider wired, a client's own CF-IPCountry still counts for nothing
    (the test client is not nginx's socket, and the trust gate is off)."""
    sid = make_streamer("authtest-st-cf")
    stripe.app_state.payments.countries = CloudflareCountry()
    r = stripe.post(f"{P}/authtest-st-cf/donations", json={"name": "Ravi", "amount": 100, "gateway": "stripe"},
                    headers={**ORIGIN, "cf-ipcountry": "US", "cf-connecting-ip": "203.0.113.9",
                             "x-forwarded-for": "162.158.1.2"})
    assert (r.status_code, r.json()) == (403, {"error": GATEWAY_UNAVAILABLE})
    assert stripe.fake_stripe.sessions == []
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.donations WHERE streamer_id = %s", (sid,)).fetchone() == (0,)


def test_a_stripe_donation_cannot_carry_a_razorpay_account(stripe):
    out, _ = new_order(stripe, "authtest-st-acct")
    with pytest.raises(psycopg.errors.CheckViolation), fixture_db() as conn:
        conn.execute("UPDATE public.donations SET payment_account = 'primary' WHERE order_id = %s", (out["order_id"],))


# ── completion ─────────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_signed_completion_completes_exactly_once_with_razorpays_followups(stripe):
    out, session = new_order(stripe, "authtest-st-ok")
    raw = event(session, out["order_id"])
    sig = header(stripe.secret, raw)
    r = post(stripe, raw, sig)
    assert (r.status_code, r.json()) == (200, {"status": "completed"})
    status, moderation, intent, *_, did = state(out["order_id"])
    assert status == "success" and intent.startswith("pi_")
    first = followups(did)
    for again in (sig, header(stripe.secret, raw, int(time.time()) - 1)):  # the replay, and a re-signed retry
        r = post(stripe, raw, again)
        assert (r.status_code, r.json()) == (200, {"status": "duplicate"})
    assert state(out["order_id"])[:3] == (status, moderation, intent) and followups(did) == first
    assert stripe_events(session) == [("checkout.session.completed", "completed", "stripe", "stripe")]
    # a Razorpay completion of a twin donation of the same creator writes the same follow-up rows
    with db() as conn:
        sid = conn.execute("SELECT streamer_id::text FROM public.donations WHERE id = %s", (did,)).fetchone()[0]
    twin = make_donation(sid, 100, payment="pending", name="Ravi")
    with fixture_db() as conn:  # the checkout insert path's status hash (make_donation is historical)
        conn.execute("UPDATE public.donations SET status_token_hash = %s WHERE id = %s", ("d" * 64, twin))
    assert webhook_complete(connection_factory(Settings()), twin).result == "completed"
    assert followups(twin)[0] == first[0] and [j[0] for j in followups(twin)[1]] == [j[0] for j in first[1]]
    assert first[0] and all(ok for _, ok, _ in first[1])


def test_rotation_the_next_secret_completes_and_a_retired_one_never_does(stripe):
    nxt = new_secret()
    provision(stripe.secret, nxt)
    out, session = new_order(stripe, "authtest-st-rot")
    raw = event(session, out["order_id"])
    two = header(nxt, raw).split(",")[1].replace("v1=", "")
    old = header(stripe.secret, raw).split(",")
    assert post(stripe, raw, ",".join(old + [f"v1={two}"])).json() == {"status": "completed"}  # both v1, as Stripe
    out2, session2 = new_order(stripe, "authtest-st-rot2")
    raw2 = event(session2, out2["order_id"])
    assert post(stripe, raw2, header(nxt, raw2)).json() == {"status": "completed"}  # the next secret alone
    with fixture_db() as conn, conn.transaction():  # promote: the old current goes, next becomes current
        conn.execute("SELECT set_config('hyperchat.operator', 'authtest-fixture', true)")
        conn.execute("DELETE FROM public.stripe_webhook_secrets WHERE slot = 'current'")
        conn.execute("UPDATE public.stripe_webhook_secrets SET slot = 'current' WHERE slot = 'next'")
    out3, session3 = new_order(stripe, "authtest-st-rot3")
    raw3 = event(session3, out3["order_id"])
    assert post(stripe, raw3, header(stripe.secret, raw3)).status_code == 401
    assert state(out3["order_id"])[0] == "pending" and stripe_events(session3) == []
    with db("hyperchat_readonly") as conn:
        kinds = conn.execute("SELECT kind, detail ->> 'action' FROM public.payment_security_events "
                             "WHERE detail ->> 'provider' = 'stripe' ORDER BY id DESC LIMIT 2").fetchall()
    assert sorted(kinds) == [("secret_promoted", "promoted"), ("secret_retired", "deleted")]


# ── refused: nothing changes ───────────────────────────────────────────────────────────────────────────────────────

def _bad_headers(secret: str, raw: bytes) -> dict:
    now = int(time.time())
    good = header(secret, raw)
    return {
        "forged": f"t={now},v1={secrets.token_hex(32)}",
        "wrong_secret": header(new_secret(), raw),
        # 100 s clear of the 300 s window: the definer measures against the database clock, which may run ahead
        # of (or behind) this process's time.time(); a 1 s margin let the future case land inside the window
        "expired": header(secret, raw, now - 400),
        "future": header(secret, raw, now + 400),
        "uppercase_v1": good.upper().replace("T=", "t=").replace("V1=", "v1="),
        "two_timestamps": f"t={now}," + good,
        "padded": " " + good,
        "no_v1": f"t={now},v0={secrets.token_hex(32)}",
        "missing": None,
        "other_body": header(secret, raw + b" "),
    }


@pytest.mark.parametrize("case", sorted(_bad_headers("x", b"").keys()))
def test_a_bad_signature_is_401_and_writes_nothing(stripe, case):
    out, session = new_order(stripe, f"authtest-st-sig-{case.replace('_', '-')}")
    raw = event(session, out["order_id"])
    r = post(stripe, raw, _bad_headers(stripe.secret, raw)[case])
    assert r.status_code == 401
    assert state(out["order_id"])[0] == "pending" and stripe_events(session) == []


def test_no_secret_is_503_never_401(stripe):
    out, session = new_order(stripe, "authtest-st-nosecret")
    provision(None)
    raw = event(session, out["order_id"])
    assert post(stripe, raw, header(stripe.secret, raw)).status_code == 503
    assert state(out["order_id"])[0] == "pending"


@pytest.mark.parametrize("change, outcome", [
    ({"amount_total": 9999}, "amount_mismatch"),
    ({"currency": "usd"}, "currency_mismatch"),
    ({"order_id": "authtest-not-this-order"}, "payment_mismatch"),
])
def test_a_signed_mismatch_records_its_event_and_refund_alert_and_never_touches_the_donation(stripe, change, outcome):
    out, session = new_order(stripe, f"authtest-st-mm-{outcome.split('_')[0]}")
    intent = "pi_" + "TEST" + secrets.token_hex(8)
    raw = event(session, change.get("order_id", out["order_id"]), change.get("amount_total", 10000),
                currency=change.get("currency", "inr"), intent=intent)
    r = post(stripe, raw, header(stripe.secret, raw))
    assert (r.status_code, r.json()) == (200, {"status": outcome})
    assert state(out["order_id"])[:3] == ("pending", "pending", None)
    assert stripe_events(session) == [("checkout.session.completed", outcome, "stripe", "stripe")]
    with db() as conn:
        assert conn.execute("SELECT severity, context ->> 'provider' FROM public.system_alerts WHERE context ->> "
                            "'kind' = 'captured_without_donation' AND context ->> 'payment_id' = %s",
                            (intent,)).fetchall() == [("critical", "stripe")]


def test_an_unknown_session_is_recorded_not_credited(stripe):
    make_streamer("authtest-st-unknown")
    session = "cs_test_" + secrets.token_hex(12)
    raw = event(session, "authtest-nobody")
    assert post(stripe, raw, header(stripe.secret, raw)).json() == {"status": "unknown_order"}
    assert stripe_events(session) == [("checkout.session.completed", "unknown_order", "stripe", "stripe")]


def test_a_live_event_never_completes_with_a_test_secret(stripe):
    out, session = new_order(stripe, "authtest-st-live")
    raw = event(session, out["order_id"], livemode=True)
    assert post(stripe, raw, header(stripe.secret, raw)).json() == {"status": "account_mismatch"}
    assert state(out["order_id"])[0] == "pending"


def test_an_unpaid_completion_waits_and_an_expiry_fails_the_pending_donation(stripe):
    out, session = new_order(stripe, "authtest-st-async")
    raw = event(session, out["order_id"], paid="unpaid")
    assert post(stripe, raw, header(stripe.secret, raw)).json() == {"status": "ignored"}
    assert state(out["order_id"])[0] == "pending"
    raw = event(session, out["order_id"], kind="checkout.session.expired", paid="unpaid")
    assert post(stripe, raw, header(stripe.secret, raw)).json() == {"status": "failed"}
    assert state(out["order_id"])[:2] == ("failed", "rejected")


def test_a_payment_intent_is_never_credited_twice(stripe):
    out, session = new_order(stripe, "authtest-st-pi1")
    intent = "pi_" + "TEST" + secrets.token_hex(8)
    raw = event(session, out["order_id"], intent=intent)
    assert post(stripe, raw, header(stripe.secret, raw)).json() == {"status": "completed"}
    out2, session2 = new_order(stripe, "authtest-st-pi2")
    raw2 = event(session2, out2["order_id"], intent=intent)
    assert post(stripe, raw2, header(stripe.secret, raw2)).json() == {"status": "payment_mismatch"}
    assert state(out2["order_id"])[0] == "pending"


@pytest.mark.parametrize("role", ["hyperchat_app", "hyperchat_worker"])
def test_a_runtime_role_cannot_mark_a_stripe_donation_paid(stripe, role):
    out, _ = new_order(stripe, f"authtest-st-forge-{role[10:]}")
    with db(role) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE public.donations SET payment_status = 'success' WHERE order_id = %s",
                         (out["order_id"],))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE public.donations SET provider_payment_id = %s WHERE order_id = %s",
                         ("pi_" + "TEST" + secrets.token_hex(8), out["order_id"]))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):  # the secrets are owner only
            conn.execute("SELECT count(*) FROM public.stripe_webhook_secrets")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):  # and so is the evidence INSERT
            conn.execute("INSERT INTO public.payment_webhook_events (provider, event_id, event_type, account, "
                         "outcome, received_at, body_sha256, signed_account) VALUES ('stripe', 'evt_authtestx', "
                         "'checkout.session.completed', 'stripe', 'completed', now(), sha256('x'), 'stripe')")
    assert state(out["order_id"])[:3] == ("pending", "pending", None)


def test_every_outcome_the_stripe_definer_can_write_is_allowed_by_the_outcome_check():
    """Walk the receive definer's text: every literal it assigns to v_outcome / v_result, plus the mismatch codes it
    copies from v_check, must be in the live payment_webhook_events_outcome_check (a refused value would roll back the
    event row and its refund alert). The walk must find the paths the tests above drive, so it cannot be empty."""
    import importlib.util
    import re
    from pathlib import Path
    (path,) = (Path(__file__).resolve().parents[3] / "database/migrations/versions").glob("0058_*.py")
    spec = importlib.util.spec_from_file_location("_m0058o", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    written = set(re.findall(r"v_(?:outcome|result) := '([a-z_]+)'", m.RECEIVE_SQL)) | set(m.MISMATCHES)
    assert {"completed", "failed", "already_paid", "already_failed", "ignored", "no_order", "unknown_order",
            "account_mismatch", "payment_mismatch", "amount_mismatch", "currency_mismatch"} <= written
    with db() as conn:
        (definition,) = conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = "
                                     "'payment_webhook_events_outcome_check'").fetchone()
    allowed = set(re.findall(r"'([a-z_]+)'::text", definition))
    assert written <= allowed, sorted(written - allowed)


def test_the_razorpay_monitor_never_looks_up_a_stripe_order(stripe):
    """paymonitor.PENDING (SEC-06, Razorpay's): an old pending Stripe donation is not a Razorpay order to ask about."""
    from app.core.config import RAZORPAY_ACCOUNTS
    from app.paymonitor import PENDING
    out, session = new_order(stripe, "authtest-st-mon")
    with fixture_db() as conn:  # the owner may date a row (the API cannot, 0056)
        conn.execute("UPDATE public.donations SET created_at = %s WHERE order_id = %s",
                     (datetime.now(UTC) - timedelta(hours=1), out["order_id"]))
    with db("hyperchat_paymonitor") as conn:
        rows = conn.execute(PENDING, {"threshold": 60, "lookback": 86400, "limit": 10000,
                                      "accounts": list(RAZORPAY_ACCOUNTS)}).fetchall()
    assert session not in {o for o, _ in rows}


def test_stripe_checkout_refuses_a_sound_hidden_on_a_usable_board(stripe):
    """The same board rule as Razorpay: refused before a session or a donation exists."""
    sid = make_streamer("authtest-st-board", user_id=make_user("board-st" + DOMAIN))
    update_streamer(sid, soundboard_enabled=True)
    accept_soundboard_terms(sid)
    key, store = "hypersounds/authtest-st-board.mp3", InMemoryObjectStore()
    store.seed_library(key)
    stripe.app_state.payments.store, stripe.app_state.payments.library = store, HypersoundLibrary(store)
    with db() as conn:
        platform = conn.execute(
            "INSERT INTO public.platform_soundboard_slots (display_name, audio_key, audio_url, audio_duration_s, "
            "image_key, image_url, image_type, default_order_index) VALUES ('Board', %s, %s, 1, %s, %s, 'png', 43) "
            "RETURNING id::text", (key, store.public_url(key), "authtest-st-img", "https://cdn.example.test/b.png")
        ).fetchone()[0]
        conn.execute("INSERT INTO public.streamer_soundboard_slots (streamer_slug, platform_slot_id, source, "
                     "is_visible) VALUES ('authtest-st-board', %s, 'platform', false)", (platform,))
    r = stripe.post(f"{P}/authtest-st-board/donations", headers=ORIGIN, json={
        "name": "Ravi", "amount": 100, "gateway": "stripe",
        "hypersound_url": store.public_url(key)})
    assert (r.status_code, r.json()) == (400, {"error": "Invalid HyperSound"})
    assert stripe.fake_stripe.sessions == []
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.donations WHERE streamer_id = %s", (sid,)).fetchone() == (0,)


def test_stripe_sells_a_custom_sound_and_refuses_one_removed_while_the_session_is_made(stripe):
    slug = "authtest-st-own"
    sid = make_streamer(slug, user_id=make_user("board-own" + DOMAIN))
    update_streamer(sid, soundboard_enabled=True)
    accept_soundboard_terms(sid)
    sound, store = f"soundboards/{slug}/0f8fad5b-d9cb-469f-a165-70867728950e.mp3", InMemoryObjectStore()
    store.objects[sound] = StoredObject(b"a", "audio/mpeg", "", {})
    payments = stripe.app_state.payments
    payments.store, payments.library = store, HypersoundLibrary(store)
    url = store.public_url(sound)
    with db() as conn:
        conn.execute("INSERT INTO public.streamer_soundboard_slots (streamer_slug, source, display_name, audio_key, "
                     "audio_url, audio_duration_s, image_key, image_url, image_type, is_visible, order_index) VALUES "
                     "(%s, 'custom', 'C', %s, %s, 2, 'authtest-i', 'https://cdn.example.test/i.png', 'png', true, 0)",
                     (slug, sound, url))
    out = checkout(stripe, slug, hypersound_url=url)
    assert state(out["order_id"])[:2] == ("pending", "pending")

    make_session = stripe.fake_stripe.create_session

    async def remove_then_session(**kw):
        with db() as conn:
            conn.execute("DELETE FROM public.streamer_soundboard_slots WHERE streamer_slug = %s", (slug,))
        return await make_session(**kw)

    stripe.fake_stripe.create_session = remove_then_session
    expired: list = []

    async def expire_session(session_id):
        expired.append(session_id)

    stripe.fake_stripe.expire_session = expire_session
    r = stripe.post(f"{P}/{slug}/donations", headers=ORIGIN,
                    json={"name": "Ravi", "amount": 100, "gateway": "stripe", "hypersound_url": url})
    assert (r.status_code, r.json()) == (400, {"error": "Invalid HyperSound"})
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.donations WHERE streamer_id = %s", (sid,)).fetchone() == (1,)
    # the orphaned session: expired at once (#271), its id never reached the donor; a completion that still arrives
    # is recorded and alerted
    session, intent = stripe.fake_stripe.sessions[-1], "pi_" + "TEST" + secrets.token_hex(8)
    assert expired == [session["id"]]
    raw = event(session["id"], session["order_id"], intent=intent)
    r = post(stripe, raw, header(stripe.secret, raw))
    assert (r.status_code, r.json()) == (200, {"status": "unknown_order"})
    with db() as conn:
        assert conn.execute("SELECT severity, context ->> 'provider' FROM public.system_alerts WHERE context ->> "
                            "'kind' = 'captured_without_donation' AND context ->> 'payment_id' = %s",
                            (intent,)).fetchall() == [("critical", "stripe")]
