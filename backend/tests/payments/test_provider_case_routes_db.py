"""9159's three routes over HTTP on PostgreSQL: each one's good path, a refused report and a refused answer leave the
passkey approval unspent, and the second administrator is not the reporter. Synthetic data."""

import pytest

from tests.integration import requires_db
from tests.payments.test_second_person_db import (  # noqa: F401 (fixtures)
    ANSWER,
    OWN_CHECK,
    PAPER,
    REASON,
    REPORT,
    WHERE,
    WON,
    Paid,
    Person,
    api,
    people,
    rows,
    twice,
)
from tests.stepup.test_mfa_api import consumed

pytestmark = [requires_db, pytest.mark.usefixtures("accounting_active")]
CASES, GRANT = "/api/v1/admin/payments/provider-cases", "x-step-up-grant"


def case(who: Person, ref: str):
    return who.b.get(f"{CASES}/{ref}", headers=who.h)


def send_report(who: Person, ref: str, fingerprint: str):
    body = {"statement": WON, "fingerprint": fingerprint, "reason": REASON, "evidence_ref": WHERE,
            "evidence_sha256": PAPER, "money_moved": False}
    named = {k: v for k, v in body.items() if k != "evidence_sha256"} | {"evidence": twice(PAPER)}
    grant = who.approve(REPORT, f"provider-case:{ref}", named)
    return who.b.post(f"{CASES}/{ref}/reports", json=body, headers={**who.h, GRANT: grant}), grant


def send_answer(who: Person, report_id: str):
    body = {"answer": "confirmed", "reason": REASON, "own_check": OWN_CHECK, "evidence_sha256": PAPER,
            "money_moved": False}
    named = {k: v for k, v in body.items() if k != "evidence_sha256"} | {"evidence": twice(PAPER)}
    grant = who.approve(ANSWER, f"provider-case-report:{report_id}", named)
    return who.b.post(f"{CASES}/reports/{report_id}/answer", json=body, headers={**who.h, GRANT: grant}), grant


def test_the_three_routes_report_and_confirm_a_case(people):
    first, second = people
    d = Paid()

    seen = case(first, d.ref)
    assert seen.status_code == 200, seen.text
    fingerprint = seen.json()["fingerprint"]

    reported, grant = send_report(first, d.ref, fingerprint)
    assert reported.status_code == 200, reported.text
    report_id = reported.json()["report_id"]
    assert consumed(grant) and rows("provider_case_reports", "dispute_ref = %s", (d.ref,)) == 1

    own, grant = send_answer(first, report_id)
    assert own.status_code == 409 and own.json()["code"] == "own_report", own.text
    assert not consumed(grant) and rows("provider_case_answers", "report_id = %s", (report_id,)) == 0

    answered, grant = send_answer(second, report_id)
    assert answered.status_code == 200, answered.text
    assert "accounting" in answered.json()
    assert consumed(grant) and rows("provider_case_answers", "report_id = %s", (report_id,)) == 1

    after = case(second, d.ref)
    assert after.status_code == 200 and report_id in after.text and PAPER not in after.text, after.text


def test_a_refused_report_leaves_the_approval_unspent(people):
    first, _ = people
    d = Paid()
    refused, grant = send_report(first, d.ref, "0" * 64)  # approved as sent, but the case never looked like this
    assert refused.status_code == 409 and refused.json()["code"] == "case_changed", refused.text
    assert not consumed(grant) and rows("provider_case_reports", "dispute_ref = %s", (d.ref,)) == 0


def test_a_write_without_a_passkey_approval_is_refused(people):
    first, second = people
    d = Paid()
    body = {"statement": WON, "fingerprint": case(first, d.ref).json()["fingerprint"], "reason": REASON,
            "evidence_ref": WHERE, "evidence_sha256": PAPER, "money_moved": False}
    refused = first.b.post(f"{CASES}/{d.ref}/reports", json=body, headers=first.h)
    assert refused.status_code == 403 and refused.json()["reason"] == "step_up_required", refused.text
    assert rows("provider_case_reports", "dispute_ref = %s", (d.ref,)) == 0

    reported, _ = send_report(first, d.ref, body["fingerprint"])
    report_id = reported.json()["report_id"]
    answered = second.b.post(f"{CASES}/reports/{report_id}/answer", headers=second.h, json={
        "answer": "confirmed", "reason": REASON, "own_check": OWN_CHECK, "evidence_sha256": PAPER, "money_moved": False})
    assert answered.status_code == 403 and answered.json()["reason"] == "step_up_required", answered.text
    assert rows("provider_case_answers", "report_id = %s", (report_id,)) == 0
