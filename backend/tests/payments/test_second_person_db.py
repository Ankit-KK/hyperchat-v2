"""Two administrators decide what a Razorpay dispute "closed" without an outcome meant (9159) on PostgreSQL: who may, what
is refused, when a confirmed outcome counts, and that a donation stays blocked until then. Synthetic data; the passkey
approvals are real, the functions are called as the application's own role calls them."""

import asyncio
import hashlib
import importlib.util
import json
from pathlib import Path

import psycopg
import pytest

from app.payments import provider_cases
from app.payments.repository import PaymentRepository
from app.stepup.grants import Grant
from tests.integration import db, fixture_db, make_user, requires_db
from tests.jobs.test_jobs_db import factory
from tests.payments.test_accounting_db import _creator, _evidence, _paid, _ref, _settle, _state
from tests.payments.test_payout_batches_db import _admin_session
from tests.stepup.session_recheck import CASES, Op
from tests.stepup.test_mfa_api import ceremony, consumed
from tests.stepup.test_sec_a_f_db import api  # noqa: F401 (fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("accounting_active")]

REPORT, ANSWER = "provider.case.report", "provider.case.answer"
PAPER = hashlib.sha256(b"the provider's letter").hexdigest()
OTHER_PAPER = hashlib.sha256(b"another letter").hexdigest()
REASON = "the provider's letter names the outcome of this dispute"
WHERE, OWN_CHECK = "letter 12 in the folder", "read in the provider's dashboard"
UNCONFIRMED, UNSECURED = "dispute_outcome_unconfirmed", "dispute_outcome_unsecured"
WON, LOST = "dispute_won", "dispute_lost_in_full"
AMOUNT = 10000


# ── who, and what they do ──────────────────────────────────────────────────────────────────────────────────────────

class Person:
    """An administrator with an own passkey; `code`: the entry the database owner made for the account (None: none)."""

    def __init__(self, api, name: str, code: str | None) -> None:  # noqa: F811
        self.b, self.h, self.auth, self.uid = _admin_session(api, f"authtest-second-{name}")
        if code:
            enter(self.uid, code)

    def approve(self, action: str, target: str, params: dict) -> str:
        return ceremony(self.b, self.h, self.auth, action, target, params)["grant_id"]


def enter(uid: str, code: str) -> None:
    with fixture_db() as conn:
        conn.execute("SELECT public.administrator_person_set(%s, %s, %s)", (uid, code, "entered for a synthetic test"))


@pytest.fixture
def people(api):  # noqa: F811
    """Two administrators who are two persons."""
    return Person(api, "first", "P1"), Person(api, "second", "P2")


def _bound(grant: str) -> tuple:
    with fixture_db() as owner:
        return owner.execute("SELECT user_id, session_id, action, target, params_hash FROM public.stepup_grants "
                             "WHERE id = %s", (grant,)).fetchone()


def consume(conn, grant: str) -> str:
    return conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)", (grant, *_bound(grant))).fetchone()[0]


def spend(conn, grant: str) -> None:
    """What a route does first, in the same transaction."""
    assert consume(conn, grant) == "ok"


def claim(conn, grant: str, anchor: str) -> None:
    """What the function does before its row, for a test that writes the row itself: the table guard asks for a claimed
    approval, and without this every such insert stops there, whatever the test meant to show."""
    conn.execute("SELECT public.stepup_claim(%s, %s, %s, %s, %s, %s)", (*_bound(grant), anchor))


def read(who: Person, ref: str) -> dict:
    with db() as conn:
        return conn.execute("SELECT public.provider_case_read(%s, %s)", (who.uid, ref)).fetchone()[0]


def twice(paper: str) -> str:
    """The approval names the hash of the file's hash: the stored value stands in no challenge."""
    return hashlib.sha256(paper.encode()).hexdigest()


def report_grant(who: Person, ref: str, statement: str, *, money=False, reason=REASON, where=WHERE, paper=PAPER,
                 fingerprint=None) -> tuple[str, tuple]:
    fingerprint = fingerprint or read(who, ref)["fingerprint"]
    grant = who.approve(REPORT, f"provider-case:{ref}", {
        "statement": statement, "fingerprint": fingerprint, "reason": reason, "evidence_ref": where,
        "evidence": twice(paper), "money_moved": money})
    return grant, (ref, statement, fingerprint, reason, where, paper, money)


CALL_REPORT = "SELECT public.provider_case_report(%s, %s, %s, %s, %s, %s, %s)"
CALL_ANSWER = "SELECT public.provider_case_answer(%s, %s, %s, %s, %s, %s)"


def call(sql: str, args: tuple, grant: str | None) -> dict:
    """One transaction as the application's role; a refusal rolls back, as the route will."""
    with db() as conn, conn.transaction() as tx:
        if grant:
            spend(conn, grant)
        result = conn.execute(sql, args).fetchone()[0]
        if result["result"] not in ("reported", "answered"):
            raise psycopg.Rollback(tx)
    return result  # type: ignore[possibly-undefined]


def report(who: Person, ref: str, statement: str, **over) -> dict:
    grant, args = report_grant(who, ref, statement, **over)
    return call(CALL_REPORT, args, grant)


