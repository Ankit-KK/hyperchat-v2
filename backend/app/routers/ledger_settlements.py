"""Ledger settlement records (migrations 0094 and 0124, ledger item 5): SHADOW EVIDENCE ONLY, fail-closed.

Nothing here moves money: no ledger entry, payout rule, instruction or figure is written, no outbound client exists, and
no payout function reads these tables (a settlement, a receipt or a reconciliation never authorizes a payout).

  POST /api/v1/admin/ledger/settlements/import?provider=&amount_unit=&filename=[&expected_sha256=][&dry_run=true]
       The gateway's report as the raw request body (the FILE path: historical records, independent checks, recovery).
       The server computes the SHA-256, parses the file (app.ledger.settlement_import, pure) and hands the rows to the
       database definers. dry_run=true: the same parsing, validation and classification, WRITES NOTHING (no batch row
       either), no step-up. Otherwise: step-up ledger.settlement.import on settlement-file:{sha256}, required even in
       draft (0082's rule) and only from the recorded owner (0090's approver, Q-11); the passkey also names the amount
       unit. expected_sha256 is the re-apply guard: a file whose computed SHA-256 differs from the name the
       operator gives it (its custody name) is refused. At most 10,000 lines. A failure says "nothing was stored"
       (not_stored) only when that is certain, else that the outcome is not known (outcome_unknown).
  GET  /api/v1/admin/ledger/settlements/batches        the stored batches and their SHA-256s (the custody comparison)
  GET  /api/v1/admin/ledger/settlements/receipts       every bank receipt, current or superseded, with its documents
  POST /api/v1/admin/ledger/settlements/receipts       the recorded owner records a bank receipt, corrects one (supersedes)
       or withdraws one (amount 0 and supersedes). Step-up ledger.settlement.receipt on settlement-receipt:{sha256 of the
       documents}, or settlement-receipt-withdraw:{receipt id}, over every value it stores; required even in draft. Only
       the documents' SHA-256s and names are kept, never a document. A Stripe hyperchat_control receipt is refused.
  GET  /api/v1/admin/ledger/settlements/transfers      every recorded international transfer (none: see the next line)
  POST /api/v1/admin/ledger/settlements/transfers[?dry_run=true]   the record of an international transfer. CLOSED: the
       database refuses every one until the US partner arrangement is approved (gate P-14), and dry_run gives the same
       answers. Every value is named; an unknown one is null and never calculated. Once opened: step-up
       ledger.settlement.transfer on settlement-transfer:{sha256 of the whole record}, the recorded owner only.
  GET  /api/v1/admin/ledger/settlements/reconciliations   the newest reconciliation per settlement and stage, or per
       receipt; open_only lists everything not matched, accounted or withdrawn. A STATUS for review: no payout effect.

The column mapping is PROVISIONAL (every file result says so) until frozen against real exported files or API responses.
"""

import asyncio
import hashlib
import logging
import re
from datetime import date
from typing import Annotated, Literal

import psycopg
from fastapi import APIRouter, Depends, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from app.auth.dependencies import CurrentUser, client_ip, require_admin
from app.auth.service import AuthError
from app.ledger.settlement_import import (MAPPING, MAX_BYTES, MAX_FILE_ROWS, SettlementFileError, parse_report,
                                          sha256_hex)
from app.routers.uploads import _read_body
from app.security.audit import security_event
from app.stepup.actions import StepUp, step_up
from app.stepup.canonical import canonical_json
from app.stepup.grants import StepUpRequired, consume

log = logging.getLogger("hyperchat.ledger")
router = APIRouter(prefix="/api/v1/admin/ledger/settlements", tags=["ledger"])
NO_STORE = {"Cache-Control": "no-store"}
ACTION = "ledger.settlement.import"
RECEIPT_ACTION = "ledger.settlement.receipt"
TRANSFER_ACTION = "ledger.settlement.transfer"
_SHA = re.compile(r"^[0-9a-f]{64}\Z")

