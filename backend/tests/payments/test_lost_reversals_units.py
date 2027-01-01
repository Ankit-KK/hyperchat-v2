"""Q92-G5 without a database: what the owner's review reads from the providers, the hash it approves, what it says a
record would do, and the verifier's copy of the rule for which evidence counts. Every doubt refuses."""

import asyncio
import hashlib
import json
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from app.payments import lost_reversals as lr
from app.payments.razorpay import ReadOnlyRazorpayClient, RazorpayAccount, RazorpayError
from app.payments.stripe import ReadOnlyStripeClient, StripeError
from app.payments.verify import Verifier, counted
from tests.payments.lost_reversals_tools import PAYER, Provider, razorpay_objects, stripe_objects

ACCOUNT = RazorpayAccount("primary", "rzp_test_TESTONLYkey", SecretStr("TEST-ONLY-key-secret"), None)
PAY, ORDER, PI, SESSION = "pay_A1", "order_A1", "pi_A1", "cs_test_A1"
DID = "0b9c6a52-3f0e-4d6c-9a51-6f2f5f0c1d2e"
DATE = "Mon, 21 Dec 2026 10:00:05 GMT"


def donation(provider: str = "razorpay", **over) -> dict:
    rz = provider == "razorpay"
    return {"id": DID, "provider": provider, "payment_account": "primary" if rz else "stripe", "amount": 100,
            "currency": "INR", "payment_status": "success", "provider_payment_id": PAY if rz else PI,
            "provider_order_id": ORDER if rz else SESSION, "legacy_source_table": None, "v2": True, "applied": 0,
            "hold": None, **over}


def razorpay(fake: Provider, disputes=()) -> tuple:
    return asyncio.run(lr.read_razorpay(ReadOnlyRazorpayClient(transport=fake.transport), ACCOUNT, donation(), disputes))


def stripe(fake: Provider) -> tuple:
    client = ReadOnlyStripeClient("rk_test_" + "TESTONLY" + "0" * 24, transport=fake.transport)
    return asyncio.run(lr.read_stripe(client, "test", donation("stripe")))


def refused(code: str):
    assert code in lr.REFUSALS
    return pytest.raises(lr.Refused, match=f"^{code}$")


# ── reading ────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_razorpay_evidence_is_the_payment_every_refund_and_the_known_disputes_and_no_payer():
    fake = Provider(razorpay_objects(PAY, ORDER, [("rfnd_B", "processed", 2500), ("rfnd_A", "failed", 100)],
                                     [("disp_A", "lost", 10000, 10000)]), DATE)
    evidence, at = razorpay(fake, ["disp_A"])
    assert at == datetime(2026, 12, 21, 10, 0, 5, tzinfo=UTC)
    assert fake.sent == [f"/payments/{PAY}", f"/payments/{PAY}/refunds", "/disputes/disp_A"]
    assert PAYER not in json.dumps(evidence) and "+91" not in json.dumps(evidence)
    lines = [f"razorpay|primary|test|{PAY}|{ORDER}|10000|INR|2500", "dispute|disp_A|lost|chargeback|10000|INR|10000",
             "refund|rfnd_A|failed|-|100|INR|-", "refund|rfnd_B|processed|-|2500|INR|-"]
    assert lr.digest(evidence) == hashlib.sha256("\n".join(lines).encode()).hexdigest()
    assert lr.digest({**evidence, "items": evidence["items"][::-1]}) == lr.digest(evidence)  # the order says nothing


def test_stripe_evidence_is_the_session_the_charge_and_every_refund_and_dispute():
    fake = Provider(stripe_objects(PI, SESSION, [("re_A", "succeeded", 2500)], [("du_A", "lost", 10000, True)]), DATE)
    evidence, at = stripe(fake)
    assert at == datetime(2026, 12, 21, 10, 0, 5, tzinfo=UTC) and PAYER not in json.dumps(evidence)
    assert evidence == {
        "provider": "stripe", "account": "stripe", "mode": "test", "payment_id": PI, "order_id": SESSION,
        "amount": 10000, "currency": "INR", "refunded": 2500, "items": [
            {"kind": "refund", "provider_ref": "re_A", "status": "succeeded", "phase": None, "amount": 2500,
             "currency": "INR", "deducted": None},
            {"kind": "dispute", "provider_ref": "du_A", "status": "lost", "phase": None, "amount": 10000,
             "currency": "INR", "deducted": 10000}]}


