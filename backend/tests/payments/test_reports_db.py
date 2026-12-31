"""Monthly financial reports and agency statements (7.9, 12.6, migration 0151; owner Q-13). Information only.

Ledger rows are posted by the real walkers and then dated into the past as the schema owner (a test-only step: a report
covers only whole days that ended more than 24 hours ago). Synthetic rows only."""

import hashlib
import json
import re
import threading
import time
import uuid
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest

from tests.agency.test_agency_commission_accrual_db import accrue, expected, seed_rate
from tests.agency.test_agency_commission_rates_db import admin, affiliation
from tests.agency.test_agency_invoicing_db import store  # noqa: F401 (the fixture)
from tests.agency.test_agency_payments_db import _forget_switches, approved, enabled, pay, void  # noqa: F401 (fixtures)
from tests.agency.test_agency_payout_countries_db import _forget_countries  # noqa: F401 (autouse)
from tests.agency.test_agency_portal_db import AGENCY, PASSWORD, owner, portal  # noqa: F401 (portal: the fixture)
from tests.integration import (acting_admin, db, fixture_db, make_streamer, make_user, mark_creators, new_browser,
                               requires_db)
from tests.payments.test_ledger_db import LEDGER, _paid_in, _post, as_role
from tests.payments.test_payout_batches_db import (  # noqa: F401 (policy: the fixture)
    _admin_session, _approve, _creator as payout_creator, _digest, _earn as payout_earn, _export, _monitor_ran, _post_with,
    _resolve_mismatches, policy)
from tests.payments.test_payout_fence_db import _batch_of
from tests.stepup import session_read_check
from tests.stepup.test_mfa_api import ceremony
from tests.stepup.test_sec_a_f_db import GRANT, api  # noqa: F401 (api: the fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("accounting_active")]
ADM = "/api/v1/admin/reports"
STATEMENTS = "/api/v1/agency/statements"
REFUSED = psycopg.errors.InsufficientPrivilege
IST = timedelta(hours=5, minutes=30)


def today_ist() -> date:
    return (datetime.now(UTC) + IST).date()


@pytest.fixture(autouse=True)
def clean_reports():
    """Reports are append-only: removed here, as the owner, on the scratch database only."""
    def wipe():
        with fixture_db() as conn:
            if conn.execute("SELECT to_regclass('public.report_versions')").fetchone()[0] is None:
                return
            conn.execute("ALTER TABLE public.report_versions DISABLE TRIGGER report_versions_append_only")
            conn.execute("DELETE FROM public.report_versions")
            conn.execute("ALTER TABLE public.report_versions ENABLE TRIGGER report_versions_append_only")
            conn.execute("DELETE FROM public.report_settings")
            conn.execute("DELETE FROM public.system_alerts WHERE source = 'reports'")

    wipe()
    yield
    wipe()


def switch_on() -> None:
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.report_settings (enabled) VALUES (true)")


def date_back(donation: str, when: datetime) -> None:
    with fixture_db() as conn:
        for table in ("ledger_entries", "agency_commission_accruals"):
            conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {table}_append_only")
            conn.execute(f"UPDATE public.{table} SET posted_at = %s WHERE donation_id = %s", (when, donation))
            conn.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {table}_append_only")


def posted_donation(when: datetime, amount: str = "1000") -> str:
    streamer = make_streamer("authtest-rep-" + hashlib.sha256(f"{when}{amount}".encode()).hexdigest()[:8])
    did, _ = _paid_in(streamer, amount, amount, "INR")
    _post(did)
    date_back(did, when)
    return did


def month_call(kind: str, agency, month: date) -> tuple:
    with as_role(LEDGER) as conn:
        return conn.execute("SELECT o_result, o_report::text, o_version FROM public.report_generate_month(%s, %s, %s)",
                            (kind, agency, month)).fetchone()


def test_reports_ship_switched_off(portal):  # noqa: F811
    a, h = admin(portal, "rep-off-root")
    day = today_ist() - timedelta(days=10)
    r = a.post(ADM, json={"kind": "platform", "from": str(day), "to": str(day)}, headers=h)
    assert r.status_code == 409 and r.json()["error"] == "Reports are switched off", r.text
    assert month_call("platform", None, date(2026, 1, 1))[0] == "disabled"
    assert a.get(ADM).json() == {"reports": []}


def test_only_the_named_roles_reach_the_report_functions_and_nobody_writes_the_tables():
    for role in ("hyperchat_worker", "hyperchat_auth", "hyperchat_readonly"):
        with pytest.raises(REFUSED), db(role) as conn:
            conn.execute("SELECT * FROM public.report_generate_month('platform', NULL, '2026-01-01')")
    with pytest.raises(REFUSED), db() as conn:
        conn.execute("SELECT * FROM public.report_generate_month('platform', NULL, '2026-01-01')")
    with pytest.raises(REFUSED), as_role(LEDGER) as conn:
        conn.execute("SELECT * FROM public.report_admin_list(gen_random_uuid(), NULL, NULL, 10, 0)")
    for sql in ("SELECT count(*) FROM public.report_versions",
                "INSERT INTO public.report_settings (enabled) VALUES (true)"):
        with pytest.raises(REFUSED), db() as conn:
            conn.execute(sql)


def test_a_range_report_is_stored_once_with_its_hashes_and_its_figures_match_the_ledger(portal):  # noqa: F811
    switch_on()
    day = today_ist() - timedelta(days=10)
    noon = datetime(day.year, day.month, day.day, 12, tzinfo=UTC) - IST
    did = posted_donation(noon)
    a, h = admin(portal, "rep-range-root")
    body = {"kind": "platform", "from": str(day), "to": str(day)}
    made = a.post(ADM, json=body, headers=h)
    assert made.status_code == 201, made.text
    again = a.post(ADM, json=body, headers=h)
    assert again.status_code == 200 and again.json()["result"] == "exists"
    assert again.json()["report_id"] == made.json()["report_id"]
    r = a.get(f"{ADM}/{made.json()['report_id']}")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store", r.text
    report = r.json()["report"]
    assert hashlib.sha256(report["data_json"].encode()).hexdigest() == report["data_sha256"]
    assert hashlib.sha256(report["csv"].encode()).hexdigest() == report["csv_sha256"]
    assert report["csv"].startswith("# HYPERCHAT REPORT - INFORMATION ONLY")
    data = json.loads(report["data_json"])
    assert data["reconciliation"]["ok"] is True
    with fixture_db() as conn:
        expected = dict(conn.execute("SELECT component, sum(amount_inr_paise)::bigint FROM public.ledger_entries "
                                     "WHERE donation_id = %s AND entry_kind <> 'component_reversal' GROUP BY 1",
                                     (did,)).fetchall())
    closing = {}
    for key, value in data["closing"].items():
        closing[key.rsplit("/", 1)[1]] = closing.get(key.rsplit("/", 1)[1], 0) + int(value["inr"])
    for component in ("gross", "platform", "creator"):
        assert closing[component] >= expected[component], component  # this donation is inside the closing totals
    waiting = [line for line in data["lines"] if line["status"] == "unavailable"]
    assert waiting and all(line["amount_inr_paise"] is None for line in waiting)  # never zero for a missing source


