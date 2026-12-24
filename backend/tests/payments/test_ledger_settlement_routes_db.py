"""Ledger item 5 (migration 0094) over HTTP: the real API, cookies, CSRF and Origin, the real step-up verifier with a
software passkey, and PostgreSQL. The report is the raw request body; the SHA-256 is computed by the server; a dry run
writes nothing and needs no grant; an import needs a grant even in draft and an already-stored file spends none; a bank
receipt has NO write route (the owner records it with psql); the admins read receipts and reconciliations."""

import hashlib
import json
import logging
import uuid

import psycopg
import pytest

from app.core.logging import JsonFormatter
from app.ledger import hold_history
from tests.integration import (DOMAIN, HOLD_HISTORY_ALERT, ORIGIN, hold_history_alerts, hold_history_refuses, new_browser,
                               requires_db, signed_in, wipe_alerts)
from tests.payments.test_accounting_db import _creator
from tests.payments.test_ledger_settlement_db import (  # noqa: F401 (_clean: the autouse fixture)
    ACTION,
    _clean,
    _counts,
    _count,
    _inr_donation,
    _receipt_call,
)
from tests.stepup.test_mfa_api import admin_browser, api, ceremony, consumed, enroll  # noqa: F401 (api: the fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
BASE = "/api/v1/admin/ledger/settlements"
HEADER = ("entity_id,type,debit,credit,amount,currency,fee,tax,settlement_id,settlement_utr,payment_id,settled_at\n")


def _csv(pid: str, amount: int = 10000, settlement: str = "setl_TESTroute1") -> bytes:
    """One payment line; its entity id IS the payment id (pay_...); no fee, so credit = amount; settled long ago."""
    return (HEADER + f"{pid},payment,0,{amount},{amount},INR,0,0,{settlement},UTRTESTROUTE,,1796000000\n").encode()


def _url(*, dry_run: bool = False, expected: str | None = None, name: str = "TEST-ONLY-recon.csv",
         provider: str = "razorpay", unit: str = "minor") -> str:
    url = f"{BASE}/import?provider={provider}&amount_unit={unit}&filename={name}"
    return url + ("&dry_run=true" if dry_run else "") + (f"&expected_sha256={expected}" if expected else "")


def _post(b, headers, body: bytes, url: str, grant: str | None = None):
    h = {**headers, "content-type": "text/csv", **({"x-step-up-grant": grant} if grant else {})}
    return b.post(url, headers=h, content=body)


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


def test_a_real_grant_imports_the_file_once_and_a_stored_file_spends_no_grant(api, caplog):
    caplog.set_level(logging.INFO, "hyperchat.security")
    pid, body = _donation_and_csv()
    sha = hashlib.sha256(body).hexdigest()
    b, headers = admin_browser(api, "stl-import")
    auth = enroll(api, b, headers, "stl-import" + DOMAIN)
    params = {"provider": "razorpay", "rows": "1", "sha256": sha}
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
    b, headers = admin_browser(api, "stl-custody")
    auth = enroll(api, b, headers, "stl-custody" + DOMAIN)
    other = "0" * 64
    r = _post(b, headers, body, _url(expected=other), grant=str(uuid.uuid4()))  # refused before any grant is read
    assert r.status_code == 409 and r.json()["code"] == "sha256_mismatch" and _counts() == (0, 0, 0, 0)
    params = {"provider": "razorpay", "rows": "1", "sha256": sha}
    grant = ceremony(b, headers, auth, ACTION, f"settlement-file:{sha}", params)["grant_id"]
    assert _post(b, headers, body, _url(), grant=grant).status_code == 200
    changed = _csv(pid, amount=9999)  # the same line (same settlement and entity), another amount
    sha2 = hashlib.sha256(changed).hexdigest()
    grant2 = ceremony(b, headers, auth, ACTION, f"settlement-file:{sha2}",
                      {"provider": "razorpay", "rows": "1", "sha256": sha2})["grant_id"]
    r = _post(b, headers, changed, _url(), grant=grant2)
    assert r.status_code == 409 and r.json()["code"] == "conflict" and not consumed(grant2)
    assert _counts() == (1, 1, 1, 1)


