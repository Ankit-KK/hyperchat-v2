"""Migration 0150 on PostgreSQL: a creator's percentage reserve, adjustments and the confirmation after a restore. Every
amount is a fixed number worked out by hand; the last part takes single rules out and shows that the answer changes."""

import secrets
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import StringIO

import psycopg
import pytest

from app.payments.payouts import walk
from tests.integration import db, fixture_db, requires_db
from tests.payments.owner_records import (
    NOTES, TABLES, adjust, adjust_args, adjust_values, call, confirm, forget_records, recorded_owner, reserve, reserve_args,
    reserve_values, shown)
from tests.payments.safeguard_standin import PAYOUT, restore_confirmed, safeguards_present
from tests.payments.test_ledger_db import LEDGER, _paid_in, _post, _refund, as_role
from tests.payments.test_ledger_payout_db import _admin, _build, _export_event, _now, rule  # noqa: F401 (rule: the fixture)
from tests.payments.test_payout_batches_db import (  # noqa: F401 (api, gate_open, policy: the fixtures)
    _admin_session, _approve, _batch, _close, _creator, _digest, _earn, _export, _lines, _post_with, _prepare, _voided, _written,
    api, gate_open, policy)
from tests.payments.test_payout_fence_db import _Run, _waiting
from tests.payments.test_payout_safeguards_db import EMPTY
from tests.stepup.session_read_check import CASES
from tests.stepup.test_stepup_db import approver, guards_off

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
REFUSED = psycopg.errors.InsufficientPrivilege
UNCONFIRMED = "HC125"
SHA_A, SHA_B = "a" * 64, "b" * 64


@pytest.fixture(autouse=True)
def _records():
    forget_records()
    yield
    forget_records()


@pytest.fixture
def owner():
    uid = _admin()
    approver(uid)  # enrolled now, so no thread enrols while another one waits
    with recorded_owner(uid):
        yield uid


def _money(sid: str) -> tuple:
    """(counted, reserved, payable), in paise."""
    with db("hyperchat_readonly") as conn:
        return conn.execute("SELECT o_eligible_net, o_reserved, o_balance FROM public.ledger_payout_figures(%s, now())",
                            (sid,)).fetchone()


def _count(table: str) -> int:
    with fixture_db() as conn:
        return conn.execute(f"SELECT count(*) FROM public.{table}").fetchone()[0]


def _give(sid: str, *, at=None) -> tuple[str, str]:
    """A posted donation of INR 100: the creator's share is 8,900 paise."""
    did, pid = _paid_in(sid, "100.00", "100.00", "INR", at=at)
    assert _post(did) == "recognized"
    return did, pid


def _completed(did: str, at: datetime) -> None:
    """The payment provider's message that completed this donation, processed at that time."""
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.payment_webhook_events (event_id, event_type, account, donation_id, outcome, "
                     "received_at, processed_at, body_sha256, signed_account) VALUES (%s, 'payment.captured', 'primary', %s, "
                     "'completed', %s, %s, sha256(convert_to(gen_random_uuid()::text, 'UTF8')), 'primary')",
                     ("authtest-res-" + secrets.token_hex(6), did, at, at))


# ── the passkey ──

RESERVE_CHANGES = {"kind": "amount", "step": "changed", "previous": 1, "amount_inr_paise": 1, "rate_bp": 2501,
                   "reason": "test: another reason", "creator_text": "test: another text for them",
                   "release_condition": "test: another condition", "review_on": "2099-02-01", "evidence_ref": "another",
                   "evidence_sha256": SHA_A, "recorded_at": "2026-01-01T00:00:00.000000Z"}
ADJUST_CHANGES = {"kind": "fee_waiver", "amount_inr_paise": 501, "currency": "USD", "reason": "test: another reason",
                  "evidence_ref": "another", "evidence_sha256": SHA_A, "follows": 1, "undoes": 1,
                  "recorded_at": "2026-01-01T00:00:00.000000Z", "covers_sha256": SHA_A, "resolves": 1}
CONFIRM_CHANGES = {"fingerprint_sha256": SHA_A, "reserve_steps": 1, "adjustments": 1, "exports": 10**6, "exported_voids": 10**6,
                   "reason": "test: another reason", "evidence_ref": "another", "evidence_sha256": SHA_A}


def test_the_lists_of_changed_values_name_every_value_of_each_record():
    assert set(RESERVE_CHANGES) == set(reserve_values())
    assert set(ADJUST_CHANGES) == {*adjust_values("adjustment", 1), "currency", "covers_sha256"} - {"covers"}
    assert set(CONFIRM_CHANGES) == {*shown(), "reason", "evidence_ref", "evidence_sha256"} - {"database"}


@pytest.mark.parametrize("key", RESERVE_CHANGES)
def test_the_passkey_approves_exactly_this_reserve(owner, key):
    sid, _ = _creator()
    with pytest.raises(REFUSED):
        reserve(owner, sid, signed={key: RESERVE_CHANGES[key]})
    assert _count(TABLES[0]) == 0


@pytest.mark.parametrize("key", ADJUST_CHANGES)
def test_the_passkey_approves_exactly_this_adjustment(owner, key):
    sid, _ = _creator()
    with pytest.raises(REFUSED):
        adjust(owner, sid, "adjustment", 500, signed={key: ADJUST_CHANGES[key]})
    assert _count(TABLES[1]) == 0


@pytest.mark.parametrize("key", CONFIRM_CHANGES)
def test_the_passkey_approves_exactly_this_confirmation(owner, key):
    with pytest.raises(REFUSED):
        confirm(owner, signed={key: CONFIRM_CHANGES[key]})
    assert _count(TABLES[2]) == 0


def test_an_approval_for_one_creator_is_not_one_for_another(owner):
    (sid, _), (other, _) = _creator(), _creator()
    with pytest.raises(REFUSED):
        reserve(owner, sid, target=f"creator-reserve:{other}")
    with pytest.raises(REFUSED):
        adjust(owner, sid, "adjustment", 500, target=f"creator-adjustment:{other}")
    assert _count(TABLES[0]) == _count(TABLES[1]) == 0


def _each(sid: str) -> dict:
    """The three definers with valid values, without a passkey."""
    s = shown()
    return {"ledger_creator_reserve_record": reserve_args(sid, reserve_values()),
            "ledger_shadow_adjustment_record": adjust_args(sid, adjust_values("adjustment", 500)),
            "ledger_payout_restore_confirm": (s["database"], s["fingerprint_sha256"], 0, 0, s["exports"], s["exported_voids"],
                                              "test: compared by hand", "ticket", SHA_A)}


