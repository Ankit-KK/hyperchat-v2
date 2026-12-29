"""Audit records say what this transaction did, now, and by whom (migration 0135), against real
PostgreSQL with the real login roles and real passkey ceremonies: direct statements, indirect calls, role switching,
both orders of a passkey and a record, and races."""

import threading
import time
import uuid
from pathlib import Path

import psycopg
import pytest

from tests.integration import DOMAIN, acting_admin, db, fixture_db, make_streamer, make_user, requires_db, signed_in
from tests.stepup.test_actor_guard_db import NOT_THE_PASSKEY, REFUSED, records
from tests.stepup.test_sec_a_f_db import api, rejected_application  # noqa: F401
from tests.stepup.test_stepup_db import (  # noqa: F401
    CONSUME,
    admin,
    as_statement,
    enrolled,
    grant,
    may_reject,
    present,
    verifier,
)
from tests.stepup.test_stepup_enforcement_db import APPROVE, NEW_CREATOR, approved, grant_row, key_hash, mode, signup  # noqa: F401

pytestmark = requires_db
API = ("hyperchat_app", "hyperchat_auth")
RUNTIME = (*API, "hyperchat_worker", "hyperchat_lifecycle", "hyperchat_stepup", "hyperchat_readonly")
EVENT = ("INSERT INTO public.application_events (signup_id, action, actor_user_id, note, streamer_id, invite_id) "
         "VALUES (%s, %s, %s, %s, %s, %s)")
REJECT = ("UPDATE public.user_signups SET review_status = 'rejected', rejection_reason = %s, reviewed_by = %s, "
          "reviewed_at = now() WHERE id = %s")
REOPEN = ("UPDATE public.user_signups SET review_status = 'submitted', rejection_reason = NULL, reviewed_by = %s, "
          "reviewed_at = now() WHERE id = %s")
RENAME = "UPDATE public.streamers SET streamer_name = %s, updated_at = now() WHERE id = %s"
RENAMED = ("INSERT INTO public.streamer_name_changes (streamer_id, old_name, new_name, actor_user_id, actor_via) "
           "VALUES (%s, %s, %s, %s, %s)")


def event(signup_id, action, actor, note=None, streamer=None, invite=None) -> tuple:
    return EVENT, (signup_id, action, actor, note, streamer, invite)


def events(signup_id: str) -> list[tuple]:
    with fixture_db() as conn:
        return conn.execute("SELECT action, actor_user_id::text FROM public.application_events WHERE signup_id = %s "
                            "ORDER BY created_at, id", (signup_id,)).fetchall()


def refused(statements, match="", role="hyperchat_app"):
    """The statements in one transaction: all but the last succeed, the last is refused."""
    with db(role) as conn, conn.transaction(force_rollback=True):
        for sql, args in statements[:-1]:
            conn.execute(sql, args)
        with pytest.raises(REFUSED, match=match), conn.transaction():
            conn.execute(*statements[-1])


def done(statements, role="hyperchat_app"):
    with db(role) as conn, conn.transaction():
        for sql, args in statements:
            conn.execute(sql, args)


# ── direct statements ───────────────────────────────────────────────────────────

def test_an_event_must_match_what_this_transaction_did():
    a, b = admin("rec-a")[0], admin("rec-b")[0]
    app, other = signup("rec-app"), signup("rec-other")
    allowed, reject = may_reject(a, app, "spam"), (REJECT, ("spam", a, app))  # 0136: a rejection needs its passkey
    no_match = "did not .* the application"
    for role in API:
        for action in ("approve", "reject", "reopen", "invite"):  # nothing happened
            refused([event(app, action, a, "spam", str(uuid.uuid4()), str(uuid.uuid4()))], no_match, role)
        refused([event(app, "reject", None, "spam")], "names its administrator", role)
        for column in ("id", "created_at"):
            refused([(f"INSERT INTO public.application_events (signup_id, action, actor_user_id, {column}) VALUES "
                      f"(%s, 'note', %s, {'gen_random_uuid()' if column == 'id' else 'now()'})", (app, a))],
                    "permission denied", role)
        for sql in ("UPDATE public.application_events SET note = 'x'", "DELETE FROM public.application_events",
                    "TRUNCATE public.application_events"):
            refused([(sql, ())], "permission denied", role)
    refused([allowed, reject, event(app, "reject", b, "spam")], f"{no_match}|{NOT_THE_PASSKEY}")  # another administrator's name
    refused([allowed, reject, event(app, "reject", a, "another reason")], no_match)
    refused([allowed, reject, event(app, "approve", a)], no_match)
    refused([allowed, reject, event(other, "reject", a, "spam")], no_match)  # another application
    refused([allowed, reject, event(app, "reject", a, "spam"), event(app, "reject", a, "spam")], "already recorded")
    assert events(app) == events(other) == []
    done([allowed, reject, event(app, "reject", a, "spam"), event(app, "note", a, "seen")])  # what the API writes
    assert sorted(events(app)) == [("note", a), ("reject", a)]
    refused([event(app, "reject", a, "spam")], no_match)  # the decision of an earlier transaction
    done([event(app, "note", None, "auto:failed:transient")])  # the worker's outcome names nobody
    assert records(app) == [("user_signups", a, allowed[1][0])]


