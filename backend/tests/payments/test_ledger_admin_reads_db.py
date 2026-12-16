"""Admin ledger reads (migration 0093, read only): three SECURITY DEFINER readers over the SHADOW ledger that
hyperchat_app may execute and no other role, while hyperchat_app keeps no table privilege on the ledger. The summary
also reports what would still stop a payout of its balance: 0084's blocks in force and 0090's exclusion (R2).
Real app, scratch database; every ledger row here is a TEST-ONLY fixture written as the owner, tied to a synthetic
donation so the suite's cleanup removes it."""

import json
import random
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import psycopg
import pytest

from tests.integration import DOMAIN, db, fixture_db, make_donation, make_streamer, make_user, new_browser, \
    requires_db, signed_in
from tests.payments.test_accounting_db import _creator as _accounting_creator, _evidence, _paid, _ref, _settle
from tests.payments.test_ledger_db import _paid_in, _post
from tests.payments.test_payout_batches_db import _creator as _payout_creator
from tests.payments.test_reversals_b_db import _monitor_ran

pytestmark = [requires_db, pytest.mark.usefixtures("env")]
ROOT = "/api/v1/admin/ledger"
SUMMARY = "SELECT o_result, o_data FROM public.ledger_admin_summary(%s, %s)"
ENTRIES = "SELECT o_result, o_data FROM public.ledger_admin_entries(%s, %s, %s, %s, %s, %s, %s)"
FX = "SELECT o_result, o_data FROM public.ledger_admin_fx(%s, %s, %s)"
SIGNATURES = (
    "public.ledger_admin_summary(uuid, uuid)",
    "public.ledger_admin_entries(uuid, uuid, text, timestamp with time zone, timestamp with time zone, integer, integer)",
    "public.ledger_admin_fx(uuid, uuid, integer)",
)
ROLES = ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
         "hyperchat_readonly", "hyperchat_payrecovery", "hyperchat_paymonitor", "hyperchat_alertdelivery",
         "hyperchat_rates", "hyperchat_invoice_scan", "hyperchat_ledger", "hyperchat_ledger_poster", "public")
NOT_RUNTIME = ("hyperchat_owner", "hyperchat_migrator")  # the functions' owner, and the migrator (NOINHERIT)
RATE_COLUMNS = ("usd", "eur", "gbp", "aed", "aud", "cad", "php")


def _user_id(email: str) -> str:
    with fixture_db() as conn:
        return conn.execute("SELECT id::text FROM public.users WHERE email = %s", (email,)).fetchone()[0]


def _entry(did: str, sid: str, kind: str, component: str, inr: int, at: datetime | None = None) -> None:
    """TEST-ONLY: one ledger row as the poster would write it (recognition, reversal or settlement FX)."""
    recognized = kind not in ("component_reversal", "fx_settlement_adjustment")
    fx = kind == "fx_settlement_adjustment"
    with fixture_db() as conn:
        conn.execute(
            "INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, "
            "amount_minor, amount_inr_paise, provider, account, provider_payment_id, source_version, "
            "reversed_target_minor, fee_bp, tds_bp, rule_digest, posted_at) VALUES "
            "(%s, %s, %s, %s, 'INR', %s, %s, 'razorpay', 'primary', %s, %s, %s, %s, %s, md5('t'), %s)",
            (did, sid, kind, component, 0 if fx else inr, inr, "pay_TESTledgerread" + did[:8],
             0 if recognized else 1, None if (recognized or fx) else 0, 1100 if recognized else None,
             0 if recognized else None, at or datetime.now(UTC)))


def _seed(slug: str, n: int = 5) -> tuple[str, list[str]]:
    """A creator with n donations, each recognized (creator_entitlement) one hour apart, the newest last."""
    sid = make_streamer("authtest-" + slug)
    now = datetime.now(UTC)
    dids = []
    for i in range(n):
        did = make_donation(sid, 1000 + i)
        _entry(did, sid, "creator_entitlement", "creator", 1000 + i, now - timedelta(hours=n - i))
        dids.append(did)
    return sid, dids


