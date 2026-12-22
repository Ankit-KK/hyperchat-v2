"""Q-92 (owner 2026-12-16): webhooks that fail while payment_webhook_events is locked are recovered, by the provider's
retries or by the reconciliation paths, with no missing and no duplicate ledger entry. Razorpay and Stripe, through the
real webhook routes, receive definers, PAY-15, the monitors, the recovery tools and the ledger poster. Synthetic data;
no provider is ever called. A "redelivery" is the same event id and body (Stripe signs each attempt with a new time).

The measure is always the same: what the provider holds for the donation equals what the ledger holds, or a payout block
or an alert says why not. The owner's record (Q92-G5) has its own tests too: test_lost_reversals_db.py."""

import asyncio
import secrets
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace

import psycopg
import pytest

from app.core.config import Settings
from app.payments.accounts import PaymentAccounts
from app.payments.reconcile import Reconciler
from app.payments.repository import PaymentRepository
from tests import test_launch_hardening_0054_db as monitors
from tests.integration import DOMAIN, db, fixture_db, make_streamer, make_user, requires_db
from tests.jobs.test_jobs_db import factory
from tests.payments import test_payments_db as rz
from tests.payments import test_recover_db as rz_recovery
from tests.payments import test_stripe_db as st
from tests.payments import test_stripe_reversals_db as st_reversals
from tests.payments import test_w8_stripe_monitor_db as w8
from tests.payments.fakes import integrity_body, sign, webhook_body
from tests.payments.lost_reversals_tools import Owner, razorpay_objects, stripe_objects
from tests.payments.stripe_integrity_corpus import event as stripe_event
from tests.payments.stripe_integrity_corpus import raw as stripe_raw
from tests.payments.test_accounting_db import _paid as _v1_paid
from tests.payments.test_ledger_db import _assert_mirrors_pay15, _check, _entries, _sums
from tests.payments.test_ledger_stripe_switch_db import _pass, switched_on
from tests.payments.test_payments_db import client, rz_env  # noqa: F401 (fixtures)
from tests.payments.test_payout_batches_db import _admin_session, policy  # noqa: F401 (policy: fixture)
from tests.payments.test_reversals_b_db import _blocks
from tests.payments.test_stripe_db import stripe  # noqa: F401 (the fixture sapp needs)
from tests.payments.test_stripe_reversals_db import sapp  # noqa: F401 (fixture)
from tests.payments.test_w8_stripe_monitor_db import w8_clean  # noqa: F401 (fixture)
from tests.stepup.test_sec_a_f_db import api  # noqa: F401 (fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("accounting_active", "w8_clean")]
EVENTS = "payment_webhook_events"
PAID, REFUND = 10000, 2500
FOUR = {"gross_recognized": 1, "platform_allocation": 1, "creator_entitlement": 1, "tds_withheld": 1}
WATCHED = (EVENTS, "payment_integrity_events", "payment_integrity_pending", "stripe_charge_snapshots",
           "payment_recovery_events", "donation_reversals", "donation_credit_events", "streamer_donator_totals", "jobs",
           "realtime_outbox", "ledger_entries", "agency_commission_accruals")


# ── the two providers behind one interface ─────────────────────────────────────────────────────────────────────────

class Razorpay:
    name = "razorpay"

    def __init__(self, request):
        self.client = request.getfixturevalue("client")

    def order(self) -> SimpleNamespace:
        slug = "authtest-q92-" + secrets.token_hex(4)
        sid = make_streamer(slug)
        out = rz.checkout(self.client, slug)
        rz.aged(out["order_id"], 30)
        payment = self.client.fake.captured(out["razorpay_order_id"], PAID)
        return SimpleNamespace(sid=sid, order_id=out["order_id"], session=out["razorpay_order_id"], pid=payment.id,
                               did=rz.donation(out["order_id"])["id"], payment=payment, held=PAID)

    @staticmethod
    def _event(body: bytes) -> tuple[str, bytes]:
        return "authtest-q92-" + secrets.token_hex(8), body

    def capture(self, o):
        return self._event(webhook_body("payment.captured", o.session, o.pid, PAID))

    def refund(self, o, ref: str, amount: int = REFUND, status: str = "processed", total: int | None = None):
        return self._event(integrity_body({"pending": "refund.created"}.get(status, f"refund.{status}"), ref=ref,
                                          payment_id=o.pid, order_id=o.session, amount=amount, created_at=self.at(),
                                          payment={"amount": PAID, "amount_refunded": total or amount}))

    def dispute(self, o, ref: str, status: str = "lost", deducted: int | None = PAID):
        return self._event(integrity_body({"open": "payment.dispute.created"}.get(status, f"payment.dispute.{status}"),
                                          ref=ref, payment_id=o.pid, order_id=o.session, amount=PAID,
                                          created_at=self.at(),
                                          amount_deducted=deducted if status == "lost" else 0))

    @staticmethod
    def at() -> int:
        """When Razorpay made the event: a real time (Q92-G4 compares it with the time of the listing)."""
        return int(time.time()) - 600

    def ref(self, kind: str) -> str:
        return {"refund": "rfnd_TEST", "dispute": "disp_TEST"}[kind] + secrets.token_hex(5)

    def deliver(self, delivery):
        event_id, body = delivery
        return self.client.post(rz.W, content=body, headers={
            "x-razorpay-signature": sign(rz.secret(self.client, "PRIMARY_WEBHOOK_SECRET"), body),
            "x-razorpay-event-id": event_id, "content-type": "application/json"})

    def monitor(self, *orders, refunds=(), disputes=(), created: int = 1800, fail=None, amount=REFUND) -> dict:
        """The scheduled monitor: Razorpay lists the payments (a partly refunded payment stays 'captured') and the
        (order, ref, status) refunds and disputes, all created `created` seconds ago."""
        api, at = monitors.FakeRazorpay([o.payment for o in orders]), int(time.time()) - created
        api.refunds = [(at, {"kind": "refund", "provider_ref": r, "payment_id": o.pid, "phase": None, "amount": amount,
                             "status": {"succeeded": "processed"}.get(s, s), "currency": "INR"}) for o, r, s in refunds]
        api.disputes = [(at, {"kind": "dispute", "provider_ref": r, "payment_id": o.pid, "phase": "chargeback",
                              "amount": PAID, "status": s, "currency": "INR", "deducted": PAID if s == "lost" else 0})
                        for o, r, s in disputes]
        api.reversal_error = fail
        self.calls = api.calls
        return asyncio.run(monitors.monitor(api).run_once())

    def objects(self, o, refunds=(), disputes=(), *, amount=REFUND, **over) -> dict:
        """What GET answers about o's payment (Q92-G5), for the same (order, ref, status) lists as monitor()."""
        return razorpay_objects(o.pid, o.session, [(r, {"succeeded": "processed"}.get(s, s), amount) for _, r, s in
                                                   refunds],
                                [(r, s, PAID, PAID if s == "lost" else 0) for _, r, s in disputes], **over)

    def recover(self, o) -> tuple:
        code, printed = rz_recovery.recover_cli(self.client, o.order_id, [o.order_id])
        return code, printed[-1]["result"], printed[-1].get("refusal") or printed[-1].get("reason")

    def resent(self, delivery):
        """The same body under another event id header: the signed body alone must be enough to know it."""
        return "authtest-q92-" + secrets.token_hex(8), delivery[1]

    def refunded_at_the_provider(self, o) -> None:
        """GET /payments/{id} of a partly refunded payment: still 'captured', with amount_refunded."""
        fake, evidence = self.client.fake, self.client.fake.evidence

        async def with_refund(account, path):
            data, sha, rid = await evidence(account, path)
            return (data | {"amount_refunded": REFUND, "refund_status": "partial"} if path.startswith("/payments/")
                    else data), sha, rid
        fake.evidence = with_refund


