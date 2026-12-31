"""W8 (migration 0088): the Stripe monitor and reconciler, per-provider readiness and payout gate, Stripe recovery.

Stripe is never called: a fake read-only client serves objects shaped as the W3 sandbox's genuine bodies (PR 272's
fixtures, copied unchanged into fixtures/stripe_w3_sandbox), with our ids and amounts.
"""

import asyncio
import copy
import json
import secrets
import threading
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

from app.payments.stripe import SessionState, StripeError
from app.payments.stripe_monitor import StripeMonitor, coverage_span
from tests.integration import db, fixture_db, requires_db, set_accounting
from tests.jobs.test_jobs_db import factory
from tests.payments.test_stripe_db import event, header, new_order, post, state, stripe  # noqa: F401 (fixture)
from tests.payments.test_stripe_reversals_db import charge, dispute, paid, ref, refund, sapp, send  # noqa: F401

pytestmark = [requires_db, pytest.mark.usefixtures("accounting_active", "w8_clean")]
FIXTURES = Path(__file__).with_name("fixtures") / "stripe_w3_sandbox"
NEW_KINDS = ("stripe_reconciliation_unmatched", "stripe_expiry_unsignaled")


def _object(name: str, **over) -> dict:
    o = copy.deepcopy(json.loads((FIXTURES / name).read_text(encoding="utf-8"))["data"]["object"])
    return {**o, **over}


def _wipe() -> None:
    with fixture_db() as conn, conn.transaction():
        conn.execute("DELETE FROM public.payment_monitor_runs WHERE provider = 'stripe'")
        conn.execute("DELETE FROM public.razorpay_reconciler_runs")  # Q92-G4: every test starts with no listing
        conn.execute("DELETE FROM public.stripe_reconciler_last_seen")
        conn.execute("DELETE FROM public.system_alerts WHERE context ->> 'kind' = ANY (%s) OR (context ->> 'kind' = "
                     "'payment_capture_unfinalized' AND context ->> 'provider' = 'stripe')", (list(NEW_KINDS),))
        guarded = ("payment_owner_reversal_records", "payment_full_check_marks", "stripe_reconciler_resolutions",
                   "stripe_reconciler_findings")  # the owner's records name findings: first
        for table in guarded:
            conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {table}_guard")
        conn.execute("DELETE FROM public.payment_owner_reversal_records")
        conn.execute("DELETE FROM public.payment_full_check_marks")
        conn.execute("DELETE FROM public.stripe_reconciler_resolutions")
        conn.execute("DELETE FROM public.stripe_reconciler_findings")
        for table in guarded:
            conn.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {table}_guard")


BACKDATED: list = []


@pytest.fixture
def w8_clean():
    _wipe()
    yield
    _wipe()
    with fixture_db() as conn:  # backdated rows would move every later test's coverage anchor
        for did in BACKDATED:
            conn.execute("UPDATE public.donations SET created_at = now() WHERE id = %s", (did,))
    BACKDATED.clear()


class FakeStripe:
    """The read-only Stripe API the monitor and recovery use; objects carry `created` (epoch seconds)."""

    def __init__(self):
        self.sessions, self.refunds, self.disputes, self.states, self.objects = [], [], [], {}, {}
        self.fail, self.listed = None, []

    async def list_created(self, kind, gte, lte, *, max_pages=20):
        self.listed.append((kind, gte, lte))
        if self.fail == kind:
            raise StripeError("incomplete")
        return [o for o in getattr(self, kind if kind != "checkout_sessions" else "sessions")
                if gte <= o["created"] <= lte]

    async def session_state(self, sid):
        return self.states[sid]

    async def retrieve_raw(self, path):
        body = json.dumps(self.objects[path]).encode()
        import hashlib
        return self.objects[path], hashlib.sha256(body).hexdigest()


def _monitor(client, clock=time.time) -> StripeMonitor:
    return StripeMonitor(factory("hyperchat_paymonitor"), client, clock=clock, mode="test")


