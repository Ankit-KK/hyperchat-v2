import ipaddress

from fastapi import APIRouter, Request

from app.auth.dependencies import client_ip
from app.core.config import get_settings
from app.core.proxy import forwarded

router = APIRouter(tags=["health"])


def _is_loopback(ip: str | None) -> bool:
    try:
        return ipaddress.ip_address(ip or "").is_loopback
    except ValueError:
        return False


@router.get("/health")
async def health(request: Request) -> dict:
    """Liveness: always 200 while the process is up; reports database reachability separately.

    Security audit F5: the public answer is only the status and the database reachability. Release, environment
    and database label are for the deploy checks on the server itself (curl --unix-socket /run/<unit>.sock
    http://localhost/health). Only nginx and root can open that socket (app.core.proxy): a request nginx forwards
    carries the address nginx appended, so a forged header cannot make it look local, and it is never local at all,
    even when that address is 127.0.0.1 (a client on this machine connecting to nginx, run-6 NV6-1)."""
    settings = get_settings()
    db_status = await request.app.state.db.ping()
    if forwarded(request.scope) or not _is_loopback(client_ip(request)):
        return {"status": "ok", "database": {"status": db_status}}
    return {
        "status": "ok",
        "service": "hyperchat-api",
        "release": settings.release,
        "environment": settings.app_env,
        "database": {"label": settings.db_label, "status": db_status, "pools": request.app.state.db.stats()},
    }