def test_only_an_administrator_who_is_signed_in_can_be_named():
    app = signup("rec-names")
    signed_out, session = admin("rec-out")
    expired, off = admin("rec-expired")[0], admin("rec-off")[0]
    with fixture_db() as conn:
        conn.execute("UPDATE public.sessions SET revoked_at = now() WHERE id = %s", (session,))
        conn.execute("UPDATE public.sessions SET idle_expires_at = now() - interval '1 day' "
                     "WHERE user_id = %s", (expired,))
        conn.execute("UPDATE public.users SET is_active = false WHERE id = %s", (off,))
    creator = admin("rec-creator", role="streamer")[0]  # signed in, no administrator
    never = make_user("rec-never" + DOMAIN, role="admin")
    for who in (signed_out, expired, off, creator, never, str(uuid.uuid4())):
        for role in API:
            refused([event(app, "note", who)], "who is signed in", role)
        refused([(REJECT, ("x", who, app))], "who is signed in")
    assert events(app) == []


def test_who_decided_and_when_is_written_with_the_decision_and_never_later():
    a, b = admin("rec-dec-a")[0], admin("rec-dec-b")[0]
    app = signup("rec-dec")
    reject = "UPDATE public.user_signups SET review_status = 'rejected', rejection_reason = 'x'{} WHERE id = %s"
    for rest, args in ((", reviewed_by = %s", (a,)),  # no moment
                       (", reviewed_by = %s, reviewed_at = now() - interval '1 day'", (a,)),
                       (", reviewed_by = %s, reviewed_at = now() + interval '1 day'", (a,)),
                       (", reviewed_at = now()", ()), ("", ())):  # nobody
        refused([(reject.format(rest), (*args, app))], "dated now and names")
    done([may_reject(a, app, "x"), (REJECT, ("x", a, app))])
    for sql, args in (("reviewed_by = %s", (b,)), ("reviewed_by = NULL", ()), ("reviewed_at = now()", ()),
                      ("reviewed_at = NULL", ()), ("reviewed_by = %s, reviewed_at = now()", (b,))):
        refused([(f"UPDATE public.user_signups SET {sql} WHERE id = %s", (*args, app))], "never changes afterwards")
    for column, value in (("reviewed_by", a), ("reviewed_at", "2026-01-01")):  # nor on a new application
        refused([(f"INSERT INTO public.user_signups (name, email, mobile_number, {column}) VALUES ('N', %s, "
                  "'+91 90000 00012', %s)", ("rec-dec-new" + DOMAIN, value))])
    done([("UPDATE public.user_signups SET name = 'y' WHERE id = %s", (app,))])  # other columns stay editable


def test_who_approved_an_application_and_when_never_changes_afterwards(mode):  # noqa: F811
    """Not without a passkey, and not with another administrator's for the same application."""
    app, b = signup("rec-appr"), admin("rec-appr-b")[0]
    params = {"slug": "authtest-rec-appr", "name": "Approved", "razorpay_account": "primary",
              "email": ("rec-appr" + DOMAIN).lower()}
    g, spend = approved(mode, "rec-appr-a", "application.approve", f"application:{app}", params)
    a = spend[1]
    with db() as conn, conn.transaction():
        assert conn.execute(CONSUME, spend).fetchone()[0] == "ok"
        creator = conn.execute(NEW_CREATOR, (params["slug"], params["name"])).fetchone()[0]
        conn.execute(APPROVE, (creator, a, app))

    def decision() -> tuple:
        with fixture_db() as conn:
            return conn.execute("SELECT review_status, streamer_id::text, reviewed_by::text, reviewed_at "
                                "FROM public.user_signups WHERE id = %s", (app,)).fetchone()
    before = decision()
    assert before[:3] == ("approved", creator, a)
    allowed = as_statement(b, "application.approve", f"application:{app}", params)
    with db() as conn, conn.transaction(force_rollback=True):
        assert conn.execute(*allowed).fetchone()[0] == "ok"
    for sql, args in (("reviewed_by = %s", (b,)), ("reviewed_by = NULL", ()), ("reviewed_at = now()", ()),
                      ("reviewed_at = NULL", ()), ("reviewed_by = %s, reviewed_at = now()", (b,))):
        change = (f"UPDATE public.user_signups SET {sql} WHERE id = %s", (*args, app))
        refused([change], "never changes afterwards")
        refused([allowed, change], "never changes afterwards")
        refused([change], "permission denied", "hyperchat_auth")
    assert decision() == before and records(app) == [("user_signups", a, g["grant_id"])]


