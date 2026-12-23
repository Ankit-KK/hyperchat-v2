"""Ledger item 5 (migration 0094) over HTTP: the real API, cookies, CSRF and Origin, the real step-up verifier with a
software passkey, and PostgreSQL. The report is the raw request body; the SHA-256 is computed by the server; a dry run
writes nothing and needs no grant; an import and a bank receipt need the recorded owner's grant even in draft (9018) and
an already-stored file spends none; the admins read receipts and reconciliations."""

import hashlib
import json
import logging
import uuid
from datetime import date

import pytest

from app.core.logging import JsonFormatter
from tests.integration import DOMAIN, ORIGIN, fixture_db, new_browser, requires_db, signed_in
from tests.payments.test_accounting_db import _creator
from tests.payments.test_ledger_settlement_db import (  # noqa: F401 (_clean: the autouse fixture)
    ACTION,
    FILE_ALONE,
    _clean,
    _counts,
    _count,
    _document,
    _inr_donation,
)
from tests.payments.test_ledger_payout_db import record_owner
from tests.stepup.test_mfa_api import admin_browser, api, ceremony, consumed, enroll  # noqa: F401 (api: the fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
BASE = "/api/v1/admin/ledger/settlements"
HEADER = ("entity_id,type,debit,credit,amount,currency,fee,tax,settlement_id,settlement_utr,payment_id,settled_at\n")


def _csv(pid: str, amount: int = 10000, settlement: str = "setl_TESTroute1") -> bytes:
    """One payment line; its entity id IS the payment id (pay_...); no fee, so credit = amount; settled long ago."""
    # on_hold is optional in a file, but without it no line is ready (0122: unknown is not "no")
    return (HEADER.replace("\n", ",on_hold\n")
            + f"{pid},payment,0,{amount},{amount},INR,0,0,{settlement},UTRTESTROUTE,,1796000000,false\n").encode()


def _url(*, dry_run: bool = False, expected: str | None = None, name: str = "TEST-ONLY-recon.csv",
         provider: str = "razorpay", unit: str = "minor") -> str:
    url = f"{BASE}/import?provider={provider}&amount_unit={unit}&filename={name}"
    return url + ("&dry_run=true" if dry_run else "") + (f"&expected_sha256={expected}" if expected else "")


def _post(b, headers, body: bytes, url: str, grant: str | None = None):
    h = {**headers, "content-type": "text/csv", **({"x-step-up-grant": grant} if grant else {})}
    return b.post(url, headers=h, content=body)


def _owner(api, name: str):  # noqa: F811
    """(browser, headers, authenticator) of an enrolled administrator who is now the recorded owner."""
    b, headers = admin_browser(api, name)
    auth = enroll(api, b, headers, name + DOMAIN)
    with fixture_db() as conn:
        record_owner(conn.execute("SELECT id::text FROM public.users WHERE email = %s", (name + DOMAIN,)).fetchone()[0])
    return b, headers, auth


def _donation_and_csv(amount: int = 10000):
    sid = _creator()
    did, pid = _inr_donation(sid)
    return pid, _csv(pid, amount)


def test_only_a_signed_in_admin_reaches_the_import_and_the_lists(api):
    anonymous = new_browser(api)
    assert anonymous.post(_url(dry_run=True), headers=ORIGIN, content=b"x").status_code == 401
    for path in ("batches", "receipts", "reconciliations"):
        assert anonymous.get(f"{BASE}/{path}").status_code == 401
    user = new_browser(api)
    uh = signed_in(user, "stl-user" + DOMAIN, role="user")
    assert user.post(_url(dry_run=True), headers=uh, content=b"x").status_code == 403
    for path in ("batches", "receipts", "reconciliations"):
        assert user.get(f"{BASE}/{path}").status_code == 403
    b, headers = admin_browser(api, "stl-list")
    assert b.get(f"{BASE}/batches").json() == {"batches": []}
    assert b.get(f"{BASE}/receipts").json() == {"receipts": []}
    assert b.get(f"{BASE}/reconciliations").json() == {"reconciliations": []}
    assert b.post(_url(dry_run=True), headers=ORIGIN, content=b"x").status_code == 403  # no CSRF token


