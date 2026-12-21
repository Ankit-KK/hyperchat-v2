"""Administrators release held commission (migration 0113, Q-68/Q-73). Real app, the isolated verifier, scratch
database. One test runs the whole path for real: 0104's activation, the ledger poster and 0104's own
agency_affiliation_was_active. In the others the partnership is never activated, so `proven` redraws that function
TEST-ONLY and puts the original back, and their accruals are TEST-ONLY rows written as the owner (as in
test_agency_suspension_holds_db)."""

import asyncio
import hashlib
import os
import secrets
import tempfile
import threading
import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from app.alerts import DB_ONLY_KINDS, AlertNotifier, Alerts
from app.jobs.retry import Permanent
from app.ledger import poster
from app.routers import agency_portal
from tests.agency.test_agency_commission_accrual_db import accrual, seed_rate
from tests.agency.test_agency_invoicing_db import claim, partner, store, submit, threshold, upload  # noqa: F401
from tests.agency.test_agency_portal_db import portal  # noqa: F401 - fixture
from tests.agency.test_agency_suspension_holds_db import AFF, AG, _decide, _open_hold, _reason
from tests.agency.test_agency_verification_db import D, fingerprint, identity, onboarded  # noqa: F401 - fixture
from tests.alerts.test_alerts_db import CHANNEL, DELIVERY_ROLE, FakeDiscord
from tests.integration import DOMAIN, db, fixture_db, make_streamer, new_browser, requires_db, signed_in
from tests.jobs.test_jobs_db import factory
from tests.payments.test_accounting_db import _evidence, _paid
from tests.payments.test_ledger_db import POSTER, _paid_in
from tests.stepup.test_mfa_api import _verifier, ceremony, enroll
from tests.stepup.test_sec_a_f_db import GRANT

pytestmark = requires_db
ACTION = "agency.commission.release"
KIND = "agency_commission_released"
SEAM = ("CREATE OR REPLACE FUNCTION public.agency_affiliation_was_active(p_affiliation uuid, p_at timestamptz) "
        "RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp "
        "AS $$ SELECT p_at IS NOT NULL $$")


@pytest.fixture
def verifier(env, monkeypatch):
    path = os.path.join(tempfile.mkdtemp(prefix="stepup-"), "stepup.sock")
    server, thread = _verifier(path)
    monkeypatch.setenv("HYPERCHAT_STEPUP_SOCKET", path)
    yield
    server.should_exit = True
    thread.join(10)


@pytest.fixture
def app(verifier, portal):  # noqa: F811 - verifier first: the app reads its socket at start
    return portal


@pytest.fixture
def proven():
    with fixture_db() as conn:
        original = conn.execute("SELECT pg_get_functiondef('public.agency_affiliation_was_active(uuid,timestamptz)'"
                                "::regprocedure)").fetchone()[0]
        conn.execute(SEAM)
    yield
    with fixture_db() as conn:
        conn.execute(original)


