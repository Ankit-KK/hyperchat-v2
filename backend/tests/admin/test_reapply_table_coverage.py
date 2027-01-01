"""Security audit run-5 (4.1) / run-6 (5.2): every admin action that removes an authority or an eligibility has a row
in the mandatory post-restore re-apply table (docs/backup-recovery.md), because a whole-database restore puts it back
silently. Every mutating /api/v1/admin route must be classified here: a new route fails CI until someone decides
whether it removes something and, if it does, adds its row to the table."""

from pathlib import Path

import pytest

DOC = Path(__file__).resolve().parents[3] / "docs" / "backup-recovery.md"

# (method, path) -> the table text that re-applies it, or None with the reason it removes nothing a restore undoes.
REMOVES = {
    ("PATCH", "/api/v1/admin/users/{user_id}"): "for **any** user",
    ("PUT", "/api/v1/admin/users/{user_id}/email"): "D11 email recoveries",
    ("POST", "/api/v1/admin/users/{user_id}/sessions/revoke"): "| Sessions |",
    ("POST", "/api/v1/admin/creators/{streamer_id}/owner/transfer"): "Owner transfers",
    ("POST", "/api/v1/admin/creators/{streamer_id}/suspend"): "Creator suspensions",
    ("PUT", "/api/v1/admin/creators/{streamer_id}/soundboard"): "Custom Soundboard eligibility revocations",
    ("POST", "/api/v1/admin/invites/{invite_id}/revoke"): "Invite revocations",
    ("POST", "/api/v1/admin/partner-keys/{key_id}/revoke"): "Partner-key revocations",
    ("POST", "/api/v1/admin/creators/{streamer_id}/kyc/restrictions"): "The KYC witness catches only restrictions",
    ("POST", "/api/v1/admin/creators/{streamer_id}/kyc/grace/revoke"): "The KYC witness catches only restrictions, grace",
    ("POST", "/api/v1/admin/agency-affiliations/{affiliation_id}/resolve"): "Agency affiliation refusals",
    ("POST", "/api/v1/admin/agency-affiliations/{affiliation_id}/terminate"): "Agency partnership terminations",
    ("POST", "/api/v1/admin/agency-termination-requests/{request_id}/approve"): "Agency partnership terminations",  # 0120
    ("POST", "/api/v1/admin/agencies/{agency_id}/close"): "Agency closures",
    ("POST", "/api/v1/admin/agencies/{agency_id}/suspend"): "Agency suspensions",  # 0080
    ("POST", "/api/v1/admin/agencies/{agency_id}/classification"): "Agency classifications",  # 0108
    ("POST", "/api/v1/admin/creators/classification"): "Creator classifications",  # 0110
    # 0074: a restore makes an invalidated invoice approved again and a raised threshold lower again
    ("POST", "/api/v1/admin/agency-invoices/{invoice_id}/decision"): "Agency invoice invalidations and threshold raises",
    ("POST", "/api/v1/admin/agencies/{agency_id}/invoice-thresholds"): "Agency invoice invalidations and threshold raises",
    # 0090: a restore reopens a rejected payout batch and un-voids its instructions
    ("POST", "/api/v1/admin/payouts/batches/{batch_id}/reject"): "Payout batch rejections",
    # 0094: settlement evidence is added, not removed; a restore loses the imports after its point (re-import the files)
    ("POST", "/api/v1/admin/ledger/settlements/import"): "Settlement imports",
    # 0124: re-entered after a restore, corrections too
    ("POST", "/api/v1/admin/ledger/settlements/receipts"): "Settlement receipts",
    ("POST", "/api/v1/admin/ledger/settlements/transfers"): "Settlement transfers",  # 0124: the same
    # 0150: a restore loses a reserve step or an adjustment after its point, and the confirmation is due after each one
    ("POST", "/api/v1/admin/ledger/creators/{streamer_id}/reserves"): "Creator reserves",
    ("POST", "/api/v1/admin/ledger/creators/{streamer_id}/adjustments"): "Creator adjustments",
    ("POST", "/api/v1/admin/payouts/restore-confirmation"): "Payout confirmation after a restore",
    # 0097: a restore forgets an export, which would let the same batch be exported (and paid from) twice
    ("POST", "/api/v1/admin/payouts/batches/{batch_id}/export"): "Payout exports",
    # 0067: a restore loses a fee change, and later donations would be posted at the earlier fee
    ("POST", "/api/v1/admin/ledger/creators/{streamer_id}/fee-rates"): "Creator platform-fee changes",
    # 0104: a restore makes a revoked agency verification current again
    ("POST", "/api/v1/admin/agencies/{agency_id}/verification"): "Agency verification revocations",
    ("POST", "/api/v1/admin/agency-invoices/{invoice_id}/payment/void"): "Agency payment voids",
    ("POST", "/api/v1/admin/agency-invoices/{invoice_id}/payment/correct"): "Agency payment corrections",
    # a payment lost in a restore is not neutral: the invoice reads approved again and could be paid twice
    ("POST", "/api/v1/admin/agency-invoices/{invoice_id}/payment"): "Agency payment records",
    ("POST", "/api/v1/admin/payments/lost-reversals/{donation_id}"): "payment_reversal_recorded",
    # 0156: a restore can switch a provider's settlement sync back on after the owner switched it off
    ("POST", "/api/v1/admin/ledger/settlements/sync/switch"): "Settlement sync switch-offs",
}
GRANTS_OR_NEUTRAL = {
    # 0113: after a restore a lost release means the commission is held again (the safe side): repeat it
    ("POST", "/api/v1/admin/agencies/{agency_id}/held-commission/release"): "lifts a hold (no money moves)",
    # 0151: reports are information only; a restore loses versions made after it (ask again, the owner corrects again)
    ("POST", "/api/v1/admin/reports"): "stores a report of past figures",
    ("POST", "/api/v1/admin/reports/{report_id}/correct"): "stores a corrected version; removes no authority",
    # 0099: records a read-only sync request; a restore loses only the request (the unit syncs again on schedule)
    ("POST", "/api/v1/admin/ledger/settlements/sync"): "requests a read-only settlement sync",
    ("POST", "/api/v1/admin/creators"): "creates a creator",
    ("POST", "/api/v1/admin/creators/{streamer_id}/owner"): "assigns an owner to an unclaimed creator",
    ("POST", "/api/v1/admin/creators/{streamer_id}/activate"): "grants",
    ("POST", "/api/v1/admin/creators/{streamer_id}/reactivate"): "grants",
    ("POST", "/api/v1/admin/agencies/{agency_id}/reinstate"): "grants (0080: refused while a for-cause hold is open)",
    # 0120: a refusal changes no partnership; a restore reopens the request and an administrator decides again
    ("POST", "/api/v1/admin/agency-termination-requests/{request_id}/refuse"): "decides a request; changes no partnership",
    ("POST", "/api/v1/admin/applications/{signup_id}/approve"): "creates a creator",
    ("POST", "/api/v1/admin/applications/{signup_id}/reject"): "an application holds no authority",
    ("POST", "/api/v1/admin/applications/{signup_id}/reopen"): "an application holds no authority",
    ("POST", "/api/v1/admin/applications/{signup_id}/notes"): "notes only",
    ("POST", "/api/v1/admin/applications/{signup_id}/invite"): "grants (an invite)",
    ("POST", "/api/v1/admin/payments/captured-without-donation/{payment_id}/resolve"): "payment reconciliation",
    ("POST", "/api/v1/admin/payments/refund-queue/{payment_id}/confirm"): "payment reconciliation (records a refund; never moves money)",
    ("POST", "/api/v1/admin/partner-keys"): "grants (a key)",
    ("POST", "/api/v1/admin/users/{user_id}/kyc/payout-hold/clear"): "lifts a hold",
    ("POST", "/api/v1/admin/agency-applications/{application_id}/approve"): "creates an agency",
    ("POST", "/api/v1/admin/payments/provider-cases/{dispute_ref}/reports"): "9159: what a dispute meant; no authority changes",
    ("POST", "/api/v1/admin/payments/provider-cases/reports/{report_id}/answer"): "9159: the second person's answer; likewise",
    ("POST", "/api/v1/admin/agency-applications/{application_id}/reject"): "an application holds no authority",
    ("POST", "/api/v1/admin/agency-affiliations/{affiliation_id}/commission-rates"): "sets a future rate (never edits one; no money moves)",
    ("POST", "/api/v1/admin/agencies/{agency_id}/owner-invite"): "grants (an invite)",
    ("POST", "/api/v1/admin/kyc/identity-matches/{case_id}/resolve"): "records the owner's decision only (0082: no account changes)",
    ("POST", "/api/v1/admin/agency-affiliations/{affiliation_id}/activate"): "grants (an activation; a refused activation writes nothing "
                                                                             "to re-apply)",
    ("POST", "/api/v1/admin/users/{user_id}/kyc/refresh"):"reconciles with Didit; the KYC witness covers its result",
    # 0090 (shadow payouts): a restore loses an approval or a manifest, which only fails closed (approve again)
    ("POST", "/api/v1/admin/payouts/batches/{batch_id}/approve"): "grants (an approval)",
    ("POST", "/api/v1/admin/payouts/batches/{batch_id}/manifest"): "records a shadow manifest (no money moves)",
}