def _rate() -> int:
    """A synthetic rate row (an ECB date before 2002: the suite's cleanup removes those), as the owner's override."""
    day = date(1990, 1, 1) + timedelta(days=random.randrange(4000))
    rates = {c: Decimal("1.5") for c in RATE_COLUMNS} | {"usd": Decimal("89.074")}
    with fixture_db() as conn:
        return conn.execute(
            f"INSERT INTO public.exchange_rates (rate_date, source, {', '.join(RATE_COLUMNS)}) "
            f"VALUES (%s, 'owner_override', {', '.join(['%s'] * len(RATE_COLUMNS))}) RETURNING id",
            (day, *(rates[c] for c in RATE_COLUMNS))).fetchone()[0]


def _fx_record(did: str, sid: str, rate_id: int) -> None:
    with fixture_db() as conn:
        conn.execute(
            "INSERT INTO public.ledger_fx_provisional (donation_id, streamer_id, currency, amount_minor, "
            "amount_inr_paise, exchange_rate_id, exchange_rate_inr, rate_date, rate_source, ledger_entry_id) "
            "VALUES (%s, %s, 'USD', 100, 8907, %s, 89.074, '1990-01-02', 'owner_override', %s)",
            (did, sid, rate_id, random.randrange(10**9, 10**12)))


def test_every_reader_refuses_a_non_admin_an_inactive_admin_and_an_unknown_actor():
    sid, _ = _seed("lr-refuse", 1)
    creator = make_user("lr-creator" + DOMAIN, role="streamer")
    inactive = make_user("lr-inactive" + DOMAIN, role="admin", is_active=False)
    root = make_user("lr-root" + DOMAIN, role="admin")
    with db() as conn:
        for actor in (creator, inactive, str(uuid.uuid4()), None):
            for sql, args in ((SUMMARY, (actor, sid)), (ENTRIES, (actor, sid, None, None, None, 50, 0)),
                              (FX, (actor, None, 50))):
                assert conn.execute(sql, args).fetchone() == ("not_authorized", None), (actor, sql)
        for sql, args in ((SUMMARY, (root, sid)), (ENTRIES, (root, sid, None, None, None, 50, 0)),
                          (FX, (root, None, 50))):
            result, data = conn.execute(sql, args).fetchone()
            assert result == "ok" and data["mode"] == "shadow", (sql, result)


def test_hyperchat_app_has_no_table_privilege_on_the_ledger_and_only_it_executes_the_readers():
    with db() as conn:
        for table in ("ledger_entries", "ledger_fx_provisional", "ledger_adjustments"):
            assert conn.execute("SELECT has_table_privilege('hyperchat_app', %s, 'SELECT')",
                                ("public." + table,)).fetchone()[0] is False, table
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT 1 FROM public.ledger_entries")
        for signature in SIGNATURES:
            for role in ROLES:
                allowed = conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                                       (role, signature)).fetchone()[0]
                assert allowed is (role == "hyperchat_app"), (role, signature)