def _run(client, clock=time.time) -> dict:
    return asyncio.run(_monitor(client, clock).run_once())


def _gate(provider="stripe") -> tuple:
    with db("hyperchat_readonly") as conn:
        return conn.execute("SELECT ok, reasons FROM public.payment_payout_gate() WHERE provider = %s",
                            (provider,)).fetchone()


def _coverage() -> tuple:
    with db("hyperchat_readonly") as conn:
        return conn.execute("SELECT anchor, watermark, gap FROM public.payment_stripe_coverage()").fetchone()


def _blocks(did: str) -> list:
    with db("hyperchat_readonly") as conn:
        return sorted(r[0] for r in conn.execute("SELECT reason FROM public.payment_payout_blocks WHERE donation_id "
                                                 "= %s", (did,)).fetchall())


def _alerts(kind: str) -> list:
    with fixture_db() as conn:
        return conn.execute("SELECT severity, context FROM public.system_alerts WHERE context ->> 'kind' = %s "
                            "ORDER BY created_at", (kind,)).fetchall()


def _backdate(did: str, delta: timedelta) -> None:
    BACKDATED.append(did)
    with fixture_db() as conn:  # the owner may date a row (the API cannot, 0056)
        conn.execute("UPDATE public.donations SET created_at = now() - %s WHERE id = %s", (delta, did))


def _reversal_ran() -> None:
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.payment_reversal_monitor_runs (ok) VALUES (true)")


def _session(sid: str, pi: str, created: int, *, order_id="x", status="complete", paid_="paid") -> dict:
    return _object("04-checkout.session.completed-complete.json", id=sid, payment_intent=pi, created=created,
                   client_reference_id=order_id, status=status, payment_status=paid_)


def _refund_obj(pi: str, rid: str, created: int, amount=2500, currency="inr", status="succeeded") -> dict:
    return _object("13-refund.updated-succeeded.json", id=rid, payment_intent=pi, created=created, amount=amount,
                   currency=currency, status=status)


# ── the capture monitor (T-GP-32, S08-1) ───────────────────────────────────────────────────────────────────────────

def test_w8_a_paid_session_without_its_donation_is_alerted_once_and_the_paying_intent_never(sapp):
    did, pi, _ = paid(sapp, "authtest-w8-mon")
    with db() as conn:
        session = conn.execute("SELECT provider_order_id FROM public.donations WHERE id = %s", (did,)).fetchone()[0]
    now = int(time.time())
    api = FakeStripe()
    lost, other = "cs_test_W8" + secrets.token_hex(6), "pi_TEST" + secrets.token_hex(8)
    api.sessions = [_session(session, pi, now - 3600),  # the donation's own payment: finalized
                    _session(session, other, now - 3600),  # F8: another PaymentIntent on a paid session
                    _session(lost, "pi_TEST" + secrets.token_hex(8), now - 3600)]  # no donation at all
    for _ in range(2):
        assert _run(api)["error"] is None
    got = sorted((a[1]["order_id"], a[1]["payment_id"]) for a in _alerts("payment_capture_unfinalized")
                 if a[1].get("provider") == "stripe")
    assert got == sorted([(session, other), (lost, api.sessions[2]["payment_intent"])])
    assert state(sapp_order(did))[0] == "success"  # the monitor never completes, credits or records evidence
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db("hyperchat_paymonitor") as conn:
        conn.execute("UPDATE public.donations SET payment_status = 'success' WHERE id = %s", (did,))


def test_w8_a_pending_attempt_the_listing_missed_is_asked_about_and_alerted_when_paid(sapp):
    out, session = new_order(sapp, "authtest-w8-look")
    did = state(out["order_id"])[6]
    _backdate(did, timedelta(minutes=30))
    api = FakeStripe()  # the listing shows nothing (e.g. created before the window); the session itself is paid
    pi = "pi_TEST" + secrets.token_hex(8)
    api.states[session] = SessionState(session, "complete", "paid", pi)
    summary = _run(api)
    assert summary["looked_up"] >= 1 and summary["alerted"] >= 1
    assert [a[1]["payment_id"] for a in _alerts("payment_capture_unfinalized")
            if a[1].get("order_id") == session] == [pi]