def answer_grant(who: Person, report_id: str, answer="confirmed", *, money=False, reason=REASON, own=OWN_CHECK,
                 paper: str | None = PAPER) -> tuple[str, tuple]:
    grant = who.approve(ANSWER, f"provider-case-report:{report_id}", {
        "answer": answer, "reason": reason, "own_check": own, "evidence": paper and twice(paper), "money_moved": money})
    return grant, (report_id, answer, reason, own, paper, money)


def answer(who: Person, report_id: str, answer="confirmed", **over) -> dict:
    grant, args = answer_grant(who, report_id, answer, **over)
    return call(CALL_ANSWER, args, grant)


def confirmed(people, ref: str, statement: str, **over) -> str:
    """Reported by the first person and confirmed by the second: the report's id."""
    first, second = people
    r = report(first, ref, statement, **over)
    assert r["result"] == "reported", r
    a = answer(second, r["report_id"], **{k: v for k, v in over.items() if k == "money"})
    assert a["result"] == "answered", a
    return r["report_id"]


@pytest.fixture
def outside(monkeypatch):
    """The proof that a record is outside this server, as if the register existed. The function answers "no" otherwise."""
    def replace(answer: str, at: str) -> None:
        with fixture_db() as conn:
            conn.execute("CREATE OR REPLACE FUNCTION public.recovery_is_outside(p_entry uuid) RETURNS boolean LANGUAGE sql "
                         f"STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$ SELECT {answer} $$")
            conn.execute("CREATE OR REPLACE FUNCTION public.recovery_outside_at(p_entry uuid) RETURNS timestamptz LANGUAGE "
                         f"sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$ SELECT {at} $$")
    yield lambda at="now()": replace("true", at)
    replace("false", "NULL::timestamptz")


# ── donations and their disputes ───────────────────────────────────────────────────────────────────────────────────

class Paid:
    """A paid donation and one dispute; `says`: one more message of the provider about it."""

    def __init__(self, status="closed", **said) -> None:
        self.did, self.pid = _paid(_creator())
        self.ref, self.at = _ref("dispute"), 0
        if status:
            self.says(status, **said)

    def says(self, status: str, *, at: int | None = None, amount=AMOUNT, deducted: int | None = 0, **more) -> None:
        self.at = self.at + 10 if at is None else at
        _evidence(self.did, self.pid, "dispute", self.ref, status, amount, deducted=deducted, at=self.at, **more)

    def says_without_a_time(self, status: str) -> None:
        self.says(status)
        with fixture_db() as conn:  # append-only: the guard is off for this one made-up row
            conn.execute("ALTER TABLE public.payment_integrity_events DISABLE TRIGGER payment_integrity_events_guard")
            conn.execute("UPDATE public.payment_integrity_events SET provider_event_at = NULL WHERE provider_ref = %s "
                         "AND provider_event_at = to_timestamp(1800000000 + %s)", (self.ref, self.at))
            conn.execute("ALTER TABLE public.payment_integrity_events ENABLE TRIGGER payment_integrity_events_guard")

    @property
    def reasons(self) -> list[str]:
        with fixture_db() as conn:
            return [r for (r,) in conn.execute("SELECT DISTINCT reason FROM public.payment_payout_block_rows() "
                                               "WHERE donation_id = %s ORDER BY 1", (self.did,))]

    def shown(self, view="payment_integrity_current") -> tuple:
        """(status, deduction, conflicting) of the dispute."""
        with db() as conn:
            return conn.execute(f"SELECT status, amount_deducted_paise, conflicting FROM public.{view} "
                                "WHERE provider_ref = %s", (self.ref,)).fetchone()


def rows(table: str, where: str = "true", args: tuple = ()) -> int:
    with fixture_db() as conn:
        return conn.execute(f"SELECT count(*) FROM public.{table} WHERE {where}", args).fetchone()[0]


# ── a "closed" dispute is blocked until two people said what it meant ──────────────────────────────────────────────

def test_a_closed_dispute_blocks_the_donation():
    """Red before 9159: the block ended at "closed", whatever it meant."""
    d = Paid()
    _settle(d.did)
    assert d.reasons == [UNCONFIRMED] and _state(d.did)[0] == 0


@pytest.mark.parametrize("phase, deducted, blocked", [
    ("retrieval", 0, False), ("retrieval", None, True), ("retrieval", 1, True), ("chargeback", 0, True)])
def test_only_an_inquiry_closed_without_a_deduction_needs_nobody(phase, deducted, blocked):
    d = Paid(phase=phase, deducted=deducted)
    _settle(d.did)
    assert (UNCONFIRMED in d.reasons) == blocked


@pytest.mark.parametrize("status, deducted", [("won", 0), ("lost", AMOUNT)])
def test_an_outcome_the_provider_named_needs_nobody(status, deducted):
    d = Paid(status, deducted=deducted)
    _settle(d.did)
    assert d.reasons == []


