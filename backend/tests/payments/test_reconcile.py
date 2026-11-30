"""Step G1 reconciliation (app.payments.reconcile) with in-memory fakes: classification, report-only guarantee,
fail-closed Razorpay handling, interruption, pacing and report redaction. Migration 0053 retired --apply: nothing
here can complete a payment (the repository has no completing method left; recovery is app.payments.recover).
PostgreSQL behaviour (legacy exclusion) is in test_payments_db.py."""

import asyncio
import json
import logging
from decimal import Decimal

import pytest

from app.payments.reconcile import Reconciler, classify
from app.payments import reconcile
from app.payments.repository import PaymentRepository
from tests.payments.fakes import FakeRazorpay

COUNTS = {"too_recent": 1, "too_old": 2, "legacy_excluded": 3, "ambiguous_provenance": 0, "beyond_limit": 0}


def row(n: int, state: str = "pending", amount="100.00", currency="INR", account="primary") -> dict:
    return {"id": f"don-{n}", "order_id": f"creator_rp_1800000000000_{n:08d}", "provider_order_id": f"order_TESTord{n:04d}",
            "amount": Decimal(amount), "currency": currency, "payment_status": state, "account": account,
            "own_account": account, "streamer_slug": "creator", "status_token_hash": "x", "provider_payment_id": None}


class Repo:
    """Only the read the reconciler makes: no write method exists for it to call."""

    def __init__(self, rows, counts=None):
        self.rows, self.counts = rows, dict(counts or COUNTS)

    async def reconcile_candidates(self, min_age, max_age, limit):
        self.window = (min_age, max_age, limit)
        return list(self.rows), dict(self.counts)


class Account:
    name = "primary"


class Accounts:
    def for_payments(self, name):
        return Account() if name == "primary" else None


def run(repo, rz, *, sleeps=None, stop_after=None, **kw):
    async def sleep(seconds):
        if sleeps is not None:
            sleeps.append(seconds)
    reconciler = Reconciler(repo, Accounts(), rz, sleep=sleep)
    if stop_after is not None:
        original = rz.order_payments

        async def order_payments(account, order_id):
            result = await original(account, order_id)
            if rz.count("order_payments") >= stop_after:
                reconciler.request_stop()
            return result
        rz.order_payments = order_payments
    return asyncio.run(reconciler.run(**kw))


def security(caplog):
    return [(r.getMessage(), getattr(r, "reason", None), getattr(r, "order_id", None))
            for r in caplog.records if r.name == "hyperchat.security"]


# ── classification ──────────────────────────────────────────────────────────

def test_classify_requires_exactly_one_captured_payment_that_pays_exactly_this_order():
    rz, r = FakeRazorpay(), row(1)
    ok = rz.captured(r["provider_order_id"], 10000)
    assert classify(r, [ok]) == ("verified", ok.id, None)
    failed = rz.captured(r["provider_order_id"], 10000, status="failed")
    assert classify(r, [failed, ok]) == ("verified", ok.id, None)  # D-F1: failed attempts before the capture
    for status in ("created", "authorized", "failed", "refunded"):
        assert classify(r, [rz.captured(r["provider_order_id"], 10000, status=status)]) == ("no_capture", None, None)
    assert classify(r, []) == ("no_capture", None, None)
    two = rz.captured(r["provider_order_id"], 10000)
    assert classify(r, [ok, two])[0] == "multiple"
    for bad, reason in ((rz.captured(r["provider_order_id"], 9999), "amount_mismatch"),
                        (rz.captured(r["provider_order_id"], 10000, currency="USD"), "currency_mismatch"),
                        (rz.captured("order_TESTother000", 10000), "payment_mismatch")):
        assert classify(r, [bad]) == ("mismatch", bad.id, reason)


# ── report-only guarantee ───────────────────────────────────────────────────

