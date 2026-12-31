"""W4 B (migration 0084) on PostgreSQL: the derived payout blocks, the per-provider payout gate, the fail-closed payout
clearance (OD-5), the OD-7 settle savepoint, its failure fact and the sweep, the reversal monitor's alerts (OD-3 (a),
OD-8 (a), OD-S01-2) and the evidence-derived dispute flag (OD-12). Razorpay donations from the PAY-15 fixtures;
accounting active with dispute mode 'apply' unless a test changes it."""

import hashlib
import secrets
import uuid
from datetime import UTC, datetime

import psycopg
import pytest
from psycopg.rows import dict_row

from app.payments import figures
from app.payments.repository import PaymentRepository
from tests.integration import db, fixture_db, requires_db, set_accounting
from tests.jobs.test_jobs_db import factory, run
from tests.payments.fakes import integrity_body
from tests.payments.safeguard_standin import PAYOUT, safeguards_present
from tests.payments.test_accounting_db import _accounting_on, _creator, _evidence, _paid, _ref, _settle
from tests.payments.test_integrity_db import paid, post
from tests.payments.test_ledger_db import as_role
from tests.payments.test_payments_db import client, rz_env, wire  # noqa: F401 (fixtures)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
RUNTIME = ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
           "hyperchat_readonly", "hyperchat_payrecovery", "hyperchat_paymonitor", "hyperchat_alertdelivery",
           "hyperchat_rates", "hyperchat_ledger", "hyperchat_invoice_scan")
ISSUE = "SELECT * FROM public.payment_payout_clearance_issue(%s, %s, %s)"
CHECK = "SELECT ok, reasons FROM public.payment_payout_clearance_check(%s, %s)"
STRIPE_ACCOUNT = "stripe"  # app.payments.stripe.ACCOUNT


# ── fixtures ────────────────────────────────────────────────────────────────────

RESOLVE = ("INSERT INTO public.payment_evidence_mismatch_resolutions (webhook_event_id, reason) SELECT e.id, %s "
           "FROM public.payment_webhook_events e WHERE e.outcome IN ('integrity_mismatch', 'account_mismatch') "
           "AND NOT EXISTS (SELECT 1 FROM public.payment_evidence_mismatch_resolutions r WHERE r.webhook_event_id = e.id)")


def _resolve_mismatches() -> None:
    with fixture_db() as conn:
        conn.execute(RESOLVE, ("synthetic test mismatch, resolved by the test owner",))


@pytest.fixture(autouse=True)
def _mismatches_resolved():
    """Other suites' mismatch events would close the gate here: the owner resolves them first (as in production)."""
    _resolve_mismatches()


def _mismatch(outcome: str, provider: str = "razorpay") -> str:
    """A webhook event the receive path could not accept as its donation's, as the owner."""
    account = "primary" if provider == "razorpay" else STRIPE_ACCOUNT
    with fixture_db() as conn:
        return str(conn.execute(
            "INSERT INTO public.payment_webhook_events (event_id, event_type, account, provider, outcome, received_at, "
            "body_sha256, signed_account) VALUES (%s, 'refund.processed', %s, %s, %s, now(), "
            "sha256(convert_to(gen_random_uuid()::text, 'UTF8')), %s) RETURNING id",
            ("authtest-w4b-" + secrets.token_hex(6), account, provider, outcome, account)).fetchone()[0])


def _blocks(did: str) -> list[tuple]:
    with db("hyperchat_readonly") as conn:
        return conn.execute("SELECT reason, amount_at_risk_paise, provider_ref FROM public.payment_payout_blocks "
                            "WHERE donation_id = %s ORDER BY reason, provider_ref", (did,)).fetchall()


def _gate() -> dict:
    with db("hyperchat_readonly") as conn:
        return {p: (ok, reasons) for p, ok, reasons in
                conn.execute("SELECT provider, ok, reasons FROM public.payment_payout_gate()").fetchall()}


def _monitor_ran(ok: bool = True) -> None:
    """A capture-monitor heartbeat (ok or failed) and an ok reversal monitor run, as the owner."""
    with fixture_db() as conn:
        conn.execute("SELECT public.payment_monitor_heartbeat('razorpay', %s, 0, 0, %s, NULL, NULL)",
                     (ok, None if ok else "monitor_error"))
        conn.execute("INSERT INTO public.payment_reversal_monitor_runs (ok) VALUES (true)")
        # Q92-G4: Razorpay's refunds and disputes were listed, the new ones and the older ones. A database before 0157 has
        # no listing (test_settlement_history)
        if conn.execute("SELECT to_regclass('public.razorpay_reconciler_runs') IS NOT NULL").fetchone()[0]:
            conn.execute("SELECT public.payment_razorpay_reconciler_record('[]', '2026-01-01', now(), NULL)")
            conn.execute("SELECT public.payment_razorpay_reconciler_record('[]', NULL, NULL, NULL)")