def test_only_the_recorded_owner_with_a_passkey_records_anything():
    sid, _ = _creator()
    admin, other = _admin(), _admin()
    for function, args in _each(sid).items():
        assert call(function, args) == {"result": "owner_unset"}, function  # nobody is recorded
        with recorded_owner(admin):
            assert call(function, args) == {"result": "step_up_required"}, function
    with recorded_owner(admin):  # another administrator's own passkey, for exactly these values
        assert reserve(other, sid)["result"] == adjust(other, sid, "adjustment", 500)["result"] == "not_owner"
        assert confirm(other)["result"] == "not_owner"
        with fixture_db() as conn:
            conn.execute("UPDATE public.users SET is_active = false WHERE id = %s", (admin,))
        for function, args in _each(sid).items():
            assert call(function, args) == {"result": "owner_inactive"}, function
    assert [_count(t) for t in TABLES] == [0, 0, 0]


@pytest.mark.parametrize("record", [lambda uid, sid, **kw: reserve(uid, sid, **kw),
                                    lambda uid, sid, **kw: adjust(uid, sid, "adjustment", 500, **kw),
                                    lambda uid, sid, **kw: confirm(uid, **kw)], ids=["reserve", "adjustment", "confirmation"])
def test_a_session_that_ended_after_the_approval_records_nothing(owner, record):
    sid, _ = _creator()

    def sign_out(conn) -> None:
        # in the same transaction: since 0140 another connection waits (below)
        conn.execute("UPDATE public.sessions SET revoked_at = now() WHERE user_id = %s", (owner,))
    assert record(owner, sid, before=sign_out)["result"] == "not_authorized"
    assert [_count(t) for t in TABLES] == [0, 0, 0]


@pytest.mark.parametrize("record", [lambda uid, sid, **kw: reserve(uid, sid, **kw),
                                    lambda uid, sid, **kw: adjust(uid, sid, "adjustment", 500, **kw),
                                    lambda uid, sid, **kw: confirm(uid, **kw)], ids=["reserve", "adjustment", "confirmation"])
def test_a_session_that_expired_after_the_approval_records_nothing(owner, record):
    sid, _ = _creator()

    def soon() -> None:
        with fixture_db() as other:
            other.execute("UPDATE public.sessions SET idle_expires_at = clock_timestamp() + interval '3 seconds' "
                          "WHERE user_id = %s AND revoked_at IS NULL", (owner,))

    def until_over(_) -> None:
        with fixture_db() as other:
            other.execute("SELECT pg_sleep(greatest(0, extract(epoch FROM max(idle_expires_at) - clock_timestamp())) + 0.1) "
                          "FROM public.sessions WHERE user_id = %s", (owner,))
    assert record(owner, sid, approved=soon, before=until_over)["result"] == "not_authorized"
    assert [_count(t) for t in TABLES] == [0, 0, 0]


@pytest.mark.parametrize("record", [lambda uid, sid, **kw: reserve(uid, sid, **kw),
                                    lambda uid, sid, **kw: adjust(uid, sid, "adjustment", 500, **kw),
                                    lambda uid, sid, **kw: confirm(uid, **kw)], ids=["reserve", "adjustment", "confirmation"])
def test_a_sign_out_after_the_approval_waits_for_the_record(owner, record):
    sid, _ = _creator()
    runs = []

    def sign_out() -> int:
        with fixture_db() as other:
            other.execute("SET lock_timeout = '25s'")  # a failure, not a hang
            return other.execute("UPDATE public.sessions SET revoked_at = now() WHERE user_id = %s", (owner,)).rowcount

    def meanwhile(_) -> None:
        runs.append(_Run(sign_out))
        assert _blocked("transactionid"), "the sign-out did not wait"
    assert record(owner, sid, before=meanwhile)["result"] == "recorded"
    assert runs[0].value() >= 1 and sum(_count(t) for t in TABLES) == 1


def test_no_row_is_written_changed_or_removed_past_the_functions(owner):
    sid, _ = _creator()
    assert reserve(owner, sid)["result"] == adjust(owner, sid, "adjustment", 500)["result"] == confirm(owner)["result"] \
        == "recorded"
    with fixture_db() as conn:  # the schema owner itself
        for table in TABLES:
            columns = ", ".join(r[0] for r in conn.execute(
                "SELECT quote_ident(attname) FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 AND NOT "
                "attisdropped AND attidentity = '' ORDER BY attnum", (f"public.{table}",)))
            with pytest.raises(REFUSED, match="passkey of the recorded owner"):
                conn.execute(f"INSERT INTO public.{table} ({columns}) SELECT {columns} FROM public.{table}")
            for sql in (f"UPDATE public.{table} SET reason = 'test: another reason'", f"DELETE FROM public.{table}",
                        f"TRUNCATE public.{table} CASCADE"):
                with pytest.raises(REFUSED, match="append-only"):
                    conn.execute(sql)
    assert [_count(t) for t in TABLES] == [1, 1, 1]


# ── the steps of a reserve ──

def test_a_reserve_is_set_changed_released_and_set_again_and_every_step_stays(owner):
    sid, _ = _creator()
    first = reserve(owner, sid)
    assert first == {"result": "recorded", "id": first["id"], "exported_batches": []}
    assert reserve(owner, sid)["result"] == "previous_mismatch"  # it does not name the step it follows
    assert reserve(owner, sid, previous=first["id"])["result"] == "wrong_step"  # one per kind
    same = reserve_values()
    changed = reserve(owner, sid, **same | {"step": "changed", "previous": first["id"], "rate_bp": 5000})
    assert changed["result"] == "recorded"
    assert reserve(owner, sid, **same | {"step": "changed", "previous": changed["id"], "rate_bp": 5000}) == {
        "result": "unchanged"}
    stale = reserve(owner, sid, step="released", previous=first["id"])
    assert stale == {"result": "previous_mismatch", "newest_id": changed["id"]}
    released = reserve(owner, sid, step="released", previous=changed["id"])
    assert released["result"] == "recorded"
    for step in ("changed", "released"):
        assert reserve(owner, sid, step=step, previous=released["id"])["result"] == "wrong_step"
    assert reserve(owner, sid, previous=released["id"])["result"] == "recorded"
    with fixture_db() as conn:
        assert conn.execute("SELECT entry_no, step, rate_bp FROM public.ledger_creator_reserve_events ORDER BY entry_no"
                            ).fetchall() == [(1, "imposed", 2500), (2, "changed", 5000), (3, "released", None),
                                             (4, "imposed", 2500)]