def test_report_mode_only_reports_verified_captures(caplog):
    caplog.set_level(logging.INFO)
    rows = [row(1), row(2, "failed"), row(3)]
    rz = FakeRazorpay()
    rz.captured(rows[0]["provider_order_id"], 10000)
    rz.captured(rows[1]["provider_order_id"], 10000)
    report = run(Repo(rows), rz)
    assert [o["outcome"] for o in report.orders] == ["verified", "verified", "no_capture"]
    assert "result" not in json.dumps(report.as_dict()) and report.exit_code() == 1
    assert not [e for e in security(caplog) if e[0] in ("payment_reconciled", "payment_duplicate_capture")]
    assert report.as_dict()["not_examined"] == COUNTS  # outside the window, legacy, ...: counted, not implied done


def test_apply_is_retired_and_nothing_can_complete_a_payment():
    """0053 (SEC-02): the reconciler takes no apply option, and the API repository has no completing method left
    (only the receive definer and the recovery role complete)."""
    import inspect
    assert "apply" not in inspect.signature(reconcile.Reconciler.run).parameters
    assert not {"apply", "_transition", "_vaani", "record_event", "record_integrity"} & set(dir(PaymentRepository))


# ── fail closed ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("reason", ["network", "auth", "not_found", "bad_response", "rejected"])
def test_a_razorpay_error_stops_the_run_and_nothing_further_is_asked(reason):
    rows = [row(1), row(2), row(3)]
    rz = FakeRazorpay()
    rz.captured(rows[0]["provider_order_id"], 10000)
    calls = {"n": 0}
    original = rz.order_payments

    async def flaky(account, order_id):
        calls["n"] += 1
        if calls["n"] == 2:
            rz.fail["order_payments"] = reason
        return await original(account, order_id)
    rz.order_payments = flaky
    report = run(Repo(rows), rz)
    assert [o["outcome"] for o in report.orders] == ["verified", "error"] and report.orders[1]["reason"] == reason
    assert report.stopped == f"razorpay_{reason}" and report.exit_code() == 2
    assert calls["n"] == 2  # order 3 never asked
    assert report.as_dict()["not_examined"]["stopped_before"] == 1


def test_an_unconfigured_account_is_inconclusive_and_never_asked():
    rz = FakeRazorpay()
    report = run(Repo([row(1, account="secondary")]), rz)
    assert report.orders[0]["outcome"] == "inconclusive" and rz.count("order_payments") == 0 and report.exit_code() == 1
    mismatched = dict(row(2), own_account="other")  # the creator's account must not stand in for the order's own
    report = run(Repo([mismatched]), rz)
    assert report.orders[0]["outcome"] == "inconclusive" and rz.count("order_payments") == 0


def test_ambiguous_provenance_rows_are_a_finding_even_when_nothing_is_examined():
    report = run(Repo([], dict(COUNTS, ambiguous_provenance=2)), FakeRazorpay())
    assert report.orders == [] and report.exit_code() == 1


# ── interruption, pacing, window, redaction ─────────────────────────────────

def test_a_stop_request_finishes_the_current_order_and_examines_no_further_one():
    rows = [row(1), row(2), row(3)]
    rz = FakeRazorpay()
    for r in rows:
        rz.captured(r["provider_order_id"], 10000)
    report = run(Repo(rows), rz, stop_after=1)
    assert [o["outcome"] for o in report.orders] == ["verified"]
    assert report.stopped == "interrupted" and report.exit_code() == 2
    assert report.as_dict()["not_examined"]["stopped_before"] == 2


def test_calls_are_paced_and_the_window_is_passed_in_seconds():
    sleeps, repo = [], Repo([row(1), row(2), row(3)])
    run(repo, FakeRazorpay(), sleeps=sleeps, min_age_minutes=20, max_age_days=3, limit=50, rate_per_second=2.0)
    assert sleeps == [0.5, 0.5] and repo.window == (1200, 259200, 50)


def test_the_report_holds_ids_outcomes_and_counts_only():
    r = dict(row(1), donor_name="SECRET_DONOR", message="SECRET_MESSAGE", status_token_hash="SECRET_HASH")
    rz = FakeRazorpay()
    rz.captured(r["provider_order_id"], 10000)
    text = json.dumps(run(Repo([r]), rz).as_dict())
    assert "SECRET" not in text and r["order_id"] in text
    keys = {k for o in json.loads(text)["orders"] for k in o}
    assert keys <= {"order_id", "state", "outcome", "payment_id", "reason", "attempts", "result"}
