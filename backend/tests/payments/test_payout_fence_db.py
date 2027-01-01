"""#353 (migration 0097): the L2 payout fence and LB-0090 construction-time block enforcement.

Owner 12-13: the L2 race fix and LB-0090 are MANDATORY. A payout block is derived from source facts (0084), so every
relation the block, gate and figures predicates read carries a statement trigger that takes the payout lock SHARED; every
payout action takes it EXCLUSIVE first (ledger_payout_lock). Tests T1-T9 and C1-C4 are those of
PR353-CANCELLATION-AND-L2-PROPOSAL-20261213.md (§0, §2.5); the race tests hold one side's transaction open and assert in
pg_locks that the other side waits."""

import re
import secrets
import threading
import time

import psycopg
import pytest

from app.payments.payouts import walk
from tests.integration import fixture_db, requires_db, db
from tests.payments.test_accounting_db import _paid
from tests.payments.test_ledger_db import LEDGER, as_role
from tests.payments.test_ledger_payout_db import _admin, _build, _now
from tests.payments.test_ledger_stripe_db import _stripe_paid
from tests.payments.test_payout_batches_db import (  # noqa: F401 (confirmed, policy, api: the fixtures)
    _admin_session, _age_event, _approve, _batch, _close, _creator, _digest, _earn, _events, _export, _post_with,
    _prepare, _voided, _written,
    confirmed, gate_open, policy)
from tests.payments.test_reversals_b_db import _monitor_ran
from tests.stepup.test_mfa_api import ceremony
from tests.stepup.test_sec_a_f_db import GRANT, api  # noqa: F401 (api: the fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
KEY = 1887003233  # 'pyba'
FENCE = "public.payout_source_fence()"
ACTIONS = ("ledger_payout_walk_prepare", "ledger_payout_batch_close", "ledger_payout_batch_approve",
           "ledger_payout_batch_reject", "ledger_payout_manifest_build", "ledger_payout_export_batch")
ROOTS = ("payment_payout_block_rows", "payment_payout_gate", "payout_blocks_in_force", "payment_stripe_coverage",
         "payment_razorpay_coverage",
         "ledger_payout_figures")
WAITING = ("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND classid = %s AND objid = 0 "
           "AND objsubid = 2 AND NOT granted")


def _waiting(n: int = 1, timeout: float = 10.0) -> bool:
    """True once n sessions wait for the payout key (shared or exclusive)."""
    end = time.monotonic() + timeout
    with fixture_db() as conn:
        while time.monotonic() < end:
            if conn.execute(WAITING, (KEY,)).fetchone()[0] >= n:
                return True
            time.sleep(0.05)
    return False


def _dispute(conn, did: str, pid: str) -> None:
    """An open chargeback for a paid donation, on `conn` (its transaction may stay open): a 0084 block."""
    wid = conn.execute(
        "INSERT INTO public.payment_webhook_events (event_id, event_type, account, provider_payment_id, donation_id, "
        "outcome, received_at, body_sha256, signed_account) VALUES (%s, 'payment.dispute.created', 'primary', %s, %s, "
        "'integrity_recorded', now(), sha256(convert_to(gen_random_uuid()::text, 'UTF8')), 'primary') RETURNING id",
        ("authtest-fence-" + secrets.token_hex(6), pid, did)).fetchone()[0]
    conn.execute(
        "INSERT INTO public.payment_integrity_events (webhook_event_id, donation_id, match_type, account, kind, "
        "event_type, provider_ref, provider_payment_id, phase, status, amount_paise, currency, consistent, "
        "received_at, recorded_at) VALUES (%s, %s, 'payment', 'primary', 'dispute', 'payment.dispute.created', %s, %s, "
        "'chargeback', 'open', 10000, 'INR', true, now(), now())", (wid, did, "disp_" + secrets.token_hex(6), pid))


class _Run(threading.Thread):
    """Runs fn in a thread and keeps its result or exception."""

    def __init__(self, fn):
        super().__init__(daemon=True)
        self.fn, self.result, self.error = fn, None, None
        self.start()

    def run(self):
        try:
            self.result = self.fn()
        except BaseException as exc:  # noqa: BLE001 (re-raised by value())
            self.error = exc

    def value(self, timeout: float = 30.0):
        self.join(timeout)
        assert not self.is_alive(), "the thread did not finish"
        if self.error is not None:
            raise self.error
        return self.result


def _batch_of(*sids) -> tuple[int, str]:
    """One period with an instruction per creator, closed: (batch id, as_of)."""
    as_of = _now()
    for sid in sids:
        assert _build(sid, as_of)[0] == "instructed"
    result, batch = _close(as_of)
    assert result == "closed", result
    return batch, as_of


def _manifest_body(batch: int) -> str:
    with fixture_db() as conn:
        return conn.execute("SELECT body FROM public.ledger_payout_manifests WHERE batch_id = %s",
                            (batch,)).fetchone()[0]


# ── C1-C4: construction (LB-0090) ────────────────────────────────────────────────

