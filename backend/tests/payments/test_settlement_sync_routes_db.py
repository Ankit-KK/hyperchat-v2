"""A5 settlement sync (migration 0099) over HTTP: only a signed-in admin reaches the routes; the manual trigger needs a
real passkey grant for exactly this provider even in draft; it only records a request (no provider call); a second
request while one is pending answers already_requested and spends no grant; the status view lists the request."""

import uuid

import pytest

from app.routers import ledger_settlement_sync as routes
from tests.integration import DOMAIN, ORIGIN, fixture_db, new_browser, requires_db, signed_in
from tests.payments.test_payout_batches_db import policy  # noqa: F401 (the fixture)
from tests.payments.test_settlement_sync_db import _clean, _switched_on  # noqa: F401 (the autouse fixtures)
from tests.stepup.test_mfa_api import admin_browser, api, ceremony, consumed, enroll  # noqa: F401 (api: the fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env")]
URL = "/api/v1/admin/ledger/settlements/sync"
ACTION = "ledger.settlement.sync"


def _requests() -> int:
    with fixture_db() as conn:
        return conn.execute("SELECT count(*) FROM public.ledger_settlement_sync_requests").fetchone()[0]


def test_only_a_signed_in_admin_reaches_the_sync_routes(api):
    anonymous = new_browser(api)
    assert anonymous.post(URL, headers=ORIGIN, json={"provider": "all"}).status_code == 401
    assert anonymous.get(URL).status_code == 401
    user = new_browser(api)
    uh = signed_in(user, "sync-user" + DOMAIN, role="user")
    assert user.post(URL, headers=uh, json={"provider": "all"}).status_code == 403
    assert user.get(URL).status_code == 403
    b, headers = admin_browser(api, "sync-list")
    view = b.get(URL).json()
    assert view["discrepancies"] == [] and [(p["provider"], p["last_run_at"], p["request_pending"])
                                            for p in view["providers"]] == [("razorpay", None, False),
                                                                            ("stripe", None, False)]
    assert b.post(URL, headers=headers, json={"provider": "paypal"}).status_code == 422
    assert _requests() == 0


def test_the_manual_trigger_needs_a_grant_for_this_provider_and_only_records_a_request(api):
    b, headers = admin_browser(api, "sync-req")
    auth = enroll(api, b, headers, "sync-req" + DOMAIN)
    r = b.post(URL, headers=headers, json={"provider": "razorpay"})
    assert (r.status_code, r.json()["reason"]) == (403, "step_up_required")
    r = b.post(URL, headers={**headers, "x-step-up-grant": str(uuid.uuid4())}, json={"provider": "razorpay"})
    assert r.status_code == 403 and _requests() == 0  # a forged grant
    wrong = ceremony(b, headers, auth, ACTION, "settlement-sync:stripe", {"provider": "stripe"})["grant_id"]
    r = b.post(URL, headers={**headers, "x-step-up-grant": wrong}, json={"provider": "razorpay"})
    assert (r.status_code, r.json()["detail"]) == (403, "mismatch") and not consumed(wrong) and _requests() == 0
    good = ceremony(b, headers, auth, ACTION, "settlement-sync:razorpay", {"provider": "razorpay"})["grant_id"]
    r = b.post(URL, headers={**headers, "x-step-up-grant": good}, json={"provider": "razorpay"})
    assert r.status_code == 202, r.text
    assert r.json()["result"] == "requested" and consumed(good) and _requests() == 1
    again = ceremony(b, headers, auth, ACTION, "settlement-sync:razorpay", {"provider": "razorpay"})["grant_id"]
    r = b.post(URL, headers={**headers, "x-step-up-grant": again}, json={"provider": "razorpay"})
    assert (r.status_code, r.json()["result"]) == (200, "already_requested")
    assert not consumed(again) and _requests() == 1  # the pending request is reused; the grant stays unspent
    view = b.get(URL).json()
    assert [(p["provider"], p["request_pending"], p["last_success_at"]) for p in view["providers"]] == [
        ("razorpay", True, None), ("stripe", False, None)]


SWITCH_URL = URL + "/switch"
SWITCH = "ledger.settlement.sync.switch"


def test_only_the_owner_switches_the_sync_and_only_with_a_grant_for_exactly_this_change(api, policy):  # noqa: F811
    """0131 over HTTP: no grant, 403; a grant before the owner's account is recorded, 409 owner_unset and the grant
    stays unspent; the owner's grant for exactly this change switches it, and the status view shows it."""
    b, headers = admin_browser(api, "sync-own")
    auth = enroll(api, b, headers, "sync-own" + DOMAIN)
    body = {"provider": "stripe", "enabled": False, "reason": "test: the owner turns stripe off"}
    r = b.post(SWITCH_URL, headers=headers, json=body)
    assert (r.status_code, r.json()["reason"]) == (403, "step_up_required")
    assert b.post(SWITCH_URL, headers=headers, json={**body, "reason": "short"}).status_code == 422
    early = ceremony(b, headers, auth, SWITCH, "settlement-sync-switch:stripe", body)["grant_id"]
    r = b.post(SWITCH_URL, headers={**headers, "x-step-up-grant": early}, json=body)
    assert (r.status_code, r.json()["code"]) == (409, "owner_unset") and not consumed(early), r.text
    with fixture_db() as conn:
        uid = conn.execute("SELECT id::text FROM public.users WHERE email = %s", ("sync-own" + DOMAIN,)).fetchone()[0]
    policy(uid)
    good = ceremony(b, headers, auth, SWITCH, "settlement-sync-switch:stripe", body)["grant_id"]
    r = b.post(SWITCH_URL, headers={**headers, "x-step-up-grant": good}, json=body)
    assert r.status_code == 200 and r.json()["result"] == "set" and consumed(good), r.text
    view = {p["provider"]: p for p in b.get(URL).json()["providers"]}
    assert (view["stripe"]["enabled"], view["razorpay"]["enabled"], view["stripe"]["credentials"]) == (
        False, True, "unknown")


def test_an_ended_session_is_answered_403_by_the_switch_and_the_request():
    """An answer missing from the route's table would be a 500."""
    assert routes._SWITCH_REFUSALS["not_authorized"][0] == routes._REFUSALS["not_authorized"][0] == 403
