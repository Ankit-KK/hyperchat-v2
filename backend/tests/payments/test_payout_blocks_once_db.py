"""Migration 0150 on PostgreSQL: a payout step reads the gate and the payment blocks once for all its creators. Its answers are
compared with the functions as they were (payout_blocks_before.py), and each kind of answer is also expected by name."""

import json
import re
import secrets
import uuid
from datetime import timedelta
from types import SimpleNamespace

import psycopg
import pytest

from tests.integration import fixture_db, requires_db
from tests.payments import payout_blocks_before as old
from tests.payments.test_accounting_db import _evidence, _paid, _ref, _settle
from tests.payments.test_creator_reserves_db import _instead, _without
from tests.payments.test_ledger_payout_db import confirmed, drop_alerts  # noqa: F401 (the fixtures)
from tests.payments.test_payout_batches_db import _build, _close, _creator, _earn, _now, gate_open  # noqa: F401 (autouse)
from tests.payments.test_verify_db import _owner_record

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active", "drop_alerts")]
OF = "public.payout_blocks_of(uuid[], timestamptz)"
GATE = "public.payment_payout_gate()"
ROWS = "public.payment_payout_block_rows()"
HOLDS = "public.ledger_fx_account_holds(uuid)"
FX_SOURCE = "CROSS JOIN LATERAL public.ledger_fx_account_holds(s.id) h"
PROVIDERS = ("razorpay", "stripe")


@pytest.fixture(autouse=True)
def before():
    with old.installed():
        yield


def _gate(**closed):
    """TEST-ONLY: the gate's answer per provider; a provider named here is closed for that reason."""
    rows = ", ".join(f"('{p}', {str(p not in closed).lower()}, ARRAY[{repr(closed[p]) if p in closed else ''}]::text[], now())"
                     for p in PROVIDERS)
    return _instead(GATE, lambda text: text[:text.index("AS $")] + f"AS $$ BEGIN RETURN QUERY VALUES {rows}; END $$")


def _held(sid: str, did: str):
    """TEST-ONLY: a foreign donation holds this creator's whole account (its real causes: test_ledger_fx_shares_db)."""
    return _instead(HOLDS, lambda text: _answer(text, f"SELECT '{did}'::uuid, now(), 'test'::text WHERE $1 = '{sid}'"))


def _answer(text: str, query: str) -> str:
    language = re.search(r"LANGUAGE (\w+)", text).group(1)
    body = query if language == "sql" else f"BEGIN RETURN QUERY {query}; END"
    return text[:text.index("AS $")] + f"AS $$ {body} $$"


def _broken(text: str) -> str:
    """TEST-ONLY: the same columns, and a division by zero as soon as it is asked."""
    columns = re.search(r"RETURNS TABLE\((.*?)\)\n", text, re.S).group(1).split(",")
    values = ", ".join(f"NULL::{c.strip().split(' ', 1)[1]}" for c in columns)
    return _answer(text, f"SELECT {values} WHERE 1 / (random() * 0)::integer > 0")


def _stripe(sid: str) -> tuple[str, str]:
    did, _ = _paid(sid)
    pi = "pi_TEST" + secrets.token_hex(6)
    with fixture_db() as conn:
        conn.execute("UPDATE public.donations SET payment_provider = 'stripe', payment_account = 'stripe', "
                     "provider_order_id = %s, provider_payment_id = %s WHERE id = %s",
                     ("cs_TEST" + secrets.token_hex(6), pi, did))
    return did, pi


def _snapshot(did: str, pi: str) -> None:
    with fixture_db() as conn:
        event = conn.execute(
            "INSERT INTO public.payment_webhook_events (provider, event_id, event_type, account, provider_payment_id, "
            "donation_id, outcome, received_at, body_sha256, signed_account) VALUES ('stripe', %s, 'charge.refunded', 'stripe', "
            "%s, %s, 'integrity_recorded', now(), sha256(convert_to(gen_random_uuid()::text, 'UTF8')), 'stripe') RETURNING id",
            ("evt_TEST" + secrets.token_hex(6), pi, did)).fetchone()[0]
        conn.execute("INSERT INTO public.stripe_charge_snapshots (webhook_event_id, donation_id, provider_charge_id, "
                     "provider_payment_id, amount_captured, amount_refunded, currency, provider_event_at, received_at) "
                     "VALUES (%s, %s, %s, %s, 10000, 2500, 'INR', now(), now())",
                     (event, did, "ch_TEST" + secrets.token_hex(5), pi))