class Stripe:
    name = "stripe"

    def __init__(self, request):
        self.client = request.getfixturevalue("sapp")

    def order(self) -> SimpleNamespace:
        out, did, api, pi = w8._recovery_world(self.client, "authtest-q92-" + secrets.token_hex(4))
        with db() as conn:
            sid = conn.execute("SELECT streamer_id::text FROM public.donations WHERE id = %s", (did,)).fetchone()[0]
        return SimpleNamespace(sid=sid, order_id=out["order_id"], session=st.state(out["order_id"])[5], pid=pi, did=did,
                               api=api, held=PAID)

    @staticmethod
    def _event(kind: str, obj: dict) -> tuple[str, bytes]:
        event_id = st.STRIPE_TEST_EVENT_PREFIX + secrets.token_hex(8)
        return event_id, stripe_raw(stripe_event(kind, obj, id=event_id, created=int(time.time())))

    def capture(self, o):
        event_id = st.STRIPE_TEST_EVENT_PREFIX + secrets.token_hex(8)
        return event_id, st.event(o.session, o.order_id, PAID, intent=o.pid, event_id=event_id)

    def refund(self, o, ref: str, amount: int = REFUND, status: str = "processed", total: int | None = None):
        return self._event("refund.failed" if status == "failed" else "refund.updated", st_reversals.refund(
            o.pid, ref, {"processed": "succeeded"}.get(status, status), amount))

    def dispute(self, o, ref: str, status: str = "lost", bt=None):
        return self._event("charge.dispute.created" if status == "open" else "charge.dispute.closed",
                           st_reversals.dispute(o.pid, ref, {"open": "needs_response"}.get(status, status), bt=bt))

    def ref(self, kind: str) -> str:
        return st_reversals.ref({"refund": "re_", "dispute": "du_"}[kind])

    def deliver(self, delivery):
        return st.post(self.client, delivery[1], st.header(self.client.secret, delivery[1]))

    def monitor(self, *orders, refunds=(), disputes=()) -> dict:
        """The scheduled monitor: Stripe lists the paid sessions, and the (order, ref, status) refunds and disputes."""
        api, at = w8.FakeStripe(), int(time.time()) - 1800
        api.sessions = [w8._session(o.session, o.pid, at, order_id=o.order_id) for o in orders]
        api.refunds = [w8._refund_obj(o.pid, r, at, amount=REFUND, status=s) for o, r, s in refunds]
        api.disputes = [w8._object("21-charge.dispute.created-needs_response.json", id=r, payment_intent=o.pid,
                                   created=at, amount=PAID, currency="inr", status=s) for o, r, s in disputes]
        return w8._run(api)

    def objects(self, o, refunds=(), disputes=(), *, amount=REFUND, **over) -> dict:
        return stripe_objects(o.pid, o.session, [(r, s, amount) for _, r, s in refunds],
                              [(r, s, PAID, True) for _, r, s in disputes], **over)

    def recover(self, o) -> tuple:
        code, result = w8._recover(o.api, o.order_id)
        return code, result["result"], result.get("refusal") or result.get("reason")

    def resent(self, delivery):
        """Stripe's event id is part of the signed body; only the signature's time is new."""
        return delivery

    def refunded_at_the_provider(self, o) -> None:
        charge = next(c for path, c in o.api.objects.items() if path.startswith("/charges/"))
        charge["amount_refunded"] = REFUND


@pytest.fixture(params=[Razorpay, Stripe], ids=["razorpay", "stripe"])
def provider(request, monkeypatch):
    """The real app behind one provider's route. A failed delivery is an HTTP answer, as the provider sees it, and
    `failures` holds the name of every error the payment repository raised."""
    return ready(request.param(request), monkeypatch)


@pytest.fixture
def razorpay_only(request, monkeypatch):
    return ready(Razorpay(request), monkeypatch)


@pytest.fixture
def stripe_only(request, monkeypatch):
    return ready(Stripe(request), monkeypatch)


@pytest.fixture
def owner(request, policy, monkeypatch):  # noqa: F811
    """owner(p): the recorded owner account at an application with the step-up verifier, made after p's settings."""
    def make(p) -> Owner:
        api_ = request.getfixturevalue("api")
        session = _admin_session(api_, "authtest-lost-reversal")
        policy(session[3])
        return Owner(api_, session, monkeypatch)
    return make


def ready(p, monkeypatch):
    p.repo, p.failures = p.client.app_state.payments.repo, []
    p.repo.accounting = True  # injected: the setting itself refuses to be enabled
    monkeypatch.setattr(p.client._transport, "raise_server_exceptions", False)
    for name in ("signers", "stripe_signers", "_receive"):
        monkeypatch.setattr(p.repo, name, _noting(p.failures, getattr(p.repo, name)))
    return p


def _noting(failures: list, call):
    async def noting(*args):
        try:
            return await call(*args)
        except Exception as exc:
            failures.append(type(exc).__name__)
            raise
    return noting


# ── the lock ───────────────────────────────────────────────────────────────────────────────────────────────────────

SLOTS = Settings().db_pool_payments or Settings().db_pool_general  # gate P-12: connections webhooks share per process


@contextmanager
def locked(table: str = EVENTS):
    with fixture_db() as conn, conn.transaction():
        conn.execute(f"LOCK TABLE public.{table} IN ACCESS EXCLUSIVE MODE")
        yield


def waiting(n: int) -> None:
    """Until n backends wait for a lock (pg_locks shows every role's)."""
    with db() as conn:
        for _ in range(200):
            if conn.execute("SELECT count(DISTINCT pid) FROM pg_locks WHERE NOT granted").fetchone()[0] >= n:
                return
            time.sleep(0.05)
    raise AssertionError(f"fewer than {n} deliveries reached the lock")