def sapp_order(did: str) -> str:
    with db() as conn:
        return conn.execute("SELECT order_id FROM public.donations WHERE id = %s", (did,)).fetchone()[0]


def test_w8_an_incomplete_listing_is_a_failed_run_that_moves_no_watermark(sapp):
    paid(sapp, "authtest-w8-inc")
    api = FakeStripe()
    assert _run(api)["error"] is None
    before = _coverage()
    api.fail = "refunds"
    out = _run(api)
    assert out["error"] == "stripe_incomplete" and _coverage()[1] == before[1]
    with fixture_db() as conn:
        assert conn.execute("SELECT ok, covered_from, watermark FROM public.payment_monitor_runs WHERE provider = "
                            "'stripe' ORDER BY id DESC LIMIT 1").fetchone() == (False, None, None)
    assert "monitor_stale" in _gate()[1]


# ── coverage and the gate (D2) ─────────────────────────────────────────────────────────────────────────────────

def test_w8_a_five_day_outage_keeps_the_gate_closed_until_coverage_catches_up_and_finds_the_day_one_refund(sapp):
    did, pi, _ = paid(sapp, "authtest-w8-outage")
    _backdate(did, timedelta(days=7))
    _reversal_ran()
    real = time.time()
    api = FakeStripe()
    api.refunds = [_refund_obj(pi, ref(), int(real) - 5 * 86400)]  # its webhook never came
    assert _run(api, clock=lambda: real - 6 * 86400)["error"] is None  # the last run before the outage
    assert _coverage()[2] and "reconciler_gap" in _gate()[1]  # five days unlisted
    # a run that lists only the last day (as a fixed window would) leaves the hole: the gate stays closed
    with fixture_db() as conn:
        conn.execute("SELECT public.payment_monitor_heartbeat('stripe', true, 0, 0, NULL, now() - interval '1 day', "
                     "now() - interval '15 minutes')")
    assert _coverage()[2] and "reconciler_gap" in _gate()[1]
    runs = 0
    while _coverage()[2]:  # each run catches up at most a day from the contiguous watermark
        assert _run(api)["error"] is None
        runs += 1
        assert runs <= 8
        if _coverage()[2]:
            assert "reconciler_gap" in _gate()[1]  # closed across every intermediate catch-up run
    assert runs >= 5
    assert "reconciler_unmatched" in _blocks(did)  # the day-one refund, found once its day was listed
    assert "reconciler_gap" not in _gate()[1]


def test_w8_the_first_run_starts_at_the_first_paid_stripe_donation(sapp):
    did, _, _ = paid(sapp, "authtest-w8-first")
    _backdate(did, timedelta(days=2))
    anchor = _coverage()[0]
    api = FakeStripe()
    assert _run(api)["error"] is None
    kind, gte, lte = [x for x in api.listed if x[0] == "refunds"][0]
    assert gte == int(anchor.timestamp()) - 3600 and lte - gte == 86400  # anchor minus the overlap, one day
    assert _coverage()[2]  # one day of two: still a gap
    assert _run(api)["error"] is None and _coverage()[2]  # up to two hours ago
    assert _run(api)["error"] is None and not _coverage()[2]  # up to THRESHOLD ago: contiguous


def test_w8_coverage_span_is_bounded_and_never_past_the_threshold():
    now = 1_900_000_000
    assert coverage_span(now, None, None) == (now - 3 * 86400 - 3600, now - 3 * 86400 - 3600 + 86400)
    assert coverage_span(now, now - 10 * 86400, now - 600) == (now - 900 - 3600, now - 900)