class Case:
    """One agency with one partnership, ended normally unless said otherwise, and an administrator with a passkey."""

    def __init__(self, app, name: str, *, end: str | None = "admin_decision") -> None:
        self.app, self.name = app, name
        self.owner, self.owner_headers, self.agency, self.aff = partner(app, name)
        self.streamer = make_streamer(f"authtest-{name}")
        self.b, self.h, self.auth, self.admin = self.administrator("root")
        if end:
            r = self.b.post(f"{AFF}/{self.aff}/terminate", json={"cause": end, "note": "ended"}, headers=self.h)
            assert r.status_code == 200, r.text

    def administrator(self, local: str) -> tuple:
        email = f"{self.name}-{local}{DOMAIN}"
        b = new_browser(self.app)
        h = signed_in(b, email, role="admin")
        with fixture_db() as conn:
            uid = conn.execute("SELECT id::text FROM public.users WHERE email = %s", (email,)).fetchone()[0]
        return b, h, enroll(self.app, b, h, email), uid

    def held(self, minor: int, reason: str = "affiliation_not_active", currency: str = "INR") -> tuple[str, str]:
        """A paid donation and its held accrual: (donation id, payment id)."""
        did, pid = _paid(self.streamer, currency=currency)
        with fixture_db() as conn:
            conn.execute("INSERT INTO public.agency_commission_accruals (donation_id, affiliation_id, agency_id, "
                         "streamer_id, currency, rate_bp, fee_bp, applied_bp, amount_minor, amount_inr_paise, state, "
                         "hold_reason, ledger_entry_id) VALUES (%s, %s, %s, %s, %s, 300, 1100, 300, %s, %s, 'on_hold', "
                         "%s, (SELECT COALESCE(max(ledger_entry_id), 0) + 900000000 FROM "
                         "public.agency_commission_accruals))",
                         (did, self.aff, self.agency, self.streamer, currency, minor, minor, reason))
        return did, pid

    def listed(self) -> dict[str, str | None]:
        r = self.b.get(f"{AG}/{self.agency}/held-commission", headers=self.h)
        assert r.status_code == 200, r.text
        return {i["donation_id"]: i["refusal"] for i in r.json()["held"]}

    def body(self, items: dict[str, int], **over) -> dict:
        digest = hashlib.sha256("\n".join(f"{d}:{items[d]}" for d in sorted(items)).encode()).hexdigest()
        return {"donations": list(items), "net_minor": sum(items.values()), "currency": "INR", "digest": digest,
                "reason": "ended normally", **over}

    def grant(self, body: dict, who: tuple | None = None, agency: str | None = None) -> str:
        b, h, auth, _ = who or (self.b, self.h, self.auth, self.admin)
        params = {"count": len(body["donations"]), **{k: body[k] for k in ("currency", "digest", "net_minor", "reason")}}
        return ceremony(b, h, auth, ACTION, f"agency:{agency or self.agency}", params)["grant_id"]

    def post(self, body: dict, grant: str | None, who: tuple | None = None):
        b, h = (who or (self.b, self.h))[:2]
        return b.post(f"{AG}/{self.agency}/held-commission/release", json=body,
                      headers={**h, **({GRANT: grant} if grant else {})})

    def release(self, items: dict[str, int], **over):
        body = self.body(items, **over)
        return self.post(body, self.grant(body))

    def records(self) -> tuple[int, int, int]:
        with fixture_db() as conn:
            return conn.execute(
                "SELECT (SELECT count(*) FROM public.agency_commission_hold_lifts WHERE agency_id = %(a)s), "
                "(SELECT count(*) FROM public.agency_commission_hold_lift_items i JOIN "
                "public.agency_commission_hold_lifts l ON l.id = i.lift_id WHERE l.agency_id = %(a)s), "
                "(SELECT count(*) FROM public.agency_commission_releases WHERE agency_id = %(a)s)",
                {"a": self.agency}).fetchone()


    def notices(self) -> list[tuple]:
        with fixture_db() as conn:
            return conn.execute("SELECT source, severity, message, context - 'release_id', context ->> 'release_id', "
                                "notified_at FROM public.system_alerts WHERE context ->> 'agency_id' = %s "
                                "ORDER BY created_at", (self.agency,)).fetchall()

    def releases(self) -> set[str]:
        with fixture_db() as conn:
            return {r[0] for r in conn.execute("SELECT lift_id::text FROM public.agency_commission_releases "
                                               "WHERE agency_id = %s", (self.agency,))}


def _consumed(grant: str) -> bool:
    with fixture_db() as conn:
        return conn.execute("SELECT consumed_at IS NOT NULL FROM public.stepup_grants WHERE id = %s",
                            (grant,)).fetchone()[0]


def _money_rows() -> dict[str, int]:
    """Every ledger, payout and invoice table, and what makes commission payable."""
    with fixture_db() as conn:
        tables = [r[0] for r in conn.execute(
            "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r' AND "
            "(relname LIKE 'ledger%' OR relname LIKE '%payout%' OR relname LIKE 'agency_invoice%' OR relname IN "
            "('agency_commission_accruals', 'agency_commission_eligibility', 'agency_payee_verifications'))")]
        assert len(tables) > 15
        return {t: conn.execute(f"SELECT count(*) FROM public.{t}").fetchone()[0] for t in tables}


