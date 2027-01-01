"""9159 on PostgreSQL, the further cases of the design's list: the payout steps, the accounting switch, the session, the
stored hashes, the fingerprint, the alert and the owner's record. Synthetic data."""

import asyncio
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from psycopg.rows import dict_row

from app.payments import figures, provider_cases, verify
from app.payments.repository import PaymentRepository
from app.stepup.grants import Grant
from tests.integration import db, fixture_db, requires_db, set_accounting
from tests.jobs.test_jobs_db import factory
from tests.payments.test_accounting_db import _creator as _ledger_creator
from tests.payments.test_accounting_db import _evidence, _paid, _ref, _settle, _state
from tests.payments.test_creator_reserves_db import _paid_out
from tests.payments.test_ledger_db import _post
from tests.payments.test_payments_db import client, rz_env  # noqa: F401 (fixtures)
from tests.payments.test_payout_batches_db import (  # noqa: F401 (policy: the fixture)
    _admin_session,
    _approve,
    _batch,
    _close,
    _creator,
    _digest,
    _earn,
    _export,
    _lines,
    _post_with,
    _written,
    gate_open,
    policy,
)
from tests.payments.test_ledger_payout_db import _build, _exported, _now, _row
from tests.payments.test_ledger_payout_db import confirmed as restore_confirmation  # noqa: F401 (autouse, 0150)
from tests.payments.test_reversals_b_db import _monitor_ran, _resolve_mismatches
from tests.payments.test_second_person_db import (  # noqa: F401 (fixtures)
    AMOUNT,
    CALL_ANSWER,
    LOST,
    PAPER,
    REASON,
    UNCONFIRMED,
    UNSECURED,
    WON,
    Paid,
    Person,
    alerts,
    answer_grant,
    call,
    claim,
    confirmed,
    consume,
    enter,
    monitor,
    others_with_a_passkey,
    outside,
    people,
    read,
    report,
    report_grant,
    rows,
    spend,
)
from tests.payments.test_second_person_recovery_db import disputed, records
from tests.payments.test_w8_stripe_monitor_db import w8_clean  # noqa: F401 (fixture)
from tests.payments.test_webhook_lock_recovery_db import owner, razorpay_only  # noqa: F401 (fixtures)
from tests.stepup.test_sec_a_f_db import api  # noqa: F401 (fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]


# ── no payout while nobody said what "closed" meant ────────────────────────────────────────────────────────────────

BOTH = (UNCONFIRMED, UNSECURED)


def _blocking(reason: str, did: str, pid: str, people, statement: str = WON) -> None:
    """A "closed" dispute on this donation that blocks for this reason: nobody said what it meant, or two people did
    and their record is not outside the server yet."""
    ref = _ref("dispute")
    _evidence(did, pid, "dispute", ref, "closed", 10000, deducted=0)
    _settle(did)
    if reason == UNSECURED:
        confirmed(people, ref, statement, **({"money": True} if statement == LOST else {}))
        _settle(did)


def _reasons_of(sid: str) -> set[str]:
    with fixture_db() as conn:
        return {r for (r,) in conn.execute("SELECT f.reason FROM public.payout_blocks_in_force(%s, now()) f", (sid,))}


@pytest.mark.parametrize("reason", BOTH)
def test_each_closed_dispute_reason_alone_and_beside_another(people, reason):
    alone, two, clean = (_creator()[0] for _ in range(3))
    _paid(clean, 100)
    for sid in (alone, two):
        _blocking(reason, *_paid(sid, 100), people)
    did, pid = _paid(two, 100)
    _evidence(did, pid, "dispute", _ref("dispute"), "open", 10000, phase="chargeback")
    _settle(did)
    assert [_reasons_of(s) for s in (alone, two, clean)] == [{reason}, {reason, "chargeback_open"}, set()]


@pytest.mark.parametrize("reason", BOTH)
def test_the_close_leaves_out_a_creator_with_a_closed_dispute(policy, people, reason):  # noqa: F811
    _resolve_mismatches()
    _monitor_ran()
    sid, _ = _creator()
    _earn(sid)
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    _blocking(reason, *_paid(sid, 100), people)  # not in the ledger: only the block can see its dispute
    result, batch = _close(as_of)
    assert result == "closed" and _lines(batch)[sid][1] == "payout_block"