# ── findings (D1) ──────────────────────────────────────────────────────────────────────────────────────────────

def test_w8_a_finding_blocks_at_once_alerts_at_the_next_run_and_only_agreeing_evidence_releases(sapp):
    did, pi, _ = paid(sapp, "authtest-w8-find")
    now = int(time.time())
    api = FakeStripe()
    r1, r2 = ref(), ref()
    api.refunds = [_refund_obj(pi, r1, now - 3600), _refund_obj(pi, r2, now - 3600, amount=1000)]
    _run(api)
    assert _blocks(did) == ["reconciler_unmatched"] and _alerts("stripe_reconciliation_unmatched") == []
    _run(api)
    assert sorted(a[1]["provider_ref"] for a in _alerts("stripe_reconciliation_unmatched")) == sorted([r1, r2])
    send(sapp, "refund.updated", refund(pi, r1, "succeeded", amount=2000))  # same id, but covers less: no release
    assert "reconciler_unmatched" in _blocks(did)
    # Q92-G6 (0153): r1's signed events now disagree on the amount, so 0071's view marks its evidence conflicting
    # (H-CONFLICT). Conflicting evidence never agrees with a listing: r1 stays a finding for the owner.
    send(sapp, "refund.updated", refund(pi, r1, "succeeded"))
    assert "reconciler_unmatched" in _blocks(did)
    send(sapp, "refund.updated", refund(pi, r2, "succeeded", amount=1000))  # same id, amount and currency: r2 released
    with fixture_db() as conn:
        (fid,) = conn.execute("SELECT id FROM public.stripe_reconciler_findings WHERE provider_ref = %s",
                              (r1,)).fetchone()
        assert "reconciler_unmatched" in _blocks(did)  # r1 still stands
        conn.execute("INSERT INTO public.stripe_reconciler_resolutions (finding_id, reason) VALUES (%s, "
                     "'test: the owner checked the refund at Stripe: one refund of the full amount')", (fid,))
        # 0157: the resolution ends nothing while Stripe's latest listing still shows this state. It ends a finding whose
        # id Stripe has not listed since 0153.
        assert "reconciler_unmatched" in _blocks(did)
        conn.execute("DELETE FROM public.stripe_reconciler_last_seen WHERE provider_ref = %s", (r1,))
    assert "reconciler_unmatched" not in _blocks(did)
    for role in ("hyperchat_paymonitor", "hyperchat_app"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), db(role) as conn:
            conn.execute("INSERT INTO public.stripe_reconciler_resolutions (finding_id, reason) VALUES (%s, %s)",
                         (fid, "a runtime role resolving its own block"))


def test_w8_an_older_refund_that_failed_after_it_succeeded_is_listed_again_and_found(sapp):
    """Q92-G6 (0153): a refund created weeks before the coverage span is listed again; a state the signed evidence of
    its id is not in (failed, its event lost, after a signed succeeded) is a finding until the evidence agrees."""
    did, pi, _ = paid(sapp, "authtest-w8-again")
    now = int(time.time())
    api = FakeStripe()
    rid = ref()
    send(sapp, "refund.updated", refund(pi, rid, "succeeded"))
    api.refunds = [_refund_obj(pi, rid, now - 20 * 86400, status="failed")]
    _run(api)
    assert any(k == "refunds" and gte <= now - 20 * 86400 <= lte for k, gte, lte in api.listed)
    assert _blocks(did) == ["reconciler_unmatched"]
    send(sapp, "refund.updated", refund(pi, rid, "failed"))  # the lost event, resent: Stripe and evidence agree
    assert "reconciler_unmatched" not in _blocks(did)
    api.refunds = [_refund_obj(pi, rid, now - 20 * 86400, status="succeeded")]  # an older state listed again
    _run(api)
    assert _blocks(did) == ["reconciler_unmatched"]  # exact match: never "covered" by an earlier signed state
    api.refunds = [_refund_obj(pi, rid, now - 70 * 86400, status="failed")]
    _run(api)  # outside both windows: not listed, so Stripe's last shown state still stands
    assert _blocks(did) == ["reconciler_unmatched"]
    assert not any(k == "refunds" and gte <= now - 70 * 86400 <= lte for k, gte, lte in api.listed)