def _reversal_monitor(threshold: int = 500_000) -> dict:
    with db("hyperchat_paymonitor") as conn:
        return conn.execute("SELECT public.payment_reversal_monitor(%s)", (threshold,)).fetchone()[0]


def _alerts(kind: str, **context) -> list[tuple]:
    where = "".join(f" AND context ->> '{k}' = %s" for k in context)
    with fixture_db() as conn:
        return conn.execute(f"SELECT severity, message, context FROM public.system_alerts WHERE source = "
                            f"'payments_reversals' AND context ->> 'kind' = %s{where} ORDER BY id",
                            (kind, *context.values())).fetchall()


def _evidence_at(did: str, pid: str, kind: str, ref: str, status: str, minutes_ago: int, amount: int = 10000) -> None:
    """One evidence event recorded `minutes_ago` (the backlog clock reads recorded_at)."""
    event_type = {"processed": "refund.processed", "open": "payment.dispute.created"}[status]
    with fixture_db() as conn:
        wid = conn.execute(
            "INSERT INTO public.payment_webhook_events (event_id, event_type, account, provider_payment_id, donation_id, "
            "outcome, received_at, body_sha256, signed_account) VALUES (%s, %s, 'primary', %s, %s, "
            "'integrity_recorded', now(), sha256(convert_to(gen_random_uuid()::text, 'UTF8')), 'primary') "
            "RETURNING id", ("authtest-w4b-" + secrets.token_hex(6), event_type, pid, did)).fetchone()[0]
        conn.execute(
            "INSERT INTO public.payment_integrity_events (webhook_event_id, donation_id, match_type, account, kind, "
            "event_type, provider_ref, provider_payment_id, phase, status, amount_paise, currency, consistent, "
            "received_at, recorded_at) VALUES (%s, %s, 'payment', 'primary', %s, %s, %s, %s, %s, %s, %s, 'INR', true, "
            "now() - make_interval(mins => %s), now() - make_interval(mins => %s))",
            (wid, did, kind, event_type, ref, pid, "chargeback" if kind == "dispute" else None, status, amount,
             minutes_ago, minutes_ago))


def _issue(hours: int = 1, valid: str = "1 hour"):
    with safeguards_present(PAYOUT), as_role("hyperchat_ledger") as conn:
        return conn.execute(ISSUE, (_ago(hours), _now(), valid)).fetchone()


def _check(cid, sha) -> tuple:
    with as_role("hyperchat_ledger") as conn:
        return conn.execute(CHECK, (cid, sha)).fetchone()


def _now():
    with db() as conn:
        return conn.execute("SELECT now()").fetchone()[0]


def _ago(hours: int):
    with db() as conn:
        return conn.execute("SELECT now() - make_interval(hours => %s)", (hours,)).fetchone()[0]


# ── privileges ──────────────────────────────────────────────────────────────────

def test_each_function_and_relation_is_reachable_only_by_its_designed_roles():
    expected = {
        "public.payment_payout_block_rows()": {"hyperchat_readonly", "hyperchat_ledger", "hyperchat_app"},
        "public.payment_payout_gate()": {"hyperchat_readonly", "hyperchat_ledger", "hyperchat_paymonitor"},
        "public.payment_payout_clearance_issue(timestamp with time zone, timestamp with time zone, interval)":
            {"hyperchat_ledger"},
        "public.payment_payout_clearance_check(uuid, text)": {"hyperchat_readonly", "hyperchat_ledger"},
        "public.payment_accounting_settle_failed(uuid, text)": {"hyperchat_app"},
        "public.payment_reversal_monitor(bigint)": {"hyperchat_paymonitor"},
        "public.payment_reversal_monitor_failed(text)": {"hyperchat_paymonitor"},
        "public.payout_blocks_in_force(uuid, timestamp with time zone)": set(),  # owner only (the payout build)
    }
    with fixture_db() as conn:
        for fn, roles in expected.items():
            held = {r for r in RUNTIME if conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                                                       (r, fn)).fetchone()[0]}
            assert held == roles, fn
            assert not conn.execute("SELECT has_function_privilege('public', %s, 'EXECUTE')", (fn,)).fetchone()[0]
        for rel, reader in (("public.payment_payout_blocks", {"hyperchat_readonly", "hyperchat_ledger"}),
                            ("public.payment_payout_clearances", {"hyperchat_readonly"}),
                            ("public.payment_reversal_monitor_runs", {"hyperchat_readonly"}),
                            ("public.payment_evidence_mismatch_resolutions", {"hyperchat_readonly"})):
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                held = {r for r in RUNTIME if conn.execute("SELECT has_table_privilege(%s, %s, %s)",
                                                           (r, rel, priv)).fetchone()[0]}
                assert held == (reader if priv == "SELECT" else set()), (rel, priv)


