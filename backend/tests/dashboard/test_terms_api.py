"""G5 legal documents on the registry (migration 0091): GET /api/v1/me/terms, POST /accept and /acknowledge, and the
backend gate on creator routes, against the scratch database (its registry holds the test versions that
tests.integration.legal_registry publishes; registry semantics themselves are tested on a fresh copy in tests/legal)."""

import hashlib

import pytest

from app.legal.access import USER_AGENT_MAX
from tests.integration import (
    DOMAIN,
    LEGAL_TEST_VERSION,
    ORIGIN,
    db,
    fixture_db,
    legal_registry,
    login,
    make_streamer,
    make_user,
    new_browser,
    requires_db,
    signed_in,
    update_streamer,
)

pytestmark = requires_db
T = "/api/v1/me/terms"
KINDS = {"creator_terms": "accepted", "privacy_policy": "acknowledged", "refund_policy": "acknowledged"}
ROUTE = {"accepted": f"{T}/accept", "acknowledged": f"{T}/acknowledge"}


def current() -> dict:
    """The scratch registry's current creator documents: key -> (version, sha256)."""
    legal_registry()
    with db() as conn:
        rows = conn.execute("SELECT document_key, version, sha256 FROM public.legal_status(gen_random_uuid(), "
                            "'creator')").fetchall()
    assert {r[0] for r in rows} == set(KINDS) and all(r[1] for r in rows)
    return {k: (v, h) for k, v, h in rows}


def body(key: str, docs: dict, **over) -> dict:
    version, digest = docs[key]
    return {"document_key": key, "version": version, "sha256": digest, **over}


def records(email: str) -> list[tuple]:
    with db() as conn:
        return conn.execute("SELECT a.document_key, a.action, a.user_agent FROM public.legal_acceptances a "
                            "JOIN public.users u ON u.id = a.user_id WHERE u.email = %s ORDER BY a.id",
                            (email,)).fetchall()


def fresh(app, email: str) -> dict:
    """A signed-in account WITHOUT any record (the gate's subject)."""
    return signed_in(app, email, legal=False)


def test_status_lists_the_current_documents_until_each_is_recorded(app):
    docs = current()
    email = "creator" + DOMAIN
    headers = fresh(app, email)
    r = app.get(T)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    status = r.json()
    assert status["is_admin"] is False and status["complete"] is False
    assert {d["document_key"]: (d["action"], d["version"], d["sha256"], d["satisfied"]) for d in status["documents"]} \
        == {k: (a, *docs[k], False) for k, a in KINDS.items()}
    assert all(set(d) == {"document_key", "action", "version", "sha256", "public_path", "published_at",
                          "effective_at", "satisfied"} for d in status["documents"])
    for i, (key, action) in enumerate(KINDS.items()):
        for _ in range(2):  # idempotent
            r = app.post(ROUTE[action], json=body(key, docs), headers={**headers, "user-agent": "legal-browser/1.0"})
            assert r.status_code == 200 and r.headers["cache-control"] == "no-store", r.text
        assert r.json()["complete"] is (i == len(KINDS) - 1)
    assert records(email) == [(k, a, "legal-browser/1.0") for k, a in KINDS.items()]
    assert sum("legal_accepted" in rec for rec in app.app_state.log_capture.records) == 1
    assert sum("legal_acknowledged" in rec for rec in app.app_state.log_capture.records) == 2


@pytest.mark.parametrize("change", [{"version": "2025-01-01"}, {"version": "latest"},
                                    {"sha256": hashlib.sha256(b"another text").hexdigest()}])
def test_only_the_current_version_and_hash_can_be_recorded(app, change):
    docs = current()
    email = "picky" + DOMAIN
    headers = fresh(app, email)
    r = app.post(f"{T}/accept", json=body("creator_terms", docs, **change), headers=headers)
    assert r.status_code == 409 and r.json()["code"] == "legal_version_mismatch"
    assert r.headers["cache-control"] == "no-store" and records(email) == []