def lose(p, delivery, table: str = EVENTS) -> None:
    """One delivery that fails on the lock. The statement timeout is 1 s here, only to keep the suite quick: the test
    below meets the role's real one."""
    connect = p.repo._conn

    @asynccontextmanager
    async def impatient():
        async with connect() as conn:
            await conn.execute("SET statement_timeout = '1s'")
            await conn.commit()
            try:
                yield conn
            finally:
                await conn.execute("RESET statement_timeout")
                await conn.commit()

    p.failures.clear()
    p.repo._conn = impatient
    try:
        with locked(table):
            answer = p.deliver(delivery)
    finally:
        p.repo._conn = connect
    assert answer.status_code == 500 and p.failures == ["QueryCanceled"]


def redeliver(p, delivery, expected: str) -> None:
    answer = p.deliver(delivery)
    assert (answer.status_code, answer.json()) == (200, {"status": expected})


# ── what is stored ─────────────────────────────────────────────────────────────────────────────────────────────────

def world(*orders) -> tuple:
    """Every row a delivery can write: whole-table counts, the donations, the donor totals and the payment alerts."""
    with fixture_db() as conn:
        counts = {t: conn.execute(f"SELECT count(*) FROM public.{t}").fetchone()[0] for t in WATCHED}
        alerts = conn.execute("SELECT count(*) FROM public.system_alerts WHERE source LIKE 'payment%'").fetchone()[0]
        rows = conn.execute("SELECT to_jsonb(d) FROM public.donations d WHERE id = ANY (%s::uuid[]) ORDER BY id",
                            ([o.did for o in orders],)).fetchall()
    return counts, alerts, rows, [rz.totals(o.sid) for o in orders]


def post_twice(p, *orders) -> None:
    """The ledger poster as deployed: the second pass finds nothing to do and changes no entry."""
    if p.name == "stripe":
        with switched_on():
            _pass(True)
            before = [_entries(o.did) for o in orders]
            again = _pass(True)
    else:
        _pass(False)
        before = [_entries(o.did) for o in orders]
        again = _pass(False)
    assert {step: r["posted"] for step, r in again.items()} == dict.fromkeys(again, 0)
    assert [_entries(o.did) for o in orders] == before
    report = _check()
    assert report["ok"], report


def in_ledger(o) -> int:
    """The donation's gross in the ledger, net of reversals (paise)."""
    sums = _sums(o.did)
    return (sums.get(("gross_recognized", "gross"), (0, 0))[0] - sums.get(("component_reversal", "gross"), (0, 0))[0])


def recognized_once(o) -> None:
    """One completion, one credit, and exactly one set of recognition entries with the right amounts."""
    with fixture_db() as conn:
        assert conn.execute("SELECT payment_status, provider_payment_id FROM public.donations WHERE id = %s",
                            (o.did,)).fetchone() == ("success", o.pid)
        assert conn.execute("SELECT count(*) FROM public.realtime_outbox WHERE subject_id = %s AND event = "
                            "'new-donation'", (o.did,)).fetchone()[0] == 1
        assert dict(conn.execute("SELECT kind, count(*) FROM public.jobs WHERE dedupe_key = %s GROUP BY kind",
                                 (o.did,)).fetchall()) == {"donation_audio": 1, "moderator_notify": 1}
    if in_ledger(o):  # a fully reversed donation no longer counts for the donor
        assert [t[2] for t in rz.totals(o.sid)] == [1]
    kinds = Counter(e[0] for e in _entries(o.did))
    kinds.pop("component_reversal", None)
    assert kinds == FOUR
    sums = _sums(o.did)
    assert sums[("gross_recognized", "gross")] == (PAID, PAID)
    assert sums[("creator_entitlement", "creator")] == (8900, 8900)  # the platform fee is 11 %
    assert sums[("platform_allocation", "platform")] == (1100, 1100)
    _assert_mirrors_pay15(o.did)


def alerts_for(*refs: str) -> list[str]:
    """The kinds of every alert that names one of these provider ids."""
    with fixture_db() as conn:
        return [r[0] for r in conn.execute(
            "SELECT context ->> 'kind' FROM public.system_alerts WHERE EXISTS (SELECT 1 FROM jsonb_each_text(context) "
            "WHERE value = ANY (%s)) ORDER BY id", (list(refs),)).fetchall()]


def reasons(o) -> list[str]:
    return [b[0] for b in _blocks(o.did)]


def paid(p) -> SimpleNamespace:
    """A donation completed by its webhook and posted to the ledger."""
    o = p.order()
    redeliver(p, p.capture(o), "completed")
    post_twice(p, o)
    recognized_once(o)
    return o


def lost_event(p, o, kind: str, ref: str):
    """A refund or a lost dispute, and what the provider holds afterwards."""
    o.held = PAID - REFUND if kind == "refund" else 0
    return p.refund(o, ref) if kind == "refund" else p.dispute(o, ref)


def corrected(p, o, kind: str) -> None:
    """After the evidence arrived: the ledger equals the provider, or (a Stripe lost dispute, by the owner's decision of
    2026-12-04) the loss is held for the owner and the donation cannot be paid out."""
    post_twice(p, o)
    recognized_once(o)
    if (p.name, kind) == ("stripe", "dispute"):
        assert in_ledger(o) == PAID and "accounting_hold" in reasons(o)
    else:
        assert in_ledger(o) == o.held


# ── 1. a delivery that fails writes nothing ────────────────────────────────────────────────────────────────────────

def test_deliveries_stuck_on_the_locked_table_fail_with_500_and_write_nothing(provider):
    """The role's real 15 s statement timeout, and the second way to fail: every connection of the payments pool waits
    on the lock, so the other deliveries get none. Then the lock goes and the same five events are each processed
    once."""
    p = provider
    with db() as conn:
        assert conn.execute("SHOW statement_timeout").fetchone()[0] == "15s"
    refunded, disputed, *pending = paid(p), paid(p), p.order(), p.order(), p.order()
    orders = (refunded, disputed, *pending)
    deliveries = [lost_event(p, refunded, "refund", p.ref("refund")),
                  lost_event(p, disputed, "dispute", p.ref("dispute")), *(p.capture(o) for o in pending)]
    before = world(*orders)
    with locked(), ThreadPoolExecutor(5) as pool:
        answers = [pool.submit(p.deliver, d) for d in deliveries[:SLOTS]]
        waiting(SLOTS)
        answers += [pool.submit(p.deliver, d) for d in deliveries[SLOTS:]]
        assert [a.result(60).status_code for a in answers] == [500] * 5
    assert Counter(p.failures) == {"QueryCanceled": SLOTS, "PoolTimeout": 5 - SLOTS}
    assert world(*orders) == before
    for d, status in zip(deliveries, ["integrity_recorded"] * 2 + ["completed"] * 3):
        redeliver(p, d, status)
    post_twice(p, *orders)
    for o in pending:
        recognized_once(o)
        assert in_ledger(o) == PAID
    corrected(p, refunded, "refund")
    corrected(p, disputed, "dispute")


@pytest.mark.parametrize("kind, table", [("capture", "realtime_outbox"), ("refund", "donation_reversals"),
                                         ("dispute", "donation_reversals")])