# ── the named administrator must be signed in (owner decision 2026-12-23) ──────────────────────────────────────

RANGE = "SELECT * FROM public.report_request_range(%s, 'platform', NULL, %s, %s)"
LIST = "SELECT * FROM public.report_admin_list(%s, NULL, NULL, 50, 0)"
GET = "SELECT * FROM public.report_admin_get(%s, %s)"
OLD_RULE = "SELECT EXISTS (SELECT 1 FROM public.users WHERE id = %s AND role = 'admin' AND is_active)"


def direct(sql: str, *args) -> list[tuple]:
    """Straight to the database as the API's role: no route, so no sign-in check in front of it."""
    with db() as conn:
        return conn.execute(sql, args).fetchall()


def change_session(session: str, change: str) -> None:
    with fixture_db() as conn:
        assert conn.execute(f"UPDATE public.sessions SET {change} WHERE id = %s", (session,)).rowcount == 1


def change_user(user: str, change: str) -> None:
    with fixture_db() as conn:
        assert conn.execute(f"UPDATE public.users SET {change} WHERE id = %s", (user,)).rowcount == 1


def _never_signed_in() -> str:
    return make_user(f"rep-never-{uuid.uuid4().hex[:8]}@authtest.invalid", role="admin", password=None)


def _after(target: str, change: str) -> str:
    by = acting_admin()
    (change_session if target == "session" else change_user)(getattr(by, target).id, change)
    return by.user.id


NOT_SIGNED_IN = {  # who is named -> does the old rule (active administrator) still accept them?
    "never signed in": (_never_signed_in, True),
    "idle expired": (lambda: _after("session", "idle_expires_at = now() - interval '1 second'"), True),
    "absolutely expired": (lambda: _after("session", "absolute_expires_at = now() - interval '1 second'"), True),
    "revoked": (lambda: _after("session", "revoked_at = now() - interval '1 second'"), True),
    "disabled, session live": (lambda: _after("user", "is_active = false"), False),
    "role removed, session live": (lambda: _after("user", "role = 'user'"), False),
    "unknown id": (lambda: str(uuid.uuid4()), False),
    "another account's session id": (lambda: acting_admin().session.id, False),
    "nobody": (lambda: None, False),
}


@pytest.mark.parametrize("who", NOT_SIGNED_IN)
def test_an_administrator_who_is_not_signed_in_is_refused_by_the_database_itself(portal, who):  # noqa: F811
    switch_on()
    signed_in = acting_admin().user.id  # another administrator IS signed in throughout: that must not help
    day, other_day = (today_ist() - timedelta(days=n) for n in (10, 11))
    [(result, report, _)] = direct(RANGE, signed_in, day, day)
    assert result == "created"
    make, old_rule_accepts = NOT_SIGNED_IN[who]
    named = make()
    with fixture_db() as conn:
        assert conn.execute(OLD_RULE, (named,)).fetchone()[0] is old_rule_accepts
        if who.endswith("session live"):  # refused for the account, not for want of a session
            assert conn.execute("SELECT count(*) FROM public.sessions WHERE user_id = %s AND revoked_at IS NULL "
                                "AND idle_expires_at > now() AND absolute_expires_at > now()", (named,)).fetchone()[0] == 1
    for rows in (direct(RANGE, named, other_day, other_day), direct(RANGE, named, day, day), direct(LIST, named),
                 direct(GET, named, report)):
        assert len(rows) == 1 and rows[0][0] == "not_authorized" and set(rows[0][1:]) == {None}, rows
    with fixture_db() as conn:  # nothing was stored under anybody's name
        assert conn.execute("SELECT report_id, actor_user_id::text FROM public.report_versions").fetchall() == [
            (report, signed_in)]
    assert direct(RANGE, signed_in, other_day, other_day)[0][0] == "created"  # the same call, by one who is signed in


@pytest.mark.parametrize("expiry", ["idle_expires_at", "absolute_expires_at"])
def test_a_session_that_ends_while_the_transaction_is_open_is_refused(portal, expiry):  # noqa: F811
    """The clock decides, not the start of the transaction: by now() this session would still be live."""
    switch_on()
    by, day = acting_admin(), today_ist() - timedelta(days=10)
    [(_, report, _)] = direct(RANGE, by.user.id, day, day)
    other_day = day - timedelta(days=1)
    calls = ((RANGE, (by.user.id, other_day, other_day)), (LIST, (by.user.id,)), (GET, (by.user.id, report)))
    with db() as conn:
        conn.execute("BEGIN")
        assert conn.execute(LIST, (by.user.id,)).fetchone()[0] == "ok"  # it starts while the session is live
        change_session(by.session.id, f"{expiry} = clock_timestamp()")
        with fixture_db() as owner_conn:
            ended = owner_conn.execute(f"SELECT {expiry} FROM public.sessions WHERE id = %s",
                                       (by.session.id,)).fetchone()[0]
        assert conn.execute("SELECT now() < %s AND %s < clock_timestamp()", (ended, ended)).fetchone()[0]
        for sql, args in calls:
            rows = conn.execute(sql, args).fetchall()
            assert len(rows) == 1 and rows[0][0] == "not_authorized" and set(rows[0][1:]) == {None}, rows
        conn.execute("COMMIT")
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.report_versions").fetchone()[0] == 1


def test_the_three_functions_work_in_a_read_committed_transaction_only(portal):  # noqa: F811
    switch_on()
    by, day = acting_admin().user.id, today_ist() - timedelta(days=10)
    [(_, report, _)] = direct(RANGE, by, day, day)
    other_day = day - timedelta(days=1)
    calls = ((RANGE, (by, other_day, other_day)), (LIST, (by,)), (GET, (by, report)),
             (LIST, (None,)))  # nobody: the level is refused before the name is looked at
    for level in ("REPEATABLE READ", "SERIALIZABLE"):
        for sql, args in calls:
            with db() as conn:
                conn.execute(f"BEGIN ISOLATION LEVEL {level}")
                with pytest.raises(psycopg.errors.InvalidTransactionState, match="READ COMMITTED transaction only"):
                    conn.execute(sql, args)
                conn.execute("ROLLBACK")
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.report_versions").fetchone()[0] == 1
    with db() as conn:
        conn.execute("BEGIN ISOLATION LEVEL READ COMMITTED")
        assert [conn.execute(sql, args).fetchone()[0] for sql, args in calls] == [
            "created", "ok", "ok", "not_authorized"]
        conn.execute("COMMIT")


