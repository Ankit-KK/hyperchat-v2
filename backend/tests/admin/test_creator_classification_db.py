"""Creator classification (migration 0110, Q-65): an admin marks a named list of creators real or test with one
passkey; only the public figures and the admin list read it. Real app, scratch database, synthetic rows."""

import hashlib
import pathlib
import uuid

import psycopg
import pytest

from tests.agency.test_agency_classification_db import classifier, figures, passkeys  # noqa: F401 (fixture)
from tests.agency.test_agency_commission_rates_db import admin_id, affiliation
from tests.agency.test_agency_portal_db import AGENCY, _routes, owner, portal  # noqa: F401 (portal: the fixture)
from tests.integration import (
    DOMAIN,
    db,
    fixture_db,
    make_donation,
    make_streamer,
    mark_creators,
    new_browser,
    requires_db,
    signed_in,
    update_streamer,
)
from tests.stepup.test_mfa_api import ceremony, consumed

pytestmark = [requires_db, pytest.mark.usefixtures("passkeys")]
C = "/api/v1/admin/creators"
REFUSED = psycopg.errors.InsufficientPrivilege


def target(ids: list[str]) -> str:
    return "creators:" + hashlib.sha256(",".join(sorted(ids)).encode()).hexdigest()


def approval(who: tuple, ids: list[str], value: str) -> dict:
    b, headers, auth = who
    params = {"classification": value, "creators": len(ids)}
    return {**headers, "x-step-up-grant": ceremony(b, headers, auth, "creator.classify", target(ids), params)["grant_id"]}


def send(who: tuple, ids: list[str], value: str, headers: dict, reason: str = "contract on file"):
    return who[0].post(f"{C}/classification", json={"creator_ids": ids, "classification": value, "reason": reason},
                       headers=headers)


def classify(who: tuple, ids: list[str], value: str, reason: str = "contract on file"):
    return send(who, ids, value, approval(who, ids, value), reason)


def events(*ids: str) -> list[tuple]:
    with db() as conn:  # as hyperchat_app: it may read the history
        return conn.execute("SELECT streamer_id::text, previous, classification, actor_user_id::text, grant_id::text, reason "
                            "FROM public.creator_classification_events WHERE streamer_id = ANY(%s::uuid[]) ORDER BY id",
                            (list(ids),)).fetchall()


def creators(name: str, n: int) -> list[str]:
    return [make_streamer(f"authtest-ccl-{name}-{i}") for i in range(n)]


def test_one_approval_marks_exactly_the_named_creators_one_history_row_each(portal):  # noqa: F811
    adm = classifier(portal, "ccl-bulk")
    actor, (a, b, c) = admin_id("ccl-bulk"), creators("bulk", 3)
    assert events(a, b, c) == []  # nothing is classified by itself
    good = approval(adm, [a, b], "test")
    r = send(adm, [b, a], "test", good, " our demo pages ")  # the order does not matter
    assert r.status_code == 200 and r.json() == {"classification": "test", "creator_ids": sorted([a, b])}
    grant = good["x-step-up-grant"]
    assert sorted(events(a, b, c)) == sorted((x, None, "test", actor, grant, "our demo pages") for x in (a, b))
    assert classify(adm, [a], "real", "wrong mark").status_code == 200
    assert [e[1:3] for e in events(a)] == [(None, "test"), ("test", "real")]

    def listed(**params) -> dict:
        r = adm[0].get(C, params={"q": "authtest-ccl-bulk", "limit": 200, **params})
        assert r.json()["total"] == len(r.json()["creators"])
        return {x["id"]: x["classification"] for x in r.json()["creators"]}
    assert listed() == {a: "real", b: "test", c: None}
    assert listed(classification="real") == {a: "real"} and listed(classification="test") == {b: "test"}
    assert listed(classification="unclassified") == {c: None}
    assert adm[0].get(C, params={"classification": "demo"}).status_code in (400, 422)


