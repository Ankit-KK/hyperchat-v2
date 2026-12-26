"""The agency's agreements (Partner Program 11.13): GET /api/v1/agency/agreements. See app.agency.agreements.

Agency session, agency origin, access 'full' (a restricted agency gets 403). The key of a row is the invitation that
created the partnership, as in the roster. No-store.
"""

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row

from app.agency.agreements import AGREEMENTS_SQL, COUNT_SQL, agreement_view
from app.agency.auth import AgencyPrincipal, require_agency

router = APIRouter(prefix="/api/v1/agency", tags=["agency"])


@router.get("/agreements")
async def list_agreements(request: Request, limit: int = Query(50, ge=1, le=200),
                          offset: int = Query(0, ge=0, le=100_000),
                          principal: AgencyPrincipal = Depends(require_agency)) -> JSONResponse:
    """The agency's own agreements, newest first: what each creator accepted (version, SHA-256 of the text, when) and the
    approved commission rate per creator (the one in force and the schedule). Never a margin, cost, ceiling, reason or
    donation figure; a partnership in review or refused is not listed."""
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(AGREEMENTS_SQL, (principal.agency_id, limit, offset))
        rows = await cur.fetchall()
        await cur.execute(COUNT_SQL, (principal.agency_id,))
        total = (await cur.fetchone())["count"]
    return JSONResponse({"agreements": [agreement_view(r) for r in rows], "total": total},
                        headers={"Cache-Control": "no-store"})