def test_a_rename_is_recorded_as_it_happened():
    owner, a = make_user("rec-ren-owner" + DOMAIN), admin("rec-ren-a")[0]
    silent = make_user("rec-ren-silent" + DOMAIN, role="admin")
    sid, other = make_streamer("authtest-rec-ren", user_id=owner), make_streamer("authtest-rec-ren2")
    rename = (RENAME, ("New name", sid))
    not_done = "did not give the creator this name"
    refused([(RENAMED, (sid, "Auth Test", "New name", owner, "owner"))], not_done)
    refused([rename, (RENAMED, (sid, "Auth Test", "Other", owner, "owner"))], not_done)
    refused([rename, (RENAMED, (other, "Auth Test", "New name", a, "admin"))], not_done)
    refused([rename, (RENAMED, (sid, "Auth Test", "New name", a, "owner"))], not_done)  # not the creator's owner
    refused([rename, (RENAMED, (sid, "Auth Test", "New name", silent, "admin"))], "who is signed in")
    refused([rename, (RENAMED, (sid, "Auth Test", "New name", owner, "admin"))], "who is signed in")
    refused([rename, *[(RENAMED, (sid, "Auth Test", "New name", owner, "owner"))] * 2], "already recorded")
    refused([rename, ("INSERT INTO public.streamer_name_changes (streamer_id, old_name, new_name, actor_user_id, "
                      "actor_via, created_at) VALUES (%s, 'Auth Test', 'New name', %s, 'owner', now())", (sid, owner))],
            "permission denied")
    done([rename, (RENAMED, (sid, "Auth Test", "New name", owner, "owner"))])
    allowed = as_statement(a, "creator.rename", f"creator:{sid}", {"name": "Admin name", "old_name": "New name"})
    done([allowed, (RENAME, ("Admin name", sid)), (RENAMED, (sid, "New name", "Admin name", a, "admin"))])
    refused([(RENAMED, (sid, "New name", "Admin name", a, "admin"))], not_done)  # an earlier transaction's
    with fixture_db() as conn:
        rows = conn.execute("SELECT id, actor_user_id::text FROM public.streamer_name_changes WHERE streamer_id = %s "
                            "ORDER BY id", (sid,)).fetchall()
    assert [who for _, who in rows] == [owner, a]
    found = [[r for r in records(i) if r[0] == "streamer_name_changes"] for i, _ in rows]  # other tables count too
    assert found == [[], [("streamer_name_changes", a, allowed[1][0])]]


def test_no_runtime_role_writes_a_status_event_deletes_a_creator_or_chooses_an_account_id():
    sid, user = make_streamer("authtest-rec-del"), make_user("rec-id" + DOMAIN)
    for role in RUNTIME:
        with db(role) as conn:
            conn.execute("SET default_transaction_read_only = off")  # the missing right refuses, not readonly's default
            for sql, args in (
                    ("INSERT INTO public.creator_status_events (streamer_id, action, from_status, to_status) VALUES "
                     "(%s, 'suspend', 'active', 'suspended')", (sid,)),
                    ("DELETE FROM public.streamers WHERE id = %s", (sid,)),
                    ("INSERT INTO public.users (id, email, role) VALUES (%s, %s, 'streamer')",
                     (str(uuid.uuid4()), "rec-id-new" + DOMAIN)),
                    ("UPDATE public.users SET id = gen_random_uuid() WHERE id = %s", (user,))):
                with pytest.raises(REFUSED, match="permission denied"):
                    conn.execute(sql, args)
    with db("hyperchat_auth") as conn:  # accounts are still made and changed, with an id nobody chose
        new = conn.execute("INSERT INTO public.users (email, role) VALUES (%s, 'streamer') RETURNING id::text",
                           ("rec-id-new" + DOMAIN,)).fetchone()[0]
        assert conn.execute("UPDATE public.users SET email = %s WHERE id = %s", ("rec-id-n2" + DOMAIN, new)).rowcount == 1


# ── a passkey and a record, in either order ─────────────────────────────────────