def test_w8_a_changed_listing_hands_the_block_from_finding_to_finding_and_a_resolution_ends_none(sapp):
    """Q92-G6, S2 review 2026-12-21: when Stripe's listing of one refund moves between states the evidence is not in,
    the old finding stops and the new one blocks in the same run (the payout is never open in between); a finding
    comes back when Stripe shows its state again. The owner's resolution ends none of them while Stripe lists the
    refund (0157)."""
    did, pi, _ = paid(sapp, "authtest-w8-moves")
    now = int(time.time())
    api, rid = FakeStripe(), ref()
    send(sapp, "refund.updated", refund(pi, rid, "succeeded"))

    def listed(status):
        api.refunds = [_refund_obj(pi, rid, now - 3600, status=status)]
        _run(api)
        return [r for r in _blocks(did) if r == "reconciler_unmatched"]  # a processed refund may add its own

    def finding(status):
        with fixture_db() as conn:
            return conn.execute("SELECT id FROM public.stripe_reconciler_findings WHERE provider_ref = %s AND "
                                "provider_status = %s", (rid, status)).fetchone()[0]

    assert listed("succeeded") == []  # A: agrees with the evidence
    assert listed("failed") == ["reconciler_unmatched"]  # B: no failed evidence
    assert listed("pending") == ["reconciler_unmatched"]  # C: B's finding ends, C's blocks in the same run
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.stripe_reconciler_resolutions (finding_id, reason) VALUES (%s, "
                     "'test: checked at Stripe')", (finding("pending"),))
    assert "reconciler_unmatched" in _blocks(did)
    assert listed("failed") == ["reconciler_unmatched"]  # B shown again: its finding comes back
    assert listed("pending") == ["reconciler_unmatched"]  # C shown again, resolved or not
    assert listed("succeeded") == []  # back in agreement with the evidence


def test_w8_a_finding_that_ends_and_stands_again_is_alerted_again_once(sapp):
    did, pi, _ = paid(sapp, "authtest-w8-return")
    now = int(time.time())
    api, rid = FakeStripe(), ref()
    send(sapp, "refund.updated", refund(pi, rid, "succeeded"))

    def alerts(status):
        api.refunds = [_refund_obj(pi, rid, now - 3600, status=status)]
        _run(api)
        return len(_alerts("stripe_reconciliation_unmatched"))

    assert alerts("failed") == 0  # seen, not yet alerted
    assert alerts("failed") == 1
    assert alerts("failed") == 1 and alerts("failed") == 1  # a finding that never ended: one alert
    assert alerts("succeeded") == 1  # agrees with the evidence: the finding ends
    assert alerts("failed") == 2  # it stands again: somebody is told again
    assert _blocks(did) == ["reconciler_unmatched"]
    assert alerts("failed") == 2 and alerts("failed") == 2  # once per time it stands
    first, again = (a[1] for a in _alerts("stripe_reconciliation_unmatched"))
    assert first == again  # the same finding, the same text

    # two record calls at the same time, on a finding that has just come back: the second waits, one alert
    assert alerts("succeeded") == 2
    item = Jsonb([{"kind": "refund", "provider_ref": rid, "payment_id": pi, "status": "failed", "amount": 2500,
                   "currency": "inr"}])
    record, second = "SELECT public.payment_reconciler_record(%s)", []

    def other():
        with db("hyperchat_paymonitor") as conn:
            second.append(conn.execute(record, (item,)).fetchone()[0])

    with db("hyperchat_paymonitor") as conn, conn.transaction():
        assert conn.execute(record, (item,)).fetchone()[0] == 1
        thread = threading.Thread(target=other)
        thread.start()
        thread.join(1)
        assert thread.is_alive()
    thread.join(30)
    assert second == [0] and len(_alerts("stripe_reconciliation_unmatched")) == 3