def test_a_normal_termination_is_released_once_names_its_administrator_and_pays_nothing(app, proven):
    case = Case(app, "acrl-ok")
    (one, _), (two, _) = case.held(3000), case.held(1500)
    assert case.listed() == {one: None, two: None}
    before = _money_rows()
    body = case.body({one: 3000, two: 1500})
    grant = case.grant(body)
    r = case.post(body, grant)
    assert r.status_code == 200 and (r.json()["count"], r.json()["net_minor"]) == (2, 4500), r.text
    assert _money_rows() == before
    assert (_reason(one), _reason(two), case.listed()) == (None, None, {}) and case.records() == (1, 2, 1)
    with fixture_db() as conn:
        assert conn.execute("SELECT lift_id::text, actor_user_id::text, grant_id::text, digest FROM "
                            "public.agency_commission_releases WHERE agency_id = %s", (case.agency,)).fetchone() == (
            r.json()["release_id"], case.admin, grant, body["digest"])
    notice = [("admin", "error", KIND, {"kind": KIND, "agency_id": case.agency, "count": 2}, r.json()["release_id"],
               None)]  # ids and the count, never an amount
    assert case.notices() == notice
    events = case.b.get("/api/v1/admin/audit", params={"subject_id": case.agency, "action": "commission_hold_lifted"},
                        headers=case.h).json()["events"]
    assert [(e["actor_type"], e["actor_id"]) for e in events] == [("account", case.admin)]
    # the same request again: the used grant, then a fresh one, find nothing and add nothing
    assert case.post(body, grant).status_code == 403
    again = case.grant(body)
    r = case.post(body, again)
    assert (r.status_code, r.json()["code"]) == (409, "changed") and not _consumed(again)
    assert case.records() == (1, 2, 1) and case.notices() == notice  # a repeat leaves no second notice


class Activated(Case):
    """A partnership activated through 0104's route: the creator onboarded, KYC approved, no identity match."""

    def __init__(self, app, name: str) -> None:
        self.app, self.name = app, name
        self.aff, uid, _ = onboarded(app, name)
        fingerprint(uid, D)
        with fixture_db() as conn:
            self.agency, self.streamer = conn.execute(
                "SELECT f.agency_id::text, u.streamer_id::text FROM public.agency_affiliations f JOIN "
                "public.user_signups u ON u.id = f.signup_id WHERE f.id = %s", (self.aff,)).fetchone()
        self.b, self.h, self.auth, self.admin = self.administrator("root")
        r = self.b.post(f"{AFF}/{self.aff}/activate", headers=self.h)
        assert r.status_code == 200, r.text


@pytest.mark.usefixtures("accounting_active")
def test_commission_the_ledger_poster_held_is_released_only_if_active_at_checkout(app, identity):  # noqa: F811
    """The owner's test (Q-73) without `proven` and without a hand-written accrual: activation, checkout, normal end,
    the ledger poster's own pass, release. 0104's activation record decides which commission may be released."""
    case = Activated(app, "acrl-real")
    now = datetime.now(UTC)
    seed_rate(case.aff, 500, now - timedelta(days=5))
    during, _ = _paid_in(case.streamer, "200.00", "200.00", "INR", at=now)
    before, _ = _paid_in(case.streamer, "100.00", "100.00", "INR", at=now - timedelta(days=1))
    r = case.b.post(f"{AFF}/{case.aff}/terminate", json={"cause": "creator_request", "note": "ended"}, headers=case.h)
    assert r.status_code == 200, r.text
    with db(POSTER) as conn:
        poster.run_pass(conn, batch=1000, max_batches=100)  # recognizes the donations, then holds the commission
    held = ("on_hold", "affiliation_not_active")
    posted = accrual(during), accrual(before)
    assert (posted[0][3], *posted[0][5:7]) == (1000, *held) and (posted[1][3], *posted[1][5:7]) == (500, *held)

    assert case.listed() == {during: None, before: "not_active_at_checkout"}
    assert case.release({during: 1000, before: 500}).status_code == 409  # all or nothing
    assert case.records() == (0, 0, 0)
    rows = _money_rows()
    r = case.release({during: 1000})
    assert r.status_code == 200 and (r.json()["count"], r.json()["net_minor"]) == (1, 1000), r.text
    assert _money_rows() == rows and case.records() == (1, 1, 1) and len(case.notices()) == 1
    assert (_reason(during), _reason(before)) == (None, "affiliation_not_active")
    assert case.listed() == {before: "not_active_at_checkout"}
    with db(POSTER) as conn:  # the next pass posts nothing again and changes no amount
        assert poster.run_pass(conn, batch=1000, max_batches=100)["agency_commission"]["posted"] == 0
    assert (accrual(during), accrual(before)) == posted and _money_rows() == rows