# the definers' results that are refusals, as (status, message)
_REFUSALS = {
    "bad_request": (400, "Check the request"),
    "bad_row": (422, "A row in the file is not valid; nothing was recorded"),
    "duplicate_line": (422, "The file lists the same settlement line twice; nothing was recorded"),
    "utr_conflict": (422, "The file gives one settlement two different UTRs; nothing was recorded"),
    "conflict": (409, "A line disagrees with the same line already recorded; nothing was recorded"),
    "not_authorized": (403, "Only an administrator who is signed in can check or record settlement evidence"),
    "owner_unset": (409, "No owner account is recorded yet: only the recorded owner can record settlement evidence"),
    "owner_inactive": (409, "The recorded owner account is not an active administrator"),
    "not_owner": (403, "Only the recorded owner account can record settlement evidence"),
    "arrangement_not_approved": (409, "Money from Stripe cannot be recorded as received by HyperChat yet"),
    "not_found": (404, "The record to correct was not found"),
    "already_superseded": (409, "That record was already corrected or withdrawn; use the newest one"),
    "duplicate_reference": (409, "This bank reference is already recorded"),
    "bad_currency": (409, "The currencies of the transfer, its payouts and its deductions do not fit together"),
    "payout_not_final": (409, "A payout is unknown, not paid yet or still has pending lines"),
    "over_allocated": (409, "The transfers of a payout would cover more than the payout"),
    "unexplained_difference": (409, "The amounts do not add up; the difference needs its own evidence"),
    "already_used_for_settlement": (409, "This transfer was already used for a final settlement and cannot be corrected"),
    "partial_transfer_rules_not_approved": (409, "Accounting rules for a partial transfer are not approved yet"),
    "combined_transfer_rules_not_approved": (409, "Accounting rules for a combined transfer are not approved yet"),
    "deduction_rules_not_approved": (409, "Accounting rules for a deduction are not approved yet"),
    "retention_rules_not_approved": (409, "Accounting rules for money the partner kept are not approved yet"),
    "step_up_required": (403, "Approve this action with your passkey"),
}


# A failed import, as (code, message). "Nothing was stored" is said only when that is certain (owner 2026-12-26).
_BUSY = ("not_stored", "The database is busy. Nothing was stored. Try again.")  # no connection: nothing was sent
_STOPPED = ("not_stored", "The database stopped this import before it was finished. Nothing was stored. Try again; if it "
                          "happens again, use a file with a shorter period.")
_FAILED = ("not_stored", "The import failed. Nothing was stored.")
_UNKNOWN = ("outcome_unknown", "HyperChat does not know whether this file was stored. Wait one minute, then choose the same "
                               "file, unchanged, and press Check the file. It says whether the file is already stored.")
_CHECK_FAILED = ("not_stored", "The check was not finished. A check never stores anything. Try again.")


class _Refused(Exception):
    pass


class ReceiptDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["bank_receipt", "fira", "partner_statement", "other"]
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    name: str = Field(min_length=1, max_length=255, pattern=r"^[^\x00-\x1f\x7f/\\]+$")


class ReceiptIn(BaseModel):
    """One bank receipt. A missing value stays missing: null, never zero or a guess."""
    model_config = ConfigDict(extra="forbid")
    provider: Literal["razorpay", "stripe"]
    stage: Literal["bank_credit", "partner_received", "hyperchat_control"]
    settlement_ref: str | None = Field(None, pattern=r"^[A-Za-z0-9_]{1,80}$")
    reference: str | None = Field(None, pattern=r"^[A-Za-z0-9_/.-]{1,64}$")
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    amount_minor: StrictInt = Field(ge=0, le=9_999_999_999_999)
    received_on: date
    bank_last4: str | None = Field(None, pattern=r"^[0-9]{4}$")
    note: str | None = Field(None, max_length=500, pattern=r"^[^\x00-\x1f]*$")
    supersedes: Annotated[StrictInt, Field(ge=1, le=2**53 - 1)] | None = None
    documents: list[ReceiptDocument] = Field(default_factory=list, max_length=20)


_Minor = Annotated[StrictInt, Field(ge=1, le=9_999_999_999_999)]
_Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
_Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class TransferPayout(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payout_ref: str = Field(pattern=r"^[A-Za-z0-9_]{1,80}$")
    covered_minor: _Minor


class TransferDeduction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1, max_length=100, pattern=r"^[^\x00-\x1f\x7f]+$")
    currency: _Currency
    amount_minor: _Minor
    document_sha256: _Sha256


class TransferRetention(BaseModel):
    """Money the partner kept: unclassified, never a cost by default."""
    model_config = ConfigDict(extra="forbid")
    currency: _Currency
    amount_minor: _Minor


