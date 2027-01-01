"""9159 without a database: the migration as text, the verifier's copy of the rule for a confirmed outcome, and the
monitor's reads of disputes that wait for two people."""

import asyncio
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from importlib import util
from pathlib import Path

import pytest
from pydantic import SecretStr

from app import paymonitor
from app.payments.accounts import PaymentAccounts
from app.payments.razorpay import RazorpayAccount, RazorpayError
from app.payments.verify import outcome_of, outcome_states
from app.stepup.canonical import ACTIONS

MIGRATIONS = Path(__file__).parents[3] / "database/migrations"
(PATH,) = (MIGRATIONS / "versions").glob("9159_*.py")


def _module(path: Path):
    spec = util.spec_from_file_location(f"m_{path.stem}", path)
    module = util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


with _module(MIGRATIONS / "load_once.py").migration_files():  # one by one the chain takes minutes
    M = _module(PATH)


# ── the migration ──────────────────────────────────────────────────────────────────────────────────────────────────

def test_nothing_is_outside_until_the_register_exists():
    assert "SELECT false" in M.OUTSIDE_SQL and "SELECT NULL::timestamptz" in M.OUTSIDE_SQL
    assert "FROM" not in re.sub(r"--[^\n]*", "", M.OUTSIDE_SQL)


def test_no_role_may_read_a_text_a_hash_or_the_passkeys_grant():
    hidden = re.compile(r"reason|evidence|own_check|salt|sha256|grant|fingerprint|money_moved")
    assert not [c for tables in M.COLUMNS.values() for cols in tables.values() for c in cols if hidden.search(c)]
    assert M.PERSONS not in {t for tables in M.COLUMNS.values() for t in tables}


def test_both_actions_are_known_to_the_application():
    assert {M.REPORT_ACTION, M.ANSWER_ACTION} <= set(ACTIONS) and set(M.ACTIONS) == set(ACTIONS)


# ── the rule, replayed ─────────────────────────────────────────────────────────────────────────────────────────────

T = datetime(2026, 12, 20, 9, tzinfo=UTC)
REF, PAY, DID = "disp_A", "pay_A", "0b9c6a52-3f0e-4d6c-9a51-6f2f5f0c1d2e"
UNCONFIRMED, UNSECURED = "dispute_outcome_unconfirmed", "dispute_outcome_unsecured"


def row(status="closed", **over) -> dict:
    return {"kind": "dispute", "provider_ref": REF, "provider_payment_id": PAY, "donation_id": DID, "match_type": "payment",
            "phase": "chargeback", "status": status, "amount_paise": 10000, "currency": "INR", "amount_deducted_paise": 0,
            "conflicting": False, **over}


def event(status="closed", at=0, **over) -> dict:
    t = None if at is None else T + timedelta(minutes=at)
    return {"id": f"{status}{at}", "provider": "razorpay", "kind": "dispute", "provider_ref": REF,
            "provider_payment_id": PAY, "donation_id": DID, "account": "primary", "phase": "chargeback", "status": status, "amount_paise": 10000,
            "currency": "INR", "amount_deducted_paise": 0, "provider_event_at": t, "received_at": T,
            "recorded_at": T, **over}


def said(statement="dispute_won", answer="confirmed", n=1, **over) -> dict:
    return {"id": f"r{n}", "donation_id": DID, "dispute_ref": REF, "payment_id": PAY, "phase": "chargeback",
            "statement": statement, "amount_paise": 10000, "currency": "INR", "deducted_paise": 0, "provider_at": T,
            "recorded_at": T + timedelta(hours=n), "answer_id": answer and f"a{n}", "answer": answer,
            "answered_at": answer and T + timedelta(hours=n, minutes=1), "ended_at": None, "outside": False,
            "outside_at": None, **over}


OUT = {"outside": True, "outside_at": T + timedelta(days=1)}


