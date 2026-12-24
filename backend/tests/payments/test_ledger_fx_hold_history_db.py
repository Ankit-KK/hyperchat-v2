"""0145 on PostgreSQL: the history of the settlement-evidence hold. Every start, change and end is written with the evidence
that caused it; a payout reads the calculated and the recorded hold; only evidence that agrees ends one. The receipts of
these tests count as verified through the test-only stand-in; without it none does (0122)."""

import psycopg
import pytest

from tests.integration import HOLD_HISTORY_ALERT, fixture_db, hold_history_alerts, requires_db, wipe_alerts
from tests.payments.receipt_standin import test_only_receipts_count_as_verified  # noqa: F401 (the fixture)
from tests.payments.test_accounting_db import _evidence, _paid, _settle as _evaluate
from tests.payments.test_ledger_db import ROLES, _creator, _post, as_role
from tests.payments.test_ledger_fx_evidence_db import INR, _donation, _row, _settled
from tests.payments.test_ledger_fx_settlement_db import _clean_fx, _rzp_usd  # noqa: F401 (autouse fixture)
from tests.payments.test_ledger_fx_shares_db import (PROVISIONAL, _blocks, _clean_shares, _final,  # noqa: F401 (autouse)
                                                     _payable)
from tests.payments.test_ledger_held_funds_db import (_booked, _clean_held, _moderate, _sync,  # noqa: F401 (autouse)
                                                      started)
from tests.payments.test_ledger_payout_db import _build, _now
from tests.payments.test_ledger_settlement_db import (_clean, _receipt_call, _ref, _synced,  # noqa: F401
                                                      importer)
from tests.payments.test_payout_batches_db import (_close, _earn, _lines, _written, gate_open,  # noqa: F401 (fixtures)
                                                   policy)
from tests.payments.test_payout_batches_db import _creator as _payout_creator
from tests.payments.test_payout_fence_db import _closure, _dispute, _Run, _staged
from tests.payments.test_reversals_b_db import _monitor_ran
from tests.stepup.test_sec_a_f_db import api  # noqa: F401 (the fixture)
from tests.stepup.test_stepup_db import verifier  # noqa: F401 (importer's fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active", "test_only_receipts_count_as_verified")]
NET = INR - 2360  # what the bank must have received for `_row`
NOT_RECORDED = "HH145"
LOCK = "pg_advisory_xact_lock(hashtextextended('hyperchat.fx-hold-history', 0))"


def _history(did: str, columns: str = "event, reasons, needs_evidence, origin") -> list[tuple]:
    with fixture_db() as conn:
        return conn.execute(f"SELECT {columns} FROM public.ledger_fx_hold_events WHERE donation_id = %s ORDER BY seq",
                            (did,)).fetchall()


def _gaps() -> list[tuple]:
    with as_role("hyperchat_readonly") as conn:  # the ledger check's role
        return conn.execute("SELECT o_donation_id::text, o_gap FROM public.ledger_fx_hold_gaps() ORDER BY 1, 2").fetchall()


def _reassess(origin: str = "restore") -> dict:
    with fixture_db() as conn:
        return conn.execute("SELECT public.ledger_fx_hold_reassess(%s)", (origin,)).fetchone()[0]


def _held() -> tuple[str, str, str, str, str]:
    """A donation in two settlements: (creator, donation, payment, first settlement, second settlement)."""
    sid, did, pid, ref = _donation()
    second = _ref("setl_TEST")
    _synced([_row(ref, pid)], receipt=False)
    _synced([_row(second, pid)], receipt=False)
    assert _blocks(sid) == [("creator", did, "fx_unreconciled", "settlement evidence duplicate")]
    return sid, did, pid, ref, second


def _without_guards(*statements: str) -> None:
    """Rows taken away as a damaged or partly restored database would lack them (a scratch database only)."""
    with fixture_db() as conn, conn.transaction():
        for table, sql in (s.split(": ", 1) for s in statements):
            conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER USER")
            conn.execute(sql)
            conn.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER USER")


# ── every start, change and end ─────────────────────────────────────────────────