def test_a_signed_in_administrator_keeps_every_door_and_one_live_session_is_enough(portal):  # noqa: F811
    switch_on()
    by = acting_admin()
    with fixture_db() as conn:  # an older, ended session beside the live one changes nothing
        conn.execute("INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, "
                     "absolute_expires_at, revoked_at) VALUES (%s, %s, %s, now() + interval '1 hour', "
                     "now() + interval '1 hour', now() - interval '1 minute')",
                     (by.user.id, uuid.uuid4().hex * 2, uuid.uuid4().hex * 2))
    day = today_ist() - timedelta(days=10)
    [(result, report, version)] = direct(RANGE, by.user.id, day, day)
    assert (result, version) == ("created", 1)
    assert direct(RANGE, by.user.id, day, day) == [("exists", report, 1)]
    assert [row[:2] for row in direct(LIST, by.user.id)] == [("ok", report)]
    assert [row[:2] for row in direct(GET, by.user.id, report)] == [("ok", report)]
    change_session(by.session.id, "revoked_at = now()")  # signing out closes them at once
    assert [direct(LIST, by.user.id)[0][0], direct(GET, by.user.id, report)[0][0]] == ["not_authorized"] * 2


@pytest.mark.parametrize("case", session_read_check.CASES)
@pytest.mark.parametrize("sql", (LIST, GET), ids=("list", "get"))
def test_the_two_reads_check_the_session_as_it_is_now(portal, sql, case):  # noqa: F811
    switch_on()
    day = today_ist() - timedelta(days=10)
    [(_, report, _)] = direct(RANGE, acting_admin().user.id, day, day)
    result, more = sql.replace("*", "o_result", 1), (report,) if sql is GET else ()
    session_read_check.CASES[case](lambda conn, who: conn.execute(result, (who, *more)).fetchone()[0])


def test_the_timer_needs_no_session_and_can_name_no_administrator(portal):  # noqa: F811
    switch_on()
    month = _month_back(2)
    posted_donation(datetime(month.year, month.month, 10, 12, tzinfo=UTC))
    signed_in = acting_admin().user.id
    result, report, _ = month_call("platform", None, month)
    assert result == "created"
    with fixture_db() as conn:
        assert conn.execute("SELECT generated_by, actor_user_id FROM public.report_versions WHERE report_id = %s",
                            (report,)).fetchone() == ("timer", None)
    day = today_ist() - timedelta(days=10)
    for sql, args in ((RANGE, (signed_in, day, day)), (LIST, (signed_in,)), (GET, (signed_in, report)),
                      ("SELECT * FROM public.report_generate_core('platform', NULL, %s, %s, now(), 'admin', %s)",
                       (day, day, signed_in))):
        with pytest.raises(REFUSED), as_role(LEDGER) as conn:
            conn.execute(sql, args)
    with pytest.raises(REFUSED):  # nor may the API's role pass by the check through the internal function
        direct("SELECT * FROM public.report_generate_core('platform', NULL, %s, %s, now(), 'admin', %s)",
               day, day, signed_in)


def test_today_is_too_early_and_a_range_over_a_year_is_refused(portal):  # noqa: F811
    switch_on()
    a, h = admin(portal, "rep-early-root")
    r = a.post(ADM, json={"kind": "platform", "from": str(today_ist()), "to": str(today_ist())}, headers=h)
    assert r.status_code == 409 and r.json()["error"].startswith("Only whole days")
    r = a.post(ADM, json={"kind": "platform", "from": "2024-01-01", "to": "2025-06-01"}, headers=h)
    assert r.status_code == 400
    assert a.post(ADM, json={"kind": "agency", "from": "2026-01-01", "to": "2026-01-02"}, headers=h).status_code == 422


def test_an_agency_reads_only_its_own_statement_with_totals_and_no_creator_money(portal):  # noqa: F811
    switch_on()
    aff, streamer = affiliation(portal, "rep-ag")
    last_month = (today_ist().replace(day=1) - timedelta(days=1)).replace(day=1)
    month = (last_month - timedelta(days=1)).replace(day=1)  # two back: never inside the 24 hour grace
    when = datetime(month.year, month.month, 10, 12, tzinfo=UTC)
    seed_rate(aff, 200, when - timedelta(days=2))
    did, _ = _paid_in(streamer, "1000", "1000", "INR")
    _post(did)
    assert accrue(did) is not None
    date_back(did, when)
    with fixture_db() as conn:
        agency = str(conn.execute("SELECT agency_id FROM public.agency_affiliations WHERE id = %s", (aff,)).fetchone()[0])
        email = conn.execute("SELECT email FROM public.agency_accounts WHERE agency_id = %s", (agency,)).fetchone()[0]
    result, report_id, version = month_call("agency", agency, month)
    assert (result, version) == ("created", 1)
    b = new_browser(portal)
    login = b.post("/api/v1/agency/auth/login", json={"email": email, "password": PASSWORD}, headers=AGENCY)
    assert login.status_code == 200, login.text
    listed = b.get(STATEMENTS, headers=AGENCY).json()["statements"]
    assert [s["report_id"] for s in listed] == [report_id]
    statement = b.get(f"{STATEMENTS}/{report_id}", headers=AGENCY).json()["statement"]
    text = statement["data_json"]
    for hidden in (did, streamer, "fee_bp", "applied_bp", "streamer_id", "donation_id", "platform_allocation"):
        assert hidden not in text, hidden
    data = json.loads(text)
    assert data["reconciliation"]["ok"] is True
    accrued = [line for line in data["lines"] if line["key"] == "accrued_in_period"]
    assert expected(did, 200)[0] > 0
    assert [(line["currency"], line["amount_minor"]) for line in accrued] == [("INR", str(expected(did, 200)[0]))]
    other, _, _ = owner(portal, "rep-other")
    assert other.get(f"{STATEMENTS}/{report_id}", headers=AGENCY).status_code == 404
    assert other.get(STATEMENTS, headers=AGENCY).json() == {"statements": []}
    assert new_browser(portal).get(STATEMENTS, headers=AGENCY).status_code == 401

    a, h = admin(portal, "rep-ag-root")  # closed not for cause: earlier periods stay readable (OD-P5 restricted)
    assert a.post(f"/api/v1/admin/agencies/{agency}/close", json={"cause": "agency_request", "note": "ended"},
                  headers=h).status_code == 200
    back = new_browser(portal)
    assert back.post("/api/v1/agency/auth/login", json={"email": email, "password": PASSWORD},
                     headers=AGENCY).status_code == 200
    assert [s["report_id"] for s in back.get(STATEMENTS, headers=AGENCY).json()["statements"]] == [report_id]
    assert back.get(f"{STATEMENTS}/{report_id}", headers=AGENCY).status_code == 200


