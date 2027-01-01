"""Action-bound step-up authorization in the API (S2, docs/admin-stepup.md "S2: API integration").

A sensitive admin route names its canonical action (ROUTES below) and computes its target and EXACT parameters from
the path and the validated body. The administrator and session come only from the authenticated request
(CurrentUser), never from the client. The browser obtains a grant for precisely that (action, target, params) through
/api/v1/auth/mfa/assertion/* and sends it back in the X-Step-Up-Grant header; the repository then consumes it with
public.stepup_consume() INSIDE the transaction that performs the operation, on the database role that performs it.
If the grant is refused the transaction rolls back; if the operation itself is refused (a stale compare-and-set, a
claimed creator), the consumption rolls back with it, so a grant is spent only by the operation it approved.

Enforcement (stepup_enforcement):
  * 'draft' (now): a route without a grant still works (existing admins are not locked out before enrolling); a
    route WITH a grant consumes it and fails closed when it is invalid.
  * 'active' (after S3 is approved and the operator activates it): a sensitive route without a grant answers
    403 step_up_required with the exact action, target and params to approve.
S3 (migration 0027): the database guards each anchor write itself, whatever the caller. It derives the target and
the parameters FROM THE ROW BEING WRITTEN and claims the consumed grant whose hash matches; so the parameters bound
here are exactly what the database will see, normalized as stored (canonical UUIDs, the service's normalization):
the table in docs/admin-stepup.md ("S3"). A grant bound to anything else is consumed, never claimed, and the write
is refused (in draft too), so the grant is not spent.
"""

import uuid
from dataclasses import dataclass

from fastapi import Depends, Request

from app.auth.dependencies import CurrentUser, require_admin
from app.auth.service import AuthError
from app.stepup.canonical import ACTIONS, CanonicalError, canonical_json, sha256_hex
from app.stepup.grants import Grant, StepUpRefused, StepUpRequired

GRANT_HEADER = "x-step-up-grant"

# Route -> canonical action. Every action of app.stepup.canonical with purpose "action" is either bound here or
# listed in UNBOUND with the reason (tests/stepup/test_actions.py keeps the two in step).
ROUTES = {
    ("POST", "/api/v1/admin/creators/{streamer_id}/activate"): "creator.activate",
    ("POST", "/api/v1/admin/creators/{streamer_id}/reactivate"): "creator.reactivate",
    ("POST", "/api/v1/admin/creators"): "creator.create",
    ("POST", "/api/v1/admin/creators/{streamer_id}/owner"): "creator.owner.assign",
    ("POST", "/api/v1/admin/creators/{streamer_id}/owner/transfer"): "creator.owner.transfer",
    ("POST", "/api/v1/admin/applications/{signup_id}/approve"): "application.approve",
    ("POST", "/api/v1/admin/applications/{signup_id}/invite"): "application.invite",
    ("POST", "/api/v1/auth/invites"): "admin.invite",  # only when role = admin; other invites are ordinary
    ("PATCH", "/api/v1/admin/users/{user_id}"): "admin.user.change",
    ("PUT", "/api/v1/admin/users/{user_id}/email"): "admin.user.email",
    ("POST", "/api/v1/admin/partner-keys"): "partner_key.create",
    ("PUT", "/api/v1/admin/creators/{streamer_id}/soundboard"): "creator.soundboard",
    ("POST", "/api/v1/admin/applications/{signup_id}/reopen"): "application.reopen",
    ("POST", "/api/v1/admin/users/{user_id}/kyc/payout-hold/clear"): "kyc.payout_hold.clear",  # 0041
    ("POST", "/api/v1/admin/agency-applications/{application_id}/approve"): "agency.application.approve",
    ("POST", "/api/v1/admin/agencies/{agency_id}/owner-invite"): "agency.owner.invite",
    ("POST", "/api/v1/admin/agency-affiliations/{affiliation_id}/resolve"): "agency.affiliation.clear",  # clear only
    ("POST", "/api/v1/admin/agency-affiliations/{affiliation_id}/commission-rates"): "agency.commission.set",
    ("POST", "/api/v1/admin/agency-affiliations/{affiliation_id}/terminate"): "agency.affiliation.terminate",
    ("POST", "/api/v1/admin/agencies/{agency_id}/close"): "agency.close",
    ("POST", "/api/v1/admin/agencies/{agency_id}/suspend"): "agency.suspend",  # 0080
    ("POST", "/api/v1/admin/agencies/{agency_id}/reinstate"): "agency.reinstate",  # 0080
    ("POST", "/api/v1/admin/agencies/{agency_id}/classification"): "agency.classify",  # 0108
    ("POST", "/api/v1/admin/creators/classification"): "creator.classify",  # 0110
    ("POST", "/api/v1/admin/agencies/{agency_id}/held-commission/release"): "agency.commission.release",  # 0113
    ("POST", "/api/v1/admin/agency-termination-requests/{request_id}/approve"): "agency.affiliation.terminate",  # 0120
    ("POST", "/api/v1/admin/agency-termination-requests/{request_id}/refuse"): "agency.termination_request.refuse",  # 0120
    ("POST", "/api/v1/admin/kyc/identity-matches/{case_id}/resolve"): "kyc.identity_match.resolve",  # 0082
    ("POST", "/api/v1/admin/ledger/settlements/import"): "ledger.settlement.import",  # 0094
    ("POST", "/api/v1/admin/ledger/settlements/receipts"): "ledger.settlement.receipt",  # 0124
    ("POST", "/api/v1/admin/ledger/settlements/transfers"): "ledger.settlement.transfer",  # 0124, closed (P-14)
    ("POST", "/api/v1/admin/ledger/settlements/sync"): "ledger.settlement.sync",  # 0099
    ("POST", "/api/v1/admin/ledger/creators/{streamer_id}/reserves"): "ledger.creator.reserve",  # 0150
    ("POST", "/api/v1/admin/ledger/creators/{streamer_id}/adjustments"): "ledger.creator.adjustment",  # 0150
    ("POST", "/api/v1/admin/payouts/restore-confirmation"): "ledger.payout.restore_confirm",  # 0150
    ("POST", "/api/v1/admin/ledger/settlements/sync/switch"): "ledger.settlement.sync.switch",  # 0156, owner only
    ("POST", "/api/v1/admin/ledger/creators/{streamer_id}/fee-rates"): "creator.fee_rate.set",  # 0067
    ("POST", "/api/v1/admin/agencies/{agency_id}/invoice-thresholds"): "agency.invoice_threshold.set",  # 0074
    ("POST", "/api/v1/admin/agency-invoices/{invoice_id}/decision"): "agency.invoice.decide",  # 0074
    ("POST", "/api/v1/admin/payouts/batches/{batch_id}/approve"): "payout.batch.approve",  # 0090, shadow
    ("POST", "/api/v1/admin/payouts/batches/{batch_id}/reject"): "payout.batch.reject",
    ("POST", "/api/v1/admin/payouts/batches/{batch_id}/manifest"): "payout.manifest.export",
    ("POST", "/api/v1/admin/reports/{report_id}/correct"): "report.correct",  # 0151
    ("POST", "/api/v1/admin/payouts/batches/{batch_id}/export"): "payout.batch.export",  # 0097, export only
    ("POST", "/api/v1/admin/agencies/{agency_id}/verification"): "agency.verification.record",  # 0104
    ("POST", "/api/v1/admin/agency-affiliations/{affiliation_id}/activate"): "agency.affiliation.activate",  # 0104
    ("POST", "/api/v1/admin/agency-invoices/{invoice_id}/payment"): "agency.invoice.pay",  # 0106
    ("POST", "/api/v1/admin/agency-invoices/{invoice_id}/payment/void"): "agency.invoice.payment.void",  # 0106
    ("POST", "/api/v1/admin/agency-invoices/{invoice_id}/payment/correct"): "agency.invoice.payment.correct",  # 0106
    ("POST", "/api/v1/admin/applications/{signup_id}/reject"): "application.reject",  # 0136, in draft too
    ("POST", "/api/v1/admin/agency-applications/{application_id}/reject"): "agency.application.reject",  # 0136, same
    ("PUT", "/api/v1/dashboard/streamers/{streamer}/name"): "creator.rename",  # 0136, same; only for an administrator
    ("POST", "/api/v1/admin/payments/refund-queue/{payment_id}/confirm"): "payment.refund.confirm",  # 0134
    ("POST", "/api/v1/admin/payments/captured-without-donation/{payment_id}/resolve"): "payment.capture.resolve",  # 0134
    ("POST", "/api/v1/admin/payments/lost-reversals/{donation_id}"): "payment.reversal.record",  # 0157
    ("POST", "/api/v1/admin/payments/provider-cases/{dispute_ref}/reports"): "provider.case.report",  # 9159
    ("POST", "/api/v1/admin/payments/provider-cases/reports/{report_id}/answer"): "provider.case.answer",
}
UNBOUND = {"mfa.credential.revoke": "passkeys are revoked by the operator only (S1); no API route revokes one yet"}


