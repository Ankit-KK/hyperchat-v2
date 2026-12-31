"""Migration 0137 changes the newest text of each function, and only its question who is asking. No database.
(What the functions refuse: backend/tests/stepup/test_admin_session_functions_db.py.)"""

import hashlib
import io
import json
import re
from pathlib import Path

from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory

DATABASE = Path(__file__).resolve().parents[1]
REVISION = "0137"
LIST = "agency_payment_safeguards_missing"
FROM_0122 = ("ledger_admin_entries", "ledger_admin_summary", "ledger_settlement_preview")
FUNCTION = re.compile(r"CREATE (?:OR REPLACE )?FUNCTION public\.(\w+)\((.*?)\$\$(.*?)\$\$", re.S)


def functions(sql: str) -> dict[str, tuple[str, str]]:
    """{name: (head, body)} of the last definition of each function; no name of 0137's is overloaded."""
    return {name: (head, body) for name, head, body in FUNCTION.findall(sql)}


def rendered(revision, way: str) -> str:
    out = io.StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": out})
    with Operations.context(context):
        getattr(revision.module, way)()
    return out.getvalue()


def without_the_checks(module, name: str, body: str) -> str:
    """The body with the isolation guard and every second check taken out again."""
    body = body.replace(module._RECORDS.isolation_guard(name), "", name != "agency_verification_record")
    return re.sub(r" *IF NOT public\.admin_session_hold\(p_actor\) THEN\n[^\n]*\n *END IF;\n", "", body)


def test_0137_starts_from_the_newest_texts_and_changes_only_who_may_ask():
    cfg = Config(str(DATABASE / "alembic.ini"))
    cfg.set_main_option("script_location", str(DATABASE / "migrations"))
    chain = list(ScriptDirectory.from_config(cfg).iterate_revisions(REVISION, "base"))[::-1]
    assert chain[-1].revision == REVISION
    newest: dict[str, tuple[str, str]] = {}
    for revision in chain[:-1]:
        newest |= functions(rendered(revision, "upgrade"))
    # 0122 gives its three functions the check; nothing at or after it may take that away (0137 leaves them alone)
    present = "NOT public.admin_session_present(p_actor)"
    for name in FROM_0122:
        assert newest[name][1].count(present) == 1, name
    module = chain[-1].module
    assert not set(FROM_0122) & set(module.OLD_SQL)
    up, down = functions(rendered(chain[-1], "upgrade")), functions(rendered(chain[-1], "downgrade"))
    assert up.pop(module.INVITE_GUARD)[1].count("NOT public.admin_session_hold(NEW.invited_by)") == 1
    # the list of missing agency payment safeguards knows the new text of one of them, and nothing else in it changes
    (head, listed), old_list = up.pop(LIST), down.pop(LIST)
    # (the offline script doubles every %; the database gets one)
    old_text, new_text = (hashlib.md5(x["agency_verification_record"][1].replace("%%", "%").encode()).hexdigest() for x in (newest, up))
    assert old_list == newest[LIST] and head == old_list[0] and old_text != new_text
    assert old_list[1].count(old_text) == 1 and listed == old_list[1].replace(old_text, new_text)
    assert set(up) == set(down) == set(module.OLD_SQL) and len(up) == 24
    for name, (head, body) in up.items():
        assert down[name] == newest[name], f"{name}: an earlier migration has a newer text"
        old, new = module.CHECKS.get(name, (module._ACTIVE, module.SIGNED_IN))
        assert head == newest[name][0], name
        assert without_the_checks(module, name, body) == newest[name][1].replace(old, new), name
        # before anything else, so no answer comes from an old view
        assert re.search(r"BEGIN\n(?: *--[^\n]*\n)? *IF pg_catalog\.current_setting\('transaction_isolation'\)", body), name
        assert body.count("READ COMMITTED") == 1, name
        holds = body.count("NOT public.admin_session_hold(p_actor)")
        assert holds == (0 if name in module.READS else 2 if name == "agency_affiliation_activate" else 1), name
        writes = re.search(r"^ *(?:INSERT INTO|UPDATE|DELETE FROM|PERFORM public\.kyc_identity_match_cases_open"
                           r"|(?:RETURN|res :=) public\.\w+)\b", body, re.M)
        assert name in module.READS or body.index("public.admin_session_hold(") < writes.start(), name
        assert (body.count(module.SIGNED_IN), body.count(present)) == ((0, 1) if name in module.READS else (1, 0)), name
        assert body.count("stepup_authorize") == newest[name][1].count(
            "stepup_authorize"), name
    assert "now()" not in module.SIGNED_IN and "live.revoked_at IS NULL" in module.SIGNED_IN