def test_lost_is_deducted_at_once_and_blocked_until_the_record_is_outside(people, outside):
    d = Paid()
    _settle(d.did)
    confirmed(people, d.ref, LOST, money=True)
    assert d.shown() == ("lost", AMOUNT, False) and d.shown("payment_provider_current") == ("closed", 0, False)
    assert _settle(d.did) is not None and _state(d.did)[0] == AMOUNT
    assert d.reasons == [UNSECURED]
    outside()
    assert d.reasons == [] and _state(d.did)[0] == AMOUNT
    _settle(d.did)
    assert _state(d.did)[0] == AMOUNT  # once


def test_won_counts_only_after_the_record_is_outside(people, outside):
    d = Paid()
    _settle(d.did)
    confirmed(people, d.ref, WON)
    assert d.shown() == ("closed", 0, False) and d.reasons == [UNSECURED]
    outside()
    assert d.shown() == ("won", 0, False)
    assert d.reasons == ["evaluation_pending"]  # no free moment before it is settled
    _settle(d.did)
    assert d.reasons == [] and _state(d.did)[0] == 0


def test_the_age_of_a_late_outcome_is_not_the_age_of_its_evidence(people, outside):
    """An old dispute would close the payout gate of the whole provider at once."""
    d = Paid()
    _settle(d.did)
    with fixture_db() as conn:
        conn.execute("ALTER TABLE public.payment_integrity_events DISABLE TRIGGER payment_integrity_events_guard")
        conn.execute("UPDATE public.payment_integrity_events SET recorded_at = now() - interval '60 days' "
                     "WHERE provider_ref = %s", (d.ref,))
        conn.execute("ALTER TABLE public.payment_integrity_events ENABLE TRIGGER payment_integrity_events_guard")
    confirmed(people, d.ref, WON)

    def old() -> bool:
        with fixture_db() as conn:
            return conn.execute("SELECT since < now() - interval '10 minutes' FROM public.payment_payout_block_rows() "
                                "WHERE donation_id = %s AND reason = 'evaluation_pending'", (d.did,)).fetchone()[0]
    outside()
    assert not old()
    outside("NULL::timestamptz")  # the time of the proof is missing: the old time counts
    assert old()


# ── when a confirmed outcome counts ────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("then", [
    {"amount": AMOUNT - 1}, {"currency": "USD"}, {"deducted": 1}, {"deducted": None}])
def test_a_newer_closed_with_another_value_ends_the_outcome(people, outside, then):
    d = Paid()
    outside()
    confirmed(people, d.ref, WON)
    assert d.shown()[0] == "won"
    d.says("closed", **then)
    _settle(d.did)
    assert d.shown()[0] == "closed" and UNCONFIRMED in d.reasons


def test_open_again_after_closed_blocks_although_the_view_hides_it(people, outside):
    """Red while the rule reads the view: "closed" stands above a newer "open" of the same phase."""
    d = Paid()
    outside()
    confirmed(people, d.ref, WON)
    d.says("open")
    assert d.shown("payment_provider_current")[0] == "closed"
    _settle(d.did)
    assert UNCONFIRMED in d.reasons
    d.says("closed")  # closed once more: something else was said in between
    _settle(d.did)
    assert UNCONFIRMED in d.reasons
    confirmed(people, d.ref, WON)  # two people again
    _settle(d.did)
    assert d.reasons == []


def test_a_repeated_closed_and_an_older_message_change_nothing(people, outside):
    d = Paid(at=100)
    outside()
    confirmed(people, d.ref, WON)
    d.says("closed", at=200)
    d.says("open", at=50)
    _settle(d.did)
    assert d.shown()[0] == "won" and d.reasons == []


@pytest.mark.parametrize("status", ["closed", "open"])
def test_a_message_without_a_time_blocks(people, outside, status):
    d = Paid()
    outside()
    confirmed(people, d.ref, WON)
    d.says_without_a_time(status)
    _settle(d.did)
    assert UNCONFIRMED in d.reasons
    assert report(people[0], d.ref, WON)["result"] == "case_not_clear"


def test_a_lost_that_ended_gives_no_money_back(people):
    d = Paid()
    confirmed(people, d.ref, LOST, money=True)
    _settle(d.did)
    d.says("open")
    assert d.shown()[2] is True  # a contradiction, not "nothing is lost"
    _settle(d.did)
    assert _state(d.did)[:2] == (AMOUNT, "H-CONFLICT") and "accounting_hold" in d.reasons


@pytest.mark.parametrize("status, deducted", [("won", 0), ("lost", AMOUNT)])
def test_a_named_outcome_beside_closed_is_held(people, status, deducted):
    d = Paid()
    confirmed(people, d.ref, LOST, money=True)
    _settle(d.did)
    d.says(status, deducted=deducted)
    _settle(d.did)
    assert _state(d.did)[:2] == (AMOUNT, "H-CONFLICT")


