"""Every function that takes an administrator's name refuses one who is not signed in (migration 0137), called directly
in real PostgreSQL as the API's own login role. That each call works, and needs its passkey, with real targets:
test_actor_guard_db.py. The rights, before and after: database/tests/test_migrations.py."""

import re
import time
import uuid

import psycopg
import pytest
from psycopg.types.json import Jsonb

from tests.agency.test_agency_portal_db import approved_agency, invite, portal  # noqa: F401
from tests.integration import DOMAIN, acting_admin, db, fixture_db, live_session, make_user, requires_db
from tests.stepup import session_read_check
from tests.stepup.test_audit_record_rights_db import RUNTIME, not_present
from tests.stepup.test_onboarding_invite_db import application

pytestmark = requires_db
NONE = str(uuid.uuid4())  # no such agency, creator, invoice, ...
AT = int(time.time()) + 172800
# name -> (call, arguments, what a signed-in administrator is told: the check is behind them)
CALLS = {
    "agency_application_approve": ("SELECT * FROM public.agency_application_approve(%s, %s)", lambda a: (NONE, a), "not_found"),
    "agency_application_reject": ("SELECT public.agency_application_reject(%s, %s, 'x')", lambda a: (NONE, a), "not_found"),
    "agency_owner_invite_issue": ("SELECT * FROM public.agency_owner_invite_issue(%s, %s, repeat('e', 64), 7)",
                                  lambda a: (NONE, a), "not_found"),
    "agency_owner_invite_withdraw": ("SELECT public.agency_owner_invite_withdraw(%s, %s)", lambda a: (NONE, a), False),
    "agency_affiliation_resolve": ("SELECT public.agency_affiliation_resolve(%s, %s, 'clear', 'x')",
                                   lambda a: (NONE, a), "not_found"),
    "agency_affiliation_activate": ("SELECT * FROM public.agency_affiliation_activate(%s, %s)",
                                    lambda a: (NONE, a), "not_found"),
    "agency_affiliation_terminate": ("SELECT public.agency_affiliation_terminate(%s, %s, 'admin_decision', 'x')",
                                     lambda a: (NONE, a), "not_found"),
    "agency_termination_request_decide": ("SELECT public.agency_termination_request_decide(%s, %s, 'refuse', 'x')",
                                          lambda a: (NONE, a), "not_found"),
    "agency_classify": ("SELECT public.agency_classify(%s, %s, 'real', 'x')", lambda a: (NONE, a), "not_found"),
    "agency_close": ("SELECT public.agency_close(%s, %s, 'admin_decision', 'x')", lambda a: (NONE, a), "not_found"),
    "agency_suspend": ("SELECT public.agency_suspend(%s, %s, 'admin_decision', 'x')", lambda a: (NONE, a), "not_found"),
    "agency_reinstate": ("SELECT public.agency_reinstate(%s, %s, 'x')", lambda a: (NONE, a), "not_found"),
    "agency_verification_record": ("SELECT * FROM public.agency_verification_record(%s, %s, 'revoke', '{}', %s, 'x')",
                                   lambda a: (NONE, a, Jsonb({"note": "x"})), "not_found"),
    "agency_commission_rate_set": ("SELECT * FROM public.agency_commission_rate_set(%s, %s, 100, %s, 'x')",
                                   lambda a: (NONE, a, AT), "not_found"),
    "agency_invoice_threshold_set": ("SELECT * FROM public.agency_invoice_threshold_set(%s, %s, 'INR', 100, 'x')",
                                     lambda a: (NONE, a), "not_found"),
    "agency_invoice_decide": ("SELECT * FROM public.agency_invoice_decide(%s, %s, 'review', NULL)",
                              lambda a: (NONE, a), "not_found"),
    "agency_invoice_payment_record": ("SELECT * FROM public.agency_invoice_payment_record(%s, %s, current_date, "
                                      "'bank_transfer', 'REF-1', NULL, NULL)", lambda a: (NONE, a), "not_found"),
    "agency_invoice_payment_correct": ("SELECT * FROM public.agency_invoice_payment_correct(%s, %s, %s, current_date, "
                                       "'bank_transfer', 'REF-1', 'x', NULL, NULL)", lambda a: (NONE, a, NONE), "not_found"),
    "agency_invoice_payment_void": ("SELECT * FROM public.agency_invoice_payment_void(%s, %s, 'x')",
                                    lambda a: (NONE, a), "not_found"),
    "ledger_creator_rate_set": ("SELECT * FROM public.ledger_creator_rate_set(%s, 1000, NULL, 'a reason long enough', %s)",
                                lambda a: (NONE, a), "not_found"),
    "ledger_admin_creator_rates": ("SELECT * FROM public.ledger_admin_creator_rates(%s, %s, 1, 0)",
                                   lambda a: (a, NONE), "not_found"),
    "ledger_admin_fx": ("SELECT * FROM public.ledger_admin_fx(%s, NULL, 1)", lambda a: (a,), "ok"),
    "creator_classify": ("SELECT public.creator_classify(ARRAY[%s::uuid], %s, 'real', 'x')", lambda a: (NONE, a), "not_found"),
    "kyc_clear_payout_hold": ("SELECT public.kyc_clear_payout_hold(%s, %s, 'x')", lambda a: (NONE, a), "not_open"),
    "kyc_apply_refresh": ("SELECT public.kyc_apply_refresh(%s, 'In Review', '{}', clock_timestamp(), %s)",
                          lambda a: (NONE, a), "not_found"),
}
# Functions that take an administrator's name and do not ask for the session themselves, each with the reason.
NO_RUNTIME = "no runtime role may execute it"
ELSEWHERE = {
    "agency_invoice_payment_record": "agency_invoice_payment_write asks", "agency_invoice_payment_correct":
    "agency_invoice_payment_write asks", "kyc_record_provider_status": NO_RUNTIME, "kyc_enforcement_log": NO_RUNTIME,
    "donation_audio_replay": "a creator or moderator, not an administrator",
    "report_request_range": "report_actor_ok asks; report_generate_core asks again after its wait and holds the session "
                            "before it stores a report; an alert about wrong figures is written without that",
}