def _dispute(sid: str, phase: str) -> None:
    did, pid = _paid(sid)
    _evidence(did, pid, "dispute", _ref("dispute"), "open", phase=phase)
    _settle(did)


def _block(sid: str, reason: str) -> None:
    if reason in ("inquiry_open", "chargeback_open", "chargeback_appeal"):
        _dispute(sid, {"inquiry_open": "retrieval", "chargeback_open": "chargeback", "chargeback_appeal": "arbitration"}[reason])
    elif reason in ("refund_pending", "accounting_hold", "evaluation_pending"):
        did, pid = _paid(sid)
        wrong = reason == "accounting_hold"
        _evidence(did, pid, "refund", _ref("refund"), "processed" if wrong else "pending", 2500, currency="USD" if wrong else "INR")
        if reason != "evaluation_pending":
            _settle(did)
    else:
        did, pi = _stripe(sid)
        if reason == "reconciliation_mismatch":
            _snapshot(did, pi)
        else:
            with fixture_db() as conn:
                conn.execute("SELECT public.payment_reconciler_record(%s::jsonb)", (json.dumps([
                    {"kind": "refund", "provider_ref": "re_TEST" + secrets.token_hex(5), "payment_id": pi,
                     "status": "succeeded", "amount": 2500, "currency": "inr"}]),))


REASONS = ("inquiry_open", "chargeback_open", "chargeback_appeal", "refund_pending", "accounting_hold", "evaluation_pending",
           "reconciliation_mismatch", "reconciler_unmatched")
# 9159's two need two administrators with passkeys: their cases are in test_second_person_more_db.py
ELSEWHERE = ("dispute_outcome_unconfirmed", "dispute_outcome_unsecured")


def _new(conn, sids: list[str], at) -> list[tuple]:
    return conn.execute("SELECT o_streamer::text, o_scope, o_donation_id::text, o_reason, o_since, o_detail FROM "
                        "public.payout_blocks_of(%s::uuid[], %s)", (sids, at)).fetchall()


def _same(sids: list[str], at=None) -> dict[str, set]:
    """Both in one transaction, every column and every duplicate; returns the reasons per creator (None: the platform)."""
    with fixture_db() as conn, conn.transaction():
        at = at or conn.execute("SELECT now()").fetchone()[0]
        rows = _new(conn, sids, at)
        was = [r for s in sorted(set(sids)) for r in conn.execute(
            f"SELECT %s::text, f.scope, f.donation_id::text, f.reason, f.since, f.detail FROM {old.BLOCKS}(%s, %s) f",
            (s, s, at)).fetchall()]
        single = [(s, *r) for s in sorted(set(sids)) for r in conn.execute(
            "SELECT f.scope, f.donation_id::text, f.reason, f.since, f.detail FROM public.payout_blocks_in_force(%s, %s) f",
            (s, at)).fetchall()]
        shut = not conn.execute("SELECT EXISTS (SELECT 1 FROM public.payment_payout_gate() g WHERE g.ok)").fetchone()[0]
    mine = [r for r in rows if r[0] is not None]
    assert sorted(mine, key=repr) == sorted(was, key=repr) == sorted(single, key=repr)
    assert [r[1:4] for r in rows if r[0] is None] == ([("platform", None, "gate_closed")] if shut else [])
    out: dict[str, set] = {s: set() for s in sids}
    for r in rows:
        out.setdefault(r[0], set()).add(r[3])
    return out