@pytest.mark.parametrize("status, deducted, reversed_paise", [("won", 0, 0), ("lost", AMOUNT, AMOUNT)])
def test_the_provider_s_word_in_a_higher_phase_counts(people, status, deducted, reversed_paise):
    d = Paid()
    confirmed(people, d.ref, LOST, money=True)
    _settle(d.did)
    d.says("closed", phase="pre_arbitration")
    _settle(d.did)
    assert _state(d.did)[:2] == (AMOUNT, "H-CONFLICT") and UNCONFIRMED in d.reasons
    d2 = Paid()
    confirmed(people, d2.ref, LOST, money=True)
    _settle(d2.did)
    d2.says(status, phase="pre_arbitration", deducted=deducted)
    _settle(d2.did)
    assert _state(d2.did)[:2] == (reversed_paise, None) and d2.reasons == []


def test_a_newer_unanswered_report_takes_the_older_outcome_back(people, outside):
    """After a restore the older confirmation comes back beside a report written meanwhile."""
    d = Paid()
    outside()
    rid = confirmed(people, d.ref, WON)
    with fixture_db() as conn:
        conn.execute("ALTER TABLE public.provider_case_reports DISABLE TRIGGER provider_case_reports_record")
        columns = ("payment_id, donation_id, dispute_ref, phase, statement, amount_paise, currency, deducted_paise, "
                   "provider_at, money_moved, evidence_ref, evidence_sha256, reason, text_salt, reason_sha256, "
                   "evidence_ref_sha256, fingerprint, actor_user_id")
        conn.execute(f"INSERT INTO public.provider_case_reports ({columns}, grant_id) SELECT {columns}, gen_random_uuid() "
                     "FROM public.provider_case_reports WHERE id = %s", (rid,))
        conn.execute("ALTER TABLE public.provider_case_reports ENABLE TRIGGER provider_case_reports_record")
    assert d.shown()[0] == "closed"


# ── who may answer ─────────────────────────────────────────────────────────────────────────────────────────────────

def reported(who: Person, statement=WON) -> tuple[Paid, str]:
    d = Paid()
    return d, report(who, d.ref, statement)["report_id"]


def unanswered(d: Paid, report_id: str) -> None:
    assert rows("provider_case_answers", "report_id = %s", (report_id,)) == 0 and d.shown()[0] == "closed"


def test_nobody_answers_the_own_report(people):
    d, rid = reported(people[0])
    grant, args = answer_grant(people[0], rid)
    assert call(CALL_ANSWER, args, grant)["result"] == "own_report" and not consumed(grant)
    unanswered(d, rid)


@pytest.mark.parametrize("entries, result", [
    ({}, "no_person_entry"), ({"before": "P1"}, "same_person"), ({"after": "P3"}, "no_person_entry"),
    ({"before": "P1", "after": "P3"}, "same_person"), ({"before": "P3"}, None)])
def test_the_two_accounts_are_two_persons_from_the_report_until_now(api, entries, result):  # noqa: F811
    first, second = Person(api, "first", "P1"), Person(api, "third", entries.get("before"))
    d, rid = reported(first)
    if "after" in entries:
        enter(second.uid, entries["after"])
    got = answer(second, rid)["result"]
    assert got == (result or "answered")
    if result:
        unanswered(d, rid)


def test_a_person_who_was_somebody_else_in_between_does_not_answer(people):
    first, second = people
    d, rid = reported(first)
    enter(second.uid, "P1")
    enter(second.uid, "P2")
    assert answer(second, rid)["result"] == "same_person"
    unanswered(d, rid)


def test_a_reporter_without_an_entry_can_never_be_confirmed(api):  # noqa: F811
    first, second = Person(api, "first", None), Person(api, "second", "P2")
    d, rid = reported(first)
    enter(first.uid, "P1")  # too late
    assert answer(second, rid)["result"] == "no_person_entry"
    unanswered(d, rid)


def test_an_answer_needs_a_passkey_for_exactly_this_report(people):
    first, second = people
    d, rid = reported(first)
    d2, rid2 = reported(first)
    assert call(CALL_ANSWER, answer_grant(second, rid)[1], None)["result"] == "step_up_required"
    grant, _ = answer_grant(second, rid2)
    with pytest.raises(psycopg.Error, match="needs its own"):
        call(CALL_ANSWER, answer_grant(second, rid)[1], grant)
    unanswered(d, rid)
    unanswered(d2, rid2)


@pytest.mark.parametrize("case", list(CASES))
def test_the_session_of_the_approval_is_checked_again_right_before_the_answer(people, case):
    d, rid = reported(people[0])
    grant, args = answer_grant(people[1], rid)
    CASES[case](Op(grant, lambda conn: conn.execute(CALL_ANSWER, args).fetchone()[0]["result"],
                   lambda: rows("provider_case_answers", "report_id = %s", (rid,)), "answered", "already_answered",
                   lock=f"1 FROM public.donations WHERE id = '{d.did}' FOR UPDATE"))


@pytest.mark.parametrize("case", list(CASES))
def test_the_session_of_the_approval_is_checked_again_right_before_the_report(people, case):
    d = Paid()
    grant, args = report_grant(people[0], d.ref, WON)
    CASES[case](Op(grant, lambda conn: conn.execute(CALL_REPORT, args).fetchone()[0]["result"],
                   lambda: rows("provider_case_reports", "dispute_ref = %s", (d.ref,)), "reported", "case_changed",
                   lock=f"1 FROM public.donations WHERE id = '{d.did}' FOR UPDATE"))