def test_a_failure_after_the_event_row_was_written_takes_that_row_back(provider, kind, table):
    """The harder half of "no partial row": the event and the donation or evidence are already written when a later
    step of the same transaction meets a lock."""
    p = provider
    o = p.order() if kind == "capture" else paid(p)
    delivery = p.capture(o) if kind == "capture" else lost_event(p, o, kind, p.ref(kind))
    before = world(o)
    lose(p, delivery, table)
    assert world(o) == before
    redeliver(p, delivery, "completed" if kind == "capture" else "integrity_recorded")
    corrected(p, o, kind)


# ── 2. and 3. redeliveries ─────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("kind", ["capture", "refund", "dispute"])
def test_an_event_lost_on_the_lock_is_processed_as_new_when_redelivered_and_only_once(provider, kind):
    p = provider
    o = p.order() if kind == "capture" else paid(p)
    delivery = p.capture(o) if kind == "capture" else lost_event(p, o, kind, p.ref(kind))
    before = world(o)
    lose(p, delivery)
    lose(p, delivery)  # the provider's first retry comes too early
    assert world(o) == before
    redeliver(p, delivery, "completed" if kind == "capture" else "integrity_recorded")
    corrected(p, o, kind)
    after = world(o)
    redeliver(p, delivery, "duplicate")
    post_twice(p, o)
    assert world(o) == after


@pytest.mark.parametrize("kind", ["capture", "refund", "dispute"])
def test_a_committed_delivery_the_provider_saw_fail_is_a_duplicate_when_redelivered(provider, kind, monkeypatch):
    """The transaction commits, then the answer is lost."""
    p = provider
    o = p.order() if kind == "capture" else paid(p)
    delivery = p.capture(o) if kind == "capture" else lost_event(p, o, kind, p.ref(kind))
    receive = p.repo._receive

    async def committed_but_unanswered(*args):
        await receive(*args)
        raise ConnectionResetError

    with monkeypatch.context() as patch:
        patch.setattr(p.repo, "_receive", committed_but_unanswered)
        assert p.deliver(delivery).status_code == 500
    after = world(o)
    redeliver(p, delivery, "duplicate")
    redeliver(p, delivery, "duplicate")
    assert world(o) == after
    corrected(p, o, kind)


@pytest.mark.parametrize("kind", ["capture", "refund", "dispute"])
def test_redeliveries_at_the_same_time_are_processed_once(provider, kind):
    """Four deliveries of one event race when the lock goes: as many as the payments pool has connections wait on the
    lock together, the others for a connection."""
    p = provider
    o = p.order() if kind == "capture" else paid(p)
    delivery = p.capture(o) if kind == "capture" else lost_event(p, o, kind, p.ref(kind))
    with ThreadPoolExecutor(4) as pool:
        with locked():
            answers = [pool.submit(p.deliver, delivery) for _ in range(4)]
            waiting(min(4, SLOTS))
        answers = [a.result(60) for a in answers]
    assert [a.status_code for a in answers] == [200] * 4
    assert Counter(a.json()["status"] for a in answers) == {
        "completed" if kind == "capture" else "integrity_recorded": 1, "duplicate": 3}
    corrected(p, o, kind)


# ── 4. a payment whose webhook never comes again ───────────────────────────────────────────────────────────────────

def test_a_capture_that_is_never_redelivered_is_alerted_once_recovered_and_a_late_delivery_adds_nothing(provider):
    p = provider
    o = p.order()
    delivery = p.capture(o)
    lose(p, delivery)
    post_twice(p, o)
    assert _entries(o.did) == []
    for _ in range(2):
        assert p.monitor(o)["error"] is None
    assert alerts_for(o.pid) == ["payment_capture_unfinalized"]
    with db() as conn:  # the monitor only reports
        assert conn.execute("SELECT payment_status FROM public.donations WHERE id = %s", (o.did,)).fetchone() == (
            "pending",)
    assert p.recover(o) == (0, "recovered", None)
    post_twice(p, o)
    recognized_once(o)
    entries, totals = _entries(o.did), rz.totals(o.sid)
    assert p.recover(o) == (2, "stopped", "payment_status_success")  # the operator runs it again
    post_twice(p, o)
    assert (_entries(o.did), rz.totals(o.sid)) == (entries, totals)
    redeliver(p, delivery, "already_paid")
    redeliver(p, delivery, "duplicate")
    post_twice(p, o)
    recognized_once(o)
    assert (_entries(o.did), rz.totals(o.sid)) == (entries, totals) and in_ledger(o) == PAID
    assert p.monitor(o)["error"] is None
    assert alerts_for(o.pid).count("payment_capture_unfinalized") == 1


# ── 5. a refund or a dispute whose webhook never comes again ───────────────────────────────────────────────────────

@pytest.mark.parametrize("kind", ["refund", "dispute"])
def test_a_refund_or_dispute_that_is_never_redelivered_is_found(provider, kind):
    """The reconciler lists it, blocks the payout at once and alerts at its next run (Q92-G4, closed for Razorpay by
    0132). Only the event itself corrects the ledger, so the test ends with the operator's resend."""
    p = provider
    o, ref = paid(p), p.ref(kind)
    delivery = lost_event(p, o, kind, ref)
    lose(p, delivery)
    listed = {kind + "s": [(o, ref, "succeeded" if kind == "refund" else "lost")]}
    for seen_alerts in ([], ["stripe_reconciliation_unmatched"]):
        summary = p.monitor(o, **listed)
        assert not (summary["error"] or summary.get("reversal_error") or summary.get("reconciler_error"))
        assert reasons(o) == ["reconciler_unmatched"] and alerts_for(ref, o.pid) == seen_alerts
    post_twice(p, o)  # the poster and the ledger checker are content: both mirror PAY-15, which never heard of it
    assert in_ledger(o) == PAID != o.held
    if p.name == "razorpay":
        assert reports(p, o, ref, kind) == []  # the operator's reports alone do not show it
    redeliver(p, delivery, "integrity_recorded")
    corrected(p, o, kind)
    assert "reconciler_unmatched" not in reasons(o)
    assert not p.monitor(o, **listed)["error"] and "reconciler_unmatched" not in reasons(o)
    assert alerts_for(ref, o.pid).count("stripe_reconciliation_unmatched") == 1


def reports(p, o, ref: str, kind: str) -> list[str]:
    """The operator's read-only reports and the settlement records: the names of those that show the lost event."""
    repo, shown = PaymentRepository(factory()), []
    if any(row["provider_ref"] == ref for row in asyncio.run(repo.integrity_report(None))):
        shown.append("payment-integrity-report")
    snapshots = asyncio.run(repo.refund_snapshot_report())
    if any(row["provider_payment_id"] == o.pid for row in snapshots["missing_refund_evidence"]):
        shown.append("refund_snapshots")
    if p.name == "razorpay":

        async def no_wait(_):
            return None
        report = asyncio.run(Reconciler(repo, PaymentAccounts.from_settings(Settings()), p.client.fake,
                                        sleep=no_wait).run())
        if any(row["order_id"] == o.order_id for row in report.orders):
            shown.append("payment-reconcile")
    with fixture_db() as conn:  # the provider's settlement line for it, matched with the ledger (0094)
        (cls,) = conn.execute("SELECT o_class FROM public.ledger_settlement_classify(%s, %s, %s, 'INR', %s, true)",
                              (p.name, "refund" if kind == "refund" else
                               "adjustment" if p.name == "razorpay" else "dispute", o.pid, o.held - PAID)).fetchone()
    if cls != "not_compared":
        shown.append(f"settlement:{cls}")
    return shown