def test_each_document_has_its_own_action(app):
    docs = current()
    email = "action" + DOMAIN
    headers = fresh(app, email)
    for key, wrong in (("creator_terms", "acknowledged"), ("privacy_policy", "accepted"), ("refund_policy", "accepted")):
        r = app.post(ROUTE[wrong], json=body(key, docs), headers=headers)
        assert (r.status_code, r.json()["code"]) == (409, "legal_wrong_action")
    r = app.post(f"{T}/accept", json=body("creator_terms", docs, document_key="viewer_terms"), headers=headers)
    assert r.status_code == 409 and r.json()["code"] in ("legal_version_mismatch", "legal_not_published")
    r = app.post(f"{T}/accept", json=body("creator_terms", docs, document_key="nope"), headers=headers)
    assert (r.status_code, r.json()["code"]) == (404, "legal_document_unknown")
    assert records(email) == []


def test_a_legacy_acceptance_counts_for_nothing(app):
    current()
    email = "old" + DOMAIN
    fresh(app, email)
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.terms_acceptances (user_id, accepted_version) SELECT id, '2026-07-03' "
                     "FROM public.users WHERE email = %s", (email,))
    assert app.get(T).json()["complete"] is False


def test_admins_are_never_asked(app):
    current()
    signed_in(app, "boss" + DOMAIN, role="admin")
    status = app.get(T).json()
    assert status["is_admin"] is True and status["complete"] is True


@pytest.mark.parametrize("payload", [{}, {"document_key": "creator_terms", "version": "v"},
                                     {"document_key": "creator_terms", "version": 1, "sha256": "0" * 64},
                                     {"document_key": "creator_terms", "version": "v", "sha256": "A" * 64},
                                     {"document_key": "creator_terms", "version": "v", "sha256": "0" * 63},
                                     {"document_key": "x" * 41, "version": "v", "sha256": "0" * 64},
                                     {"document_key": "creator_terms", "version": "v", "sha256": "0" * 64,
                                      "user_id": "x"},
                                     {"document_key": "creator_terms", "version": "v", "sha256": "0" * 64,
                                      "accepted_at": "2099-01-01"}])
def test_body_validation(app, payload):
    email = "body" + DOMAIN
    headers = fresh(app, email)
    for url in ROUTE.values():
        r = app.post(url, json=payload, headers=headers)
        assert r.status_code == 422 and r.headers["cache-control"] == "no-store"
    assert records(email) == []


def test_records_need_a_session_and_csrf(app):
    docs = current()
    anonymous = new_browser(app)
    for method, url in (("GET", T), ("POST", f"{T}/accept"), ("POST", f"{T}/acknowledge")):
        r = anonymous.request(method, url, json=body("creator_terms", docs), headers=ORIGIN)
        assert (r.status_code, r.json()) == (401, {"error": "Not signed in"}) and r.headers["cache-control"] == "no-store"
    email = "csrf" + DOMAIN
    headers = fresh(app, email)
    for bad in (ORIGIN, {**headers, "x-csrf-token": "wrong"}, {**headers, "origin": "https://evil.invalid"}):
        assert app.post(f"{T}/accept", json=body("creator_terms", docs), headers=bad).status_code == 403
    assert records(email) == []
    with fixture_db() as conn:
        conn.execute("UPDATE public.users SET is_active = false WHERE email = %s", (email,))
    assert app.get(T).status_code == 401


def test_user_agent_is_truncated(app):
    docs = current()
    email = "agent" + DOMAIN
    headers = fresh(app, email)
    app.post(f"{T}/accept", json=body("creator_terms", docs), headers={**headers, "user-agent": "a" * 900})
    assert records(email) == [("creator_terms", "accepted", "a" * USER_AGENT_MAX)]


# ── the gate ─────────────────────────────────────────────────────────────────────────────────────────────────

def owner_of(email: str) -> str:
    with db() as conn:
        return conn.execute("SELECT id::text FROM public.users WHERE email = %s", (email,)).fetchone()[0]