def test_two_administrators_at_once_release_the_commission_once(app, proven):
    case = Case(app, "acrl-two")
    did, _ = case.held(2000)
    body = case.body({did: 2000})
    other = case.administrator("second")
    sends = [(case.grant(body), None), (case.grant(body, other), other)]
    answers = []
    threads = [threading.Thread(target=lambda g=g, who=who: answers.append(case.post(body, g, who).status_code))
               for g, who in sends]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(answers) == [200, 409] and case.records() == (1, 1, 1) and len(case.notices()) == 1


@pytest.mark.parametrize("decision", [None, "released", "withheld"])
@pytest.mark.parametrize("scope", ["partnership", "agency"])
def test_a_for_cause_hold_stays_the_owners_whatever_was_decided(app, proven, scope, decision):
    """After a decision 0080's own function would accept 'active_at_checkout': only 0113's check refuses here."""
    case = Case(app, f"acrl-fc-{scope[0]}{(decision or 'open')[0]}")
    did, _ = case.held(1000)
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.agency_for_cause_holds (agency_id, affiliation_id, opened_by, note) "
                     "VALUES (%s, %s, 'owner', 'found later')",
                     (case.agency, case.aff if scope == "partnership" else None))
    if decision:
        _decide(_open_hold(case.agency, case.aff if scope == "partnership" else None), decision)
    assert case.listed() == {did: "for_cause"}
    assert case.release({did: 1000}).json()["code"] == "changed" and case.records() == (0, 0, 0)


@pytest.mark.parametrize(("end", "refusal"), [("for_cause", "for_cause"), (None, "partnership_not_ended")])
def test_only_a_normally_ended_partnership_is_released(app, proven, end, refusal):
    case = Case(app, f"acrl-end-{refusal[0]}", end=end)
    did, _ = case.held(1000)
    assert case.listed() == {did: refusal}
    assert case.release({did: 1000}).status_code == 409 and case.records() == (0, 0, 0)


def test_suspended_and_closed_agencies_stay_the_owners(app, proven):
    case = Case(app, "acrl-state", end=None)
    did, _ = case.held(1000)
    paused, _ = case.held(500, "agency_suspended")
    assert case.b.post(f"{AG}/{case.agency}/suspend", json={"cause": "admin_decision", "note": "x"},
                       headers=case.h).status_code == 200
    assert set(case.listed().values()) == {"agency_suspended"}
    assert case.b.post(f"{AG}/{case.agency}/reinstate", json={"note": "x"}, headers=case.h).status_code == 200
    assert case.listed()[paused] == "agency_suspended"  # held for the suspension: still the owner's
    assert case.b.post(f"{AG}/{case.agency}/close", json={"cause": "agency_request", "note": "x"},
                       headers=case.h).status_code == 200  # ends the partnership with cause agency_closed
    assert case.listed() == {did: "agency_closed", paused: "agency_suspended"}
    assert case.release({did: 1000}).status_code == 409 and case.records() == (0, 0, 0)


@pytest.mark.parametrize(("prefix", "status"), [("disp", "open"), ("rfnd", "pending")])
def test_an_open_dispute_or_a_pending_refund_blocks_its_donation(app, proven, prefix, status):
    case = Case(app, f"acrl-{prefix}")
    (good, _), (bad, pid) = case.held(1000), case.held(700)
    items = {good: 1000, bad: 700}
    body = case.body(items)
    grant = case.grant(body)  # signed before the evidence arrives
    _evidence(bad, pid, "dispute" if prefix == "disp" else "refund", f"{prefix}_TEST{secrets.token_hex(6)}", status)
    assert case.listed() == {good: None, bad: "payment_blocked"}
    assert case.post(body, grant).status_code == 409 and case.records() == (0, 0, 0)  # one bad item refuses all
    assert case.release({good: 1000}).status_code == 200 and case.records() == (1, 1, 1)