@pytest.mark.parametrize("reason", BOTH)
def test_a_dispute_after_the_payout_blocks_the_next_one(people, reason):
    """Paid out, then disputed (for the second reason: then lost, as two people say): the handed-out payout stays as it
    is, the next one is left out."""
    _resolve_mismatches()
    _monitor_ran()
    sid, _ = _creator()
    did, pid = _paid(sid, 100)
    assert _post(did) == "recognized"
    paid = _paid_out(sid)
    was = _lines(paid), _written(paid)
    _earn(sid)
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    _blocking(reason, did, pid, people, LOST)
    assert _reasons_of(sid) == {reason}  # settled: the new reason alone holds the next payout back
    result, batch = _close(as_of)
    assert result == "closed" and _lines(batch)[sid][1] == "payout_block"
    assert (_lines(paid), _written(paid)) == was


@pytest.mark.parametrize("reason", BOTH)
@pytest.mark.parametrize("stage", ["approve", "manifest", "export", "redeliver"])
def test_a_closed_dispute_refuses_every_later_payout_step(api, policy, people, stage, reason):  # noqa: F811
    _resolve_mismatches()
    _monitor_ran()
    sid, _ = _creator()
    batch = _batch(sid)
    a, ha, auth, owner_id = _admin_session(api, f"a80-{stage}-{reason[-9:]}")
    policy(owner_id)
    steps = {"approve": lambda: _approve(a, ha, auth, batch, _digest(batch)),
             "manifest": lambda: _post_with(a, ha, auth, "payout.manifest.export", batch, {}, "manifest", None),
             "export": lambda: _export(a, ha, auth, batch),
             "redeliver": lambda: _export(a, ha, auth, batch)}
    for name, step in steps.items():
        if name == stage:
            break
        assert step().status_code == 200, name
    before = _written(batch)
    _blocking(reason, *_paid(sid, 100), people)
    r = steps[stage]()
    assert r.status_code == 409 and r.json()["code"] == "payout_block", r.text
    assert _written(batch) == before


# ── the accounting switch ──────────────────────────────────────────────────────────────────────────────────────────

def test_in_the_mode_hold_a_confirmed_lost_is_held_and_deducts_nothing(people, outside):
    d = Paid()
    confirmed(people, d.ref, LOST, money=True)
    set_accounting("active", "hold")
    outside()
    _settle(d.did)
    assert _state(d.did)[:2] == (0, "H-DISPUTE-MODE")


def test_without_active_accounting_a_confirmation_is_stored_and_deducts_nothing(people):
    d = Paid()
    rid = report(people[0], d.ref, LOST, money=True)["report_id"]
    grant, args = answer_grant(people[1], rid, money=True)
    with fixture_db() as conn:
        spent = Grant(*map(str, conn.execute("SELECT id, user_id, session_id, action, target, params_hash FROM "
                                             "public.stepup_grants WHERE id = %s", (grant,)).fetchone()))
    set_accounting("frozen")
    assert asyncio.run(provider_cases.answer(PaymentRepository(factory(), accounting=True), spent, *args))[
        "result"] == "answered"
    assert _state(d.did)[0] == 0 and d.reasons == [UNSECURED, "evaluation_pending"]  # nothing is evaluated now


# ── a case that changes, the session, what is stored ───────────────────────────────────────────────────────────────

def test_won_in_one_phase_then_closed_in_a_higher_one_is_blocked():
    d = Paid("won")
    d.says("closed", phase="pre_arbitration")
    _settle(d.did)
    assert UNCONFIRMED in d.reasons


def test_a_message_that_changes_before_the_settling_leaves_nothing_pending(people, outside):
    d = Paid()
    _settle(d.did)
    confirmed(people, d.ref, WON)
    outside()
    d.says("open")
    assert d.reasons == [UNCONFIRMED]  # not "evaluation_pending": the payout gate does not wait for it


def test_a_report_in_another_currency_than_the_donation_is_not_accepted(people):
    d = Paid(currency="USD")
    assert report(people[0], d.ref, WON)["result"] != "reported"
    assert rows("provider_case_reports", "dispute_ref = %s", (d.ref,)) == 0


def test_the_read_refuses_an_administrator_whose_session_has_ended(people):
    d = Paid()
    assert read(people[0], d.ref)["result"] == "found"
    with fixture_db() as conn:
        conn.execute("UPDATE public.sessions SET revoked_at = now() WHERE user_id = %s", (people[0].uid,))
    with db() as conn:
        assert conn.execute("SELECT public.provider_case_read(%s, %s)", (people[0].uid, d.ref)).fetchone()[0] == {
            "result": "not_authorized"}