def test_the_evidence_is_valid_from_the_earliest_answer():
    """Something that changes between two answers must not look older than the record."""
    fake = Provider(razorpay_objects(PAY, ORDER))
    fake.dates = ["Mon, 21 Dec 2026 10:00:09 GMT", "Mon, 21 Dec 2026 10:00:07 GMT"]
    assert razorpay(fake)[1] == datetime(2026, 12, 21, 10, 0, 7, tzinfo=UTC)


@pytest.mark.parametrize("date", ["", "yesterday", "Mon, 21 Dec 2026 10:00:05 +0530", "Mon, 21 Dec 2026 10:00:05 -0000"])
def test_an_answer_without_a_usable_time_is_refused(date):
    with refused("provider_time"):
        razorpay(Provider(razorpay_objects(PAY, ORDER), date))
    with refused("provider_time"):
        stripe(Provider(stripe_objects(PI, SESSION), date))


def test_razorpay_answers_that_cannot_be_complete_are_refused():
    objects = razorpay_objects(PAY, ORDER, [(f"rfnd_{n}", "processed", 1) for n in range(lr.PAGE)])
    with refused("too_many"):
        razorpay(Provider(objects))
    foreign = razorpay_objects("pay_B2", ORDER, [("rfnd_A", "processed", 1)])
    objects = {**razorpay_objects(PAY, ORDER), f"/payments/{PAY}/refunds": foreign["/payments/pay_B2/refunds"]}
    with refused("payment_mismatch"):
        razorpay(Provider(objects))
    objects = razorpay_objects(PAY, ORDER)
    del objects[f"/payments/{PAY}"]["amount_refunded"]
    with refused("provider_unavailable"):
        razorpay(Provider(objects))
    with pytest.raises(RazorpayError):  # a dispute the monitor knows that Razorpay does not show
        razorpay(Provider(razorpay_objects(PAY, ORDER)), ["disp_A"])
    objects = razorpay_objects(PAY, ORDER, disputes=[("disp_B", "lost", 10000, 10000)])
    objects["/disputes/disp_A"] = objects.pop("/disputes/disp_B")  # another dispute of this payment
    with pytest.raises(RazorpayError, match="bad_response"):
        razorpay(Provider(objects), ["disp_A"])


@pytest.mark.parametrize("path, change, code", [
    ("/refunds", {"has_more": True}, "too_many"),
    ("/disputes", {"has_more": None}, "provider_unavailable"),
    (f"/checkout/sessions/{SESSION}", {"livemode": True}, "payment_mismatch"),
    (f"/checkout/sessions/{SESSION}", {"payment_intent": "pi_B2"}, "payment_mismatch"),
    (f"/payment_intents/{PI}", {"object": "charge"}, "provider_unavailable"),
])
def test_stripe_answers_that_are_incomplete_or_about_another_payment_are_refused(path, change, code):
    objects = stripe_objects(PI, SESSION, [("re_A", "succeeded", 2500)])
    objects[path] = {**objects[path], **change}
    with refused(code):
        stripe(Provider(objects))


def test_a_stripe_refund_of_another_payment_is_refused():
    objects = stripe_objects(PI, SESSION)
    objects["/refunds"] = stripe_objects("pi_B2", SESSION, [("re_A", "succeeded", 1)])["/refunds"]
    with refused("payment_mismatch"):
        stripe(Provider(objects))


@pytest.mark.parametrize("env, key, code", [("production", "rk_test_x", "key_missing"), ("test", None, "key_missing"),
                                            ("test", "sk_test_x", "key_missing")])
