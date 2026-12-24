"""W1 / migration 0076 on PostgreSQL: donation intents and payment attempts through the real app and definers.

Stripe and Razorpay are fakes; every secret is TEST-ONLY. Covered: the routing record (OD-S01-3 a), a Razorpay retry
reusing its order (OD-S01-1), Razorpay to Stripe blocked (P-1, V-RZP), Stripe finality only with the provider's own
state AND the signed expiry (P-1 amended), the donor's token kept across attempts, a duplicate capture recorded,
alerted and queued for refund but never credited (OD-A3 a), OD-R1 in the database, one open / one paid attempt per
intent (also under concurrency), the frozen attempt columns, card_country set once (P-2) and the 90-day IP purge."""

import json
import re
import secrets
import threading
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from app.payments.service import GATEWAY_UNAVAILABLE, NOT_CONTINUED
from app.payments.stripe import SessionState, StaticCountry, StripeError
from tests.integration import DOMAIN, ORIGIN, db, fixture_db, make_streamer, make_user, requires_db, signed_in
from tests.payments.test_payments_db import client, rz_env, update_streamer, webhook  # noqa: F401 (fixtures)
from tests.payments.test_stripe_db import W, FakeStripe, event, header, post, stripe  # noqa: F401 (fixture)

pytestmark = requires_db
P = "/api/v1/public/streamers"
D = "/api/v1/public/donations"
PEPPER = "TESTONLY-" + "p" * 32


class FakeStripeAttempts(FakeStripe):
    """FakeStripe plus the reads and the expiry the attempt flow uses (read-only key and checkout key alike)."""

    def __init__(self) -> None:
        super().__init__()
        self.state: dict[str, SessionState] = {}
        self.intents: dict[str, str] = {}
        self.expired: list[str] = []

    async def create_session(self, **kw):
        session = await super().create_session(**kw)
        self.state[session.id] = SessionState(session.id, "open", "unpaid", None)
        return session

    async def session_state(self, session_id):
        return self.state[session_id]

    async def expire_session(self, session_id):
        self.expired.append(session_id)
        pi = "pi_" + "TEST" + secrets.token_hex(8)
        self.state[session_id] = SessionState(session_id, "expired", "unpaid", pi)
        self.intents[pi] = "canceled"

    async def payment_intent_status(self, pi):
        return self.intents[pi]


@pytest.fixture
def both(client, stripe):  # noqa: F811 - one app, both gateways wired; a trusted country outside India
    fake = FakeStripeAttempts()
    payments = client.app_state.payments
    payments.stripe = payments.stripe_reader = fake
    payments.countries, payments.ip_pepper = StaticCountry("US"), PEPPER
    client.fake_stripe = stripe.fake_stripe = fake
    return client


def pay(app, slug: str, gateway: str = "razorpay") -> dict:
    make_streamer(slug)
    r = app.post(f"{P}/{slug}/donations", json={"name": "Ravi", "amount": 100, "gateway": gateway}, headers=ORIGIN)
    assert r.status_code == 201, r.text
    app.tokens.append(r.json()["status_token"])
    return r.json()


def attempt(app, out: dict, gateway: str, token: str | None = None):
    return app.post(f"{D}/{out['order_id']}/attempts", json={"gateway": gateway},
                    headers={**ORIGIN, "x-status-token": token or out["status_token"]})


def row(order_id: str) -> dict:
    with db() as conn:
        cur = conn.execute("SELECT d.id::text AS id, d.intent_id::text AS intent_id, d.payment_status, "
                           "d.payment_provider, d.attempt_finality, d.status_token_hash, d.provider_order_id, "
                           "i.country, i.country_source, i.ip_hash, i.status_token_hash AS intent_token_hash "
                           "FROM public.donations d LEFT JOIN public.donation_intents i ON i.id = d.intent_id "
                           "WHERE d.order_id = %s", (order_id,))
        return dict(zip([c.name for c in cur.description], cur.fetchone()))