def test_a_changed_list_value_or_a_second_use_is_refused_and_nothing_is_half_done(portal):  # noqa: F811
    adm = classifier(portal, "ccl-bind")
    a, b, c = creators("bind", 3)
    one_approval = approval(adm, [a, b], "test")
    for ids, value in (([a, b, c], "test"), ([a], "test"), ([a, c], "test"), ([a, b], "real")):
        r = send(adm, ids, value, one_approval)
        assert (r.status_code, r.json()["detail"]) == (403, "mismatch"), (ids, value)
    assert not consumed(one_approval["x-step-up-grant"]) and events(a, b, c) == []
    assert send(adm, [a, b], "test", one_approval).status_code == 200
    assert send(adm, [a, b], "test", one_approval).status_code == 403  # used
    # all or nothing: one unknown creator, or one that has the value already, refuses the list and spends nothing
    for ids, status in (([c, str(uuid.uuid4())], 404), ([c, b], 409)):
        unspent = approval(adm, ids, "test")
        assert send(adm, ids, "test", unspent).status_code == status
        assert not consumed(unspent["x-step-up-grant"]) and events(c) == []
    for body in ({"creator_ids": []}, {"creator_ids": [str(uuid.uuid4()) for _ in range(101)]}, {"creator_ids": "all"},
                 {"creator_ids": [c], "reason": None}, {"creator_ids": [c], "classification": "unclassified"},
                 {"creator_ids": [c], "all": True}):
        sent = {"classification": "test", "reason": "x", **body}
        assert adm[0].post(f"{C}/classification", json=sent, headers=adm[1]).status_code in (400, 422), body
    assert classify(adm, [c, c], "test").status_code == 400
    assert classify(adm, [c], "test", reason=" ").status_code == 400
    assert events(c) == []


def test_a_list_of_one_hundred_is_the_most(portal):  # noqa: F811
    adm = classifier(portal, "ccl-max")
    ids = creators("max", 100)
    assert classify(adm, ids, "real").status_code == 200
    assert len(events(*ids)) == 100 and len({e[4] for e in events(*ids)}) == 1


def test_every_classification_needs_the_administrators_own_passkey_also_in_draft(portal):  # noqa: F811
    from tests.onboarding.conftest import set_enforcement
    (a,) = creators("auth", 1)
    agency_browser, agency_headers, _ = owner(portal, "ccl-auth-ag")
    plain_browser = new_browser(portal)
    plain_headers = signed_in(plain_browser, "ccl-auth-plain" + DOMAIN)
    assert send((agency_browser,), [a], "real", agency_headers).status_code == 401
    assert send((plain_browser,), [a], "real", plain_headers).status_code == 403
    adm, other = classifier(portal, "ccl-auth"), classifier(portal, "ccl-auth2")
    actor, plain = admin_id("ccl-auth"), admin_id("ccl-auth-plain")
    sql = "SELECT public.creator_classify(ARRAY[%s::uuid], %s, 'real', 'a reason')"
    for state in ("draft", "active"):
        set_enforcement(state)
        try:
            r = send(adm, [a], "real", adm[1])
            assert r.status_code == 403, state
            if state == "draft":
                assert (r.json()["reason"], r.json()["step_up"]) == ("step_up_required", {
                    "action": "creator.classify", "target": target([a]),
                    "params": {"classification": "real", "creators": 1}})
                with db() as conn:  # the database refuses on its own, too
                    assert conn.execute(sql, (a, actor)).fetchone()[0] == "step_up_required"
                    assert conn.execute(sql, (a, plain)).fetchone()[0] == "not_authorized"
            else:
                assert r.json()["reason"] == "mfa_required"  # active asks for a passkey sign-in even before that
                with pytest.raises(REFUSED), db() as conn:
                    conn.execute(sql, (a, actor))
        finally:
            set_enforcement("draft")
    theirs = approval(other, [a], "real")["x-step-up-grant"]
    for grant in (str(uuid.uuid4()), theirs):
        assert send(adm, [a], "real", {**adm[1], "x-step-up-grant": grant}).status_code == 403
    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_auth"):
        for stmt in ("DELETE FROM public.creator_classification_events",
                     "UPDATE public.creator_classification_events SET classification = 'real'",
                     "INSERT INTO public.creator_classification_events (streamer_id, classification, actor_user_id, "
                     f"grant_id, reason) VALUES ('{a}', 'real', '{actor}', gen_random_uuid(), 'forged')"):
            with db(role) as conn, pytest.raises(REFUSED):
                conn.execute(stmt)
    for role in ("hyperchat_worker", "hyperchat_auth", "hyperchat_readonly"):
        with db(role) as conn, pytest.raises(REFUSED):
            conn.execute(sql, (a, actor))
    assert events(a) == []
    assert classify(adm, [a], "real").status_code == 200
    for stmt in ("UPDATE public.creator_classification_events SET reason = 'rewritten' WHERE streamer_id = %s",
                 "DELETE FROM public.creator_classification_events WHERE streamer_id = %s"):
        with pytest.raises(psycopg.errors.Error, match="append-only"), fixture_db() as conn:  # the owner, too
            conn.execute(stmt, (a,))