def test_c1_the_build_excludes_a_blocked_creator_voids_once_and_never_manifests_it(api, policy):  # noqa: F811
    blocked, _ = _creator()
    clean, _ = _creator()
    _earn(blocked)
    _earn(clean)
    did, pid = _paid(blocked, 100)  # a later payment with an open chargeback: a 0084 block on the creator
    with fixture_db() as conn:
        _dispute(conn, did, pid)
    batch, as_of = _batch_of(blocked, clean)
    with fixture_db() as conn:
        lines = dict(conn.execute("SELECT streamer_id::text, excluded_reason FROM public.ledger_payout_batch_lines "
                                  "WHERE batch_id = %s", (batch,)).fetchall())
        voids = conn.execute("SELECT v.reason FROM public.ledger_payout_instruction_voids v JOIN "
                             "public.ledger_payout_batch_lines l ON l.instruction_id = v.instruction_id "
                             "WHERE l.batch_id = %s", (batch,)).fetchall()
        counts = conn.execute("SELECT line_count, excluded_count FROM public.ledger_payout_batches WHERE id = %s",
                              (batch,)).fetchone()
    assert lines == {blocked: "payout_block", clean: None} and counts == (1, 1)
    assert voids == [(f"payout batch {batch}: payout_block",)]  # exactly once: the amount stays owed
    assert _voided(blocked) == 1 and _voided(clean) == 0
    assert _close(as_of)[0] == "not_after_latest" and _voided(blocked) == 1  # a re-run writes nothing more
    a, ha, auth, owner = _admin_session(api, "fence-c1")
    policy(owner)
    assert _approve(a, ha, auth, batch, _digest(batch)).json()["result"] == "approved"  # the rest goes on
    assert _post_with(a, ha, auth, "payout.manifest.export", batch, {}, "manifest", None).status_code == 200
    body = _manifest_body(batch)
    assert clean in body and blocked not in body


def test_c1_a_creator_whose_provider_gate_is_closed_is_excluded_as_payout_gate_closed():
    stripe_creator, _ = _creator()
    clean, _ = _creator()
    _earn(stripe_creator)
    _earn(clean)
    _stripe_paid(stripe_creator, "100", "INR")  # a paid V2 Stripe donation; the Stripe capture monitor failed
    with fixture_db() as conn:
        conn.execute("SELECT public.payment_monitor_heartbeat('stripe', false, 0, 0, 'monitor_error', NULL, NULL)")
        gates = dict(conn.execute("SELECT provider, ok FROM public.payment_payout_gate()").fetchall())
    assert gates == {"razorpay": True, "stripe": False}
    batch, _ = _batch_of(stripe_creator, clean)
    with fixture_db() as conn:
        lines = dict(conn.execute("SELECT streamer_id::text, excluded_reason FROM public.ledger_payout_batch_lines "
                                  "WHERE batch_id = %s", (batch,)).fetchall())
    assert lines == {stripe_creator: "payout_gate_closed", clean: None} and _voided(stripe_creator) == 1


def _rows() -> tuple:
    with fixture_db() as conn:
        return conn.execute(
            "SELECT (SELECT count(*) FROM public.ledger_payout_batches), (SELECT count(*) FROM "
            "public.ledger_payout_batch_lines), (SELECT count(*) FROM public.ledger_payout_batch_events), "
            "(SELECT count(*) FROM public.ledger_payout_instruction_voids), "
            "(SELECT count(*) FROM public.ledger_payout_instructions)").fetchone()


def test_c2_a_closed_gate_refuses_the_build_and_the_walk_and_writes_nothing():
    sid, _ = _creator()
    _earn(sid)
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    _monitor_ran(ok=False)  # the capture monitor failed: closed for every provider
    before = _rows()
    assert _close(as_of) == ("payout_gate_closed", None)
    assert _rows() == before  # no batch, line, event or void
    sid2, _ = _creator()
    _earn(sid2)
    out = []
    with as_role(LEDGER) as conn:
        assert walk(conn, _now(), out=_Out(out)) == 2
    assert _rows() == before and "payout gate is closed" in "".join(out)  # the walker did not even prepare
    _monitor_ran()  # open again: the same as_of closes, the creator included (the re-run is idempotent)
    result, batch = _close(as_of)
    assert result == "closed" and _voided(sid) == 0
    with as_role(LEDGER) as conn:
        assert walk(conn, _now(), out=_Out(out)) == 0  # the next walk recovers


class _Out:
    def __init__(self, buf: list):
        self.buf = buf

    def write(self, text: str):
        self.buf.append(text)

    def flush(self):
        pass


def test_c3_a_block_written_before_the_close_commits_is_seen_by_the_close():
    """Writer first: the close waits for the uncommitted block, then excludes the creator."""
    sid, _ = _creator()
    _earn(sid)
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    did, pid = _paid(sid, 100)
    with fixture_db() as w:
        w.execute("BEGIN")
        _dispute(w, did, pid)  # holds the fence (shared), not committed
        close = _Run(lambda: _close(as_of))
        assert _waiting(), "the close did not wait for the writer"
        assert close.is_alive()
        w.execute("COMMIT")
    result, batch = close.value()
    with fixture_db() as conn:
        reason = conn.execute("SELECT excluded_reason FROM public.ledger_payout_batch_lines WHERE batch_id = %s",
                              (batch,)).fetchone()[0]
    assert result == "closed" and reason == "payout_block" and _voided(sid) == 1