def test_w8_a_finding_that_ended_between_two_runs_and_stands_again_is_alerted_again(sapp):
    did, pi, _ = paid(sapp, "authtest-w8-between")
    now = int(time.time())
    api, early, rid = FakeStripe(), ref(), ref()

    def alerts(*refs):
        api.refunds = [_refund_obj(pi, r, now - 3600, status="succeeded") for r in refs]
        _run(api)
        return len(_alerts("stripe_reconciliation_unmatched"))

    # evidence that agreed, and stopped agreeing, before the alert: one alert
    send(sapp, "refund.updated", refund(pi, early, "succeeded"))
    send(sapp, "refund.updated", refund(pi, early, "failed"))
    assert [alerts(early), alerts(early), alerts(early), alerts(early)] == [0, 1, 1, 1]

    assert [alerts(early, rid), alerts(early, rid)] == [1, 2]
    send(sapp, "refund.updated", refund(pi, rid, "succeeded"))  # it agrees: the finding ends
    send(sapp, "refund.updated", refund(pi, rid, "failed"))  # and stands again, with no run in between
    assert alerts(early, rid) == 3
    assert alerts(early, rid) == 3  # nothing changed since: no further alert
    assert _blocks(did) == ["reconciler_unmatched"]


def test_w8_a_finding_with_no_v2_donation_blocks_nothing_and_is_alerted(sapp):
    paid(sapp, "authtest-w8-anchor")  # an unrelated paid donation anchors the coverage near now
    now = int(time.time())
    api = FakeStripe()
    stray = "pi_TEST" + secrets.token_hex(8)
    api.disputes = [_object("21-charge.dispute.created-needs_response.json", id="du_TEST" + secrets.token_hex(6),
                            payment_intent=stray, created=now - 3600, amount=500, currency="usd")]
    _run(api)
    _run(api)
    (alert,) = _alerts("stripe_reconciliation_unmatched")
    assert alert[0] == "critical" and alert[1]["payment_id"] == stray and "donation_id" not in alert[1]


# ── readiness (T-GP-33, OD-S08-2) ─────────────────────────────────────────────────────────────────────────────

def test_w8_top_level_ready_is_unchanged_and_stripe_needs_its_own_monitor_and_coverage(sapp):
    with fixture_db() as conn:
        conn.execute("SELECT public.payment_monitor_heartbeat('razorpay', true, 0, 0, NULL, NULL, NULL)")
        answer = conn.execute("SELECT public.payment_launch_readiness()").fetchone()[0]
    stripe = answer["providers"]["stripe"]
    assert answer["providers"]["razorpay"] == {"ready": answer["ready"], "problems": answer["problems"]}
    assert not [p for p in answer["problems"] if p.startswith("stripe_") or p.startswith("monitor_")]
    assert "stripe_monitor_missing" in stripe["problems"] and not stripe["ready"]
    api = FakeStripe()
    api.fail = "checkout_sessions"
    _run(api)  # a failed Stripe run is now the newest row: Razorpay's top-level answer does not move
    with fixture_db() as conn:
        again = conn.execute("SELECT public.payment_launch_readiness()").fetchone()[0]
    assert (again["ready"], again["problems"]) == (answer["ready"], answer["problems"])
    assert "stripe_monitor_failing" in again["providers"]["stripe"]["problems"]
    _run(FakeStripe())
    with fixture_db() as conn:
        stripe = conn.execute("SELECT public.payment_launch_readiness() -> 'providers' -> 'stripe'").fetchone()[0]
    assert not {"stripe_monitor_missing", "stripe_monitor_failing", "stripe_reconciler_gap",
                "accounting_not_active", "stripe_secret_missing"} & set(stripe["problems"])
    set_accounting("frozen")
    with fixture_db() as conn:
        stripe = conn.execute("SELECT public.payment_launch_readiness() -> 'providers' -> 'stripe'").fetchone()[0]
    assert "accounting_not_active" in stripe["problems"]


