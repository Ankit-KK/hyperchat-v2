"""Partner Program (0068): the admin-negotiated commission-rate store. Nothing accrues here. These tests prove the store
refuses every rate while OD-P8 (the ceiling) is undecided, applies L-AGENCY-1 (recommendation (a)) against the REAL
per-creator platform fee of the shared ledger (L-FEE-1, 0067) effective-dated from the commission's start, and keeps
rates prospective and immutable."""

from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from tests.agency.test_agency_invitations_db import application, invite, redeem
from tests.agency.test_agency_portal_db import owner, portal  # noqa: F401 (portal: the fixture)
from tests.integration import DOMAIN, ORIGIN, db, fixture_db, make_streamer, make_user, new_browser, requires_db, \
    signed_in
from tests.payments.test_ledger_db import _rate_set
from tests.stepup.test_stepup_db import approver

pytestmark = requires_db
AFF = "/api/v1/admin/agency-affiliations"
REFUSED = psycopg.errors.InsufficientPrivilege


def _mobile(local: str) -> str:
    return f"+91 97{sum(map(ord, local)) * 7919 % 10**8:08d}"


def affiliation(app, local: str, creator: bool = True) -> tuple[str, str | None]:
    """A pending_identity affiliation; with `creator`, its application approved with a creator (as an admin approval
    leaves it). Returns (affiliation id, creator id or None)."""
    b, headers, _ = owner(app, local)
    _, token = invite(b, headers, local + "-c" + DOMAIN)
    sid = application(local + "-c", mobile=_mobile(local))
    state, aff = redeem(token, sid)
    assert state == "pending_identity"
    if not creator:
        return aff, None
    streamer = make_streamer("authtest-" + local)
    with fixture_db() as conn:
        conn.execute("UPDATE public.user_signups SET review_status = 'approved', reviewed_at = now(), streamer_id = %s, "
                     "email_confirmed_at = coalesce(email_confirmed_at, now()) "
                     "WHERE id = %s", (streamer, sid))
    return aff, streamer


def admin(app, name: str) -> tuple:
    b = new_browser(app)
    return b, signed_in(b, name + DOMAIN, role="admin")


def admin_id(name: str) -> str:
    with fixture_db() as conn:
        return conn.execute("SELECT id::text FROM public.users WHERE email = %s", (name + DOMAIN,)).fetchone()[0]


def future(days: float = 2) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).isoformat()


def costs(component_bp: int = 0, pairs=(("razorpay", "INR"), ("razorpay", "USD"))) -> None:
    """TEST-ONLY cost inputs (0081): every component of each pair, explicitly; never real figures."""
    with fixture_db() as conn:
        for provider, currency in pairs:
            for component in ("gateway", "fx", "settlement", "other"):
                conn.execute("INSERT INTO public.agency_margin_cost_inputs (provider, currency, component, cost_bp, "
                             "evidence) VALUES (%s, %s, %s, %s, 'TEST-ONLY fixture')",
                             (provider, currency, component, component_bp))


def ceiling(bp: int | None, with_costs: bool = True) -> None:
    """The policy ceiling (0081: at most 1100) and, unless told otherwise, TEST-ONLY zero costs so a rate's margin is
    the creator fee minus the rate."""
    with fixture_db() as conn:
        conn.execute("UPDATE public.agency_commission_policy SET ceiling_bp = %s", (bp,))
    if with_costs:
        costs()


def creator_fee(streamer: str, fee_bp: int, days: float, actor: str) -> None:
    """A real L-FEE-1 creator fee rate through the ledger's admin definer (0067) with the actor's passkey grant
    (0102), effective `days` from now."""
    approver(actor)  # enrolled first: `days` may be one second
    with db() as conn:
        at = conn.execute("SELECT now() + make_interval(secs => %s)", (days * 86400,)).fetchone()[0]
    result, _ = _rate_set(streamer, fee_bp, actor, at=at, reason="agency commission test fee")
    assert result == "set", result


def post(b, headers, aff, rate=300, when=None, reason="negotiated"):
    return b.post(f"{AFF}/{aff}/commission-rates", json={"rate_bp": rate, "effective_from": when or future(),
                                                         "reason": reason}, headers=headers)


