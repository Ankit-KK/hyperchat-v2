"""0123 without a database: which routes and files reach the functions that write a guarded table, and that the product knows
nothing of the tests' stand-in. The database side is test_payout_safeguards_db.py."""

import inspect
import re
from pathlib import Path

import pytest

from app.main import create_app
from app.payments import verify
from tests.legal.test_legal_routes import _flat
from tests.payments import safeguard_standin
from tests.payments.test_payout_safeguards_db import GUARDED, REACH
from tests.payments.test_verify_head_deltas_units import at, found

ROOT = Path(__file__).resolve().parents[3]
HEAD = "0123"
ROUTES = {
    ("POST", "/api/v1/admin/payouts/batches/{batch_id}/manifest"): {"ledger_payout_manifest_build"},
    ("POST", "/api/v1/admin/payouts/batches/{batch_id}/export"): {"ledger_payout_export_batch"},
    ("POST", "/api/v1/admin/agency-invoices/{invoice_id}/payment"): {"agency_invoice_payment_record"},
    ("POST", "/api/v1/admin/agency-invoices/{invoice_id}/payment/correct"): {"agency_invoice_payment_correct"},
}
FILES = {"backend/app/payments/payouts_routes.py": {"ledger_payout_manifest_build", "ledger_payout_export_batch"},
         "backend/app/routers/agency_invoices.py": {"agency_invoice_payment_record", "agency_invoice_payment_correct"}}


def _named(text: str) -> set[str]:
    return {fn for fn in REACH if re.search(rf"\b{fn}\b", text)}


def _texts(*tops: str) -> dict[str, str]:
    return {p.relative_to(ROOT).as_posix(): p.read_text(encoding="utf-8", errors="replace")
            for top in tops for p in (ROOT / top).rglob("*") if p.is_file() and p.suffix != ".pyc"}


def test_every_route_and_file_that_reaches_a_guarded_table_is_known():
    """A new route, program, unit or script that calls one of these functions fails here until it is listed."""
    texts = _texts("backend/app", "backend/scripts", "deploy")
    assert len(texts) > 150
    pins = {"backend/app/payments/verify.py", "backend/app/backup/protected_objects.json"}  # name them, call nothing
    assert {p: _named(t) for p, t in texts.items() if _named(t) and p not in pins} == FILES
    routes = {(m, r.path): _named(inspect.getsource(r.endpoint)) for r in _flat(create_app().routes)
              for m in getattr(r, "methods", None) or () if m != "HEAD"}
    assert len(routes) > 100
    assert {k: v for k, v in routes.items() if v} == ROUTES
    for table in GUARDED:  # nothing outside the migrations inserts into one itself
        assert [p for p, t in texts.items() if re.search(rf"insert\s+into\s+(public\.)?{table}\b", t, re.I)] == [], table


def test_nothing_the_product_ships_knows_the_stand_in_or_changes_a_list():
    """The migration that brings a safeguard, or asks for one more, changes a list and adds itself here."""
    texts = _texts("backend/app", "database", "deploy")
    for word in (safeguard_standin.MARK, "safeguard_standin", "safeguards_present"):
        assert [p for p, t in texts.items() if word in t] == [], word
    renewed = {safeguard_standin.PAYOUT: {"database/migrations/versions/9158_payment_safeguard_list_entry.py",
                                          "database/tests/test_admin_session_functions.py"},
               safeguard_standin.AGENCY: {"database/migrations/versions/0133_agency_verification_binding.py",
                                         "database/migrations/versions/0137_administrator_sessions.py",
                                         "database/migrations/versions/0138_agency_payment_safeguards.py",
                                         "database/migrations/versions/9158_payment_safeguard_list_entry.py",
                                         "database/tests/test_admin_session_functions.py"}}
    for fn, by in renewed.items():
        assert {p for p, t in texts.items() if fn in t} == by | {
            "backend/app/payments/verify.py", "backend/app/backup/protected_objects.json",
            "database/migrations/versions/0123_ledger_held_funds.py", "database/tests/test_migrations.py"}


@pytest.mark.parametrize("function", ["payout_safeguards_missing", "agency_payment_safeguards_missing",
                                      "payout_safeguard_guard", "agency_payment_safeguard_guard"])
def test_the_verifier_reports_a_changed_text(function):
    cat = at(HEAD)
    (row,) = [r for r in cat["functions"] if r["name"] == function]
    row["src"] = "0" * 32
    assert found(cat, HEAD) == ["body_drift"]


@pytest.mark.parametrize("table", sorted(GUARDED))
def test_the_verifier_reports_a_missing_and_a_disabled_guard(table):
    name = f"{table}_safeguard"
    cat = at(HEAD)
    (row,) = [t for t in cat["triggers"] if t["name"] == name]
    row["enabled"] = "D"
    assert len(found(cat, HEAD)) == 1
    cat = at(HEAD)
    cat["triggers"] = [t for t in cat["triggers"] if t["name"] != name]
    assert len(found(cat, HEAD)) == 1
    assert found(at(HEAD), HEAD) == [] and (table, name) in verify.HEAD_DELTAS[HEAD]["triggers"]


AGENCY_TABLES = {"agency_finance_switches", "agency_invoice_payments", "agency_invoice_payment_voids"}


@pytest.mark.parametrize("table", sorted(AGENCY_TABLES))
def test_the_verifier_compares_every_trigger_of_the_agency_payment_tables(table):
    assert verify.PINNED_TRIGGER_ONLY == AGENCY_TABLES
    names = [t["name"] for t in at(HEAD)["triggers"] if t["rel"] == table]
    assert {f"{table}_append_only", f"{table}_append_only_truncate"} < set(names)
    for name in names:  # removed, or disabled
        cat = at(HEAD)
        (row,) = [t for t in cat["triggers"] if t["name"] == name]
        row["enabled"] = "D"
        assert found(cat, HEAD) == ["trigger_binding:enabled"], name
        cat["triggers"].remove(row)
        assert found(cat, HEAD) == ["trigger_binding:missing"], name
    cat = at(HEAD)
    extra = {**cat["triggers"][0], "rel": table, "name": f"{table}_zz"}
    cat["triggers"].append(extra)
    assert found(cat, HEAD) == ["unexpected_trigger"]
    before = at("0122")  # the tables exist before 0123 and are out of scope there
    before["triggers"].append(extra)
    assert found(before, "0122") == []