def _both_closes(as_of) -> dict[str, str | None]:
    """The whole close, old and new, each undone: the same answer, lines, reasons, total, checksum and voids."""
    seen = []
    for close in (old.CLOSE, "public.ledger_payout_batch_close"):
        with fixture_db() as conn, conn.transaction(force_rollback=True):
            result, batch = conn.execute(f"SELECT o_result, o_batch_id FROM {close}(%s)", (as_of,)).fetchone()
            lines = conn.execute(
                "SELECT to_jsonb(l) - 'batch_id' - 'created_at' FROM public.ledger_payout_batch_lines l WHERE batch_id = %s "
                "ORDER BY instruction_id", (batch,)).fetchall()
            total = conn.execute("SELECT line_count, total_inr_paise, excluded_count, line_digest FROM "
                                 "public.ledger_payout_batches WHERE id = %s", (batch,)).fetchall()
            voids = conn.execute(
                "SELECT v.instruction_id, regexp_replace(v.reason, '[0-9]+', '#') FROM public.ledger_payout_instruction_voids v "
                "JOIN public.ledger_payout_batch_lines l USING (instruction_id) WHERE l.batch_id = %s ORDER BY 1",
                (batch,)).fetchall()
            seen.append((result, lines, total, voids))
    assert seen[0] == seen[1]
    return {None: seen[1][0]} | {line["streamer_id"]: line["excluded_reason"] for (line,) in seen[1][1]}


def _stage(batch: int) -> str | None:
    """What approval, payment list, export and a second hand-out ask, old and new."""
    with fixture_db() as conn, conn.transaction():
        was, now = conn.execute(f"SELECT {old.STAGE}(%(b)s), public.ledger_payout_batch_payment_block(%(b)s)",
                                {"b": batch}).fetchone()
    assert was == now
    return now


def test_only_the_owner_may_ask_for_a_list_of_creators():
    with fixture_db() as conn:
        assert conn.execute(
            "SELECT provolatile, prosecdef, proconfig, pg_get_userbyid(proowner) = pg_get_userbyid((SELECT proowner FROM pg_proc "
            "WHERE oid = 'public.payout_blocks_in_force(uuid, timestamptz)'::regprocedure)), "
            "NOT EXISTS (SELECT 1 FROM aclexplode(COALESCE(proacl, acldefault('f', proowner))) a WHERE a.grantee <> proowner) "
            "FROM pg_proc WHERE oid = %s::regprocedure", (OF,)).fetchone() == (
                "s", True, ["search_path=pg_catalog, pg_temp", "jit=off"], True, True)
        # these two functions only (the second since 9159): no other, no role and no database
        assert conn.execute("SELECT oid::regprocedure::text FROM pg_proc WHERE proconfig::text LIKE '%jit%' "
                            "ORDER BY proname").fetchall() == [
            ("payment_payout_block_rows()",), ("payout_blocks_of(uuid[],timestamp with time zone)",)]
        assert conn.execute("SELECT count(*) FROM pg_db_role_setting WHERE setconfig::text LIKE '%jit%'").fetchone() == (0,)


@pytest.mark.parametrize("reason", REASONS)
def test_each_reason_alone_and_two_on_one_creator(reason):
    blocked, two, clean = (_creator()[0] for _ in range(3))
    _paid(clean)
    _block(blocked, reason)
    _block(two, reason)
    _block(two, "chargeback_open")
    with _gate():
        seen = _same([blocked, two, clean])
        assert reason in seen[blocked] and seen[two] >= {reason, "chargeback_open"} and seen[clean] == set()
        assert None not in seen
        assert _same([blocked, two, clean], _now() - timedelta(days=1)) == {blocked: set(), two: set(), clean: set()}