def test_one_transaction_names_one_administrator_whichever_comes_first(mode):  # noqa: F811
    app, b = rejected_application("rec-order"), admin("rec-order-b")[0]
    g, spend = approved(mode, "rec-order-a", "application.reopen", f"application:{app}", {})
    a = spend[1]
    consume = (CONSUME, spend)
    refused([consume, event(app, "note", b)], NOT_THE_PASSKEY)
    refused([event(app, "note", b), consume], NOT_THE_PASSKEY)
    refused([event(app, "note", a), event(app, "note", b), event(app, "note", a), consume], NOT_THE_PASSKEY)
    refused([event(app, "note", a), consume, event(app, "note", a), event(app, "note", b)], NOT_THE_PASSKEY)
    refused([consume, (REOPEN, (b, app))], NOT_THE_PASSKEY)
    assert grant_row(g["grant_id"]) == (False, None) and events(app) == []
    with db() as conn, conn.transaction():
        with pytest.raises(ZeroDivisionError), conn.transaction():  # a rolled-back name is no name
            conn.execute(*event(app, "note", b))
            raise ZeroDivisionError
        with pytest.raises(ZeroDivisionError), conn.transaction():  # a rolled-back spending is none
            assert conn.execute(*consume).fetchone()[0] == "ok"
            raise ZeroDivisionError
        conn.execute(*event(app, "note", a, "before"))
        with conn.transaction():
            with conn.transaction():
                assert conn.execute(*consume).fetchone()[0] == "ok"
            conn.execute(REOPEN, (a, app))
        conn.execute(*event(app, "reopen", a))
        with pytest.raises(REFUSED, match=NOT_THE_PASSKEY), conn.transaction():
            conn.execute(*event(app, "note", b))
    assert sorted(events(app)) == [("note", a), ("reopen", a)]
    with fixture_db() as conn:
        proven = conn.execute("SELECT source_table, source_id FROM public.stepup_actor_records WHERE grant_id = %s "
                              "ORDER BY source_table", (g["grant_id"],)).fetchall()
        reopened = conn.execute("SELECT id::text FROM public.application_events WHERE signup_id = %s AND action = "
                                "'reopen'", (app,)).fetchone()[0]
    assert proven == [("application_events", reopened), ("user_signups", app)]  # neither note, written before it


def test_a_name_in_a_rolled_back_spending_does_not_bind_the_transaction(mode):  # noqa: F811
    app, b = rejected_application("rec-rb"), admin("rec-rb-b")[0]
    g, spend = approved(mode, "rec-rb-a", "application.reopen", f"application:{app}", {})
    with db() as conn, conn.transaction():
        with pytest.raises(ZeroDivisionError), conn.transaction():
            assert conn.execute(CONSUME, spend).fetchone()[0] == "ok"
            raise ZeroDivisionError
        conn.execute(*event(app, "note", b))
    assert events(app) == [("note", b)] and grant_row(g["grant_id"]) == (False, None)


def test_several_passkeys_in_one_transaction_belong_to_one_administrator(mode):  # noqa: F811
    apps = [rejected_application(f"rec-many-{i}") for i in range(2)]
    uid, sid, auth = enrolled(mode, "rec-many-a")
    spends = []
    for app in apps:
        g = grant(mode, uid, sid, auth, {"action": "application.reopen", "target": f"application:{app}", "params": {}})
        spends.append((g["grant_id"], uid, sid, g["action"], g["target"], g["params_hash"]))
    _, foreign = approved(mode, "rec-many-b", "application.reopen", f"application:{apps[0]}", {})
    refused([(CONSUME, spends[0]), (CONSUME, foreign)], "another administrator's passkey")
    refused([(CONSUME, foreign), (CONSUME, spends[0])], "another administrator's passkey")
    done([(CONSUME, s) for s in spends] + [(REOPEN, (uid, app)) for app in reversed(apps)])
    for app, spend in zip(apps, spends, strict=True):  # each row is proven by the passkey given for it
        assert records(app) == [("user_signups", uid, spend[0])]


def test_a_passkey_proves_only_what_it_was_given_for(mode):  # noqa: F811
    """The same administrator does something else in the same transaction: recorded, and not as proven."""
    app, other = rejected_application("rec-only"), signup("rec-only-other")
    g, spend = approved(mode, "rec-only-a", "application.reopen", f"application:{app}", {})
    a = spend[1]
    refused([(CONSUME, spend), (REJECT, ("x", a, other))], "step-up")  # 0136: that needs its own
    done([(CONSUME, spend), (REOPEN, (a, app)), event(other, "note", a, "x")])
    assert records(app) == [("user_signups", a, g["grant_id"])]
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*), count(grant_id) FROM public.stepup_actor_records WHERE actor_user_id = %s",
                            (a,)).fetchone() == (2, 1)


# ── trusted functions and switching roles ───────────────────────────────────────
# Every database function that writes one of these tables, and who may execute it. They run as the schema owner, so the
# new checks do not look inside them; docs/admin-audit-log.md says why each is needed.
PROTECTED = "application_events|creator_status_events|streamer_name_changes|user_signups"
TRUSTED = {
    "kyc_change_creator_status": ["hyperchat_lifecycle"],  # checks a signed-in administrator and, active, the passkey
    "onboarding_auto_activate": ["hyperchat_lifecycle"],  # names nobody
    "onboarding_issue_invite": ["hyperchat_lifecycle"],  # checks a signed-in administrator, or names nobody
    "agency_affiliation_refused_rejects_application": [],  # a trigger's; names nobody
}
FIND_TRUSTED = f"""
    SELECT p.proname, pg_get_userbyid(p.proowner), p.proconfig,
           ARRAY(SELECT r.rolname::text FROM pg_roles r WHERE r.rolname LIKE 'hyperchat\\_%%' AND NOT r.rolsuper
                 AND r.rolname NOT IN ('hyperchat_owner', 'hyperchat_migrator')
                 AND has_function_privilege(r.oid, p.oid, 'EXECUTE') ORDER BY 1),
           EXISTS (SELECT 1 FROM aclexplode(p.proacl) x WHERE x.grantee = 0)
    FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace
      AND p.prosrc ~ '(INSERT INTO|UPDATE|DELETE FROM)\\s+public\\.({PROTECTED})\\M'
"""