def test_a_hold_is_recorded_when_it_starts_changes_and_ends_and_reading_again_adds_nothing():
    sid, did, pid, ref, second = _held()
    placed = ("placed", ["duplicate"], True, "change")
    assert _history(did) == [placed]
    for _ in range(3):
        assert _synced([_row(second, pid)], receipt=False)["result"] == "already_applied"
    with fixture_db() as conn:
        conn.execute("SELECT public.ledger_settlement_rematch(NULL, NULL)")
    assert _history(did) == [placed]

    _synced([_row(second, pid)], status="failed", receipt=False)
    changed = ("changed", ["unresolved"], True, "change")
    assert _history(did) == [placed, changed]
    assert _receipt_call(settlement_ref=ref, reference=_ref("BANK"), amount=NET)["result"] == "recorded"
    assert _history(did) == [placed, changed, ("cleared", [], True, "change")]
    assert _blocks(sid) == [] and _final(did) == "final" and len(_history(did)) == 3 and _gaps() == []

    rows = _history(did, "seq, since, recorded_at, recorded_by, sources, batch_id, evidence, "
                         "evidence_sha256 = encode(sha256(convert_to(evidence::text, 'UTF8')), 'hex')")
    assert [r[0] for r in rows] == [1, 2, 3]
    assert {r[1] for r in rows} == {rows[0][2]} and rows[0][2] < rows[1][2] < rows[2][2]  # one hold, since its first row
    assert all(r[3] and r[7] for r in rows)
    assert "ledger_settlement_matches" in rows[0][4] and "ledger_settlement_receipts" in rows[2][4]
    assert rows[0][5] and rows[1][5] > rows[0][5]  # the batch each came with
    assert [r[6]["state"] for r in rows] == ["duplicate", "unresolved", "agrees"]
    assert len(rows[0][6]["lines"]) == 2 and [c["verified"] for c in rows[2][6]["receipts"]] == [True]


def test_the_clearance_names_the_failed_settlement_and_every_receipt_it_ever_had():
    """By its UTR (typed in another case), then corrected twice: each step is recorded, also where the last correction names no settlement at all."""
    sid, did, pid, ref = _donation()
    second, utr = _ref("setl_TEST"), _ref("UTRTEST")
    _synced([_row(ref, pid)])
    _synced([_row(second, pid, utr=utr)], receipt=False)
    _synced([_row(second, pid, utr=utr)], status="failed", receipt=False)
    late = _receipt_call(settlement_ref=None, reference=utr.swapcase(), amount=NET)["receipt_id"]
    zero = _receipt_call(settlement_ref=None, amount=0, supersedes=late)["receipt_id"]
    moved = _receipt_call(settlement_ref=_ref("setl_TEST"), reference=_ref("BANK"), amount=NET, supersedes=zero)["receipt_id"]
    assert [h[:2] for h in _history(did)] == [("placed", ["duplicate"]), ("cleared", []), ("placed", ["unresolved"]),
                                              ("changed", ["unresolved"]), ("cleared", [])]
    evidence = _history(did, "evidence")[-1][0]
    assert {s["status"] for s in evidence["settlements"]} == {"processed", "failed"}
    assert {late, zero, moved} < {r["receipt"] for r in evidence["receipts"]} and _blocks(sid) == [] and _gaps() == []


def test_the_batch_of_an_import_names_the_person_and_the_approval(importer):  # noqa: F811
    sid, did, pid, ref = _settled()
    importer([_row(ref, "pay_TESTledg" + ref[-10:], 100000), _row(ref, pid)])  # a line the provider never reported
    assert [h[:2] for h in _history(did)] == [("placed", ["withdrawn"])] and _blocks(sid) != []
    with fixture_db() as conn:
        assert conn.execute("SELECT b.imported_by::text, b.grant_id IS NOT NULL FROM public.ledger_fx_hold_events e "
                            "JOIN public.ledger_settlement_batches b ON b.id = e.batch_id WHERE e.donation_id = %s",
                            (did,)).fetchall() == [(importer.uid, True)]


def test_a_second_hold_of_the_same_donation_starts_anew():
    sid, did, pid, ref = _settled()
    assert _history(did) == []
    for hold in (True, False, True):
        _synced([_row(ref, pid, on_hold=hold)], receipt=False)
    assert [h[0] for h in _history(did)] == ["placed", "cleared", "placed"]
    since = [r[0] for r in _history(did, "since")]
    assert since[0] == since[1] < since[2] and _gaps() == []


def test_a_rupee_donation_through_razorpay_has_no_row_and_the_same_payout():
    sid = _creator()
    did, pid = _paid(sid, 50)
    _post(did)
    before = _payable(sid)
    for ref in (_ref("setl_TEST"), _ref("setl_TEST")):
        _synced([_row(ref, pid, 5000)], receipt=False)
    assert _history(did) == [] and _payable(sid) == before and _blocks(sid) == [] and _gaps() == []