# ── blocks ──────────────────────────────────────────────────────────────────────

def test_blocks_follow_the_current_evidence_and_disappear_only_when_their_condition_is_false():
    did, pid = _paid(_creator())
    assert _blocks(did) == []
    d1 = _ref("dispute")
    _evidence(did, pid, "dispute", d1, "open", phase="retrieval")
    assert ("inquiry_open", 0, d1) in _blocks(did)
    _evidence(did, pid, "dispute", d1, "open", phase="chargeback", at=1)
    assert ("chargeback_open", 10000, d1) in _blocks(did)
    assert ("evaluation_pending", 10000, None) in _blocks(did)  # not evaluated yet
    _settle(did)
    assert _blocks(did) == [("chargeback_open", 10000, d1)]  # evaluated: only the dispute blocks
    _evidence(did, pid, "dispute", d1, "won", at=2)
    _settle(did)
    assert _blocks(did) == []

    did, pid = _paid(_creator())
    r1 = _ref("refund")
    _evidence(did, pid, "refund", r1, "pending", 2500)
    _settle(did)
    assert _blocks(did) == [("refund_pending", 2500, r1)]
    _evidence(did, pid, "refund", r1, "processed", 2500, currency="USD", at=1)  # another currency: H-CURRENCY
    _settle(did)
    assert _blocks(did) == [("accounting_hold", 10000, None)]


def test_evidence_of_another_payment_or_of_an_unpaid_donation_does_not_block_the_donation():
    did, pid = _paid(_creator())
    _evidence(did, "pay_TESTother" + secrets.token_hex(4), "dispute", _ref("dispute"), "open")
    assert [b[0] for b in _blocks(did)] == ["evaluation_pending"]  # its fingerprint moved; no dispute of its money


# ── the gate ────────────────────────────────────────────────────────────────────

def test_the_gate_is_closed_until_accounting_is_active_the_monitor_is_fresh_and_nothing_waits():
    _monitor_ran()
    gate = _gate()
    assert gate["razorpay"] == (True, []) and gate["stripe"] == (False, ["monitor_stale"])
    _monitor_ran(ok=False)
    assert _gate()["razorpay"] == (False, ["monitor_stale"])
    _monitor_ran()
    with db("hyperchat_paymonitor") as conn:  # the reversal monitor failed: the gate closes, checkout does not
        assert conn.execute("SELECT public.payment_reversal_monitor_failed('Bad Code!')").fetchone()[0]
        assert not conn.execute("SELECT public.payment_reversal_monitor_failed(NULL)").fetchone()[0]  # once an hour
    assert _gate()["razorpay"] == (False, ["monitor_stale"])
    [(severity, _, context)] = _alerts("payment_payout_gate_closed", provider="all")
    assert (severity, context["reasons"], context["error"]) == ("critical", "monitor_stale", "reversal_monitor_error")
    with fixture_db() as conn:
        problems = conn.execute("SELECT public.payment_launch_readiness() -> 'problems'").fetchone()[0]
    assert not {"monitor_failing", "monitor_stale", "monitor_missing"} & set(problems)
    _monitor_ran()
    did, pid = _paid(_creator())
    _evidence_at(did, pid, "refund", _ref("refund"), "processed", 11, 2500)
    assert _gate()["razorpay"] == (False, ["evaluation_backlog"])
    _settle(did)
    assert _gate()["razorpay"] == (True, [])
    set_accounting("frozen")  # a global reason is red on every provider's row
    assert _gate() == {"razorpay": (False, ["accounting_not_active"]),
                       "stripe": (False, ["accounting_not_active", "monitor_stale"])}