def test_c4_a_block_written_while_the_close_holds_the_lock_waits_and_approval_then_refuses(api, policy):  # noqa: F811
    """Close first: the writer waits for the close; the creator was clean at the build, so the next stage refuses."""
    sid, _ = _creator()
    _earn(sid)
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    did, pid = _paid(sid, 100)
    with as_role(LEDGER) as p:
        p.execute("BEGIN")
        result, batch = p.execute("SELECT o_result, o_batch_id FROM public.ledger_payout_batch_close(%s)",
                                  (as_of,)).fetchone()
        assert result == "closed"

        def write():
            with fixture_db() as w:
                _dispute(w, did, pid)

        writer = _Run(write)
        assert _waiting(), "the writer did not wait for the close"
        p.execute("COMMIT")
    writer.value()
    a, ha, auth, owner = _admin_session(api, "fence-c4")
    policy(owner)
    r = _approve(a, ha, auth, batch, _digest(batch))
    assert r.status_code == 409 and r.json()["code"] == "payout_block", r.text


def test_reject_and_rebuild_excludes_the_blocked_creator_in_a_new_batch_only(api, policy):  # noqa: F811
    """A block after the build holds the whole batch; the owner rejects it, and the next walk's NEW batch excludes the
    blocked creator and includes the rest under new instructions. The old lines are never edited."""
    blocked, _ = _creator()
    clean, _ = _creator()
    _earn(blocked)
    _earn(clean)
    batch, _ = _batch_of(blocked, clean)
    with fixture_db() as conn:
        old = conn.execute("SELECT md5(string_agg(l::text, ',' ORDER BY instruction_id)) FROM "
                           "public.ledger_payout_batch_lines l WHERE batch_id = %s", (batch,)).fetchone()[0]
    did, pid = _paid(blocked, 100)
    with fixture_db() as conn:
        _dispute(conn, did, pid)
    a, ha, auth, owner = _admin_session(api, "fence-rr")
    policy(owner)
    assert _approve(a, ha, auth, batch, _digest(batch)).json()["code"] == "payout_block"
    reason = "a block appeared after the build"
    r = _post_with(a, ha, auth, "payout.batch.reject", batch, {"reason": reason}, "reject", {"reason": reason})
    assert r.status_code == 200 and r.json()["voided"] == 2, r.text
    batch2, _ = _batch_of(blocked, clean)
    with fixture_db() as conn:
        lines = dict(conn.execute("SELECT streamer_id::text, excluded_reason FROM public.ledger_payout_batch_lines "
                                  "WHERE batch_id = %s", (batch2,)).fetchall())
        assert conn.execute("SELECT md5(string_agg(l::text, ',' ORDER BY instruction_id)) FROM "
                            "public.ledger_payout_batch_lines l WHERE batch_id = %s", (batch,)).fetchone()[0] == old
        assert conn.execute("SELECT count(*) FROM public.ledger_payout_batch_lines a JOIN "
                            "public.ledger_payout_batch_lines b ON a.instruction_id = b.instruction_id "
                            "WHERE a.batch_id = %s AND b.batch_id = %s", (batch, batch2)).fetchone()[0] == 0
    assert lines == {blocked: "payout_block", clean: None}
    assert _approve(a, ha, auth, batch2, _digest(batch2)).json()["result"] == "approved"


# ── T1-T3: approval, manifest, export and re-delivery never miss a block committed during them ──

def _staged(api, policy, stage: str, tag: str):  # noqa: F811
    """A one-creator batch brought to just before `stage`; returns (step, sid, batch)."""
    sid, _ = _creator()
    batch = _batch(sid)
    a, ha, auth, owner = _admin_session(api, tag)
    policy(owner)
    steps = {"approve": lambda: _approve(a, ha, auth, batch, _digest(batch)),
             "manifest": lambda: _post_with(a, ha, auth, "payout.manifest.export", batch, {}, "manifest", None),
             "export": lambda: _export(a, ha, auth, batch),
             "redeliver": lambda: _export(a, ha, auth, batch)}
    for name, step in steps.items():
        if name == stage:
            break
        assert step().status_code == 200, name
    return steps[stage], sid, batch


@pytest.mark.parametrize("stage", ["approve", "manifest", "export", "redeliver"])
def test_t1_writer_first_the_action_waits_and_then_refuses(api, policy, stage):  # noqa: F811
    step, sid, batch = _staged(api, policy, stage, f"fence-t1-{stage}")
    before = _written(batch)
    did, pid = _paid(sid, 100)
    with fixture_db() as w:
        w.execute("BEGIN")
        _dispute(w, did, pid)
        action = _Run(step)
        assert _waiting(), "the payout action did not wait for the uncommitted block"
        w.execute("COMMIT")
    r = action.value()
    assert r.status_code == 409 and r.json()["code"] == "payout_block", r.text
    assert _written(batch) == before  # no event, manifest, export or delivery; the grant was not spent