BAD_RESERVES = {
    "no such kind": {"kind": "both"}, "no such step": {"step": "expired"}, "no rate": {"rate_bp": None},
    "rate 0": {"rate_bp": 0}, "above 100 %": {"rate_bp": 10001}, "a rate and an amount": {"amount_inr_paise": 1},
    "no review date": {"review_on": None}, "a review date in the past": {"review_on": "2020-01-01"},
    "nothing for the creator": {"creator_text": None}, "no release condition": {"release_condition": None},
    "a short reason": {"reason": "short"}, "a line break": {"creator_text": "test: two\nlines of text"},
    "no evidence": {"evidence_ref": ""}, "no checksum": {"evidence_sha256": "x"},
    "a release with a rate": {"step": "released", "rate_bp": 2500},
    "an amount of 0": {"kind": "amount", "rate_bp": None, "amount_inr_paise": 0},
    "a rate for an amount": {"kind": "amount", "rate_bp": 2500}}


@pytest.mark.parametrize("change", BAD_RESERVES.values(), ids=BAD_RESERVES)
def test_an_incomplete_or_contradictory_step_is_refused_before_anything_else(change):
    sid, _ = _creator()
    assert call("ledger_creator_reserve_record", reserve_args(sid, reserve_values(**change))) == {"result": "bad_request"}


BAD_ADJUSTMENTS = {
    "a deduction that undoes one": {"amount": -1, "undoes": 1}, "a waiver that undoes one": {"kind": "fee_waiver", "undoes": 1},
    "debts without their time": {"kind": "write_off", "covers": '{"debts": [{"kind": "donation", "id": "x", "amount": 1}]}'},
    "a time without the debts": {"kind": "write_off", "recorded_at": "2026-01-01T00:00:00.000000Z"},
    "debts of a credit": {"covers": "{}", "recorded_at": "2026-01-01T00:00:00.000000Z"},
    "debts that are no text of that kind": {"kind": "write_off", "covers": "[", "recorded_at": "2026-01-01T00:00:00.000000Z"},
    "debts of another amount": {"kind": "write_off", "recorded_at": "2026-01-01T00:00:00.000000Z", "covers":
                                '{"held_back": [], "debts": [{"kind": "donation", "id": "x", "amount": 2}]}'},
    "a write-off below 0": {"kind": "write_off", "amount": -1}, "nothing": {"amount": 0}}


@pytest.mark.parametrize("change", BAD_ADJUSTMENTS.values(), ids=BAD_ADJUSTMENTS)
def test_an_incomplete_or_contradictory_adjustment_is_refused_before_anything_else(change):
    sid, _ = _creator()
    kw = {"kind": "adjustment", "amount": 1, **change}
    values = adjust_values(kw.pop("kind"), kw.pop("amount"), **kw)
    assert call("ledger_shadow_adjustment_record", adjust_args(sid, values)) == {"result": "bad_request"}


def test_an_unknown_creator_is_refused(owner):
    nobody = "00000000-0000-4000-8000-000000000125"
    assert reserve(owner, nobody)["result"] == adjust(owner, nobody, "adjustment", 1)["result"] == "not_found"


# ── the percentage ──

def test_the_rate_holds_only_donations_that_arrive_after_it_and_a_release_frees_all(owner):
    sid, _ = _creator()
    _give(sid)
    first = reserve(owner, sid, rate_bp=2500)
    assert _money(sid) == (8900, 0, 8900)  # what was there stays free
    _give(sid)
    assert _money(sid) == (17800, 2225, 15575)
    raised = reserve(owner, sid, step="changed", previous=first["id"], rate_bp=5000)
    assert _money(sid) == (17800, 2225, 15575)  # raising it acts on later donations only
    _give(sid)
    assert _money(sid) == (26700, 6675, 20025)  # 2,225 + 4,450
    lowered = reserve(owner, sid, step="changed", previous=raised["id"], rate_bp=1000)
    assert _money(sid) == (26700, 1780, 24920)  # lowering it relieves the earlier ones too: 890 each
    released = reserve(owner, sid, step="released", previous=lowered["id"])
    assert _money(sid) == (26700, 0, 26700)
    reserve(owner, sid, previous=released["id"], rate_bp=9000)
    assert _money(sid) == (26700, 0, 26700)  # a new reserve does not reach back over the release
    other, _ = _creator()
    _give(other)
    assert _money(other) == (8900, 0, 8900)


def test_with_the_providers_reserve_never_more_than_the_donation_is_held(owner, rule):  # noqa: F811
    sid, _ = _creator()
    rule(reserve_bp=9000, reserve_days=30)
    reserve(owner, sid, rate_bp=2500)
    _give(sid)
    assert _money(sid) == (8900, 8900, 0)  # 8,010 + 2,225 would be 10,235
    rule(reserve_bp=1000, reserve_days=30)
    assert _money(sid) == (8900, 3115, 5785)  # 890 + 2,225
    with db("hyperchat_readonly") as conn:  # apart: the provider's part first
        assert conn.execute("SELECT o_provider_rate, o_creator_rate FROM public.ledger_payout_shares(%s, now(), NULL, NULL)",
                            (sid,)).fetchone() == (890, 2225)


def test_a_donation_arrives_when_its_payment_completes(owner):
    """Ordered before the reserve and paid after it: held. Paid before it and approved or posted later: free."""
    sid, _ = _creator()
    now = datetime.now(timezone.utc)
    before, after = now - timedelta(hours=2), now + timedelta(hours=2)
    reserve(owner, sid, rate_bp=2500)
    late, _ = _give(sid, at=before)
    assert _money(sid) == (8900, 0, 8900)  # nothing says when it was paid: the time of the order decides
    _completed(late, after)
    assert _money(sid) == (8900, 2225, 6675)
    _completed(late, before)  # the earliest message counts
    assert _money(sid) == (8900, 0, 8900)
    early, _ = _paid_in(sid, "100.00", "100.00", "INR")
    _completed(early, before)
    assert _post(early) == "recognized" and _money(sid) == (17800, 0, 17800)


# ── payout batches ──

def _in_force(uid: str, sid: str) -> dict:
    result = reserve(uid, sid)
    assert result["result"] == "recorded"
    return result