def test_the_recorded_reasons_are_the_calculated_ones():
    """The two texts must not drift apart: for every converted donation, one names a reason if the other holds it."""
    mine = [_held()[1], _settled()[1], _donation()[1]]
    with fixture_db() as conn:
        assert conn.execute(
            "SELECT count(*) FILTER (WHERE d.donation_id = ANY(%s::uuid[])), count(*) FILTER (WHERE h.o_donation_id IS NOT "
            "NULL AND d.donation_id = ANY(%s::uuid[])), count(*) FILTER (WHERE "
            "(h.o_donation_id IS NOT NULL) <> (r.o_wrong_split OR r.o_evidence IN ('conflict', 'duplicate', 'withdrawn', "
            "'unresolved')) OR r.o_streamer_id <> d.streamer_id) "
            "FROM (SELECT DISTINCT donation_id, streamer_id FROM public.ledger_entries WHERE currency <> 'INR' OR "
            "provider = 'stripe') d CROSS JOIN LATERAL public.ledger_fx_hold_reasons(d.donation_id) r "
            "LEFT JOIN LATERAL (SELECT * FROM public.ledger_fx_account_holds(d.streamer_id) x "
            "WHERE x.o_donation_id = d.donation_id) h ON true", (mine, mine)).fetchone() == (3, 1, 0)


def test_every_table_of_the_calculation_notes_its_rows():
    with fixture_db() as conn:
        noted = conn.execute("SELECT c.relname::text, t.tgenabled::text, t.tgtype FROM pg_trigger t JOIN pg_class c ON "
                             "c.oid = t.tgrelid WHERE t.tgfoid = 'public.ledger_fx_hold_note()'::regprocedure").fetchall()
    assert sorted(n[0] for n in noted) == sorted(_closure(["ledger_fx_account_holds"])) and len(noted) == 11
    assert {n[1:] for n in noted} == {("O", 4)}  # enabled, AFTER INSERT, per statement


# ── what a payout reads ─────────────────────────────────────────────────────────

def test_evidence_that_is_gone_does_not_end_a_hold_and_new_verified_evidence_does():
    sid, did, pid, *_ = _held()
    _without_guards(*(f"{t}: DELETE FROM public.{t}" for t in (
        "ledger_settlement_reconciliations", "ledger_settlement_matches", "ledger_settlement_line_states")),
        "ledger_settlement_lines: DELETE FROM public.ledger_settlement_lines")
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.ledger_fx_account_holds(%s)", (sid,)).fetchone() == (0,)
    assert _blocks(sid) == [("creator", did, "fx_unreconciled", "recorded hold: duplicate")]
    assert _gaps() == [(did, "not_recorded")]
    counts = _reassess()
    assert (counts["placed"], counts["changed"], counts["cleared"]) == (0, 1, 0)
    assert _history(did)[-1] == ("changed", ["awaiting_verified_evidence"], True, "restore")
    waiting = [("creator", did, "fx_unreconciled", "recorded hold: awaiting_verified_evidence")]
    assert _blocks(sid) == waiting and _gaps() == []

    ref = _ref("setl_TEST")
    _synced([_row(ref, pid)], receipt=False)
    assert _blocks(sid) == waiting
    _receipt_call(settlement_ref=ref, reference=_ref("BANK"), amount=NET)
    assert _blocks(sid) == [] and _history(did)[-1] == ("cleared", [], True, "change")


def test_a_lost_history_releases_nothing_and_the_restore_step_writes_the_hold_again():
    sid, did, *_ = _held()
    _without_guards("ledger_fx_hold_events: DELETE FROM public.ledger_fx_hold_events")
    assert _blocks(sid) == [("creator", did, "fx_unreconciled", "settlement evidence duplicate")]
    assert _gaps() == [(did, "not_recorded")]
    assert _reassess()["placed"] == 1 and _history(did) == [("placed", ["duplicate"], True, "restore")]
    again = _reassess()
    assert (again["placed"], again["changed"], again["cleared"]) == (0, 0, 0) and _gaps() == []


def test_the_history_changes_no_other_hold():
    sid, did, pid, ref = _donation()
    disputed, other = _paid(sid, 50)
    with fixture_db() as conn:
        _dispute(conn, disputed, other)
    unrelated = _blocks(sid)
    assert unrelated != []
    second = _ref("setl_TEST")
    _synced([_row(ref, pid)], receipt=False), _synced([_row(second, pid)], receipt=False)
    assert len(_blocks(sid)) == len(unrelated) + 1
    _synced([_row(second, pid)], status="failed", receipt=False)
    _receipt_call(settlement_ref=ref, reference=_ref("BANK"), amount=NET)
    assert _blocks(sid) == unrelated and [h[0] for h in _history(did)] == ["placed", "changed", "cleared"]