def test_a_refund_after_the_list_was_read_refuses_and_the_reloaded_amount_passes(app, proven):
    case = Case(app, "acrl-refund")
    did, _ = case.held(1000)
    body = case.body({did: 1000})
    grant = case.grant(body)
    ref = "pay_TESTrelease" + secrets.token_hex(4)
    with fixture_db() as conn:  # TEST-ONLY: a commission reversal, as the poster writes it
        conn.execute("INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, "
                     "amount_minor, amount_inr_paise, provider, account, provider_payment_id, source_version, "
                     "reversed_target_minor, agreement_id, rate_bp, rule_digest) VALUES (%s, %s, 'component_reversal', "
                     "'commission', 'INR', 400, 400, 'razorpay', 'primary', %s, 1, 0, %s, 300, md5('t'))",
                     (did, case.streamer, ref, case.aff))
    try:
        assert case.post(body, grant).status_code == 409 and not _consumed(grant)
        assert case.release({did: 600}).status_code == 200
    finally:
        with fixture_db() as conn, conn.transaction():
            conn.execute("ALTER TABLE public.ledger_entries DISABLE TRIGGER ledger_entries_append_only")
            conn.execute("DELETE FROM public.ledger_entries WHERE provider_payment_id = %s", (ref,))
            conn.execute("ALTER TABLE public.ledger_entries ENABLE TRIGGER ledger_entries_append_only")


def test_foreign_mixed_and_repeated_donations_and_a_wrong_figure_are_refused(app, proven):
    case, other = Case(app, "acrl-mix"), Case(app, "acrl-mix2")
    (did, _), (dollars, _), (foreign, _) = case.held(1000), case.held(1000, currency="USD"), other.held(1000)
    assert case.release({did: 1000, foreign: 1000}).status_code == 409
    assert case.release({did: 1000, dollars: 1000}).status_code == 409
    assert case.release({did: 1000, str(uuid.uuid4()): 1}).status_code == 409
    assert case.release({did: 1000}, donations=[did, did]).status_code == 409
    assert case.release({did: 900}).status_code == 409
    assert case.release({did: 1000}, digest="0" * 64).status_code == 409
    assert case.records() == other.records() == (0, 0, 0)


def test_without_the_proof_of_an_active_partnership_at_checkout_nothing_is_released(app):
    """A partnership that was never activated (0104's own function, no `proven`): every item is refused."""
    case = Case(app, "acrl-seam")
    did, _ = case.held(1000)
    assert case.listed() == {did: "not_active_at_checkout"}
    assert case.release({did: 1000}).status_code == 409


def test_every_release_needs_its_own_grant_also_in_draft(app, proven):
    case, other = Case(app, "acrl-grant"), Case(app, "acrl-grant2")
    did, _ = case.held(1000)
    body = case.body({did: 1000})
    r = case.post(body, None)
    assert (r.status_code, r.json()["reason"]) == (403, "step_up_required")
    assert case.post(body, case.grant(body, agency=other.agency)).status_code == 403
    assert case.post({**body, "reason": "another reason"}, case.grant(body)).status_code == 403
    with db() as conn:  # the app role itself, with no grant: the definer refuses
        assert conn.execute("SELECT o_result FROM public.agency_commission_release(%s, %s::uuid[], 1000, 'INR', %s, 'x')",
                            (case.agency, [did], body["digest"])).fetchone()[0] == "step_up_required"
    assert case.records() == (0, 0, 0)


@pytest.mark.parametrize("change", ["is_active = false", "role = 'user'"])
def test_an_administrator_removed_after_signing_releases_nothing(app, proven, change):
    case = Case(app, "acrl-gone" + change[0])
    did, _ = case.held(1000)
    body = case.body({did: 1000})
    grant = case.grant(body)
    with fixture_db() as conn:
        conn.execute(f"UPDATE public.users SET {change} WHERE id = %s", (case.admin,))
    assert case.post(body, grant).status_code in (401, 403) and case.records() == (0, 0, 0)


