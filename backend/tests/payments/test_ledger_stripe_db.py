"""Shared ledger W7 (0083, NEW-L1) on PostgreSQL: Stripe shadow postings beside 0067's Razorpay ones, the provisional
FX record proved against 0065's rate store, the settlement-FX entry kind no one writes yet, L-FX-1 (unsettled FX is
reported for the payout path to block on), commission on Stripe donations (L-AGENCY-1, through 0073 unchanged,
none for a 0 % creator), exactly-once, the grants, and the checker (L1-L7).

Stripe reversals come through the real app and receive definer (test_stripe_reversals_db's signed refund events):
PAY-15 is the authority, the ledger mirrors its cumulative value exactly as for Razorpay. Non-INR Stripe donations are
owner fixtures (the checkout path's rate binding is 0056's, tested there), each against its own synthetic rate row."""

import hashlib
import random
import secrets
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

import psycopg
import pytest

from tests.agency.test_agency_commission_accrual_db import accrual, accrue, seed_rate
from tests.agency.test_agency_commission_rates_db import affiliation, creator_fee
from tests.agency.test_agency_portal_db import portal  # noqa: F401 (the fixture)
from tests.integration import DOMAIN, db, fixture_db, make_donation, make_user, requires_db
from tests.payments.test_accounting_db import _creator
from tests.payments.test_ledger_db import LEDGER, ROLES, _check, _entries, _paid_in, _post, _sums, as_role
from tests.payments.test_stripe_db import stripe  # noqa: F401 (the fixture sapp needs)
from tests.payments.test_stripe_reversals_db import paid, ref, refund, reversal, sapp, send  # noqa: F401 (fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
POST = "SELECT public.ledger_post_stripe_donation(%s)"
PENDING = "SELECT public.ledger_post_stripe_pending(%s)"
FUNCTIONS = {"public.ledger_post_stripe_donation(uuid)": {LEDGER},
             "public.ledger_post_stripe_pending(integer)": {LEDGER},
             "public.ledger_fx_unsettled(uuid, timestamp with time zone)": set()}
RATE_COLUMNS = ("usd", "eur", "gbp", "aed", "aud", "cad", "php")


def _spost(did: str) -> str:
    with as_role(LEDGER) as conn:
        return conn.execute(POST, (did,)).fetchone()[0]


def _rate(usd: str = "89.074") -> int:
    """A synthetic rate row (an ECB date before 2002: the suite's cleanup removes those), as the owner's override."""
    day = date(1990, 1, 1) + timedelta(days=random.randrange(4000))
    rates = {c: Decimal("1.5") for c in RATE_COLUMNS} | {"usd": Decimal(usd)}
    with fixture_db() as conn:
        return conn.execute(f"INSERT INTO public.exchange_rates (rate_date, source, {', '.join(RATE_COLUMNS)}) "
                            f"VALUES (%s, 'owner_override', {', '.join(['%s'] * len(RATE_COLUMNS))}) RETURNING id",
                            (day, *(rates[c] for c in RATE_COLUMNS))).fetchone()[0]


def _stripe_paid(sid: str, amount: str = "100", currency: str = "USD", *, rate_id: int | None = None,
                 rate: str | None = "89.074", intent: bool = True, at: datetime | None = None) -> str:
    """A paid Stripe attempt of a donation intent (the shape W1's checkout and 0058's receive leave), as the owner."""
    amount_d = Decimal(amount)
    rate_d = Decimal(rate) if currency != "INR" and rate else None
    amount_inr = amount_d if currency == "INR" else (amount_d * rate_d).quantize(Decimal("0.01"), ROUND_HALF_UP)
    did = make_donation(sid, amount_inr, payment="pending", currency=currency, amount=amount_d, at=at)
    token = hashlib.sha256(secrets.token_bytes(16)).hexdigest()
    with fixture_db() as conn:
        iid = conn.execute("INSERT INTO public.donation_intents (streamer_id, status_token_hash, country, country_source) "
                           "VALUES (%s, %s, 'US', 'test') RETURNING id", (sid, token)).fetchone()[0] if intent else None
        conn.execute("UPDATE public.donations SET payment_provider = 'stripe', payment_account = 'stripe', "
                     "provider_order_id = %s, status_token_hash = %s, intent_id = %s, exchange_rate_id = %s, "
                     "exchange_rate_inr = %s WHERE id = %s",
                     ("cs_test_" + secrets.token_hex(8), token, iid, rate_id, rate_d, did))
        conn.execute("UPDATE public.donations SET payment_status = 'success', provider_payment_id = %s, "
                     "moderation_status = 'approved' WHERE id = %s", ("pi_TEST" + secrets.token_hex(8), did))
    return did