@pytest.mark.parametrize("stored, reports, events, want", [
    # nobody said anything yet: only an inquiry closed with a deduction of exactly 0 needs nobody
    (row(), [], [event()], ("closed", False, UNCONFIRMED)),
    (row(phase="retrieval"), [], [event(phase="retrieval")], ("closed", False, None)),
    (row(phase="retrieval", amount_deducted_paise=None), [], [event(phase="retrieval", amount_deducted_paise=None)],
     ("closed", False, UNCONFIRMED)),
    (row("won"), [], [event("won")], ("won", False, None)),
    (row(kind="refund", provider_ref="rfnd_A", status="processed"), [], [], ("processed", False, None)),
    # not answered, or rejected
    (row(), [said(answer=None)], [event()], ("closed", False, UNCONFIRMED)),
    (row(), [said(answer="rejected")], [event()], ("closed", False, UNCONFIRMED)),
    # confirmed: "won" counts only with its proof outside, "lost" is deducted before it
    (row(), [said()], [event()], ("closed", False, UNSECURED)),
    (row(), [said(**OUT)], [event()], ("won", False, None)),
    (row(), [said("dispute_lost_in_full")], [event()], ("lost", False, UNSECURED)),
    (row(), [said("dispute_lost_in_full", **OUT)], [event()], ("lost", False, None)),
    # what the provider says since ends it; after "lost" no money comes back by that
    (row(), [said(**OUT)], [event(), event("open", 5)], ("closed", False, UNCONFIRMED)),
    (row(), [said("dispute_lost_in_full", **OUT)], [event(), event("open", 5)], ("closed", True, UNCONFIRMED)),
    (row(amount_deducted_paise=1), [said(**OUT)], [event(), event(at=5, amount_deducted_paise=1)],
     ("closed", False, UNCONFIRMED)),
    (row(), [said(**OUT)], [event(), event(at=None)], ("closed", False, UNCONFIRMED)),
    (row(), [said(**OUT)], [event(), event("open", -5)], ("won", False, None)),  # older: says nothing new
    # one of the two was the same person after all, or a newer report waits
    (row(), [said(ended_at=T + timedelta(days=2), **OUT)], [event()], ("closed", False, UNCONFIRMED)),
    (row(), [said(**OUT), said(n=2, answer=None)], [event()], ("closed", False, UNCONFIRMED)),
    # "won" after a confirmed "lost" is never taken
    (row(), [said("dispute_lost_in_full", **OUT), said(n=2, **OUT)], [event()], ("closed", True, UNCONFIRMED)),
    # the provider names an outcome beside the confirmed one, in the same phase and in a higher one
    (row("lost", amount_deducted_paise=10000), [said(**OUT)], [event(), event("lost", 5, amount_deducted_paise=10000)],
     ("lost", True, None)),
    (row("lost", phase="arbitration", amount_deducted_paise=10000), [said(**OUT)],
     [event(), event("lost", 5, phase="arbitration", amount_deducted_paise=10000)], ("lost", False, None)),
])
def test_the_verifiers_copy_of_a_confirmed_outcome(stored, reports, events, want):
    shown, reason = outcome_of(stored, reports, events)
    assert (shown["status"], shown["conflicting"], reason) == want
    if shown["status"] == "lost":
        assert shown["amount_deducted_paise"] == 10000


def test_a_cut_sees_only_what_was_there():
    reports, events = [said(**OUT)], [event()]
    at = {m: outcome_of(row(), reports, events, T + timedelta(minutes=m)) for m in (30, 60, 61, 24 * 60)}
    assert [(r["status"], reason) for r, reason in at.values()] == [
        ("closed", UNCONFIRMED), ("closed", UNCONFIRMED), ("closed", UNSECURED), ("won", None)]


def test_every_state_a_confirmation_could_have_had_is_enumerated():
    states = outcome_states([None, row("open"), row()], [said("dispute_lost_in_full"), said(n=2, answer="rejected")])
    assert None in states and len(states) == 6
    assert {(s["status"], s["conflicting"], s["amount_deducted_paise"]) for s in states if s} == {
        ("open", False, 0), ("open", True, 0), ("closed", False, 0), ("closed", True, 0), ("lost", False, 10000)}
    assert outcome_states([None, row()], []) == [None, row()]


# ── the monitor's reads by id ──────────────────────────────────────────────────────────────────────────────────────

