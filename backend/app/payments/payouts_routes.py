"""Admin routes for SHADOW payout batches (migration 0090). Nothing here pays: every batch, approval and manifest is
mode 'shadow', and a manifest says so on its first line.

The database definers decide every rule (the owner-only approver, the live re-check, the digest, the actor). These
routes authenticate, consume the step-up grant in the definer's transaction and map results. A payout step-up is
REQUIRED even while stepup_enforcement is 'draft' (the definer refuses without one as well). The approver is the
grant's user, never a value the client sends (SEC-09).

No answer carries another administrator's account id (owner 2026-12-23): `actor` is "you", "another administrator" or null
(an expiry). The ids stay in the payout records; reading them: docs/operations/payout-identities.md.
"""

import uuid

import hashlib

import psycopg
from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field, StrictStr

from app.auth.dependencies import CurrentUser, client_ip, require_admin
from app.auth.service import AuthError
from app.security.audit import security_event
from app.stepup.actions import StepUp, step_up
from app.stepup.grants import StepUpRequired, consume

admin_payouts_router = APIRouter(prefix="/api/v1/admin/payouts/batches", tags=["payouts"])

_REFUSALS = {
    "bad_request": (400, "The request is malformed"),
    "reason_required": (400, "A reason of 10 to 500 characters is required"),
    "not_found": (404, "Payout batch not found"),
    "not_open": (409, "This batch was already rejected, expired or exported, or is past its window"),
    "not_manifested": (409, "Record the shadow manifest of this batch before exporting it"),
    "nothing_to_pay": (409, "This batch has no payable line"),
    "blocks_present": (409, "A creator in this batch is blocked or held now: reject the batch and walk again"),
    "account_changed": (409, "A payout account changed since the batch was built: reject the batch and walk again"),
    "digest_mismatch": (409, "The batch is not the one you reviewed"),
    "owner_unset": (409, "The owner has not recorded the payout approver account yet"),
    "owner_inactive": (409, "The recorded payout approver account is missing, disabled or no longer an administrator"),
    "not_approved": (409, "The recorded owner account has not approved this batch"),
    "step_up_required": (403, "Approve this action with your passkey"),
    "not_owner": (403, "Only the recorded owner account approves, rejects or exports payout batches"),
    "already_approved": (409, "You already approved this batch"),
    "payout_block": (409, "A payment block is in force for a creator in this batch: resolve it, or reject the batch"),
    "payout_gate_closed": (409, "The payout gate is closed: check the payment monitors and evidence, then try again"),
    "busy": (503, "Another payout action or a payment update is in progress: try again in a moment"),
    "safeguards_missing": (409, "Payouts are closed: a required safeguard is not installed yet"),
    "balance_changed": (409, "A creator's balance fell, or a donation in the batch is no longer payable (refund, hold, "
                             "dispute or rejection): reject the batch and walk again"),
}


_SAFEGUARDS_MISSING = "HC123"  # 0123: the database refuses the row while a payout safeguard is missing


class _Refused(Exception):
    pass


class ApproveIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    digest: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")


class RejectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: StrictStr = Field(min_length=10, max_length=500)


def _batch_id(value: str) -> int:
    if not (value.isascii() and value.isdigit()) or len(value) > 18:  # isdigit alone accepts e.g. '²'
        raise AuthError(404, "Payout batch not found", "not_found")
    return int(value)


def _iso(row: dict) -> dict:
    return {k: (v.isoformat() if hasattr(v, "isoformat") else (str(v) if isinstance(v, uuid.UUID) else v))
            for k, v in row.items()}


# closed_as: since 0097 a manifested batch may also get its one terminal event, which then wins (false sorts first)
_BATCH = ("SELECT b.id, b.as_of, b.mode, b.line_count, b.total_inr_paise, b.excluded_count, b.line_digest, "
          "b.built_at, (SELECT count(*) FROM public.ledger_payout_batch_events e WHERE e.batch_id = b.id "
          "AND e.event = 'approved') AS approvals, (SELECT e.event FROM public.ledger_payout_batch_events e "
          "WHERE e.batch_id = b.id AND e.event <> 'approved' ORDER BY e.event = 'manifested' LIMIT 1) AS closed_as, "
          "m.sha256 AS manifest_sha256 "
          "FROM public.ledger_payout_batches b LEFT JOIN public.ledger_payout_manifests m ON m.batch_id = b.id")