def test_the_shipped_state_refuses_every_rate_until_costs_exist_and_no_ceiling_refuses_too(portal):  # noqa: F811
    """0081: the migration sets the OD-P8-1 ceiling (1100) and ships no cost input, so even a valid rate on an 11 %
    creator is refused; with no ceiling (the owner may still clear it), every rate is refused as before."""
    aff, _ = affiliation(portal, "acr-noceil")
    b, h = admin(portal, "acr-noceil-root")
    r = post(b, h, aff, rate=1)
    assert (r.status_code, r.json()["error"]) == (409, "No validated cost inputs are recorded yet: every rate is "
                                                       "refused")
    assert b.get(f"{AFF}/{aff}/commission-rates").json() == {"rates": [], "ceiling_bp": 1100}
    ceiling(None)
    r = post(b, h, aff, rate=1)
    assert (r.status_code, r.json()["error"]) == (409, "No commission ceiling is configured yet (owner decision "
                                                       "OD-P8): every rate is refused")


def test_no_creator_yet_means_no_platform_share(portal):  # noqa: F811
    aff, _ = affiliation(portal, "acr-nocreator", creator=False)
    b, h = admin(portal, "acr-nocreator-root")
    ceiling(1100)
    r = post(b, h, aff)
    assert (r.status_code, r.json()["error"]) == (
        409, "The creator's platform fee is not available yet (L-FEE-1): every rate is refused")


@pytest.mark.parametrize("fee, rate, refusal", [
    # the proposed rule (owner 12-04, OD-P8-1..3 pending) with the proposed 1100 ceiling set by this test only:
    # commission_bp <= min(ceiling_bp, the creator's fee at the rate's start)
    (1100, 1100, None),                  # 11 % creator, 11 % commission: allowed
    (1000, 1100, "above_platform_fee"),  # 10 % creator, 11 % commission: refused
    (1000, 1000, None),                  # 10 % creator, 10 % commission: allowed (L-AGENCY-1 (a))
    (0, 1, "zero_fee_creator"),          # 0 % creator: no commission at all (L-AGENCY-1 (a))
    (None, 1100, None),                  # no fee recorded: the 11 % default
    (2000, 1101, "above_ceiling"),       # above the ceiling, whatever the creator's fee
])
def test_the_proposed_ceiling_rule_against_the_real_creator_fee(portal, fee, rate, refusal):  # noqa: F811
    local = f"acr-fee-{fee}-{rate}".lower()
    aff, streamer = affiliation(portal, local)
    b, h = admin(portal, local + "-root")
    if fee == 1100:  # an explicit 11 % (setting 11 % over the 11 % default is "unchanged"): 10 % first, then 11 %
        creator_fee(streamer, 1000, 0.5, admin_id(local + "-root"))
    if fee is not None:
        creator_fee(streamer, fee, 1, admin_id(local + "-root"))
    ceiling(1100)  # the migration's value (0081); the helper adds TEST-ONLY zero costs
    r = post(b, h, aff, rate=rate, when=future(2))  # the commission starts after the fee takes effect
    if refusal is None:
        assert r.status_code == 201, r.text
        newest = r.json()["rates"][0]  # 0081: calculated, never a hardcoded break-even (zero test costs here)
        assert (newest["cost_bp"], newest["break_even_bp"], newest["margin_bp"]) == (
            0, newest["fee_bp"], newest["fee_bp"] - rate)
    else:
        from app.routers.agency_invitations import _RATE_REFUSALS
        assert (r.status_code, r.json()["error"]) == _RATE_REFUSALS[refusal]
        with fixture_db() as conn:
            assert conn.execute("SELECT count(*) FROM public.agency_commission_rates WHERE affiliation_id = %s",
                                (aff,)).fetchone()[0] == 0


@pytest.mark.parametrize("fee, rate, code", [(0, 1, "zero_fee_creator"), (1000, 1100, "above_platform_fee"),
                                             (2000, 1101, "above_ceiling")])