def test_the_trusted_writers_are_exactly_the_documented_ones():
    with fixture_db() as conn:
        found = {r[0]: r[1:] for r in conn.execute(FIND_TRUSTED, ())}
        guards = conn.execute(
            "SELECT p.proname, p.prosecdef, pg_get_userbyid(p.proowner), p.proconfig FROM pg_proc p WHERE p.proname IN "
            "('application_events_guard', 'streamer_name_changes_guard', 'stepup_grant_spend_guard', "
            "'stepup_grant_proves', 'stepup_guard_application_reject', 'streamer_rename_recorded', "
            "'admin_record_proof', 'admin_session_hold')").fetchall()
    assert {name: row[2] for name, row in found.items()} == TRUSTED
    for name, (owner, config, _, public) in found.items():
        path = [c for c in config or [] if c.startswith("search_path=")]
        assert owner == "hyperchat_owner" and not public and path and path[0].endswith("pg_temp"), (name, config)
    assert len(guards) == 8
    for _, definer, owner, config in guards:
        assert definer and owner == "hyperchat_owner" and config == ["search_path=pg_catalog, pg_temp"]


@pytest.mark.parametrize("role", RUNTIME)
def test_no_runtime_role_can_become_another_or_step_around_the_guards(role):
    with db(role) as conn:
        conn.execute("SET default_transaction_read_only = off")
        for other in ("hyperchat_owner", "hyperchat_migrator", *RUNTIME):
            if other == role:
                continue
            for how in ("SET ROLE", "SET SESSION AUTHORIZATION"):
                with pytest.raises(REFUSED):
                    conn.execute(f"{how} {other}")
        for sql in ("ALTER TABLE public.application_events DISABLE TRIGGER ALL",
                    "DROP TRIGGER application_events_guard ON public.application_events",
                    "CREATE TRIGGER t BEFORE UPDATE ON public.user_signups FOR EACH ROW EXECUTE FUNCTION "
                    "suppress_redundant_updates_trigger()",
                    "SET session_replication_role = replica",
                    "CREATE FUNCTION public.authtest_own() RETURNS int LANGUAGE sql AS 'SELECT 1'",
                    "SELECT public.stepup_grant_proves('a', 'b', 'c', '{}')"):
            with pytest.raises(REFUSED):
                conn.execute(sql)
        assert conn.execute("SELECT count(*) FROM pg_auth_members m WHERE m.member = %s::regrole", (role,)).fetchone()[0] == 0


@pytest.mark.parametrize("name, api", [("pg_ident.conf", "hyperchat"), ("pg_ident.production.conf", "hyperchat-prod")])
def test_no_service_account_may_log_in_as_the_owner_or_the_passkey_role(name, api):
    """pg_ident decides which database role a process may log in as. The tests above try each role of the API's own
    account; none of them is the owner's, the migrations' or the passkeys'."""
    lines = (Path(__file__).parents[3] / "deploy" / "postgres" / name).read_text(encoding="utf-8").splitlines()
    maps = [line.split() for line in lines if line.strip() and not line.startswith("#")]
    assert {role for _, account, role in maps if account == api} == {
        "hyperchat_app", "hyperchat_worker", "hyperchat_lifecycle", "hyperchat_auth"}
    assert {account for _, account, role in maps if role == "hyperchat_stepup"} == {f"{api}-stepup"}
    assert {account for _, account, role in maps if role in ("hyperchat_owner", "hyperchat_migrator", "postgres")} == {
        "root"}


def not_present(local: str) -> list:
    """Every account whose name the API may not use, while another administrator is signed in throughout."""
    acting_admin()
    ended = {"revoked": "revoked_at = now() - interval '1 second'", "idle": "idle_expires_at = now()",
             "over": "absolute_expires_at = now()", "off": None, "demoted": None}
    who = {name: acting_admin() for name in ended}
    with fixture_db() as conn:
        for name, change in ended.items():
            if change:
                conn.execute(f"UPDATE public.sessions SET {change} WHERE id = %s", (who[name].session.id,))
        conn.execute("UPDATE public.users SET is_active = false WHERE id = %s", (who["off"].user.id,))
        conn.execute("UPDATE public.users SET role = 'user' WHERE id = %s", (who["demoted"].user.id,))
    never = make_user(local + "-never" + DOMAIN, role="admin")  # an administrator without any session
    return [None, str(uuid.uuid4()), never, *(a.user.id for a in who.values())]