def test_t2_action_first_the_writer_waits_and_every_later_step_refuses(api, policy):  # noqa: F811
    """Export first: it holds the lock (queued behind a holder here, so the order is certain), the writer queues behind
    it, the export commits, then the block commits. The export stands (it was clean at its decision) and every later
    step refuses: the re-delivery answers payout_block."""
    step, sid, batch = _staged(api, policy, "export", "fence-t2")
    did, pid = _paid(sid, 100)
    with fixture_db() as holder:
        holder.execute("BEGIN")
        holder.execute("SELECT public.ledger_payout_lock()")
        export = _Run(step)
        assert _waiting(1), "the export did not queue"

        def write():
            with fixture_db() as w:
                _dispute(w, did, pid)

        writer = _Run(write)
        assert _waiting(2), "the writer did not queue behind the export"
        holder.execute("COMMIT")
    r = export.value()
    assert r.status_code == 200 and r.headers["x-export-result"] == "exported", r.text
    writer.value()
    assert _written(batch)[2] == 1  # the export row exists, and the block is now in force
    r = step()  # a re-delivery
    assert r.status_code == 409 and r.json()["code"] == "payout_block", r.text


def _fenced() -> list[str]:
    with fixture_db() as conn:
        return [r[0] for r in conn.execute(
            "SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid WHERE t.tgfoid = %s::regprocedure "
            "ORDER BY 1", (FENCE,)).fetchall()]


@pytest.mark.parametrize("table", ["donation_accounting_evaluations", "donation_reversals", "donations",
                                   "ledger_adjustments", "ledger_creator_reserve_events", "ledger_entries",
                                   "ledger_fx_settlements", "payment_recovery_events",
                                   "ledger_fx_share_settlements", "ledger_payout_instruction_voids",
                                   "ledger_settlement_lines", "ledger_settlement_matches", "ledger_settlement_receipts",
                                   "ledger_payout_batch_events", "ledger_payout_batch_lines",
                                   "ledger_payout_instruction_donations", "ledger_payout_instruction_shares",
                                   "ledger_payout_instructions", "ledger_payout_rules", "payment_accounting_state",
                                   "payment_evidence_mismatch_resolutions", "payment_integrity_events",
                                   "payment_monitor_runs", "payment_reversal_monitor_runs", "payment_webhook_events",
                                   "stripe_charge_snapshots", "stripe_reconciler_findings",
                                   "stripe_reconciler_resolutions", "stripe_reconciler_last_seen",
                                   "razorpay_reconciler_runs", "payment_owner_reversal_records",
                                   "payment_full_check_marks", "provider_case_reports", "provider_case_answers",
                                   "provider_case_ends"])