def test_a_step_between_the_calculation_and_the_batch_leaves_only_this_creator_out(owner):
    (sid, _), (other, _) = _creator(), _creator()
    _earn(sid), _earn(other)
    as_of = _now()
    with restore_confirmed():
        assert _build(sid, as_of)[0] == _build(other, as_of)[0] == "instructed"
        _in_force(owner, sid)
        result, batch = _close(as_of)
        assert result == "closed"
        lines = _lines(batch)
        assert (lines[sid][1], lines[other][1]) == ("reserve_changed", None)
        assert (_voided(sid), _voided(other)) == (1, 0)
        assert _build(sid)[0] == "instructed"  # the amount stays owed; the next calculation has the new step


def _stages(api, policy, tag: str) -> tuple:  # noqa: F811
    """(creator, batch, owner, {stage: call})."""
    sid, _ = _creator()
    batch = _batch(sid)
    a, ha, auth, uid = _admin_session(api, tag)
    policy(uid)
    return sid, batch, uid, _steps((a, ha, auth), batch)


def _steps(session, batch: int) -> dict:
    a, ha, auth = session
    return {
        "approve": lambda: _approve(a, ha, auth, batch, _digest(batch)),
        "manifest": lambda: _post_with(a, ha, auth, "payout.manifest.export", batch, {}, "manifest", None),
        "export": lambda: _export(a, ha, auth, batch), "redeliver": lambda: _export(a, ha, auth, batch)}


@pytest.mark.parametrize("stage", ["approve", "manifest", "export"])
def test_a_step_after_the_batch_refuses_every_later_action_even_with_the_old_value_back(api, policy, stage):  # noqa: F811
    sid, batch, uid, steps = _stages(api, policy, f"res-{stage}")
    for name, act in steps.items():
        if name == stage:
            break
        assert act().status_code == 200, name
    written, balance = _written(batch), _money(sid)
    first = _in_force(uid, sid)
    assert reserve(uid, sid, step="released", previous=first["id"])["result"] == "recorded"
    assert _money(sid) == balance  # the same figures as before, and still two steps later
    r = steps[stage]()
    assert (r.status_code, r.json()["code"]) == (409, "reserve_changed"), r.text
    assert _written(batch) == written


def test_an_exported_batch_stays_as_it_is_and_is_named_to_the_owner(api, policy):  # noqa: F811
    sid, batch, uid, steps = _stages(api, policy, "res-exported")
    for name in ("approve", "manifest", "export"):
        r = steps[name]()
        assert r.status_code == 200, name
    first = _in_force(uid, sid)
    assert [(b["batch_id"], b["amount_inr_paise"]) for b in first["exported_batches"]] == [(batch, 8900)]
    again = steps["redeliver"]()
    assert again.status_code == 200 and again.text == r.text  # the identical file
    assert _lines(batch)[sid] == (8900, None, "4321") and _voided(sid) == 0
    assert _money(sid) == (8900, 0, 0)  # what left counts as paid, and nothing of it is reserved
    listed = _listed("ledger_creator_reserves_list", uid, sid)["reserves"][0]
    assert [b["batch_id"] for b in listed["exported_batches"]] == [batch]


# ── adjustments ──

def _paid_out(sid: str) -> int:
    """The creator's next payout, exported; the batch."""
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    result, batch = _close(as_of)
    assert result == "closed"
    _export_event(batch)
    return batch


def test_the_same_request_writes_once_and_a_further_one_names_the_newest(owner):
    sid, _ = _creator()
    v = {"evidence_ref": "Bank letter 7", "evidence_sha256": SHA_A}
    first = adjust(owner, sid, "adjustment", -1000, **v)
    assert first["result"] == "recorded"
    assert adjust(owner, sid, "adjustment", -1000, **v) == {"result": "already_recorded", "id": first["id"]}
    for change in ({"amount": -1001}, {"kind": "write_off", "amount": 1000}, {"reason": "test: worded otherwise"}):
        kw = {"kind": "adjustment", "amount": -1000, **v, **change}
        assert adjust(owner, sid, kw.pop("kind"), kw.pop("amount"), **kw) == {
            "result": "evidence_already_used", "ids": [first["id"]]}, change
    other, _ = _creator()  # the evidence is one for all creators
    assert adjust(owner, other, "adjustment", -1000, **v)["result"] == "evidence_already_used"
    second = adjust(owner, sid, "adjustment", -1000, **v, follows=first["id"])
    assert second["result"] == "recorded"
    assert adjust(owner, sid, "adjustment", -1000, **v, follows=first["id"]) == {
        "result": "already_recorded", "id": second["id"]}
    assert adjust(owner, sid, "adjustment", -5, **v, follows=first["id"])["result"] == "earlier_mismatch"
    assert adjust(owner, sid, "adjustment", -5, follows=first["id"])["result"] == "earlier_mismatch"  # other evidence
    assert _count("ledger_adjustments") == 2 and _money(sid)[2] == -2000


@pytest.mark.parametrize("ref,sha", [("Bank letter 7", SHA_B), ("bank LETTER 7", SHA_B), ("Another letter", SHA_A)])
def test_one_reference_is_one_file(owner, ref, sha):
    sid, _ = _creator()
    assert adjust(owner, sid, "adjustment", 5, evidence_ref="Bank letter 7", evidence_sha256=SHA_A)["result"] == "recorded"
    assert adjust(owner, sid, "adjustment", 5, evidence_ref=ref, evidence_sha256=sha) == {"result": "evidence_conflict"}
    assert _count("ledger_adjustments") == 1


def test_what_a_reserve_holds_is_no_debt_to_write_off(owner):
    """Half held and half paid, then half refunded: the creator owes nothing. Only the reserve no longer fits."""
    sid, _ = _creator()
    reserve(owner, sid, rate_bp=5000)
    did, pid = _give(sid)
    with restore_confirmed():
        _paid_out(sid)  # 4,450
        _refund(did, pid, 5000, [])
        assert _post(did) == "reversed" and _money(sid) == (4450, 0, 0)  # nothing is left to hold
        assert adjust(owner, sid, "write_off", 1)["result"] == "above_outstanding"
        assert adjust(owner, sid, "adjustment", -300)["result"] == "recorded"
        assert adjust(owner, sid, "write_off", 301)["result"] == "above_outstanding"
        assert adjust(owner, sid, "write_off", 300)["result"] == "recorded"


