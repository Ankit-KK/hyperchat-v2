"""Settlement sync controls (migration 0131) on PostgreSQL: the per-provider switch is off by default and authoritative
(the sync process cannot start, apply or report for a provider that is off, and stops within one settlement when it is
switched off during a run); only the owner's named account changes it, with a passkey grant, and the history is
append-only; the overview reports the states separately. Fake providers only (no network); TEST-ONLY rows, removed
after each test."""

import asyncio
import secrets

import psycopg
import pytest

from app.ledger import settlement_sync
from app.ledger.settlement_sync import SettlementSync
from tests.integration import DOMAIN, db, fixture_db, new_browser, requires_db, signed_in
from tests.payments.settlement_sync_fakes import FakeProvider
from tests.payments.test_payout_batches_db import policy  # noqa: F401 (the fixture)
from tests.payments.test_settlement_sync_db import (  # noqa: F401 (autouse fixtures)
    NOW, SETTLE, _age_runs, _clean, _client, _rows, _settle_factory, _small_pages, _switch, _switched_on, _sync,
    _watch)
from tests.stepup.session_recheck import CASES, OWN_LOCK, Op
from tests.stepup.test_stepup_db import enrolled, grant, verifier  # noqa: F401 (verifier: the fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env")]
ACTION = "ledger.settlement.sync.switch"
REASON = "test: the owner turns the sync on"


def _set(provider: str, enabled: bool, reason: str = REASON, g: dict | None = None, uid: str = "", sid: str = ""):
    """ledger_settlement_sync_switch_set as hyperchat_app, presenting `g` (consumed in the same transaction) if given."""
    with db() as conn, conn.transaction():
        if g:
            conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)",
                         (g["grant_id"], uid, sid, g["action"], g["target"], g["params_hash"]))
        return conn.execute("SELECT public.ledger_settlement_sync_switch_set(%s, %s, %s)",
                            (provider, enabled, reason)).fetchone()[0]


def _grant(v, who: tuple, provider: str, enabled: bool, reason: str = REASON) -> dict:
    uid, sid, auth = who
    return grant(v, uid, sid, auth, {"action": ACTION, "target": f"settlement-sync-switch:{provider}",
                                     "params": {"provider": provider, "enabled": enabled, "reason": reason}})


@pytest.fixture
def owner(verifier, policy):  # noqa: F811
    """An enrolled admin recorded as the owner's named account (0090's policy), and a second enrolled admin."""
    me = enrolled(verifier, "s2own-" + secrets.token_hex(4))
    other = enrolled(verifier, "s2adm-" + secrets.token_hex(4))
    policy(me[0])
    return verifier, me, other


def _off_by_default() -> None:
    """Remove the autouse fixture's rows: the state the migration ships (no row at all)."""
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.ledger_settlement_sync_switches DISABLE TRIGGER ledger_settlement_sync_switches_append_only")
        conn.execute("DELETE FROM public.ledger_settlement_sync_switches")
        conn.execute("ALTER TABLE public.ledger_settlement_sync_switches ENABLE TRIGGER ledger_settlement_sync_switches_append_only")


def _overview() -> dict:
    with db() as conn:
        cur = conn.execute("SELECT * FROM public.ledger_settlement_sync_overview()")
        names = [c.name for c in cur.description]
        return {r[0]: dict(zip(names, r)) for r in cur.fetchall()}


def test_with_no_switch_row_the_sync_contacts_no_provider_and_writes_nothing():
    _off_by_default()
    fake = FakeProvider("razorpay")
    assert _sync("razorpay", fake) == "disabled"
    assert fake.requests == []  # the database answered before any provider call
    assert _rows("SELECT count(*) FROM public.ledger_settlement_sync_runs") == [(0,)]
    assert _rows("SELECT count(*) FROM public.ledger_settlement_batches") == [(0,)]
    view = _overview()["razorpay"]
    assert (view["o_enabled"], view["o_enabled_changed_at"], view["o_never_run"], view["o_stale"]) == (
        False, None, True, False)


def test_a_provider_switched_off_during_a_run_stops_at_its_next_settlement():
    class Flip:  # switches razorpay off once the first settlement has been handed to the sync
        def __init__(self, inner):
            self.inner = inner

        @property
        def pages(self):
            return self.inner.pages

        async def settlements(self, since, until):
            n = 0
            async for s in self.inner.settlements(since, until):
                if n == 1:
                    _switch("razorpay", False)
                n += 1
                yield s

    client = Flip(_client("razorpay", FakeProvider("razorpay")))
    assert asyncio.run(SettlementSync(_settle_factory(), now=lambda: NOW).run_provider("razorpay", client, 6, 7)) == "failed"
    assert _rows("SELECT label FROM public.ledger_settlement_batches") == [("api:setl_TEST0000000001",)]
    assert _rows("SELECT event, error_code FROM public.ledger_settlement_sync_runs ORDER BY id") == [
        ("started", None), ("failed", "switched_off")]
    with db(SETTLE) as conn:  # off: no new run, and the closed run takes nothing either
        start = conn.execute("SELECT public.ledger_settlement_sync_start('razorpay', 6, 7, 3)").fetchone()[0]
    assert start == {"result": "disabled"}