def test_a_correction_needs_a_recorded_owner_and_a_passkey(portal):  # noqa: F811
    switch_on()
    day = today_ist() - timedelta(days=9)
    a, h = admin(portal, "rep-fix-root")
    made = a.post(ADM, json={"kind": "platform", "from": str(day), "to": str(day)}, headers=h)
    assert made.status_code == 201, made.text
    rid = made.json()["report_id"]
    reason = {"reason": "a correction without a passkey"}
    r = a.post(f"{ADM}/{rid}/correct", json=reason, headers=h)
    assert r.status_code == 403 and r.json()["reason"] == "step_up_required", r.text
    with db() as conn:  # no recorded owner in this database unless a test wrote one
        result = conn.execute("SELECT o_result FROM public.report_correct(%s, %s)", (rid, "no passkey grant here"))
        assert result.fetchone()[0] in ("owner_unset", "owner_inactive", "step_up_required")
    assert a.post(f"{ADM}/{rid}/correct", json={"reason": "short"}, headers=h).status_code == 422
    with fixture_db() as conn:  # append-only for the owner too
        for sql in ("UPDATE public.report_versions SET reason = 'x'", "DELETE FROM public.report_versions"):
            with pytest.raises(REFUSED):
                conn.execute(sql)


def test_the_recorded_owner_corrects_the_newest_version_and_the_old_one_stays(api, policy):  # noqa: F811
    switch_on()
    day = today_ist() - timedelta(days=8)
    noon = datetime(day.year, day.month, day.day, 12, tzinfo=UTC) - IST
    posted_donation(noon)
    a, h, auth, owner_id = _admin_session(api, "rep-own")
    policy(owner_id)
    made = a.post(ADM, json={"kind": "platform", "from": str(day), "to": str(day)}, headers=h)
    assert made.status_code == 201, made.text
    first = made.json()["report_id"]

    def correct(rid: str):
        grant = ceremony(a, h, auth, "report.correct", f"report:{rid}", {})["grant_id"]
        return a.post(f"{ADM}/{rid}/correct", json={"reason": "a late entry belongs to that day"},
                      headers={**h, GRANT: grant})

    same = correct(first)
    assert same.status_code == 200 and same.json()["result"] == "unchanged", same.text
    posted_donation(noon, "500")  # the ledger for that day is now different
    fixed = correct(first)
    assert fixed.status_code == 200 and (fixed.json()["result"], fixed.json()["version"]) == ("corrected", 2), fixed.text
    old, new = (a.get(f"{ADM}/{r}").json()["report"] for r in (first, fixed.json()["report_id"]))
    assert old["version"] == 1 and old["data_sha256"] != new["data_sha256"] and new["reason"]
    assert correct(first).json()["error"] == "Only the newest version of a report can be corrected"


def test_a_csv_cell_cannot_start_a_formula():
    with fixture_db() as conn:
        for text in ("=1+1", "+1", "-1", "@cmd", "\t=1"):
            cell = conn.execute("SELECT public.report_csv_cell(%s)", (text,)).fetchone()[0]
            assert cell.startswith('"\''), (text, cell)
        assert conn.execute("SELECT public.report_csv_cell(%s)", ('a "b"\nc',)).fetchone()[0] == '"a ""b"" c"'


def _month_back(n: int) -> date:
    first = today_ist().replace(day=1)
    for _ in range(n):
        first = (first - timedelta(days=1)).replace(day=1)
    return first


def _alerts(conn) -> list[tuple]:
    return conn.execute("SELECT message, severity, context ->> 'report_kind', context ->> 'agency_id', context ->> 'from' "
                        "FROM public.system_alerts WHERE source = 'reports' ORDER BY created_at").fetchall()


def test_a_group_that_first_appears_in_a_later_month_does_not_break_the_chain(portal):  # noqa: F811
    """The opening holds only groups with an entry before the period, as the earlier month's stored closing does: a
    group (here USD) that appears for the first time in month 2 is no 'opening_mismatch'."""
    from tests.payments.test_accounting_db import _creator
    from tests.payments.test_ledger_fx_settlement_db import _rzp_usd
    switch_on()
    one, two = _month_back(3), _month_back(2)
    posted_donation(datetime(one.year, one.month, 10, 12, tzinfo=UTC))
    assert month_call("platform", None, one)[0] == "created"
    did, _ = _rzp_usd(_creator())
    date_back(did, datetime(two.year, two.month, 10, 12, tzinfo=UTC))
    result, report_id, version = month_call("platform", None, two)
    assert (result, version) == ("created", 1), result
    with fixture_db() as conn:
        data = json.loads(conn.execute("SELECT data_json FROM public.report_versions WHERE report_id = %s",
                                       (report_id,)).fetchone()[0])
    assert any("/USD/" in key for key in data["closing"])
    # the old rule, put back here: an opening with EVERY group posted before the period's end, new ones as 0/0
    with fixture_db() as conn:
        first, second = [json.loads(r[0]) for r in conn.execute(
            "SELECT data_json FROM public.report_versions WHERE kind = 'platform' ORDER BY from_date").fetchall()]
        start, end = conn.execute("SELECT period_start, period_end FROM public.report_versions WHERE report_id = %s",
                                  (report_id,)).fetchone()
        old_opening = conn.execute(
            "SELECT jsonb_object_agg(g.k, jsonb_build_object('minor', g.o_minor::text, 'inr', g.o_inr::text)) FROM ("
            "SELECT l.provider || '/' || l.currency::text || '/' || l.entry_kind || '/' || l.component AS k, "
            "COALESCE(sum(l.amount_minor) FILTER (WHERE l.posted_at < %s), 0) AS o_minor, "
            "COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.posted_at < %s), 0) AS o_inr "
            "FROM public.ledger_entries l WHERE l.posted_at < %s GROUP BY 1) g", (start, start, end)).fetchone()[0]
    assert not any("/USD/" in key for key in first["closing"])
    assert any("/USD/" in key for key in old_opening)  # the old rule names the new group...
    assert old_opening != first["closing"]  # ...so it would not equal month 1's stored closing: a refusal for good
    assert second["opening"] == first["closing"]  # the fix: only groups with an earlier entry


def test_an_entry_dated_into_a_stored_month_still_stops_the_next_month(portal):  # noqa: F811
    switch_on()
    one, two = _month_back(3), _month_back(2)
    posted_donation(datetime(one.year, one.month, 10, 12, tzinfo=UTC))
    assert month_call("platform", None, one)[0] == "created"
    posted_donation(datetime(one.year, one.month, 11, 12, tzinfo=UTC), "777")  # a late entry in the stored month
    for _ in range(2):  # the timer runs again: refused again, still one alert, nothing stored
        assert month_call("platform", None, two)[0] == "opening_mismatch"
    with fixture_db() as conn:
        assert _alerts(conn) == [("report_opening_mismatch", "error", "platform", None, str(two))]
        assert conn.execute("SELECT count(*) FROM public.report_versions WHERE from_date = %s", (two,)).fetchone()[0] == 0