# ── after a restore ──

@contextmanager
def _instead(signature: str, change):
    """TEST-ONLY: the function with another text in the test database, and its own text again afterwards."""
    with fixture_db() as conn:
        original = conn.execute("SELECT pg_get_functiondef(%s::regprocedure)", (signature,)).fetchone()[0]
    changed = change(original)
    assert changed != original
    try:
        with fixture_db() as conn:
            conn.execute(changed)
        yield
    finally:
        with fixture_db() as conn:
            conn.execute(original)
            assert conn.execute("SELECT pg_get_functiondef(%s::regprocedure)", (signature,)).fetchone()[0] == original


def _without(old: str, new: str):
    def change(text: str) -> str:
        assert text.count(old) == 1, (text.count(old), old)
        return text.replace(old, new)
    return change


def _identity(answer: str):
    """The database is another one (as after a restore), or cannot be identified."""
    head = "CREATE OR REPLACE FUNCTION public.transcription_database() RETURNS text LANGUAGE plpgsql STABLE SECURITY DEFINER "
    return _instead("public.transcription_database()", lambda _: (
        head + f"SET search_path = pg_catalog, pg_temp AS $$ BEGIN RETURN {answer}; END $$"))


def _unconfirmed(sql: str) -> None:
    with fixture_db() as conn, pytest.raises(psycopg.Error) as e:
        conn.execute(sql)
    assert e.value.sqlstate == UNCONFIRMED, e.value


NEEDS_IT = {t: sql for t, sql in EMPTY.items() if t != "ledger_payout_approval_policy"} | {
    f"event {e}": f"INSERT INTO public.ledger_payout_batch_events (event) VALUES ('{e}')"
    for e in ("approved", "manifested", "exported", "rejected", "expired")} | {
    t: f"INSERT INTO public.{t} DEFAULT VALUES" for t in ("ledger_payout_batches", "ledger_payout_instruction_voids", "ledger_payout_instruction_shares", *NOTES)}
APPROVER = EMPTY["ledger_payout_approval_policy"]  # naming the owner is what the confirmation itself needs


def test_nothing_is_paid_before_the_first_confirmation_and_after_a_restore(owner):
    with safeguards_present(PAYOUT, confirmed=False):
        for sql in NEEDS_IT.values():
            _unconfirmed(sql)
        with fixture_db() as conn, pytest.raises(psycopg.errors.NotNullViolation):
            conn.execute(APPROVER)
        assert confirm(owner)["result"] == "recorded"
        for sql in NEEDS_IT.values():
            with fixture_db() as conn, pytest.raises(psycopg.errors.NotNullViolation):
                conn.execute(sql)
        for answer in ("'another database'", "NULL::text"):
            with _identity(answer):
                for sql in NEEDS_IT.values():
                    _unconfirmed(sql)
                with fixture_db() as conn, pytest.raises(psycopg.errors.NotNullViolation):
                    conn.execute(APPROVER)


def _old_batch(sid: str) -> int:
    """An open batch past its approval window."""
    batch = _batch(sid)
    with guards_off("ledger_payout_batches") as conn:
        conn.execute("UPDATE public.ledger_payout_batches SET built_at = now() - interval '4 days' WHERE id = %s", (batch,))
    return batch


def _counts() -> list[int]:
    return [_count(t) for t in ("ledger_payout_batches", "ledger_payout_batch_events", "ledger_payout_instruction_voids")]


def test_until_the_confirmation_nothing_expires_closes_or_is_calculated(owner):
    """The walk after a restore: no payout, no batch, no event, no void; then the same steps after the confirmation."""
    (sid, _), (stale, _), (new, _) = _creator(), _creator(), _creator()
    with restore_confirmed():
        _old_batch(sid)
        _earn(stale)
        assert _build(stale)[0] == "instructed"  # its period never closed
    _earn(new)
    before, out, as_of = _counts(), StringIO(), _now()
    with as_role(LEDGER) as conn:
        assert walk(conn, as_of, out) == 2
    assert "0 batch(es) expired, 0 stale instruction(s) voided" in out.getvalue()
    assert "batch: restore_unconfirmed" in out.getvalue()
    assert _counts() == before and (_voided(sid), _voided(stale)) == (0, 0)
    calculated = "SELECT outcome FROM public.ledger_payout_instructions WHERE streamer_id = %s AND as_of = %s"
    with fixture_db() as conn:
        assert conn.execute(calculated, (new, as_of)).fetchone() is None and _count(NOTES[0]) == 0
    assert confirm(owner)["result"] == "recorded"
    with as_role(LEDGER) as conn:  # the same period again: nothing was lost by waiting
        assert walk(conn, as_of, out) == 0
    assert (_voided(sid), _voided(stale), _voided(new)) == (1, 1, 0)
    with fixture_db() as conn:
        assert conn.execute(calculated, (new, as_of)).fetchone()[0] == "instructed"


def test_after_a_restore_an_old_batch_waits_for_the_new_confirmation(owner):
    sid, _ = _creator()
    assert confirm(owner)["result"] == "recorded"
    _old_batch(sid)
    with _identity("'another database'"):
        assert _prepare(_now()) == (0, 0) and _close(_now()) == ("restore_unconfirmed", None) and _voided(sid) == 0
        assert confirm(owner)["result"] == "recorded"
        assert _prepare(_now())[0] >= 1 and _voided(sid) == 1


def test_a_reject_waits_too_and_keeps_its_passkey_grant(api, policy):  # noqa: F811
    sid, _ = _creator()
    batch, reason = _batch(sid), "test: not this batch"
    a, ha, auth, uid = _admin_session(api, "unc-reject")
    policy(uid)

    def reject():
        return _post_with(a, ha, auth, "payout.batch.reject", batch, {"reason": reason}, "reject", {"reason": reason})
    with _identity("'another database'"):
        r = reject()
        assert (r.status_code, r.json()["code"]) == (409, "restore_unconfirmed"), r.text
    assert _voided(sid) == 0
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.stepup_grants WHERE action = 'payout.batch.reject' AND target = %s "
                            "AND consumed_at IS NULL", (f"payout-batch:{batch}",)).fetchone()[0] == 1
    assert reject().status_code == 200 and _voided(sid) == 1