def test_an_unresolved_mismatch_closes_its_providers_gate_until_the_owner_records_why_it_is_harmless():
    _monitor_ran()
    account = _mismatch("account_mismatch")
    _mismatch("integrity_mismatch")
    assert _gate()["razorpay"] == (False, ["integrity_mismatch", "account_mismatch"])
    assert _gate()["stripe"] == (False, ["monitor_stale"])  # another provider's row is untouched
    with pytest.raises(psycopg.errors.CheckViolation), fixture_db() as conn:
        conn.execute("INSERT INTO public.payment_evidence_mismatch_resolutions (webhook_event_id, reason) "
                     "VALUES (%s, 'harmless')", (account,))  # a reason is required
    for role in ("hyperchat_ledger", "hyperchat_app"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), as_role(role) as conn:
            conn.execute("INSERT INTO public.payment_evidence_mismatch_resolutions (webhook_event_id, reason) "
                         "VALUES (%s, 'a runtime role resolving its own block')", (account,))
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.payment_evidence_mismatch_resolutions (webhook_event_id, reason) "
                     "VALUES (%s, 'test: the signer was a retired test account, no donation credited')", (account,))
    assert _gate()["razorpay"] == (False, ["integrity_mismatch"])
    _resolve_mismatches()
    assert _gate()["razorpay"] == (True, [])
    with pytest.raises(psycopg.errors.InsufficientPrivilege), fixture_db() as conn:  # append-only, even the owner
        conn.execute("DELETE FROM public.payment_evidence_mismatch_resolutions WHERE webhook_event_id = %s", (account,))
    with pytest.raises(psycopg.errors.InsufficientPrivilege), fixture_db() as conn:
        conn.execute("UPDATE public.payment_evidence_mismatch_resolutions SET reason = reason || '!' "
                     "WHERE webhook_event_id = %s", (account,))
    _mismatch("account_mismatch", provider="stripe")
    assert _gate()["stripe"] == (False, ["account_mismatch", "monitor_stale"])


# ── the payout build's predicate ───────────────────────────────────────────────────

def _in_force(sid, as_of="now()") -> list[tuple]:
    with fixture_db() as conn:
        return conn.execute(f"SELECT scope, donation_id::text, reason, detail FROM public.payout_blocks_in_force(%s, "
                            f"{as_of}) ORDER BY 1, 2, 3", (sid,)).fetchall()


def test_a_dispute_that_goes_to_arbitration_still_blocks_as_an_appeal():
    did, pid = _paid(_creator())
    d1 = _ref("dispute")
    _evidence(did, pid, "dispute", d1, "open", phase="chargeback")
    _evidence(did, pid, "dispute", d1, "open", phase="arbitration", at=1)
    _settle(did)
    assert _blocks(did) == [("chargeback_appeal", 10000, d1)]


def test_the_predicate_reports_donation_blocks_and_a_closed_gate_for_the_creator():
    _monitor_ran()
    sid = _creator()
    assert _in_force(sid) == []  # nothing paid: nothing blocks
    did, pid = _paid(sid)
    assert _in_force(sid) == []
    d1 = _ref("dispute")
    _evidence(did, pid, "dispute", d1, "open")
    _settle(did)
    assert _in_force(sid) == [("donation", did, "chargeback_open", f"razorpay {d1} at risk 10000 INR")]
    assert _in_force(sid, "now() - interval '1 day'") == []  # the donation is after as_of
    set_accounting("frozen")
    assert _in_force(sid) == [("creator", None, "gate_closed", "razorpay: accounting_not_active"),
                              ("donation", did, "chargeback_open", f"razorpay {d1} at risk 10000 INR")]
    assert _in_force(_creator()) == []  # a creator with nothing paid is not blocked by a closed gate
    for args in ((None, "now()"), (sid, None)):
        with pytest.raises(psycopg.errors.InvalidParameterValue), fixture_db() as conn:  # an error means blocked
            conn.execute("SELECT * FROM public.payout_blocks_in_force(%s, %s)", args)


# ── the clearance (OD-5) ────────────────────────────────────────────────────────

def test_a_clearance_lists_only_unblocked_paid_donations_and_its_check_fails_closed():
    _monitor_ran()
    cleared, _ = _paid(_creator())
    blocked, bpid = _paid(_creator())
    _evidence(blocked, bpid, "dispute", _ref("dispute"), "open")
    _settle(blocked)
    cid, valid_until, n, sha, csv = _issue()
    assert sha == hashlib.sha256(csv.encode()).hexdigest() and n == csv.count("\n") - 2
    lines = csv.splitlines()
    assert lines[0].startswith(f"# hyperchat payout clearance {cid} database ") and "providers razorpay" in lines[0]
    assert lines[1] == "donation_id,streamer_id,provider,currency,captured_minor,reversed_minor"
    assert any(line.startswith(cleared + ",") and line.endswith(",razorpay,INR,10000,0") for line in lines)
    assert not any(line.startswith(blocked) for line in lines)
    assert _check(cid, sha) == (True, [])
    assert _check(cid, "0" * 64) == (False, ["digest_mismatch"])
    assert _check(uuid.uuid4(), sha) == (False, ["unknown_clearance"])
    _evidence(cleared, _payment(cleared), "refund", _ref("refund"), "pending", 1000)  # new evidence after issue
    assert _check(cid, sha) == (False, ["donation_blocked", "evidence_changed"])
    with pytest.raises(psycopg.errors.InsufficientPrivilege), fixture_db() as conn:  # append-only, even the owner
        conn.execute("UPDATE public.payment_payout_clearances SET valid_until = now() WHERE id = %s", (cid,))