def test_the_kyc_functions_take_a_signed_in_administrator_only():
    """hyperchat_app may call these two itself: neither puts a name on the history of one who is not signed in."""
    sid, a = make_streamer("authtest-rec-kyc"), acting_admin().user.id
    absent = not_present("rec-kyc")
    calls = (("SELECT public.kyc_restrict_creator(%s, 'admin_hold', 'x', %s)", ("hyperchat_app",)),
             ("SELECT public.kyc_revoke_grace(%s, 'x', %s)", API))
    for sql, roles in calls:
        for role in roles:
            for who in absent:
                refused([(sql, (sid, who))], "names an administrator who is signed in", role)
            # rolled back: a kept enforcement event stops every later test's donations (KYC witness)
            with db(role) as conn, conn.transaction(force_rollback=True):
                conn.execute(sql, (sid, a))
                if role == "hyperchat_app":  # the one of the two that may read the history
                    assert {r[0] for r in conn.execute("SELECT actor_user_id::text FROM public.kyc_enforcement_events "
                                                       "WHERE streamer_id = %s", (sid,))} == ({a} if "restrict" in sql else set())


def test_the_lifecycle_functions_take_a_signed_in_administrator_only(mode):  # noqa: F811
    """A status change and an invitation without a passkey, on hyperchat_lifecycle, in draft and active: another
    administrator's live session helps nobody, a refusal writes nothing, and an automatic invitation names nobody."""
    creator, fresh = make_streamer("authtest-rec-life"), make_streamer("authtest-rec-life-app")
    app, a = signup("rec-life"), acting_admin().user.id
    with fixture_db() as conn:
        conn.execute("UPDATE public.user_signups SET review_status = 'approved', streamer_id = %s WHERE id = %s",
                     (fresh, app))
    suspend = "SELECT public.kyc_change_creator_status(%s, 'suspend', 'active', %s, 'x', NULL)"
    invite = "SELECT o_result FROM public.onboarding_issue_invite(%s, %s, 7, %s, %s)"
    absent = not_present("rec-life")

    def rows() -> tuple:
        with fixture_db() as conn:
            return conn.execute("SELECT (SELECT status FROM public.streamers WHERE id = %s), (SELECT count(*) FROM "
                                "public.creator_status_events WHERE streamer_id = %s), (SELECT count(*) FROM "
                                "public.user_invites WHERE signup_id = %s), (SELECT count(*) FROM "
                                "public.application_events WHERE signup_id = %s)", (creator, creator, app, app)).fetchone()

    before = rows()
    with db("hyperchat_lifecycle") as conn:
        for who in absent:
            assert conn.execute(suspend, (creator, who)).fetchone()[0] == "not_authorized", who
            assert conn.execute(invite, (app, key_hash(), who, False)).fetchone()[0] == "not_authorized", who
        assert rows() == before == ("active", 0, 0, 0)
        assert conn.execute(invite, (app, key_hash(), None, True)).fetchone()[0] == "ok"
        assert conn.execute(invite, (app, key_hash(), a, False)).fetchone()[0] == "ok"
        assert [e[1] for e in events(app)] == [None, a]
        with conn.transaction(force_rollback=True):  # as above: a kept enforcement event stops later donations
            assert conn.execute(suspend, (creator, a)).fetchone()[0] == "ok"


def test_the_check_covers_the_apis_own_statements_and_not_a_trusted_functions():
    """Both directions: the same insert is refused as the role's own statement and accepted inside an owner-rights
    function. So such a function is a decision of its own: the catalogue above fails when one appears."""
    app, a = signup("rec-exempt"), admin("rec-exempt-a")[0]
    refused([event(app, "reject", a, "x")], "did not reject")
    with fixture_db() as conn:
        try:
            conn.execute("CREATE FUNCTION public.authtest_writer(p uuid, w uuid) RETURNS void LANGUAGE sql SECURITY "
                         "DEFINER SET search_path = pg_catalog, pg_temp AS $$ INSERT INTO public.application_events "
                         "(signup_id, action, actor_user_id) VALUES (p, 'reject', w) $$")
            conn.execute("GRANT EXECUTE ON FUNCTION public.authtest_writer(uuid, uuid) TO hyperchat_app")
            assert "authtest_writer" in {r[0] for r in conn.execute(FIND_TRUSTED, ())} - set(TRUSTED)
            done([("SELECT public.authtest_writer(%s, %s)", (app, a))])
        finally:
            conn.execute("DROP FUNCTION IF EXISTS public.authtest_writer(uuid, uuid)")
    assert events(app) == [("reject", a)]


# ── a deleted administrator ─────────────────────────────────────────────────────