def test_the_table_itself_refuses_a_second_answer_of_the_same_person(people):
    """The database owner, who can call no function around it, is refused as well."""
    d, rid = reported(people[0])
    grant, _ = answer_grant(people[0], rid)
    with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="answered by another person"), \
            conn.transaction():
        spend(conn, grant)  # the approval is in order: only the person is wrong
        claim(conn, grant, "provider_case_answers.insert")
        conn.execute("INSERT INTO public.provider_case_answers (report_id, answer, reason, own_check, evidence_sha256, "
                     "money_moved, actor_user_id, grant_id) VALUES (%s, 'confirmed', %s, %s, %s, false, %s, %s)",
                     (rid, REASON, OWN_CHECK, PAPER, people[0].uid, grant))
    unanswered(d, rid)


# ── what is reported and answered ──────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("statement, deducted, money, result", [
    (LOST, AMOUNT, False, "reported"), (LOST, 0, True, "reported"), (LOST, None, True, "reported"),
    (LOST, 0, False, "deduction_unclear"), (LOST, None, False, "deduction_unclear"),
    (LOST, AMOUNT - 1, False, "deduction_unclear"), (LOST, AMOUNT - 1, True, "deduction_unclear"),
    (WON, 0, False, "reported"), (WON, None, False, "reported"),
    (WON, AMOUNT, False, "deduction_unclear"), (WON, AMOUNT, True, "reported")])
def test_the_statement_must_fit_the_signed_deduction(people, statement, deducted, money, result):
    d = Paid(deducted=deducted)
    assert report(people[0], d.ref, statement, money=money)["result"] == result
    assert rows("provider_case_reports", "dispute_ref = %s", (d.ref,)) == (result == "reported")


def test_an_answer_repeats_the_ticked_sentence(people):
    d = Paid()
    rid = report(people[0], d.ref, LOST, money=True)["report_id"]
    assert answer(people[1], rid)["result"] == "sentence_differs"
    assert answer(people[1], rid, money=True)["result"] == "answered"


def test_the_second_person_shows_the_same_file_and_an_own_check(people):
    d, rid = reported(people[0])
    assert answer(people[1], rid, paper=OTHER_PAPER)["result"] == "other_file"
    assert answer(people[1], rid, paper=None)["result"] == "bad_request"
    assert answer(people[1], rid, own=WHERE.upper())["result"] == "own_check_missing"
    assert answer(people[1], rid, own="ab")["result"] == "bad_request"
    unanswered(d, rid)


def test_a_changed_case_can_be_rejected_and_not_confirmed(people):
    d, rid = reported(people[0])
    d.says("open")
    assert answer(people[1], rid)["result"] == "case_changed"
    assert answer(people[1], rid, "rejected", paper=None)["result"] == "answered"
    assert UNCONFIRMED in d.reasons
    assert [r["answer"] for r in read(people[0], d.ref)["reports"]] == ["rejected"]
    assert answer(people[1], rid)["result"] == "already_answered"


def test_a_report_names_the_state_that_was_read(people):
    d = Paid()
    seen = read(people[0], d.ref)["fingerprint"]
    d.says("closed", amount=AMOUNT - 1)
    assert report(people[0], d.ref, WON, fingerprint=seen)["result"] == "case_changed"


def test_only_the_newest_report_is_answered_and_a_settled_case_takes_no_more(people, outside):
    d, old = reported(people[0])
    new = report(people[0], d.ref, WON)["report_id"]
    assert answer(people[1], old)["result"] == "replaced"
    assert answer(people[1], new)["result"] == "answered"
    assert report(people[0], d.ref, WON)["result"] == "case_settled"  # also while the proof is missing


@pytest.mark.parametrize("phase", ["chargeback", "pre_arbitration"])
def test_won_after_a_confirmed_lost_is_refused(people, phase):
    d = Paid()
    confirmed(people, d.ref, LOST, money=True)
    d.says("closed", phase=phase, amount=AMOUNT - 1)
    assert report(people[0], d.ref, WON)["result"] == "won_after_lost"
    assert report(people[0], d.ref, LOST, money=True)["result"] == "reported"


@pytest.mark.parametrize("over", [{"reason": "too short"}, {"where": ""}, {"where": " x"}, {"paper": "nothing"}])
def test_a_malformed_report_is_refused(people, over):
    d = Paid()
    assert report(people[0], d.ref, WON, **over)["result"] == "bad_request"


def test_what_is_no_closed_dispute_of_a_paid_donation_takes_no_report(people):
    assert report(people[0], Paid("open").ref, WON, fingerprint="0" * 64)["result"] == "case_not_clear"
    assert report(people[0], "disp_TESTnobody", WON, fingerprint="0" * 64)["result"] == "not_found"


# ── what is kept, and who sees it ──────────────────────────────────────────────────────────────────────────────────

RUNTIME = ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
           "hyperchat_paymonitor", "hyperchat_alertdelivery")