def test_a_wrong_split_alone_ends_with_the_right_split():
    sid, did, _, _ = _donation()
    change = ("ledger_entries: UPDATE public.ledger_entries SET amount_inr_paise = amount_inr_paise {} 1 WHERE "
              f"donation_id = '{did}' AND entry_kind = 'creator_entitlement'")
    _without_guards(change.format("+"))
    assert _reassess()["placed"] == 1 and len(_blocks(sid)) == 1
    _without_guards(change.format("-"))
    assert _blocks(sid)[0][3] == "recorded hold: wrong_split"
    assert _reassess()["cleared"] == 1 and _blocks(sid) == []
    assert _history(did) == [("placed", ["wrong_split"], False, "restore"), ("cleared", [], False, "restore")]


# ── beside another hold ─────────────────────────────────────────────────────────

def _twice(sid: str) -> tuple[str, str, str, str]:
    """A donation of this creator in two settlements: (donation, payment, first settlement, second settlement)."""
    did, pid = _rzp_usd(sid)
    ref, second = _ref("setl_TEST"), _ref("setl_TEST")
    _synced([_row(ref, pid)], receipt=False), _synced([_row(second, pid)], receipt=False)
    assert _events(did) == [("placed", ["duplicate"])]
    return did, pid, ref, second


def _reconcile(pid: str, ref: str, second: str, gross: int = INR) -> None:
    """The second settlement never arrived and the first has its bank receipt."""
    _synced([_row(second, pid, gross)], status="failed", receipt=False)
    assert _receipt_call(settlement_ref=ref, reference=_ref("BANK"), amount=gross - 2360)["result"] == "recorded"


def _events(did: str) -> list[tuple]:
    return _history(did, "event, reasons")


ENDED = [("placed", ["duplicate"]), ("changed", ["unresolved"]), ("cleared", [])]


def _disputed(did: str, pid: str, ref: str, status: str, at: int = 0) -> None:
    """The state of a dispute, evaluated as the application does."""
    _evidence(did, pid, "dispute", ref, status, currency="USD", at=at)
    _evaluate(did)


def _others(sid: str) -> list[dict]:
    """Every payout block of the creator but the one of 0122 and 0145, with all its columns."""
    with fixture_db() as conn:
        return [r[0] for r in conn.execute("SELECT to_jsonb(b) FROM public.payout_blocks_in_force(%s, now()) b WHERE "
                                           "b.reason <> 'fx_unreconciled' ORDER BY to_jsonb(b)::text", (sid,)).fetchall()]


def _rows(did: str, *tables: str) -> set[tuple]:
    """Every row these tables have of the donation, whole."""
    with fixture_db() as conn:
        return {(t, r[0]) for t in tables for r in conn.execute(
            f"SELECT to_jsonb(x)::text FROM public.{t} x WHERE x.donation_id = %s", (did,)).fetchall()}


DISPUTE = ("payment_integrity_events", "donation_reversals", "donation_accounting_evaluations", "donation_credit_events")


def test_the_end_of_the_evidence_hold_leaves_a_dispute_of_the_same_donation_as_it_was():
    sid, did, pid, ref, second = _held()
    _disputed(did, pid, _ref("disp_TEST"), "open")
    blocks, stored = _others(sid), _rows(did, *DISPUTE)
    assert "chargeback_open" in {b["reason"] for b in blocks} and stored
    _reconcile(pid, ref, second)
    assert _events(did) == ENDED and "fx_unreconciled" not in {b[2] for b in _blocks(sid)}
    assert _others(sid) == blocks and _rows(did, *DISPUTE) == stored


def test_the_end_of_a_dispute_leaves_the_evidence_hold_of_the_same_donation_as_it_was():
    sid, did, pid, ref, second = _held()
    dispute, held = _ref("disp_TEST"), ("creator", did, "fx_unreconciled", "settlement evidence duplicate")
    _disputed(did, pid, dispute, "open")
    history = _rows(did, "ledger_fx_hold_events")
    assert "chargeback_open" in {b["reason"] for b in _others(sid)} and len(history) == 1
    _disputed(did, pid, dispute, "won", at=1)
    assert "chargeback_open" not in {b["reason"] for b in _others(sid)}
    assert held in _blocks(sid) and _rows(did, "ledger_fx_hold_events") == history
    _reconcile(pid, ref, second)
    assert _events(did) == ENDED and "fx_unreconciled" not in {b[2] for b in _blocks(sid)}