class TransferIn(BaseModel):
    """One international transfer. Every value is required; an unknown one is null, never zero or a guess."""
    model_config = ConfigDict(extra="forbid")
    source_currency: _Currency
    sent_minor: _Minor
    received_inr_paise: _Minor | None
    rate: Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,5})([.][0-9]{1,10})?$")] | None
    reference: Annotated[str, Field(pattern=r"^[A-Za-z0-9_/.-]{1,64}$")] | None
    sent_on: date | None
    received_on: date | None
    note: Annotated[str, Field(max_length=500, pattern=r"^[^\x00-\x1f\x7f]*$")] | None
    supersedes: Annotated[StrictInt, Field(ge=1, le=2**53 - 1)] | None
    payouts: list[TransferPayout] = Field(min_length=1, max_length=10)
    deductions: list[TransferDeduction] = Field(max_length=10)
    retentions: list[TransferRetention] = Field(max_length=10)
    documents: list[ReceiptDocument] = Field(min_length=1, max_length=20)


def transfer_step_up(record: dict, documents: list[ReceiptDocument]) -> tuple[str, dict]:
    """(target, params) of the passkey: the whole record, its documents as one hash. Migration 0124 builds the same."""
    params = {k: v for k, v in record.items() if k != "documents"} | {"documents_sha256": documents_sha256(documents)}
    return f"settlement-transfer:{sha256_hex(canonical_json(params).encode())}", params


def documents_sha256(documents: list[ReceiptDocument]) -> str | None:
    """The hash the passkey approves the documents by, whatever their order; migration 0124 builds the same one."""
    if not documents:
        return None
    lines = sorted(f"{d.kind}|{d.sha256}|{d.name}" for d in documents)
    return hashlib.sha256("\n".join(("documents-1", *lines)).encode()).hexdigest()


def _fail(status: int, message: str, code: str, detail: str | None = None) -> AuthError:
    """The refusal as the body {error, code}; `detail` is only a row number and column name (never a cell value)."""
    return AuthError(status, f"{message} [{detail}]" if detail else message, code, code)


def _refuse(result: dict) -> AuthError:
    status, message = _REFUSALS.get(result.get("result"), (500, "The request was refused"))
    return _fail(status, message, str(result.get("result")), result.get("detail"))


def _unfinished(outcome: tuple[str, str], exc: psycopg.Error) -> AuthError:
    """503. The log names the SQLSTATE and the class only: a message may quote a row."""
    code, message = outcome
    log.warning("settlement file import not finished", extra={"code": code, "sqlstate": exc.sqlstate,
                                                              "error": type(exc).__name__})
    return _fail(503, message, code)


@router.post("/import")
async def import_settlement(request: Request, provider: Literal["razorpay", "stripe"] = Query(...),
                            amount_unit: Literal["minor", "major"] = Query(...),
                            filename: str = Query(..., min_length=1, max_length=255),
                            expected_sha256: str | None = Query(None), dry_run: bool = Query(False),
                            current: CurrentUser = Depends(require_admin),
                            stepup: StepUp = Depends(step_up(ACTION))):
    if "/" in filename or "\\" in filename or expected_sha256 is not None and not _SHA.match(expected_sha256):
        raise _fail(400, "Check the file name and the expected SHA-256", "bad_request")
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_BYTES:
        raise _fail(413, "The file is larger than 10 MB", "too_large")
    body = await _read_body(request, MAX_BYTES, _fail(413, "The file is larger than 10 MB", "too_large"))
    sha = sha256_hex(body)
    if expected_sha256 is not None and expected_sha256 != sha:
        raise _fail(409, "The file's SHA-256 is not the one its custody name gives; it is not imported",
                    "sha256_mismatch")
    try:
        parsed = await asyncio.to_thread(parse_report, provider, body, amount_unit)  # a full file takes about a second
    except SettlementFileError as exc:
        if exc.code == "too_many_rows":
            raise _fail(422, f"The file has more than {MAX_FILE_ROWS:,} lines. Nothing was stored. Export a shorter "
                             "period.", exc.code) from None
        raise _fail(422, "The file is not a valid settlement report; nothing was recorded", exc.code,
                    exc.detail or None) from None
    base = {"sha256": sha, "size_bytes": len(body), "format_version": parsed.format_version,
            "amount_unit": amount_unit, "mapping": MAPPING, "rows": len(parsed.rows)}
    if dry_run:
        try:
            async with request.app.state.db.connection() as conn, conn.cursor() as cur:
                await cur.execute("SELECT public.ledger_settlement_preview(%s, %s, %s, %s)",
                                  (current.user.id, provider, sha, Jsonb(parsed.rows)))
                result = (await cur.fetchone())[0]
        except psycopg.Error as exc:  # the preview is STABLE: it can write nothing
            raise _unfinished(_CHECK_FAILED, exc) from None
        if result.get("result") not in ("preview", "already_imported"):
            raise _refuse(result)
        return JSONResponse({**base, **result, "writes": False}, headers=NO_STORE)
    target, params = f"settlement-file:{sha}", {"provider": provider, "rows": str(len(parsed.rows)), "sha256": sha,
                                                "amount_unit": amount_unit}
    grant = stepup.bind(target, params)
    if grant is None:  # a grant is required even while enforcement is draft (as 0082)
        raise StepUpRequired(ACTION, target, params)
    outcome = _BUSY
    try:
        async with request.app.state.db.connection() as conn:
            outcome = _UNKNOWN  # from here on, until the database itself has reported the failure
            async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
                try:
                    await consume(cur, grant)
                    await cur.execute("SELECT public.ledger_settlement_import(%s, %s, %s, %s, %s, %s, %s) AS r",
                                      (provider, filename, sha, len(body), parsed.format_version, amount_unit,
                                       Jsonb(parsed.rows)))
                    result = (await cur.fetchone())["r"]
                except psycopg.Error as exc:
                    # the server answered and holds a failed, open transaction; no COMMIT was sent: nothing can be stored
                    if conn.info.transaction_status == TransactionStatus.INERROR:
                        outcome = _STOPPED if isinstance(exc, psycopg.errors.QueryCanceled) else _FAILED
                    raise
                if result.get("result") != "imported":
                    raise _Refused  # rolled back: the grant stays unspent (an already-stored file spends nothing)
    except psycopg.Error as exc:
        raise _unfinished(outcome, exc) from None
    except _Refused:
        if result.get("result") == "already_imported":
            return JSONResponse({**base, **result}, headers=NO_STORE)
        raise _refuse(result) from None
    security_event("ledger_settlement_imported", level=20, user_id=current.user.id, provider=provider, sha256=sha,
                   rows=len(parsed.rows), batch_id=result["batch_id"], client_ip=client_ip(request))
    return JSONResponse({**base, **result}, headers=NO_STORE)