def test_a_lost_razorpay_refund_is_blocked_and_alerted_when_a_later_refund_arrived(razorpay_only):
    """Razorpay's payment entity carries the total refunded, so the next refund of the same payment reveals the lost
    one in the report an operator has to run (payment-integrity-report); the monitor blocks and alerts it (Q92-G4)."""
    p = razorpay_only
    o, first, second = paid(p), p.ref("refund"), p.ref("refund")
    delivery = p.refund(o, first)
    lose(p, delivery)
    redeliver(p, p.refund(o, second, 1000, total=REFUND + 1000), "integrity_recorded")
    o.held = PAID - REFUND - 1000
    post_twice(p, o)
    assert in_ledger(o) == PAID - 1000 != o.held
    assert reports(p, o, first, "refund") == ["refund_snapshots"]
    for _ in range(2):
        assert p.monitor(o, refunds=[(o, first, "processed")])["reconciler_error"] is None
    assert reasons(o) == ["reconciler_unmatched"] and "stripe_reconciliation_unmatched" in alerts_for(first)
    redeliver(p, delivery, "integrity_recorded")
    corrected(p, o, "refund")
    assert reasons(o) == []


def test_a_razorpay_refund_that_changes_weeks_later_is_found_by_the_daily_listing(razorpay_only):
    """The lists select by creation time: a refund made 20 days ago that fails today is in no "new" listing. The daily
    listing of the last 50 days has it. A complete one is not repeated within the day; a failed one is retried."""
    p = razorpay_only
    o, ref = paid(p), p.ref("refund")
    redeliver(p, p.refund(o, ref), "integrity_recorded")
    lose(p, p.refund(o, ref, status="failed"))
    post_twice(p, o)
    listed = {"refunds": [(o, ref, "failed")], "created": 20 * 86400}
    assert p.monitor(o, **listed)["reconciler_error"] is None
    assert reasons(o) == ["reconciler_unmatched"] and [c[0] for c in p.calls if c[0] != "order"] == [
        "list", "refunds", "disputes", "refunds", "disputes"]
    assert p.monitor(o, **listed)["reconciler_error"] is None  # the next run: new ones only, and the alert
    assert [c[0] for c in p.calls if c[0] != "order"] == ["list", "refunds", "disputes"]
    assert reasons(o) == ["reconciler_unmatched"]
    assert alerts_for(ref, o.pid).count("stripe_reconciliation_unmatched") == 1


def test_a_signed_event_newer_than_the_daily_listing_ends_a_finding_and_a_late_older_one_does_not(razorpay_only):
    p = razorpay_only
    o, ref = paid(p), p.ref("refund")
    redeliver(p, p.refund(o, ref, status="pending"), "integrity_recorded")
    delivery = p.refund(o, ref)  # made before the listing, delivered after it
    assert p.monitor(o, refunds=[(o, ref, "failed")])["reconciler_error"] is None
    assert "reconciler_unmatched" in reasons(o)
    redeliver(p, delivery, "integrity_recorded")
    assert "reconciler_unmatched" in reasons(o)  # an older event says nothing about what Razorpay showed later
    p.at = lambda: int(time.time()) + 60
    redeliver(p, p.refund(o, ref, status="failed"), "integrity_recorded")
    redeliver(p, p.refund(o, ref), "integrity_recorded")  # processed again, after the listing
    assert "reconciler_unmatched" not in reasons(o)


@pytest.mark.parametrize("changed", [{"amount": REFUND + 1}, {"amount": REFUND - 1}, {"status": "a_new_word"}])
def test_a_razorpay_refund_agrees_only_with_the_same_amount_and_a_known_status(razorpay_only, changed):
    p = razorpay_only
    o, ref = paid(p), p.ref("refund")
    redeliver(p, p.refund(o, ref), "integrity_recorded")
    post_twice(p, o)
    assert p.monitor(o, refunds=[(o, ref, "processed")])["reconciler_error"] is None and reasons(o) == []
    p.monitor(o, refunds=[(o, ref, changed.get("status", "processed"))], amount=changed.get("amount", REFUND))
    assert reasons(o) == ["reconciler_unmatched"]
    p.monitor(o, refunds=[(o, ref, "processed")])  # Razorpay and the evidence agree again
    assert reasons(o) == []


def test_a_refund_of_a_payment_hyperchat_does_not_know_is_stored_without_an_alert_or_a_block(razorpay_only):
    """Another product may use the same Razorpay account."""
    p = razorpay_only
    o, ref = paid(p), p.ref("refund")
    stranger = SimpleNamespace(pid="pay_STRANGER" + secrets.token_hex(3))
    for _ in range(3):
        assert p.monitor(o, refunds=[(stranger, ref, "processed")])["reconciler_error"] is None
    assert alerts_for(ref, stranger.pid) == [] and reasons(o) == []
    with fixture_db() as conn:
        assert conn.execute("SELECT provider, account, mode, phase FROM public.stripe_reconciler_findings WHERE "
                            "provider_ref = %s", (ref,)).fetchall() == [("razorpay", "primary", "test", None)]