def refusal(name: str):
    return False if name == "agency_owner_invite_withdraw" else "not_authorized"


@pytest.mark.parametrize("name", CALLS)
def test_only_a_signed_in_administrators_name_passes_and_a_refusal_writes_nothing(name):
    """No name, an unknown one, an administrator who never signed in, whose session was revoked, is idle or is over,
    who is switched off or is no administrator any more: refused while another administrator is signed in."""
    sql, args, passed = CALLS[name]
    for who in not_present(f"sess-{name.replace('_', '-')}"):
        with db() as conn, conn.transaction():
            assert conn.execute(sql, args(who)).fetchone()[0] == refusal(name), who
            # a transaction that wrote or locked a row has an id
            assert conn.execute("SELECT pg_current_xact_id_if_assigned() IS NULL").fetchone()[0], who
    with db() as conn:
        assert conn.execute(sql, args(acting_admin().user.id)).fetchone()[0] == passed


def test_a_session_ended_in_the_same_transaction_is_no_session():
    who = acting_admin()
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        conn.execute("UPDATE public.sessions SET revoked_at = now() WHERE id = %s", (who.session.id,))
        for name, (sql, args, _) in CALLS.items():
            assert conn.execute(sql, args(who.user.id)).fetchone()[0] == refusal(name), name


def test_an_administrator_withdraws_their_own_invitation_only_while_signed_in(portal):  # noqa: F811
    """The one function whose refusal reads like "nothing to withdraw": with a real, open invitation of their own."""
    agency_id, headers = approved_agency(portal, "sess-wd")
    invite(portal, agency_id, headers)
    with fixture_db() as conn:
        boss = conn.execute("SELECT id::text FROM public.users WHERE email = %s", ("sess-wd-boss" + DOMAIN,)).fetchone()[0]
        open_invite = conn.execute("SELECT id::text FROM public.agency_owner_invites WHERE agency_id = %s "
                                   "AND revoked_at IS NULL", (agency_id,)).fetchone()[0]

    def withdraw() -> bool:
        with db() as conn:
            return conn.execute("SELECT public.agency_owner_invite_withdraw(%s, %s)", (open_invite, boss)).fetchone()[0]

    for ended in ("DELETE FROM public.sessions WHERE user_id = %s",
                  "UPDATE public.sessions SET revoked_at = now() WHERE user_id = %s",
                  "UPDATE public.sessions SET idle_expires_at = now() WHERE user_id = %s",
                  "UPDATE public.sessions SET absolute_expires_at = now() WHERE user_id = %s",
                  "UPDATE public.users SET is_active = false WHERE id = %s",
                  "UPDATE public.users SET role = 'user' WHERE id = %s"):
        with fixture_db() as conn:
            conn.execute(ended, (boss,))
        assert withdraw() is False, ended
        with fixture_db() as conn:
            assert conn.execute("SELECT revoked_at FROM public.agency_owner_invites WHERE id = %s",
                                (open_invite,)).fetchone()[0] is None, ended
            conn.execute("DELETE FROM public.sessions WHERE user_id = %s", (boss,))
            conn.execute("UPDATE public.users SET is_active = true, role = 'admin' WHERE id = %s", (boss,))
        live_session(boss)
    assert withdraw() is True