@pytest.fixture
def other_hold():
    """Starts a dispute of the donation or closes the payout gate, and returns what ends it."""
    def start(kind: str, did: str, pid: str):
        if kind == "gate":
            _monitor_ran(ok=False)
            return _monitor_ran
        ref = _ref("disp_TEST")
        _disputed(did, pid, ref, "open")
        return lambda: _disputed(did, pid, ref, "won", at=1)
    yield start
    _monitor_ran()


@pytest.mark.parametrize("kind, code", [("dispute", "payout_block"), ("gate", "payout_gate_closed")])
@pytest.mark.parametrize("stage", ["approve", "manifest", "export", "redeliver"])
def test_every_payout_stage_still_refuses_for_another_hold_when_the_evidence_hold_has_ended(
        api, policy, other_hold, stage, kind, code):  # noqa: F811
    step, sid, batch = _staged(api, policy, stage, f"holds-{kind}-{stage}")
    did, pid, ref, second = _twice(sid)
    end = other_hold(kind, did, pid)
    _reconcile(pid, ref, second)
    before = _written(batch)
    assert _events(did) == ENDED
    refused = step()
    assert refused.status_code == 409 and refused.json()["code"] == code, refused.text
    assert _written(batch) == before
    end()
    allowed = step()
    assert allowed.status_code == 200, allowed.text  # nothing else stood in the way


@pytest.mark.parametrize("kind", ["dispute", "gate"])
def test_the_close_still_refuses_for_another_hold_when_the_evidence_hold_has_ended(other_hold, kind):
    sid, _ = _payout_creator()
    _earn(sid)
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    did, pid, ref, second = _twice(sid)
    end = other_hold(kind, did, pid)
    _reconcile(pid, ref, second)
    assert _events(did) == ENDED
    if kind == "gate":
        assert _close(as_of) == ("payout_gate_closed", None)
        end()
    result, batch = _close(as_of)
    assert (result, _lines(batch)[sid][1]) == ("closed", "payout_block" if kind == "dispute" else None)


@pytest.fixture
def split():
    """Books the creator's share of a donation this many paise off (0 = right again); right again after the test."""
    off: dict[str, int] = {}

    def book(did: str, by: int) -> None:
        _without_guards(f"ledger_entries: UPDATE public.ledger_entries SET amount_inr_paise = amount_inr_paise + "
                        f"({by - off.get(did, 0)}) WHERE donation_id = '{did}' AND entry_kind = 'creator_entitlement'")
        off[did] = by
    yield book
    for did in list(off):
        book(did, 0)


@pytest.mark.parametrize("first", ["evidence", "split"])
def test_one_hold_with_two_reasons_ends_when_both_are_resolved(split, first):
    sid, did, pid, ref, second = _held()
    split(did, 1)
    _reassess()
    want = [("placed", ["duplicate"]), ("changed", ["duplicate", "wrong_split"])]
    assert _events(did) == want and len(_blocks(sid)) == 1
    if first == "evidence":
        _reconcile(pid, ref, second)
        want += [("changed", ["unresolved", "wrong_split"]), ("changed", ["wrong_split"])]
        assert _events(did) == want and len(_blocks(sid)) == 1
        split(did, 0)
        assert _blocks(sid) == [("creator", did, "fx_unreconciled", "recorded hold: wrong_split")]
        _reassess()
    else:
        split(did, 0)
        _reassess()
        want += [("changed", ["duplicate"])]
        assert _events(did) == want and len(_blocks(sid)) == 1
        _reconcile(pid, ref, second)
        want += [("changed", ["unresolved"])]
    assert _events(did) == [*want, ("cleared", [])] and _blocks(sid) == [] and _gaps() == []
    assert len(set(_history(did, "since"))) == 1


ACCOUNTS = ("ledger_entries", "ledger_held_moves", "donation_credit_events")