def test_no_clearance_while_every_gate_is_closed_and_a_closed_gate_fails_an_issued_one():
    _monitor_ran()
    _paid(_creator())
    cid, _, _, sha, _ = _issue()
    set_accounting("frozen")
    assert _check(cid, sha) == (False, ["gate_closed"])
    with pytest.raises(psycopg.Error) as exc:
        _issue()
    assert exc.value.sqlstate == "HC084"


@pytest.mark.parametrize("start, end, valid", [("2 hours", "-1 hour", "1 hour"), ("94 days", "0", "1 hour"),
                                               ("1 hour", "0", "8 days"), ("1 hour", "0", "0 seconds")])
def test_a_clearance_period_and_validity_are_bounded(start, end, valid):
    _monitor_ran()
    with as_role("hyperchat_ledger") as conn, pytest.raises(psycopg.errors.InvalidParameterValue):
        conn.execute("SELECT * FROM public.payment_payout_clearance_issue(now() - %s::interval, now() - %s::interval, "
                     "%s::interval)", (start, end, valid))


def _payment(did: str) -> str:
    with db() as conn:
        return conn.execute("SELECT provider_payment_id FROM public.donations WHERE id = %s", (did,)).fetchone()[0]


# ── OD-7: the settle savepoint, its failure fact and the sweep ──────────────────

def test_settle_failed_writes_one_critical_fact_only_while_the_evidence_is_unevaluated():
    did, pid = _paid(_creator())
    _evidence(did, pid, "refund", _ref("refund"), "processed", 2500)
    with db("hyperchat_app") as conn:
        assert conn.execute("SELECT public.payment_accounting_settle_failed(%s, 'XX000')", (did,)).fetchone()[0]
        assert not conn.execute("SELECT public.payment_accounting_settle_failed(%s, 'XX000')", (did,)).fetchone()[0]
    [(severity, code, context)] = _alerts("payment_reversal_failed", donation_id=did)
    assert (severity, code, context["sqlstate"], context["provider"]) == ("critical", "evaluation_failed", "XX000",
                                                                          "razorpay")
    _settle(did)
    with db("hyperchat_app") as conn:  # evaluated: no longer a failure
        assert not conn.execute("SELECT public.payment_accounting_settle_failed(%s, 'bad')", (did,)).fetchone()[0]
    set_accounting("frozen")
    did2, pid2 = _paid(_creator())
    _evidence(did2, pid2, "refund", _ref("refund"), "processed", 2500)
    with db("hyperchat_app") as conn:  # not active: nothing is evaluated, so nothing failed
        assert not conn.execute("SELECT public.payment_accounting_settle_failed(%s, NULL)", (did2,)).fetchone()[0]


def _settle_safely(did: str) -> str | None:
    async def go():
        repo = PaymentRepository(factory(), accounting=True)
        async with repo._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await repo._lock_accounting_state(cur)
            await cur.execute("SELECT 1")
            return await repo._settle_safely(cur, did)
    return run(go())


def test_a_failed_evaluation_keeps_the_delivery_and_the_sweep_evaluates_it_again(monkeypatch):
    did, pid = _paid(_creator())
    _evidence(did, pid, "refund", _ref("refund"), "processed", 2500)

    def broken(*_args, **_kw):
        raise RuntimeError("evaluator bug")
    monkeypatch.setattr("app.payments.repository.accounting.evaluate_in_mode", broken)
    assert _settle_safely(did) == "failed"
    assert len(_alerts("payment_reversal_failed", donation_id=did)) == 1
    assert [b[0] for b in _blocks(did)] == ["evaluation_pending"]
    monkeypatch.undo()
    summary = run(PaymentRepository(factory(), accounting=True).sweep_accounting())
    assert summary["pending"] >= 1 and summary["failed"] == 0
    assert _blocks(did) == []
    with db() as conn:
        assert conn.execute("SELECT applied_reversed_paise FROM public.donation_reversals WHERE donation_id = %s",
                            (did,)).fetchone()[0] == 2500