def test_report_and_apply_refuse_an_open_run_of_a_provider_switched_off():
    with db(SETTLE) as conn:
        run = conn.execute("SELECT public.ledger_settlement_sync_start('stripe', 6, 7, 14)").fetchone()[0]["run_id"]
    _switch("stripe", False)
    with db(SETTLE) as conn:
        assert conn.execute("SELECT public.ledger_settlement_sync_report(%s, 'po_TESTX', 'no_lines')",
                            (run,)).fetchone()[0] == {"result": "disabled"}
        assert conn.execute("SELECT public.ledger_settlement_sync_apply(%s, 'po_TESTX', 'paid', NULL, 'USD', 0, '[]')",
                            (run,)).fetchone()[0] == {"result": "disabled"}
        assert conn.execute("SELECT public.ledger_settlement_sync_finish(%s, false, 'switched_off', NULL, 0)",
                            (run,)).fetchone()[0] == {"result": "finished"}  # the run can still be closed
    assert _rows("SELECT count(*) FROM public.ledger_settlement_discrepancies") == [(0,)]


def test_only_the_owner_switches_and_only_with_a_passkey_grant_for_exactly_this_change(owner):
    v, me, other = owner
    _off_by_default()
    assert _set("razorpay", False) == {"result": "unchanged", "enabled": False}  # before any grant: nothing spent
    assert _set("razorpay", True) == {"result": "step_up_required"}  # draft too (0082's rule)
    assert _set("razorpay", True, "short") == {"result": "bad_request"}
    assert _set("paypal", True) == {"result": "bad_request"}
    g = _grant(v, other, "razorpay", True)
    assert _set("razorpay", True, g=g, uid=other[0], sid=other[1]) == {"result": "not_owner"}
    g = _grant(v, me, "razorpay", True, "test: a different reason")  # bound to its own reason: not this change
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        _set("razorpay", True, g=g, uid=me[0], sid=me[1])
    g = _grant(v, me, "razorpay", True)
    result = _set("razorpay", True, g=g, uid=me[0], sid=me[1])
    assert result["result"] == "set" and result["enabled"] is True
    assert _rows("SELECT provider, enabled, reason, changed_by::text, grant_id::text FROM "
                 "public.ledger_settlement_sync_switches") == [("razorpay", True, REASON, me[0], g["grant_id"])]
    assert _overview()["razorpay"]["o_enabled"] is True and _overview()["stripe"]["o_enabled"] is False
    with pytest.raises(psycopg.errors.InsufficientPrivilege):  # the history is append-only, for the app too
        with db() as conn:
            conn.execute("UPDATE public.ledger_settlement_sync_switches SET enabled = false")
    with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):  # and for the owner
        conn.execute("UPDATE public.ledger_settlement_sync_switches SET enabled = false")


def test_with_no_owner_account_recorded_nobody_switches(verifier):  # noqa: F811
    _off_by_default()
    admin = enrolled(verifier, "s2nop-" + secrets.token_hex(4))
    g = _grant(verifier, admin, "stripe", True)
    assert _set("stripe", True, g=g, uid=admin[0], sid=admin[1]) == {"result": "owner_unset"}


def test_the_manual_request_refuses_a_provider_switched_off_before_any_grant():
    _switch("razorpay", False)
    with db() as conn:
        assert conn.execute("SELECT public.ledger_settlement_sync_request('razorpay')").fetchone()[0] == {
            "result": "disabled"}
        assert conn.execute("SELECT public.ledger_settlement_sync_request('stripe')").fetchone()[0] == {
            "result": "step_up_required"}  # stripe is on: the usual path
    _switch("stripe", False)
    with db() as conn:
        assert conn.execute("SELECT public.ledger_settlement_sync_request('all')").fetchone()[0] == {
            "result": "disabled"}