def _reasons(text: str) -> set[str]:
    """What each branch of the list gives as its reason: its first column, one word or a CASE of words. Other words in
    the text (a provider's status) are no reasons. A list or a branch of another form fails here. From 0150 the branches
    that read the evidence alone stand before the list per donation."""
    ((outer, branches),) = re.findall(
        r"\)\s+((?:SELECT p\.id, p\.streamer_id, p\.provider,\s+(?:'|CASE ).*?\bUNION ALL\s+)?)"
        r"SELECT p\.id, p\.streamer_id, p\.provider, x\.reason, [^()]*?\bFROM paid p\s+"
        r"JOIN LATERAL \((.*)\) AS x\(reason, amount, ref, since\) ON true\s*\Z", text, re.S)
    head = r"(?:\s|--[^\n]*\n)*SELECT (?:p\.id, p\.streamer_id, p\.provider,\s+)?(?:'(\w+)',|CASE (.*?) END,)"
    found = set()
    for branch in [b for b in re.split(r"\bUNION(?: ALL)?\b", outer) if b.strip()] + re.split(r"\bUNION(?: ALL)?\b", branches):
        first = re.match(head, branch, re.S)
        assert first, branch
        words = [first[1]] if first[1] else re.findall(r"\b(?:THEN|ELSE)\s+'(\w+)'", first[2])
        assert first[1] or len(words) == len(re.findall(r"\b(?:THEN|ELSE)\b", first[2])), first[2]
        found.update(words)
    return found


def test_every_reason_of_the_list_is_covered_here():
    """A migration that adds a reason has to add it to REASONS too."""
    with fixture_db() as conn:
        text = conn.execute("SELECT prosrc FROM pg_proc WHERE oid = %s::regprocedure", (ROWS,)).fetchone()[0]
    assert _reasons(text) == set(REASONS) | set(ELSEWHERE)


def test_one_donation_with_two_blocks_keeps_both_rows():
    sid, _ = _creator()
    did, pid = _paid(sid)
    _evidence(did, pid, "dispute", _ref("dispute"), "open")
    _evidence(did, pid, "refund", _ref("refund"), "pending", 2500)
    _settle(did)
    with _gate():
        assert _same([sid])[sid] == {"chargeback_open", "refund_pending"}


def test_a_closed_gate_counts_only_for_creators_with_a_payment_of_that_provider():
    razorpay, stripe, both, none = (_creator()[0] for _ in range(4))
    _paid(razorpay)
    _stripe(stripe)
    _paid(both)
    _stripe(both)
    everyone, shut = [razorpay, stripe, both, none], {"gate_closed"}
    with _gate(stripe="monitor_stale"):
        assert _same(everyone) == {razorpay: set(), stripe: shut, both: shut, none: set()}
    with _gate(razorpay="monitor_stale"):
        assert _same(everyone) == {razorpay: shut, stripe: set(), both: shut, none: set()}
    with _gate(razorpay="monitor_stale", stripe="monitor_stale"):
        assert _same(everyone) == {razorpay: shut, stripe: shut, both: shut, none: set(), None: shut}


def _four() -> tuple[list[str], object]:
    """Four creators with a calculated payout: nothing, a block, only Stripe's gate, a held account and a block."""
    sids = [_creator()[0] for _ in range(4)]
    for sid in sids:
        _earn(sid)
    as_of = _now()
    for sid in sids:
        assert _build(sid, as_of)[0] == "instructed"
    _stripe(sids[2])
    return sids, as_of


def test_the_whole_close_leaves_out_the_same_creators_for_the_same_reasons():
    (clean, blocked, gate, held), as_of = _four()
    _block(blocked, "chargeback_open")
    _block(held, "chargeback_open")
    did, _ = _paid(held)
    with _held(held, did):
        with _gate(stripe="monitor_stale"):
            assert _both_closes(as_of) == {None: "closed", clean: None, blocked: "payout_block", gate: "payout_gate_closed",
                                           held: "fx_unreconciled"}  # the account's hold comes before the block
        with _gate(razorpay="monitor_stale"):  # the gate comes before the block, and after the account's hold
            assert _both_closes(as_of) == {None: "closed", clean: "payout_gate_closed", blocked: "payout_gate_closed",
                                           gate: "payout_gate_closed", held: "fx_unreconciled"}
        with _gate(razorpay="monitor_stale", stripe="monitor_stale"):
            assert _both_closes(as_of) == {None: "payout_gate_closed"}
    with _gate():
        assert _both_closes(as_of) == {None: "closed", clean: None, blocked: "payout_block", gate: None, held: "payout_block"}