def _fx(did: str) -> tuple | None:
    with db("hyperchat_readonly") as conn:
        return conn.execute("SELECT f.currency, f.amount_minor, f.amount_inr_paise, f.exchange_rate_id, "
                            "f.exchange_rate_inr, f.rate_source, l.entry_kind FROM public.ledger_fx_provisional f "
                            "JOIN public.ledger_entries l ON l.id = f.ledger_entry_id AND l.donation_id = f.donation_id "
                            "WHERE f.donation_id = %s", (did,)).fetchone()


# ── grants ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("role", ROLES)
def test_grants_matrix(role):
    with fixture_db() as conn:
        for fn, allowed in FUNCTIONS.items():
            assert conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, fn)).fetchone()[0] == (
                role in allowed), (role, fn)
        for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
            assert conn.execute("SELECT has_table_privilege(%s, 'public.ledger_fx_provisional', %s)",
                                (role, priv)).fetchone()[0] == (role == "hyperchat_readonly" and priv == "SELECT")


@pytest.mark.parametrize("role", ["hyperchat_app", "hyperchat_worker", "hyperchat_readonly"])
def test_runtime_roles_cannot_post(role):
    did = _stripe_paid(_creator(), rate_id=_rate())
    with db(role) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(POST, (did,))
    assert _entries(did) == []


@pytest.mark.parametrize("sql", ["UPDATE public.ledger_fx_provisional SET amount_inr_paise = 0",
                                 "DELETE FROM public.ledger_fx_provisional", "TRUNCATE public.ledger_fx_provisional"])
def test_fx_records_are_append_only_for_the_owner_too(sql):
    assert _spost(_stripe_paid(_creator(), rate_id=_rate())) == "recognized"
    with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(sql)


# ── recognition ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("amount, rate, gross_inr, creator", [
    ("100", "89.074", 890740, (8900, 792759)), ("5", "89.074", 44537, (445, 39638)), ("0.01", "93.5", 94, (1, 84))])
def test_a_usd_donation_posts_the_rule_and_its_provisional_fx_record_once(amount, rate, gross_inr, creator):
    rid = _rate(rate)
    did = _stripe_paid(_creator(), amount, rate_id=rid, rate=rate)
    assert _spost(did) == "recognized"
    assert _spost(did) == "unchanged"
    gross = round(Decimal(amount) * 100)
    s = _sums(did)
    assert s[("gross_recognized", "gross")] == (gross, gross_inr)
    assert s[("creator_entitlement", "creator")] == creator
    assert s[("platform_allocation", "platform")] == (gross - creator[0], gross_inr - creator[1])
    assert {(e[7], e[8], e[9], e[10]) for e in _entries(did)} == {("stripe", "stripe", 1100, 0)}
    assert _fx(did) == ("USD", gross, gross_inr, rid, Decimal(rate), "owner_override", "gross_recognized")
    report = _check()
    assert report["ok"], report


def test_an_inr_stripe_donation_posts_without_an_fx_record():
    did = _stripe_paid(_creator(), "100", "INR")
    assert _spost(did) == "recognized"
    assert _sums(did)[("creator_entitlement", "creator")] == (8900, 8900) and _fx(did) is None


@pytest.mark.parametrize("case", ["rate_differs", "no_rate_row", "other_currency_rate"])
def test_an_unproven_conversion_is_refused_and_writes_nothing(case):
    sid = _creator()
    rid = _rate("90.000000")
    if case == "rate_differs":  # the donation claims 89.074, its rate row says 90
        did = _stripe_paid(sid, rate_id=rid, rate="89.074")
    elif case == "no_rate_row":
        did = _stripe_paid(sid, rate_id=None)
    else:  # EUR at 1.5 from the same row is right; claiming the USD figure for EUR is not
        did = _stripe_paid(sid, currency="EUR", rate_id=rid, rate="90")
    assert _spost(did) == "refused_fx_unverified"
    assert _entries(did) == [] and _fx(did) is None


@pytest.mark.parametrize("kind", ["razorpay", "no_intent", "unpaid"])
def test_out_of_scope_for_the_stripe_poster(kind):
    sid = _creator()
    if kind == "razorpay":
        did, _ = _paid_in(sid, "100", "100", "INR")
    elif kind == "no_intent":
        did = _stripe_paid(sid, rate_id=_rate(), intent=False)
    else:
        did = make_donation(sid, 100, payment="pending")
    before = len(_entries(did))
    assert _spost(did) == {"razorpay": "out_of_scope", "no_intent": "out_of_scope", "unpaid": "not_paid"}[kind]
    assert len(_entries(did)) == before


def test_the_razorpay_poster_never_posts_a_stripe_donation():
    did = _stripe_paid(_creator(), rate_id=_rate())
    assert _post(did) == "out_of_scope" and _entries(did) == []


