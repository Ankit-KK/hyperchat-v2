"""Partner Program (migration 0081): the 1100 bp ceiling, validated cost inputs, the calculated break-even, owner-only
loss approvals, the estimated and actual margins admins see and the renegotiation warnings. Real app, scratch
database; every cost figure, accrual and ledger row here is a TEST-ONLY fixture written as the owner, never a real
cost."""

import threading
import time
import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from tests.agency.test_agency_commission_rates_db import (
    AFF,
    admin,
    admin_id,
    affiliation,
    ceiling,
    costs,
    creator_fee,
    future,
    post,
)
from tests.agency.test_agency_invoicing_db import eligible, partner
from tests.agency.test_agency_portal_db import AGENCY, owner, portal  # noqa: F401 - portal is a fixture
from tests.agency.test_agency_suspension_holds_db import _status
from tests.integration import db, fixture_db, requires_db

pytestmark = requires_db
AG = "/api/v1/admin/agencies"
REFUSED = psycopg.errors.InsufficientPrivilege
TEST_PAYMENT = "pay_TESTmargins81"


@pytest.fixture(autouse=True)
def _ledger_rows():
    yield
    with fixture_db() as conn, conn.transaction():  # TEST-ONLY ledger rows go after each test
        conn.execute("ALTER TABLE public.ledger_entries DISABLE TRIGGER ledger_entries_append_only")
        conn.execute("DELETE FROM public.ledger_entries WHERE provider_payment_id LIKE %s", (TEST_PAYMENT + "%",))
        conn.execute("ALTER TABLE public.ledger_entries ENABLE TRIGGER ledger_entries_append_only")


def _ledger(did: str, currency: str, kind: str, component: str, minor: int, source: int = 0) -> None:
    """TEST-ONLY: one ledger row as the poster would write it (recognition or reversal)."""
    snapshot = kind != "component_reversal"
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, "
                     "amount_minor, amount_inr_paise, provider, account, provider_payment_id, source_version, "
                     "reversed_target_minor, fee_bp, tds_bp, agreement_id, rate_bp, rule_digest) VALUES "
                     "(%s, gen_random_uuid(), %s, %s, %s, %s, %s, 'razorpay', 'primary', %s, %s, %s, %s, %s, "
                     "%s, %s, md5('t'))",
                     (did, kind, component, currency, minor, minor, TEST_PAYMENT + did[:8], source,
                      0 if not snapshot else None, 1100 if snapshot else None, 0 if snapshot else None,
                      did if component == "commission" else None, 300 if component == "commission" else None))


def _pair(provider: str, currency: str, each: int, components=("gateway", "fx", "settlement", "other")) -> None:
    with fixture_db() as conn:
        for c in components:
            conn.execute("INSERT INTO public.agency_margin_cost_inputs (provider, currency, component, cost_bp, "
                         "evidence) VALUES (%s, %s, %s, %s, 'TEST-ONLY fixture')", (provider, currency, c, each))


def _approve(aff: str, max_rate: int | None, min_margin: int | None) -> None:
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.agency_commission_loss_approvals (affiliation_id, max_rate_bp, min_margin_bp, "
                     "note) VALUES (%s, %s, %s, 'TEST-ONLY owner approval')", (aff, max_rate, min_margin))


def _error(r) -> str:
    from app.routers.agency_invitations import _RATE_REFUSALS
    return next(code for code, (status, text) in _RATE_REFUSALS.items() if (status, text) == (r.status_code,
                                                                                               r.json()["error"]))


# ── ceiling and cost inputs ───────────────────────────────────────────────────────────────────────────────────────

def test_the_ceiling_is_1100_and_the_owner_may_only_lower_it():
    with fixture_db() as conn:
        assert conn.execute("SELECT ceiling_bp FROM public.agency_commission_policy").fetchone()[0] == 1100
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE public.agency_commission_policy SET ceiling_bp = 1101")
        conn.execute("UPDATE public.agency_commission_policy SET ceiling_bp = 900")  # lowering is allowed
    ceiling(1100, with_costs=False)


def test_every_pair_in_use_must_be_complete_and_a_ledger_pair_counts_too(portal):  # noqa: F811
    aff, _ = affiliation(portal, "amg-pairs")
    b, h = admin(portal, "amg-pairs-root")
    ceiling(1100, with_costs=False)
    _pair("razorpay", "INR", 0)
    _pair("stripe", "USD", 0, components=("gateway",))  # a pair in use with one component only
    assert _error(post(b, h, aff, rate=100)) == "cost_inputs_incomplete"
    _pair("stripe", "USD", 0, components=("fx", "settlement", "other"))
    _ledger(str(uuid.uuid4()), "EUR", "gross_recognized", "gross", 1000)  # postings make razorpay/EUR in use
    assert _error(post(b, h, aff, rate=100)) == "cost_inputs_incomplete"
    _pair("razorpay", "EUR", 0)
    assert post(b, h, aff, rate=100).status_code == 201


