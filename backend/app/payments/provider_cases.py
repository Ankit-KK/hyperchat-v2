"""9159: two administrators say what a Razorpay dispute "closed" without an outcome meant. The database decides everything
(provider_case_report, provider_case_answer); this module joins an answer to the accounting and has the routes: the read,
the report and the answer, each write with a passkey in every enforcement mode. No route calls a provider.
"""

import hashlib
import uuid
from typing import Literal

import psycopg
from fastapi import APIRouter, Depends, Path, Request
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from app.auth.dependencies import CurrentUser, client_ip, require_admin
from app.auth.service import AuthError
from app.security.audit import security_event
from app.stepup.actions import StepUp, step_up
from app.stepup.grants import Grant, consume

router = APIRouter(prefix="/payments/provider-cases")  # under app.routers.admin

REFUSALS = {  # the two functions' results
    "bad_request": (400, "The request is malformed"),
    "not_found": (404, "Case not found"),
    "not_authorized": (403, "Your session has ended: sign in and approve this again"),
    "step_up_required": (403, "Approve this action with your passkey"),
    "case_settled": (409, "Two administrators have settled this case already"),
    "case_not_clear": (409, "This case takes no report: nothing about it is open, or its messages are not clear"),
    "case_changed": (409, "The case has changed since it was read or reported"),
    "currency_differs": (409, "The dispute is not in the donation's currency"),
    "deduction_unclear": (409, "The deduction does not fit this statement"),
    "won_after_lost": (409, "A confirmed loss cannot be turned into a win"),
    "already_answered": (409, "This report has been answered"),
    "replaced": (409, "A newer report replaced this one"),
    "own_check_missing": (409, "Say where you checked this yourself"),
    "other_file": (409, "Your file is not the file that was reported. The case stays open."),
    "sentence_differs": (409, "Your sentence about the money differs from the report's"),
    "own_report": (409, "A second administrator has to answer this report"),
    "same_person": (409, "A second person has to answer this report"),
    "no_person_entry": (409, "Both accounts need an entry in the list of persons from the report on"),
    "busy": (409, "Somebody else is working on this: try again"),
}

REPORT_ACTION, ANSWER_ACTION = "provider.case.report", "provider.case.answer"


class Refused(Exception):
    """A result of the database's function other than success: nothing was written and the passkey is not spent."""


def evidence_param(sha256: str | None) -> str | None:
    """How an approval names the file: the hash of its hash, so the file's own hash stands in no challenge."""
    return None if sha256 is None else hashlib.sha256(sha256.encode()).hexdigest()


async def report(repo, grant: Grant, dispute_ref: str, statement: str, fingerprint: str, reason: str, evidence_ref: str,
                 evidence_sha256: str, money_moved: bool) -> dict:
    """The first person's report. Every result but "reported" rolls back: not_authorized comes after the approval has
    been claimed, and the passkey would be spent for nothing."""
    async with repo._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await consume(cur, grant)
        await cur.execute("SELECT public.provider_case_report(%s, %s, %s, %s, %s, %s, %s) AS r",
                          (dispute_ref, statement, fingerprint, reason, evidence_ref, evidence_sha256, money_moved))
        result = (await cur.fetchone())["r"]
        if result["result"] != "reported":
            raise Refused(result["result"])
        return result


async def answer(repo, grant: Grant, report_id: str, verdict: str, reason: str, own_check: str,
                 evidence_sha256: str | None, money_moved: bool) -> dict:
    """The second person's answer and, for a confirmation, its accounting, in one transaction: a deduction that cannot be
    settled confirms nothing (never _settle_safely). Accounting that is off or frozen is no failure: no payout runs then."""
    async with repo._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await consume(cur, grant)
        await cur.execute("SELECT public.provider_case_answer(%s, %s, %s, %s, %s, %s) AS r",
                          (report_id, verdict, reason, own_check, evidence_sha256, money_moved))
        result = (await cur.fetchone())["r"]
        if result["result"] != "answered":
            raise Refused(result["result"])  # rolls back
        if verdict == "confirmed":
            result["accounting"] = await repo._settle_accounting(cur, result["donation_id"])
        return result