def expire_signed(app, out: dict) -> None:
    session = row(out["order_id"])["provider_order_id"]
    raw = event(session, out["order_id"], kind="checkout.session.expired", paid="unpaid")
    assert post(app, raw, header(app.secret, raw)).json() == {"status": "failed"}


# ── the routing record and the Razorpay retry ──────────────────────────────────────────────────────────────────────

def test_checkout_records_the_intent_with_its_routing_and_a_peppered_ip_hash_never_the_ip(both):
    out = pay(both, "authtest-at-route")
    r = row(out["order_id"])
    assert (r["country"], r["country_source"], r["payment_provider"]) == ("US", "static", "razorpay")
    assert re.fullmatch("[0-9a-f]{64}", r["ip_hash"]) and r["intent_token_hash"] == r["status_token_hash"]
    with db() as conn:  # the IP itself is stored nowhere on the intent
        assert conn.execute("SELECT count(*) FROM public.donation_intents WHERE id = %s AND "
                            "row_to_json(donation_intents)::text ~ 'testclient|127\\.0\\.0\\.1'",
                            (r["intent_id"],)).fetchone() == (0,)


def test_payment_options_offer_both_gateways_abroad_and_only_razorpay_in_india(both):
    make_streamer("authtest-at-opts")
    both.app_state.payments.stripe_minimums = {"USD": Decimal("5")}
    assert both.get(f"{P}/authtest-at-opts/payment-options").json() == {
        "gateways": ["stripe", "razorpay"], "stripe_minimums": {"USD": "5"}}
    both.app_state.payments.countries = StaticCountry("IN")
    assert both.get(f"{P}/authtest-at-opts/payment-options").json() == {"gateways": ["razorpay"],
                                                                         "stripe_minimums": {}}


def test_w8_payment_options_offer_stripe_only_while_its_own_readiness_holds(both):
    """T-GP-33 (W8, migration 0088): in production (a launch gate), Stripe is offered only while
    payment_launch_readiness().providers.stripe is ready; Razorpay is unaffected."""
    make_streamer("authtest-at-optw8")
    both.app_state.payments.stripe_minimums = {"USD": Decimal("5")}
    asked = []

    async def gate(gateway="razorpay"):
        asked.append(gateway)
        return (gateway != "stripe", [] if gateway != "stripe" else ["stripe_monitor_stale"])
    both.app_state.payments.launch_gate = gate
    try:
        assert both.get(f"{P}/authtest-at-optw8/payment-options").json()["gateways"] == ["razorpay"]
        assert asked == ["stripe"]
    finally:
        both.app_state.payments.launch_gate = None


def test_a_razorpay_retry_reuses_its_order_and_a_switch_to_stripe_is_refused(both):
    out = pay(both, "authtest-at-rzp")
    orders = len(both.fake.orders)
    r = attempt(both, out, "razorpay")
    assert r.status_code == 200 and r.json()["reused"] is True
    assert (r.json()["order_id"], r.json()["razorpay_order_id"]) == (out["order_id"], out["razorpay_order_id"])
    assert "status_token" not in r.json() and len(both.fake.orders) == orders
    r = attempt(both, out, "stripe")
    assert r.status_code == 409 and "can't be switched" in r.json()["error"]
    assert both.fake_stripe.sessions == []


def test_a_wrong_token_gets_the_status_404(both):
    out = pay(both, "authtest-at-404")
    assert attempt(both, out, "razorpay", token="x" * 43).status_code == 404


# ── Stripe finality, then a new attempt ────────────────────────────────────────────────────────────────────────────