@pytest.mark.parametrize("case", session_read_check.CASES)
@pytest.mark.parametrize("name", ("ledger_admin_creator_rates", "ledger_admin_fx"))
def test_the_two_reads_check_the_session_as_it_is_now(name, case):
    """Also for a statement or a cursor that began before the session ended (0122's admin_session_present)."""
    sql, args, passed = CALLS[name]

    def read(conn, who):
        result = conn.execute(sql, args(who)).fetchone()[0]
        return "ok" if result == passed else result
    session_read_check.CASES[case](read)


def asks(names: list[str], text: str, stable: bool) -> bool:
    """It reads the sessions itself, or it refuses when the common helper is false for its own administrator argument:
    it raises (admin_session_hold), or, being a read that can write nothing, answers not_authorized (admin_session_present)."""
    return "public.sessions" in text or any(re.search(
        r"^ *IF (?:session_user IN \('hyperchat_app', 'hyperchat_auth'\) AND )?NOT public\.admin_session_hold\("
        + re.escape(name) + r"\) THEN\n *RAISE EXCEPTION ", text, re.M) or stable and re.search(
        r"^ *IF NOT public\.admin_session_present\(" + re.escape(name) + r"\) THEN\n *RETURN (?:QUERY SELECT "
        r"'not_authorized'::text[^;]*; RETURN;|jsonb_build_object\('result', 'not_authorized'\);)", text, re.M)
        for name in names)


def test_every_function_that_takes_an_administrators_name_asks_for_a_session_or_is_explained():
    """A new function fails here until it asks, or its reason is written down."""
    with fixture_db() as conn:
        found = {r[0]: r[1:] for r in conn.execute(
            "SELECT p.proname, ARRAY(SELECT n FROM unnest(p.proargnames) n WHERE n ~ '^p_(actor|admin|reviewer|approver)'), "
            "p.prosrc, p.provolatile = 's', EXISTS (SELECT 1 FROM unnest(%s::text[]) r WHERE has_function_privilege(r, p.oid, 'EXECUTE')) "
            "FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND EXISTS (SELECT 1 FROM unnest(p.proargnames) n "
            "WHERE n ~ '^p_(actor|admin|reviewer|approver)')", (list(RUNTIME),))}
    # what the others rely on: text, label and rights of both are pinned in payments/verify.py
    for helper, reads in (("admin_session_hold", 3), ("admin_session_present", 1)):
        _, text, stable, runtime = found[helper]
        assert text.count("FROM public.sessions live") == reads and "live.revoked_at IS NULL" in text, helper
        assert not stable and not runtime, helper
    assert {name for name, (names, text, stable, _) in found.items() if not asks(names, text, stable)} == set(ELSEWHERE)
    assert {name for name, why in ELSEWHERE.items() if why == NO_RUNTIME and found[name][3]} == set()
    assert set(CALLS) <= set(found)
    # the explanation of report_request_range is true: both questions refuse, the second one right after the report's lock
    refuses = r"NOT public\.report_actor_ok\(p_actor\) THEN\n *RETURN QUERY SELECT 'not_authorized'::text[^;]*; RETURN;"
    assert re.search(r"^ *IF " + refuses, found["report_request_range"][1], re.M)
    core = found["report_generate_core"][1]
    assert core.count("pg_advisory") == 1 and re.search(
        r"^ *PERFORM pg_advisory_xact_lock\([^;]*;\n(?: *--.*\n)* *IF p_by = 'admin' AND " + refuses, core, re.M)
    # those that ask only through a helper; any weaker form of the question is not accepted
    only = {name for name, (names, text, stable, _) in found.items() if asks(names, text, stable)
            and "public.sessions" not in text}
    assert only == {"kyc_revoke_grace", "ledger_admin_creator_rates", "ledger_admin_fx", "ledger_admin_entries",
                    "ledger_admin_summary", "ledger_settlement_preview", "ledger_settlement_transfer_preview",
                    "ledger_creator_reserves_list", "ledger_creator_reserve_preview", "ledger_creator_reinstatements_list",
                    "ledger_creator_adjustments_list", "ledger_payout_restore_state", "ledger_admin_creator_fee",
                    "ledger_admin_settlement_lines", "report_admin_list", "report_admin_get", "provider_case_read"}
    for name in only:
        names, text, stable, _ = found[name]
        question = f"public.admin_session_{'present' if stable else 'hold'}"
        call = f"NOT {question}(p_actor) THEN"
        assert text.count(call) == 1, name
        for weaker in WEAKER:
            assert not asks(names, text.replace(call, weaker.replace("ASK", question)), stable), (name, weaker)
        assert not stable or not asks(names, text, False), name  # a function that may write needs admin_session_hold