@router.get("/batches")
async def settlement_batches(request: Request, current: CurrentUser = Depends(require_admin)):
    """The stored batches (newest first, at most 1000): the owner compares their SHA-256s with the custody store."""
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT o_id AS id, o_source AS source, o_provider AS provider, o_label AS label, "
                          "o_sha256 AS sha256, o_size_bytes AS size_bytes, o_format AS format_version, "
                          "o_unit AS amount_unit, o_mapping AS mapping, o_rows AS rows, o_period_from AS period_from, "
                          "o_period_to AS period_to, o_imported_at AS imported_at "
                          "FROM public.ledger_settlement_batches_list()")
        batches = await cur.fetchall()
    return JSONResponse(jsonable_encoder({"batches": batches}), headers=NO_STORE)


@router.get("/receipts")
async def settlement_receipts(request: Request, current: CurrentUser = Depends(require_admin)):
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT o_id AS id, o_provider AS provider, o_stage AS stage, o_settlement_ref AS settlement_ref, "
                          "o_reference AS reference, o_currency AS currency, o_amount_minor AS amount_minor, "
                          "o_received_on AS received_on, o_last4 AS bank_last4, o_source AS source, o_note AS note, "
                          "o_supersedes_id AS supersedes_id, o_current AS current, o_entered_at AS entered_at, "
                          "o_documents AS documents "
                          "FROM public.ledger_settlement_receipts_list()")
        receipts = await cur.fetchall()
    return JSONResponse(jsonable_encoder({"receipts": receipts}), headers=NO_STORE)


@router.post("/receipts", status_code=201)
async def record_receipt(body: ReceiptIn, request: Request, current: CurrentUser = Depends(require_admin),
                         stepup: StepUp = Depends(step_up(RECEIPT_ACTION))):
    """Record, correct or withdraw a bank receipt. Nothing stored before changes: a correction is a new receipt."""
    note, sha = (body.note or "").strip(" ") or None, documents_sha256(body.documents)
    withdrawal = body.amount_minor == 0
    if body.supersedes is None if withdrawal else body.reference is None or sha is None:
        raise _refuse({"result": "bad_request"})
    target = f"settlement-receipt-withdraw:{body.supersedes}" if withdrawal else f"settlement-receipt:{sha}"
    params = {"provider": body.provider, "stage": body.stage, "settlement_ref": body.settlement_ref,
              "reference": body.reference, "currency": body.currency, "amount_minor": body.amount_minor,
              "received_on": body.received_on.isoformat(), "bank_last4": body.bank_last4, "note": note,
              "supersedes": body.supersedes, "documents_sha256": sha}
    grant = stepup.bind(target, params)
    if grant is None:  # a grant is required even while enforcement is draft (as 0082)
        raise StepUpRequired(RECEIPT_ACTION, target, params)
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), \
                conn.cursor(row_factory=dict_row) as cur:
            await consume(cur, grant)
            await cur.execute("SELECT public.ledger_settlement_receipt_record(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                              "%s) AS r",
                              (body.provider, body.stage, body.settlement_ref, body.reference, body.currency,
                               body.amount_minor, body.received_on, body.bank_last4, note, body.supersedes,
                               Jsonb([d.model_dump() for d in body.documents])))
            result = (await cur.fetchone())["r"]
            if result.get("result") != "recorded":
                raise _Refused  # rolled back: the grant stays unspent
    except _Refused:
        raise _refuse(result) from None
    security_event("ledger_settlement_receipt_recorded", level=20, user_id=current.user.id, provider=body.provider,
                   client_ip=client_ip(request))
    return JSONResponse(result, status_code=201, headers=NO_STORE)