def test_a_deleted_administrators_id_stays_and_the_pages_show_it(api):  # noqa: F811
    gone, app = admin("rec-gone")[0], signup("rec-gone-app")
    done([may_reject(gone, app, "x"), (REJECT, ("x", gone, app)), event(app, "reject", gone, "x")])
    with fixture_db() as conn:
        partner = conn.execute(
            "INSERT INTO public.agency_applications (organization_name, organization_type, country_code, "
            "representative_name, contact_email, description, terms_version, terms_sha256) VALUES ('Gone', 'agency', "
            "'IN', 'Rep', %s, 'd', 'v1', repeat('a', 64)) RETURNING id::text",
            (("rec-gone-ag" + DOMAIN).lower(),)).fetchone()[0]
    with db() as conn, conn.transaction():
        present(conn, gone, "agency.application.reject", f"agency-application:{partner}",
                {"email": ("rec-gone-ag" + DOMAIN).lower(), "organization_name": "Gone", "reason": "x"})
        assert conn.execute("SELECT public.agency_application_reject(%s, %s, 'x')", (partner, gone)).fetchone()[0] == \
            "rejected"
    with fixture_db() as conn:
        conn.execute("DELETE FROM public.users WHERE id = %s", (gone,))
        assert conn.execute("SELECT (SELECT reviewed_by::text FROM public.user_signups WHERE id = %s), (SELECT "
                            "reviewed_by::text FROM public.agency_applications WHERE id = %s)",
                            (app, partner)).fetchone() == (gone, gone)
        assert conn.execute("SELECT count(*) FROM pg_constraint c JOIN pg_attribute t ON t.attrelid = c.conrelid AND "
                            "t.attnum = ANY(c.conkey) WHERE c.contype = 'f' AND c.confrelid = 'public.users'::regclass "
                            "AND (c.conrelid::regclass::text, t.attname) IN (('user_signups', 'reviewed_by'), "
                            "('agency_applications', 'reviewed_by'), ('agencies', 'created_by'), "
                            "('agency_affiliations', 'decided_by'), ('public.user_signups', 'reviewed_by'), "
                            "('public.agency_applications', 'reviewed_by'), ('public.agencies', 'created_by'), "
                            "('public.agency_affiliations', 'decided_by'))").fetchone()[0] == 0
    signed_in(api, "rec-gone-reader" + DOMAIN, role="admin")
    r = api.get(f"/api/v1/admin/applications/{app}")
    assert r.status_code == 200 and r.json()["application"]["reviewed_by"] == gone, r.text
    assert api.get("/api/v1/admin/applications", params={"status": "rejected"}).status_code == 200
    r = api.get("/api/v1/admin/audit", params={"subject_id": app})
    assert r.status_code == 200, r.text
    assert [(e["actor_type"], e["actor_id"]) for e in r.json()["events"]] == [("account", gone)]


# ── races ───────────────────────────────────────────────────────────────────────

def together(*work) -> list:
    """Each function in its own thread, started at the same moment: what each returned or raised."""
    barrier, out = threading.Barrier(len(work), timeout=20), [None] * len(work)

    def run(i):
        try:
            barrier.wait()
            out[i] = work[i]()
        except Exception as exc:  # noqa: BLE001 - checked by the test
            out[i] = exc
    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(work))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(40)
    assert not any(t.is_alive() for t in threads)
    return out


def decide(app: str, who: str, action: str, *, spend=None, slug="", note="x") -> str:
    """One administrator's decision as the API makes it: the passkey, the row lock, the change, the event."""
    with db() as conn, conn.transaction():
        if spend:
            assert conn.execute(CONSUME, spend).fetchone()[0] == "ok"
        if conn.execute("SELECT review_status FROM public.user_signups WHERE id = %s FOR UPDATE",
                        (app,)).fetchone()[0] != "submitted":
            raise LookupError("already decided")  # rolls the passkey back
        creator = None
        if action == "approve":
            creator = conn.execute(NEW_CREATOR, (slug, "Race")).fetchone()[0]
            conn.execute(APPROVE, (creator, who, app))
        else:
            conn.execute(REJECT, (note, who, app))
        conn.execute(*event(app, action, who, None if creator else note, creator))
    return who


def test_race_two_approvals_leave_one_with_one_name(mode):  # noqa: F811
    app, slug = signup("rec-race1"), "authtest-rec-race1"
    params = {"slug": slug, "name": "Race", "razorpay_account": "primary", "email": ("rec-race1" + DOMAIN).lower()}
    grants = [approved(mode, f"rec-race1-{i}", "application.approve", f"application:{app}", params) for i in (0, 1)]
    out = together(*[lambda s=s: decide(app, s[1], "approve", spend=s, slug=slug) for _, s in grants])
    (winner,) = [o for o in out if isinstance(o, str)]
    assert [type(o) for o in out if o != winner] == [LookupError]
    assert events(app) == [("approve", winner)]
    (proven,) = records(app)
    assert proven[:2] == ("user_signups", winner)
    assert {s[1]: g["grant_id"] for g, s in grants}[winner] == proven[2]