@FILE_ALONE
def test_a_dry_run_classifies_writes_nothing_and_needs_no_grant(api):
    pid, body = _donation_and_csv()
    b, headers = admin_browser(api, "stl-dry")
    r = _post(b, headers, body, _url(dry_run=True))
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["result"] == "preview" and out["writes"] is False and out["classes"] == {"exact": 1}
    assert out["sha256"] == hashlib.sha256(body).hexdigest() and out["mapping"] == "provisional"
    assert (out["format_version"], out["amount_unit"], out["rows"]) == ("razorpay-recon-1", "minor", 1)
    assert _counts() == (0, 0, 0, 0)


@pytest.mark.parametrize("body, code", [
    (b"", "empty"),
    (b"entity_id,type\npay_x,payment\n", "missing_column"),
    (HEADER.encode() + b"pay_x,voucher,0,100,100,INR,0,0,setl_1,,,\n", "unknown_type"),
    (HEADER.encode() + b"pay_x,payment,0,10.5,10.5,INR,0,0,setl_1,,,\n", "bad_row"),  # a decimal in minor units
    (HEADER.encode() + b"pay_x,payment,0,99,100,INR,0,0,setl_1,,,\n", "bad_row"),  # credit is not amount - fee - tax
    (b"\xff\xfe\x00bad", "bad_encoding"),
])
def test_a_file_that_is_not_a_valid_report_is_refused_without_echoing_its_values(api, body, code):
    b, headers = admin_browser(api, "stl-bad")
    r = _post(b, headers, body, _url(dry_run=True))
    assert r.status_code == 422 and r.json()["code"] == code, r.text
    assert "10.5" not in r.text and "voucher" not in r.text and _counts() == (0, 0, 0, 0)


def test_size_name_provider_and_unit_are_checked_before_anything_else(api):
    b, headers = admin_browser(api, "stl-limits")
    assert _post(b, headers, b"a" * (10 * 1024 * 1024 + 1), _url(dry_run=True)).status_code == 413
    assert _post(b, headers, b"x", _url(dry_run=True, name="..%2Fevil.csv")).status_code == 400
    assert _post(b, headers, b"x", f"{BASE}/import?provider=paypal&amount_unit=minor&filename=a.csv").status_code == 422
    assert _post(b, headers, b"x", f"{BASE}/import?provider=razorpay&filename=a.csv").status_code == 422  # unit is required
    assert _post(b, headers, b"x", _url(dry_run=True, expected="nothex")).status_code == 400


def test_an_import_needs_a_grant_even_in_draft_and_a_forged_grant_is_refused(api):
    _, body = _donation_and_csv()
    b, headers = admin_browser(api, "stl-nogrant")
    r = _post(b, headers, body, _url())
    assert r.status_code == 403 and r.json()["reason"] == "step_up_required"
    r = _post(b, headers, body, _url(), grant=str(uuid.uuid4()))
    assert (r.status_code, r.json()["reason"], r.json()["detail"]) == (403, "step_up_refused", "not_found")
    assert _counts() == (0, 0, 0, 0)