@pytest.fixture
def admin_routes(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_DB_ENABLED", "false")
    monkeypatch.setenv("HYPERCHAT_APP_ENV", "test")
    from app.core.config import get_settings

    get_settings.cache_clear()
    from app.main import create_app

    paths = create_app().openapi()["paths"]  # every route the app serves (none of the admin ones is hidden)
    routes = {(m.upper(), path) for path, ops in paths.items() if path.startswith("/api/v1/admin")
              for m in ops if m.upper() in {"POST", "PUT", "PATCH", "DELETE"}}
    get_settings.cache_clear()
    return routes


def test_every_mutating_admin_route_is_classified(admin_routes):
    unclassified = admin_routes - REMOVES.keys() - GRANTS_OR_NEUTRAL.keys()
    assert not unclassified, f"classify these in REMOVES (with a re-apply table row) or GRANTS_OR_NEUTRAL: {unclassified}"
    assert not (REMOVES.keys() | GRANTS_OR_NEUTRAL.keys()) - admin_routes  # no stale entries either


def test_every_removing_admin_action_has_a_reapply_row():
    section = DOC.read_text(encoding="utf-8").split("### After every whole-database restore", 1)[1]
    section = section.split("**Step-up state.**", 1)[0]
    for route, needle in REMOVES.items():
        assert needle in section, (route, needle)