def test_a_stripe_attempt_closes_only_with_provider_state_and_the_signed_expiry_then_keeps_the_token(both):
    out = pay(both, "authtest-at-close", "stripe")
    first = row(out["order_id"])
    r = attempt(both, out, "razorpay")  # Stripe expired it, but its signed expiry has not arrived
    assert r.status_code == 409 and "being closed" in r.json()["error"]
    assert both.fake_stripe.expired == [first["provider_order_id"]] and row(out["order_id"])["attempt_finality"] is None
    expire_signed(both, out)
    r = attempt(both, out, "razorpay")
    assert r.status_code == 201, r.text
    new = r.json()
    assert new["order_id"] != out["order_id"] and "status_token" not in new
    second = row(new["order_id"])
    assert (second["intent_id"], second["status_token_hash"]) == (first["intent_id"], first["status_token_hash"])
    final = row(out["order_id"])["attempt_finality"]
    assert final["session_status"] == "expired" and final["payment_intent_status"] == "canceled"
    assert re.fullmatch("[0-9a-f-]{36}", final["signed_event_id"]) and re.fullmatch("[0-9a-f]{64}", final["attested_sha256"])
    status = both.get(f"{D}/{new['order_id']}/status", headers={"x-status-token": out["status_token"]})
    assert status.status_code == 200  # the donor's one token reads every attempt


@pytest.mark.parametrize("state, pi_status", [(("complete", "paid"), None), (("expired", "unpaid"), "processing")])
def test_no_finality_while_stripe_says_paid_or_the_payment_intent_can_still_complete(both, state, pi_status):
    out = pay(both, f"authtest-at-open-{state[0]}", "stripe")
    sid = row(out["order_id"])["provider_order_id"]
    pi = "pi_" + "TEST" + secrets.token_hex(8)
    both.fake_stripe.state[sid] = SessionState(sid, *state, pi)
    both.fake_stripe.intents[pi] = pi_status or "succeeded"
    if state[0] == "expired":
        expire_signed(both, out)
    r = attempt(both, out, "razorpay")
    assert r.status_code == 409 and row(out["order_id"])["attempt_finality"] is None


def test_a_capture_of_a_closed_attempt_after_a_sibling_paid_is_recorded_alerted_queued_and_never_credited(both):
    out = pay(both, "authtest-at-dup", "stripe")
    expire_signed(both, out)
    new = attempt(both, out, "razorpay").json()
    pid = both.fake.captured(new["razorpay_order_id"], 10000).id
    r = webhook(both, "payment.captured", new, pid, event_id="authtest-" + secrets.token_hex(6))
    assert (r.status_code, r.json()) == (200, {"status": "completed"})
    late = "pi_" + "TEST" + secrets.token_hex(8)
    session = row(out["order_id"])["provider_order_id"]
    raw = event(session, out["order_id"], intent=late)
    assert post(both, raw, header(both.secret, raw)).json() == {"status": "duplicate_intent_capture"}
    assert row(out["order_id"])["payment_status"] == "failed"
    with db("hyperchat_readonly") as conn:
        assert conn.execute("SELECT provider, state, evidence_overdue FROM public.payment_refund_queue "
                            "WHERE payment_id = %s", (late,)).fetchall() == [("stripe", "queued", False)]
    r = attempt(both, out, "stripe")
    assert r.status_code == 409 and "already paid" in r.json()["error"]
    confirm_refund(both, late)


Q = "/api/v1/admin/payments/refund-queue"


def queue(payment_id: str) -> tuple:
    with db("hyperchat_readonly") as conn:
        return conn.execute("SELECT state, operator_confirmed_by::text, refund_reference, operator_reason, "
                            "operator_confirmed_at IS NOT NULL FROM public.payment_refund_queue WHERE payment_id = %s",
                            (payment_id,)).fetchone()


def listed(app, headers: dict, pid: str, state: str | None = None) -> tuple | None:
    """GET /admin/payments/refund-queue (B5): (the filter, the row's state, who confirmed it), or None if not listed."""
    r = app.get(Q, params={"state": state, "limit": 200} if state else {"limit": 200}, headers=headers)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store", r.text
    rows = [x for x in r.json()["refunds"] if x["payment_id"] == pid]
    return (r.json()["state"], rows[0]["state"], rows[0]["operator_confirmed_by"]) if rows else None