def test_t3_any_write_to_each_source_relation_holds_off_a_payout_action(table):
    """Every source relation's writers take the fence, whatever they write (even a statement touching no row)."""
    assert table in _fenced()
    with fixture_db() as w:
        w.execute("BEGIN")
        w.execute(f"DELETE FROM public.{table} WHERE false")
        with fixture_db() as p:
            p.execute("SET lock_timeout = '300ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                p.execute("SELECT public.ledger_payout_lock()")
        w.execute("COMMIT")
    with fixture_db() as p:
        p.execute("SELECT public.ledger_payout_lock()")  # free again


@pytest.mark.parametrize("fact", ["failed_monitor", "accounting_frozen", "mismatch_event"])
def test_t3_a_gate_closing_fact_committed_during_an_export_is_not_missed(api, policy, fact):  # noqa: F811
    step, _, batch = _staged(api, policy, "export", f"fence-t3-{fact}")
    before = _written(batch)
    with fixture_db() as w:
        w.execute("BEGIN")
        if fact == "failed_monitor":
            w.execute("SELECT public.payment_monitor_heartbeat('razorpay', false, 0, 0, 'monitor_error', NULL, NULL)")
        elif fact == "accounting_frozen":
            w.execute("SELECT public.payment_accounting_set_state('frozen', NULL, 'test-fixture', "
                      "'test fixture: frozen mid-export', NULL)")  # the fixture leaves it frozen afterwards anyway
        else:
            w.execute("INSERT INTO public.payment_webhook_events (event_id, event_type, account, provider, outcome, "
                      "received_at, body_sha256, signed_account) VALUES (%s, 'refund.processed', 'primary', "
                      "'razorpay', 'integrity_mismatch', now(), sha256(convert_to(gen_random_uuid()::text, 'UTF8')), "
                      "'primary')", ("authtest-fence-" + secrets.token_hex(6),))
        action = _Run(step)
        assert _waiting(), "the export did not wait"
        w.execute("COMMIT")
    r = action.value()
    assert r.status_code == 409 and r.json()["code"] in ("payout_gate_closed", "blocks_present"), r.text
    assert _written(batch) == before


# ── T4-T9 ────────────────────────────────────────────────────────────────────────

def _closure(roots) -> set[str]:
    """The base tables `roots` read, over the CURRENT catalog: views through pg_depend, functions through their text."""
    seen, tables, todo = set(), set(), list(roots)
    with fixture_db() as conn:
        while todo:
            name = todo.pop()
            if name in seen:
                continue
            seen.add(name)
            kind = conn.execute("SELECT relkind FROM pg_class WHERE oid = to_regclass('public.' || %s)",
                                (name,)).fetchone()
            if kind and kind[0] in ("r", "p"):
                tables.add(name)
            elif kind and kind[0] in ("v", "m"):
                todo += [r[0] for r in conn.execute(
                    "SELECT DISTINCT c.relname FROM pg_rewrite r JOIN pg_depend d ON d.objid = r.oid AND "
                    "d.classid = 'pg_rewrite'::regclass AND d.refclassid = 'pg_class'::regclass JOIN pg_class c ON "
                    "c.oid = d.refobjid WHERE r.ev_class = to_regclass('public.' || %s) AND d.refobjid <> r.ev_class "
                    "AND c.relnamespace = 'public'::regnamespace", (name,)).fetchall()]
            else:
                bodies = conn.execute("SELECT pg_get_functiondef(p.oid) FROM pg_proc p WHERE pronamespace = "
                                      "'public'::regnamespace AND proname = %s", (name,)).fetchall()
                assert bodies, f"public.{name} is neither a relation nor a function"
                for (body,) in bodies:
                    todo += re.findall(r"public\.([a-z_0-9]+)", body)
    return tables


def test_t4_the_fence_is_on_exactly_the_relations_the_block_gate_and_figures_predicates_read():
    """A migration that adds a source without the fence, or leaves the fence on a relation nothing reads, fails here."""
    assert sorted(_closure(ROOTS)) == _fenced()
    with fixture_db() as conn:  # every fence trigger: AFTER, per statement, insert/update/delete/truncate, enabled
        assert conn.execute("SELECT count(*) FROM pg_trigger WHERE tgfoid = %s::regprocedure AND (tgtype <> 60 "
                            "OR tgenabled <> 'O' OR tgattr <> '')", (FENCE,)).fetchone()[0] == 0


def test_t5_a_payout_action_outside_read_committed_raises_and_writes_nothing():
    sid, _ = _creator()
    _earn(sid)
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    before = _rows()
    for level in ("REPEATABLE READ", "SERIALIZABLE"):
        with as_role(LEDGER) as conn:
            conn.execute(f"BEGIN ISOLATION LEVEL {level}")
            with pytest.raises(psycopg.errors.InvalidTransactionState, match="READ COMMITTED"):
                conn.execute("SELECT * FROM public.ledger_payout_batch_close(%s)", (as_of,))
            conn.execute("ROLLBACK")
    assert _rows() == before


def test_t6_a_long_writer_makes_the_action_refuse_busy_and_write_nothing(api, policy):  # noqa: F811
    """The helper bounds the wait (5 s) whatever the caller set; the route answers 503 busy, the grant unspent."""
    step, _, batch = _staged(api, policy, "export", "fence-t6")
    before = _written(batch)
    with fixture_db() as w:
        w.execute("BEGIN")
        w.execute("INSERT INTO public.payment_reversal_monitor_runs (ok) VALUES (true)")  # holds the fence
        with fixture_db() as p:  # a stricter caller timeout is kept
            p.execute("SET lock_timeout = '200ms'")
            t0 = time.monotonic()
            with pytest.raises(psycopg.errors.LockNotAvailable):
                p.execute("SELECT public.ledger_payout_lock()")
            assert time.monotonic() - t0 < 3
        t0 = time.monotonic()
        r = step()  # the API sets no timeout: the helper's 5 s applies
        assert r.status_code == 503 and r.json()["code"] == "busy", r.text
        assert 4 < time.monotonic() - t0 < 15
        w.execute("COMMIT")
    assert _written(batch) == before
    assert step().status_code == 200  # the same grant flow works once the writer is gone


def test_t7_lock_discipline_is_static():
    """Only the helper takes the payout key exclusive and only the fence takes it shared; every payout action's first
    reference to anything is the helper (so every block and gate read follows the lock); no payout action locks a row
    of a source relation."""
    with fixture_db() as conn:
        bodies = dict(conn.execute("SELECT p.proname, pg_get_functiondef(p.oid) FROM pg_proc p WHERE pronamespace = "
                                   "'public'::regnamespace AND prokind = 'f' AND pg_get_functiondef(p.oid) LIKE %s",
                                   (f"%{KEY}%",)).fetchall())
        actions = dict(conn.execute("SELECT p.proname, pg_get_functiondef(p.oid) FROM pg_proc p WHERE pronamespace = "
                                    "'public'::regnamespace AND proname = ANY(%s)", (list(ACTIONS),)).fetchall())
    assert set(bodies) == {"ledger_payout_lock", "payout_source_fence"}, sorted(bodies)
    assert re.findall(r"pg_advisory\w*\([^)]*\)", bodies["ledger_payout_lock"]) == [
        f"pg_advisory_xact_lock({KEY}, 0)"]
    assert re.findall(r"pg_advisory\w*\([^)]*\)", bodies["payout_source_fence"]) == [
        f"pg_advisory_xact_lock_shared({KEY}, 0)"]
    assert set(actions) == set(ACTIONS)
    for name, body in actions.items():
        code = body.split("$function$")[1].split("BEGIN", 1)[1]  # the statements (DECLARE names row types only)
        assert re.search(r"public\.\w+", code).group(0) == "public.ledger_payout_lock", name
        assert code.count("public.ledger_payout_lock()") == 1, name
        assert not re.search(r"\bFOR\s+(NO\s+KEY\s+)?(UPDATE|SHARE)\b|pg_advisory", code, re.I), name


def _approve_sql(batch: int, digest: str) -> str:
    with db("hyperchat_app") as conn:  # no grant: the definer locks, reads every block, then refuses
        return conn.execute("SELECT o_result FROM public.ledger_payout_batch_approve(%s, %s)",
                            (batch, digest)).fetchone()[0]


def test_t8_no_deadlock_between_payout_actions_and_webhook_style_writers(policy):  # noqa: F811
    """Payout actions (lock, then every block and gate read) interleaved with writers that lock a donation row first
    and then write evidence (the shape of a webhook receive), plus monitor heartbeats: no 40P01 anywhere, and every
    action answers a known refusal."""
    sid, _ = _creator()
    batch = _batch(sid)
    digest = _digest(batch)
    policy(_admin())
    did, pid = _paid(sid, 100)
    errors, answers, stop = [], [], time.monotonic() + 20

    def writer():
        for _ in range(60):
            if time.monotonic() > stop:
                return
            try:
                with fixture_db() as w, w.transaction():
                    w.execute("SELECT 1 FROM public.donations WHERE id = %s FOR UPDATE", (did,))
                    _dispute(w, did, pid)
            except psycopg.Error as exc:
                errors.append(exc)

    def monitor():
        for _ in range(60):
            if time.monotonic() > stop:
                return
            try:
                _monitor_ran()
            except psycopg.Error as exc:
                errors.append(exc)

    def action():
        for _ in range(60):
            if time.monotonic() > stop:
                return
            try:
                answers.append(_approve_sql(batch, digest))
                with fixture_db() as p, p.transaction():
                    p.execute("SELECT public.ledger_payout_lock()")
                    answers.append(p.execute("SELECT public.ledger_payout_batch_payment_block(%s)",
                                             (batch,)).fetchone()[0])
            except psycopg.Error as exc:
                errors.append(exc)

    threads = [_Run(f) for f in (writer, writer, monitor, action, action)]
    for t in threads:
        t.value(timeout=120)
    assert not [e for e in errors if isinstance(e, psycopg.errors.DeadlockDetected)], errors
    assert not errors, errors
    assert answers and set(answers) <= {"payout_block", "payout_gate_closed", "step_up_required", None}
    assert "payout_block" in answers


def test_t9_a_decision_after_a_long_wait_refuses_busy():
    """The gate's clocks read now(): a payout action whose transaction is older than the bound refuses (the default
    is 30 s; the helper accepts a shorter bound only)."""
    with fixture_db() as p:
        p.execute("BEGIN")
        p.execute("SELECT pg_sleep(1.2)")
        with pytest.raises(psycopg.errors.LockNotAvailable, match="payout_busy"):
            p.execute("SELECT public.ledger_payout_lock(interval '1 second')")
        p.execute("ROLLBACK")
        p.execute("BEGIN")
        p.execute("SELECT pg_sleep(1.2)")
        p.execute("SELECT public.ledger_payout_lock(interval '1 hour')")  # capped at 30 s, not lengthened: passes
        p.execute("ROLLBACK")


def test_the_helper_and_the_fence_are_owner_only():
    with fixture_db() as conn:
        for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_ledger", "hyperchat_readonly",
                     "hyperchat_paymonitor", "hyperchat_payrecovery", "hyperchat_ledger_poster"):
            for fn in ("public.ledger_payout_lock(interval)", FENCE):
                assert not conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                                        (role, fn)).fetchone()[0], (role, fn)
        assert conn.execute("SELECT proconfig FROM pg_proc WHERE oid = 'public.ledger_payout_lock(interval)'"
                            "::regprocedure").fetchone()[0] == ["search_path=pg_catalog, pg_temp"]