WEAKER = ("ASK(p_actor) THEN", "NOT ASK(NULL) THEN", "NOT ASK(p_streamer) THEN", "NOT ASK(p_actor) AND false THEN",
          "false THEN  -- NOT ASK(p_actor) THEN", "NOT ASK(p_actor) THEN\n                NULL;")


@pytest.mark.parametrize("level", [psycopg.IsolationLevel.REPEATABLE_READ, psycopg.IsolationLevel.SERIALIZABLE])
def test_every_function_refuses_a_stricter_isolation_level(level):
    who = acting_admin().user.id
    with db() as conn:
        conn.isolation_level = level
        for name, (sql, args, _) in CALLS.items():
            with pytest.raises(psycopg.errors.InvalidTransactionState, match="READ COMMITTED"), conn.transaction():
                conn.execute(sql, args(who))
                pytest.fail(name)


INVITE = ("INSERT INTO public.user_invites (email, role, token_hash, invited_by, expires_at) "
          "VALUES (%s, 'streamer', %s, %s, now() + interval '1 day') RETURNING invited_by::text")


def test_an_invitation_names_a_signed_in_administrator():
    """The ordinary invitation, which needs no passkey, written directly as the role that may write it."""
    def write(who):
        with db("hyperchat_auth") as conn:
            return conn.execute(INVITE, ("sess-inv" + DOMAIN, uuid.uuid4().hex * 2, who)).fetchone()[0]

    creator = make_user("sess-inv-creator" + DOMAIN)  # signed in, but never an administrator
    live_session(creator)
    for who in (*not_present("sess-inv"), creator):
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="an administrator who is signed in"):
            write(who)
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.user_invites WHERE email = %s",
                            ("sess-inv" + DOMAIN,)).fetchone()[0] == 0
    who = acting_admin()
    assert write(who.user.id) == who.user.id
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db("hyperchat_auth") as conn:  # nor changed afterwards
        conn.execute("UPDATE public.user_invites SET invited_by = %s WHERE email = %s",
                     (acting_admin().user.id, "sess-inv" + DOMAIN))
    with db("hyperchat_app") as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="permission denied"):
        conn.execute(INVITE, ("sess-inv" + DOMAIN, uuid.uuid4().hex * 2, who.user.id))  # no right at all (0118)
    with fixture_db() as conn:  # the trigger asks app and auth: no other role of the API may write an invitation
        assert conn.execute("SELECT rolname FROM pg_roles WHERE starts_with(rolname, 'hyperchat') AND NOT rolsuper "
                            "AND rolname NOT IN ('hyperchat_owner', 'hyperchat_migrator') AND has_any_column_privilege("
                            "rolname, 'public.user_invites', 'INSERT') ORDER BY 1").fetchall() == [("hyperchat_auth",)]


def test_an_automatic_invitation_still_names_nobody():
    """hyperchat_lifecycle has no right on the table; its function writes the row. Nobody is signed in for it."""
    signup_id, _ = application("sess-inv-auto")
    issue = "SELECT o_result FROM public.onboarding_issue_invite(%s, %s, 7, %s, %s)"
    with db("hyperchat_lifecycle") as conn:
        for who in not_present("sess-inv-auto"):
            assert conn.execute(issue, (signup_id, uuid.uuid4().hex * 2, who, False)).fetchone()[0] == "not_authorized"
        assert conn.execute(issue, (signup_id, uuid.uuid4().hex * 2, None, True)).fetchone()[0] == "ok"
    with fixture_db() as conn:
        assert conn.execute("SELECT invited_by FROM public.user_invites WHERE signup_id = %s",
                            (signup_id,)).fetchall() == [(None,)]