def confirm_refund(app, pid: str) -> None:
    """OD-A3 (a): a Stripe (pi_) duplicate reaches operator_confirmed only through the admin route (admin + CSRF), as
    one append-only row recording who, when, why and the partner's reference; never refunded without signed evidence."""
    body = {"reason": "asked the partner to refund (P-5)", "reference": "PARTNER-REF/2026-12-05#1"}
    plain = signed_in(app, "plain-rq" + secrets.token_hex(3) + DOMAIN)
    assert app.post(f"{Q}/{pid}/confirm", json=body, headers=plain).status_code == 403
    assert app.get(Q, headers=plain).status_code == 403  # B5: the list is admin-only, like the confirm route
    admin = signed_in(app, "boss-rq" + secrets.token_hex(3) + DOMAIN, role="admin")
    assert app.post(f"{Q}/{pid}/confirm", json=body).status_code == 403  # no CSRF token
    assert app.post(f"{Q}/{pid}/confirm", json={**body, "reference": "bad ref"}, headers=admin).status_code == 400
    assert app.post(f"{Q}/pi_TESTnever1/confirm", json=body, headers=admin).status_code == 404
    assert app.post(f"{Q}/cs_test_x/confirm", json=body, headers=admin).status_code == 404
    assert queue(pid)[0] == "queued"
    assert listed(app, admin, pid) == ("open", "queued", None)
    r = app.post(f"{Q}/{pid}/confirm", json=body, headers=admin)
    assert r.status_code == 200, r.text
    who = r.json()["confirmed_by"]
    assert queue(pid) == ("operator_confirmed", who, body["reference"], body["reason"], True)
    with db() as conn:  # B5: hyperchat_app reads the confirmation through the view, never from the table
        assert conn.execute("SELECT state, operator_confirmed_by::text FROM public.payment_refund_queue "
                            "WHERE payment_id = %s", (pid,)).fetchone() == ("operator_confirmed", who)
    # B5: a confirmed refund stays on the open list, with who confirmed it, until signed refund evidence arrives
    assert listed(app, admin, pid) == ("open", "operator_confirmed", who)
    assert listed(app, admin, pid, "queued") is None and listed(app, admin, pid, "all")[1] == "operator_confirmed"
    assert app.post(f"{Q}/{pid}/confirm", json=body, headers=admin).status_code == 409  # only a queued row
    with fixture_db() as owner:  # append-only for every role, the owner too
        for sql in ("UPDATE public.payment_refund_confirmations SET reason = 'x' WHERE payment_id = %s",
                    "DELETE FROM public.payment_refund_confirmations WHERE payment_id = %s"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                owner.execute(sql, (pid,))
            owner.rollback()


def test_refund_confirmations_are_written_only_by_the_definer_for_an_active_admin(both):
    with db() as conn:  # B5: the runtime role reads the queue view; on the confirmations table it has nothing
        conn.execute("SELECT count(*) FROM public.payment_refund_queue")
        for rel, held in (("payment_refund_queue", ["SELECT"]), ("payment_refund_confirmations", None)):
            assert conn.execute("SELECT array_agg(p) FILTER (WHERE has_table_privilege(%s, p)) FROM unnest(ARRAY["
                                "'SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER']) p",
                                ("public." + rel,)).fetchone()[0] == held, rel
        rel = "public.payment_refund_confirmations"  # and the statements themselves are refused
        for sql in (f"SELECT 1 FROM {rel}", f"INSERT INTO {rel} DEFAULT VALUES", f"UPDATE {rel} SET reason = reason",
                    f"DELETE FROM {rel}", f"TRUNCATE {rel}"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)
    creator = make_user("rq-creator" + secrets.token_hex(3) + DOMAIN)
    retired = make_user("rq-retired" + secrets.token_hex(3) + DOMAIN, role="admin", is_active=False)
    admin = make_user("rq-admin" + secrets.token_hex(3) + DOMAIN, role="admin")
    with db() as conn:  # the definer re-checks the actor whatever the route did, and finds only a queued row
        for actor, pid, ref, want in ((creator, "pi_TESTrq1", "re_TEST1", "not_authorized"),
                                      (retired, "pi_TESTrq1", "re_TEST1", "not_authorized"),
                                      (admin, "cs_test_rq1", "re_TEST1", "bad_request"),
                                      (admin, "pi_TESTrq1", "re_TEST1", "not_found")):
            got = conn.execute("SELECT o_result FROM public.payment_refund_confirm(%s, %s, %s, %s)",
                               (pid, "reason", ref, actor)).fetchone()[0]
            assert got == want, (actor, pid)



# ── the database's own rules (runtime role) ─────────────────────────────────────────────────────────────────────────

COPY = """INSERT INTO public.donations (streamer_id, order_id, payment_provider, provider_order_id, payment_account,
    donor_name, amount, currency, amount_inr, payment_status, moderation_status, status_token_hash, exchange_rate_inr,
    exchange_rate_id, intent_id)
  SELECT streamer_id, order_id || %(suffix)s, %(provider)s, %(provider_order)s, %(account)s, donor_name, amount,
    currency, amount_inr, 'pending', 'pending', status_token_hash, exchange_rate_inr, exchange_rate_id,
    coalesce(%(intent)s::uuid, intent_id)
  FROM public.donations WHERE order_id = %(order_id)s"""


def copy(conn, out: dict, provider: str = "razorpay", intent: str | None = None):
    account, order = ("stripe", "cs_test_" + secrets.token_hex(12)) if provider == "stripe" else (
        "primary", "order_TEST" + secrets.token_hex(6))
    conn.execute(COPY, {"suffix": "9", "provider": provider, "provider_order": order, "account": account,
                        "intent": intent, "order_id": out["order_id"]})


def test_a_second_open_attempt_is_refused_by_the_database(both):
    out = pay(both, "authtest-at-two")
    with db() as conn, pytest.raises(psycopg.Error) as exc:
        copy(conn, out)
    assert exc.value.sqlstate in ("HC075", "23505")


def test_od_r1_no_stripe_attempt_for_an_india_routed_or_unknown_country_intent(both):
    out = pay(both, "authtest-at-odr1")
    sid = row(out["order_id"])
    for country in ("IN", None):
        with db() as conn:
            intent = conn.execute("INSERT INTO public.donation_intents (streamer_id, status_token_hash, country, "
                                  "country_source) SELECT streamer_id, status_token_hash, %s, 'static' FROM "
                                  "public.donations WHERE order_id = %s RETURNING id::text",
                                  (country, out["order_id"])).fetchone()[0]
        with db() as conn, pytest.raises(psycopg.Error, match="(?i)stripe"):
            copy(conn, out, "stripe", intent)
    assert sid["payment_provider"] == "razorpay"


def test_the_runtime_role_cannot_move_an_attempt_or_forge_its_finality(both):
    out = pay(both, "authtest-at-frozen")
    for sql in ("UPDATE public.donations SET attempt_finality = '{}' WHERE order_id = %s",
                "UPDATE public.donations SET intent_id = NULL WHERE order_id = %s",
                "UPDATE public.donations SET payment_provider = 'stripe' WHERE order_id = %s",
                "UPDATE public.donations SET card_country = 'US' WHERE order_id = %s"):  # P-2: Stripe rows only
        with db() as conn, pytest.raises(psycopg.Error):
            conn.execute(sql, (out["order_id"],))
    with db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("SELECT public.donation_intent_sibling_paid(%s::uuid)", (row(out["order_id"])["id"],))


def test_card_country_is_set_once_on_a_stripe_attempt_and_decides_nothing(both):
    out = pay(both, "authtest-at-card", "stripe")
    did = row(out["order_id"])["id"]
    with db() as conn:
        assert conn.execute("UPDATE public.donations SET card_country = 'GB' WHERE id = %s", (did,)).rowcount == 1
    with db() as conn, pytest.raises(psycopg.Error):
        conn.execute("UPDATE public.donations SET card_country = 'US' WHERE id = %s", (did,))
    assert row(out["order_id"])["payment_status"] == "pending"


def test_the_ip_hash_is_purged_after_90_days_and_a_dry_run_only_counts(both):
    out = pay(both, "authtest-at-purge")
    intent = row(out["order_id"])["intent_id"]
    with fixture_db() as owner:
        owner.execute("UPDATE public.donation_intents SET created_at = now() - interval '91 days' WHERE id = %s",
                      (intent,))
    with db("hyperchat_worker") as conn:
        assert conn.execute("SELECT public.donation_intents_purge_ip(true)").fetchone()[0] >= 1
    assert row(out["order_id"])["ip_hash"] is not None
    with db("hyperchat_worker") as conn:
        assert conn.execute("SELECT public.donation_intents_purge_ip(false)").fetchone()[0] >= 1
    r = row(out["order_id"])
    assert r["ip_hash"] is None and (r["country"], r["country_source"]) == ("US", "static")


def test_two_concurrent_attempts_of_one_intent_leave_exactly_one_open(both):
    out = pay(both, "authtest-at-race")
    with fixture_db() as owner:  # the first attempt closes (as a finalized one would), so both racers may try
        owner.execute("UPDATE public.donations SET attempt_finality = '{\"test\": true}' WHERE order_id = %s",
                      (out["order_id"],))
    results: list = []
    barrier = threading.Barrier(2)

    def racer(suffix: str) -> None:
        try:
            with db() as conn, conn.transaction():
                barrier.wait()
                conn.execute(COPY, {"suffix": suffix, "provider": "razorpay", "provider_order":
                                    "order_TEST" + secrets.token_hex(6), "account": "primary", "intent": None,
                                    "order_id": out["order_id"]})
            results.append("ok")
        except psycopg.Error as exc:
            results.append(exc.sqlstate)
    threads = [threading.Thread(target=racer, args=(s,)) for s in ("7", "8")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(results) in (["HC075", "ok"], ["23505", "ok"]), results
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.donations WHERE intent_id = %s AND attempt_finality IS NULL",
                            (row(out["order_id"])["intent_id"],)).fetchone() == (1,)


# ── P-2: the card-country signal after a signed completion; GP-07: the creator's gateway preference ──────────────
CHARGE = json.loads((Path(__file__).with_name("fixtures") / "stripe_w3_sandbox" /
                     "01-charge.succeeded-succeeded.json").read_text(encoding="utf-8"))["data"]["object"]


def _reader(fake, pi: str, *, country: str | None = "US", refuse: bool = False):
    """The read-only key's two GETs, scripted with the W3 sandbox charge (only its card country varies)."""
    charge = json.loads(json.dumps(CHARGE))
    charge["payment_method_details"]["card"]["country"] = country
    seen = []

    async def retrieve_raw(path):
        seen.append(path)
        if refuse and path.startswith("/charges/"):
            raise StripeError("auth", 403)  # W3: rk_read has no Charges read
        if path == f"/payment_intents/{pi}":
            return {"id": pi, "latest_charge": charge["id"]}, "0" * 64
        if path == f"/charges/{charge['id']}":
            return charge, "0" * 64
        raise AssertionError(path)
    fake.retrieve_raw = retrieve_raw
    return seen


def _complete(app, out: dict, pi: str):
    session = row(out["order_id"])["provider_order_id"]
    raw = event(session, out["order_id"], intent=pi)
    return post(app, raw, header(app.secret, raw)).json()


def _card(order_id: str):
    with db() as conn:
        return conn.execute("SELECT card_country, payment_status FROM public.donations WHERE order_id = %s",
                            (order_id,)).fetchone()


@pytest.mark.parametrize("country, mismatch", [("US", False), ("GB", True)])
def test_p2_a_signed_completion_records_the_card_country_and_logs_a_mismatch_only(both, caplog, country, mismatch):
    out = pay(both, f"authtest-at-p2{country.lower()}", "stripe")
    pi = "pi_TEST" + secrets.token_hex(8)
    seen = _reader(both.fake_stripe, pi, country=country)
    with caplog.at_level("INFO"):
        assert _complete(both, out, pi) == {"status": "completed"}
    assert seen == [f"/payment_intents/{pi}", f"/charges/{CHARGE['id']}"]
    assert _card(out["order_id"]) == (country, "success")  # recorded on the paid row, by the app's own role
    events = [r for r in caplog.records if getattr(r, "security_event", None) == "payment_card_country_mismatch"]
    assert [(e.donation_id, e.card_country, e.routed_country) for e in events] == (
        [(row(out["order_id"])["id"], country, "US")] if mismatch else [])  # routed US: a signal, never a hold


def test_p2_a_refused_read_changes_nothing_and_never_the_webhook_answer(both, caplog):
    out = pay(both, "authtest-at-p2deny", "stripe")
    pi = "pi_TEST" + secrets.token_hex(8)
    _reader(both.fake_stripe, pi, refuse=True)
    with caplog.at_level("INFO"):
        assert _complete(both, out, pi) == {"status": "completed"}
    assert _card(out["order_id"]) == (None, "success")
    assert [(r.donation_id, r.reason) for r in caplog.records
            if getattr(r, "security_event", None) == "payment_card_country_unavailable"] == [
        (row(out["order_id"])["id"], "stripe_auth")]


def _prefer(slug: str, gateway: str | None) -> None:
    with fixture_db() as conn:
        conn.execute("UPDATE public.streamers SET preferred_gateway = %s WHERE streamer_slug = %s", (gateway, slug))


def test_gp07_the_preference_reorders_the_offer_and_never_unlocks_a_gateway(both):
    slug = "authtest-at-gp07"
    make_streamer(slug)
    both.app_state.payments.stripe_minimums = {"USD": Decimal("5")}
    options = lambda: both.get(f"{P}/{slug}/payment-options").json()["gateways"]  # noqa: E731
    assert options() == ["stripe", "razorpay"]
    _prefer(slug, "razorpay")
    assert options() == ["razorpay", "stripe"]  # abroad: ranking only, both still offered
    _prefer(slug, "stripe")
    assert options() == ["stripe", "razorpay"]
    for country in ("IN", None):  # Phase 0 §2.3 (1) and (2): India and unknown stay Razorpay only
        both.app_state.payments.countries = StaticCountry(country)
        assert options() == ["razorpay"]
        r = both.post(f"{P}/{slug}/donations", json={"name": "Ravi", "amount": 100, "gateway": "stripe"},
                      headers=ORIGIN)
        assert (r.status_code, r.json()) == (403, {"error": GATEWAY_UNAVAILABLE}), r.text
    both.app_state.payments.countries = StaticCountry("US")

    async def gate(gateway="razorpay"):
        return (gateway != "stripe", [])
    both.app_state.payments.launch_gate = gate  # Stripe not ready: a Stripe preference cannot bring it back
    try:
        assert options() == ["razorpay"]
    finally:
        both.app_state.payments.launch_gate = None


def test_p2_the_webhook_answers_before_the_card_country_read_which_still_records_afterwards(both):
    """The two Stripe GETs run after the response is sent (BackgroundTasks): a blocked reader never holds the 200."""
    import anyio
    out = pay(both, "authtest-at-p2bg", "stripe")
    pi = "pi_TEST" + secrets.token_hex(8)
    _reader(both.fake_stripe, pi)
    unblock, reading, answered = threading.Event(), threading.Event(), threading.Event()
    sent: list[dict] = []
    inner = both.fake_stripe.retrieve_raw

    async def blocked(path):
        reading.set()
        await anyio.to_thread.run_sync(unblock.wait)
        return await inner(path)
    both.fake_stripe.retrieve_raw = blocked
    raw = event(row(out["order_id"])["provider_order_id"], out["order_id"], intent=pi)
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "https",
             "path": W, "raw_path": W.encode(), "query_string": b"", "root_path": "",
             "server": ("testserver", 443), "client": ("127.0.0.1", 50000),
             "headers": [(b"host", b"testserver"), (b"content-type", b"application/json"),
                         (b"content-length", str(len(raw)).encode()),
                         (b"stripe-signature", header(both.secret, raw).encode())]}
    chunks = [{"type": "http.request", "body": raw, "more_body": False}]

    async def receive():
        if chunks:
            return chunks.pop()
        await anyio.sleep_forever()

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            answered.set()
    done = both.portal.start_task_soon(both.app, scope, receive, send)
    try:
        assert answered.wait(10) and reading.wait(10)  # the full answer went out while the reader is still blocked
        assert not unblock.is_set() and sent[0]["status"] == 200
        assert json.loads(b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")) == {
            "status": "completed"}
        assert _card(out["order_id"]) == (None, "success")  # paid, and not yet signalled
    finally:
        unblock.set()
        done.result(10)
    assert _card(out["order_id"]) == ("US", "success")  # recorded afterwards