@FILE_ALONE
def test_a_real_grant_imports_the_file_once_and_a_stored_file_spends_no_grant(api, caplog):
    caplog.set_level(logging.INFO, "hyperchat.security")
    pid, body = _donation_and_csv()
    sha = hashlib.sha256(body).hexdigest()
    b, headers, auth = _owner(api, "stl-import")
    params = {"provider": "razorpay", "rows": "1", "sha256": sha, "amount_unit": "minor"}
    wrong = ceremony(b, headers, auth, ACTION, f"settlement-file:{sha}", {**params, "rows": "2"})["grant_id"]
    r = _post(b, headers, body, _url(), grant=wrong)  # a grant for another row count is not this file's grant
    assert (r.status_code, r.json()["reason"], r.json()["detail"]) == (403, "step_up_refused", "mismatch")
    assert _counts() == (0, 0, 0, 0) and not consumed(wrong)
    good = ceremony(b, headers, auth, ACTION, f"settlement-file:{sha}", params)["grant_id"]
    r = _post(b, headers, body, _url(expected=sha), grant=good)  # the custody name equals the computed hash
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["result"] == "imported" and out["lines_new"] == 1 and out["classes"] == {"exact": 1}
    assert out["mapping"] == "provisional" and consumed(good) and _counts() == (1, 1, 1, 1)
    listed = b.get(f"{BASE}/batches").json()["batches"]
    assert [(f["sha256"], f["source"], f["provider"], f["label"], f["mapping"], f["rows"]) for f in listed] == [
        (sha, "file", "razorpay", "TEST-ONLY-recon.csv", "provisional", 1)]
    assert "o_id" not in listed[0] and listed[0]["id"] > 0
    open_rows = b.get(f"{BASE}/reconciliations?open_only=true").json()["reconciliations"]
    assert [(r["provider"], r["stage"], r["class"], r["basis"]) for r in open_rows] == [
        ("razorpay", "bank_credit", "late", "line_sum")]  # the line settled long ago and no bank receipt exists yet
    again = ceremony(b, headers, auth, ACTION, f"settlement-file:{sha}", params)["grant_id"]
    r = _post(b, headers, body, _url(), grant=again)  # the same bytes: answered without spending the grant
    assert r.status_code == 200 and r.json()["result"] == "already_imported" and not consumed(again)
    assert _counts() == (1, 1, 1, 1)
    [line] = [json.loads(JsonFormatter().format(r)) for r in caplog.records
              if r.getMessage() == "ledger_settlement_imported"]  # docs/backup-recovery.md reads these
    assert (line["provider"], line["sha256"], line["rows"], line["batch_id"]) == ("razorpay", sha, 1, listed[0]["id"])


def test_the_custody_name_must_equal_the_computed_hash_and_a_conflicting_file_spends_no_grant(api):
    pid, body = _donation_and_csv()
    sha = hashlib.sha256(body).hexdigest()
    b, headers, auth = _owner(api, "stl-custody")
    other = "0" * 64
    r = _post(b, headers, body, _url(expected=other), grant=str(uuid.uuid4()))  # refused before any grant is read
    assert r.status_code == 409 and r.json()["code"] == "sha256_mismatch" and _counts() == (0, 0, 0, 0)
    params = {"provider": "razorpay", "rows": "1", "sha256": sha, "amount_unit": "minor"}
    grant = ceremony(b, headers, auth, ACTION, f"settlement-file:{sha}", params)["grant_id"]
    assert _post(b, headers, body, _url(), grant=grant).status_code == 200
    changed = _csv(pid, amount=9999)  # the same line (same settlement and entity), another amount
    sha2 = hashlib.sha256(changed).hexdigest()
    grant2 = ceremony(b, headers, auth, ACTION, f"settlement-file:{sha2}",
                      {**params, "sha256": sha2})["grant_id"]
    r = _post(b, headers, changed, _url(), grant=grant2)
    assert r.status_code == 409 and r.json()["code"] == "conflict" and not consumed(grant2)
    assert _counts() == (1, 1, 1, 1)