def test_a_released_hold_is_not_shown_as_on_hold(portal):  # noqa: F811
    from tests.agency.test_agency_invoicing_db import eligible, partner
    _, _, agency_id, aff = partner(portal, "rep-held")
    held = eligible(agency_id, aff, 200, state="on_hold")  # posted on hold: affiliation_not_active

    def position(conn) -> dict:
        lines = conn.execute("SELECT public.report_build_agency(%s, '2000-01-01', now() + interval '1 day') -> 'lines'",
                             (agency_id,)).fetchone()[0]
        return {x["key"]: x["amount_minor"] for x in lines if x["section"] == "commission_position"}

    def old_position(conn) -> dict:  # the old rule, put back here: the accrual's own state, which never changes
        return dict(conn.execute("SELECT 'on_hold_' || a.hold_reason, sum(public.agency_commission_net_minor(a.donation_id))"
                                 "::text FROM public.agency_commission_accruals a WHERE a.donation_id = %s "
                                 "AND a.state = 'on_hold' GROUP BY 1", (held,)).fetchall())

    with fixture_db() as conn, conn.transaction(force_rollback=True):
        assert position(conn) == {"on_hold_affiliation_not_active": "200"}
        # lifts are refused until G7, so the seam is redrawn TEST-ONLY inside one owner transaction, rolled back
        conn.execute("CREATE OR REPLACE FUNCTION public.agency_affiliation_was_active(p_affiliation uuid, "
                     "p_at timestamptz) RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER "
                     "SET search_path = pg_catalog, public, pg_temp AS $$ SELECT true $$")
        conn.execute("SELECT public.agency_commission_hold_lift(%s, 'active_at_checkout', NULL, NULL, %s::uuid[], 1, "
                     "200, 'TEST-ONLY lift')", (agency_id, [held]))
        assert position(conn) == {"released_from_hold": "200"}
        assert old_position(conn) == {"on_hold_affiliation_not_active": "200"}  # the old rule still said on hold


def _commission_without_accrual(conn, aff: str, when: datetime, kind: str = "agency_commission_accrued",
                                version: int = 0) -> tuple:
    return conn.execute("INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, "
                 "amount_minor, amount_inr_paise, provider, account, provider_payment_id, source_version, "
                 "agreement_id, rate_bp, rule_digest, posted_at) VALUES (gen_random_uuid(), gen_random_uuid(), "
                 "%s, 'commission', 'INR', 100, 100, 'razorpay', 'primary', "
                 "'pay_TESTreports', %s, %s, 300, md5('t'), %s) RETURNING donation_id, id",
                 (kind, version, aff, when)).fetchone()


def _reconciles(conn, agency_id: str) -> tuple[bool, bool]:
    """(the agency's statement, the platform report's check that every commission entry has its accrual)"""
    ok = conn.execute("SELECT (public.report_build_agency(%s, '2000-01-01', now() + interval '1 day') "
                      "-> 'reconciliation' ->> 'ok')::boolean", (agency_id,)).fetchone()[0]
    checks = conn.execute("SELECT public.report_build_platform('2000-01-01', now() + interval '1 day') "
                          "-> 'reconciliation' -> 'checks'").fetchone()[0]
    return ok, {c["name"]: c["ok"] for c in checks}["every_commission_entry_has_its_accrual"]


@pytest.mark.parametrize("kind, version", [("agency_commission_accrued", 0), ("held_move", 1)])
def test_a_commission_entry_with_no_accrual_at_all_fails_the_agency_reconciliation(portal, kind, version):  # noqa: F811
    from tests.agency.test_agency_invoicing_db import partner
    _, _, agency_id, aff = partner(portal, f"rep-noaccrual-{version}")
    old_rule = ("SELECT NOT EXISTS (SELECT 1 FROM public.ledger_entries l WHERE l.entry_kind = 'agency_commission_accrued' "
                "AND l.donation_id IN (SELECT donation_id FROM public.agency_commission_accruals WHERE agency_id = %s) "
                "AND NOT EXISTS (SELECT 1 FROM public.agency_commission_accruals a WHERE a.ledger_entry_id = l.id))")
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        assert _reconciles(conn, agency_id) == (True, True)
        _commission_without_accrual(conn, aff, datetime.now(UTC), kind, version)
        assert conn.execute(old_rule, (agency_id,)).fetchone()[0] is True  # the old rule never saw this entry
        assert _reconciles(conn, agency_id) == (False, False)


@pytest.mark.parametrize("named, kind, version, both", [
    ("own", "agency_commission_accrued", 0, (True, True)),  # the row the poster writes
    ("unknown", "agency_commission_accrued", 0, (False, False)),
    ("own", "held_move", 1, (False, True)),  # the platform report compares donation and partnership only
])
def test_an_accrual_whose_entry_names_another_partnership_or_kind_does_not_reconcile(portal, named, kind, version, both):  # noqa: F811,E501
    from tests.agency.test_agency_invoicing_db import partner
    _, _, agency_id, aff = partner(portal, f"rep-named-{named}-{version}")
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        assert _reconciles(conn, agency_id) == (True, True)
        now = datetime.now(UTC)
        did, entry = _commission_without_accrual(conn, aff if named == "own" else str(uuid.uuid4()), now, kind, version)
        conn.execute("INSERT INTO public.agency_commission_accruals (donation_id, affiliation_id, agency_id, streamer_id, "
                     "currency, rate_bp, fee_bp, applied_bp, amount_minor, amount_inr_paise, state, ledger_entry_id, "
                     "posted_at) VALUES (%s, %s, %s, gen_random_uuid(), 'INR', 300, 1100, 300, 100, 100, 'accrued', %s, %s)",
                     (did, aff, agency_id, entry, now))
        assert _reconciles(conn, agency_id) == both


# ── agency payments (0106) in the reports ──────────────────────────────────────────────

LONG_AGO = datetime(2000, 1, 1, tzinfo=UTC)


def _now(conn) -> datetime:
    return conn.execute("SELECT clock_timestamp()").fetchone()[0]


def _lines(conn, agency, start, end) -> list[dict]:
    if agency:
        return conn.execute("SELECT public.report_build_agency(%s, %s, %s) -> 'lines'", (agency, start, end)).fetchone()[0]
    return conn.execute("SELECT public.report_build_platform(%s, %s) -> 'lines'", (start, end)).fetchone()[0]


def _payments(conn, agency, start, end) -> tuple:
    """(recorded, voided, standing) in INR; the line is always there, also when nothing was paid."""
    rows = {x["key"]: x for x in _lines(conn, agency, start, end)
            if x["section"] == ("agency_payments" if agency else "agency_payments/all_accounts") and x["currency"] == "INR"}
    assert all(x["status"] == "recorded" and "not confirmed" in x["note"] for x in rows.values())
    return tuple(int(rows[k]["amount_minor"]) for k in ("recorded_in_period", "voided_in_period",
                                                        "recorded_and_not_voided_at_period_end"))


