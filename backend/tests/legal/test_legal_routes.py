"""Rule 7 (migration 0091): every route a signed-in creator account reaches is gated by its legal records, except the
named open ones. Every route of the app is walked: a new route that reads a session fails here until it is classified
(gated through require_streamer_access, or added to OPEN with the coordinator's answer)."""

import inspect

from app.authz.dependencies import require_streamer_access
from app.auth.dependencies import optional_user, require_user
from app.legal import access
from app.main import app

# Open without acceptance (rule 7 and the coordinator's answers of 2026-12-08: /me/streamers and /me/kyc open).
OPEN = {
    ("GET", "/api/v1/auth/session"), ("POST", "/api/v1/auth/logout"), ("POST", "/api/v1/auth/logout-all"),
    ("POST", "/api/v1/auth/password/change"),
    ("GET", "/api/v1/me/terms"), ("POST", "/api/v1/me/terms/accept"), ("POST", "/api/v1/me/terms/acknowledge"),
    ("GET", "/api/v1/me/onboarding"), ("GET", "/api/v1/me/streamers"),
    ("GET", "/api/v1/me/kyc"), ("POST", "/api/v1/me/kyc/session"), ("POST", "/api/v1/me/kyc/pan-acknowledgement"),
}
# A session read inside the handler, gated there (app.realtime.auth.authorize_session; tests/realtime).
MANUAL = {("POST", "/api/v1/realtime/pusher/auth")}
ADMIN = {"require_admin", "require_admin_enrolling"}
SESSION_IN_BODY = ("optional_user(", "require_user(", "session_cookie_name")


def _flat(routes):
    for r in routes:
        if hasattr(r, "effective_candidates"):  # FastAPI 0.14x: an included router
            yield from _flat(r.effective_candidates())
        else:
            yield r


def _calls(dep):
    yield dep.call
    for d in dep.dependencies:
        yield from _calls(d)


def routes():
    for r in _flat(app.routes):
        dep = getattr(r, "dependant", None)
        if dep is None:
            continue
        for method in sorted(getattr(r, "methods", None) or {"WS"}):
            yield method, r.path, set(_calls(dep)), r.endpoint


def test_every_session_route_is_gated_or_named_open():
    gated, open_, manual = set(), set(), set()
    for method, path, calls, endpoint in routes():
        key = (method, path)
        names = {getattr(c, "__name__", "") for c in calls}
        if require_streamer_access in calls:
            gated.add(key)
        elif names & ADMIN:
            continue  # administrators acting as administrators are not asked (rule 6)
        elif require_user in calls or optional_user in calls:
            open_.add(key)
        elif not path.startswith("/api/v1/auth/") and any(s in inspect.getsource(endpoint) for s in SESSION_IN_BODY):
            manual.add(key)
    assert open_ == OPEN, "classify the new session route (gate it, or ask the coordinator before adding it to OPEN)"
    assert manual == MANUAL
    assert len(gated) > 30 and all(p.startswith(("/api/v1/dashboard/streamers/{streamer}", "/api/v1/streamers/{streamer}"))
                                   for _, p in gated), sorted(gated)


def test_the_gate_lives_in_the_shared_check():
    src = inspect.getsource(require_streamer_access)
    assert "require_legal_acceptance(request, current.user)" in src and 'via == "admin"' in src
    realtime = inspect.getsource(__import__("app.realtime.auth", fromlist=["x"]).RealtimeService.authorize_session)
    assert "require_legal" in realtime and "legal_unchecked" in realtime


def test_money_paths_never_read_the_gate():
    """Rule 9: donations, webhooks, accounting, ledger, payouts, OBS delivery and the worker use nothing legal; only the
    creator access path, the dashboard channel (its sign-in and its delivery list) and the app wiring do."""
    import pathlib

    root = pathlib.Path(access.__file__).resolve().parents[1]
    texts = {str(p.relative_to(root)).replace("\\", "/"): p.read_text(encoding="utf-8")
             for p in root.rglob("*.py") if "legal" not in p.parts}
    gate = sorted(f for f, t in texts.items() if "app.legal.access" in t or "app.legal import access" in t
                  or "public.legal_status" in t or "public.legal_activation_block" in t)
    assert gate == ["authz/dependencies.py", "main.py", "onboarding/checklist.py", "realtime/auth.py",
                    "realtime/payloads.py", "routers/dashboard.py", "routers/realtime.py"], gate
    # L-C (0092): the checkout path reads only the Viewer Interaction Terms (app.legal.viewer), never the creator gate
    checkout = sorted(f for f, t in texts.items() if "app.legal.viewer" in t or "app.legal import viewer" in t)
    assert checkout == ["launch_gate.py", "payments/models.py", "payments/repository.py", "routers/public.py"], checkout