def test_the_confirmation_names_the_exports_and_the_voided_exported_lines(api, policy):  # noqa: F811
    """Neither has a chain of its own: the count and the fingerprint show the owner what the restored database lacks."""
    sid, batch, uid, steps = _stages(api, policy, "conf-exports")
    for name in ("approve", "manifest"):
        assert steps[name]().status_code == 200, name
    first = shown()
    assert steps["export"]().status_code == 200
    exported = shown()
    assert (exported["exports"], exported["exported_voids"]) == (first["exports"] + 1, first["exported_voids"])
    assert exported["fingerprint_sha256"] != first["fingerprint_sha256"]
    assert confirm(uid, **first)["result"] == "records_changed"
    other, _ = _creator()
    _earn(other)
    assert _build(other)[0] == "instructed"
    void = ("INSERT INTO public.ledger_payout_instruction_voids (instruction_id, reason) SELECT id, 'batch_rejected' "
            "FROM public.ledger_payout_instructions WHERE streamer_id = %s AND outcome = 'instructed'")
    with fixture_db() as conn:
        conn.execute(void, (other,))
    assert shown() == exported  # never exported: it is not part of what the owner compares
    with fixture_db() as conn:
        conn.execute(void, (sid,))  # its payout was exported
    voided = shown()
    assert (voided["exports"], voided["exported_voids"]) == (exported["exports"], exported["exported_voids"] + 1)
    assert voided["fingerprint_sha256"] != exported["fingerprint_sha256"]
    with guards_off("ledger_payout_exports") as conn:  # another file under the same batch
        conn.execute("UPDATE public.ledger_payout_exports SET total_inr_paise = total_inr_paise + 1 WHERE batch_id = %s",
                     (batch,))
    changed = shown()
    assert changed["exports"] == voided["exports"] and changed["fingerprint_sha256"] != voided["fingerprint_sha256"]


def test_the_owner_confirms_exactly_what_is_stored_in_this_database(owner):
    sid, _ = _creator()
    seen = shown()
    assert (seen["reserve_steps"], seen["adjustments"]) == (0, 0)
    assert reserve(owner, sid)["result"] == adjust(owner, sid, "adjustment", 500)["result"] == "recorded"
    assert confirm(owner, **seen)["result"] == "records_changed"  # recorded since the owner looked
    now = shown()
    assert (now["reserve_steps"], now["adjustments"]) == (1, 1) and now["fingerprint_sha256"] != seen["fingerprint_sha256"]
    for change in ({"reserve_steps": 2}, {"adjustments": 0}, {"exports": now["exports"] + 1},
                   {"exported_voids": now["exported_voids"] + 1}, {"fingerprint_sha256": SHA_A}):
        assert confirm(owner, **change)["result"] == "records_changed", change
    assert confirm(owner, database=SHA_B)["result"] == "database_changed"
    assert confirm(owner)["result"] == "recorded"
    with _identity("'another database'"):
        assert confirm(owner, database=now["database"])["result"] == "database_changed"
        assert confirm(owner)["result"] == "recorded"
    with _identity("NULL::text"):
        assert confirm(owner, database=now["database"])["result"] == "database_unknown"


DAMAGE = {
    "the first of two steps": "DELETE FROM public.ledger_creator_reserve_events WHERE entry_no = 1",
    "another rate": "UPDATE public.ledger_creator_reserve_events SET rate_bp = 1 WHERE entry_no = 1",
    "another time": "UPDATE public.ledger_creator_reserve_events SET recorded_at = recorded_at + interval '1 microsecond' "
                    "WHERE entry_no = 1",
    "the first of two adjustments": "DELETE FROM public.ledger_adjustments WHERE entry_no = 1",
    "another amount": "UPDATE public.ledger_adjustments SET amount_inr_paise = 501 WHERE entry_no = 1"}


@pytest.mark.parametrize("sql", DAMAGE.values(), ids=DAMAGE)
def test_a_missing_or_changed_earlier_row_cannot_be_confirmed(owner, sql):
    for _ in range(2):
        sid, _ = _creator()
        assert reserve(owner, sid)["result"] == adjust(owner, sid, "adjustment", 500)["result"] == "recorded"
    with guards_off(sql.split("public.")[1].split()[0]) as conn:
        assert conn.execute(sql).rowcount == 1
    assert confirm(owner)["result"] == "records_incomplete"


def test_a_missing_or_changed_newest_row_shows_in_the_figures_the_owner_compares(owner):
    """The chain cannot see its own end, so the owner compares count and fingerprint with the copy kept elsewhere."""
    sid, _ = _creator()
    for _ in range(2):
        assert adjust(owner, sid, "adjustment", 500)["result"] == "recorded"
    kept = shown()
    with guards_off("ledger_adjustments") as conn:
        conn.execute("UPDATE public.ledger_adjustments SET amount_inr_paise = 501 WHERE entry_no = 2")
    changed = shown()
    assert changed["adjustments"] == kept["adjustments"] and changed["fingerprint_sha256"] != kept["fingerprint_sha256"]
    with guards_off("ledger_adjustments") as conn:
        conn.execute("DELETE FROM public.ledger_adjustments WHERE entry_no = 2")
    lost = shown()
    assert lost["adjustments"] == kept["adjustments"] - 1 and lost["fingerprint_sha256"] != kept["fingerprint_sha256"]


@pytest.mark.parametrize("stage", ["approve", "manifest", "export", "redeliver"])
def test_every_payout_action_says_that_the_confirmation_is_missing(api, policy, stage):  # noqa: F811
    sid, batch, _, steps = _stages(api, policy, f"unc-{stage}")
    for name, act in steps.items():
        if name == stage:
            break
        assert act().status_code == 200, name
    written = _written(batch)
    with _identity("'another database'"):
        r = steps[stage]()
    assert (r.status_code, r.json()["code"]) == (409, "restore_unconfirmed") and "NOT EXECUTED" not in r.text, r.text
    assert _written(batch) == written


# ── two things at the same moment ──

def _blocked(kind: str = "advisory", timeout: float = 10.0) -> bool:
    """Another session waits for a lock of this kind."""
    end = time.monotonic() + timeout
    with fixture_db() as conn:
        while time.monotonic() < end:
            if conn.execute("SELECT count(*) FROM pg_locks WHERE locktype = %s AND NOT granted", (kind,)).fetchone()[0]:
                return True
            time.sleep(0.05)
    return False