def test_every_later_step_gets_the_same_answer_in_the_same_order():
    (clean, blocked, gate, held), as_of = _four()
    with _gate():
        result, batch = _close(as_of)
        assert result == "closed" and _stage(batch) is None
    with _gate(stripe="monitor_stale"):
        assert _stage(batch) == "payout_gate_closed"  # one creator has a Stripe payment
    did, _ = _paid(held)
    with _held(held, did), _gate():
        assert _stage(batch) == "payout_block"
    _block(blocked, "refund_pending")
    with _gate():
        assert _stage(batch) == "payout_block"
    with _gate(stripe="monitor_stale"):
        assert _stage(batch) == "payout_gate_closed"  # before a block
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.ledger_payout_instruction_voids (instruction_id, reason) SELECT instruction_id, "
                     "'test only: one line voided' FROM public.ledger_payout_batch_lines WHERE batch_id = %s AND streamer_id = %s",
                     (batch, clean))
    with _gate(stripe="monitor_stale"):
        assert _stage(batch) == "instruction_voided"  # before one provider's gate
    with _gate(razorpay="monitor_stale", stripe="monitor_stale"):
        assert _stage(batch) == "payout_gate_closed"  # closed for all: before everything


def test_a_creator_that_was_left_out_blocks_no_later_step():
    (clean, blocked, *_), as_of = _four()
    _block(blocked, "chargeback_open")
    with _gate():
        _, batch = _close(as_of)
        assert _stage(batch) is None


def test_a_reason_a_later_migration_adds_to_either_source_stops_a_step_too():
    """The gate and the list are called, not copied."""
    (clean, *_), as_of = _four()
    did, _ = _paid(clean)
    with _gate():
        with _instead(ROWS, lambda text: _answer(text, (
                f"SELECT '{did}'::uuid, '{clean}'::uuid, 'razorpay', 'a_later_reason', 1::bigint, 'INR', NULL::text, now()"))):
            assert _same([clean])[clean] == {"a_later_reason"} and _both_closes(as_of)[clean] == "payout_block"
    with _gate(razorpay="a_later_reason"):
        assert _both_closes(as_of)[clean] == "payout_gate_closed"


@pytest.mark.parametrize("source", [ROWS, GATE, HOLDS])
def test_a_source_that_fails_stops_the_close_and_leaves_nothing(source):
    _, as_of = _four()
    with fixture_db() as conn:
        count = "SELECT count(*), (SELECT count(*) FROM public.ledger_payout_instruction_voids) FROM public.ledger_payout_batches"
        was = conn.execute(count).fetchone()
    with _instead(source, _broken), pytest.raises(psycopg.errors.DivisionByZero):
        _close(as_of)
    with fixture_db() as conn:
        assert conn.execute(count).fetchone() == was


def test_a_missing_creator_or_time_is_an_error_and_an_unknown_one_has_no_block():
    sid, _ = _creator()
    for sids, at in ((None, _now()), ([sid, None], _now()), ([sid], None)):
        with pytest.raises(psycopg.errors.InvalidParameterValue), fixture_db() as conn:
            _new(conn, sids, at)
    with _gate():
        assert _same([str(uuid.uuid4()), sid, sid]) and _same([]) == {}


LEFT_OUT = {
    "held": (FX_SOURCE, FX_SOURCE.replace("CROSS JOIN", "JOIN") + " ON false"),
    "block": ("FROM public.payment_payout_block_rows() b", "FROM (SELECT * FROM public.payment_payout_block_rows() LIMIT 0) b"),
    "gate": ("FROM g CROSS JOIN s", "FROM (SELECT * FROM g LIMIT 0) g CROSS JOIN s")}