def test_a_key_that_is_missing_or_of_the_wrong_mode_reads_nothing(monkeypatch, env, key, code):
    class Settings:
        app_env = env

    class Service:
        class accounts:
            for_payments = staticmethod(lambda name: ACCOUNT if env == "production" else None)

    def never(*_):
        raise AssertionError("a client was made")
    monkeypatch.setattr(lr, "credential", lambda name: key)
    monkeypatch.setattr(lr, "ReadOnlyStripeClient", never)
    monkeypatch.setattr(lr, "ReadOnlyRazorpayClient", never)
    for provider in ("stripe", "razorpay"):
        with refused(code):
            asyncio.run(lr.read(Service, Settings, donation(provider), []))


@pytest.mark.parametrize("error", [RazorpayError("network", 500), StripeError("bad_response", 200)])
def test_a_provider_error_is_one_refusal_without_its_details(monkeypatch, error):
    async def fails(*_):
        raise error

    class Settings:
        app_env = "test"

    class Service:
        class accounts:
            for_payments = staticmethod(lambda name: ACCOUNT)
    monkeypatch.setattr(lr, "read_razorpay", fails)
    with refused("provider_unavailable") as caught:
        asyncio.run(lr.read(Service, Settings, donation(), []))
    assert caught.value.__suppress_context__


# ── the review ─────────────────────────────────────────────────────────────────────────────────────────────────────

STATE = {"dispute_mode": "apply", "stripe_dispute_mode": "hold"}


def current_row(ref: str, status: str, amount: int = 2500, **over) -> dict:
    return {"kind": "refund", "provider_ref": ref, "provider_payment_id": PAY, "donation_id": DID, "match_type": "payment",
            "phase": None, "status": status, "amount_paise": amount, "currency": "INR", "amount_deducted_paise": None,
            "conflicting": False, "said_status": status, "said_deducted": over.get("amount_deducted_paise"),  # 9159: the
            "said_conflicting": over.get("conflicting", False), "outcome_contradicts": False,  # provider's own word
            "unclear": False, **over}


def listed(ref: str, status: str, amount: int = 2500, kind: str = "refund", **over) -> dict:
    return {ref: {"kind": kind, "provider_ref": ref, "provider_status": status, "phase": None, "amount": amount,
                  "currency": "INR", "deducted": None, **over}}


def reviewed(refunds, current=(), seen=None, disputes=()) -> dict:
    evidence, _ = razorpay(Provider(razorpay_objects(PAY, ORDER, refunds, disputes)), [d[0] for d in disputes])
    return lr.review(evidence, donation(), list(current), seen or {}, STATE)


def test_the_review_says_what_is_recorded_what_would_be_and_what_still_waits():
    r = reviewed([("rfnd_A", "processed", 2500), ("rfnd_B", "processed", 1000), ("rfnd_C", "processed", 500)],
                 [current_row("rfnd_A", "processed")], listed("rfnd_B", "processed", 1000) | listed("rfnd_C", "pending", 500))
    assert {i["provider_ref"]: i["standing"] for i in r["evidence"]["items"]} == {
        "rfnd_A": "recorded", "rfnd_B": "to_record", "rfnd_C": "waiting"}
    assert r["ledger"] == {"reversed_now": 0, "hold_now": None, "reversed_after": 3500, "hold_after": None}


def test_a_new_state_replaces_the_old_evidence_of_its_reference():
    r = reviewed([("rfnd_A", "failed", 2500)], [current_row("rfnd_A", "processed")], listed("rfnd_A", "failed"))
    assert r["evidence"]["items"][0]["standing"] == "to_record" and r["ledger"]["reversed_after"] == 0