def test_the_worst_pair_decides_the_margin_and_it_is_recorded(portal):  # noqa: F811
    aff, _ = affiliation(portal, "amg-worst")
    b, h = admin(portal, "amg-worst-root")
    ceiling(1100, with_costs=False)
    _pair("razorpay", "INR", 25)   # 100 bp
    _pair("razorpay", "USD", 50)   # 200 bp: the worst
    r = post(b, h, aff, rate=500)
    assert r.status_code == 201, r.text
    newest = r.json()["rates"][0]
    assert (newest["fee_bp"], newest["cost_bp"], newest["break_even_bp"], newest["margin_bp"]) == (1100, 200, 900, 400)
    with fixture_db() as conn:
        row = conn.execute("SELECT cost_provider, cost_currency, cardinality(cost_input_ids) FROM "
                           "public.agency_commission_rate_margins m JOIN public.agency_commission_rates r "
                           "ON r.id = m.rate_id WHERE r.affiliation_id = %s", (aff,)).fetchone()
    assert row == ("razorpay", "USD", 4)


# ── loss-making rates ────────────────────────────────────────────────────────────────────────────────────────────

def test_a_loss_needs_the_newest_unused_owner_approval_within_its_bounds(portal):  # noqa: F811
    aff, _ = affiliation(portal, "amg-loss")
    b, h = admin(portal, "amg-loss-root")
    ceiling(1100, with_costs=False)
    _pair("razorpay", "INR", 100)  # 400 bp: break-even 700 on an 11 % creator
    _pair("razorpay", "USD", 100)
    assert _error(post(b, h, aff, rate=800, when=future(2))) == "loss_not_approved"  # margin -100, no approval
    _approve(aff, 750, -100)
    assert _error(post(b, h, aff, rate=800, when=future(2))) == "loss_not_approved"  # over max_rate_bp
    _approve(aff, 800, -50)
    assert _error(post(b, h, aff, rate=800, when=future(2))) == "loss_not_approved"  # under min_margin_bp
    _approve(aff, 800, -100)
    _approve(aff, None, None)  # a newer row approving nothing withdraws it
    assert _error(post(b, h, aff, rate=800, when=future(2))) == "loss_not_approved"
    _approve(aff, 800, -100)
    r = post(b, h, aff, rate=800, when=future(2))
    assert r.status_code == 201 and r.json()["rates"][0]["loss_approval_id"]
    assert _error(post(b, h, aff, rate=800, when=future(3))) == "loss_not_approved"  # one approval, one rate
    assert post(b, h, aff, rate=700, when=future(4)).status_code == 201  # at break-even: no approval needed
    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_auth"):  # owner-only records
        with db(role) as conn, pytest.raises(REFUSED):
            conn.execute("INSERT INTO public.agency_commission_loss_approvals (affiliation_id, max_rate_bp, "
                         "min_margin_bp, note) VALUES (%s, 1100, -1000, 'x')", (aff,))
        with db(role) as conn, pytest.raises(REFUSED):
            conn.execute("INSERT INTO public.agency_margin_cost_inputs (provider, currency, component, cost_bp, "
                         "evidence) VALUES ('razorpay', 'INR', 'fx', 0, 'x')")


def test_a_zero_fee_creator_is_still_refused_before_any_cost(portal):  # noqa: F811
    aff, streamer = affiliation(portal, "amg-zero")
    b, h = admin(portal, "amg-zero-root")
    creator_fee(streamer, 0, 1, admin_id("amg-zero-root"))
    ceiling(1100)
    assert _error(post(b, h, aff, rate=1, when=future(2))) == "zero_fee_creator"


def test_a_cost_insert_racing_a_rate_is_seen_by_it(portal):  # noqa: F811
    aff, _ = affiliation(portal, "amg-race")
    admin(portal, "amg-race-root")
    actor = admin_id("amg-race-root")
    ceiling(1100)
    epoch = int((datetime.now(UTC) + timedelta(days=2)).timestamp())
    result, done = {}, threading.Event()

    def set_rate():
        with db() as conn:
            result["value"] = conn.execute("SELECT o_result FROM public.agency_commission_rate_set(%s, %s, 100, %s, "
                                           "'race')", (aff, actor, epoch)).fetchone()[0]
        done.set()
    with fixture_db() as conn:
        conn.execute("BEGIN")
        conn.execute("INSERT INTO public.agency_margin_cost_inputs (provider, currency, component, cost_bp, evidence) "
                     "VALUES ('stripe', 'GBP', 'gateway', 10, 'TEST-ONLY race')")  # a new, incomplete pair
        worker = threading.Thread(target=set_rate)
        worker.start()
        assert not done.wait(1.5), "the rate did not wait for the cost input"
        conn.execute("COMMIT")
    worker.join(10)
    assert result == {"value": "cost_inputs_incomplete"}