@dataclass(frozen=True)
class StepUp:
    """The step-up context of one sensitive request: who (from the session), which action, the presented grant."""
    action: str
    user_id: str
    session_id: str
    presented: str | None
    enforcement: str

    def bind(self, target: str, params: dict) -> Grant | None:
        """The grant to consume with this operation, or None (draft mode, no grant presented)."""
        if self.presented is None:
            if self.enforcement == "active":
                raise StepUpRequired(self.action, target, params)
            return None
        try:
            grant_id = str(uuid.UUID(self.presented))
            params_hash = sha256_hex(canonical_json(params))
        except (ValueError, CanonicalError):
            raise StepUpRefused("malformed") from None
        return Grant(grant_id, self.user_id, self.session_id, self.action, target, params_hash)

    def require(self, target: str, params: dict) -> Grant:
        """bind() for an action that needs its passkey while enforcement is draft too."""
        grant = self.bind(target, params)
        if grant is None:
            raise StepUpRequired(self.action, target, params)
        return grant


def signable(value: str, field: str) -> str:
    """A text a passkey approval can carry: refused here, before anybody is asked to approve it."""
    try:
        canonical_json(value)
    except CanonicalError:
        raise AuthError(400, f"{field} must not contain control characters", f"bad_{field}") from None
    return value


def uid(value: str | None) -> str | None:
    """A UUID as the database renders it (lowercase, hyphenated); None for anything else (the operation refuses it)."""
    try:
        return str(uuid.UUID(value))
    except (TypeError, ValueError, AttributeError):
        return None


def step_up(action: str):
    """FastAPI dependency for a sensitive route: require_admin, then the step-up context for `action`."""
    if ACTIONS.get(action) != "action":
        raise ValueError(f"not an action: {action}")

    async def dependency(request: Request, current: CurrentUser = Depends(require_admin)) -> StepUp:
        return await step_up_of(request, current, action)
    return dependency


async def step_up_of(request: Request, current: CurrentUser, action: str) -> StepUp:
    """The context for a route that others than administrators use too (the caller has checked who this is)."""
    state = await request.app.state.auth.repo.stepup_enforcement()
    return StepUp(action, current.user.id, current.session.id, request.headers.get(GRANT_HEADER), state)
