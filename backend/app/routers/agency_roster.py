"""The agency's creator roster (Partner Program 11.12): GET /api/v1/agency/creators. See app.agency.roster.

Agency session, agency origin; the portal's restricted allow-list does not list it, so a restricted agency gets 403.
The key of a row is the invitation that created the partnership (the handle the portal already holds and the one a
termination request uses). Responses are no-store.
"""

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row

from app.agency.auth import AgencyPrincipal, require_agency
from app.agency.roster import COUNT_SQL, ROSTER_SQL

router = APIRouter(prefix="/api/v1/agency", tags=["agency"])


@router.get("/creators")
async def list_creators(request: Request, limit: int = Query(50, ge=1, le=200),
                        offset: int = Query(0, ge=0, le=100_000),
                        principal: AgencyPrincipal = Depends(require_agency)) -> JSONResponse:
    """This agency's creators, newest partnership first: display name, onboarding state and partnership state with the
    dates. Never a donation or any money figure, a KYC detail, a reason or another agency's creator; a partnership
    still in review or refused shows no name (an existing creator's identity is never revealed)."""
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(ROSTER_SQL, (principal.agency_id, limit, offset))
        rows = await cur.fetchall()
        await cur.execute(COUNT_SQL, (principal.agency_id,))
        total = (await cur.fetchone())["count"]
    creators = [{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in row.items()} for row in rows]
    return JSONResponse({"creators": creators, "total": total}, headers={"Cache-Control": "no-store"})
