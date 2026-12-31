"""Read-only admin views over the SHADOW ledger (migrations 0093, 0102, 0154 and 0155).

GET only: no CSRF, no step-up, no write path. Every answer is `Cache-Control: no-store` and says mode "shadow": nothing
here pays anyone. Each route runs one SECURITY DEFINER reader as hyperchat_app (the app role holds no table privilege on
the ledger). The actor passed to the reader is ALWAYS the authenticated session's user id (SEC-09), never a client
value; the reader re-checks that it is an active administrator and the paging limits (limit 1..200, offset 0..100000),
so a route bug cannot widen them.
"""

import uuid
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from psycopg.rows import dict_row

from app.auth.dependencies import CurrentUser, require_admin
from app.auth.service import AuthError

LedgerKind = Literal["gross_recognized", "platform_allocation", "creator_entitlement", "tds_withheld",
                     "agency_commission_accrued", "component_reversal", "fx_settlement_adjustment",
                     "fx_final_share", "fx_refund_difference", "held_move"]

_REFUSALS = {
    "not_authorized": (403, "Only an active administrator can read the ledger"),
    "bad_request": (400, "Check the filters: the kind, the dates (from not after to) and the page size"),
    "not_found": (404, "Creator not found"),
}
_SETTLEMENT_REFUSALS = {**_REFUSALS, "bad_request": (400, "Check the settlement reference and the page size"),
                        "not_found": (404, "Settlement not found")}


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/api/v1/admin/ledger", tags=["ledger"], dependencies=[Depends(_no_store)])


def _creator(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise AuthError(404, "Creator not found", "not_found") from None


def _utc(value: datetime | None) -> datetime | None:
    return None if value is None else (value if value.tzinfo else value.replace(tzinfo=UTC))


async def _read(request: Request, sql: str, args: tuple, refusals: dict = _REFUSALS) -> dict:
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(sql, args)
        row = await cur.fetchone()
    if row["o_result"] != "ok":
        status, message = refusals[row["o_result"]]
        raise AuthError(status, message, row["o_result"])
    return row["o_data"]


@router.get("/creators/{streamer_id}/summary")
async def creator_summary(streamer_id: str, request: Request, current: CurrentUser = Depends(require_admin)) -> dict:
    """A creator's shadow ledger balance BEFORE payout blocks and exclusions (as of now), their ledger totals per kind
    and component in INR paise, and what would still stop a payout of that balance: the payout blocks in force (scope,
    reason, count; no payment id), the batch exclusion (account_missing, account_unverified,
    payout_gate_closed, payout_block or null; the first that applies) and the payout gate per provider (while none is
    ok, the whole batch is refused). held_inr_paise includes foreign donations whose final
    exchange rate is not applied yet (0122), at their provisional rate."""
    return await _read(request, "SELECT o_result, o_data FROM public.ledger_admin_summary(%s, %s)",
                       (current.user.id, _creator(streamer_id)))


@router.get("/creators/{streamer_id}/fee-rates")
async def creator_fee_rates(streamer_id: str, request: Request, limit: int = Query(50, ge=1, le=200),
                            offset: int = Query(0, ge=0, le=100_000),
                            current: CurrentUser = Depends(require_admin)) -> dict:
    """A creator's platform fee history (0102), newest start first, with the default fee and the one in force now, in
    basis points. Each rate: the administrator's id, the reason, the fee before it, and whether a passkey approval is
    recorded (rates set before 0102 may have none)."""
    return await _read(request, "SELECT o_result, o_data FROM public.ledger_admin_creator_rates(%s, %s, %s, %s)",
                       (current.user.id, _creator(streamer_id), limit, offset))


@router.get("/creators/{streamer_id}/fee")
async def creator_fee(streamer_id: str, request: Request, current: CurrentUser = Depends(require_admin)) -> dict:
    """A creator's platform fee now (0154), in basis points: the fee in force and since when (current_source "default"
    with no start when no rate is recorded), the changes scheduled after it (soonest first, at most 50, with their
    total), all read at one database time `as_of`. changes_active is false: owner condition L-FEE-2 has no record yet,
    so a screen shows the fee and offers no change."""
    return await _read(request, "SELECT o_result, o_data FROM public.ledger_admin_creator_fee(%s, %s)",
                       (current.user.id, _creator(streamer_id)))


@router.get("/settlements/{provider}/{settlement_ref}/lines")
async def settlement_lines(provider: Literal["razorpay", "stripe"], settlement_ref: str, request: Request,
                           limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0, le=100_000),
                           current: CurrentUser = Depends(require_admin)) -> dict:
    """One settlement's lines (0155), by line, with the totals per currency over all of them. Fee and tax each carry a
    status: reported (0 included), not_reported_by_provider (amount null; Stripe's tax always) or unverified_historical
    (stored before 0155: amount null, the stored value apart as unverified_stored_minor). A total is given only when
    every line's value is reported. Each line's provider hold and
    HyperChat hold are labelled by source; neither provider gives a hold reason. A HyperChat hold is held while it has a
    reason: a payout block, stopped_by_another_donation (a block of another donation of this creator, not named),
    donation_not_approved or withheld_by_payout_rule (the payout figures' own rule), or an agency commission reason,
    commission_record_missing included. Read only: nothing is released."""
    return await _read(request, "SELECT o_result, o_data FROM public.ledger_admin_settlement_lines(%s, %s, %s, %s, %s)",
                       (current.user.id, provider, settlement_ref, limit, offset), _SETTLEMENT_REFUSALS)


@router.get("/entries")
async def entries(request: Request, streamer_id: str | None = None, kind: LedgerKind | None = None,
                  date_from: datetime | None = None, date_to: datetime | None = None,
                  limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0, le=100_000),
                  current: CurrentUser = Depends(require_admin)) -> dict:
    """Ledger entries, newest first, filtered by creator, kind and posting date (naive dates are UTC)."""
    return await _read(
        request, "SELECT o_result, o_data FROM public.ledger_admin_entries(%s, %s, %s, %s, %s, %s, %s)",
        (current.user.id, _creator(streamer_id) if streamer_id else None, kind, _utc(date_from), _utc(date_to),
         limit, offset))


@router.get("/fx")
async def fx_records(request: Request, streamer_id: str | None = None, limit: int = Query(50, ge=1, le=200),
                     current: CurrentUser = Depends(require_admin)) -> dict:
    """The provisional FX records (0083), unsettled ones first, with the unsettled count and INR total (L-FX-1)."""
    return await _read(request, "SELECT o_result, o_data FROM public.ledger_admin_fx(%s, %s, %s)",
                       (current.user.id, _creator(streamer_id) if streamer_id else None, limit))