@pytest.mark.parametrize("gross", [889900, 900100])
def test_a_rejected_donation_stays_held_when_its_evidence_hold_ends(started, gross):  # noqa: F811
    """Its evidence hold ends; the rejection and every earlier entry stay, and the held amount follows the final rate."""
    sid, did, pid, ref = _donation()
    _moderate(did, "rejected")
    assert _sync(did) == "moved_to_held" and _booked(did) == {"held": PROVISIONAL}
    second = _ref("setl_TEST")
    _synced([_row(ref, pid, gross)], receipt=False), _synced([_row(second, pid, gross)], receipt=False)
    accounts = _rows(did, *ACCOUNTS)
    _reconcile(pid, ref, second, gross)
    history = _rows(did, "ledger_fx_hold_events")
    assert _events(did) == ENDED and _blocks(sid) == []
    assert _rows(did, *ACCOUNTS) == accounts and _payable(sid)[0] == 0

    assert _final(did) == "final" and _payable(sid)[0] == 0
    assert _sync(did) == "adjusted" and _booked(did) == {"held": gross} and _payable(sid)[0] == 0
    now = _rows(did, *ACCOUNTS)
    assert accounts < now and len([r for r in now if r[0] == "ledger_held_moves"]) == 2
    assert _rows(did, "ledger_fx_hold_events") == history
    with fixture_db() as conn:
        assert conn.execute("SELECT moderation_status FROM public.donations WHERE id = %s", (did,)).fetchone() == ("rejected",)


# ── all or nothing, and one at a time ───────────────────────────────────────────

def _counts() -> tuple:
    with fixture_db() as conn:
        return conn.execute("SELECT (SELECT count(*) FROM public.ledger_settlement_batches), (SELECT count(*) FROM "
                            "public.ledger_settlement_lines), (SELECT count(*) FROM public.ledger_settlement_matches), "
                            "(SELECT count(*) FROM public.ledger_fx_hold_events), (SELECT count(*) FROM "
                            "public.ledger_fx_hold_pending)").fetchone()


def test_when_the_history_cannot_be_written_the_evidence_is_not_stored_either():
    sid, did, pid, ref = _donation()
    _synced([_row(ref, pid)], receipt=False)
    before = _counts()
    again = [_row(_ref("setl_TEST"), pid)]
    with fixture_db() as conn:
        conn.execute("ALTER TABLE public.ledger_fx_hold_events ADD CONSTRAINT test_only_refusal CHECK (event <> 'placed') "
                     "NOT VALID")
    try:
        with pytest.raises(psycopg.Error) as refused:
            _synced(again, receipt=False)
    finally:
        with fixture_db() as conn:
            conn.execute("ALTER TABLE public.ledger_fx_hold_events DROP CONSTRAINT test_only_refusal")
    assert refused.value.diag.sqlstate == NOT_RECORDED and "23514" in str(refused.value)
    assert _counts() == before and before[-1] == 0 and _blocks(sid) == []
    _synced(again, receipt=False)  # the same evidence comes again and is stored with its history
    assert [h[0] for h in _history(did)] == ["placed"] and len(_blocks(sid)) == 1


def test_a_change_that_cannot_be_noted_is_refused_with_the_same_code():
    _, did, pid, ref = _donation()
    before = _counts()
    with fixture_db() as conn:
        conn.execute("ALTER TABLE public.ledger_fx_hold_pending ADD CONSTRAINT test_only_refusal "
                     "CHECK (source <> 'ledger_settlement_matches') NOT VALID")
    try:
        with pytest.raises(psycopg.Error) as refused:
            _synced([_row(ref, pid)], receipt=False)
    finally:
        with fixture_db() as conn:
            conn.execute("ALTER TABLE public.ledger_fx_hold_pending DROP CONSTRAINT test_only_refusal")
    assert refused.value.sqlstate == NOT_RECORDED and "23514" in str(refused.value) and _counts() == before


@pytest.mark.parametrize("level", ["REPEATABLE READ", "SERIALIZABLE"])
def test_evidence_is_written_at_read_committed_only(level):
    _, did, pid, ref = _donation()
    _synced([_row(ref, pid)], receipt=False)
    before = _counts()
    with fixture_db() as conn, pytest.raises(psycopg.Error) as refused:
        conn.execute(f"BEGIN ISOLATION LEVEL {level}")
        conn.execute("INSERT INTO public.ledger_settlement_matches (line_id, class, donation_id, ledger_entry_id, "
                     "expected_inr_paise, settled_inr_paise, diff_paise) SELECT line_id, class, donation_id, "
                     "ledger_entry_id, expected_inr_paise, settled_inr_paise, diff_paise FROM "
                     "public.ledger_settlement_matches WHERE donation_id = %s", (did,))
        conn.execute("COMMIT")
    assert refused.value.diag.sqlstate == NOT_RECORDED and _counts() == before


def test_two_settlements_at_the_same_time_give_exactly_one_start():
    sid, did, pid, ref = _donation()
    writers = [_Run(lambda r=r: _synced([_row(r, pid)], receipt=False)) for r in (ref, _ref("setl_TEST"))]
    for w in writers:
        assert w.value()["result"] == "applied"
    assert [h[0] for h in _history(did)] == ["placed"] and len(_blocks(sid)) == 1 and _gaps() == []