async def _windows(cur, current: CurrentUser, batches: list[dict]) -> dict:
    """Adds each batch's window (0141) and returns the two answers about the approver. window_has_passed is information
    only: it is not the state 'expired' (closed_as), and every payout step checks the window itself."""
    await cur.execute("SELECT o_result, o_data FROM public.ledger_admin_payout_windows(%s, %s::bigint[])",
                      (current.user.id, [b["id"] for b in batches]))
    row = await cur.fetchone()
    if row["o_result"] != "ok":
        raise AuthError(403, "Only a signed-in administrator can read payout batches", row["o_result"])
    windows = {w.pop("id"): w for w in row["o_data"].pop("batches")}
    for b in batches:
        b.update(windows[b["id"]])
    return row["o_data"]


@admin_payouts_router.get("")
async def list_batches(request: Request, current: CurrentUser = Depends(require_admin)) -> dict:
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_BATCH + " ORDER BY b.as_of DESC LIMIT 100")
        batches = [_iso(r) for r in await cur.fetchall()]
        approver = await _windows(cur, current, batches)
    return {"mode": "shadow", **approver, "batches": batches}


@admin_payouts_router.get("/{batch_id}")
async def get_batch(batch_id: str, request: Request, current: CurrentUser = Depends(require_admin)) -> dict:
    """The batch and its lines: creator, amount and account last4 only (no bank details)."""
    bid = _batch_id(batch_id)
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_BATCH + " WHERE b.id = %s", (bid,))
        batch = await cur.fetchone()
        if batch is None:
            raise AuthError(404, "Payout batch not found", "not_found")
        await cur.execute("SELECT instruction_id, streamer_id, amount_inr_paise, account_last4, excluded_reason "
                          "FROM public.ledger_payout_batch_lines WHERE batch_id = %s ORDER BY streamer_id", (bid,))
        lines = [_iso(r) for r in await cur.fetchall()]
        await cur.execute("SELECT event, CASE WHEN actor_user_id = %s THEN 'you' WHEN actor_user_id IS NOT NULL "
                          "THEN 'another administrator' END AS actor, reason, recorded_at "
                          "FROM public.ledger_payout_batch_events WHERE batch_id = %s ORDER BY id",
                          (current.user.id, bid))
        events = [_iso(r) for r in await cur.fetchall()]
        batch = _iso(batch)
        approver = await _windows(cur, current, [batch])
    return {"mode": "shadow", **approver, "batch": batch, "lines": lines, "events": events}


async def _run(request: Request, stepup: StepUp, target: str, params: dict, sql: str, args: tuple,
               ok: tuple) -> dict:
    grant = stepup.bind(target, params)
    if grant is None:  # never the draft legacy path for money
        raise StepUpRequired(stepup.action, target, params)
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), \
                conn.cursor(row_factory=dict_row) as cur:
            await consume(cur, grant)
            await cur.execute(sql, args)
            row = await cur.fetchone()
            if row["o_result"] not in ok:
                raise _Refused(row["o_result"])  # rolls the consumption back: the grant is not spent
    except psycopg.errors.LockNotAvailable:  # the payout lock (L2 fence): nothing written, the grant not spent
        raise AuthError(*_REFUSALS["busy"], "busy", code="busy") from None
    except psycopg.Error as exc:
        if exc.sqlstate != _SAFEGUARDS_MISSING:
            raise
        raise AuthError(*_REFUSALS["safeguards_missing"], "safeguards_missing", code="safeguards_missing") from None
    except _Refused as refused:
        status, message = _REFUSALS[str(refused)]
        raise AuthError(status, message, str(refused), code=str(refused)) from None
    return row


@admin_payouts_router.post("/{batch_id}/approve")
async def approve_batch(batch_id: str, body: ApproveIn, request: Request,
                        current: CurrentUser = Depends(require_admin),
                        stepup: StepUp = Depends(step_up("payout.batch.approve"))) -> dict:
    """Step-up payout.batch.approve on payout-batch:{id} with {digest}: the line digest the admin reviewed."""
    bid = _batch_id(batch_id)
    row = await _run(request, stepup, f"payout-batch:{bid}", {"digest": body.digest},
                     "SELECT o_result, o_approvals FROM public.ledger_payout_batch_approve(%s, %s)",
                     (bid, body.digest), ("approved",))
    security_event("payout_batch_approved", level=20, user_id=current.user.id, batch_id=bid,
                   client_ip=client_ip(request))
    return {"id": bid, "mode": "shadow", "result": row["o_result"], "approvals": row["o_approvals"]}