def _together(first, second, kind: str = "advisory") -> tuple:
    """`second` has its approval before `first` begins (asking for one takes the same passkey's row), and then starts while
    `first` has done its work and has not committed yet."""
    approved, go = threading.Event(), threading.Event()

    def wait() -> None:
        approved.set()
        assert go.wait(30)
    run = _Run(lambda: second(wait))
    assert approved.wait(30) or run.value()

    def meanwhile(_) -> None:
        go.set()
        assert _blocked(kind), "the second one did not wait"
    return first(meanwhile), run.value()


def test_two_steps_at_once_leave_one(owner):
    sid, _ = _creator()
    one, two = _together(lambda after: reserve(owner, sid, after=after), lambda ok: reserve(owner, sid, approved=ok))
    assert (one["result"], two) == ("recorded", {"result": "previous_mismatch", "newest_id": one["id"]})
    assert _count("ledger_creator_reserve_events") == 1


@pytest.mark.parametrize("another,answer", [({}, "already_recorded"), ({"reason": "test: worded otherwise"},
                                                                       "evidence_already_used")])
def test_two_adjustments_with_one_evidence_at_once_leave_one(owner, another, answer):
    (sid, _), v = _creator(), {"evidence_ref": "Bank letter 7", "evidence_sha256": SHA_A}
    one, two = _together(lambda after: adjust(owner, sid, "adjustment", -1000, after=after, **v),
                         lambda ok: adjust(owner, sid, "adjustment", -1000, approved=ok, **v, **another))
    assert (one["result"], two["result"]) == ("recorded", answer) and _count("ledger_adjustments") == 1


def test_two_further_adjustments_at_once_cannot_both_follow_the_same_one(owner):
    (sid, _), v = _creator(), {"evidence_ref": "Bank letter 7", "evidence_sha256": SHA_A}
    first = adjust(owner, sid, "adjustment", -1000, **v)["id"]
    one, two = _together(lambda after: adjust(owner, sid, "adjustment", -1, after=after, follows=first, **v),
                         lambda ok: adjust(owner, sid, "adjustment", -2, approved=ok, follows=first, **v))
    assert (one["result"], two["result"]) == ("recorded", "earlier_mismatch") and _count("ledger_adjustments") == 2


def test_two_write_offs_at_once_never_exceed_the_debt(owner):
    sid, _ = _creator()
    adjust(owner, sid, "adjustment", -1000)
    with restore_confirmed():
        one, two = _together(lambda after: adjust(owner, sid, "write_off", 600, after=after),
                             lambda ok: adjust(owner, sid, "write_off", 600, approved=ok))
    assert (one["result"], two["result"]) == ("recorded", "above_outstanding") and _money(sid)[2] == -400


@pytest.mark.parametrize("record", [lambda uid, sid, **kw: reserve(uid, sid, **kw),
                                    lambda uid, sid, **kw: adjust(uid, sid, "adjustment", 500, **kw)],
                         ids=["reserve", "adjustment"])
def test_a_confirmation_waits_for_a_record_and_then_refuses_what_the_owner_saw_before(owner, record):
    sid, _ = _creator()
    seen = shown()
    one, two = _together(lambda after: record(owner, sid, after=after), lambda ok: confirm(owner, approved=ok, **seen))
    assert (one["result"], two["result"]) == ("recorded", "records_changed") and _count(TABLES[2]) == 0


@pytest.mark.parametrize("stage", ["approve", "export"])
def test_a_payout_action_waits_for_a_step_and_then_refuses(api, policy, stage):  # noqa: F811
    sid, batch, uid, steps = _stages(api, policy, f"race-{stage}")
    for name, act in steps.items():
        if name == stage:
            break
        assert act().status_code == 200, name
    written = _written(batch)
    one, r = _together(lambda after: reserve(uid, sid, after=after), lambda ok: (ok(), steps[stage]())[1])
    assert one["result"] == "recorded" and (r.status_code, r.json()["code"]) == (409, "reserve_changed"), r.text
    assert _written(batch) == written


def test_a_step_waits_for_a_payout_action_and_then_names_the_exported_batch(api, policy):  # noqa: F811
    """Both queue behind a holder, the export first, so the order is certain."""
    sid, batch, uid, steps = _stages(api, policy, "race-step")
    for name in ("approve", "manifest"):
        assert steps[name]().status_code == 200, name
    approver(uid)
    with fixture_db() as holder:
        holder.execute("BEGIN")
        holder.execute("SELECT public.ledger_payout_lock()")
        export = _Run(steps["export"])
        assert _waiting()
        step = _Run(lambda: reserve(uid, sid))
        assert _waiting(2)
        holder.execute("COMMIT")
    assert export.value().status_code == 200
    assert [b["batch_id"] for b in step.value()["exported_batches"]] == [batch]


# ── what the administrator and the creator see ──

def _listed(function: str, actor: str, *args) -> dict:
    marks = ", ".join(["%s"] * (1 + len(args) + (2 if args else 0)))
    with db() as conn:
        result, data = conn.execute(f"SELECT o_result, o_data FROM public.{function}({marks})",
                                    (actor, *args, *((200, 0) if args else ()))).fetchone()
    assert result == "ok"
    return data


READS = {"reserves": "ledger_creator_reserves_list(%s, NULL, 50, 0)",
         "adjustments": "ledger_creator_adjustments_list(%s, NULL, 50, 0)",
         "notes": "ledger_creator_reinstatements_list(%s, NULL, 50, 0)",
         "preview": "ledger_creator_reserve_preview(%s, (SELECT id FROM public.streamers LIMIT 1), 100)",
         "confirmation": "ledger_payout_restore_state(%s)"}


@pytest.mark.parametrize("case", CASES.values(), ids=CASES)
@pytest.mark.parametrize("sql", READS.values(), ids=READS)
def test_each_read_needs_a_live_administrator_session(sql, case):
    _creator()  # the preview is about one
    case(lambda conn, administrator: conn.execute(f"SELECT o_result FROM public.{sql}", (administrator,)).fetchone()[0])