def test_a_transient_database_error_in_the_settle_is_not_contained(monkeypatch):
    did, pid = _paid(_creator())
    _evidence(did, pid, "refund", _ref("refund"), "processed", 2500)

    def deadlock(*_args, **_kw):
        raise psycopg.errors.DeadlockDetected("deadlock")
    monkeypatch.setattr("app.payments.repository.accounting.evaluate_in_mode", deadlock)
    with pytest.raises(psycopg.errors.DeadlockDetected):
        _settle_safely(did)
    assert _alerts("payment_reversal_failed", donation_id=did) == []


def test_the_sweep_does_nothing_while_accounting_is_disabled_or_not_active():
    assert run(PaymentRepository(factory(), accounting=False).sweep_accounting()) == {
        "pending": 0, "settled": 0, "failed": 0, "inactive": 0, "skipped": 0}
    set_accounting("frozen")
    did, pid = _paid(_creator())
    _evidence(did, pid, "refund", _ref("refund"), "processed", 2500)
    summary = run(PaymentRepository(factory(), accounting=True).sweep_accounting())
    assert summary["inactive"] >= 1 and summary["settled"] == 0
    assert [b[0] for b in _blocks(did)] == ["evaluation_pending"]


def test_the_sweep_counts_a_donation_it_cannot_evaluate_as_skipped_not_settled(monkeypatch):
    """PAY15-D8: an evaluation that answers None (imported or ambiguous provenance) settles nothing: the donation stays
    evaluation_pending, so the summary must not call it settled."""
    did, pid = _paid(_creator())
    _evidence(did, pid, "refund", _ref("refund"), "processed", 2500)

    async def not_v2(self, cur, donation_id):
        return None
    monkeypatch.setattr(PaymentRepository, "_settle_accounting", not_v2)
    summary = run(PaymentRepository(factory(), accounting=True).sweep_accounting())
    assert summary["pending"] >= 1 and summary["skipped"] == summary["pending"] and summary["settled"] == 0
    assert [b[0] for b in _blocks(did)] == ["evaluation_pending"]


# ── the reversal monitor's alerts ───────────────────────────────────────────────

def test_dispute_alerts_are_written_once_per_fact():
    did, pid = _paid(_creator())
    d1 = _ref("dispute")
    _evidence(did, pid, "dispute", d1, "open")
    _reversal_monitor()
    _reversal_monitor()
    [(severity, code, context)] = _alerts("payment_dispute_opened", key=d1)
    assert (severity, code, context["donation_id"], context["phase"]) == ("critical", "dispute_opened", did,
                                                                         "chargeback")
    _evidence(did, pid, "dispute", d1, "lost", deducted=10000, at=1)
    _reversal_monitor()
    _reversal_monitor()
    assert [a[:2] for a in _alerts("payment_dispute_closed", key=d1 + ":lost")] == [("critical", "dispute_lost")]
    assert [a[:2] for a in _alerts("payment_dispute_funds_withdrawn", key=d1)] == [("critical", "funds_withdrawn")]
    d2 = _ref("dispute")
    _evidence(did, pid, "dispute", d2, "open", phase="retrieval")
    _reversal_monitor()
    assert [a[0] for a in _alerts("payment_dispute_opened", key=d2)] == ["error"]  # an inquiry


def test_refund_alert_severity_follows_od3():
    small, spid = _paid(_creator())  # 100.00 INR
    r_small = _ref("refund")
    _evidence(small, spid, "refund", r_small, "processed", 2500)
    full, fpid = _paid(_creator())
    r_full = _ref("refund")
    _evidence(full, fpid, "refund", r_full, "processed", 10000)
    _reversal_monitor()
    assert [a[:2] for a in _alerts("payment_refund_succeeded", key=r_small)] == [("info", "refund_succeeded")]
    assert [a[0] for a in _alerts("payment_refund_succeeded", key=r_full)] == ["error"]
    big, bpid = _paid(_creator())
    r_big = _ref("refund")
    _evidence(big, bpid, "refund", r_big, "processed", 2500)
    _reversal_monitor(threshold=2500)  # at the threshold: error
    assert [a[0] for a in _alerts("payment_refund_succeeded", key=r_big)] == ["error"]
    _evidence(small, spid, "refund", r_small, "failed", 2500, at=1)  # Razorpay ranks processed over failed (0029)
    _reversal_monitor()
    assert _alerts("payment_refund_failed", key=r_small) == []  # a failed-after-success refund is Stripe's (below)