def _spend(conn, grant: str) -> None:
    bound = conn.execute("SELECT id, user_id, session_id, action, target, params_hash FROM public.stepup_grants "
                         "WHERE id = %s", (grant,)).fetchone()
    assert conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)", bound).fetchone()[0] == "ok"


def test_the_administrator_cannot_be_removed_between_the_grant_and_the_release(app, proven):
    """Spending the grant holds the administrator's row until the release commits: a demotion waits."""
    case = Case(app, "acrl-race")
    did, _ = case.held(1000)
    body = case.body({did: 1000})
    grant = case.grant(body)
    with fixture_db() as conn, conn.transaction(force_rollback=True), fixture_db() as other:
        _spend(conn, grant)
        other.execute("SET lock_timeout = '500ms'")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            other.execute("UPDATE public.users SET role = 'user' WHERE id = %s", (case.admin,))


def test_the_definer_checks_the_administrator_itself(app, proven):
    """The role changed in the release's own transaction, the one way past that lock: the definer still refuses."""
    case = Case(app, "acrl-own")
    did, _ = case.held(1000)
    body = case.body({did: 1000})
    grant = case.grant(body)
    release = "SELECT o_result FROM public.agency_commission_release(%s, %s::uuid[], 1000, 'INR', %s, %s)"
    args = (case.agency, [did], body["digest"], body["reason"])
    for demoted, answer in ((True, "not_authorized"), (False, "released")):
        with fixture_db() as conn, conn.transaction(force_rollback=True):
            _spend(conn, grant)
            if demoted:
                conn.execute("UPDATE public.users SET role = 'user' WHERE id = %s", (case.admin,))
            assert conn.execute(release, args).fetchone()[0] == answer
    assert case.records() == (0, 0, 0)


def test_a_failure_in_the_last_step_leaves_no_lift_and_an_unspent_grant(app, proven):
    case = Case(app, "acrl-atomic")
    did, _ = case.held(1000)
    body = case.body({did: 1000})
    grant = case.grant(body)
    with fixture_db() as conn:
        conn.execute("ALTER TABLE public.agency_commission_releases ADD CONSTRAINT test_only CHECK (false) NOT VALID")
    try:
        assert case.post(body, grant).status_code == 409
        assert case.records() == (0, 0, 0) and not _consumed(grant)
    finally:
        with fixture_db() as conn:
            conn.execute("ALTER TABLE public.agency_commission_releases DROP CONSTRAINT test_only")
    assert case.post(body, grant).status_code == 200


def test_the_release_and_its_notice_stand_or_fall_together(app, proven):
    """A notice that cannot be written takes the release back with it: neither exists, and the grant is unspent."""
    case = Case(app, "acrl-notice")
    did, _ = case.held(1000)
    body = case.body({did: 1000})
    grant = case.grant(body)
    with fixture_db() as conn:
        conn.execute(f"ALTER TABLE public.system_alerts ADD CONSTRAINT test_only CHECK (context ->> 'kind' <> '{KIND}') "
                     "NOT VALID")
    try:
        assert case.post(body, grant).status_code == 409
        assert case.records() == (0, 0, 0) and not _consumed(grant) and case.notices() == []
    finally:
        with fixture_db() as conn:
            conn.execute("ALTER TABLE public.system_alerts DROP CONSTRAINT test_only")
    assert case.post(body, grant).status_code == 200
    assert {n[4] for n in case.notices()} == case.releases() and len(case.notices()) == 1


def test_a_crash_after_the_commit_still_leaves_the_notice(app, proven, monkeypatch):
    case = Case(app, "acrl-crash")
    did, _ = case.held(1000)
    body = case.body({did: 1000})
    grant = case.grant(body)

    def crash(event, **_):
        raise RuntimeError("the process stops here")  # the first statement after the commit
    monkeypatch.setattr(agency_portal, "security_event", crash)
    try:
        assert case.post(body, grant).status_code == 500
    except RuntimeError as exc:  # the test client passes it on
        assert str(exc) == "the process stops here"
    assert case.records() == (1, 1, 1) and {n[4] for n in case.notices()} == case.releases()