def test_the_overview_reports_each_state_separately():
    view = _overview()["razorpay"]
    assert (view["o_enabled"], view["o_credentials"], view["o_credentials_reported_at"], view["o_running"],
            view["o_failed"], view["o_stale"], view["o_never_run"]) == (True, "unknown", None, False, False, False, True)
    with db(SETTLE) as conn:  # the unit's own report: written only when it changes
        assert conn.execute("SELECT public.ledger_settlement_sync_config_report('razorpay', true)").fetchone()[0] == {
            "result": "recorded"}
        assert conn.execute("SELECT public.ledger_settlement_sync_config_report('razorpay', true)").fetchone()[0] == {
            "result": "unchanged"}
        assert conn.execute("SELECT public.ledger_settlement_sync_config_report('stripe', false)").fetchone()[0] == {
            "result": "recorded"}
        run = conn.execute("SELECT public.ledger_settlement_sync_start('razorpay', 6, 7, 3)").fetchone()[0]["run_id"]
    views = _overview()
    assert (views["razorpay"]["o_credentials"], views["stripe"]["o_credentials"]) == ("present", "missing")
    assert (views["razorpay"]["o_running"], views["razorpay"]["o_never_run"]) == (True, False)
    with db(SETTLE) as conn:
        conn.execute("SELECT public.ledger_settlement_sync_finish(%s, false, 'http_500', NULL, 0)", (run,))
    view = _overview()["razorpay"]
    assert (view["o_running"], view["o_failed"], view["o_last_error"]) == (False, True, "http_500")
    _age_runs(25)  # enabled 25 h ago with no success: stale; switched off: not stale
    assert (_overview()["razorpay"]["o_stale"], _overview()["stripe"]["o_stale"]) == (True, True)
    _switch("stripe", False)
    assert _overview()["stripe"]["o_stale"] is False
    assert _watch() == 1
    assert _rows("SELECT message, context->>'provider' FROM public.system_alerts WHERE source = 'settlement_sync' "
                 "AND context->>'kind' = 'settlement_sync_stale'") == [("never_succeeded", "razorpay")]
    _switch("razorpay", True)  # switched on again now: the window starts again
    assert _overview()["razorpay"]["o_stale"] is False


def test_the_cli_reports_its_credentials_and_exits_cleanly_while_switched_off(monkeypatch, capsys):
    _off_by_default()

    class Settings:
        db_user, settlement_sync_interval_hours, settlement_sync_lookback_days = SETTLE, 6, 7
    monkeypatch.setattr(settlement_sync, "configured_clients",
                        lambda s: {"razorpay": _client("razorpay", FakeProvider("razorpay"))})
    assert asyncio.run(settlement_sync.run_cli(Settings(), _settle_factory())) == 0
    assert "settlement sync razorpay: disabled (the switch is off" in capsys.readouterr().out
    assert _rows("SELECT provider, credentials_present FROM public.ledger_settlement_sync_config_reports ORDER BY id") == [
        ("razorpay", True), ("stripe", False)]
    assert _rows("SELECT count(*) FROM public.ledger_settlement_sync_runs") == [(0,)]


# ── the approval's own session, checked again right before the write (owner 2026-12-23) ─────────────────────────────

@pytest.mark.parametrize("case", CASES)
def test_the_session_of_the_approval_is_checked_again_right_before_the_switch(owner, case):
    v, me, _ = owner
    _off_by_default()
    CASES[case](Op(
        _grant(v, me, "razorpay", True)["grant_id"],
        lambda conn: conn.execute("SELECT public.ledger_settlement_sync_switch_set('razorpay', true, %s)",
                                  (REASON,)).fetchone()[0]["result"],
        lambda: _rows("SELECT count(*) FROM public.ledger_settlement_sync_switches")[0][0], "set", "unchanged",
        disabled="owner_inactive",  # asked first: the owner's account is no active administrator any more
        lock="pg_advisory_xact_lock(hashtextextended('hyperchat:settlement-sync:razorpay', 0))"))


@pytest.mark.parametrize("case", [c for c in CASES if c != OWN_LOCK])  # the request takes no lock of its own
def test_the_session_of_the_approval_is_checked_again_right_before_a_sync_request(owner, case):
    v, (uid, sid, auth), _ = owner
    g = grant(v, uid, sid, auth, {"action": "ledger.settlement.sync", "target": "settlement-sync:all",
                                  "params": {"provider": "all"}})
    CASES[case](Op(
        g["grant_id"],
        lambda conn: conn.execute("SELECT public.ledger_settlement_sync_request('all')").fetchone()[0]["result"],
        lambda: _rows("SELECT count(*) FROM public.ledger_settlement_sync_requests")[0][0], "requested",
        "already_requested"))


# ── the administrators' history (owner 2026-12-23) ─────────────────────────────────────────────────────────────────

AUDIT = "/api/v1/admin/audit"