def test_a_later_attempt_checks_the_sound_again_before_an_order_and_starts_once_it_is_offered_again(both):
    """Through the real route: a refusal leaves no provider order and no donation row, and the donor may try again."""
    slug, key = "authtest-at-sound", "hypersounds/authtest-retry.mp3"
    sid = make_streamer(slug)
    both.store.seed_library(key)
    url = both.store.public_url(key)
    r = both.post(f"{P}/{slug}/donations", headers=ORIGIN,
                  json={"name": "Ravi", "amount": 100, "gateway": "stripe", "hypersound_url": url})
    assert r.status_code == 201, r.text
    out = r.json()
    both.tokens.append(out["status_token"])
    intent = row(out["order_id"])["intent_id"]
    update_streamer(sid, hypersound_enabled=False)
    r = attempt(both, out, "razorpay")
    assert (r.status_code, r.json()) == (403, {"error": NOT_CONTINUED})
    assert both.fake_stripe.expired == [] and row(out["order_id"])["attempt_finality"] is None  # the page stays open
    update_streamer(sid, hypersound_enabled=True)
    assert attempt(both, out, "razorpay").status_code == 409  # Stripe closes it; its signed expiry is still missing
    expire_signed(both, out)

    def rows() -> list[tuple]:
        with db() as conn:
            return conn.execute("SELECT payment_provider, hypersound_url FROM public.donations WHERE intent_id = %s "
                                "ORDER BY created_at, id", (intent,)).fetchall()

    calls = len(both.fake.calls)
    update_streamer(sid, hypersound_enabled=False)
    r = attempt(both, out, "razorpay")
    assert (r.status_code, r.json()) == (403, {"error": NOT_CONTINUED})
    assert len(both.fake.calls) == calls and rows() == [("stripe", url)]
    update_streamer(sid, hypersound_enabled=True)
    r = attempt(both, out, "razorpay")
    assert r.status_code == 201 and rows() == [("stripe", url), ("razorpay", url)]
    second, calls = r.json(), len(both.fake.calls)  # now an open Razorpay order: handed back only while the checks pass
    update_streamer(sid, hypersound_enabled=False)
    r = attempt(both, {**out, "order_id": second["order_id"]}, "razorpay")
    assert (r.status_code, r.json()) == (403, {"error": NOT_CONTINUED})
    update_streamer(sid, hypersound_enabled=True)
    r = attempt(both, {**out, "order_id": second["order_id"]}, "razorpay")
    assert r.status_code == 200 and r.json()["razorpay_order_id"] == second["razorpay_order_id"]
    assert len(both.fake.calls) == calls and len(rows()) == 2