def test_the_batch_poster_posts_only_stripe_and_skips_refusals():
    sid = _creator()
    good, bad = _stripe_paid(sid, rate_id=_rate()), _stripe_paid(sid, rate_id=None)
    rzp, _ = _paid_in(sid, "100", "100", "INR")
    with as_role(LEDGER) as conn:
        counts = conn.execute(PENDING, (1000,)).fetchone()[0]
    assert counts.get("recognized", 0) >= 1 and counts.get("refused_fx_unverified", 0) >= 1
    assert _entries(good) and _entries(bad) == [] and _entries(rzp) == []
    assert _check()["behind"]["unrecognized"] >= 2  # the refused Stripe and the unposted Razorpay donation


# ── reversals: PAY-15 (fed by signed Stripe refunds, 0071) is the authority ─────

def test_stripe_refunds_post_cumulative_component_reversals_like_razorpay(sapp):  # noqa: F811
    did, pi, _ = paid(sapp, "authtest-w7-ref")
    assert _spost(did) == "recognized"
    send(sapp, "refund.updated", refund(pi, ref(), "succeeded", amount=2500))
    assert reversal(did)[0] == 2500
    assert _spost(did) == "reversed" and _spost(did) == "unchanged"
    s = _sums(did)
    assert s[("component_reversal", "gross")] == (2500, 2500)
    assert s[("component_reversal", "creator")] == (8900 - 6675, 8900 - 6675)  # the rule on the remaining 75.00
    send(sapp, "refund.updated", refund(pi, ref(), "succeeded", amount=7500))
    assert _spost(did) == "reversed"
    s = _sums(did)
    for kind, comp in (("gross_recognized", "gross"), ("creator_entitlement", "creator"),
                       ("platform_allocation", "platform"), ("tds_withheld", "tds")):
        assert s[("component_reversal", comp)] == s[(kind, comp)]  # a full refund reverses every component
    report = _check()
    assert report["ok"], report


# ── commission (0073, unchanged) on a Stripe donation: L-AGENCY-1 ───────────────

def test_commission_accrues_on_a_stripe_donation_within_the_platform_share(portal):  # noqa: F811
    aff, streamer = affiliation(portal, "w7-acc")
    seed_rate(aff, 1100, datetime.now(UTC) - timedelta(days=1))
    did = _stripe_paid(streamer, "0.50", rate_id=_rate("89.074"))
    assert _spost(did) == "recognized"
    assert accrue(did) == "on_hold"
    platform = _sums(did)[("platform_allocation", "platform")]
    row = accrual(did)
    assert row[2] == 1100 and row[3] == min(6, platform[0]) == 5 and row[4] <= platform[1]
    assert _check()["invariants"]["L2"]["ok"]


def test_a_zero_fee_stripe_creator_accrues_no_commission(portal):  # noqa: F811
    """L-AGENCY-1 (a): a creator whose snapshotted platform fee is 0 % earns the agency nothing, Stripe as Razorpay."""
    aff, streamer = affiliation(portal, "w7-zero")
    now = datetime.now(UTC)
    seed_rate(aff, 500, now - timedelta(days=1))
    creator_fee(streamer, 0, 1, make_user("w7-zero-root" + DOMAIN, role="admin"))
    did = _stripe_paid(streamer, rate_id=_rate(), at=now + timedelta(days=2))  # after the 0 % fee takes effect
    assert _spost(did) == "recognized"
    assert {(e[7], e[8], e[9]) for e in _entries(did)} == {("stripe", "stripe", 0)}  # fee_bp snapshotted 0
    assert _sums(did)[("platform_allocation", "platform")] == (0, 0)
    assert accrue(did) == "zero_fee" and accrual(did) is None
    assert _check()["invariants"]["L2"]["ok"]