def test_each_refusal_keeps_its_own_code(portal, fee, rate, code):  # noqa: F811
    local = f"acr-code-{fee}-{rate}"
    aff, streamer = affiliation(portal, local)
    actor = admin_id_after(portal, local + "-root")
    creator_fee(streamer, fee, 1, actor)
    ceiling(1100)
    epoch = int((datetime.now(UTC) + timedelta(days=2)).timestamp())
    with db() as conn:
        assert conn.execute("SELECT o_result FROM public.agency_commission_rate_set(%s, %s, %s, %s, 'x')",
                            (aff, actor, rate, epoch)).fetchone()[0] == code


def admin_id_after(app, name: str) -> str:
    admin(app, name)
    return admin_id(name)


def test_the_fee_is_read_at_the_commission_start_and_a_later_cut_is_not_refused(portal):  # noqa: F811
    """Effective-dated: the creator fee in force at the rate's effective_from decides. A fee change after that time
    neither validates nor invalidates it (OD-P8-3 pending: accrual clamps per donation to min(rate, snapshotted fee),
    and agency_commission_rate_at returns the configured rate unclamped)."""
    aff, streamer = affiliation(portal, "acr-dated")
    b, h = admin(portal, "acr-dated-root")
    actor = admin_id("acr-dated-root")
    ceiling(1100)
    creator_fee(streamer, 500, 1, actor)    # 5 % from day 1
    creator_fee(streamer, 1100, 5, actor)   # 11 % from day 5
    r = post(b, h, aff, rate=1000, when=future(2))  # at day 2 the fee is 5 %: a raise later never validates it
    assert (r.status_code, r.json()["error"]) == (409, "The rate is above the creator's platform fee")
    assert post(b, h, aff, rate=1000, when=future(6)).status_code == 201  # at day 6 it is 11 %
    other_aff, other = affiliation(portal, "acr-cut")
    b2, h2 = admin(portal, "acr-cut-root")
    actor2 = admin_id("acr-cut-root")
    creator_fee(other, 1000, 1, actor2)     # 10 % from day 1
    assert post(b2, h2, other_aff, rate=1000, when=future(2)).status_code == 201
    creator_fee(other, 300, 9, actor2)      # a later cut to 3 %: not refused by the rate store (OD-P8-3)
    with fixture_db() as conn:
        assert conn.execute("SELECT public.agency_commission_rate_at(%s, now() + interval '10 days')",
                            (other_aff,)).fetchone()[0] == 1000  # unclamped: accrual clamps later


def test_ceiling_bounds_every_rate(portal):  # noqa: F811
    aff, _ = affiliation(portal, "acr-ceil")
    b, h = admin(portal, "acr-ceil-root")
    ceiling(300)
    r = post(b, h, aff, rate=301)
    assert (r.status_code, r.json()["error"]) == (409, "The rate is above the configured commission ceiling")
    assert post(b, h, aff, rate=300).status_code == 201


def test_a_rate_is_prospective_effective_dated_and_never_edited(portal):  # noqa: F811
    aff, _ = affiliation(portal, "acr-ok")
    b, h = admin(portal, "acr-ok-root")
    ceiling(300)
    assert post(b, h, aff, when=(datetime.now(UTC) - timedelta(minutes=1)).isoformat()).status_code == 409
    assert post(b, h, aff, when=future(400)).status_code == 409  # beyond 366 days
    first = post(b, h, aff, rate=250, when=future(2), reason="first deal")
    assert first.status_code == 201, first.text
    assert post(b, h, aff, rate=200, when=future(1)).status_code == 409  # earlier than the latest: refused
    second = post(b, h, aff, rate=200, when=future(5), reason="renegotiated")
    assert second.status_code == 201
    rates = second.json()["rates"]
    assert [(r["rate_bp"], r["previous_rate_bp"], r["reason"]) for r in rates] == [
        (200, 250, "renegotiated"), (250, None, "first deal")]
    assert second.json()["ceiling_bp"] == 300
    with fixture_db() as conn:
        assert {r[0] for r in conn.execute("SELECT set_by::text FROM public.agency_commission_rates "
                                           "WHERE affiliation_id = %s", (aff,))} == {admin_id("acr-ok-root")}
        at = lambda days: conn.execute("SELECT public.agency_commission_rate_at(%s, now() + make_interval(days => %s))",  # noqa: E731
                                       (aff, days)).fetchone()[0]
        assert (at(0), at(3), at(10)) == (None, 250, 200)
        for sql in ("UPDATE public.agency_commission_rates SET rate_bp = 1 WHERE affiliation_id = %s",
                    "DELETE FROM public.agency_commission_rates WHERE affiliation_id = %s",
                    "TRUNCATE public.agency_commission_rates"):
            # immutable, even for the owner: no edit, no removal, no truncation (0081's margins table also refers
            # to it, so a TRUNCATE can be refused by that foreign key first)
            with pytest.raises((REFUSED, psycopg.errors.FeatureNotSupported)):
                conn.execute(sql, (aff,) if "%s" in sql else None)
        assert conn.execute("SELECT count(*) FROM public.agency_commission_rates WHERE affiliation_id = %s",
                            (aff,)).fetchone()[0] == 2