# ── owner decisions 12-13 (proposal §6): writer coverage, owner-only reject, exported immutability, fail closed ──

RUNTIME = ("hyperchat_app", "hyperchat_worker", "hyperchat_ledger", "hyperchat_readonly", "hyperchat_paymonitor",
           "hyperchat_payrecovery", "hyperchat_ledger_poster")
_WRITE = re.compile(r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|TRUNCATE(?:\s+TABLE)?|MERGE\s+INTO|COPY)\s+(?:ONLY\s+)?"
                    r"(?:public\.)?([a-z_0-9]+)", re.I)


def test_every_payout_block_writer_takes_the_payout_lock_shared():
    """Decision 1: every function and trigger in the catalog that writes a relation the block, gate or figures
    predicates read (payout_blocks_in_force's closure included) writes a FENCED relation, so its statement takes the
    payout lock SHARED. The fence is a table trigger, so app SQL outside any function participates too. A writer added
    later on a new source relation, or a function that switches triggers off, fails here."""
    sources = _closure(ROOTS)
    assert _closure(("payout_blocks_in_force",)) <= sources
    with fixture_db() as conn:
        bodies = conn.execute("SELECT p.proname, pg_get_functiondef(p.oid) FROM pg_proc p WHERE p.pronamespace = "
                              "'public'::regnamespace AND p.prokind = 'f'").fetchall()
        bypass = [r[0] for r in conn.execute(
            "SELECT r FROM unnest(%s::text[]) r WHERE has_parameter_privilege(r, 'session_replication_role', 'SET')",
            (list(RUNTIME),)).fetchall()]
    writers: dict[str, set[str]] = {}
    for name, body in bodies:
        for target in _WRITE.findall(body):
            if target in sources:
                writers.setdefault(name, set()).add(target)
    # the known writers of each kind of source fact are found (the enumeration itself works)
    assert {"payment_monitor_heartbeat", "payment_accounting_set_state", "ledger_payout_batch_reject",
            "ledger_payout_batch_close"} <= set(writers), sorted(writers)
    fenced = set(_fenced())
    assert {w: sorted(t - fenced) for w, t in writers.items() if t - fenced} == {}
    # nothing can skip the fence: no ALL/USER trigger switch-off, no fence trigger disabled by name (0031's backfill
    # disables two of its own named triggers only), no replica mode
    skip = r"session_replication_role|DISABLE\s+TRIGGER\s+(?:ALL|USER|[a-z_0-9]*_payout_fence)\b"
    assert [n for n, body in bodies if re.search(skip, body, re.I)] == []
    assert bypass == []  # no runtime role may switch triggers off for its session


