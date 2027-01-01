"""No database needed: every admin route that changes something has its place in the audit history (18.11), and the
methods that change accounts write the record of migration 0114. A new route fails here until someone decides."""

import ast
import importlib.util
from pathlib import Path

from app.admin import audit_log
from app.stepup import canonical
from tests.admin.test_reapply_table_coverage import admin_routes  # noqa: F401 - fixture

APP = Path(__file__).resolve().parents[2] / "app"
ROUTE = "/api/v1/admin"
# route -> the repository method that writes the 0114 record in the change's own transaction
RECORDED = {
    ("PATCH", "/users/{user_id}"): "_update_user",
    ("PUT", "/users/{user_id}/email"): "change_email",
    ("POST", "/users/{user_id}/sessions/revoke"): "revoke_sessions",
    ("POST", "/invites/{invite_id}/revoke"): "revoke_invite",
    ("POST", "/creators"): "create_creator",
    ("POST", "/creators/{streamer_id}/owner"): "assign_owner",
    ("POST", "/creators/{streamer_id}/owner/transfer"): "transfer_owner",
    ("PUT", "/creators/{streamer_id}/soundboard"): "set_soundboard_eligibility",
    ("POST", "/partner-keys"): "create_key",
    ("POST", "/partner-keys/{key_id}/revoke"): "revoke_key",
}
# route -> the older history table that records it and that the list shows
OLDER = {
    ("POST", "/creators/{streamer_id}/activate"): "creator_status_events",
    ("POST", "/creators/{streamer_id}/suspend"): "creator_status_events",
    ("POST", "/creators/{streamer_id}/reactivate"): "creator_status_events",
    ("POST", "/creators/{streamer_id}/kyc/restrictions"): "kyc_enforcement_events",
    ("POST", "/creators/{streamer_id}/kyc/grace/revoke"): "kyc_enforcement_events",
    ("POST", "/users/{user_id}/kyc/payout-hold/clear"): "kyc_payout_holds",
    ("POST", "/users/{user_id}/kyc/refresh"): "kyc_events",
    ("POST", "/applications/{signup_id}/approve"): "application_events",
    ("POST", "/applications/{signup_id}/reject"): "application_events",
    ("POST", "/applications/{signup_id}/reopen"): "application_events",
    ("POST", "/applications/{signup_id}/notes"): "application_events",
    ("POST", "/applications/{signup_id}/invite"): "application_events",
    ("POST", "/agency-applications/{application_id}/approve"): "agency_application_events",
    ("POST", "/agency-applications/{application_id}/reject"): "agency_application_events",
    ("POST", "/agency-affiliations/{affiliation_id}/resolve"): "agency_affiliation_events",
    ("POST", "/agency-affiliations/{affiliation_id}/activate"): "agency_affiliation_events",
    ("POST", "/agency-affiliations/{affiliation_id}/terminate"): "agency_affiliation_events",
    ("POST", "/agency-affiliations/{affiliation_id}/commission-rates"): "agency_commission_rates",
    ("POST", "/agencies/{agency_id}/owner-invite"): "agency_owner_invites",
    ("POST", "/agencies/{agency_id}/close"): "agency_status_events",
    ("POST", "/agencies/{agency_id}/suspend"): "agency_status_events",
    ("POST", "/agencies/{agency_id}/reinstate"): "agency_status_events",
    ("POST", "/agencies/{agency_id}/invoice-thresholds"): "agency_invoice_thresholds",
    ("POST", "/agencies/{agency_id}/verification"): "agency_payee_verifications",
    ("POST", "/agency-termination-requests/{request_id}/approve"): "agency_termination_requests",  # 0120
    ("POST", "/agency-termination-requests/{request_id}/refuse"): "agency_termination_requests",  # 0120
    ("POST", "/agencies/{agency_id}/classification"): "agency_classification_events",
    ("POST", "/agencies/{agency_id}/held-commission/release"): "agency_commission_hold_lifts",
    ("POST", "/creators/classification"): "creator_classification_events",
    ("POST", "/agency-invoices/{invoice_id}/decision"): "agency_invoice_events",
    ("POST", "/agency-invoices/{invoice_id}/payment"): "agency_invoice_events",
    ("POST", "/agency-invoices/{invoice_id}/payment/correct"): "agency_invoice_events",
    ("POST", "/agency-invoices/{invoice_id}/payment/void"): "agency_invoice_events",
    ("POST", "/payments/captured-without-donation/{payment_id}/resolve"): "system_alerts",
    ("POST", "/payments/lost-reversals/{donation_id}"): "payment_owner_reversal_records",
    ("POST", "/payments/provider-cases/{dispute_ref}/reports"): "provider_case_reports",  # 9159
    ("POST", "/payments/provider-cases/reports/{report_id}/answer"): "provider_case_answers",
    # closed tables: only that it happened
    ("POST", "/payments/refund-queue/{payment_id}/confirm"): "admin_closed_history",
    ("POST", "/ledger/settlements/import"): "admin_closed_history",
    ("POST", "/ledger/settlements/receipts"): "admin_closed_history",
    ("POST", "/ledger/creators/{streamer_id}/fee-rates"): "admin_closed_history",
    ("POST", "/ledger/settlements/sync"): "admin_closed_history",
    ("POST", "/ledger/creators/{streamer_id}/reserves"): "admin_closed_history",
    ("POST", "/ledger/creators/{streamer_id}/adjustments"): "admin_closed_history",
    ("POST", "/payouts/restore-confirmation"): "admin_closed_history",
    ("POST", "/ledger/settlements/sync/switch"): "admin_closed_history",  # 0156
    ("POST", "/kyc/identity-matches/{case_id}/resolve"): "admin_closed_history",
}
# 0151: reports are stored in report_versions with who asked, who corrected and why; the admin list reads only what
# hyperchat_app may select, and that table is closed to it. The reports list (report_admin_list) is their history.
UNLISTED = {
    ("POST", "/reports"): "report_versions records the administrator and the time; read through report_admin_list",
    ("POST", "/reports/{report_id}/correct"): "a corrected version records the owner, grant and reason; same list",
}
# Q-44: the payout steps stay out until the owner has a sign-in of their own
LEFT_OUT = {("POST", f"/payouts/batches/{{batch_id}}/{step}") for step in ("approve", "reject", "manifest", "export")}
# 0124: closed (gate P-14). The database refuses every transfer, so there is nothing to show; what opens it adds its place
LEFT_OUT |= {("POST", "/ledger/settlements/transfers")}


def test_every_changing_admin_route_has_its_place_in_the_history(admin_routes):  # noqa: F811
    placed = RECORDED.keys() | OLDER.keys() | LEFT_OUT | UNLISTED.keys()
    assert admin_routes == {(method, ROUTE + path) for method, path in placed}
    assert len(placed) == len(RECORDED) + len(OLDER) + len(LEFT_OUT) + len(UNLISTED)
    for table in set(OLDER.values()):
        assert f"FROM public.{table}" in audit_log._EVENTS, table


def test_the_methods_behind_the_account_routes_write_the_record():
    writers = set()
    for path in (APP / "admin" / "repository.py", APP / "partners" / "repository.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.AsyncFunctionDef) and any(
                    isinstance(n, ast.Call) and getattr(n.func, "id", None) == "record" for n in ast.walk(node)):
                writers.add(node.name)
    assert writers == set(RECORDED.values())


def test_the_passkey_actions_the_record_accepts_exist():
    path = APP.parents[1] / "database" / "migrations" / "versions" / "0114_admin_account_history.py"
    spec = importlib.util.spec_from_file_location("_m0114", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    needed = {stepup for _, stepup, _ in module.CHANGES.values() if stepup}
    assert needed and needed <= canonical.ACTIONS.keys()