def test_another_administrators_passkey_imports_nothing_and_stays_unspent(api):
    _, body = _donation_and_csv()
    sha = hashlib.sha256(body).hexdigest()
    b, headers = admin_browser(api, "stl-notowner")
    auth = enroll(api, b, headers, "stl-notowner" + DOMAIN)
    params = {"provider": "razorpay", "rows": "1", "sha256": sha, "amount_unit": "minor"}
    grant = ceremony(b, headers, auth, ACTION, f"settlement-file:{sha}", params)["grant_id"]
    r = _post(b, headers, body, _url(), grant=grant)  # as V2 ships: no owner account is recorded
    assert (r.status_code, r.json()["code"]) == (409, "owner_unset")
    _owner(api, "stl-theowner")
    r = _post(b, headers, body, _url(), grant=grant)
    assert (r.status_code, r.json()["code"]) == (403, "not_owner")
    assert not consumed(grant) and _counts() == (0, 0, 0, 0)


def _receipt(**kw) -> dict:
    return {"provider": "razorpay", "stage": "bank_credit", "settlement_ref": "setl_TESTroute1", "reference": "UTR/ROUTE-1",
            "currency": "INR", "amount_minor": 10000, "received_on": date.today().isoformat(), "bank_last4": "4321",
            "note": "from the bank statement", "supersedes": None, "documents": [_document()], **kw}


def _record(b, headers, auth, body: dict):
    """The app's two steps: refused with the exact action to approve, then the same request with that grant."""
    r = b.post(f"{BASE}/receipts", headers=headers, json=body)
    assert r.status_code == 403 and r.json()["reason"] == "step_up_required", r.text
    want = r.json()["step_up"]
    assert want["action"] == "ledger.settlement.receipt" and want["params"]["amount_minor"] == body["amount_minor"]
    grant = ceremony(b, headers, auth, want["action"], want["target"], want["params"])["grant_id"]
    return b.post(f"{BASE}/receipts", headers={**headers, "x-step-up-grant": grant}, json=body), grant


def test_the_owner_records_corrects_and_withdraws_a_bank_receipt_with_a_passkey(api, caplog):
    caplog.set_level(logging.INFO, "hyperchat.security")
    pid, body = _donation_and_csv()
    sha = hashlib.sha256(body).hexdigest()
    b, headers, auth = _owner(api, "stl-receipt")
    imp = ceremony(b, headers, auth, ACTION, f"settlement-file:{sha}",
                   {"provider": "razorpay", "rows": "1", "sha256": sha, "amount_unit": "minor"})
    assert _post(b, headers, body, _url(), grant=imp["grant_id"]).status_code == 200
    r, grant = _record(b, headers, auth, _receipt(amount_minor=9000))
    assert r.status_code == 201 and r.json()["result"] == "recorded" and consumed(grant), r.text
    wrong = r.json()["receipt_id"]
    r, grant = _record(b, headers, auth, _receipt(reference="utr/route-1"))
    assert (r.status_code, r.json()["code"]) == (409, "duplicate_reference") and not consumed(grant)
    r, _ = _record(b, headers, auth, _receipt(supersedes=wrong))
    assert r.status_code == 201, r.text
    right = r.json()["receipt_id"]
    r, grant = _record(b, headers, auth, _receipt(supersedes=wrong))
    assert (r.status_code, r.json()["code"]) == (409, "already_superseded") and not consumed(grant)
    receipts = b.get(f"{BASE}/receipts").json()["receipts"]
    assert [(x["id"], x["reference"], x["amount_minor"], x["current"], x["source"], x["bank_last4"], len(x["documents"]))
            for x in receipts] == [(right, "UTR/ROUTE-1", 10000, True, "owner_passkey", "4321", 1),
                                   (wrong, "UTR/ROUTE-1", 9000, False, "owner_passkey", "4321", 1)]
    reconciled = b.get(f"{BASE}/reconciliations?provider=razorpay").json()["reconciliations"]
    assert [(x["stage"], x["class"], x["provider_net_minor"], x["receipt_total_minor"], x["diff_minor"])
            for x in reconciled if x["receipt_id"] is None] == [("bank_credit", "matched", 10000, 10000, 0)]
    assert b.get(f"{BASE}/reconciliations?open_only=true").json() == {"reconciliations": []}
    r, _ = _record(b, headers, auth, _receipt(amount_minor=0, reference=None, documents=[], supersedes=right))
    assert r.status_code == 201, r.text
    assert [x["current"] for x in b.get(f"{BASE}/receipts").json()["receipts"]] == [False, False, False]
    lines = [json.loads(JsonFormatter().format(r)) for r in caplog.records
             if r.getMessage() == "ledger_settlement_receipt_recorded"]
    assert [x["provider"] for x in lines] == ["razorpay"] * 3


