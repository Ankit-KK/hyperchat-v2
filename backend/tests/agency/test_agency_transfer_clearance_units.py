"""The owner's clearance before an agency transfer, without a database: the passkey actions, their routes, and that a
payment, a correction and a report sign the transfer's day, its time (or null) and its documents."""

import asyncio
import inspect
import re
import uuid
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.agency.clearance_ends import ends_watch
from app.alerts import DB_ONLY_KINDS, KINDS
from app.routers import agency_invoices as routes
from app.routers import agency_transfers as transfers
from app.stepup import canonical
from app.stepup.actions import ROUTES

ADMIN = "/api/v1/admin"
NEW = {("POST", f"{ADMIN}/agency-invoices/{{invoice_id}}/clearance"): "agency.invoice.clear",
       ("POST", f"{ADMIN}/agency-invoices/{{invoice_id}}/clearance/release"): "agency.invoice.clearance.release",
       ("POST", f"{ADMIN}/agency-invoices/{{invoice_id}}/transfer-report"): "agency.transfer.report",
       ("POST", f"{ADMIN}/agency-transfer-exceptions/{{exception_id}}/resolution"): "agency.transfer.exception.resolve"}
A, B = ({"kind": k, "sha256": c * 64, "name": f"{c}.pdf"} for k, c in (("bank_receipt", "b"), ("bank_receipt", "a")))
DAY, TIME = date(2026, 12, 30), 1798599960  # a whole minute


def payment(**over) -> dict:
    return {"paid_on": DAY, "transferred_at": TIME, "method": "bank_transfer", "reference": "UTR0001",
            "documents": [A, B], **over}


@pytest.mark.parametrize("route, action", NEW.items())
def test_each_new_route_has_its_own_passkey_action(route, action):
    assert canonical.ACTIONS.get(action) == "action" and ROUTES.get(route) == action


def test_a_payment_needs_evidence_and_says_when_there_is_no_time():
    assert routes.PaymentIn(**payment()) and routes.PaymentIn(**payment(transferred_at=None))
    without_time = payment()
    del without_time["transferred_at"]
    for bad in (without_time, payment(documents=[]), payment(documents=[A] * 21), payment(transferred_at=TIME + 1),
                payment(documents=[{**A, "sha256": "x"}])):
        with pytest.raises(ValidationError):
            routes.PaymentIn(**bad)


def test_the_signed_payment_names_day_time_and_documents():
    signed = routes.payment_params(routes.PaymentIn(**payment()))
    assert signed == {"method": "bank_transfer", "reference": "UTR0001", "paid_on": "2026-12-30", "transferred_at": TIME,
                      "documents": [{"kind": "bank_receipt", "sha256": "a" * 64},
                                    {"kind": "bank_receipt", "sha256": "b" * 64}]}  # sorted; the file name is not signed
    assert signed == routes.payment_params(routes.PaymentIn(**payment(documents=[B, A])))
    no_time = routes.payment_params(routes.PaymentIn(**payment(transferred_at=None)))
    assert no_time["transferred_at"] is None and '"transferred_at":null' in canonical.canonical_json(no_time)
    changed = (payment(paid_on=date(2026, 12, 29)), payment(transferred_at=TIME + 60), payment(transferred_at=None),
               payment(documents=[A]), payment(documents=[A, {**B, "sha256": "c" * 64}]))
    texts = {canonical.canonical_json(routes.payment_params(routes.PaymentIn(**p))) for p in (payment(), *changed)}
    assert len(texts) == 6


def test_a_correction_signs_the_same_and_the_record_it_corrects():
    corrected = str(uuid.uuid4())
    body = routes.CorrectionIn(**payment(), corrects_payment_id=corrected, correction_reason="typed twice")
    assert routes.payment_params(body) == {**routes.payment_params(routes.PaymentIn(**payment())), "corrects": corrected}


def test_the_hourly_job_only_calls_the_database_and_outlives_an_error():
    """What ends a clearance is the database's; a failed run leaves nothing open and is tried again."""
    stop, asked = asyncio.Event(), []

    class Connection:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        def cursor(self):
            return self

        async def execute(self, sql):
            asked.append(sql)
            if len(asked) == 1:
                raise OSError("the database is down")
            stop.set()
    asyncio.run(asyncio.wait_for(ends_watch(Connection, stop, every_seconds=0), timeout=5))
    assert asked == ["SELECT public.agency_clearance_ends_note()"] * 2


def test_a_report_and_a_decision_never_ask_whether_payments_are_open():
    """Closed means that no money may leave, not that a transfer stays unwritten."""
    for route in (transfers.report_transfer, transfers.resolve_transfer_exception, transfers.list_transfer_exceptions):
        assert "_payments_enabled" not in inspect.getsource(route)
    assert "_payments_enabled(request)" in inspect.getsource(transfers.clear_transfer)


def test_every_alert_of_the_migration_is_known_and_only_the_database_writes_it():
    (path,) = (Path(__file__).resolve().parents[3] / "database/migrations/versions").glob("*_agency_transfer_clearance.py")
    lines = [n for n in path.read_text(encoding="utf-8").splitlines() if n.endswith("# app.alerts.DB_ONLY_KINDS")]
    kinds = set(re.findall(r'"(\w+)"', "".join(lines)))
    assert kinds == {"agency_payment_recorded", "agency_payment_voided", "agency_transfer_exception"}
    assert kinds <= set(DB_ONLY_KINDS) <= set(KINDS)


def test_a_report_names_another_by_its_random_key_never_by_a_number():
    """After a restore a counted number could belong to another report."""
    whole = {**payment(), "currency": "INR", "amount_minor": 3000, "reason": "typed twice"}
    del whole["method"]
    key = str(uuid.uuid4())
    assert str(transfers.ReportIn.model_validate({**whole, "corrects": key}).corrects) == key
    for bad in (1, "1", "x"):
        with pytest.raises(ValidationError):
            transfers.ReportIn.model_validate({**whole, "corrects": bad})


def test_every_refusal_of_the_new_functions_has_a_message():
    (path,) = (Path(__file__).resolve().parents[3] / "database/migrations/versions").glob("*_agency_transfer_clearance.py")
    text = path.read_text(encoding="utf-8")
    answered = set(re.findall(r"'result', '([a-z_]+)'|_says\(\"'([a-z_]+)'", text))
    answered = {a or b for a, b in answered} - {"cleared", "reported", "resolved", "ok"}
    assert len(answered) > 10  # the scan really found them
    answered |= {"already_cleared", "clearance_changed", "clearance_expired", "transfer_reported",
                 "reference_conflict", "not_owner", "owner_unset", "owner_inactive",  # composed, or the owner step's
                 "agency_suspended", "for_cause_hold", "agency_closed", "agency_unverified", "country_not_enabled",
                 "currency_not_enabled", "negative_balance"}
    assert answered <= set(transfers._REFUSALS), answered - set(transfers._REFUSALS)
    assert {"clearance_open", "transfer_reported", "reference_conflict"} <= set(routes._DECIDE_REFUSALS)


@pytest.mark.parametrize("found, shown, more", ((0, 0, False), (1000, 1000, False), (1001, 1000, True)))
def test_the_list_of_exceptions_says_when_it_was_cut(monkeypatch, found, shown, more):
    """The function answers one row more than the page is given."""
    rows = [{"id": str(n)} for n in range(found)]

    async def stand_in(*_):
        return rows

    monkeypatch.setattr(transfers, "_exceptions", stand_in)
    assert asyncio.run(transfers.list_transfer_exceptions(None, None)) == {"exceptions": rows[:shown], "more": more}