def test_a_refused_affiliation_carries_no_rate(portal):  # noqa: F811
    b0, h0, _ = owner(portal, "acr-refused")
    make_user("acr-refused-c" + DOMAIN)
    _, token = invite(b0, h0, "acr-refused-c" + DOMAIN)
    state, aff = redeem(token, application("acr-refused-c", mobile="+91 97000 11122"))
    assert state == "refused"
    b, h = admin(portal, "acr-refused-root")
    ceiling(300)
    r = post(b, h, aff)
    assert (r.status_code, r.json()["error"]) == (409, "This affiliation cannot carry a commission rate")


def test_only_admins_set_rates_and_enforced_step_up_needs_the_grant(portal):  # noqa: F811
    from tests.onboarding.conftest import set_enforcement
    aff, _ = affiliation(portal, "acr-guard")
    creator = new_browser(portal)
    ch = signed_in(creator, "acr-guard-creator" + DOMAIN)
    assert post(creator, ch, aff).status_code == 403
    agency, agency_headers, _ = owner(portal, "acr-guard-ag")
    assert agency.post(f"{AFF}/{aff}/commission-rates", json={"rate_bp": 1, "effective_from": future(), "reason": "x"},
                       headers=agency_headers).status_code == 401  # an agency never sets its own rate
    b, h = admin(portal, "acr-guard-root")
    assert post(b, {**h, "origin": "https://evil.example"}, aff).status_code == 403
    assert b.post(f"{AFF}/{aff}/commission-rates", json={"rate_bp": True, "effective_from": future(), "reason": "x"},
                  headers=h).status_code == 422
    ceiling(300)
    actor = admin_id("acr-guard-root")
    epoch = int((datetime.now(UTC) + timedelta(days=2)).timestamp())
    set_enforcement("active")
    try:
        with pytest.raises(REFUSED), db() as conn:
            conn.execute("SELECT * FROM public.agency_commission_rate_set(%s, %s, 100, %s, 'x')", (aff, actor, epoch))
    finally:
        set_enforcement("draft")
    with db() as conn:  # a non-admin actor is refused before anything else
        assert conn.execute("SELECT o_result FROM public.agency_commission_rate_set(%s, %s, 100, %s, 'x')",
                            (aff, aff, epoch)).fetchone()[0] == "not_authorized"
    for role in ("hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_readonly"):
        with pytest.raises(REFUSED), db(role) as conn:
            conn.execute("SELECT * FROM public.agency_commission_rate_set(%s, %s, 100, %s, 'x')", (aff, actor, epoch))
    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_auth"):
        for sql in ("INSERT INTO public.agency_commission_rates (affiliation_id, agency_id, rate_bp, effective_from, "
                    "set_by, reason) SELECT id, agency_id, 1, now() + interval '1 day', %s, 'x' "
                    "FROM public.agency_affiliations LIMIT 1",
                    "UPDATE public.agency_commission_policy SET ceiling_bp = 10000 WHERE %s::uuid IS NOT NULL"):
            with pytest.raises(REFUSED), db(role) as conn:
                conn.execute(sql, (actor,))
    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_readonly"):  # the lookups are owner-only
        with pytest.raises(REFUSED), db(role) as conn:
            conn.execute("SELECT public.agency_creator_platform_share_bp(%s, now())", (aff,))
    assert ORIGIN