def test_an_agency_payment_counts_when_it_was_recorded_and_a_later_void_never_changes_that_period(enabled, store):  # noqa: F811
    _, _, agency, invoice, a, h = approved(enabled, "rep-pay", "XQ")
    _, _, other, _, _, _ = approved(enabled, "rep-pay2", "XR")
    with fixture_db() as conn:
        before = _now(conn)
        platform = _payments(conn, None, LONG_AGO, before)
        assert _payments(conn, agency, LONG_AGO, before) == (0, 0, 0)  # a real zero, not a missing line
    assert pay(a, h, invoice, "UTR-REPORT").status_code == 201
    with fixture_db() as conn:
        paid = _now(conn)
        assert _payments(conn, agency, before, paid) == (3000, 0, 3000)
        assert _payments(conn, agency, LONG_AGO, before) == (0, 0, 0)  # not in the period before it
        assert _payments(conn, other, before, paid) == (0, 0, 0)  # another agency never sees it
        assert _payments(conn, None, before, paid) == (3000, 0, platform[2] + 3000)
        assert "UTR-REPORT" not in json.dumps(_lines(conn, agency, before, paid))  # no bank reference in a report
        position = {x["key"]: int(x["amount_minor"]) for x in _lines(conn, agency, before, paid)
                    if x["section"] == "invoicing_position"}
        assert position == {"eligible": 10000, "reserved_by_invoices": 0, "paid": 3000, "available_to_invoice": 7000}
    assert void(a, h, invoice).status_code == 200
    with fixture_db() as conn:
        voided = _now(conn)
        assert _payments(conn, agency, before, paid) == (3000, 0, 3000)  # the finished period stays as it was
        assert _payments(conn, agency, paid, voided) == (0, 3000, 0)  # the void counts where it was recorded
        assert _payments(conn, None, paid, voided) == (0, 3000, platform[2])


# ── what stops or repeats a run ─────────────────────────────────────────────────────────────────────────────────

MONTH = "SELECT o_result, o_report::text, o_version FROM public.report_generate_month(%s, %s, %s)"


def _somebody_waits_for(watch, holder) -> bool:
    """pg_locks, not pg_stat_activity: the owner may not see another role's query or wait there."""
    return watch.execute("SELECT EXISTS (SELECT 1 FROM pg_locks l WHERE NOT l.granted AND %s = "
                         "ANY(pg_blocking_pids(l.pid)))", (holder.info.backend_pid,)).fetchone()[0]


def test_figures_that_do_not_reconcile_are_not_stored_and_give_one_alert(portal):  # noqa: F811
    from tests.agency.test_agency_invoicing_db import partner
    switch_on()
    _, _, agency_id, aff = partner(portal, "rep-alert")
    month = _month_back(2)
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        _commission_without_accrual(conn, aff, datetime(month.year, month.month, 10, 12, tzinfo=UTC))
        for _ in range(2):
            assert conn.execute(MONTH, ("agency", agency_id, month)).fetchone() == ("not_reconciled", None, None)
        assert _alerts(conn) == [("report_not_reconciled", "critical", "agency", str(agency_id), str(month))]
        assert conn.execute("SELECT count(*) FROM public.report_versions").fetchone()[0] == 0


def test_two_runs_at_once_store_one_report(portal):  # noqa: F811
    switch_on()
    month, second = _month_back(2), []
    worker = threading.Thread(target=lambda: second.append(month_call("platform", None, month)))
    with as_role(LEDGER) as conn, fixture_db() as watch:
        with conn.transaction():
            first = conn.execute(MONTH, ("platform", None, month)).fetchone()
            assert first[0] == "created"
            worker.start()
            deadline = time.monotonic() + 20
            while not _somebody_waits_for(watch, conn):
                assert time.monotonic() < deadline and not second, "the second run did not wait for the first"
                time.sleep(0.05)
        worker.join(20)
    assert second == [("exists", first[1], 1)]
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.report_versions").fetchone()[0] == 1


# ── the second session check: after the wait, before the insert (owner decision 2026-12-23) ────────────────────────

def _asked_while(holder, end, who, day) -> list[tuple]:
    """`who` asks for a report; once the request waits for a lock of `holder`'s open transaction, `end()` runs and the
    transaction commits. The request's answer."""
    out = []
    worker = threading.Thread(target=lambda: out.extend(direct(RANGE, who.user.id, day, day)))
    with fixture_db() as watch:
        worker.start()
        deadline = time.monotonic() + 20
        while not _somebody_waits_for(watch, holder):
            assert time.monotonic() < deadline and not out, "the request did not wait"
            time.sleep(0.05)
        end()
        holder.execute("COMMIT")
    worker.join(20)
    return out


def _stored() -> int:
    with fixture_db() as conn:
        return conn.execute("SELECT count(*) FROM public.report_versions").fetchone()[0]


ENDED = {"session ended": ("session", "revoked_at = now()"), "account disabled": ("user", "is_active = false"),
         "role removed": ("user", "role = 'user'")}


@pytest.mark.parametrize("how", ENDED)
def test_who_is_signed_out_while_the_request_waits_for_the_report_lock_stores_nothing(portal, how):  # noqa: F811
    switch_on()
    who, day = acting_admin(), today_ist() - timedelta(days=10)
    target, change = ENDED[how]
    with fixture_db() as holder:  # another run of the same report is at work and then stores nothing itself
        holder.execute("BEGIN")
        holder.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"report/platform/-/{day}/{day}",))
        end = change_session if target == "session" else change_user
        answer = _asked_while(holder, lambda: end(getattr(who, target).id, change), who, day)
    assert answer == [("not_authorized", None, None)] and _stored() == 0


@pytest.mark.parametrize("how", ENDED)
def test_who_is_signed_out_while_the_request_waits_for_the_held_rows_stores_nothing(portal, how):  # noqa: F811
    """Only the locks can see this one: the end is not committed yet when the request reads the session for the first
    two times. With a plain third read instead of the locks it would be stored."""
    switch_on()
    who, day = acting_admin(), today_ist() - timedelta(days=10)
    target, change = ENDED[how]
    table = "sessions" if target == "session" else "users"
    with fixture_db() as holder:
        holder.execute("BEGIN")
        assert holder.execute(f"UPDATE public.{table} SET {change} WHERE id = %s",
                              (getattr(who, target).id,)).rowcount == 1
        answer = _asked_while(holder, lambda: None, who, day)
    assert answer == [("not_authorized", None, None)] and _stored() == 0


@pytest.mark.parametrize("how", ENDED)
def test_the_other_order_the_sign_out_waits_for_the_report_and_then_counts(portal, how):  # noqa: F811
    switch_on()
    who, day = acting_admin(), today_ist() - timedelta(days=10)
    target, change = ENDED[how]
    end, done = change_session if target == "session" else change_user, []
    worker = threading.Thread(target=lambda: done.append(end(getattr(who, target).id, change)))
    with db() as conn, fixture_db() as watch:
        conn.execute("BEGIN")
        assert conn.execute(RANGE, (who.user.id, day, day)).fetchone()[0] == "created"
        worker.start()
        deadline = time.monotonic() + 20
        while not _somebody_waits_for(watch, conn):
            assert time.monotonic() < deadline and not done, "the sign-out did not wait for the report"
            time.sleep(0.05)
        conn.execute("COMMIT")
    worker.join(20)
    assert done == [None] and _stored() == 1
    other = day - timedelta(days=1)
    assert direct(RANGE, who.user.id, other, other)[0][0] == "not_authorized" and _stored() == 1