@pytest.mark.parametrize("source", LEFT_OUT)
def test_the_comparison_sees_a_source_that_is_left_out(source):
    (clean, *_), as_of = _four()
    did, _ = _paid(clean)
    if source == "block":
        _block(clean, "chargeback_open")
    with {"held": lambda: _held(clean, did), "block": _gate, "gate": lambda: _gate(razorpay="monitor_stale")}[source]():
        assert _same([clean])[clean]
        for compare in (lambda: _same([clean]), lambda: _both_closes(as_of)):
            with _instead(OF, _without(*LEFT_OUT[source])), pytest.raises(AssertionError):
                compare()


# ── one read of the blocks reads the current evidence once, and answers as the old bodies did ─────────────────────────

def _evidence_tuples_of_one_read() -> int:
    with fixture_db() as conn, conn.transaction():
        conn.execute(f"SELECT count(*) FROM {ROWS}")
        return conn.execute("SELECT coalesce(seq_tup_read, 0) + coalesce(idx_tup_fetch, 0) FROM pg_stat_xact_user_tables "
                            "WHERE relid = 'public.payment_integrity_events'::regclass").fetchone()[0]


def test_paid_donations_without_evidence_do_not_make_a_read_of_the_blocks_read_more_evidence():
    sid = _creator()[0]
    for _ in range(5):
        _block(sid, "evaluation_pending")
        _block(sid, "refund_pending")
    before_more = _evidence_tuples_of_one_read()
    for _ in range(30):
        _paid(sid)
    with fixture_db() as conn:
        evidence = conn.execute("SELECT count(*) FROM public.payment_integrity_events").fetchone()[0]
    # once per paid donation, the 30 new ones would read 30 times the whole table
    assert _evidence_tuples_of_one_read() - before_more < 15 * evidence


def _answers(conn) -> tuple[list, list]:
    return (sorted(conn.execute(f"SELECT * FROM {ROWS}").fetchall(), key=repr),
            conn.execute("SELECT id, public.payment_evidence_fp(id) FROM public.donations ORDER BY id").fetchall())


def _as_before(*, empty: bool = False, installed: bool = False) -> list:
    """The answers of 0150's two bodies, after checking that its downgrade texts give the same, in one transaction that is
    rolled back. Its own texts, not the installed ones: later revisions add reasons of their own to the list.
    `installed`: keep the installed fingerprint, for data with owner records, whose references 0150's text does not take."""
    migration = old._load("0150_ledger_creator_reserves.py")
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        if empty:  # undone with the rest
            conn.execute("ALTER TABLE public.payment_integrity_events DISABLE TRIGGER USER")
            conn.execute("DELETE FROM public.payment_integrity_events")
        conn.execute(migration.BLOCK_ROWS_SQL)
        if not installed:
            conn.execute(migration.FP_SQL)
        new = _answers(conn)
        conn.execute(migration._FP_OLD)
        conn.execute(migration._ROWS_OLD)
        was = _answers(conn)
    assert new[1] == was[1], "a fingerprint differs, and fingerprints are stored"
    assert new[0] == was[0]
    return new[0]


def test_the_rows_and_fingerprints_are_those_of_the_bodies_before():
    sid = _creator()[0]
    for reason in REASONS:
        _block(sid, reason)
    did, pid = _paid(sid)  # no evidence at all
    other, other_pid = _paid(sid)
    _evidence(None, pid, "refund", _ref("refund"), "pending", 2500)  # a current row without a donation
    shared = _ref("refund")  # one provider_ref whose rows name two donations; the later row is the current one
    _evidence(did, pid, "refund", shared, "pending", 2500)
    _evidence(other, other_pid, "refund", shared, "pending", 2500, at=1)
    rows = _as_before()
    assert set(REASONS) <= {r[3] for r in rows}
    assert {str(r[0]) for r in rows if r[6] == shared} == {other}
    _as_before(empty=True)
    recorded, recorded_pid = _paid(sid)  # a reversal no signed message named: the owner's record alone
    _owner_record(SimpleNamespace(owner=fixture_db), recorded, recorded_pid, _ref("refund"), "processed", 5)
    assert (recorded, "evaluation_pending") in {(str(r[0]), r[3]) for r in _as_before(installed=True)}