def test_a_state_nobody_maps_a_conflicting_row_or_another_amount_waits():
    assert reviewed([("rfnd_A", "a_new_word", 2500)], (), {})["evidence"]["items"][0]["standing"] == "waiting"
    r = reviewed([("rfnd_A", "processed", 2500)], [current_row("rfnd_A", "processed", conflicting=True)])
    assert r["evidence"]["items"][0]["standing"] == "waiting" and r["ledger"]["hold_after"] == "H-CONFLICT"
    r = reviewed([("rfnd_A", "processed", 2500)], (), listed("rfnd_A", "processed", 2499))
    assert r["evidence"]["items"][0]["standing"] == "waiting"


@pytest.mark.parametrize("other", [{"donation_id": None, "match_type": "none"}, {"provider_payment_id": "pay_B2"},
                                   {"donation_id": "7c1f3a52-3f0e-4d6c-9a51-6f2f5f0c1d2e"}])
def test_evidence_of_no_donation_or_of_another_payment_is_not_recorded_yet(other):
    r = reviewed([("rfnd_A", "processed", 2500)], [current_row("rfnd_A", "processed", **other)],
                 listed("rfnd_A", "processed"))
    assert r["evidence"]["items"][0]["standing"] == "to_record" and r["ledger"]["reversed_after"] == 2500


def test_an_ended_session_has_its_own_answer():
    assert lr.REFUSALS["not_authorized"][0] == 403


def replica(**event) -> list:
    """The verifier's copy of the payout blocks (I20) for one paid donation, one Razorpay refund listed as processed
    and the same refund in the evidence, changed by `event`."""
    e = {"id": "e1", "kind": "refund", "provider_ref": "rfnd_A", "provider_payment_id": PAY, "provider": "razorpay",
         "provider_status": None, "donation_id": DID, "account": "primary", "phase": None, "status": "processed",
         "amount_paise": 2500, "currency": "INR", "amount_deducted_paise": None, "owner_record": False,
         "provider_event_at": datetime(2026, 12, 21, 9, tzinfo=UTC), "received_at": datetime(2026, 12, 21, 9, tzinfo=UTC),
         "recorded_at": datetime(2026, 12, 21, 9, tzinfo=UTC), **event}
    state = {"provider_ref": "rfnd_A", "provider_status": "processed", "phase": None, "amount": 2500, "currency": "INR"}
    v = SimpleNamespace(
        budget=SimpleNamespace(each=iter, sort=sorted), all_events=[e], events_by_ref={"rfnd_A": [e]}, owner_rows=True,
        findings_rows=[{**state, "kind": "refund", "provider_payment_id": PAY, "resolved": False}],
        last_seen={"rfnd_A": {**state, "deducted": None, "seen_at": datetime(2026, 12, 21, 10, tzinfo=UTC)}},
        donations={DID: donation()}, current=defaultdict(list), provider_rows=None,
        reversals={}, evals={}, in_scope_donation=lambda did: True)
    return [reason for _, reason, _ in Verifier.blocks_replica(v)]


@pytest.mark.parametrize("later", [{}, {"status": "failed", "provider_event_at": datetime(2026, 12, 21, 11, tzinfo=UTC)}])
def test_the_verifiers_copy_counts_only_evidence_of_this_payment_and_its_donation(later):
    """`later`: an event Razorpay made after the listing ends the finding too, under the same condition."""
    assert replica(**later) == []
    for other in ({"donation_id": None}, {"provider_payment_id": "pay_B2"}):
        assert replica(**later, **other) == ["reconciler_unmatched"]


def test_a_dispute_needs_the_same_deduction_from_the_monitor():
    dispute = [("disp_A", "lost", 10000, 10000)]
    for deducted, standing in ((10000, "to_record"), (0, "waiting"), (None, "waiting")):
        r = reviewed([], (), listed("disp_A", "lost", 10000, "dispute", phase="chargeback", deducted=deducted), dispute)
        assert r["evidence"]["items"][0]["standing"] == standing
    for signed, standing in ((10000, "recorded"), (5000, "to_record"), (0, "to_record"), (None, "to_record")):
        r = reviewed([], [current_row("disp_A", "lost", 10000, kind="dispute", phase="chargeback",
                                      amount_deducted_paise=signed)],
                     listed("disp_A", "lost", 10000, "dispute", phase="chargeback", deducted=10000), dispute)
        assert r["evidence"]["items"][0]["standing"] == standing and r["ledger"]["reversed_after"] == 10000
    assert lr._disputes([current_row("rfnd_A", "processed")], listed("disp_B", "open", kind="dispute")) == ["disp_B"]