def test_a_bank_receipt_has_no_route_the_owner_records_it_and_the_admins_read_it_beside_the_reconciliation(api):
    pid, body = _donation_and_csv()
    sha = hashlib.sha256(body).hexdigest()
    b, headers = admin_browser(api, "stl-receipt")
    auth = enroll(api, b, headers, "stl-receipt" + DOMAIN)
    imp = ceremony(b, headers, auth, ACTION, f"settlement-file:{sha}", {"provider": "razorpay", "rows": "1", "sha256": sha})
    assert _post(b, headers, body, _url(), grant=imp["grant_id"]).status_code == 200
    for method in ("post", "put", "patch", "delete"):  # no app route writes a receipt
        assert getattr(b, method)(f"{BASE}/receipts", headers=headers).status_code in (404, 405), method
    got = _receipt_call(settlement_ref="setl_TESTroute1", reference="UTRROUTE1", amount=10000, last4="4321",
                        note="from the bank statement")  # the owner, through psql
    assert got["result"] == "recorded"
    receipts = b.get(f"{BASE}/receipts").json()["receipts"]
    assert [(x["reference"], x["amount_minor"], x["current"], x["source"], x["bank_last4"]) for x in receipts] == [
        ("UTRROUTE1", 10000, True, "owner_entry", "4321")]
    reconciled = b.get(f"{BASE}/reconciliations?provider=razorpay").json()["reconciliations"]
    assert [(x["stage"], x["class"], x["provider_net_minor"], x["receipt_total_minor"], x["diff_minor"])
            for x in reconciled if x["receipt_id"] is None] == [("bank_credit", "matched", 10000, 10000, 0)]
    assert b.get(f"{BASE}/reconciliations?open_only=true").json() == {"reconciliations": []}


def _approved_import(api, name: str):
    """(post it, its grant): a file an administrator approved with the passkey."""
    _, body = _donation_and_csv()
    sha = hashlib.sha256(body).hexdigest()
    b, headers = admin_browser(api, name)
    auth = enroll(api, b, headers, name + DOMAIN)
    grant = ceremony(b, headers, auth, ACTION, f"settlement-file:{sha}",
                     {"provider": "razorpay", "rows": "1", "sha256": sha})["grant_id"]
    return lambda: _post(b, headers, body, _url(), grant=grant), grant


def test_an_import_whose_hold_history_is_not_recorded_stores_nothing_and_alerts(api):
    """0145: the commit is refused; the alert comes from a new transaction; the same file and grant work afterwards."""
    post, grant = _approved_import(api, "stl-history")
    wipe_alerts()
    try:
        with hold_history_refuses():
            for _ in range(2):  # the second one within the hour adds no alert
                with pytest.raises(psycopg.Error) as refused:
                    post()
                assert refused.value.sqlstate == hold_history.NOT_RECORDED
                assert _counts() == (0, 0, 0, 0) and not consumed(grant)
                assert hold_history_alerts() == [HOLD_HISTORY_ALERT]
        r = post()
        assert r.status_code == 200 and r.json()["result"] == "imported" and _counts() == (1, 1, 1, 1)
    finally:
        wipe_alerts()


def test_an_import_still_fails_when_its_alert_cannot_be_written_and_another_error_writes_none(api, monkeypatch, caplog):
    post, grant = _approved_import(api, "stl-history2")
    wipe_alerts()
    with monkeypatch.context() as m, hold_history_refuses(), pytest.raises(psycopg.Error) as refused:
        m.setattr(hold_history, "ALERT", "SELECT 1/0")
        post()
    assert refused.value.sqlstate == hold_history.NOT_RECORDED and _counts() == (0, 0, 0, 0) and not consumed(grant)
    lines = [r.reason for r in caplog.records if r.getMessage() == "hold history alert not written"]
    assert lines == ["22012"] and hold_history_alerts() == []
    monkeypatch.setattr(hold_history, "NOT_RECORDED", "HH000")  # as any other database error
    with hold_history_refuses(), pytest.raises(psycopg.Error):
        post()
    assert hold_history_alerts() == [] and _counts() == (0, 0, 0, 0)