def test_more_than_sixty_releases_in_an_hour_each_have_their_notice(app, proven):
    """system_alert_record stops writing a kind after 60 in an hour; a release's notice does not pass through it."""
    case = Case(app, "acrl-many")
    for _ in range(62):
        did, _ = case.held(100)
        with fixture_db() as conn:  # TEST-ONLY: the verifier's and the API's limits on passkey ceremonies
            conn.execute("DELETE FROM public.stepup_rate_limits")
            conn.execute("DELETE FROM public.rate_limits WHERE endpoint LIKE 'auth:mfa%'")
        r = case.release({did: 100})
        assert r.status_code == 200, r.text
    notices = case.notices()
    assert len(notices) == 62 and {n[4] for n in notices} == case.releases()


def test_a_notice_that_cannot_be_delivered_stays_listed_and_the_release_stands(app, proven):
    case = Case(app, "acrl-undel")
    did, _ = case.held(1000)
    assert case.release({did: 1000}).status_code == 200
    before = case.records(), case.releases(), case.listed()
    with fixture_db() as conn:  # only this notice is waiting
        conn.execute("UPDATE public.system_alerts SET notified_at = now() WHERE notified_at IS NULL "
                     "AND context ->> 'agency_id' IS DISTINCT FROM %s", (case.agency,))
    discord = FakeDiscord(Permanent("discord_forbidden"))
    asyncio.run(AlertNotifier(Alerts(factory(DELIVERY_ROLE)), discord=discord, channel_id=CHANNEL,
                              app_env="development", interval=0.01, batch=1, scan=False).run_once())
    assert len(discord.sent) == 1 and case.agency in discord.sent[0][1]["content"]
    (notice,) = case.notices()
    assert notice[5] is None and (case.records(), case.releases(), case.listed()) == before
    rows = case.b.get("/api/v1/admin/alerts", params={"kind": KIND, "delivered": "false"},
                      headers=case.h).json()["alerts"]
    (row,) = [a for a in rows if a["context"]["agency_id"] == case.agency]
    assert row["notified_at"] is None and row["context"]["delivery_error"] == "discord_forbidden"


def test_only_a_release_writes_its_notice():
    assert KIND in DB_ONLY_KINDS
    for role in ("hyperchat_app", "hyperchat_worker"):
        with db(role) as conn, pytest.raises(psycopg.Error):
            conn.execute("SELECT public.system_alert_record(%s, 'admin', %s, '{}')", (KIND, KIND))


def test_a_release_makes_nothing_payable(app, proven, store):  # noqa: F811
    """Released commission is no longer held, and that is all: without the funds rules' eligibility record the agency can
    invoice nothing, so nothing can be approved or paid."""
    case = Case(app, "acrl-elig", end=None)
    did, _ = case.held(9000)
    assert threshold(app, case.agency, 1000).status_code == 201
    document = upload(app, case.owner, case.owner_headers)  # while the portal is open to it
    r = case.b.post(f"{AFF}/{case.aff}/terminate", json={"cause": "admin_decision", "note": "ended"}, headers=case.h)
    assert r.status_code == 200, r.text
    assert case.release({did: 9000}).status_code == 200
    r = submit(case.owner, case.owner_headers, claim(document, 9000, "ELIG-1"))
    assert (r.status_code, r.json()["code"], r.json()["maximum_eligible_minor"]) == (422, "below_threshold", 0), r.text


@pytest.mark.parametrize("sql", [
    "SELECT public.agency_commission_hold_lift(gen_random_uuid(), 'active_at_checkout', NULL, NULL, '{}', 0, 0, 'x')",
    "SELECT 1 FROM public.agency_commission_accruals",
    "INSERT INTO public.agency_commission_releases (lift_id, agency_id, actor_user_id, grant_id, digest) VALUES "
    "(gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), repeat('a', 64))"])
def test_the_app_role_has_no_other_way(sql):
    with db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(sql)


@pytest.mark.parametrize("role", ["hyperchat_worker", "hyperchat_readonly", "hyperchat_ledger"])
def test_no_other_role_may_call_the_two_functions(role):
    from tests.payments.test_ledger_db import as_role
    for sql in ("SELECT * FROM public.agency_commission_releasable(gen_random_uuid())",
                "SELECT * FROM public.agency_commission_release(gen_random_uuid(), '{}', 1, 'INR', '', 'x')"):
        with as_role(role) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(sql)