def test_no_runtime_role_reads_a_text_or_writes_a_row(people):
    d, rid = reported(people[0])
    assert answer(people[1], rid)["result"] == "answered"
    for role in RUNTIME:
        for sql in ("SELECT * FROM public.administrator_persons", "SELECT reason FROM public.provider_case_reports",
                    "SELECT evidence_sha256 FROM public.provider_case_reports",
                    "SELECT own_check FROM public.provider_case_answers", "DELETE FROM public.provider_case_answers",
                    "UPDATE public.provider_case_reports SET reason = 'x'",
                    "INSERT INTO public.provider_case_ends DEFAULT VALUES",
                    "SELECT public.administrator_person_set(gen_random_uuid(), 'P9', 'a runtime role has no right')"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), db(role) as conn:
                conn.execute(sql)
    with fixture_db() as conn:
        for table in ("administrator_persons", "provider_case_reports", "provider_case_answers"):
            for sql in (f"UPDATE public.{table} SET reason = reason", f"DELETE FROM public.{table}",
                        f"TRUNCATE public.{table} CASCADE"):
                with pytest.raises(psycopg.Error), conn.transaction():
                    conn.execute(sql)


def test_the_file_s_hash_appears_nowhere_a_person_can_read(people):
    d, rid = reported(people[0])
    other = answer(people[1], rid, paper=OTHER_PAPER)
    assert answer(people[1], rid)["result"] == "answered"
    shown = json.dumps([other, read(people[0], d.ref)])
    with fixture_db() as conn:
        shown += str(conn.execute("SELECT canonical FROM public.stepup_challenges").fetchall())
        shown += str(conn.execute("SELECT context FROM public.system_alerts").fetchall())
    assert PAPER not in shown and WHERE in shown


def test_each_text_keeps_a_hash_with_a_random_value(people):
    _, rid = reported(people[0])
    with fixture_db() as conn:
        row = conn.execute("SELECT text_salt::text, reason, reason_sha256, evidence_ref, evidence_ref_sha256 "
                           "FROM public.provider_case_reports WHERE id = %s", (rid,)).fetchone()
    for name, text, kept in (("reason", row[1], row[2]), ("evidence_ref", row[3], row[4])):
        assert hashlib.sha256(f"{row[0]}|{name}|{text}".encode()).hexdigest() == kept
    assert row[2] != row[4]


def test_the_read_needs_a_present_administrator(people):
    d = Paid()
    stranger = make_user("authtest-second-stranger@example.invalid")
    with db() as conn:
        assert conn.execute("SELECT public.provider_case_read(%s, %s)", (stranger, d.ref)).fetchone()[0] == {
            "result": "not_authorized"}


# ── persons entered later ──────────────────────────────────────────────────────────────────────────────────────────

def alerts(kind: str, needle: str) -> int:
    return rows("system_alerts", "context ->> 'kind' = %s AND context::text LIKE %s", (kind, f"%{needle}%"))


def test_a_later_entry_that_joins_the_two_ends_an_outcome_that_has_not_taken_effect(people, outside):
    d = Paid()
    _settle(d.did)
    rid = confirmed(people, d.ref, WON)
    enter(people[1].uid, "P1")
    assert rows("provider_case_ends e JOIN public.provider_case_answers a ON a.id = e.answer_id",
                "a.report_id = %s", (rid,)) == 1
    assert alerts("second_person_same", d.ref) == 1
    outside()
    assert d.shown()[0] == "closed" and d.reasons == [UNCONFIRMED]  # not pending: the gate stays open


def test_a_later_entry_leaves_what_has_taken_effect_and_tells_the_owner(people, outside):
    d = Paid()
    outside()
    rid = confirmed(people, d.ref, WON)
    _settle(d.did)
    enter(people[1].uid, "P1")
    assert d.shown()[0] == "won" and d.reasons == [] and alerts("second_person_same", d.ref) == 1
    assert rows("provider_case_ends e JOIN public.provider_case_answers a ON a.id = e.answer_id",
                "a.report_id = %s", (rid,)) == 0


def test_a_lost_whose_two_people_are_one_keeps_the_deduction_and_is_held(people):
    d = Paid()
    confirmed(people, d.ref, LOST, money=True)
    _settle(d.did)
    enter(people[1].uid, "P1")
    _settle(d.did)
    assert _state(d.did)[:2] == (AMOUNT, "H-CONFLICT")


# ── what the owner is told ─────────────────────────────────────────────────────────────────────────────────────────

def test_a_confirmation_writes_its_alert(people):
    d = Paid()
    rid = confirmed(people, d.ref, WON)
    with fixture_db() as conn:
        [(context,)] = conn.execute("SELECT context FROM public.system_alerts WHERE context ->> 'kind' = "
                                    "'second_person_confirmed' AND context ->> 'report_id' = %s", (rid,)).fetchall()
    assert (context["provider_ref"], context["statement"]) == (d.ref, WON) and REASON not in json.dumps(context)


def others_with_a_passkey(*people: Person) -> list[str]:
    with fixture_db() as conn:
        return [u for (u,) in conn.execute("SELECT DISTINCT user_id::text FROM public.webauthn_credentials WHERE status = "
                                           "'active' AND user_id <> ALL (%s::uuid[])", ([p.uid for p in people],))]