# ── expiry (S08-2) ────────────────────────────────────────────────────────────────────────────────────────────

def test_w8_an_attempt_pending_past_its_expiry_without_a_signed_outcome_is_alerted_once(sapp):
    out, session = new_order(sapp, "authtest-w8-exp")
    did = state(out["order_id"])[6]
    _backdate(did, timedelta(hours=26))
    for _ in range(2):
        with db("hyperchat_paymonitor") as conn:
            conn.execute("SELECT public.payment_monitor_expiry_alerts()")
    assert [a[1]["session_id"] for a in _alerts("stripe_expiry_unsignaled")] == [session]


# ── the clearance (required since 0085: a Stripe clearance is possible once the Stripe gate can open) ────────────

def test_w8_a_clearance_issued_before_a_reconciliation_mismatch_fails_its_check(sapp):
    from tests.payments.safeguard_standin import PAYOUT, safeguards_present
    from tests.payments.test_reversals_b_db import CHECK, ISSUE, _resolve_mismatches
    from tests.payments.test_ledger_db import as_role
    _resolve_mismatches()
    did, pi, _ = paid(sapp, "authtest-w8-clear")
    _reversal_ran()
    _run(FakeStripe())
    assert _gate() == (True, [])
    with safeguards_present(PAYOUT), as_role("hyperchat_ledger") as conn:
        cid, _, _, sha, csv = conn.execute(ISSUE, (datetime.now(UTC) - timedelta(hours=1), datetime.now(UTC),
                                                   "1 hour")).fetchone()
        assert did in csv and conn.execute(CHECK, (cid, sha)).fetchone() == (True, [])
    send(sapp, "charge.refunded", charge(pi, 2500))  # a missed refund: the snapshot shows it
    with as_role("hyperchat_ledger") as conn:
        ok, reasons = conn.execute(CHECK, (cid, sha)).fetchone()
    assert not ok and "donation_blocked" in reasons


# ── recovery (T-GP-34, OD-S08-3, OD-S08-4) ────────────────────────────────────────────────────────────────────

def _recovery_world(sapp, slug: str, *, refunded=0, disputed=False, livemode=False):
    out, session = new_order(sapp, slug)
    did = state(out["order_id"])[6]
    _backdate(did, timedelta(minutes=30))
    pi, ch = "pi_TEST" + secrets.token_hex(8), "ch_TEST" + secrets.token_hex(8)
    api = FakeStripe()
    api.objects = {
        f"/checkout/sessions/{session}": _session(session, pi, int(time.time()) - 1800, order_id=out["order_id"]) | {
            "amount_total": 10000, "currency": "inr", "livemode": livemode},
        f"/payment_intents/{pi}": _object("02-payment_intent.succeeded-succeeded.json", id=pi, amount_received=10000,
                                          currency="inr", latest_charge=ch),
        f"/charges/{ch}": _object("01-charge.succeeded-succeeded.json", id=ch, payment_intent=pi,
                                  amount_refunded=refunded, disputed=disputed, paid=True, captured=True),
    }
    return out, did, api, pi


def _recover(api, order_id, reason="the webhook delivery log shows no completion; resend failed twice"):
    from app.core.config import get_settings
    from app.payments import recover

    class Args:
        order, operator, provider, key_file = order_id, "op-test", "stripe", None
    Args.reason = reason
    lines = []

    def connect(role):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def c():
            async with factory(role)() as conn:
                await conn.set_autocommit(True)
                yield conn
        return c()
    code = asyncio.run(recover.run_stripe(get_settings(), Args, client=api, connect=connect,
                                          ask=lambda prompt: order_id, out=lines.append))
    return code, json.loads(lines[-1])