def test_a_writer_waits_for_the_one_that_judges_before_it():
    sid, did, pid, ref = _donation()
    _synced([_row(ref, pid)], receipt=False)
    with fixture_db() as first:
        first.execute("BEGIN")
        first.execute(f"SELECT {LOCK}")
        writer = _Run(lambda: _synced([_row(_ref("setl_TEST"), pid)], receipt=False))
        writer.join(1.5)
        assert writer.is_alive() and _history(did) == []
        first.execute("COMMIT")
    writer.value()
    assert [h[0] for h in _history(did)] == ["placed"]


def test_one_settlement_with_many_foreign_donations_records_each_once():
    donations = [_donation() for _ in range(25)]
    for ref in (_ref("setl_TEST"), _ref("setl_TEST")):
        _synced([_row(ref, pid) for _, _, pid, _ in donations], receipt=False)
    assert [[h[0] for h in _history(did)] for _, did, _, _ in donations] == [["placed"]] * 25
    with fixture_db() as conn:
        assert conn.execute("SELECT count(DISTINCT batch_id), count(DISTINCT txid), count(*), max(id) FROM "
                            "public.ledger_fx_hold_events").fetchone() == (1, 1, 25, 25)
    assert _gaps() == []


# ── nobody writes, changes or skips it ──────────────────────────────────────────

@pytest.mark.parametrize("role", [r for r in ROLES if r != "public"])
def test_no_runtime_role_can_write_the_history_or_call_what_writes_it(role):
    _, did, *_ = _held()
    before = _history(did, "*")
    statements = [
        f"UPDATE public.ledger_fx_hold_events SET event = 'cleared' WHERE donation_id = '{did}'",
        "DELETE FROM public.ledger_fx_hold_events", "TRUNCATE public.ledger_fx_hold_events",
        "INSERT INTO public.ledger_fx_hold_events SELECT * FROM public.ledger_fx_hold_events",
        "DELETE FROM public.ledger_fx_hold_pending", "SELECT * FROM public.ledger_fx_hold_pending",
        "INSERT INTO public.ledger_fx_hold_pending (source, donation_id) VALUES ('x', gen_random_uuid())",
        "SELECT public.ledger_fx_hold_reassess('restore')",
        f"SELECT public.ledger_fx_hold_judge('{did}', 'change', ARRAY[]::text[], NULL)",
        f"SELECT * FROM public.ledger_fx_hold_due('{did}')", f"SELECT * FROM public.ledger_fx_hold_reasons('{did}')",
        f"SELECT * FROM public.ledger_fx_recorded_holds('{did}')",
        "ALTER TABLE public.ledger_fx_hold_pending DISABLE TRIGGER ledger_fx_hold_pending_record"]
    if role != "hyperchat_readonly":
        statements += ["SELECT * FROM public.ledger_fx_hold_events", "SELECT * FROM public.ledger_fx_hold_gaps()"]
    for sql in statements:
        with as_role(role) as conn:
            conn.execute("SET default_transaction_read_only = off")  # hyperchat_readonly: the privilege refuses too
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)
    assert _history(did, "*") == before


@pytest.mark.parametrize("sql", ["UPDATE public.ledger_fx_hold_events SET event = 'cleared', reasons = '{}'",
                                 "DELETE FROM public.ledger_fx_hold_events", "TRUNCATE public.ledger_fx_hold_events"])
def test_the_history_is_append_only_for_the_owner_too(sql):
    _, did, *_ = _held()
    before = _history(did, "*")
    with fixture_db() as conn, pytest.raises(psycopg.Error, match="append-only"):
        conn.execute(sql)
    assert _history(did, "*") == before


@pytest.mark.parametrize("change", ["UPDATE public.ledger_fx_hold_events SET recorded_by = 'x' WHERE id = 1",
                                    "DELETE FROM public.ledger_fx_hold_events WHERE id = 1"])
def test_the_ledger_check_names_a_row_that_does_not_follow_the_one_before_it(change):
    _, did, pid, _, second = _held()
    _synced([_row(second, pid)], status="failed", receipt=False)
    assert len(_history(did)) == 2 and _gaps() == []
    _without_guards(f"ledger_fx_hold_events: {change}")
    assert _gaps() == [(did, "broken_chain")]