def test_the_owner_sees_every_reserve_in_force_the_overdue_first_and_every_step(owner):
    (sid, _), (other, _), (gone, _) = _creator(), _creator(), _creator()
    first = reserve(owner, sid, review_on="2099-06-30")
    second = reserve(owner, other, review_on="2099-01-31", rate_bp=9000)
    ended = reserve(owner, gone)
    reserve(owner, gone, step="released", previous=ended["id"])
    with guards_off("ledger_creator_reserve_events") as conn:  # only time makes a review overdue
        conn.execute("UPDATE public.ledger_creator_reserve_events SET review_on = (now() AT TIME ZONE 'UTC')::date - 1 "
                     "WHERE id = %s", (second["id"],))
    shown_ = _listed("ledger_creator_reserves_list", owner, None)
    assert (shown_["total"], shown_["overdue"], shown_["steps"]) == (2, 1, [])
    assert [(r["id"], r["review_overdue"]) for r in shown_["reserves"]] == [(second["id"], True), (first["id"], False)]
    _give(other)
    assert _money(other) == (8900, 8010, 890)  # overdue ends nothing
    one = _listed("ledger_creator_reserves_list", owner, gone)
    assert (one["total"], one["reserves"], [r["step"] for r in one["steps"]]) == (0, [], ["released", "imposed"])
    assert _listed("ledger_payout_restore_state", owner)["confirmed"] is False
    number = adjust(owner, sid, "adjustment", 500)["id"]
    listed = _listed("ledger_creator_adjustments_list", owner, sid)
    assert listed["total"] == 1 and (listed["adjustments"][0]["id"], listed["adjustments"][0]["with_passkey"]) == (
        number, True)


def test_the_creator_reads_the_text_written_for_them_and_never_the_internal_part(owner):
    sid, _ = _creator()
    assert call("ledger_creator_reserve_own", (sid,)) == []
    first = reserve(owner, sid)
    second = reserve(owner, sid, step="changed", previous=first["id"], rate_bp=1000, review_on="2099-03-31",
                     creator_text="test: the later text for them")
    own, = call("ledger_creator_reserve_own", (sid,))
    with fixture_db() as conn:
        times = [conn.execute("SELECT to_jsonb(recorded_at) FROM public.ledger_creator_reserve_events WHERE id = %s",
                              (r["id"],)).fetchone()[0] for r in (first, second)]
    assert own == {"kind": "rate", "amount_inr_paise": None, "rate_bp": 1000, "applies_to": "donations_after",
                   "since": times[0], "changed_at": times[1], "reason": "test: the later text for them",
                   "release_condition": "test: when it ends", "review_on": "2099-03-31", "review_overdue": False}
    reserve(owner, sid, step="released", previous=second["id"])
    assert call("ledger_creator_reserve_own", (sid,)) == []


# ── each rule is needed: without it the answer changes ──

SHARES = "public.ledger_payout_shares(uuid, timestamptz, bigint, bigint)"
PROBLEM = "public.ledger_payout_batch_problem(bigint, text)"
RECORD = ("public.ledger_shadow_adjustment_record(uuid, text, bigint, text, text, text, bigint, bigint, timestamptz, text, "
          "bigint)")


def test_without_the_lowest_rate_an_earlier_donation_is_held_at_the_new_rate(owner):
    sid, _ = _creator()
    first = reserve(owner, sid, rate_bp=2500)
    _give(sid)
    reserve(owner, sid, step="changed", previous=first["id"], rate_bp=5000)
    with _instead(SHARES, _without("SELECT min(rate.rate_bp) FROM rate", "SELECT max(rate.rate_bp) FROM rate")):
        assert _money(sid) == (8900, 4450, 4450)
    assert _money(sid) == (8900, 2225, 6675)


def test_without_the_time_of_arrival_an_earlier_donation_is_held(owner):
    sid, _ = _creator()
    _give(sid)
    reserve(owner, sid, rate_bp=2500)
    with _instead(SHARES, _without("q.recorded_at < d.arrived", "q.recorded_at IS NOT NULL")):
        assert _money(sid) == (8900, 2225, 6675)
    assert _money(sid) == (8900, 0, 8900)


def test_without_the_limit_both_reserves_together_hold_more_than_the_donation(owner, rule):  # noqa: F811
    sid, _ = _creator()
    rule(reserve_bp=9000, reserve_days=30)
    reserve(owner, sid, rate_bp=2500)
    _give(sid)
    parts = "SELECT o_provider_rate + o_creator_rate FROM public.ledger_payout_shares(%s, now(), NULL, NULL)"
    with _instead(SHARES, _without("LEAST(r.by_creator, GREATEST(r.unsettled, 0) - r.provider_part)", "r.by_creator")):
        with db("hyperchat_readonly") as conn:
            assert conn.execute(parts, (sid,)).fetchone()[0] == 10235
    with db("hyperchat_readonly") as conn:
        assert conn.execute(parts, (sid,)).fetchone()[0] == 8900
    assert _money(sid) == (8900, 8900, 0)


def test_without_the_comparison_a_batch_goes_on_after_a_step(owner):
    sid, _ = _creator()
    with restore_confirmed():
        batch = _batch(sid)
    _in_force(owner, sid)  # the amount is the same as before: only the comparison sees the step

    def problem():
        with fixture_db() as conn:
            return conn.execute("SELECT public.ledger_payout_batch_problem(%s, 'approve')", (batch,)).fetchone()[0]
    with _instead(PROBLEM, _without("THEN 'reserve_changed'", "THEN NULL")):
        assert problem() is None
    assert problem() == "reserve_changed"


def test_a_deduction_that_a_reserve_covers_is_no_debt_to_write_off(owner):
    sid, _ = _creator()
    reserve(owner, sid, rate_bp=5000)
    _give(sid)
    with restore_confirmed():
        _paid_out(sid)
        adjust(owner, sid, "adjustment", -300)
        assert _money(sid) == (8900, 4150, 0)  # 4,450 less the deduction
        assert adjust(owner, sid, "write_off", 1)["result"] == "above_outstanding"


def test_without_the_shared_lock_two_adjustments_use_one_evidence(owner):
    """The unique follows_id and entry_no still refuse the second row, with an error instead of an answer."""
    (sid, _), (other, _), v = _creator(), _creator(), {"evidence_ref": "Bank letter 7", "evidence_sha256": SHA_A}
    first = []
    with fixture_db() as conn:
        lock, = conn.execute("SELECT substring(prosrc FROM 'PERFORM (pg_advisory_xact_lock\\(\\d+, 0\\))') FROM pg_proc "
                             "WHERE oid = %s::regprocedure", (RECORD,)).fetchone()
    with _instead(RECORD, _without(f"PERFORM {lock};", "")), pytest.raises(psycopg.errors.UniqueViolation):
        _together(lambda after: first.append(adjust(owner, sid, "adjustment", -1, after=after, **v)),
                  lambda ok: adjust(owner, other, "adjustment", -1, approved=ok, **v), "transactionid")  # the other's number
    assert first[0]["result"] == "recorded"