# ── the public figures ─────────────────────────────────────────────────────────

def test_a_creator_counts_only_when_it_and_every_agency_of_it_are_marked_real(portal):  # noqa: F811
    """Every cell of the design's table, for all five figures."""
    solo = make_streamer("authtest-ccl-cell-solo")
    aff, member = affiliation(portal, "ccl-cell")
    with fixture_db() as conn:
        agency_id = conn.execute("SELECT agency_id::text FROM public.agency_affiliations WHERE id = %s", (aff,)).fetchone()[0]
    before = figures()  # the two creators have no donation yet, and no mark

    for sid in (solo, member):
        make_donation(sid, 100, payment="success", moderation="approved")

    def counted() -> int:
        now = figures()
        (n,) = {now[k] - before[k] for k in before}  # the five figures agree
        return n

    def agency(value: str | None, state: str = "pending_identity") -> None:
        with fixture_db() as conn:
            conn.execute("UPDATE public.agencies SET classification = %s WHERE id = %s", (value, agency_id))
            conn.execute("UPDATE public.agency_affiliations SET state = %s WHERE id = %s", (state, aff))

    assert counted() == 0  # not classified, in no agency and in one
    mark_creators([solo], "real")
    assert counted() == 1
    mark_creators([solo], "test")
    assert counted() == 0  # the old donations leave with it
    mark_creators([solo], "real")
    assert counted() == 1  # and come back
    mark_creators([solo], "test")
    for creator_mark, when_agency_real in ((None, 0), ("test", 0), ("real", 1)):
        if creator_mark:
            mark_creators([member], creator_mark)
        for agency_mark, state, expected in ((None, "pending_identity", 0), ("test", "pending_identity", 0),
                                             ("real", "pending_identity", when_agency_real),
                                             ("test", "refused", when_agency_real), (None, "refused", when_agency_real)):
            agency(agency_mark, state)
            assert counted() == expected, (creator_mark, agency_mark, state)


def test_a_terminated_partnership_still_belongs_to_the_agency(portal):  # noqa: F811
    aff, member = affiliation(portal, "ccl-term")
    adm = classifier(portal, "ccl-term-adm")
    mark_creators([member], "real")
    before = figures()["total_interactions"]
    make_donation(member, 100, payment="success", moderation="approved")
    r = adm[0].post(f"/api/v1/admin/agency-affiliations/{aff}/terminate",
                    json={"cause": "admin_decision", "note": "ended"}, headers=adm[1])
    assert r.is_success and figures()["total_interactions"] == before  # the agency is not classified
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET classification = 'real' WHERE id = (SELECT agency_id FROM "
                     "public.agency_affiliations WHERE id = %s)", (aff,))
    assert figures()["total_interactions"] == before + 1


# ── nothing else changes ───────────────────────────────────────────────────────

# whole rows and the money functions, so a new column or rule is covered, too
_UNCHANGED = {
    "creator": "SELECT to_jsonb(t) FROM public.streamers t WHERE id = %s",
    "new donations": "SELECT to_jsonb(public.creator_donation_block(%s))",
    "donations": "SELECT to_jsonb(t) FROM public.donations t WHERE streamer_id = %s",
    "status history": "SELECT to_jsonb(t) FROM public.creator_status_events t WHERE streamer_id = %s",
    "accounting": "SELECT to_jsonb(t) FROM public.donation_accounting_evaluations t JOIN public.donations d "
                  "ON d.id = t.donation_id WHERE d.streamer_id = %s",
    "ledger": "SELECT to_jsonb(t) FROM public.ledger_entries t WHERE streamer_id = %s",
    "fee rates": "SELECT to_jsonb(t) FROM public.ledger_creator_rates t WHERE streamer_id = %s",
    "commission": "SELECT jsonb_build_array(to_jsonb(t), public.agency_commission_block_reason(t.donation_id)) "
                  "FROM public.agency_commission_accruals t WHERE streamer_id = %s",
    "adjustments": "SELECT to_jsonb(t) FROM public.ledger_adjustments t WHERE streamer_id = %s",
    "payout instructions": "SELECT to_jsonb(t) FROM public.ledger_payout_instructions t WHERE streamer_id = %s",
    "partnership": "SELECT to_jsonb(f) FROM public.agency_affiliations f JOIN public.user_signups u "
                   "ON u.id = f.signup_id WHERE u.streamer_id = %s",
    "payout account": "SELECT to_jsonb(t) FROM public.ledger_payout_account_fingerprint(%s) t",
    "payout candidates": "SELECT to_jsonb(t) FROM public.ledger_payout_walk_candidates(now()) t WHERE %s::uuid IS NOT NULL",
    "payout blocks": "SELECT to_jsonb(t) FROM public.payment_payout_block_rows() t WHERE %s::uuid IS NOT NULL",
}