def monitor() -> None:
    with fixture_db() as conn:
        conn.execute("SELECT public.payment_reversal_monitor(100000)")


def test_the_owner_hears_once_a_day_that_nobody_can_confirm(api):  # noqa: F811
    first, second = Person(api, "first", "P1"), Person(api, "second", "P1")
    for other in others_with_a_passkey(first, second):  # left behind by other tests: the same person too
        enter(other, "P1")
    d, _ = reported(first)
    report(first, d.ref, WON)
    monitor()
    assert alerts("second_person_missing", d.ref) == 1
    with fixture_db() as conn:
        conn.execute("DELETE FROM public.system_alerts WHERE context ->> 'kind' = 'second_person_missing'")
    monitor()
    assert alerts("second_person_missing", d.ref) == 1
    with fixture_db() as conn:
        conn.execute("DELETE FROM public.system_alerts WHERE context ->> 'kind' = 'second_person_missing'")
    enter(second.uid, "P2")
    monitor()
    assert alerts("second_person_missing", d.ref) == 1  # for this report they stay the person they were then
    with fixture_db() as conn:
        conn.execute("DELETE FROM public.system_alerts WHERE context ->> 'kind' = 'second_person_missing'")
    report(first, d.ref, WON)  # made again, two persons from here on
    monitor()
    assert alerts("second_person_missing", d.ref) == 0


# ── at the same moment ─────────────────────────────────────────────────────────────────────────────────────────────

def test_of_two_answers_at_once_one_is_kept(api, people):  # noqa: F811
    third = Person(api, "third", "P3")
    d, rid = reported(people[0])
    grant, args = answer_grant(people[1], rid)
    other, other_args = answer_grant(third, rid, "rejected")
    with db() as one, db() as two:
        two.execute("SET lock_timeout = '200ms'")
        with one.transaction():
            spend(one, grant)
            assert one.execute(CALL_ANSWER, args).fetchone()[0]["result"] == "answered"
            with pytest.raises(psycopg.errors.LockNotAvailable), two.transaction():
                spend(two, other)
                two.execute(CALL_ANSWER, other_args)
    assert call(CALL_ANSWER, other_args, other)["result"] == "already_answered"


def test_an_entry_of_a_person_waits_for_a_running_answer(people):
    d, rid = reported(people[0])
    grant, args = answer_grant(people[1], rid)
    with db() as one, fixture_db() as owner:
        owner.execute("SET lock_timeout = '200ms'")
        with one.transaction():
            spend(one, grant)
            assert one.execute(CALL_ANSWER, args).fetchone()[0]["result"] == "answered"
            with pytest.raises(psycopg.errors.LockNotAvailable), owner.transaction():
                owner.execute("SELECT public.administrator_person_set(%s, 'P1', 'entered while an answer runs')",
                              (people[1].uid,))
    enter(people[1].uid, "P1")
    assert alerts("second_person_same", d.ref) == 1


def test_an_entry_of_a_person_waits_for_the_settling_of_an_outcome(people, outside):
    """The settling reads the outcome; the list of persons, which can end it, changes before or after, never between."""
    d = Paid()
    confirmed(people, d.ref, WON)
    outside()
    with db() as worker, fixture_db() as owner:
        owner.execute("SET lock_timeout = '200ms'")
        with worker.transaction():
            worker.execute("SELECT pg_advisory_xact_lock_shared(hashtextextended('hyperchat:administrator-persons', 0))")
            with pytest.raises(psycopg.errors.LockNotAvailable), owner.transaction():
                owner.execute("SELECT public.administrator_person_set(%s, 'P1', 'entered while an outcome is settled')",
                              (people[1].uid,))


# ── all or nothing ─────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_confirmation_whose_alert_cannot_be_written_confirms_nothing(people):
    d, rid = reported(people[0])
    grant, args = answer_grant(people[1], rid)
    with fixture_db() as conn:
        conn.execute("ALTER TABLE public.system_alerts ADD CONSTRAINT authtest_no_second_person CHECK "
                     "(context ->> 'kind' IS DISTINCT FROM 'second_person_confirmed') NOT VALID")
    try:
        with pytest.raises(psycopg.errors.CheckViolation):
            call(CALL_ANSWER, args, grant)
    finally:
        with fixture_db() as conn:
            conn.execute("ALTER TABLE public.system_alerts DROP CONSTRAINT authtest_no_second_person")
    unanswered(d, rid)
    assert not consumed(grant) and call(CALL_ANSWER, args, grant)["result"] == "answered"