def test_w8_stripe_recovery_completes_a_verified_capture_once_and_audits_it(sapp):
    out, did, api, pi = _recovery_world(sapp, "authtest-w8-rec")
    code, result = _recover(api, out["order_id"])
    assert (code, result["result"]) == (0, "recovered")
    assert state(out["order_id"])[:3][0] == "success" and state(out["order_id"])[2] == pi
    with fixture_db() as conn:
        assert conn.execute("SELECT provider, result, provider_status FROM public.payment_recovery_events WHERE "
                            "donation_id = %s", (did,)).fetchall() == [("stripe", "recovered", "succeeded")]


@pytest.mark.parametrize("case, refusal", [("refunded", "charge_refunded_or_disputed"),
                                           ("disputed", "charge_refunded_or_disputed"),
                                           ("evidence", "evidence_present"), ("recent", "too_recent"),
                                           ("live", "livemode_mismatch"), ("final", "attempt_final")])
def test_w8_stripe_recovery_refuses_and_audits(sapp, case, refusal):
    out, did, api, pi = _recovery_world(sapp, f"authtest-w8-ref{case[:3]}", refunded=1 if case == "refunded" else 0,
                                        disputed=case == "disputed", livemode=case == "live")
    if case == "recent":
        _backdate(did, timedelta(minutes=1))
    if case == "evidence":
        send(sapp, "refund.created", refund(pi, ref(), "pending"))  # pending evidence names the PaymentIntent
    if case == "final":
        with fixture_db() as conn:  # a signed expiry and the provider said no money was taken
            conn.execute("UPDATE public.donations SET attempt_finality = '{\"basis\": \"test\"}' WHERE id = %s",
                         (did,))
    code, result = _recover(api, out["order_id"])
    assert (code, result["result"], result["refusal"]) == (1, "refused", refusal)
    with fixture_db() as conn:
        assert conn.execute("SELECT provider, result, refusal FROM public.payment_recovery_events WHERE "
                            "order_id = %s", (out["order_id"],)).fetchall() == [("stripe", "refused", refusal)]
    if refusal in ("evidence_present", "charge_refunded_or_disputed"):  # OD-S08-4: routed, and the operator told
        assert result["route"] == "evidence_reconciliation"
        assert [a[1]["route"] for a in _alerts("payment_recovery_refused") if a[1].get("donation_id") == did] == [
            "evidence_reconciliation"]


def test_w8_the_definer_itself_refuses_a_refunded_charge_and_routes_it(sapp):
    out, did, api, pi = _recovery_world(sapp, "authtest-w8-defref", refunded=500)
    from app.payments.recover import gather_stripe
    evidence = asyncio.run(gather_stripe(api, state(out["order_id"])[5]))
    from psycopg.types.json import Jsonb

    from tests.payments.test_ledger_db import as_role
    with as_role("hyperchat_payrecovery") as conn:
        result = conn.execute("SELECT public.payment_recover_captured_stripe(%s, %s, 'op-test', %s, NULL)",
                              (out["order_id"], Jsonb(evidence), "a refunded charge must never be recovered")
                              ).fetchone()[0]
    assert (result["refusal"], result["route"]) == ("charge_refunded_or_disputed", "evidence_reconciliation")


def test_w8_enhanced_review_follows_the_stored_amount_inr_and_the_policy(sapp):
    out, did, api, pi = _recovery_world(sapp, "authtest-w8-enh")
    with fixture_db() as conn:
        conn.execute("UPDATE public.payment_recovery_policy SET enhanced_review_inr = 100")  # amount_inr 100.00
    try:
        code, result = _recover(api, out["order_id"])  # the CLI stops: the reason is shorter than 100 characters
        assert (code, result) == (2, {"result": "stopped", "reason": "enhanced_reason_too_short"})
    finally:
        with fixture_db() as conn:
            conn.execute("UPDATE public.payment_recovery_policy SET enhanced_review_inr = 5000")