def test_0138_adds_to_the_newest_texts_and_keeps_who_may_ask():
    """0138 takes two of 0137's functions, a guard and a list of invoices: each is the newest text plus one block, none
    removed. The list of missing safeguards is the newest text with one entry moved behind its check, which has the
    fingerprints of exactly these four."""
    cfg = Config(str(DATABASE / "alembic.ini"))
    cfg.set_main_option("script_location", str(DATABASE / "migrations"))
    script = ScriptDirectory.from_config(cfg)
    names = {"agency_invoice_decide", "agency_invoice_payment_void", "agency_invoices_guard", "agency_invoices_payable"}
    newest: dict[str, tuple[str, str]] = {}
    for revision in list(script.iterate_revisions(script.get_revision("0138").down_revision, "base"))[::-1]:
        newest |= functions(rendered(revision, "upgrade"))
    up, down = (functions(rendered(script.get_revision("0138"), way)) for way in ("upgrade", "downgrade"))
    assert set(up) == set(down) == names | {LIST} and down[LIST] == newest[LIST]
    (head, body), entry = up.pop(LIST), "'voided_payment_kept'"
    at = body.index("\n        || CASE WHEN (SELECT count(*)")
    assert (head, body[:at].replace("ARRAY['payment_evidence'", f"ARRAY[{entry}, 'payment_evidence'") + "\n    ") == newest[LIST]
    assert body.endswith(f"= 7\n        THEN ARRAY[]::text[] ELSE ARRAY[{entry}] END\n    ")
    assert re.findall(r"'public\.(\w+)\([^']*\)', '(\w{32})'", body[at:]) == [
        (name, hashlib.md5(up[name][1].replace("%%", "%").encode()).hexdigest()) for name in sorted(names)]
    for name, (head, body) in up.items():
        assert down[name] == newest[name], f"{name}: an earlier migration has a newer text"
        old, new = newest[name][1].splitlines(), body.splitlines()
        start = next(i for i, line in enumerate(new) if line != old[i])
        added = len(new) - len(old)
        assert head == newest[name][0] and added > 0 and new[:start] + new[start + added:] == old, name
    sessions = script.get_revision("0137").module
    for name in ("agency_invoice_decide", "agency_invoice_payment_void"):
        body = up[name][1]
        # 0137's protection, each part once and in its order: the isolation guard is the first statement, then who is
        # signed in, then (after the function's locks) the hold, the passkey and the first write
        guard = sessions._RECORDS.isolation_guard(name)
        assert re.search(r"BEGIN\n" + re.escape(guard), body), name
        parts = (guard, sessions.SIGNED_IN, "FOR UPDATE;", "IF NOT public.admin_session_hold(p_actor) THEN",
                 "PERFORM public.stepup_authorize(")
        assert [body.count(part) for part in parts] == [1] * len(parts), name
        write = re.search(r"^ *(?:INSERT INTO|UPDATE|DELETE FROM)\b", body, re.M).start()
        assert (places := [*map(body.index, parts), write]) == sorted(places), name


def test_0139_only_restates_the_rights_of_six_functions():
    """Nothing but REVOKE and GRANT, and nothing in its downgrade. (The catalogue before and after: test_migrations.py.)"""
    cfg = Config(str(DATABASE / "alembic.ini"))
    cfg.set_main_option("script_location", str(DATABASE / "migrations"))
    revision = ScriptDirectory.from_config(cfg).get_revision("0139")
    rights, everyone = revision.module.RIGHTS, revision.module._ROLES.everyone()
    want = [line for f, roles in rights.items() for line in (
        f"REVOKE ALL ON FUNCTION public.{f} FROM {everyone}",
        *([f"GRANT EXECUTE ON FUNCTION public.{f} TO {roles}"] if roles else []))]
    assert [line.strip() for line in rendered(revision, "upgrade").split(";") if line.strip()] == want
    assert rendered(revision, "downgrade").strip() == "" and len(rights) == 6
    register = json.loads((DATABASE / "security_definer_grants.json").read_text(encoding="utf-8"))["execute"]
    recorded = {f.replace(", ", ","): sorted(roles.split(", "))
                for f, roles in rights.items() if roles}
    assert recorded == {f: sorted(register[f]) for f in recorded}