# ── real, test and unclassified accounts (owner decision 2026-12-23) ───────────────────────────────────────────────

ALL, REAL, TEST, NONE = "all_accounts", "real_accounts", "test_accounts", "unclassified_accounts"
DIFFER = "creator_and_agency_marks_differ"
SPLIT = ("ledger", "activity", "fx_provisional", "payouts_exported", "agency_payments", "rejected_not_in_held_account")
# 0122, 0123: figures from the first switch-on, record or move; before that one line "unavailable" without an amount
SWITCHED = ("fx_adjustments_final", "held_funds_rejected_donations")
COUNTED = ("activity", "fx_provisional", "rejected_not_in_held_account")  # the note carries counts
GROSS, COMMISSION = "razorpay/gross_recognized/gross/closing", "razorpay/agency_commission_accrued/commission/closing"
CHANGED = "changed_since_an_earlier_report/"


def mark_agency(agency: str, value: str) -> None:
    with fixture_db() as conn:  # the stored mark, written as the schema owner: the route needs a passkey
        assert conn.execute("UPDATE public.agencies SET classification = %s WHERE id = %s", (value, agency)).rowcount == 1


def figures(lines: list[dict]) -> dict:
    """(section, category, key, currency) -> [minor, inr, numbers in the note], each line once."""
    out = {}
    for x in lines:
        section, _, whose = x["section"].partition("/")
        if section in SPLIT or (section in SWITCHED and x["status"] != "unavailable"):
            assert whose, x  # no figure without saying whose it is
            at = (section, whose, x["key"], x["currency"])
            assert at not in out, at
            counts = [int(n) for n in re.findall(r"\d+", x["note"])] if section in COUNTED else []
            out[at] = [None if x[k] is None else int(x[k]) for k in ("amount_minor", "amount_inr_paise")] + counts
        elif not x["section"].startswith(CHANGED):  # nothing else carries an amount
            assert x["amount_minor"] is None and x["amount_inr_paise"] is None, x
    return out


def assert_adds_up(lines: list[dict]) -> dict:
    """Every printed total has its categories, each once, and they add up to it."""
    found = figures(lines)
    totals = {(s, k, c): v for (s, whose, k, c), v in found.items() if whose == ALL}
    assert set(SPLIT) <= {s for s, _, _ in totals} <= set(SPLIT + SWITCHED)
    parts = 0
    for (section, key, currency), total in totals.items():
        whose = (REAL, TEST, NONE) + ((DIFFER,) if "/commission/" in key else ())
        split = [found[section, w, key, currency] for w in whose]
        parts += len(split)
        assert all(len(s) == len(total) for s in split), key
        for n, amount in enumerate(total):
            values = [s[n] for s in split]
            assert (values == [None] * len(values)) if amount is None else sum(values) == amount, (section, key, currency)
    assert parts + len(totals) == len(found)  # and no line stands in a category nobody adds up
    return found


def _grown(before: dict, after: dict, section: str, key: str, currency: str = "INR", n: int = 1) -> dict:
    out = {}
    for whose in (ALL, REAL, TEST, NONE, DIFFER):
        now, was = (f.get((section, whose, key, currency)) for f in (after, before))
        if now is not None and (grown := now[n] - (was[n] if was else 0)):
            out[whose] = grown
    return out


def _earned(sid: str, amount: str) -> str:
    did, _ = _paid_in(sid, amount, amount, "INR")
    _post(did)
    return did


def test_every_figure_stands_in_one_category_and_the_categories_add_up(enabled, store):  # noqa: F811
    from tests.payments.test_ledger_fx_settlement_db import PROVISIONAL, _rzp_usd
    real, test, unmarked = (make_streamer(f"authtest-rep-cat-{n}") for n in ("real", "test", "none"))
    mark_creators([real], "real")
    mark_creators([test], "test")
    agencies = {}
    for name, creator_mark, agency_mark in (("both", "real", "real"), ("differ", "test", "real")):
        aff, sid = affiliation(enabled, f"rep-cat-{name}")
        seed_rate(aff, 200, datetime.now(UTC) - timedelta(days=2))
        mark_creators([sid], creator_mark)
        with fixture_db() as conn:
            [(agency,)] = conn.execute("SELECT agency_id::text FROM public.agency_affiliations WHERE id = %s",
                                       (aff,)).fetchall()
        mark_agency(agency, agency_mark)
        agencies[name] = sid
    _, _, payee, invoice, a, h = approved(enabled, "rep-cat-pay", "XS")
    mark_agency(payee, "test")

    def read(conn) -> dict:
        return assert_adds_up(_lines(conn, None, LONG_AGO, _now(conn)))

    _earned(make_streamer("authtest-rep-cat-first"), "1")  # an empty ledger prints no ledger line at all
    with fixture_db() as conn:
        before = read(conn)
    _earned(real, "1000")
    _earned(test, "2000")
    _earned(unmarked, "4000")
    _rzp_usd(test)
    commission = {}
    for name, sid in agencies.items():
        did = _earned(sid, "8000" if name == "both" else "16000")
        assert accrue(did) is not None
        commission[name] = expected(did, 200)[0]
    assert pay(a, h, invoice, "UTR-CATEGORY").status_code == 201
    with fixture_db() as conn:
        after = read(conn)
        assert _grown(before, after, "ledger", GROSS) == {
            ALL: 3100000, REAL: 900000, TEST: 1800000, NONE: 400000}  # no test money in the real total
        assert _grown(before, after, "ledger", GROSS, "USD") == {ALL: PROVISIONAL, TEST: PROVISIONAL}
        assert _grown(before, after, "fx_provisional", "provisional_inr_recognized_in_period") == {
            ALL: PROVISIONAL, TEST: PROVISIONAL}
        assert _grown(before, after, "fx_provisional", "records_not_yet_settled_at_period_end", "", 2) == {ALL: 1, TEST: 1}
        assert _grown(before, after, "activity", "donations_recognized_in_period", "", 2) == {
            ALL: 6, REAL: 2, TEST: 3, NONE: 1}
        assert _grown(before, after, "activity", "donations_recognized_in_period", "", 3) == {
            ALL: 5, REAL: 2, TEST: 2, NONE: 1}
        assert commission["both"] > 0 and commission["differ"] > commission["both"]
        assert _grown(before, after, "ledger", COMMISSION, n=0) == {  # one line of its own, in no other category
            ALL: sum(commission.values()), REAL: commission["both"], DIFFER: commission["differ"]}
        assert _grown(before, after, "agency_payments", "recorded_in_period", n=0) == {ALL: 3000, TEST: 3000}

        # a category nobody prints is not passed over: the report would not be stored (TEST-ONLY, rolled back)
        end = _now(conn)
        report = "SELECT public.report_build_platform(%s, %s) -> 'reconciliation'"
        name = "real_test_and_unclassified_add_up_to_every_total"
        good = conn.execute(report, (LONG_AGO, end)).fetchone()[0]
        assert {c["name"]: c["ok"] for c in good["checks"]}[name] is True
        with conn.transaction(force_rollback=True):
            conn.execute("ALTER TABLE public.agencies DROP CONSTRAINT agencies_classification_check")
            conn.execute("UPDATE public.agencies SET classification = 'other' WHERE id = %s", (payee,))
            bad = conn.execute(report, (LONG_AGO, end)).fetchone()[0]
        assert {c["name"]: c["ok"] for c in bad["checks"]}[name] is False and bad["ok"] is False