def test_race_an_approval_and_a_rejection_leave_only_the_winners_event():
    app, a, b = signup("rec-race2"), admin("rec-race2-a")[0], admin("rec-race2-b")[0]
    spend = may_reject(b, app, "x")[1]
    out = together(lambda: decide(app, a, "approve", slug="authtest-rec-race2"),
                   lambda: decide(app, b, "reject", spend=spend))
    assert sorted(type(o).__name__ for o in out) == ["LookupError", "str"]
    assert events(app) == [("approve", a) if out[0] == a else ("reject", b)]


def test_race_an_event_for_another_transactions_open_or_finished_change_is_refused():
    app, a, b = signup("rec-race3"), admin("rec-race3-a")[0], admin("rec-race3-b")[0]
    owner = make_user("rec-race3-owner" + DOMAIN)
    sid = make_streamer("authtest-rec-race3", user_id=owner)
    forged = [event(app, "reject", a, "x"), event(app, "reject", b, "x"),
              (RENAMED, (sid, "Auth Test", "Raced", b, "admin"))]
    with db() as conn, conn.transaction():
        assert conn.execute(*may_reject(b, app, "x")).fetchone()[0] == "ok"
        conn.execute(REJECT, ("x", b, app))
        conn.execute(RENAME, ("Raced", sid))
        for statement in forged:  # while it is open
            refused([statement])
        conn.execute(*event(app, "reject", b, "x"))
        conn.execute(RENAMED, (sid, "Auth Test", "Raced", owner, "owner"))
    for statement in forged:  # and after it has committed
        refused([statement])
    assert events(app) == [("reject", b)]


def test_race_a_changed_reviewer_waits_for_the_decision_and_is_refused():
    app, a, b = signup("rec-race5"), admin("rec-race5-a")[0], admin("rec-race5-b")[0]
    out = {}

    def swap():
        try:
            done([("UPDATE public.user_signups SET reviewed_by = %s, reviewed_at = now() WHERE id = %s", (b, app))])
        except Exception as exc:  # noqa: BLE001
            out["swap"] = exc
    with db() as conn, conn.transaction():
        assert conn.execute(*may_reject(a, app, "x")).fetchone()[0] == "ok"
        conn.execute(REJECT, ("x", a, app))
        thread = threading.Thread(target=swap)
        thread.start()
        time.sleep(0.5)
        assert thread.is_alive()  # waits for the row
        conn.execute(*event(app, "reject", a, "x"))
    thread.join(20)
    assert isinstance(out["swap"], REFUSED) and "never changes afterwards" in str(out["swap"])
    with fixture_db() as conn:
        assert conn.execute("SELECT reviewed_by::text FROM public.user_signups WHERE id = %s", (app,)).fetchone()[0] == a


def test_race_two_transactions_that_name_another_before_their_passkey(mode):  # noqa: F811
    """Each is refused for its own reason; a third, correct one at the same time is not disturbed."""
    apps = [rejected_application(f"rec-race6-{i}") for i in range(3)]
    spends = [approved(mode, f"rec-race6-{i}", "application.reopen", f"application:{app}", {})[1]
              for i, app in enumerate(apps)]
    who = [s[1] for s in spends]
    out = together(lambda: done([event(apps[0], "note", who[1]), (CONSUME, spends[0])]),
                   lambda: done([event(apps[1], "note", who[0]), (CONSUME, spends[1])]),
                   lambda: done([event(apps[2], "note", who[2]), (CONSUME, spends[2]), (REOPEN, (who[2], apps[2]))]))
    assert all(isinstance(o, REFUSED) and "recorded before it" in str(o) for o in out[:2]) and out[2] is None, out
    assert events(apps[0]) == events(apps[1]) == [] and events(apps[2]) == [("note", who[2])]


@pytest.mark.parametrize("end", ["UPDATE public.users SET is_active = false WHERE id = %s",
                                 "UPDATE public.sessions SET revoked_at = now() WHERE user_id = %s"])
def test_race_an_administrator_who_stops_being_one_is_named_before_it_or_not_at_all(end):
    """A write that meets the open change waits for it and is then refused. Both orders: test_admin_session_hold_db.py."""
    name = "rec-race7-" + ("off" if "is_active" in end else "out")
    app, a = signup(name), admin(name + "-a")[0]
    done([event(app, "note", a, "before")])
    with fixture_db() as conn, conn.transaction():
        conn.execute(end, (a,))
        with db() as api, pytest.raises(psycopg.errors.LockNotAvailable):  # it waits: no write under an open change
            api.execute("SET lock_timeout = '500ms'")
            api.execute(*event(app, "note", a, "meanwhile"))
    refused([event(app, "note", a, "after")], "who is signed in")
    assert events(app) == [("note", a)]