# ── actual margins, unknown cost, refunds, warnings and isolation ───────────────────────────────────────────────

def test_actual_margins_count_unknown_cost_hold_commission_apart_and_follow_a_refund(portal):  # noqa: F811
    b, headers, agency_id, aff = partner(portal, "amg-act")
    _pair("razorpay", "INR", 100)  # 400 bp
    known = eligible(agency_id, aff, 300)  # commission 300 on a 10000 INR donation
    _ledger(known, "INR", "gross_recognized", "gross", 10000)
    _ledger(known, "INR", "platform_allocation", "platform", 1100)
    unknown = eligible(agency_id, aff, 30, currency="GBP")  # GBP has no cost inputs: counted, never costed
    _ledger(unknown, "GBP", "gross_recognized", "gross", 1000)
    _ledger(unknown, "GBP", "platform_allocation", "platform", 110)
    a, h = admin(portal, "amg-act-root")
    body = a.get(f"{AG}/{agency_id}/margins", headers=h).json()
    inr = next(r for r in body["partnerships"] if r["currency"] == "INR")
    gbp = next(r for r in body["partnerships"] if r["currency"] == "GBP")
    assert (inr["cost_minor"], inr["margin_minor"], inr["cost_unknown"]) == (400, 1100 - 300 - 400, 0)
    assert (gbp["cost_unknown"], gbp["cost_minor"], gbp["margin_minor"]) == (1, 0, 0)  # left out of the margin
    assert body["summary"]["cost_estimated"] is True and set(body["summary"]["by_currency"]) == {"INR", "GBP"}
    # a half refund (the ledger mirrors it on every component) lowers the margin; the cost stays on the gross as
    # recognized (nothing shows a provider returns its fee on a refund)
    for component, minor in (("gross", 5000), ("platform", 550), ("commission", 150)):
        _ledger(known, "INR", "component_reversal", component, minor, source=1)
    inr = next(r for r in a.get(f"{AG}/{agency_id}/margins", headers=h).json()["partnerships"]
               if r["currency"] == "INR")
    assert (inr["gross_minor"], inr["commission_minor"], inr["cost_minor"], inr["margin_minor"]) == (
        5000, 150, 400, 550 - 150 - 400)
    # a full refund: nothing is left but the cost, so the margin is minus the cost
    for component, minor in (("gross", 5000), ("platform", 550), ("commission", 150)):
        _ledger(known, "INR", "component_reversal", component, minor, source=2)
    inr = next(r for r in a.get(f"{AG}/{agency_id}/margins", headers=h).json()["partnerships"]
               if r["currency"] == "INR")
    assert (inr["gross_minor"], inr["commission_minor"], inr["cost_minor"], inr["margin_minor"]) == (0, 0, 400, -400)
    assert inr["cost_inr_paise"] == 400 and inr["margin_inr_paise"] == -400


def test_the_loss_is_defined_once_per_partnership_and_never_mixes_currencies():
    from app.routers.agency_portal import margin_summary
    rows = [{"affiliation_id": "a", "currency": "INR", "margin_minor": -500, "margin_inr_paise": -500, "cost_unknown": 0},
            {"affiliation_id": "a", "currency": "USD", "margin_minor": 10, "margin_inr_paise": 800, "cost_unknown": 1},
            {"affiliation_id": "b", "currency": "INR", "margin_minor": 300, "margin_inr_paise": 300, "cost_unknown": 0}]
    s = margin_summary(rows)
    assert s["by_currency"]["INR"] == {"net_margin_minor": -200, "loss_minor": -500, "cost_unknown": 0}
    assert s["by_currency"]["USD"] == {"net_margin_minor": 10, "loss_minor": 0, "cost_unknown": 1}
    assert s["inr_total"] == {"net_margin_paise": 600, "loss_paise": 0}  # partnership a nets +300 in INR terms