def _raise(code: str):
    status, message = REFUSALS[code]
    raise AuthError(status, message, code, code=code) from None


DISPUTE_REF = Path(max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
SHA256 = r"^[0-9a-f]{64}$"


class ReportIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    statement: Literal["dispute_won", "dispute_lost_in_full"]
    fingerprint: StrictStr = Field(pattern=SHA256)
    reason: StrictStr = Field(min_length=20, max_length=500)
    evidence_ref: StrictStr = Field(min_length=3, max_length=200)
    evidence_sha256: StrictStr = Field(pattern=SHA256)
    money_moved: StrictBool


class AnswerIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer: Literal["confirmed", "rejected"]
    reason: StrictStr = Field(min_length=20, max_length=500)
    own_check: StrictStr = Field(min_length=3, max_length=200)
    evidence_sha256: StrictStr | None = Field(default=None, pattern=SHA256)  # a rejection may come without the file
    money_moved: StrictBool


@router.get("/{dispute_ref}")
async def read_provider_case(request: Request, dispute_ref: str = DISPUTE_REF,
                             current: CurrentUser = Depends(require_admin)) -> dict:
    """The case, its reports and their answers. Never the hash of a file."""
    async with request.app.state.payments.repo._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT public.provider_case_read(%s, %s) AS r", (current.user.id, dispute_ref))
        result = (await cur.fetchone())["r"]
    if result["result"] != "found":
        _raise(result["result"])
    return result


@router.post("/{dispute_ref}/reports")
async def report_provider_case(body: ReportIn, request: Request, dispute_ref: str = DISPUTE_REF,
                               current: CurrentUser = Depends(require_admin),
                               stepup: StepUp = Depends(step_up(REPORT_ACTION))) -> dict:
    """Step-up provider.case.report on provider-case:{dispute_ref} with {statement, fingerprint, reason, evidence_ref,
    evidence, money_moved}; `evidence` is the hash of the file's hash. A refusal leaves the grant unspent."""
    reason, evidence_ref = body.reason.strip(" "), body.evidence_ref.strip(" ")
    grant = stepup.require(f"provider-case:{dispute_ref}", {
        "statement": body.statement, "fingerprint": body.fingerprint, "reason": reason, "evidence_ref": evidence_ref,
        "evidence": evidence_param(body.evidence_sha256), "money_moved": body.money_moved})
    try:
        result = await report(request.app.state.payments.repo, grant, dispute_ref, body.statement, body.fingerprint,
                              reason, evidence_ref, body.evidence_sha256, body.money_moved)
    except psycopg.errors.LockNotAvailable:
        _raise("busy")
    except Refused as refused:
        _raise(str(refused))
    security_event("provider_case_reported", level=30, user_id=current.user.id, donation_id=result["donation_id"],
                   status=body.statement, client_ip=client_ip(request))
    return result


@router.post("/reports/{report_id}/answer")
async def answer_provider_case(report_id: uuid.UUID, body: AnswerIn, request: Request,
                               current: CurrentUser = Depends(require_admin),
                               stepup: StepUp = Depends(step_up(ANSWER_ACTION))) -> dict:
    """Step-up provider.case.answer on provider-case-report:{report_id} with {answer, reason, own_check, evidence,
    money_moved}. A refusal, and a deduction that cannot be settled, leave nothing and the grant unspent."""
    rid, reason, own_check = str(report_id), body.reason.strip(" "), body.own_check.strip(" ")
    grant = stepup.require(f"provider-case-report:{rid}", {
        "answer": body.answer, "reason": reason, "own_check": own_check,
        "evidence": evidence_param(body.evidence_sha256), "money_moved": body.money_moved})
    try:
        result = await answer(request.app.state.payments.repo, grant, rid, body.answer, reason, own_check,
                              body.evidence_sha256, body.money_moved)
    except psycopg.errors.LockNotAvailable:
        _raise("busy")
    except Refused as refused:
        _raise(str(refused))
    security_event("provider_case_answered", level=30, user_id=current.user.id, donation_id=result["donation_id"],
                   status=body.answer, client_ip=client_ip(request))
    return result