def test_catching_up_days_of_listings_with_v1_and_unknown_refunds_alerts_nothing_and_blocks_no_payout(razorpay_only):
    """S2 on Q92-G4 (questions 1 and 2): after a deployment the watermark is days behind and the account holds refunds of
    V1 payments and of payments that are not HyperChat's. Catching up, a day per run, keeps the Razorpay payout gate
    closed (reconciler_gap, a time rule) and then opens it; none of them is alerted or blocks a payout, and the owner can
    count them with one read (docs/operations/lost-payment-webhooks.md, section 3)."""
    p = razorpay_only
    o = paid(p)
    v1 = [SimpleNamespace(pid=_imported(o.sid)) for _ in range(2)]
    strangers = [SimpleNamespace(pid="pay_STRANGER" + secrets.token_hex(3)) for _ in range(2)]
    refunds = [(x, p.ref("refund"), "processed") for x in v1 + strangers]
    with fixture_db() as conn, conn.transaction():  # deployed three days after the first paid V2 donation
        conn.execute("UPDATE public.donations SET created_at = now() - interval '3 days' WHERE id = %s", (o.did,))
        conn.execute("UPDATE public.razorpay_reconciler_runs SET covered_from = least(covered_from, now() - interval "
                     "'4 days'), covered_through = least(covered_through, now() - interval '3 days'), watermark = "
                     "least(watermark, now() - interval '3 days') WHERE ok AND NOT again")

    def gate() -> list:
        with db("hyperchat_readonly") as conn:
            return conn.execute("SELECT reasons FROM public.payment_payout_gate() WHERE provider = 'razorpay'"
                                ).fetchone()[0]
    try:
        assert "reconciler_gap" in gate()
        for _ in range(3 + 2):  # three days behind, a day per run, and two to spare: never waits for the CI timeout
            for created in (2 * 86400 + 600, 86400 + 600, 600):  # the same refunds, created on each of those days
                assert p.monitor(o, refunds=refunds, created=created)["reconciler_error"] is None
            if "reconciler_gap" not in gate():
                break
        assert "reconciler_gap" not in gate(), "the watermark did not catch up a day per run"
        refs = [r for _, r, _ in refunds]
        assert alerts_for(*refs, *(x.pid for x in v1 + strangers)) == [] and reasons(o) == []
        with fixture_db() as conn:
            v1_dids = [r[0] for r in conn.execute("SELECT id::text FROM public.donations WHERE provider_payment_id = "
                                                  "ANY (%s)", ([x.pid for x in v1],)).fetchall()]
            (stored,) = conn.execute(NOT_V2_FINDINGS + " AND f.provider_ref = ANY (%s)", (refs,)).fetchone()
        assert len(v1_dids) == 2 and all(_blocks(d) == [] for d in v1_dids)
        assert stored == len(refunds)
    finally:
        with fixture_db() as conn:
            conn.execute("UPDATE public.donations SET created_at = now() WHERE id = %s", (o.did,))


# The owner's count of Razorpay findings that belong to no paid V2 donation (V1 or another product); the same query as in
# docs/operations/lost-payment-webhooks.md
NOT_V2_FINDINGS = ("SELECT count(*) FROM public.stripe_reconciler_findings f WHERE f.provider = 'razorpay' AND NOT "
                   "EXISTS (SELECT 1 FROM public.donations d WHERE d.provider_payment_id = f.provider_payment_id AND "
                   "d.legacy_source_table IS NULL AND d.payment_account IS NOT NULL AND d.provider_order_id IS NOT NULL)")


def _imported(sid: str) -> str:
    """A paid V1 donation as the cutover ETL loads it; its Razorpay payment id."""
    return _v1_paid(sid, provenance="imported")[1]


@pytest.mark.parametrize("kind", ["refunds", "disputes"])
def test_a_failed_razorpay_listing_closes_the_payout_gate_but_never_checkout(razorpay_only, kind):
    p = razorpay_only
    o = paid(p)

    def gate() -> list:
        with db("hyperchat_readonly") as conn:
            return conn.execute("SELECT reasons FROM public.payment_payout_gate() WHERE provider = 'razorpay'"
                                ).fetchone()[0]

    def checkout_problems() -> list:
        with fixture_db() as conn:
            return conn.execute("SELECT public.payment_launch_readiness() -> 'problems'").fetchone()[0]
    assert p.monitor(o)["reconciler_error"] is None and "reconciler_gap" not in gate()
    before = checkout_problems()
    for column, age in (("NOT again", "31 minutes"), ("again", "49 hours")):
        with fixture_db() as conn, conn.transaction():  # time passes: the donation and the last complete listing age
            conn.execute("UPDATE public.donations SET created_at = now() - interval '3 days' WHERE id = %s", (o.did,))
            conn.execute("UPDATE public.razorpay_reconciler_runs SET watermark = watermark - %s::interval, "
                         "covered_from = covered_from - %s::interval, covered_through = covered_through - %s::interval, "
                         f"finished_at = finished_at - %s::interval WHERE ok AND {column}", (age,) * 4)
        summary = p.monitor(o, fail=kind)
        assert summary["error"] is None and summary["reconciler_error"] == "reconciler_page_cap"
        assert "reconciler_gap" in gate() and checkout_problems() == before
        assert p.monitor(o)["reconciler_error"] is None and "reconciler_gap" not in gate()
    with fixture_db() as conn:  # one alert per hour and reason, whatever the number of failed runs
        assert conn.execute("SELECT count(*) FROM public.system_alerts WHERE message = 'reconciler_page_cap' AND "
                            "created_at > now() - interval '1 hour'").fetchone()[0] == 1
        conn.execute("UPDATE public.donations SET created_at = now() WHERE id = %s", (o.did,))


def test_the_monitors_role_records_listings_only_through_its_function(razorpay_only):
    with monitors.as_role("hyperchat_paymonitor") as conn:
        for sql in ("SELECT * FROM public.razorpay_reconciler_runs",
                    "INSERT INTO public.razorpay_reconciler_runs (ok, error, listed) VALUES (false, 'x', 0)",
                    "DELETE FROM public.stripe_reconciler_findings"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)
        for items in ('{}', '[{"kind": "refund"}]', '[{"kind": "refund", "provider_ref": "re_X", "payment_id": "pay_X", '
                      '"status": "processed", "amount": 1, "currency": "INR", "account": "primary", "mode": "test"}]'):
            with pytest.raises(psycopg.errors.InvalidParameterValue):
                conn.execute("SELECT public.payment_razorpay_reconciler_record(%s, NULL, NULL, NULL)", (items,))
        with pytest.raises(psycopg.errors.InvalidParameterValue):  # a new listing that covers nothing
            conn.execute("SELECT public.payment_razorpay_reconciler_record('[]', now(), now(), NULL)")


@pytest.mark.parametrize("kind", ["refund", "dispute"])
def test_a_final_status_that_never_arrives_keeps_the_payout_blocked(provider, kind):
    """The first event (a pending refund, an open dispute) arrived; the one that says the money left did not. The
    ledger is late, but the open evidence itself blocks the payout."""
    p = provider
    o, ref = paid(p), p.ref(kind)
    opening = p.refund(o, ref, status="pending") if kind == "refund" else p.dispute(o, ref, "open")
    redeliver(p, opening, "integrity_recorded")
    delivery = lost_event(p, o, kind, ref)
    lose(p, delivery)
    listed = {kind + "s": [(o, ref, "succeeded" if kind == "refund" else "lost")]}
    for _ in range(2):
        summary = p.monitor(o, **listed)
        assert not (summary["error"] or summary.get("reconciler_error"))
    post_twice(p, o)
    opening_block = {"refund": "refund_pending", "dispute": "chargeback_open"}[kind]
    # Q92-G6, G4: the provider lists a final state the evidence has not reached: a finding, blocked and alerted
    assert in_ledger(o) == PAID and sorted(reasons(o)) == sorted([opening_block, "reconciler_unmatched"])
    assert alerts_for(ref, o.pid).count("stripe_reconciliation_unmatched") == 1
    redeliver(p, delivery, "integrity_recorded")
    corrected(p, o, kind)
    assert "reconciler_unmatched" not in reasons(o)  # the signed final state reached the listed one