ACCOUNT_FIRST = ("kyc_restrict_creator", "kyc_change_creator_status", "onboarding_issue_invite")


def test_0140_starts_from_the_newest_texts_and_changes_only_locks_clock_and_isolation():
    """What it stores stays now() (other functions recognise their own transaction by it); no expiry is compared with it."""
    cfg = Config(str(DATABASE / "alembic.ini"))
    cfg.set_main_option("script_location", str(DATABASE / "migrations"))
    chain = list(ScriptDirectory.from_config(cfg).iterate_revisions("0140", "base"))[::-1]
    newest: dict[str, tuple[str, str]] = {}
    for revision in chain[:-1]:
        newest |= functions(rendered(revision, "upgrade"))
    up, down = functions(rendered(chain[-1], "upgrade")), functions(rendered(chain[-1], "downgrade"))
    assert set(up) == set(down) == {"stepup_consume", "stepup_session_aal", "stepup_guard_challenges",
                                    "admin_account_record", "auth_guard_sessions", "stepup_approve_credential",
                                    *ACCOUNT_FIRST}
    guard = chain[-1].module._GUARD
    for name, (head, body) in up.items():
        assert down[name] == newest[name], f"{name}: an earlier migration has a newer text"
        assert head == newest[name][0], name
        if name in ACCOUNT_FIRST:  # one statement, right after the isolation check and before any other lock
            first = "            PERFORM 1 FROM public.users held WHERE held.id = p_actor FOR SHARE;\n"
            assert guard(name) + first in body and body.replace(first, "") == newest[name][1], name
            continue
        locks = name in ("stepup_consume", "admin_account_record")
        assert body.count(guard(name)) == locks and body.count(" held WHERE held.id = ") == 2 * locks, name
        # "now() + interval" is a challenge's longest life, no expiry
        assert not re.search(r"expires_at\s*(?:<=|>)\s*now\(\)(?! \+)", body), name
        old = body.replace(guard(name), "")
        first = "            PERFORM 1 FROM public.users held WHERE held.email = p_email::citext FOR SHARE;\n"
        assert body.count(first) == (name == "stepup_approve_credential")  # and before its passkey lock
        assert first not in body or body.index(first) < body.index("FOR UPDATE OF c2")
        old = old.replace(first, "")
        old = re.sub(r" *PERFORM 1 FROM public\.\w+ held WHERE held\.id = \S+ FOR SHARE;\n| *-- each lock is held[^\n]*\n"
                     r"| *IF g\.expires_at[^\n]*-- the locks may have waited\n", "", old)
        assert old.replace("clock_timestamp()", "now()") == newest[name][1], name


def test_9158_adds_one_entry_to_the_newest_text_of_both_lists():
    """Nothing else in either text changes, and the downgrade gives the newest texts back."""
    cfg = Config(str(DATABASE / "alembic.ini"))
    cfg.set_main_option("script_location", str(DATABASE / "migrations"))
    chain = list(ScriptDirectory.from_config(cfg).iterate_revisions("9158", "base"))[::-1]
    newest: dict[str, tuple[str, str]] = {}
    for revision in chain[:-1]:
        newest |= functions(rendered(revision, "upgrade"))
    up, down = (functions(rendered(chain[-1], way)) for way in ("upgrade", "downgrade"))
    assert set(up) == set(down) == {"payout_safeguards_missing", LIST}
    for name, (head, body) in up.items():
        assert down[name] == newest[name], f"{name}: an earlier migration has a newer text"
        assert head == newest[name][0] and body.count("'financial_recovery_lock'") == 1, name
        assert body.replace(", 'financial_recovery_lock']::text[]", "]::text[]") == newest[name][1] != body, name