@pytest.mark.parametrize("change", [
    "reason_sha256 = repeat('0', 64)", "reason_sha256 = evidence_ref_sha256", "text_salt = gen_random_uuid()"])
def test_the_table_refuses_a_text_with_another_hash(people, change):
    d = Paid()
    rid = report(people[0], d.ref, WON)["report_id"]
    with fixture_db() as conn:  # the guard off in a transaction that is rolled back: the table's own check is left
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
            conn.execute("ALTER TABLE public.provider_case_reports DISABLE TRIGGER USER")
            conn.execute(f"UPDATE public.provider_case_reports SET {change} WHERE id = %s", (rid,))


def test_the_same_case_told_again_has_the_same_fingerprint(people):
    d = Paid()
    before = read(people[0], d.ref)["fingerprint"]
    d.says("closed", at=d.at)  # a new row, a new time of receipt, the same facts
    assert read(people[0], d.ref)["fingerprint"] == before


def test_no_hourly_limit_drops_the_alert_of_a_confirmation(people):
    d = Paid()
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.system_alerts (source, severity, message, context) SELECT source, 'info', "
                     "'second_person_confirmed', jsonb_build_object('kind', 'second_person_confirmed', 'key', "
                     "gen_random_uuid()::text) FROM (VALUES ('payments_reversals')) s (source), generate_series(1, 61)")
    confirmed(people, d.ref, WON)
    assert alerts("second_person_confirmed", d.ref) == 1


def test_two_workers_settle_a_proven_loss_once(people, outside):
    d = Paid()
    confirmed(people, d.ref, LOST, money=True)
    outside()

    with ThreadPoolExecutor(2) as two:
        list(two.map(_settle, [d.did, d.did]))
    assert _state(d.did)[0] == AMOUNT


# ── the owner's record ─────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.usefixtures("w8_clean")
@pytest.mark.parametrize("messages", [
    [("closed", 600)],  # already clear: no record is needed
    [("won", 600)],  # not "closed"
])
def test_the_owners_record_without_a_finding_is_refused_when_none_is_needed(razorpay_only, owner, messages):  # noqa: F811
    p = razorpay_only
    o, ref = disputed(p, *messages)
    p.monitor(o, disputes=[(o, ref, messages[0][0])])
    me = owner(p)
    me.provider.objects = p.objects(o, disputes=[(o, ref, messages[0][0])])
    seen = me.review(o.did).json()
    r = me.post(o.did, seen, me.approve(o.did, seen))
    assert r.status_code == 409 and records(o) == [], r.text


def test_an_answer_of_a_deactivated_second_person_is_refused(people):
    d = Paid()
    rid = report(people[0], d.ref, WON)["report_id"]
    grant, args = answer_grant(people[1], rid)
    with fixture_db() as conn:
        conn.execute("UPDATE public.users SET is_active = false WHERE id = %s", (people[1].uid,))
    try:
        with db() as conn:
            assert consume(conn, grant) == "not_admin"  # before the function is reached
    finally:
        with fixture_db() as conn:
            conn.execute("UPDATE public.users SET is_active = true WHERE id = %s", (people[1].uid,))
    assert rows("provider_case_answers", "report_id = %s", (rid,)) == 0


# ── Cases from the review of the draft ────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("first_before, second_before, after", [
    (None, "P2", ("first", "P1")),  # the report was made without an entry: nobody can ever answer it
    ("P1", "P1", ("second", "P2")),  # the second account's entry was corrected after the report: still refused
])
def test_nobody_is_called_available_who_could_not_answer(api, first_before, second_before, after):  # noqa: F811
    first, second = Person(api, "first", first_before), Person(api, "second", second_before)
    for other in others_with_a_passkey(first, second):  # left behind by other tests
        enter(other, "P1")
    d = Paid()
    rid = report(first, d.ref, WON)["report_id"]
    enter({"first": first, "second": second}[after[0]].uid, after[1])
    grant, args = answer_grant(second, rid)
    assert call(CALL_ANSWER, args, grant)["result"] != "answered"
    assert read(first, d.ref)["reports"][0]["second_person_available"] is False
    monitor()
    assert alerts("second_person_missing", d.ref) >= 1