def test_a_stripe_refund_that_failed_after_it_succeeded_is_found_when_that_event_is_lost(stripe_only):
    """The other direction: the money came back, the creator's share did not."""
    p = stripe_only
    o, ref = paid(p), p.ref("refund")
    redeliver(p, p.refund(o, ref), "integrity_recorded")
    delivery = p.refund(o, ref, status="failed")
    lose(p, delivery)
    for _ in range(2):
        assert p.monitor(o, refunds=[(o, ref, "failed")])["error"] is None
    post_twice(p, o)
    assert in_ledger(o) == PAID - REFUND != o.held
    # Q92-G6 (closed by 0128): the listed status is compared with the current evidence, not only the id and amount
    assert reasons(o) == ["reconciler_unmatched"]
    assert [a for a in alerts_for(ref, o.pid) if a != "payment_refund_succeeded"] == ["stripe_reconciliation_unmatched"]
    redeliver(p, delivery, "integrity_recorded")
    corrected(p, o, "refund")
    assert "reconciler_unmatched" not in reasons(o)
    for _ in range(2):  # the provider and the evidence agree now: no new finding, no new alert
        assert p.monitor(o, refunds=[(o, ref, "failed")])["error"] is None
    assert "reconciler_unmatched" not in reasons(o)
    assert alerts_for(ref, o.pid).count("stripe_reconciliation_unmatched") == 1


def test_the_owners_release_of_a_stripe_finding_does_not_hide_an_unrecorded_refund(stripe_only):
    """stripe_reconciler_resolutions ends no finding that Stripe's latest listing still shows (Q92-G5, 0132): the money
    has moved, and only evidence may say so."""
    p = stripe_only
    o, ref = paid(p), p.ref("refund")
    lose(p, lost_event(p, o, "refund", ref))
    p.monitor(o, refunds=[(o, ref, "succeeded")])
    assert reasons(o) == ["reconciler_unmatched"]
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.stripe_reconciler_resolutions (finding_id, reason) SELECT id, 'authtest: the "
                     "event can no longer be resent' FROM public.stripe_reconciler_findings WHERE provider_ref = %s",
                     (ref,))
        with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():  # once per finding
            conn.execute("INSERT INTO public.stripe_reconciler_resolutions (finding_id, reason) SELECT id, 'authtest: "
                         "the same release again' FROM public.stripe_reconciler_findings WHERE provider_ref = %s",
                         (ref,))
    post_twice(p, o)
    assert in_ledger(o) == PAID != o.held and reasons(o) == ["reconciler_unmatched"]


@pytest.mark.parametrize("kind", ["refund", "dispute"])
def test_a_refund_or_dispute_whose_event_cannot_be_resent_can_be_recorded(provider, kind, owner):
    """Q92-G5 (0132): the owner reviews what the provider shows, approves exactly that with a passkey, and the ledger
    follows as if the event had come. The event, delivered after all, changes nothing."""
    p = provider
    o, ref = paid(p), p.ref(kind)
    delivery = lost_event(p, o, kind, ref)
    lose(p, delivery)
    assert p.recover(o) == (2, "stopped", "payment_status_success")
    listed = {kind + "s": [(o, ref, "succeeded" if kind == "refund" else "lost")]}
    p.monitor(o, **listed)
    assert reasons(o) == ["reconciler_unmatched"]
    me = owner(p)
    me.provider.objects = p.objects(o, **listed)
    r = me.record(o.did)
    assert (r.status_code, r.json()["recorded"]) == (200, 1), r.text
    corrected(p, o, kind)
    assert "reconciler_unmatched" not in reasons(o)
    entries = _entries(o.did)
    redeliver(p, delivery, "integrity_recorded")
    corrected(p, o, kind)
    assert not p.monitor(o, **listed)["error"] and "reconciler_unmatched" not in reasons(o)
    assert _entries(o.did) == entries