def test_every_transfer_is_refused_before_a_passkey_is_asked_for_and_an_unknown_value_must_be_said(api):
    b, headers, _ = _owner(api, "stl-transfer")
    assert b.get(f"{BASE}/transfers").json() == {"transfers": []}
    body = {"source_currency": "USD", "sent_minor": 100, "received_inr_paise": None, "rate": None, "reference": None,
            "sent_on": None, "received_on": None, "note": None, "supersedes": None, "deductions": [], "retentions": [],
            "payouts": [{"payout_ref": "po_TESTnone", "covered_minor": 100}], "documents": [_document()]}
    for url in (f"{BASE}/transfers", f"{BASE}/transfers?dry_run=true"):
        r = b.post(url, headers=headers, json=body)
        assert (r.status_code, r.json()["code"]) == (409, "payout_not_final"), r.text
    for key in body:  # nothing has a default
        r = b.post(f"{BASE}/transfers", headers=headers, json={k: v for k, v in body.items() if k != key})
        assert r.status_code == 422, key
    for bad in ({"rate": 83.12}, {"sent_minor": "100"}, {"actor_user_id": "x"},
                {"retentions": [{"currency": "USD", "amount_minor": 1, "classification": "fee"}]}):
        assert b.post(f"{BASE}/transfers", headers=headers, json={**body, **bad}).status_code == 422, bad
    user = new_browser(api)
    uh = signed_in(user, "stl-tuser" + DOMAIN, role="user")
    assert user.get(f"{BASE}/transfers").status_code == 403
    assert user.post(f"{BASE}/transfers", headers=uh, json=body).status_code == 403
    assert _count("ledger_settlement_transfers") == 0


def test_a_receipt_from_another_administrator_or_for_stripe_control_is_refused_and_spends_nothing(api):
    _owner(api, "stl-rowner")
    b, headers = admin_browser(api, "stl-rother")
    auth = enroll(api, b, headers, "stl-rother" + DOMAIN)
    r, grant = _record(b, headers, auth, _receipt())
    assert (r.status_code, r.json()["code"]) == (403, "not_owner") and not consumed(grant)
    r, grant = _record(b, headers, auth, _receipt(provider="stripe", stage="hyperchat_control"))
    assert (r.status_code, r.json()["code"]) == (409, "arrangement_not_approved") and not consumed(grant)
    assert _count("ledger_settlement_receipts") == 0


@pytest.mark.parametrize("changed, status", [
    ({"reference": None}, 400), ({"documents": []}, 400), ({"amount_minor": 0}, 400), ({"amount_minor": "10000"}, 422),
    ({"amount_minor": -1}, 422), ({"amount_minor": 1.5}, 422), ({"received_on": None}, 422), ({"currency": None}, 422),
    ({"note": "two\nlines"}, 422), ({"actor_user_id": "x"}, 422), ({"documents": [_document(name="a/b.pdf")]}, 422),
])
def test_a_receipt_with_a_missing_or_malformed_value_is_refused_never_completed(api, changed, status):
    b, headers = admin_browser(api, "stl-rbad")
    assert b.post(f"{BASE}/receipts", headers=headers, json=_receipt(**changed)).status_code == status
    assert b.post(f"{BASE}/receipts", headers=ORIGIN, json=_receipt()).status_code == 403  # no CSRF token
    assert _count("ledger_settlement_receipts") == 0