def test_holds_unattributed_evidence_backlog_and_a_closed_gate_are_alerted():
    did, pid = _paid(_creator())
    _evidence(did, pid, "refund", _ref("refund"), "processed", 2500, currency="USD")
    _settle(did)
    stray = _ref("refund")
    _evidence(None, "pay_TESTstray" + secrets.token_hex(4), "refund", stray, "processed", 2500)
    late, lpid = _paid(_creator())
    _evidence_at(late, lpid, "refund", _ref("refund"), "processed", 11, 2500)
    _monitor_ran()
    counts = _reversal_monitor()
    assert counts["payment_reversal_held"] >= 1 and counts["payment_accounting_backlog"] == 1
    assert [a[:2] for a in _alerts("payment_reversal_held", donation_id=did)] == [("error", "H-CURRENCY")]
    assert [a[:2] for a in _alerts("payment_evidence_unattributed", provider_ref=stray)] == [
        ("error", "evidence_unattributed")]
    assert [a[0] for a in _alerts("payment_accounting_backlog")] == ["critical"]
    [(severity, _, context)] = _alerts("payment_payout_gate_closed", provider="razorpay")
    assert severity == "critical" and context["reasons"] == "evaluation_backlog"
    _reversal_monitor()
    assert len(_alerts("payment_payout_gate_closed", provider="razorpay")) == 1  # once per reasons and hour
    assert len(_alerts("payment_reversal_held", donation_id=did)) == 1


def test_a_closed_gate_alerts_once_per_provider_reasons_and_utc_day_and_at_once_when_the_reasons_change():
    """Review fix: the gate-closed alert's key is provider:reasons:UTC date, not the hour. A gate that stays closed
    (Stripe until W8, Razorpay wherever accounting is off) is one critical alert per day, not one per hour; a changed
    reason set is a new key and alerts at once; a new day alerts again."""
    _monitor_ran()
    did, pid = _paid(_creator())
    _evidence_at(did, pid, "refund", _ref("refund"), "processed", 11, 2500)  # a backlog: the gate closes
    days = {datetime.now(UTC).strftime("%Y-%m-%d")}
    _reversal_monitor()
    days.add(datetime.now(UTC).strftime("%Y-%m-%d"))
    [(severity, _, context)] = _alerts("payment_payout_gate_closed", provider="razorpay")
    assert severity == "critical" and context["reasons"] == "evaluation_backlog"
    assert context["key"] in {f"razorpay:evaluation_backlog:{d}" for d in days}  # no hour in it
    for _ in range(2):
        _reversal_monitor()
    assert len(_alerts("payment_payout_gate_closed", provider="razorpay")) == 1  # the same day: nothing more
    _mismatch("account_mismatch")  # the reasons change: a new key, so an alert at once
    _reversal_monitor()
    reasons = sorted(a[2]["reasons"] for a in _alerts("payment_payout_gate_closed", provider="razorpay"))
    assert len(reasons) == 2 and reasons[0] != reasons[1]
    assert all(a[0] == "critical" for a in _alerts("payment_payout_gate_closed", provider="razorpay"))
    with fixture_db() as conn:  # yesterday's alerts are no longer today's key: the next run alerts again
        conn.execute("ALTER TABLE public.system_alerts DISABLE TRIGGER USER")
        conn.execute("UPDATE public.system_alerts SET context = jsonb_set(context, '{key}', to_jsonb("
                     "regexp_replace(context ->> 'key', '[0-9]{4}-[0-9]{2}-[0-9]{2}$', '2000-01-01'))) "
                     "WHERE context ->> 'kind' = 'payment_payout_gate_closed' AND context ->> 'provider' = 'razorpay'")
        conn.execute("ALTER TABLE public.system_alerts ENABLE TRIGGER USER")
    before = len(_alerts("payment_payout_gate_closed", provider="razorpay"))
    _reversal_monitor()
    assert len(_alerts("payment_payout_gate_closed", provider="razorpay")) == before + 1