@pytest.mark.parametrize("signed", [PAID // 2, None], ids=["another", "none"])
def test_a_lost_dispute_whose_signed_deduction_is_not_the_providers_blocks_and_can_be_recorded(razorpay_only, owner, signed):
    """S2's F1: the signed event says another deduction than Razorpay now shows, or none. The ledger took too little from
    the creator, or nothing: the payout is blocked, it is alerted, and the owner's record puts it right."""
    p = razorpay_only
    o, ref = paid(p), p.ref("dispute")
    redeliver(p, p.dispute(o, ref, deducted=signed), "integrity_recorded")
    post_twice(p, o)
    assert in_ledger(o) == PAID - (signed or 0) and "reconciler_unmatched" not in reasons(o)
    listed = {"disputes": [(o, ref, "lost")]}  # Razorpay: all of it was deducted
    for _ in range(2):
        assert p.monitor(o, **listed)["reconciler_error"] is None
    assert "reconciler_unmatched" in reasons(o) and all("reconciler_unmatched" in seen for seen in owner_sees(o))
    assert alerts_for(ref, o.pid).count("stripe_reconciliation_unmatched") == 1
    me = owner(p)
    me.provider.objects = p.objects(o, **listed)
    assert [i["standing"] for i in me.review(o.did).json()["evidence"]["items"]] == ["to_record"]
    r = me.record(o.did)
    assert (r.status_code, r.json()["recorded"]) == (200, 1), r.text
    o.held = 0
    corrected(p, o, "dispute")
    assert not {"reconciler_unmatched", "accounting_hold"} & set(reasons(o))
    assert p.monitor(o, **listed)["reconciler_error"] is None and "reconciler_unmatched" not in reasons(o)


def owner_sees(o) -> tuple[set, set]:
    """The reasons where the owner looks: the payout build's predicate and the admin ledger summary."""
    root = make_user(f"lr-f1-root-{secrets.token_hex(4)}{DOMAIN}", role="admin")
    with fixture_db() as conn:
        in_force = {r[0] for r in conn.execute("SELECT reason FROM public.payout_blocks_in_force(%s, now()) WHERE "
                                               "donation_id = %s", (o.sid, o.did)).fetchall()}
        (summary,) = conn.execute("SELECT o_data FROM public.ledger_admin_summary(%s, %s)", (root, o.sid)).fetchone()
    return in_force, {b["reason"] for b in summary["payout_blocks"]}


def test_a_stripe_dispute_whose_signed_withdrawal_is_missing_is_found_and_an_unknown_listing_says_nothing(stripe_only):
    p = stripe_only
    o, ref = paid(p), p.ref("dispute")
    redeliver(p, p.dispute(o, ref, bt=[]), "integrity_recorded")  # signed: nothing withdrawn
    p.monitor(o, disputes=[(o, ref, "lost")])  # Stripe: withdrawn
    assert "reconciler_unmatched" in reasons(o)  # blocked at once
    assert alerts_for(ref, o.pid).count("stripe_reconciliation_unmatched") == 0
    p.monitor(o, disputes=[(o, ref, "lost")])  # alerted at the next run, if it still stands
    assert alerts_for(ref, o.pid).count("stripe_reconciliation_unmatched") == 1
    with fixture_db() as conn:  # as last listed before 0132, whose rows have no deduction
        conn.execute("UPDATE public.stripe_reconciler_last_seen SET deducted = NULL WHERE provider_ref = %s", (ref,))
    assert "reconciler_unmatched" not in reasons(o) and "accounting_hold" in reasons(o)
    # S2: the same finding standing again only because of the deduction is not alerted twice, so it must show where
    # the owner looks
    p.monitor(o, disputes=[(o, ref, "lost")])
    assert "reconciler_unmatched" in reasons(o)
    assert alerts_for(ref, o.pid).count("stripe_reconciliation_unmatched") == 1
    assert all("reconciler_unmatched" in seen for seen in owner_sees(o))


# ── the operator procedure (docs/operations/lost-payment-webhooks.md) ─────────────────────────────────────────────

@pytest.mark.parametrize("first", ["recovery", "webhook"])
def test_the_recovery_command_racing_a_late_redelivery_completes_the_payment_once(provider, first):
    """Both are inside their transactions at the same time; whoever is second finds the donation paid."""
    p = provider
    o = p.order()
    delivery = p.capture(o)
    lose(p, delivery)
    with ThreadPoolExecutor(2) as pool:
        with locked(EVENTS if first == "recovery" else "realtime_outbox"):
            started = [pool.submit(p.recover, o) if first == "recovery" else pool.submit(p.deliver, delivery)]
            waiting(1)
            started.append(pool.submit(p.deliver, delivery) if first == "recovery" else pool.submit(p.recover, o))
            waiting(2)
        results = [s.result(60) for s in started]
    recovery, answer = results if first == "recovery" else results[::-1]
    assert answer.status_code == 200
    assert (recovery, answer.json()["status"]) == (((0, "recovered", None), "already_paid") if first == "recovery"
                                                   else ((0, "already_paid", None), "completed"))
    post_twice(p, o)
    recognized_once(o)
    assert in_ledger(o) == PAID


@pytest.mark.parametrize("kind", ["capture", "refund", "dispute"])
def test_an_operators_resend_done_twice_and_racing_a_late_retry_counts_once(provider, kind):
    p = provider
    o = p.order() if kind == "capture" else paid(p)
    delivery = p.capture(o) if kind == "capture" else lost_event(p, o, kind, p.ref(kind))
    lose(p, delivery)
    with ThreadPoolExecutor(2) as pool:
        with locked():
            racing = [pool.submit(p.deliver, d) for d in (delivery, p.resent(delivery))]
            waiting(2)
        racing = [r.result(60) for r in racing]
    assert sorted(r.json()["status"] for r in racing) == sorted([
        "duplicate", "completed" if kind == "capture" else "integrity_recorded"])
    redeliver(p, p.resent(delivery), "duplicate")
    corrected(p, o, kind)


@pytest.mark.parametrize("kind", ["refund", "dispute"])
def test_the_opening_event_resent_after_the_final_one_changes_no_entry(provider, kind):
    """An operator resends every failed event of a refund or dispute, in any order."""
    p = provider
    o, ref = paid(p), p.ref(kind)
    opening = p.refund(o, ref, status="pending") if kind == "refund" else p.dispute(o, ref, "open")
    final = lost_event(p, o, kind, ref)
    for delivery in (opening, final):
        lose(p, delivery)
    redeliver(p, final, "integrity_recorded")
    corrected(p, o, kind)
    entries = _entries(o.did)
    redeliver(p, opening, "integrity_recorded")
    corrected(p, o, kind)
    assert _entries(o.did) == entries


def test_recovery_refuses_a_payment_with_a_recorded_refund_and_the_resend_completes_it(provider):
    """The capture was lost, its refund was not: only the resend of the capture is left (OD-S08-4)."""
    p = provider
    o = p.order()
    capture = p.capture(o)
    lose(p, capture)
    assert p.deliver(lost_event(p, o, "refund", p.ref("refund"))).status_code == 200
    for _ in range(2):
        assert p.recover(o) == (1, "refused", "evidence_present")
    post_twice(p, o)
    assert _entries(o.did) == []
    redeliver(p, capture, "completed")
    corrected(p, o, "refund")


def test_recovery_of_a_payment_whose_partial_refund_was_lost_too(provider):
    """One lock can lose both events. The provider's own answer to the recovery names the refunded amount."""
    p = provider
    o = p.order()
    capture, refund = p.capture(o), lost_event(p, o, "refund", p.ref("refund"))
    for delivery in (capture, refund):
        lose(p, delivery)
    p.refunded_at_the_provider(o)
    outcome = p.recover(o)
    post_twice(p, o)
    # Q92-G3 (closed by PR 406): it never credits the full amount of a payment that was partly refunded
    assert outcome in ((1, "refused", "charge_refunded_or_disputed"), (2, "stopped", "payment_refunded"))
    assert _entries(o.did) == []
    redeliver(p, capture, "completed")
    redeliver(p, refund, "integrity_recorded")
    corrected(p, o, "refund")


# ── 6. the provider's books against the ledger ─────────────────────────────────────────────────────────────────────

def test_after_every_kind_of_loss_and_recovery_the_ledger_equals_the_provider(provider):
    p = provider
    on_time, retried, unanswered, recovered, refunded = paid(p), p.order(), p.order(), p.order(), paid(p)
    orders = (on_time, retried, unanswered, recovered, refunded)
    captures = {o.order_id: p.capture(o) for o in (retried, unanswered, recovered)}
    for delivery in captures.values():
        lose(p, delivery)
    redeliver(p, captures[retried.order_id], "completed")
    redeliver(p, captures[unanswered.order_id], "completed")
    redeliver(p, captures[unanswered.order_id], "duplicate")
    assert p.recover(recovered) == (0, "recovered", None)
    refund = lost_event(p, refunded, "refund", p.ref("refund"))
    lose(p, refund)
    redeliver(p, refund, "integrity_recorded")
    post_twice(p, *orders)
    for o in orders:
        recognized_once(o)
    assert {o.order_id: in_ledger(o) for o in orders} == {o.order_id: o.held for o in orders}
    assert sum(in_ledger(o) for o in orders) == 5 * PAID - REFUND


def test_the_database_itself_refuses_a_second_set_of_entries(provider):
    """ledger_entries_once: the guard behind every "once" above, met directly by the table's owner."""
    o = paid(provider)
    with fixture_db() as conn:
        columns = ", ".join(r[0] for r in conn.execute(
            "SELECT quote_ident(attname) FROM pg_attribute WHERE attrelid = 'public.ledger_entries'::regclass "
            "AND attnum > 0 AND NOT attisdropped AND attname <> 'id' AND attgenerated = ''").fetchall())
        with pytest.raises(psycopg.errors.UniqueViolation, match="ledger_entries_once"), conn.transaction():
            conn.execute(f"INSERT INTO public.ledger_entries ({columns}) SELECT {columns} FROM public.ledger_entries "
                         "WHERE donation_id = %s", (o.did,))