def test_a_stripe_posting_puts_its_pair_in_use_so_a_new_commission_rate_is_refused_until_costed(portal):  # noqa: F811
    """0081 (OD-P8): every (provider, currency) with ledger postings is a pair in use. A Stripe recognition adds its
    pair; with no recorded cost for it, a new rate is refused (fail closed). GBP: no test records a GBP cost. Every
    cost row here is TEST-ONLY and rolled back."""
    aff, _ = affiliation(portal, "w7-margin")
    actor = make_user("w7-margin-root" + DOMAIN, role="admin")
    rid = _rate()  # gbp = 1.5
    assert _spost(_stripe_paid(_creator(), "100", "GBP", rate_id=rid, rate="1.5")) == "recognized"
    rate_set = ("SELECT o_result FROM public.agency_commission_rate_set(%s, %s, 100, "
                "extract(epoch FROM now() + interval '2 days')::bigint, 'TEST-ONLY margin check')")
    cost = ("INSERT INTO public.agency_margin_cost_inputs (provider, currency, component, cost_bp, evidence) "
            "SELECT %s, %s, c, 0, 'TEST-ONLY fixture' FROM unnest(ARRAY['gateway', 'fx', 'settlement', 'other']) c")
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        conn.execute("UPDATE public.agency_commission_policy SET ceiling_bp = 1100")
        in_use = conn.execute("SELECT provider, currency::text FROM public.agency_margin_cost_inputs UNION SELECT "
                              "provider, currency::text FROM public.ledger_entries WHERE entry_kind = "
                              "'gross_recognized'").fetchall()
        assert ("stripe", "GBP") in in_use
        for provider, currency in in_use:
            if (provider, currency) != ("stripe", "GBP"):
                conn.execute(cost, (provider, currency))  # every other pair complete
        assert conn.execute(rate_set, (aff, actor)).fetchone()[0] == "cost_inputs_incomplete"
        conn.execute(cost, ("stripe", "GBP"))  # the Stripe pair costed: the same rate is accepted
        assert conn.execute(rate_set, (aff, actor)).fetchone()[0] == "set"


# ── settlement FX (W9) and L-FX-1 ──────────────────────────────────────────────

def _fx_entry(did: str, minor: int = 0, inr: int = 37, version: int = 1) -> str:
    return ("INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, amount_minor, "
            "amount_inr_paise, provider, account, provider_payment_id, source_version, rule_digest) "
            f"SELECT donation_id, streamer_id, 'fx_settlement_adjustment', 'fx', currency, {minor}, {inr}, provider, "
            f"account, provider_payment_id, {version}, rule_digest FROM public.ledger_entries "
            f"WHERE donation_id = '{did}' AND entry_kind = 'gross_recognized'")


@pytest.mark.parametrize("inr", [-37, 37])  # W9 posts the signed INR difference, either way
def test_unsettled_fx_stays_reported_until_a_settlement_record_not_a_bare_fx_entry(inr):
    """0098 (A1): the settlement record is the marker, a ZERO difference included; a bare fx entry explains nothing.
    No Stripe record can exist before A4's evidence, so a Stripe non-INR donation stays unsettled."""
    sid = _creator()
    did = _stripe_paid(sid, rate_id=_rate())
    assert _spost(did) == "recognized"
    unsettled = "SELECT o_donation_id::text, o_currency, o_provisional_inr_paise FROM public.ledger_fx_unsettled(%s, now())"
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        assert conn.execute(unsettled, (sid,)).fetchall() == [(did, "USD", 890740)]
        conn.execute(_fx_entry(did, inr=inr))  # W9's shape (INR only), rolled back
        assert conn.execute(unsettled, (sid,)).fetchall() == [(did, "USD", 890740)]
        totals = conn.execute("SELECT o_eligible_net, o_held FROM public.ledger_payout_figures(%s, now())",
                              (sid,)).fetchone()
        assert totals == (0, 0)  # an fx row moves no payout figure (and Stripe is not payable)


@pytest.mark.parametrize("over", [{"minor": 1}, {"version": 0}, {"inr": 0}])
def test_an_fx_adjustment_is_a_non_zero_inr_amount_naming_its_settlement(over):
    did = _stripe_paid(_creator(), rate_id=_rate())
    assert _spost(did) == "recognized"
    with fixture_db() as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(_fx_entry(did, **over))


def test_no_stripe_entry_without_its_own_account():
    did = _stripe_paid(_creator(), rate_id=_rate())
    assert _spost(did) == "recognized"
    with fixture_db() as conn:
        for provider, account in (("stripe", "primary"), ("razorpay", "stripe"), ("paypal", "paypal")):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute("INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, "
                             "currency, amount_minor, amount_inr_paise, provider, account, provider_payment_id, "
                             "source_version, rule_digest, fee_bp, tds_bp) SELECT gen_random_uuid(), streamer_id, "
                             "entry_kind, component, currency, 1, 1, %s, %s, provider_payment_id, 0, rule_digest, "
                             "1100, 0 FROM public.ledger_entries WHERE donation_id = %s "
                             "AND entry_kind = 'gross_recognized'", (provider, account, did))


def test_the_v1_shadow_comparison_never_reads_a_stripe_posting():
    """V1 (Supabase) took Razorpay only: a Stripe posting would be a blocking 'v2_only' row in the G5 comparison."""
    from app.ledger import shadow
    did = _stripe_paid(_creator(), rate_id=_rate())
    assert _spost(did) == "recognized"
    with db("hyperchat_readonly") as conn:
        assert did not in {r[1] for r in conn.execute(shadow.V2_ROWS).fetchall()}