def test_renegotiation_warnings_and_the_agency_portal_never_sees_margins(portal):  # noqa: F811
    aff, streamer = affiliation(portal, "amg-warn")
    admin(portal, "amg-warn-root")
    actor = admin_id("amg-warn-root")
    with fixture_db() as conn:  # TEST-ONLY: a rate already in force (the definer only writes future ones)
        conn.execute("INSERT INTO public.agency_commission_rates (affiliation_id, agency_id, rate_bp, effective_from, "
                     "set_by, reason, created_at) SELECT id, agency_id, 1000, now() - interval '1 day', %s, 'fixture', "
                     "now() - interval '2 days' FROM public.agency_affiliations WHERE id = %s", (actor, aff))
    ceiling(1100, with_costs=False)
    _pair("razorpay", "INR", 100)
    _pair("razorpay", "USD", 100)
    creator_fee(streamer, 900, 1 / 86400, actor)  # the creator's fee drops to 9 % in a second
    time.sleep(1.5)
    a, h = admin(portal, "amg-warn-viewer")
    kinds = {w["warning"] for w in a.get(f"{AFF}/margin-warnings", headers=h).json()["warnings"]
             if w["affiliation_id"] == aff}
    assert kinds == {"fee_below_rate", "margin_below_approved"}
    b, headers, agency_id = owner(portal, "amg-warn-ag")
    for path in (f"{AG}/{agency_id}/margins", f"{AFF}/margin-warnings"):  # admin routes: no agency session
        assert b.get(path, headers=AGENCY).status_code in (401, 403)
    for path in ("/api/v1/agency/dashboard", "/api/v1/agency/invoices", "/api/v1/agency/me"):
        assert "margin" not in b.get(path, headers=AGENCY).text


def test_held_commission_follows_0080s_block_rule_both_ways(portal):  # noqa: F811
    """Held is agency_commission_block_reason(), never the state judged at posting: a lifted 'on_hold' row is no longer
    held, and an 'accrued' row under a for-cause hold is."""
    b, headers, agency_id, aff = partner(portal, "amg-held")
    _pair("razorpay", "INR", 0)
    paid = eligible(agency_id, aff, 300)
    held = eligible(agency_id, aff, 200, state="on_hold")  # posted on hold: affiliation_not_active
    for did in (paid, held):
        _ledger(did, "INR", "gross_recognized", "gross", 10000)
        _ledger(did, "INR", "platform_allocation", "platform", 1100)
    a, h = admin(portal, "amg-held-root")
    inr = a.get(f"{AG}/{agency_id}/margins", headers=h).json()["partnerships"][0]
    assert (inr["commission_minor"], inr["commission_held_minor"], inr["margin_minor"]) == (500, 200, 2200 - 500)
    # lifted: lifts are refused until G7, so the seam is redrawn TEST-ONLY inside one owner transaction, rolled back
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        conn.execute("CREATE OR REPLACE FUNCTION public.agency_affiliation_was_active(p_affiliation uuid, "
                     "p_at timestamptz) RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER "
                     "SET search_path = pg_catalog, public, pg_temp AS $$ SELECT true $$")
        conn.execute("SELECT public.agency_commission_hold_lift(%s, 'active_at_checkout', NULL, NULL, %s::uuid[], 1, "
                     "200, 'TEST-ONLY lift')", (agency_id, [held]))
        lifted = conn.execute("SELECT commission_minor, commission_held_minor, commission_held_inr_paise FROM "
                              "public.agency_commission_margins(%s)", (agency_id,)).fetchone()
    assert lifted == (500, 0, 0)
    with fixture_db() as conn:  # the rollback restored the G7 seam
        assert conn.execute("SELECT public.agency_affiliation_was_active(%s, now())", (aff,)).fetchone()[0] is False
    # a for-cause hold: the 'accrued' row is held too, though its state never changes
    assert _status(portal, agency_id, "suspend", "amg-held", cause="for_cause", note="audit").status_code == 200
    inr = a.get(f"{AG}/{agency_id}/margins", headers=h).json()["partnerships"][0]
    assert (inr["commission_held_minor"], inr["commission_held_inr_paise"]) == (500, 500)


def test_a_margin_that_cannot_be_calculated_is_a_warning_never_silence(portal):  # noqa: F811
    aff, _ = affiliation(portal, "amg-unk")
    admin(portal, "amg-unk-root")
    actor = admin_id("amg-unk-root")
    with fixture_db() as conn:  # TEST-ONLY: a rate already in force
        conn.execute("INSERT INTO public.agency_commission_rates (affiliation_id, agency_id, rate_bp, effective_from, "
                     "set_by, reason, created_at) SELECT id, agency_id, 300, now() - interval '1 day', %s, 'fixture', "
                     "now() - interval '2 days' FROM public.agency_affiliations WHERE id = %s", (actor, aff))
    ceiling(1100, with_costs=False)
    _pair("razorpay", "INR", 0)
    _pair("razorpay", "USD", 0)
    a, h = admin(portal, "amg-unk-viewer")

    def mine():
        return [w for w in a.get(f"{AFF}/margin-warnings", headers=h).json()["warnings"] if w["affiliation_id"] == aff]
    assert mine() == []  # margin 1100 - 0 - 300 = 800: nothing to warn about
    _ledger(str(uuid.uuid4()), "GBP", "gross_recognized", "gross", 1000)  # the first posting in a new currency
    w = mine()
    assert [(x["warning"], x["cost_bp"], x["margin_bp"], x["rate_bp"]) for x in w] == [("margin_unknown", None, None,
                                                                                       300)]