def test_the_history_shows_each_switch_in_order_with_its_state_who_and_the_passkey(owner, app):
    """Through the route: newest first, the state each switch left, the approval's user; never the reason. The list is
    the same whether the sync is on or off, and reading it starts nothing."""
    v, me, _ = owner
    _off_by_default()
    for provider, on in (("razorpay", True), ("razorpay", False), ("stripe", True), ("razorpay", True)):
        assert _set(provider, on, g=_grant(v, me, provider, on), uid=me[0], sid=me[1])["result"] == "set"
    signed_in(app, "boss" + DOMAIN, role="admin")

    def switches(**params) -> list[dict]:
        r = app.get(AUDIT, params={"area": "operations", "limit": 200, **params})
        assert r.status_code == 200, r.text
        assert REASON not in r.text
        return [e for e in r.json()["events"] if e["action"].startswith("settlement_sync_switch_")]
    events = switches()
    assert [(e["action"], e["to_status"]) for e in events] == [
        ("settlement_sync_switch_razorpay", "on"), ("settlement_sync_switch_stripe", "on"),
        ("settlement_sync_switch_razorpay", "off"), ("settlement_sync_switch_razorpay", "on")]
    assert [e["created_at"] for e in events] == sorted((e["created_at"] for e in events), reverse=True)
    for e in events:
        assert {k: x for k, x in e.items() if k not in ("created_at", "action", "to_status")} == {
            "area": "operations", "actor_type": "account", "actor_id": me[0], "subject_type": "platform", "subject_id": None,
            "from_status": None, "has_note": True, "proof": "passkey"}
    assert [e["to_status"] for e in switches(action="settlement_sync_switch_razorpay")] == ["on", "off", "on"]
    assert switches(actor_id=me[0]) == events
    assert _set("razorpay", False, g=_grant(v, me, "razorpay", False), uid=me[0], sid=me[1])["result"] == "set"
    assert switches()[1:] == events
    for table in ("runs", "requests"):
        assert _rows(f"SELECT count(*) FROM public.ledger_settlement_sync_{table}") == [(0,)]


def test_a_refused_or_unchanged_switch_leaves_no_history(owner):
    v, me, other = owner
    _off_by_default()
    assert _set("razorpay", False)["result"] == "unchanged"
    assert _set("razorpay", True, g=_grant(v, other, "razorpay", True), uid=other[0], sid=other[1])["result"] == "not_owner"
    assert _history() == []


def _history() -> list[tuple]:
    with db() as conn:  # hyperchat_app itself
        return conn.execute("SELECT action, actor_user_id::text, actor_type, proof FROM public.admin_closed_history("
                            "'2020-01-01', 'infinity') WHERE action LIKE 'settlement\\_sync\\_switch\\_%' "
                            "ORDER BY created_at").fetchall()


def test_the_history_still_names_an_account_that_is_gone():
    """The fixture's rows name accounts that do not exist: the id stays, as after a deletion."""
    stored = _rows("SELECT changed_by::text FROM public.ledger_settlement_sync_switches ORDER BY changed_at")
    assert _history() == [(f"settlement_sync_switch_{p}_on", who, "account", "passkey")
                          for p, (who,) in zip(("razorpay", "stripe"), stored, strict=True)]


def test_only_a_signed_in_administrator_reads_the_history(app):
    assert new_browser(app).get(AUDIT).status_code == 401
    creator = new_browser(app)
    signed_in(creator, "plain" + DOMAIN)
    assert creator.get(AUDIT).status_code == 403
    signed_in(app, "boss" + DOMAIN, role="admin")
    assert app.get(AUDIT).status_code == 200
    with fixture_db() as conn:
        assert conn.execute("UPDATE public.sessions SET absolute_expires_at = clock_timestamp() WHERE user_id = "
                            "(SELECT id FROM public.users WHERE email = %s)", ("boss" + DOMAIN,)).rowcount == 1
    assert app.get(AUDIT).status_code == 401


@pytest.mark.parametrize("change", ["INSERT INTO public.ledger_settlement_sync_switches (provider, enabled, reason, "
                                    "changed_by, grant_id) VALUES ('stripe', true, 'not by the writer', "
                                    "gen_random_uuid(), gen_random_uuid())",
                                    "UPDATE public.ledger_settlement_sync_switches SET enabled = false",
                                    "DELETE FROM public.ledger_settlement_sync_switches",
                                    "TRUNCATE public.ledger_settlement_sync_switches"])
def test_nobody_changes_the_history(change):
    """The API role lacks the right; the table's owner is stopped by the trigger (it may insert: the migrations' role)."""
    for connect in (db, fixture_db) if not change.startswith("INSERT") else (db,):
        with connect() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(change)