def test_a_deduction_that_cannot_be_settled_confirms_nothing(people, monkeypatch):
    d = Paid()
    _settle(d.did)
    r = report(people[0], d.ref, LOST, money=True)
    grant, args = answer_grant(people[1], r["report_id"], money=True)
    with fixture_db() as conn:
        spent = Grant(*map(str, conn.execute("SELECT id, user_id, session_id, action, target, params_hash FROM "
                                             "public.stepup_grants WHERE id = %s", (grant,)).fetchone()))
    repo = PaymentRepository(factory(), accounting=True)
    settle = repo._settle_accounting

    async def fails(cur, donation_id):
        raise RuntimeError("the deduction failed")
    monkeypatch.setattr(repo, "_settle_accounting", fails)
    with pytest.raises(RuntimeError, match="the deduction failed"):
        asyncio.run(provider_cases.answer(repo, spent, *args))
    unanswered(d, r["report_id"])
    assert not consumed(grant) and _state(d.did)[0] == 0
    monkeypatch.setattr(repo, "_settle_accounting", settle)
    assert asyncio.run(provider_cases.answer(repo, spent, *args))["result"] == "answered"
    assert _state(d.did)[0] == AMOUNT and consumed(grant)


def test_the_audit_log_shows_each_step_without_a_text(people):
    d, rid = reported(people[0])
    answer(people[1], rid, "rejected")
    page = people[0].b.get("/api/v1/admin/audit", params={"area": "payments", "subject_id": d.did})
    assert page.status_code == 200 and REASON not in page.text and WHERE not in page.text and OWN_CHECK not in page.text
    assert {(e["action"], e["actor_id"], e["proof"], e["has_note"]) for e in page.json()["events"]} == {
        ("dispute_won_reported", people[0].uid, "passkey", True), ("dispute_won_rejected", people[1].uid, "passkey", True)}


# ── the block rows read the case view once ─────────────────────────────────────────────────────────────────────────

def _loaded(path: Path):
    spec = importlib.util.spec_from_file_location(f"m_rows_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _per_donation_body() -> str:
    """9159's block rows as they were before the case view was read once: the same rows are asked of both."""
    (path,) = (Path(__file__).parents[3] / "database" / "migrations" / "versions").glob("9159_*.py")
    with _loaded(path.parents[1] / "load_once.py").migration_files():  # one by one the chain takes minutes
        return _loaded(path).BLOCK_ROWS_PER_DONATION


def test_reading_the_cases_once_gives_the_same_block_rows(people, outside):
    first, second = people
    old, read_rows = _per_donation_body(), "SELECT * FROM public.payment_payout_block_rows()"

    def both() -> list:
        with fixture_db() as conn:
            new = sorted(map(repr, conn.execute(read_rows).fetchall()))
            with conn.transaction(force_rollback=True):
                conn.execute(old)
                assert sorted(map(repr, conn.execute(read_rows).fetchall())) == new
        return new

    both()  # before there is any case of this test
    unreported = Paid()
    unanswered_case, _ = reported(first)
    rejected, rid = reported(first)
    assert answer(second, rid, "rejected")["result"] == "answered"
    won, lost = Paid(), Paid()
    _settle(won.did)
    confirmed(people, won.ref, WON)
    confirmed(people, lost.ref, LOST, money=True)
    # a dispute of a payment that did not complete the donation: its money, no row
    other = Paid(status=None)
    _evidence(other.did, "pay_" + other.pid[-10:] + "x", "dispute", other.ref, "closed", AMOUNT, deducted=0, at=10,
              match="order")  # as a second capture: "payment" with another payment id is held as a conflict
    # one donation with a closed dispute beside a pending refund, and with a second, open dispute
    mixed = Paid()
    _evidence(mixed.did, mixed.pid, "refund", _ref("refund"), "pending", 2500)
    _evidence(mixed.did, mixed.pid, "dispute", _ref("dispute"), "open", AMOUNT, at=20)
    both()
    # compared above with their evaluations pending; settled now, as the other tests of this file do first
    for closed in (unreported, unanswered_case, rejected, other):
        _settle(closed.did)
    assert unreported.reasons == unanswered_case.reasons == rejected.reasons == [UNCONFIRMED]
    assert won.reasons == [UNSECURED] and other.reasons == []
    assert {UNCONFIRMED, "refund_pending", "chargeback_open"} <= set(mixed.reasons)
    with fixture_db() as conn:  # one fixed time: the two reads are two transactions, so now() would differ
        secured_at = conn.execute("SELECT clock_timestamp()").fetchone()[0]
    outside(f"'{secured_at.isoformat()}'::timestamptz")
    both()  # secured: the pending evaluation carries the time the outcome last changed
    assert "evaluation_pending" in won.reasons
    _settle(won.did)
    both()
    # a creator who is not active: the block rows do not ask
    with fixture_db() as conn:
        conn.execute("UPDATE public.streamers SET status = 'suspended' WHERE id = "
                     "(SELECT streamer_id FROM public.donations WHERE id = %s)", (unreported.did,))
    both()
    assert unreported.reasons == [UNCONFIRMED]
    # the function that is installed is the one the head snapshot pins
    with fixture_db() as conn:
        live = conn.execute("SELECT md5(prosrc) FROM pg_proc WHERE oid = "
                            "'public.payment_payout_block_rows()'::regprocedure").fetchone()[0]
    snapshot = (Path(__file__).parent / "verify_head_snapshot_9159.json").read_text(encoding="utf-8")
    assert f'"payment_payout_block_rows": "{live}"' in snapshot