@router.get("/transfers")
async def settlement_transfers(request: Request, current: CurrentUser = Depends(require_admin)):
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT o_id AS id, o_source_currency AS source_currency, o_sent_minor AS sent_minor, "
                          "o_received_inr_paise AS received_inr_paise, o_rate AS rate, o_reference AS reference, "
                          "o_sent_on AS sent_on, o_received_on AS received_on, o_note AS note, "
                          "o_supersedes_id AS supersedes_id, o_current AS current, o_recorded_at AS recorded_at, "
                          "o_payouts AS payouts, o_deductions AS deductions, o_retentions AS retentions, "
                          "o_documents AS documents FROM public.ledger_settlement_transfers_list()")
        transfers = await cur.fetchall()
    return JSONResponse(jsonable_encoder({"transfers": transfers}), headers=NO_STORE)


@router.post("/transfers", status_code=201)
async def record_transfer(body: TransferIn, request: Request, dry_run: bool = Query(False),
                          current: CurrentUser = Depends(require_admin),
                          stepup: StepUp = Depends(step_up(TRANSFER_ACTION))):
    """Record or correct an international transfer. Closed until gate P-14: the database refuses every one."""
    record = body.model_dump(mode="json")
    record["note"] = (body.note or "").strip(" ") or None
    async with request.app.state.db.connection() as conn, conn.cursor() as cur:
        await cur.execute("SELECT public.ledger_settlement_transfer_preview(%s, %s)", (current.user.id, Jsonb(record)))
        result = (await cur.fetchone())[0]
    if result.get("result") != "preview":
        raise _refuse(result)  # before any passkey is asked for
    if dry_run:
        return JSONResponse({**result, "writes": False}, headers=NO_STORE)
    target, params = transfer_step_up(record, body.documents)
    grant = stepup.bind(target, params)
    if grant is None:  # a grant is required even while enforcement is draft (as 0082)
        raise StepUpRequired(TRANSFER_ACTION, target, params)
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), \
                conn.cursor(row_factory=dict_row) as cur:
            await consume(cur, grant)
            await cur.execute("SELECT public.ledger_settlement_transfer_record(%s) AS r", (Jsonb(record),))
            result = (await cur.fetchone())["r"]
            if result.get("result") != "recorded":
                raise _Refused  # rolled back: the grant stays unspent
    except _Refused:
        raise _refuse(result) from None
    security_event("ledger_settlement_transfer_recorded", level=20, user_id=current.user.id,
                   client_ip=client_ip(request))
    return JSONResponse(result, status_code=201, headers=NO_STORE)


@router.get("/reconciliations")
async def settlement_reconciliations(request: Request, provider: Literal["razorpay", "stripe"] | None = Query(None),
                                     open_only: bool = Query(False), current: CurrentUser = Depends(require_admin)):
    """The sum of the stored lines against the receipts (basis `line_sum`): only as complete as what was imported."""
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT o_provider AS provider, o_stage AS stage, o_settlement_ref AS settlement_ref, "
                          "o_receipt_id AS receipt_id, o_basis AS basis, o_currency AS currency, "
                          "o_provider_net_minor AS provider_net_minor, o_receipt_total_minor AS receipt_total_minor, "
                          "o_diff_minor AS diff_minor, o_class AS class, o_receipts AS receipts, "
                          "o_computed_at AS computed_at FROM public.ledger_settlement_reconciliations_list(%s, %s)",
                          (provider, open_only))
        rows = await cur.fetchall()
    return JSONResponse(jsonable_encoder({"reconciliations": rows}), headers=NO_STORE)