ACCOUNT = RazorpayAccount("primary", "rzp_test_TESTONLYkey", SecretStr("TEST-ONLY-secret"), None)


def cases(unread: list, client, listed=()) -> tuple[list, list]:
    asked = []

    class Cur:
        async def execute(self, sql, params=None):
            assert "provider_cases_unread" in sql
            asked.append(params)

        async def fetchall(self):
            return unread

    class Conn:
        @asynccontextmanager
        async def transaction(self):
            yield

        @asynccontextmanager
        async def cursor(self):
            yield Cur()

    @asynccontextmanager
    async def connect():
        yield Conn()
    monitor = paymonitor.Monitor(connect, PaymentAccounts({"primary": ACCOUNT}), client)
    return asyncio.run(monitor._cases([ACCOUNT], list(listed))), asked


class Client:
    def __init__(self):
        self.read = []

    async def dated_dispute(self, account, ref):
        assert account is ACCOUNT
        self.read.append(ref)
        if ref == "disp_GONE":
            raise RazorpayError("not_found")
        return {"id": ref, "payment_id": "pay_A", "status": "closed", "phase": "chargeback", "amount": 10000,
                "currency": "INR", "amount_deducted": 0}, None


def logged(caplog) -> list:
    """The monitor's own lines: asyncio writes a debug line of its own."""
    return [r for r in caplog.records if r.name == paymonitor.log.name]


def test_a_dispute_that_cannot_be_read_does_not_stop_the_others(caplog):
    client = Client()
    items, asked = cases([("disp_GONE", "primary"), ("disp_B", "another_account"), ("disp_C", "primary")], client,
                         [{"provider_ref": "disp_LISTED"}])
    assert asked == [(["disp_LISTED"], paymonitor.MAX_CASE_READS + 1)] and client.read == ["disp_GONE", "disp_C"]
    assert items == [{"kind": "dispute", "provider_ref": "disp_C", "payment_id": "pay_A", "status": "closed",
                      "phase": "chargeback", "amount": 10000, "currency": "INR", "deducted": 0, "account": "primary",
                      "mode": "test"}]
    (line,) = logged(caplog)
    assert (line.read, line.failed, line.limit_reached) == (1, 2, False)
    assert "disp_" not in line.getMessage()


def test_the_limit_is_kept_and_said(caplog):
    client = Client()
    items, _ = cases([(f"disp_{n}", "primary") for n in range(paymonitor.MAX_CASE_READS + 1)], client)
    assert len(items) == len(client.read) == paymonitor.MAX_CASE_READS and logged(caplog)[0].limit_reached is True


def test_nothing_waiting_reads_and_logs_nothing(caplog):
    client = Client()
    assert cases([], client)[0] == [] == client.read and not logged(caplog)


def test_an_older_listing_that_fails_is_no_complete_one_whatever_can_be_read_by_id():
    """The payout gate counts the last complete daily listing: it closes when it is due, not later."""
    recorded, read = [], []

    @asynccontextmanager
    async def connect():
        class Cur:
            async def execute(self, sql, params=None):
                assert "payment_razorpay_coverage" in sql

            async def fetchone(self):
                return T, None, None

        class Conn:
            @asynccontextmanager
            async def transaction(self):
                yield

            @asynccontextmanager
            async def cursor(self):
                yield Cur()
        yield Conn()
    monitor = paymonitor.Monitor(connect, PaymentAccounts({"primary": ACCOUNT}), Client(),
                                 clock=lambda: (T + timedelta(hours=1)).timestamp())
    listings = iter([[], RazorpayError("page_cap")])

    async def listed(accounts, since, until):
        if isinstance(answer := next(listings), Exception):
            raise answer
        return answer

    async def record(items, start=None, through=None, error=None):
        recorded.append((items, start is not None, error))
        return 0

    async def by_id(accounts, items):
        read.append(items)
        return []
    monitor._listed, monitor._record, monitor._cases = listed, record, by_id
    assert asyncio.run(monitor._reconcile({})) == "reconciler_page_cap"
    assert recorded == [([], True, None), (None, False, "reconciler_page_cap")] and read == []