def _grant_row(grant: str) -> tuple:
    with fixture_db() as conn:
        return conn.execute("SELECT id, user_id, session_id, action, target, params_hash, consumed_at FROM "
                            "public.stepup_grants WHERE id = %s", (grant,)).fetchone()


def _stage_for_reject(api, policy, stage: str, tag: str):  # noqa: F811
    """A one-creator batch at `stage` (open, approved or manifested), the owner recorded: (owner session, sid, batch)."""
    sid, _ = _creator()
    batch = _batch(sid)
    a, ha, auth, owner = _admin_session(api, tag)
    policy(owner)
    if stage in ("approved", "manifested"):
        assert _approve(a, ha, auth, batch, _digest(batch)).json()["result"] == "approved"
    if stage == "manifested":
        assert _post_with(a, ha, auth, "payout.manifest.export", batch, {}, "manifest", None).status_code == 200
    return (a, ha, auth, owner), sid, batch


@pytest.mark.parametrize("stage", ["open", "approved", "manifested"])
def test_reject_is_owner_only_at_the_route_for_every_batch_before_export(api, policy, stage):  # noqa: F811
    """Decision 2: another administrator with a valid payout.batch.reject passkey grant is refused (403 not_owner)
    for an open, approved or manifested batch; nothing is written and the grant stays unspent. The owner's reject
    records actor, grant and reason and voids the batch."""
    (a, ha, auth, owner), sid, batch = _stage_for_reject(api, policy, stage, f"fence-ro-{stage}")
    b, hb, auth_b, _ = _admin_session(api, f"fence-ro-x-{stage}")
    reason = "the owner alone rejects payout batches"
    before = _written(batch)
    grant = ceremony(b, hb, auth_b, "payout.batch.reject", f"payout-batch:{batch}", {"reason": reason})["grant_id"]
    r = b.post(f"/api/v1/admin/payouts/batches/{batch}/reject", json={"reason": reason}, headers={**hb, GRANT: grant})
    assert r.status_code == 403 and r.json()["code"] == "not_owner", r.text
    assert _written(batch) == before and _voided(sid) == 0 and _grant_row(grant)[6] is None
    r = _post_with(a, ha, auth, "payout.batch.reject", batch, {"reason": reason}, "reject", {"reason": reason})
    assert r.status_code == 200 and r.json()["voided"] == 1, r.text
    with fixture_db() as conn:
        event = conn.execute("SELECT actor_user_id::text, grant_id IS NOT NULL, reason FROM "
                             "public.ledger_payout_batch_events WHERE batch_id = %s AND event = 'rejected'",
                             (batch,)).fetchone()
    assert event == (owner, True, reason) and _voided(sid) == 1


def test_reject_is_owner_only_in_the_definer_for_a_non_owner_admin_with_a_valid_grant(api, policy):  # noqa: F811
    """Decision 2, enforced in the database: the grant claimed in the definer's transaction belongs to another
    administrator, so ledger_payout_batch_reject answers not_owner whatever route (or none) called it."""
    (_, _, _, _), sid, batch = _stage_for_reject(api, policy, "manifested", "fence-rd")
    b, hb, auth_b, _ = _admin_session(api, "fence-rd-x")
    reason = "a direct call by another admin"
    grant = ceremony(b, hb, auth_b, "payout.batch.reject", f"payout-batch:{batch}", {"reason": reason})["grant_id"]
    gid, uid, session, action, target, params_hash, _ = _grant_row(grant)
    before = _written(batch)
    with db("hyperchat_app") as conn:
        conn.execute("BEGIN")
        assert conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)",
                            (gid, uid, session, action, target, params_hash)).fetchone()[0] == "ok"
        assert conn.execute("SELECT o_result FROM public.ledger_payout_batch_reject(%s, %s)",
                            (batch, reason)).fetchone()[0] == "not_owner"
        conn.execute("ROLLBACK")
    assert _written(batch) == before and _voided(sid) == 0 and _grant_row(grant)[6] is None