@admin_payouts_router.post("/{batch_id}/reject")
async def reject_batch(batch_id: str, body: RejectIn, request: Request,
                       current: CurrentUser = Depends(require_admin),
                       stepup: StepUp = Depends(step_up("payout.batch.reject"))) -> dict:
    """Step-up payout.batch.reject on payout-batch:{id} with {reason}. Voids every instruction of the batch."""
    bid = _batch_id(batch_id)
    reason = body.reason.strip(" ")  # as the definer's btrim, so the grant's params hash matches
    row = await _run(request, stepup, f"payout-batch:{bid}", {"reason": reason},
                     "SELECT o_result, o_voided FROM public.ledger_payout_batch_reject(%s, %s)", (bid, reason),
                     ("rejected",))
    security_event("payout_batch_rejected", level=20, user_id=current.user.id, batch_id=bid,
                   client_ip=client_ip(request))
    return {"id": bid, "mode": "shadow", "result": "rejected", "voided": row["o_voided"]}


@admin_payouts_router.post("/{batch_id}/manifest")
async def build_manifest(batch_id: str, request: Request, current: CurrentUser = Depends(require_admin),
                         stepup: StepUp = Depends(step_up("payout.manifest.export"))) -> dict:
    """Step-up payout.manifest.export on payout-batch:{id} with {}: renders and records the shadow manifest."""
    bid = _batch_id(batch_id)
    row = await _run(request, stepup, f"payout-batch:{bid}", {},
                     "SELECT o_result, o_sha256 FROM public.ledger_payout_manifest_build(%s)", (bid,),
                     ("manifested",))
    security_event("payout_manifest_built", level=20, user_id=current.user.id, batch_id=bid,
                   client_ip=client_ip(request))
    return {"id": bid, "mode": "shadow", "sha256": row["o_sha256"]}


@admin_payouts_router.post("/{batch_id}/export")
async def export_batch(batch_id: str, request: Request, current: CurrentUser = Depends(require_admin),
                       stepup: StepUp = Depends(step_up("payout.batch.export"))):
    """Step-up payout.batch.export on payout-batch:{id} with {}: the NEUTRAL CSV export of a manifested batch, EXPORT
    ONLY (nothing is paid, executed or sent anywhere). One export per batch; the first call records it, a later call
    delivers the identical stored bytes again. Every delivery needs its own fresh grant and is audited. The bytes
    exist only in this response: there is no GET for them. Owner account only."""
    bid = _batch_id(batch_id)
    row = await _run(request, stepup, f"payout-batch:{bid}", {},
                     "SELECT o_result, o_body, o_sha256, o_delivery FROM public.ledger_payout_export_batch(%s)",
                     (bid,), ("exported", "redelivered"))
    body = row["o_body"].encode("utf-8")
    if hashlib.sha256(body).hexdigest() != row["o_sha256"]:  # the response must equal the stored, recorded bytes
        security_event("payout_export_checksum_mismatch", level=40, user_id=current.user.id, batch_id=bid)
        raise AuthError(500, "The export could not be verified", "export_unverified", code="export_unverified")
    security_event("payout_export_delivered", level=20, user_id=current.user.id, batch_id=bid,
                   delivery=row["o_delivery"], result=row["o_result"], sha256=row["o_sha256"],
                   client_ip=client_ip(request))
    return Response(body, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="payout-export-{bid}.csv"',
                             "X-Export-SHA256": row["o_sha256"], "X-Export-Delivery": str(row["o_delivery"]),
                             "X-Export-Result": row["o_result"], "Cache-Control": "no-store"})


@admin_payouts_router.get("/{batch_id}/manifest")
async def download_manifest(batch_id: str, request: Request, current: CurrentUser = Depends(require_admin)):
    """The stored bytes, unchanged, so the file's SHA-256 is the recorded one."""
    bid = _batch_id(batch_id)
    async with request.app.state.db.connection() as conn, conn.cursor() as cur:
        await cur.execute("SELECT body, sha256 FROM public.ledger_payout_manifests WHERE batch_id = %s", (bid,))
        row = await cur.fetchone()
    if row is None:
        raise AuthError(404, "No manifest for this batch", "not_found")
    return Response(row[0].encode("utf-8"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="payout-shadow-{bid}.csv"',
                             "X-Manifest-SHA256": row[1], "Cache-Control": "no-store"})