def test_the_rows_hash_does_not_depend_on_the_readers_settings():
    _held()
    with as_role("hyperchat_readonly") as conn:
        for name, value in (("TimeZone", "Asia/Kolkata"), ("DateStyle", "German"), ("extra_float_digits", "0"),
                            ("bytea_output", "escape"), ("IntervalStyle", "iso_8601")):
            conn.execute(f"SET {name} = '{value}'")
        assert conn.execute("SELECT count(*) FROM public.ledger_fx_hold_gaps()").fetchone() == (0,)


def test_the_reassessment_takes_no_other_origin():
    for origin in ("change", "", None):
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            _reassess(origin)


# ── the alert ───────────────────────────────────────────────────────────────────

ALERT = "SELECT public.ledger_fx_hold_alert()"
ALERTERS = ("hyperchat_app", "hyperchat_ledger_poster")


@pytest.fixture
def no_alerts():
    wipe_alerts()
    yield
    wipe_alerts()


def _age(minutes: int) -> None:
    with fixture_db() as conn:
        conn.execute("UPDATE public.system_alerts SET created_at = now() - make_interval(mins => %s)", (minutes,))


def test_the_alert_is_one_fixed_row_an_hour_whoever_calls(no_alerts):
    for role in ALERTERS * 2:
        with as_role(role) as conn:
            conn.execute(ALERT)
    assert hold_history_alerts() == [HOLD_HISTORY_ALERT]
    _age(59)
    with as_role("hyperchat_app") as conn:
        conn.execute(ALERT)
    assert len(hold_history_alerts()) == 1
    _age(61)
    with as_role("hyperchat_app") as conn:
        conn.execute(ALERT)
    assert len(hold_history_alerts()) == 2  # an older alert does not silence a new failure


def test_two_callers_at_the_same_time_write_one_alert(no_alerts):
    with as_role("hyperchat_app") as first:
        first.execute("BEGIN")
        first.execute(ALERT)

        def second():
            with as_role("hyperchat_ledger_poster") as conn:
                conn.execute(ALERT)

        run = _Run(second)
        run.join(0.5)
        assert run.is_alive()  # it waits for the first
        first.execute("COMMIT")
        run.value()
    assert len(hold_history_alerts()) == 1


def test_a_caller_that_keeps_the_lock_silences_no_alert(no_alerts):
    with as_role("hyperchat_app") as holder:
        holder.execute("BEGIN")
        holder.execute(ALERT)
        with as_role("hyperchat_ledger_poster") as conn:
            conn.execute(ALERT)  # waits two seconds, then writes
        holder.execute("ROLLBACK")
    assert hold_history_alerts() == [HOLD_HISTORY_ALERT]


def test_the_alert_counts_for_no_other_kind_and_is_silenced_by_none(no_alerts):
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.system_alerts (source, severity, message, context) VALUES "
                     "('ledger', 'critical', 'x', '{\"kind\": \"fx_settlement_conflict\"}'), "
                     "('worker', 'error', 'x', '{\"kind\": \"fx_hold_history_failed\"}')")
    with as_role("hyperchat_ledger_poster") as conn:
        conn.execute(ALERT)
    assert HOLD_HISTORY_ALERT in hold_history_alerts()
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.system_alerts").fetchone()[0] == 3


@pytest.mark.parametrize("role", [r for r in ROLES if r not in ("public", *ALERTERS)])
def test_no_other_role_may_write_the_alert(role, no_alerts):
    with as_role(role) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(ALERT)
    assert hold_history_alerts() == []


@pytest.mark.parametrize("sql", [
    "SELECT public.system_alert_record('fx_hold_history_failed', 'ledger', 'x', '{}'::jsonb)",
    "SELECT public.system_alert_record('job_failed', 'worker', 'x', '{}'::jsonb)",
    "INSERT INTO public.system_alerts (source, severity, message) VALUES ('ledger', 'info', 'x')",
    "UPDATE public.system_alerts SET notified_at = now()", "DELETE FROM public.system_alerts",
    "SELECT * FROM public.system_alerts",
    "INSERT INTO public.ledger_fx_hold_events SELECT * FROM public.ledger_fx_hold_events",
    "UPDATE public.ledger_fx_hold_events SET event = 'cleared'", "DELETE FROM public.ledger_fx_hold_events",
    "INSERT INTO public.ledger_fx_hold_pending (source, donation_id) VALUES ('x', gen_random_uuid())"])
def test_the_poster_role_writes_no_other_alert_and_no_history(sql, no_alerts):
    with as_role("hyperchat_ledger_poster") as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(sql)