def test_a_won_that_waits_for_its_proof_stays_visible(people):
    d = Paid()
    confirmed(people, d.ref, WON)
    with db() as conn:
        assert conn.execute(f"SELECT {figures.REVERSAL_FLAG} FROM public.donations d {figures.REVERSAL_JOIN} "
                            "WHERE d.id = %s", (d.did,)).fetchone()[0] == "dispute_open"
    items = asyncio.run(PaymentRepository(factory(), accounting=True).integrity_report(None))
    assert [i["outcome_unsecured"] for i in items if i["provider_ref"] == d.ref] == [True]


def test_an_answer_needs_the_approval_that_names_its_report(people):
    """Also for the database owner, who writes the row without the function."""
    d, other = Paid(), Paid()
    rid = report(people[0], d.ref, WON)["report_id"]
    grant, _ = answer_grant(people[1], report(people[0], other.ref, WON)["report_id"])
    with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="needs the passkey"), \
            conn.transaction():
        spend(conn, grant)
        claim(conn, grant, "provider_case_answers.insert")
        conn.execute("INSERT INTO public.provider_case_answers (report_id, answer, reason, own_check, evidence_sha256, "
                     "money_moved, actor_user_id, grant_id) VALUES (%s, 'confirmed', %s, 'read it myself', %s, false, %s, %s)",
                     (rid, REASON, PAPER, people[1].uid, grant))


def test_a_report_needs_the_approval_that_names_its_dispute(people):
    """Also for the database owner: a second report of one dispute with the approval of another one."""
    d, other = Paid(), Paid()
    assert report(people[0], d.ref, WON)["result"] == "reported"
    grant, _ = report_grant(people[0], other.ref, WON)
    columns = ("payment_id, donation_id, dispute_ref, phase, statement, amount_paise, currency, deducted_paise, "
               "provider_at, money_moved, evidence_ref, evidence_sha256, reason, text_salt, reason_sha256, "
               "evidence_ref_sha256, fingerprint, actor_user_id")
    with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="needs the passkey"), \
            conn.transaction():
        spend(conn, grant)
        claim(conn, grant, "provider_case_reports.insert")
        conn.execute(f"INSERT INTO public.provider_case_reports ({columns}, grant_id) SELECT {columns}, %s "
                     "FROM public.provider_case_reports WHERE dispute_ref = %s", (grant, d.ref))


def test_the_pinned_view_text_is_what_this_server_gives():
    """The verifier's own statement under its own search path: the pin was written without a server."""
    with fixture_db() as conn, conn.transaction():
        conn.execute("SET LOCAL search_path = pg_catalog, pg_temp")
        with conn.cursor(row_factory=dict_row) as cur:
            found = cur.execute(verify.CAT_RULES, {"rels": list(verify.VIEW_DEFINITIONS)}).fetchall()
    assert {r["rel"]: " ".join(r["definition"].split()) for r in found} == verify.VIEW_DEFINITIONS


# ── paid out, then lost (design test 25) ───────────────────────────────────────────────────────────────────────────

def test_a_loss_confirmed_after_the_payout_lowers_the_next_one_once(people, outside):
    sid = _ledger_creator()
    did, pid = _paid(sid, 100)
    assert _post(did) == "recognized"
    outcome, iid = _build(sid)
    assert outcome == "instructed"
    _exported(sid, iid)
    ref = _ref("dispute")
    _evidence(did, pid, "dispute", ref, "closed", AMOUNT, deducted=0, at=10)  # opened after the money went out
    _settle(did)
    confirmed(people, ref, LOST, money=True)
    _settle(did)
    outside()
    assert _post(did) == "reversed"
    outcome, iid = _build(sid)
    assert outcome == "carried_forward" and _row(iid)["carried_forward_inr_paise"] == 8900
    later, _ = _paid(sid, 100)  # exactly what was lost: nothing more is owed after it
    assert _post(later) == "recognized"
    outcome, iid = _build(sid)
    assert outcome != "instructed" and (iid is None or _row(iid)["carried_forward_inr_paise"] == 0)
    again, _ = _paid(sid, 100)
    assert _post(again) == "recognized"
    outcome, iid = _build(sid)
    assert outcome == "instructed" and _row(iid)["carried_forward_inr_paise"] == 0
    assert _row(iid)["amount_inr_paise"] == 8900  # three earnings, one paid, one lost: one is owed