def test_an_exported_payout_follows_each_creators_mark_not_an_excluded_line(api, policy):  # noqa: F811
    _resolve_mismatches()  # W4's gate open, as the payout tests have it
    _monitor_ran()
    real, _ = payout_creator()
    test, _ = payout_creator()
    without_account, _ = payout_creator(None)
    for sid, amount in ((real, 100), (test, 300), (without_account, 700)):
        payout_earn(sid, amount)
    mark_creators([real], "real")
    mark_creators([test, without_account], "test")
    with fixture_db() as conn:
        before = assert_adds_up(_lines(conn, None, LONG_AGO, _now(conn)))
    batch, _ = _batch_of(real, test, without_account)
    a, ha, auth, owner_id = _admin_session(api, "rep-cat-payout")
    policy(owner_id)
    assert _approve(a, ha, auth, batch, _digest(batch)).json()["result"] == "approved"
    assert _post_with(a, ha, auth, "payout.manifest.export", batch, {}, "manifest", None).status_code == 200
    r = _export(a, ha, auth, batch)
    assert r.status_code == 200, r.text
    with fixture_db() as conn:
        after = assert_adds_up(_lines(conn, None, LONG_AGO, _now(conn)))
        lines = dict(conn.execute("SELECT streamer_id::text, amount_inr_paise FROM public.ledger_payout_batch_lines "
                                  "WHERE batch_id = %s", (batch,)).fetchall())
    assert lines[real] != lines[test] and lines[without_account] > 0
    for key in ("exported_in_period", "exported_cumulative"):
        assert _grown(before, after, "payouts_exported", key) == {
            ALL: lines[real] + lines[test], REAL: lines[real], TEST: lines[test]}


def _report(report_id: str) -> tuple[dict, str]:
    with fixture_db() as conn:
        text, digest = conn.execute("SELECT data_json, data_sha256 FROM public.report_versions WHERE report_id = %s",
                                    (report_id,)).fetchone()
    return json.loads(text), digest


def _changed(data: dict, phase: str, component: str = "gross_recognized/gross") -> dict:
    """category -> (before, now) in INR paise of one figure, as the report prints it."""
    out = {}
    for x in data["lines"]:
        if x["section"] == CHANGED + phase and x["key"].startswith(f"ledger/razorpay/INR/{component}/"):
            out.setdefault(x["key"].rsplit("/", 1)[1], {})[x["status"]] = int(x["amount_inr_paise"])
    return {k: (v["before"], v["now"]) for k, v in out.items()}


def test_a_later_mark_leaves_the_stored_month_alone_and_the_next_month_says_what_moved(portal):  # noqa: F811
    switch_on()
    one, two, three = _month_back(4), _month_back(3), _month_back(2)
    sid = make_streamer("authtest-rep-later")
    date_back(_earned(sid, "1000"), datetime(one.year, one.month, 10, 12, tzinfo=UTC))
    result, first, _ = month_call("platform", None, one)
    assert result == "created"
    stored, digest = _report(first)
    assert_adds_up(stored["lines"])
    held = {w: int(stored["closing_by_account"].get(f"ledger/razorpay/INR/gross_recognized/gross/{w}", {"inr": 0})["inr"])
            for w in (NONE, TEST)}
    assert held[NONE] >= 100000
    mark_creators([sid], "test")
    result, second, _ = month_call("platform", None, two)
    assert result == "created"  # a mark moves no total, so the chain of months holds
    data, _ = _report(second)
    assert data["opening"] == stored["closing"]
    assert _changed(data, "opening") == {NONE: (held[NONE], held[NONE] - 100000), TEST: (held[TEST], held[TEST] + 100000)}
    found = assert_adds_up(data["lines"])
    opening = GROSS.replace("closing", "opening")
    assert found["ledger", TEST, opening, "INR"][1] == held[TEST] + 100000
    assert _report(first) == (stored, digest)  # the stored month is as it was
    result, third, _ = month_call("platform", None, three)
    assert result == "created"
    assert not [x for x in _report(third)[0]["lines"] if x["section"].startswith(CHANGED)]  # said once, where it moved


def test_a_corrected_version_says_which_figures_changed_category(api, policy):  # noqa: F811
    switch_on()
    day = today_ist() - timedelta(days=7)
    sid = make_streamer("authtest-rep-recat")
    date_back(_earned(sid, "1000"), datetime(day.year, day.month, day.day, 12, tzinfo=UTC) - IST)
    a, h, auth, owner_id = _admin_session(api, "rep-recat")
    policy(owner_id)
    first = a.post(ADM, json={"kind": "platform", "from": str(day), "to": str(day)}, headers=h).json()["report_id"]
    stored, digest = _report(first)
    assert not [x for x in stored["lines"] if x["section"].startswith(CHANGED)]

    def correct(rid: str) -> dict:
        grant = ceremony(a, h, auth, "report.correct", f"report:{rid}", {})["grant_id"]
        r = a.post(f"{ADM}/{rid}/correct", json={"reason": "a test creator had no mark yet"}, headers={**h, GRANT: grant})
        assert r.status_code == 200, r.text
        return r.json()

    assert correct(first)["result"] == "unchanged"
    mark_creators([sid], "test")
    fixed = correct(first)
    assert (fixed["result"], fixed["version"]) == ("corrected", 2)
    data, _ = _report(fixed["report_id"])
    moved = _changed(data, "closing")
    assert set(moved) == {NONE, TEST} and [now - was for was, now in (moved[NONE], moved[TEST])] == [-100000, 100000]
    assert data["closing"] == stored["closing"] and _report(first) == (stored, digest)
    assert_adds_up(data["lines"])
    assert correct(fixed["report_id"])["result"] == "unchanged"  # the same marks give the same text again


def test_an_agencys_own_statement_never_shows_a_mark(portal):  # noqa: F811
    from tests.agency.test_agency_invoicing_db import eligible, partner
    _, _, agency_id, aff = partner(portal, "rep-nomark")
    eligible(agency_id, aff, 200)
    sql = "SELECT public.report_compose('agency', %s, %s, %s)::text"
    day = today_ist()
    seen = []
    for value in (None, "test", "real"):
        if value:
            mark_agency(agency_id, value)
        with fixture_db() as conn:
            seen.append(conn.execute(sql, (agency_id, day, day)).fetchone()[0])
    assert seen[0] == seen[1] == seen[2] and "_accounts" not in seen[0] and "by_account" not in seen[0]