def _state(sid: str) -> dict:
    with fixture_db() as conn:
        return {k: sorted(str(r[0]) for r in conn.execute(sql, (sid,))) for k, sql in _UNCHANGED.items()}


def test_the_mark_changes_nothing_in_checkout_accounting_commission_payouts_or_eligibility(portal):  # noqa: F811
    _, sid = affiliation(portal, "ccl-money")
    make_donation(sid, 100, payment="success", moderation="approved")
    adm, public = classifier(portal, "ccl-money-adm"), new_browser(portal)
    page = "/api/v1/public/streamers/authtest-ccl-money"
    before, seen = _state(sid), [public.get(page + p).json() for p in ("", "/pricing")]
    assert all(before[k] for k in ("creator", "new donations", "donations", "partnership"))
    for value in ("test", "real", "test"):
        assert classify(adm, [sid], value).status_code == 200
        assert _state(sid) == before, value
        assert [public.get(page + p).json() for p in ("", "/pricing")] == seen
        with fixture_db() as conn:  # the trigger every checkout insert passes, with the same answer as before
            assert conn.execute("SELECT public.creator_donation_block(%s)", (sid,)).fetchone()[0] is None


def test_only_the_public_figures_the_reports_and_administrators_read_the_mark(portal):  # noqa: F811
    with fixture_db() as conn:
        readers = {r[0] for r in conn.execute("SELECT proname FROM pg_proc WHERE pronamespace = 'public'::regnamespace "
                                              "AND prosrc ~ 'creator_classification_events'")}
        views = conn.execute("SELECT count(*) FROM pg_views WHERE definition ~ 'creator_classification_events'").fetchone()[0]
    # 9021: the platform report prints real, test and unclassified figures apart (owner, 2026-12-23)
    assert readers == {"creator_classify", "report_build_platform"} and views == 0
    app_dir = pathlib.Path(__file__).resolve().parents[2] / "app"
    users = {p.relative_to(app_dir).as_posix() for p in app_dir.rglob("*.py")
             if "creator_classification_events" in p.read_text(encoding="utf-8")}
    assert users == {"admin/audit_log.py", "admin/repository.py", "public/repository.py"}


def test_no_creator_agency_or_public_answer_shows_the_mark(portal):  # noqa: F811
    aff, sid = affiliation(portal, "ccl-seen")
    creator = new_browser(portal)
    signed_in(creator, "ccl-seen-own" + DOMAIN)
    update_streamer(sid, user_id=admin_id("ccl-seen-own"))
    agency, agency_headers, _ = owner(portal, "ccl-seen-ag")
    assert classify(classifier(portal, "ccl-seen-adm"), [sid], "test").status_code == 200
    slug, zero = "authtest-ccl-seen", "00000000-0000-"
    answered = []
    for b, prefix, headers in ((creator, "/api/v1/dashboard", {}), (creator, "/api/v1/me", {}),
                               (agency, "/api/v1/agency", AGENCY), (new_browser(portal), "/api/v1/public", {})):
        paths = []
        for method, path in _routes(portal, lambda p, prefix=prefix: p.startswith(prefix)):
            if method == "GET":
                head, _, tail = path.partition("/streamers/")
                paths.append(f"{head}/streamers/{slug}" + ("/" + tail.partition("/")[2] if "/" in tail else "")
                             if tail.startswith(zero) else path)
        ok = [r for r in (b.get(p, headers=headers) for p in paths) if r.status_code == 200]
        assert len(ok) >= 2, (prefix, paths)
        answered += ok
    assert not any("classif" in r.text for r in answered)