def test_the_provider_is_compared_with_its_own_word_and_not_with_what_two_people_confirmed():
    """9159: "closed" stays recorded after two people said "lost"; an unclear "closed" is to be recorded clearly."""
    dispute, seen = [("disp_A", "closed", 10000, 0)], listed("disp_A", "closed", 10000, "dispute", phase="chargeback", deducted=0)
    confirmed = {"kind": "dispute", "phase": "chargeback", "amount_deducted_paise": 10000, "said_status": "closed",
                 "said_deducted": 0}
    r = reviewed([], [current_row("disp_A", "lost", 10000, **confirmed)], seen, dispute)
    assert r["evidence"]["items"][0]["standing"] == "recorded" and r["ledger"]["reversed_after"] == 10000
    plain = {"kind": "dispute", "phase": "chargeback", "amount_deducted_paise": 0}
    r = reviewed([], [current_row("disp_A", "closed", 10000, **plain, unclear=True)], seen, dispute)
    assert r["evidence"]["items"][0]["standing"] == "to_record" and r["ledger"]["hold_after"] is None
    # an outcome that no longer counts: the record is taken, and the donation stays held
    r = reviewed([], [current_row("disp_A", "closed", 10000, **plain, unclear=True, outcome_contradicts=True)], seen, dispute)
    assert r["evidence"]["items"][0]["standing"] == "to_record" and r["ledger"]["hold_after"] == "H-CONFLICT"


# ── which evidence counts (payment_evidence_rows; the verifier replays it) ─────────────────────────────────────────

T = datetime(2026, 12, 21, 10, tzinfo=UTC)


def said(id_: int, status: str, seconds: int | None, *, owner: bool = False, recorded: int = 0) -> dict:
    return {"id": id_, "owner_record": owner, "status": status, "kind": "refund", "provider_payment_id": PAY, "phase": None,
            "provider_status": None, "amount_paise": 2500, "currency": "INR", "amount_deducted_paise": None,
            "provider_event_at": None if seconds is None else T + timedelta(seconds=seconds),
            "recorded_at": T + timedelta(minutes=5, seconds=recorded)}


OWNER = said(1, "processed", 0, owner=True)


@pytest.mark.parametrize("events, ids, held", [
    ([], [], False),
    ([said(2, "pending", -9), said(3, "processed", 5)], [2, 3], False),  # no owner record: as before 0157
    ([OWNER], [1], False),
    ([OWNER, said(2, "pending", -1)], [1], False),  # an older event says nothing about a later reading
    ([OWNER, said(2, "failed", 1)], [2], False),  # a newer one replaces it
    ([OWNER, said(2, "failed", 1), said(3, "pending", -1), said(4, "failed", 2)], [2, 4], False),
    ([OWNER, said(2, "processed", 0)], [1], False),  # the same second, the same words
    ([OWNER, said(2, "failed", 0)], [1], True),  # the same second, other words: no order can be proven
    ([OWNER, said(2, "failed", 0), said(3, "failed", 1)], [3], False),  # a newer event settles it
    ([OWNER, said(2, "failed", None)], [1], True),
    ([OWNER, said(2, "failed", None), said(3, "failed", 1)], [3], True),  # no time: it could still be the newest
    ([OWNER, said(5, "failed", 3, owner=True), said(2, "processed", 1)], [5], False),  # the latest record rules
    ([OWNER, said(5, "failed", 0, owner=True, recorded=1)], [5], False),
])
def test_which_rows_of_a_reference_count(events, ids, held):
    rows, is_held = counted(events)
    assert ([r["id"] for r in rows], is_held) == (ids, held)