def test_creator_routes_refuse_until_every_document_is_recorded(app):
    docs = current()
    email = "gate" + DOMAIN
    headers = fresh(app, email)
    make_streamer("authtest-gate", user_id=owner_of(email))
    settings = "/api/v1/dashboard/streamers/authtest-gate/settings"
    r = app.get(settings)
    assert r.status_code == 403 and r.headers["cache-control"] == "no-store"
    refused = r.json()
    assert refused["code"] == "legal_acceptance_required"
    assert {d["document_key"]: d["version"] for d in refused["outstanding"]} == {k: docs[k][0] for k in KINDS}
    assert app.patch(settings, json={"goal_overlay_id": 1}, headers=headers).status_code == 403
    # the open routes stay open
    assert app.get(T).status_code == 200 and app.get("/api/v1/me/onboarding").status_code == 200
    assert app.get("/api/v1/me/streamers").status_code == 200 and app.get("/api/v1/me/kyc").status_code != 403
    assert app.get("/api/v1/auth/session").status_code == 200
    for i, (key, action) in enumerate(list(KINDS.items())[:-1]):
        app.post(ROUTE[action], json=body(key, docs), headers=headers)
        r = app.get(settings)
        assert r.status_code == 403 and len(r.json()["outstanding"]) == len(KINDS) - 1 - i  # still refused
    key, action = list(KINDS.items())[-1]
    app.post(ROUTE[action], json=body(key, docs), headers=headers)
    assert app.get(settings).status_code == 200
    assert app.patch(settings, json={"goal_overlay_id": 1}, headers=headers).status_code == 200


def test_a_linked_account_needs_its_own_records(app):
    email = "linkowner" + DOMAIN
    make_user(email)  # the owner has its records
    sid = make_streamer("authtest-linked", user_id=owner_of(email))
    make_user("linked" + DOMAIN, streamer_id=sid, legal=False)
    browser = new_browser(app)
    assert login(browser, "linked" + DOMAIN).status_code == 200
    r = browser.get("/api/v1/dashboard/streamers/authtest-linked/settings")
    assert r.status_code == 403 and r.json()["code"] == "legal_acceptance_required"
    owner = new_browser(app)
    assert login(owner, email).status_code == 200
    assert owner.get("/api/v1/dashboard/streamers/authtest-linked/settings").status_code == 200


def test_a_suspended_creators_owner_is_gated_like_any_other(app):
    docs = current()
    email = "suspended" + DOMAIN
    headers = fresh(app, email)
    update_streamer(make_streamer("authtest-suspended", user_id=owner_of(email)), status="suspended")
    settings = "/api/v1/dashboard/streamers/authtest-suspended/settings"
    # the list the dashboard's legal screen decides on still names a suspended page
    assert [s["slug"] for s in app.get("/api/v1/me/streamers").json()["streamers"]] == ["authtest-suspended"]
    r = app.get(settings)
    assert (r.status_code, r.json()["code"]) == (403, "legal_acceptance_required")
    for key, action in KINDS.items():
        assert app.post(ROUTE[action], json=body(key, docs), headers=headers).status_code == 200
    assert app.get(settings).status_code == 200


def test_an_account_with_no_creator_page_is_never_refused_for_legal_reasons(app):
    current()
    fresh(app, "nopage" + DOMAIN)
    make_streamer("authtest-someone-else")  # a page that is not this account's
    r = app.get(T)
    assert r.status_code == 200 and r.json()["complete"] is False  # nothing recorded, and nothing below asks for it
    assert app.get("/api/v1/me/streamers").json() == {"is_admin": False, "streamers": []}
    assert app.get("/api/v1/auth/session").status_code == 200
    assert app.get("/api/v1/me/kyc").status_code != 403
    # what it cannot open is refused for membership, never for the missing records
    for path in ("/api/v1/me/onboarding", "/api/v1/dashboard/streamers/authtest-someone-else/settings"):
        r = app.get(path)
        assert r.status_code == 403 and "legal" not in r.text, (path, r.text)