def test_the_daily_gate_key_changes_no_other_alert_key_nor_the_gate_itself():
    """Owner's condition on the review fix: only payment_payout_gate_closed repeats daily instead of hourly. Every
    other kind keeps its own per-incident key and still fires on a new incident the same day, a failed monitor run
    still alerts per hour, and the gate result and the blocks are the same before and after a monitor run."""
    import re
    with fixture_db() as conn:  # the key of every alert the monitor and its failure path write, as installed
        src = conn.execute("SELECT string_agg(prosrc, ' ' ORDER BY proname) FROM pg_proc WHERE proname IN "
                           "('payment_reversal_monitor', 'payment_reversal_monitor_failed')").fetchone()[0]
    keys = [" ".join(k.split()) for k in re.findall(r"v_key(?: text)? :=\s*(.+?);", src, re.S)]
    assert keys == [
        "r.provider_ref", "r.provider_ref || ':' || r.status", "r.provider_ref", "r.provider_ref", "r.provider_ref",
        "r.donation_id::text || ':' || r.hold || ':' || r.fp",  # held reversals
        "v_hour",  # the evaluation backlog stays hourly
        "r.id::text",  # unattributed evidence
        "r.alert_id::text",  # refund evidence overdue
        "r.provider || ':' || pg_catalog.array_to_string(r.reasons, ',') || ':' || v_day",  # the gate: the only change
        "r.provider_payment_id || '/' || r.amount_refunded::text",  # 0085: a reconciliation mismatch (its own key)
        "'reversal_monitor:' || pg_catalog.to_char( pg_catalog.date_trunc('hour', pg_catalog.now() AT TIME ZONE "
        "'UTC'), 'YYYY-MM-DD\"T\"HH24\"Z\"')",  # a failed monitor run: still per hour
    ]
    _monitor_ran()
    did, pid = _paid(_creator())
    d1 = _ref("dispute")
    _evidence(did, pid, "dispute", d1, "open")
    _reversal_monitor()
    gate_before = _gate()
    assert len(_alerts("payment_dispute_opened", key=d1)) == 1
    # later the same day: a new dispute, a new refund and new unattributed evidence each alert at once
    d2 = _ref("dispute")
    r1 = _ref("refund")
    stray = _ref("refund")
    _evidence(did, pid, "dispute", d2, "open")
    _evidence(did, pid, "refund", r1, "processed", 2500)
    _evidence(None, "pay_TESTstray" + secrets.token_hex(4), "refund", stray, "processed", 2500)
    _reversal_monitor()
    assert len(_alerts("payment_dispute_opened", key=d2)) == 1
    assert len(_alerts("payment_refund_succeeded", key=r1)) == 1
    assert len(_alerts("payment_evidence_unattributed", provider_ref=stray)) == 1
    assert len(_alerts("payment_dispute_opened", key=d1)) == 1  # and the old one is not repeated
    # the monitor writes alerts only: a run with nothing new leaves the gate and the block rows exactly as they were
    before = (_gate(), _blocks(did))
    _reversal_monitor()
    assert (_gate(), _blocks(did)) == before
    assert gate_before["stripe"] == _gate()["stripe"]
    # a monitor failure alerts, and a second one in the same hour does not (unchanged)
    with fixture_db() as conn:
        assert conn.execute("SELECT public.payment_reversal_monitor_failed('first')").fetchone()[0]
        assert not conn.execute("SELECT public.payment_reversal_monitor_failed('second')").fetchone()[0]


def test_a_negative_threshold_is_refused():
    with pytest.raises(psycopg.errors.InvalidParameterValue):
        _reversal_monitor(-1)


# ── OD-12: the creator's dispute flag ───────────────────────────────────────────

def test_the_dispute_flag_reads_the_evidence_even_while_accounting_is_off():
    set_accounting("frozen")
    did, pid = _paid(_creator())
    sql = (f"SELECT {figures.REVERSAL_FLAG} FROM public.donations d {figures.REVERSAL_JOIN} WHERE d.id = %s")
    with db() as conn:
        assert conn.execute(sql, (did,)).fetchone()[0] is None
    d1 = _ref("dispute")
    _evidence(did, pid, "dispute", d1, "open")
    with db() as conn:
        assert conn.execute(sql, (did,)).fetchone()[0] == "dispute_open"
    _evidence(did, pid, "dispute", d1, "won", at=1)
    with db() as conn:
        assert conn.execute(sql, (did,)).fetchone()[0] is None


# ── OD-7 through the webhook route ──────────────────────────────────────────────

def test_a_signed_refund_whose_evaluation_fails_is_recorded_and_blocks_the_donation(client, monkeypatch):  # noqa: F811
    _accounting_on(client)
    _, out, payment = paid(client, "authtest-w4b-route")

    def broken(*_args, **_kw):
        raise ValueError("evaluator bug")
    monkeypatch.setattr("app.payments.repository.accounting.evaluate_in_mode", broken)
    raw = integrity_body("refund.processed", ref="rfnd_TESTw4broute", payment_id=payment.id,
                         order_id=out["razorpay_order_id"], amount=2500)
    assert post(client, raw, "authtest-w4b-route-1").json() == {"status": "integrity_recorded"}
    with db() as conn:
        did = conn.execute("SELECT id::text FROM public.donations WHERE order_id = %s", (out["order_id"],)).fetchone()[0]
        assert conn.execute("SELECT count(*) FROM public.payment_integrity_events WHERE provider_ref = "
                            "'rfnd_TESTw4broute'").fetchone()[0] == 1  # the evidence is kept
    assert [b[0] for b in _blocks(did)] == ["evaluation_pending"]
    assert [a[:2] for a in _alerts("payment_reversal_failed", donation_id=did)] == [("critical", "evaluation_failed")]