def test_no_role_in_the_cluster_but_hyperchat_app_executes_the_readers_the_ledger_poster_included():
    """R1: the sweep is over the catalog, not a list, so a runtime role added later is covered too."""
    with fixture_db() as conn:
        roles = [r[0] for r in conn.execute(
            "SELECT rolname::text FROM pg_catalog.pg_roles WHERE rolname LIKE 'hyperchat%%' AND NOT rolsuper "
            "AND rolname <> ALL(%s) ORDER BY 1", (list(NOT_RUNTIME),))]
        assert {"hyperchat_ledger_poster", "hyperchat_ledger", "hyperchat_readonly"} <= set(roles)
        assert set(ROLES) - {"public"} <= set(roles)
        for signature in SIGNATURES:
            executes = {r for r in (*roles, "public") if conn.execute(
                "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (r, signature)).fetchone()[0]}
            assert executes == {"hyperchat_app"}, (signature, executes)


def test_the_readers_are_stable_definers_with_a_pinned_search_path():
    with db() as conn:
        rows = conn.execute(
            "SELECT p.proname, p.prosecdef, p.provolatile, p.proconfig FROM pg_catalog.pg_proc p "
            "WHERE p.pronamespace = 'public'::regnamespace AND p.proname = ANY(%s) ORDER BY 1",
            (["ledger_admin_summary", "ledger_admin_entries", "ledger_admin_fx"],)).fetchall()
    assert [r[0] for r in rows] == ["ledger_admin_entries", "ledger_admin_fx", "ledger_admin_summary"]
    for name, definer, volatility, config in rows:
        assert (definer, volatility, config) == (True, "s", ["search_path=pg_catalog, pg_temp"]), name


def test_the_limits_the_kind_and_the_dates_are_enforced_inside_the_function():
    sid, _ = _seed("lr-limits", 5)
    root = make_user("lr-limits-root" + DOMAIN, role="admin")
    now = datetime.now(UTC)
    with db() as conn:
        def entries(kind=None, from_=None, to=None, limit=50, offset=0):
            return conn.execute(ENTRIES, (root, sid, kind, from_, to, limit, offset)).fetchone()

        for bad in (dict(limit=0), dict(limit=201), dict(limit=None), dict(offset=-1), dict(offset=100001),
                    dict(offset=None), dict(kind="nope"), dict(from_=now, to=now - timedelta(days=1))):
            assert entries(**bad) == ("bad_request", None), bad
        assert conn.execute(FX, (root, None, 201)).fetchone() == ("bad_request", None)
        assert conn.execute(FX, (root, None, 0)).fetchone() == ("bad_request", None)
        assert entries(limit=200, offset=100000)[0] == "ok"
        first = entries(limit=2)[1]["entries"]
        second = entries(limit=2, offset=2)[1]["entries"]
        last = entries(limit=2, offset=4)[1]["entries"]
        assert [len(first), len(second), len(last)] == [2, 2, 1]
        ids = [e["id"] for e in first + second + last]
        assert len(set(ids)) == 5 and ids == sorted(ids, reverse=True)  # newest first, no row twice
        assert first[0]["amount_inr_paise"] == 1004 and last[0]["amount_inr_paise"] == 1000
        assert "provider_payment_id" not in first[0]
        assert len(entries(kind="creator_entitlement", limit=200)[1]["entries"]) == 5
        assert entries(kind="tds_withheld")[1]["entries"] == []
        window = entries(from_=now - timedelta(hours=3, minutes=30), to=now - timedelta(hours=1, minutes=30))[1]
        assert [e["amount_inr_paise"] for e in window["entries"]] == [1003, 1002]


def test_the_routes_serve_an_admin_and_refuse_everyone_else(app):
    sid, dids = _seed("lr-routes", 3)
    rid = _rate()
    _fx_record(dids[0], sid, rid)  # settled below
    _fx_record(dids[1], sid, rid)  # unsettled
    _entry(dids[0], sid, "fx_settlement_adjustment", "fx", 50)
    signed_in(app, "lr-routes-root" + DOMAIN, role="admin")

    r = app.get(f"{ROOT}/creators/{sid}/summary")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["mode"] == "shadow" and body["streamer_id"] == sid and body["unsettled_fx"] == 1
    assert {"balance_inr_paise", "eligible_net_inr_paise", "held_inr_paise"} <= set(body)
    assert {(t["entry_kind"], t["component"]): (t["entries"], t["amount_inr_paise"]) for t in body["totals"]} == {
        ("creator_entitlement", "creator"): (3, 3003), ("fx_settlement_adjustment", "fx"): (1, 50)}

    r = app.get(f"{ROOT}/entries", params={"streamer_id": sid, "kind": "creator_entitlement", "limit": 2})
    assert r.status_code == 200 and r.json()["mode"] == "shadow" and len(r.json()["entries"]) == 2
    assert [e["amount_inr_paise"] for e in r.json()["entries"]] == [1002, 1001]
    assert len(app.get(f"{ROOT}/entries", params={"streamer_id": sid}).json()["entries"]) == 4

    r = app.get(f"{ROOT}/fx", params={"streamer_id": sid})
    data = r.json()
    assert r.status_code == 200 and data["mode"] == "shadow"
    assert (data["unsettled_count"], data["unsettled_inr_paise"]) == (1, 8907)
    assert [x["settled"] for x in data["records"]] == [False, True]  # unsettled first

    assert app.get(f"{ROOT}/entries", params={"limit": 201}).status_code == 422
    assert app.get(f"{ROOT}/entries", params={"offset": 100001}).status_code == 422
    assert app.get(f"{ROOT}/entries", params={"kind": "nope"}).status_code == 422
    assert app.get(f"{ROOT}/fx", params={"limit": 0}).status_code == 422
    stamp = {"date_from": "2026-12-09T00:00:00", "date_to": "2026-12-08T00:00:00"}
    assert app.get(f"{ROOT}/entries", params=stamp).status_code == 400
    assert app.get(f"{ROOT}/entries", params={"streamer_id": "not-a-uuid"}).status_code == 404
    r = app.get(f"{ROOT}/creators/{uuid.uuid4()}/summary")
    assert (r.status_code, r.json()["error"]) == (404, "Creator not found")

    paths = (f"{ROOT}/creators/{sid}/summary", f"{ROOT}/entries", f"{ROOT}/fx")
    creator = new_browser(app)
    signed_in(creator, "lr-routes-creator" + DOMAIN)
    anonymous = new_browser(app)
    for path in paths:
        assert creator.get(path).status_code == 403, path
        assert anonymous.get(path).status_code == 401, path



# ── R2: the summary's balance is BEFORE payout blocks and exclusions; it says what would still stop a payout ──

def _summary(sid: str) -> dict:
    root = make_user(f"lr-r2-root-{uuid.uuid4().hex[:8]}{DOMAIN}", role="admin")
    with db() as conn:
        result, data = conn.execute(SUMMARY, (root, sid)).fetchone()
    assert result == "ok" and data["mode"] == "shadow"
    assert data["basis"] == "ledger balance before payout blocks and exclusions"
    return data


@pytest.mark.usefixtures("accounting_active")
def test_the_summary_shows_a_blocked_donation_without_its_ids():
    _monitor_ran()
    sid = _accounting_creator()
    assert _summary(sid)["payout_blocks"] == []
    did, pid = _paid(sid)
    dispute = _ref("dispute")
    _evidence(did, pid, "dispute", dispute, "open")
    _settle(did)
    data = _summary(sid)
    assert {"scope": "donation", "reason": "chargeback_open", "count": 1} in data["payout_blocks"]
    text = json.dumps(data)
    assert did not in text and pid not in text and dispute not in text  # reason and count only


@pytest.mark.usefixtures("accounting_active")
def test_the_summary_shows_the_fx_exclusion_of_a_creator_with_a_non_inr_donation():
    sid, _ = _payout_creator()  # a verified payout account, so the account checks pass
    paid_inr, _ = _paid(sid)
    assert _post(paid_inr) == "recognized"
    assert _summary(sid)["excluded_reason"] is None
    did, _ = _paid_in(sid, "1.00", "89.07", "USD")
    assert _post(did) == "recognized"
    assert _summary(sid)["excluded_reason"] == "fx_unreconciled"


@pytest.mark.usefixtures("accounting_active")
def test_the_summary_shows_a_missing_or_unverified_payout_account():
    (missing, _), (pending, _) = _payout_creator(None), _payout_creator("pending")
    assert _summary(missing)["excluded_reason"] == "account_missing"
    assert _summary(pending)["excluded_reason"] == "account_unverified"
    for sid in (missing, pending):  # the first applicable reason, in 0090's order: the account before FX
        did, _ = _paid_in(sid, "1.00", "89.07", "USD")
        assert _post(did) == "recognized"
    assert (_summary(missing)["excluded_reason"], _summary(pending)["excluded_reason"]) == (
        "account_missing", "account_unverified")
