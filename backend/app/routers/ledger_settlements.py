"""Ledger settlement records (migration 0094, ledger item 5): SHADOW EVIDENCE ONLY, fail-closed.

Nothing here moves money: no ledger entry, payout rule, instruction or figure is written, no outbound client exists, and
no payout function reads these tables (a settlement, a receipt or a reconciliation never authorizes a payout).

  POST /api/v1/admin/ledger/settlements/import?provider=&amount_unit=&filename=[&expected_sha256=][&dry_run=true]
       The gateway's report as the raw request body (the FILE path: historical records, independent checks, recovery).
       The server computes the SHA-256, parses the file (app.ledger.settlement_import, pure) and hands the rows to the
       database definers. dry_run=true: the same parsing, validation and classification, WRITES NOTHING (no batch row
       either), no step-up. Otherwise: step-up ledger.settlement.import on settlement-file:{sha256}, required even in
       draft (0082's rule). expected_sha256 is the re-apply guard: a file whose computed SHA-256 differs from the name the
       operator gives it (its custody name) is refused.
  GET  /api/v1/admin/ledger/settlements/batches        the stored batches and their SHA-256s (the custody comparison)
  GET  /api/v1/admin/ledger/settlements/receipts       every bank receipt, current or superseded. There is NO write route:
       the owner records a receipt with psql (ledger_settlement_receipt_record is owner-only, as 0080's decisions).
  GET  /api/v1/admin/ledger/settlements/reconciliations   the newest reconciliation per settlement and stage, or per
       receipt; open_only lists everything not matched, accounted or withdrawn. A STATUS for review: no payout effect.

The column mapping is PROVISIONAL (every file result says so) until frozen against real exported files or API responses.
"""

import asyncio
import re
from typing import Literal

import psycopg
from fastapi import APIRouter, Depends, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.auth.dependencies import CurrentUser, client_ip, require_admin
from app.auth.service import AuthError
from app.ledger import hold_history
from app.ledger.settlement_import import MAPPING, MAX_BYTES, SettlementFileError, parse_report, sha256_hex
from app.routers.uploads import _read_body
from app.security.audit import security_event
from app.stepup.actions import StepUp, step_up
from app.stepup.grants import StepUpRequired, consume

router = APIRouter(prefix="/api/v1/admin/ledger/settlements", tags=["ledger"])
NO_STORE = {"Cache-Control": "no-store"}
ACTION = "ledger.settlement.import"
_SHA = re.compile(r"^[0-9a-f]{64}\Z")

# the definers' results that are refusals, as (status, message)
_REFUSALS = {
    "bad_request": (400, "Check the request"),
    "bad_row": (422, "A row in the file is not valid; nothing was recorded"),
    "duplicate_line": (422, "The file lists the same settlement line twice; nothing was recorded"),
    "utr_conflict": (422, "The file gives one settlement two different UTRs; nothing was recorded"),
    "conflict": (409, "A line disagrees with the same line already recorded; nothing was recorded"),
    "not_authorized": (403, "Only an active administrator can record settlement evidence"),
    "step_up_required": (403, "Approve this action with your passkey"),
}


class _Refused(Exception):
    pass


def _fail(status: int, message: str, code: str, detail: str | None = None) -> AuthError:
    """The refusal as the body {error, code}; `detail` is only a row number and column name (never a cell value)."""
    return AuthError(status, f"{message} [{detail}]" if detail else message, code, code)


def _refuse(result: dict) -> AuthError:
    status, message = _REFUSALS.get(result.get("result"), (500, "The request was refused"))
    return _fail(status, message, str(result.get("result")), result.get("detail"))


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
        raise _fail(422, "The file is not a valid settlement report; nothing was recorded", exc.code,
                    exc.detail or None) from None
    base = {"sha256": sha, "size_bytes": len(body), "format_version": parsed.format_version,
            "amount_unit": amount_unit, "mapping": MAPPING, "rows": len(parsed.rows)}
    if dry_run:
        async with request.app.state.db.connection() as conn, conn.cursor() as cur:
            await cur.execute("SELECT public.ledger_settlement_preview(%s, %s, %s, %s)",
                              (current.user.id, provider, sha, Jsonb(parsed.rows)))
            result = (await cur.fetchone())[0]
        if result.get("result") not in ("preview", "already_imported"):
            raise _refuse(result)
        return JSONResponse({**base, **result, "writes": False}, headers=NO_STORE)
    target, params = f"settlement-file:{sha}", {"provider": provider, "rows": str(len(parsed.rows)), "sha256": sha}
    grant = stepup.bind(target, params)
    if grant is None:  # a grant is required even while enforcement is draft (as 0082)
        raise StepUpRequired(ACTION, target, params)
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), \
                conn.cursor(row_factory=dict_row) as cur:
            await consume(cur, grant)
            await cur.execute("SELECT public.ledger_settlement_import(%s, %s, %s, %s, %s, %s, %s) AS r",
                              (provider, filename, sha, len(body), parsed.format_version, amount_unit,
                               Jsonb(parsed.rows)))
            result = (await cur.fetchone())["r"]
            if result.get("result") != "imported":
                raise _Refused  # rolled back: the grant stays unspent (an already-stored file spends nothing)
    except _Refused:
        if result.get("result") == "already_imported":
            return JSONResponse({**base, **result}, headers=NO_STORE)
        raise _refuse(result) from None
    except psycopg.Error as exc:
        if exc.sqlstate == hold_history.NOT_RECORDED:  # migration 0145: nothing was stored
            await hold_history.alert_from(request.app.state.db)
        raise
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
                          "o_supersedes_id AS supersedes_id, o_current AS current, o_entered_at AS entered_at "
                          "FROM public.ledger_settlement_receipts_list()")
        receipts = await cur.fetchall()
    return JSONResponse(jsonable_encoder({"receipts": receipts}), headers=NO_STORE)


@router.get("/reconciliations")
async def settlement_reconciliations(request: Request, provider: Literal["razorpay", "stripe"] | None = Query(None),
                                     open_only: bool = Query(False), current: CurrentUser = Depends(require_admin)):
    """Provider-reported net against the receipts. basis `line_sum` is only as complete as what was imported."""
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT o_provider AS provider, o_stage AS stage, o_settlement_ref AS settlement_ref, "
                          "o_receipt_id AS receipt_id, o_basis AS basis, o_currency AS currency, "
                          "o_provider_net_minor AS provider_net_minor, o_receipt_total_minor AS receipt_total_minor, "
                          "o_diff_minor AS diff_minor, o_class AS class, o_receipts AS receipts, "
                          "o_computed_at AS computed_at FROM public.ledger_settlement_reconciliations_list(%s, %s)",
                          (provider, open_only))
        rows = await cur.fetchall()
    return JSONResponse(jsonable_encoder({"reconciliations": rows}), headers=NO_STORE)