def test_reject_refuses_owner_unset_before_claiming_the_grant(api):  # noqa: F811
    sid, _ = _creator()
    batch = _batch(sid)
    a, ha, auth, _ = _admin_session(api, "fence-ru")
    reason = "no owner recorded for payouts"
    grant = ceremony(a, ha, auth, "payout.batch.reject", f"payout-batch:{batch}", {"reason": reason})["grant_id"]
    r = a.post(f"/api/v1/admin/payouts/batches/{batch}/reject", json={"reason": reason}, headers={**ha, GRANT: grant})
    assert r.status_code == 409 and r.json()["code"] == "owner_unset", r.text
    assert _events(batch) == 0 and _voided(sid) == 0 and _grant_row(grant)[6] is None


def test_an_exported_batch_is_immutable_reject_and_expiry_both_refuse(api, policy):  # noqa: F811
    """Decision 3: until A3 an exported batch is never rejected, expired, cancelled, replaced or retried: the owner's
    reject answers not_open, and an expiry sweep long past every window leaves it (no event, no void)."""
    (a, ha, auth, _), sid, batch = _stage_for_reject(api, policy, "manifested", "fence-im")
    assert _export(a, ha, auth, batch).status_code == 200
    reason = "an attempt to reject after export"
    r = _post_with(a, ha, auth, "payout.batch.reject", batch, {"reason": reason}, "reject", {"reason": reason})
    assert r.status_code == 409 and r.json()["code"] == "not_open", r.text
    with fixture_db() as conn, conn.transaction():  # built, approved, manifested and exported long ago
        conn.execute("ALTER TABLE public.ledger_payout_batches DISABLE TRIGGER ledger_payout_batches_append_only")
        conn.execute("UPDATE public.ledger_payout_batches SET built_at = now() - interval '30 days' WHERE id = %s",
                     (batch,))
        conn.execute("ALTER TABLE public.ledger_payout_batches ENABLE TRIGGER ledger_payout_batches_append_only")
    for event in ("approved", "manifested", "exported"):
        _age_event(batch, event, "30 days")
    before = _written(batch)
    _prepare(_now())
    assert _written(batch) == before and _voided(sid) == 0
    with fixture_db() as conn:
        assert conn.execute("SELECT array_agg(event ORDER BY id) FROM public.ledger_payout_batch_events WHERE "
                            "batch_id = %s", (batch,)).fetchone()[0] == ["approved", "manifested", "exported"]


def test_a_lock_timeout_mid_reject_rolls_back_everything_and_the_grant_stays_unspent(api, policy):  # noqa: F811
    """Decision 4: the reject has the payout lock and has claimed its grant when its event INSERT waits on a lock held
    elsewhere; the 5 s action wait expires, the API answers 503 busy and the whole action rolls back (no event, no
    void, the grant unspent: the same grant then succeeds)."""
    (a, ha, auth, _), sid, batch = _stage_for_reject(api, policy, "approved", "fence-lt")
    reason = "a reject that times out midway"
    grant = ceremony(a, ha, auth, "payout.batch.reject", f"payout-batch:{batch}", {"reason": reason})["grant_id"]
    before = _written(batch)
    with fixture_db() as holder:
        holder.execute("BEGIN")
        holder.execute("LOCK TABLE public.ledger_payout_batch_events IN SHARE MODE")
        started = time.monotonic()
        r = a.post(f"/api/v1/admin/payouts/batches/{batch}/reject", json={"reason": reason},
                   headers={**ha, GRANT: grant})
        waited = time.monotonic() - started
        holder.execute("ROLLBACK")
    assert r.status_code == 503 and r.json()["code"] == "busy", r.text
    assert 4.5 < waited < 15, waited
    assert _written(batch) == before and _voided(sid) == 0 and _grant_row(grant)[6] is None
    r = a.post(f"/api/v1/admin/payouts/batches/{batch}/reject", json={"reason": reason}, headers={**ha, GRANT: grant})
    assert r.status_code == 200 and r.json()["voided"] == 1, r.text


def test_a_lock_timeout_mid_build_leaves_no_batch_line_or_void():
    """Decision 4 for the build: the close has the payout lock and has written its batch row when its line INSERT
    times out; nothing of the batch, its lines or its voids remains, and the instruction is still draft."""
    blocked, _ = _creator()
    _earn(blocked)
    as_of = _now()
    assert _build(blocked, as_of)[0] == "instructed"
    did, pid = _paid(blocked, 100)
    with fixture_db() as conn:
        _dispute(conn, did, pid)  # so the build would also void an excluded instruction

    def counts():
        with fixture_db() as conn:
            return conn.execute("SELECT (SELECT count(*) FROM public.ledger_payout_batches), "
                                "(SELECT count(*) FROM public.ledger_payout_batch_lines), "
                                "(SELECT count(*) FROM public.ledger_payout_instruction_voids)").fetchone()
    before = counts()
    with fixture_db() as holder:
        holder.execute("BEGIN")
        holder.execute("LOCK TABLE public.ledger_payout_batch_lines IN SHARE MODE")
        with as_role(LEDGER) as conn:
            conn.execute("SET lock_timeout = '300ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                conn.execute("SELECT * FROM public.ledger_payout_batch_close(%s)", (as_of,))
        holder.execute("ROLLBACK")
    assert counts() == before
    result, batch = _close(as_of)
    assert result == "closed"
    with fixture_db() as conn:
        assert conn.execute("SELECT excluded_reason FROM public.ledger_payout_batch_lines WHERE batch_id = %s",
                            (batch,)).fetchall() == [("payout_block",)]
