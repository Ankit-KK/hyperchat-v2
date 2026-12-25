"""The routes of migration 0125: the administrator's reserves, adjustments and confirmation, and the creator's own read. The
rules themselves are tested in test_creator_reserves_db.py."""

import pytest

from tests.integration import DOMAIN, db, fixture_db, login, make_user, new_browser, requires_db
from tests.payments.owner_records import adjust_values, forget_records, recorded_owner, reserve_values
from tests.payments.test_payout_batches_db import _admin_session, _creator, api  # noqa: F401 (api: the fixture)
from tests.stepup.test_mfa_api import ceremony
from tests.stepup.test_sec_a_f_db import GRANT

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
A = "/api/v1/admin"


@pytest.fixture(autouse=True)
def _records():
    forget_records()
    yield
    forget_records()


def _send(session, path: str, body: dict, action: str, target: str, params: dict):
    b, h, auth, _ = session
    grant = ceremony(b, h, auth, action, target, params)["grant_id"]
    return b.post(A + path, json=body, headers={**h, GRANT: grant})


def _reserve(session, sid: str, **kw):
    body = reserve_values(**kw)
    return _send(session, f"/ledger/creators/{sid}/reserves", body, "ledger.creator.reserve", f"creator-reserve:{sid}", body)


def test_the_owner_sets_and_reads_a_reserve(api):  # noqa: F811
    sid, _ = _creator()
    session = b, h, *_, uid = _admin_session(api, "resapi")
    with recorded_owner(uid):
        r = b.post(f"{A}/ledger/creators/{sid}/reserves", json=reserve_values(), headers=h)  # no passkey, even in draft
        assert (r.status_code, r.json()["reason"]) == (403, "step_up_required"), r.text
        r = _reserve(session, sid)
        assert r.status_code == 201 and r.headers["cache-control"] == "no-store", r.text
        first = r.json()
        assert (first["result"], first["exported_batches"]) == ("recorded", [])
        r = _reserve(session, sid)
        assert (r.status_code, r.json()["code"]) == (409, "previous_mismatch"), r.text
        r = _reserve(session, sid, kind="amount", rate_bp=None, amount_inr_paise=4000)
        assert r.status_code == 201, r.text
    for path in ("/ledger/reserves", f"/ledger/creators/{sid}/reserves"):
        r = b.get(A + path)
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store", r.text
        assert sorted((x["kind"], x["rate_bp"], x["amount_inr_paise"]) for x in r.json()["reserves"]) == [
            ("amount", None, 4000), ("rate", 2500, None)]
    assert b.get(f"{A}/ledger/creators/00000000-0000-4000-8000-000000000125/reserves").status_code == 404
    r = b.post(f"{A}/ledger/creators/{sid}/reserves", json=reserve_values(rate_bp=None), headers=h)
    assert r.status_code == 422, r.text


def test_the_same_adjustment_again_answers_with_the_first_one(api):  # noqa: F811
    sid, _ = _creator()
    session = b, *_, uid = _admin_session(api, "adjapi")
    body = adjust_values("adjustment", -1000)

    def send(b_: dict):
        return _send(session, f"/ledger/creators/{sid}/adjustments", b_, "ledger.creator.adjustment",
                     f"creator-adjustment:{sid}", {**{k: v for k, v in b_.items() if k != "covers"}, "currency": "INR",
                                                    "covers_sha256": None})
    with recorded_owner(uid):
        first, again = send(body), send(body)
        assert (first.status_code, again.status_code) == (201, 200), (first.text, again.text)
        assert again.json() == {"result": "already_recorded", "id": first.json()["id"]}
        r = send({**body, "amount_inr_paise": -5})
        assert r.status_code == 409 and r.json()["code"] == "evidence_already_used" and str(first.json()["id"]) in r.text
        assert send({**body, "amount_inr_paise": -5, "follows": first.json()["id"]}).status_code == 201
    listed = b.get(f"{A}/ledger/creators/{sid}/adjustments").json()
    assert (listed["total"], [a["amount_inr_paise"] for a in listed["adjustments"]]) == (2, [-5, -1000])


def test_the_owner_confirms_what_the_page_shows(api):  # noqa: F811
    session = b, *_, uid = _admin_session(api, "confapi")

    def confirm(state: dict):
        params = {k: state[k] for k in ("fingerprint_sha256", "reserve_steps", "adjustments", "exports", "exported_voids")} | {
            "reason": "test: compared with the register", "evidence_ref": "ticket", "evidence_sha256": "a" * 64}
        return _send(session, "/payouts/restore-confirmation", {**params, "database": state["database"]},
                     "ledger.payout.restore_confirm", f"payout-restore:{state['database']}", params)
    state = b.get(f"{A}/payouts/restore-confirmation").json()
    assert (state["confirmed"], state["intact"], state["last_confirmed_at"]) == (False, True, None)
    with recorded_owner(uid):
        r = confirm({**state, "adjustments": 1})
        assert (r.status_code, r.json()["code"]) == (409, "records_changed"), r.text
        assert b.get(f"{A}/payouts/restore-confirmation").json()["confirmed"] is False
        assert confirm(state).status_code == 201
    assert b.get(f"{A}/payouts/restore-confirmation").json()["confirmed"] is True


def test_only_an_administrator_reaches_the_owner_pages(api):  # noqa: F811
    email = "res-nobody" + DOMAIN
    make_user(email)
    b = new_browser(api)
    assert login(b, email).status_code == 200
    for path in ("/ledger/reserves", "/payouts/restore-confirmation"):
        assert b.get(A + path).status_code == 403
        assert new_browser(api).get(A + path).status_code == 401


def test_the_creator_and_a_linked_account_read_their_own_reserve_and_nobody_else(api):  # noqa: F811
    sid, owner_id = _creator()
    session = _admin_session(api, "ownapi")
    with db() as conn:
        slug = conn.execute("SELECT streamer_slug FROM public.streamers WHERE id = %s", (sid,)).fetchone()[0]
    with fixture_db() as conn:
        email = conn.execute("SELECT email::text FROM public.users WHERE id = %s", (owner_id,)).fetchone()[0]
    linked, other = "res-linked" + DOMAIN, "res-other" + DOMAIN
    make_user(linked, streamer_id=sid)
    make_user(other)
    url = f"/api/v1/dashboard/streamers/{slug}/reserves"
    with recorded_owner(session[3]):
        assert _reserve(session, sid).status_code == 201
    for who, status in ((email, 200), (linked, 200), (other, 403)):
        b = new_browser(api)
        assert login(b, who).status_code == 200
        r = b.get(url)
        assert r.status_code == status, (who, r.text)
        if status == 200:
            assert r.headers["cache-control"] == "no-store"
            own, = r.json()["reserves"]
            assert set(own) == {"kind", "amount_inr_paise", "rate_bp", "applies_to", "since", "changed_at", "reason",
                                "release_condition", "review_on", "review_overdue"}
            assert own["reason"] == "test: what the creator reads" and "internal" not in r.text and "ticket-" not in r.text
    assert new_browser(api).get(url).status_code == 401
