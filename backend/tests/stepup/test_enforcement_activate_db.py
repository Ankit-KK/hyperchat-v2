"""P4: the audited activation of administrator MFA enforcement (public.stepup_enforcement_activate, operator command
`enforcement-activate`). Requires the PostgreSQL test database, like the other DB tests in this package.

What must hold:
  * only the operator (hyperchat_owner, through the operator tool) can activate; no API role, PUBLIC, nor a SET ROLE
    from an API role can call it;
  * activation is refused by the database (and nothing is recorded, the state stays 'draft') while any active
    administrator has fewer than two active passkeys, or while no administrator is active;
  * with every active administrator holding two active passkeys, activation records one enforcement_changed event with
    the operator and the reason, and changes nothing else (passkeys, grants, assurance, audit history);
  * a second activation changes and records nothing; the reason is not inherited by a later change.
"""

import pytest

from tests.integration import DOMAIN, FIXTURE_ROLE, PG_HOST, db, fixture_db, requires_db, target
from tests.payments.test_ledger_db import ROLES, as_role
from tests.stepup.test_stepup_db import (  # noqa: F401  (verifier: the fixture)
    REFUSED,
    admin,
    approve,
    guards_off,
    register,
    verifier,
)

pytestmark = requires_db


def set_draft() -> None:
    with guards_off("stepup_enforcement") as conn:  # test-only: start every test from a known draft state
        conn.execute("UPDATE public.stepup_enforcement SET state = 'draft', changed_by = 'test', change_reason = NULL")


@pytest.fixture
def clean(verifier):  # noqa: F811
    """A draft state where the only active administrators are the ones the test creates."""
    set_draft()
    with guards_off("users") as conn:
        conn.execute("UPDATE public.users SET is_active = false WHERE role = 'admin'")
    try:
        yield verifier
    finally:
        with guards_off("users") as conn:
            conn.execute("UPDATE public.users SET is_active = true WHERE role = 'admin' AND email LIKE %s",
                         ("%" + DOMAIN,))
        set_draft()


def two_passkeys(v, name: str) -> None:
    uid, sid = admin(name)
    for _ in range(2):
        _, fp = register(v, uid, sid)
        assert approve(name + DOMAIN, fp) == "ok"


def one_passkey(v, name: str) -> None:
    uid, sid = admin(name)
    _, fp = register(v, uid, sid)
    assert approve(name + DOMAIN, fp) == "ok"


def state_and_events() -> tuple[str, int, tuple | None]:
    with fixture_db() as conn:
        state = conn.execute("SELECT state FROM public.stepup_enforcement").fetchone()[0]
        n = conn.execute("SELECT count(*) FROM public.stepup_events").fetchone()[0]
        last = conn.execute("SELECT operator, detail, db_role FROM public.stepup_events "
                            "WHERE event = 'enforcement_changed' ORDER BY id DESC LIMIT 1").fetchone()
    return state, n, last


def counts() -> tuple:
    with fixture_db() as conn:
        return conn.execute("SELECT (SELECT count(*) FROM public.webauthn_credentials), "
                            "(SELECT count(*) FROM public.session_assurance), "
                            "(SELECT count(*) FROM public.stepup_grants)").fetchone()


def activate_cli(monkeypatch, *argv) -> int:
    from app.stepup.operator import main
    name, port = target()
    monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", f"host={PG_HOST} port={port} dbname={name} user={FIXTURE_ROLE}")
    return main(["enforcement-activate", *argv])


def args(reason: str = "P4 test activation", operator: str = "op-p4") -> list[str]:
    return ["--reason", reason, "--operator", operator, "--confirm-database", target()[0]]


def test_refused_when_an_active_administrator_has_only_one_passkey(clean, monkeypatch, capsys):
    two_passkeys(clean, "p4-ok")
    one_passkey(clean, "p4-one")
    before, events_before = counts(), state_and_events()
    assert activate_cli(monkeypatch, *args()) == 2
    assert "two active passkeys" in capsys.readouterr().err  # refused by the database rule, not by something else
    state, events, _ = state_and_events()
    assert state == "draft" and events == events_before[1]  # refused: nothing recorded, still draft
    assert counts() == before


def test_refused_when_no_administrator_is_active(clean, monkeypatch):
    before = state_and_events()
    assert activate_cli(monkeypatch, *args()) == 2  # no administrator at all: the guard refuses
    assert state_and_events() == before


def test_activation_records_one_event_with_operator_and_reason_and_keeps_everything_else(clean, monkeypatch, capsys):
    two_passkeys(clean, "p4-a")
    two_passkeys(clean, "p4-b")
    before, (_, events_before, _) = counts(), state_and_events()
    assert activate_cli(monkeypatch, *args("two passkeys each, reviewed", "op-p4")) == 0
    state, events, (operator, detail, role) = state_and_events()
    assert state == "active" and events == events_before + 1
    assert (operator, detail, role) == ("op-p4", {"from": "draft", "to": "active", "reason": "two passkeys each, reviewed"},
                                        "hyperchat_owner")
    with fixture_db() as conn:  # the reason lives in the event only
        assert conn.execute("SELECT change_reason FROM public.stepup_enforcement").fetchone()[0] is None
    assert counts() == before
    assert "is now active" in capsys.readouterr().out


def test_a_second_activation_changes_and_records_nothing(clean, monkeypatch, capsys):
    two_passkeys(clean, "p4-c")
    assert activate_cli(monkeypatch, *args()) == 0
    before = state_and_events()
    assert activate_cli(monkeypatch, *args("again")) == 0
    assert "already active" in capsys.readouterr().out
    assert state_and_events() == before


@pytest.mark.parametrize("bad", [
    ["--reason", " ", "--operator", "op", "--confirm-database", "{db}"],
    ["--reason", "x", "--operator", "", "--confirm-database", "{db}"],
    ["--reason", "x", "--operator", "op", "--confirm-database", "not-this-database"],
    ["--reason", "x" * 501, "--operator", "op", "--confirm-database", "{db}"],
])
def test_bad_arguments_and_the_wrong_database_change_nothing(clean, monkeypatch, bad):
    two_passkeys(clean, "p4-d")
    before = state_and_events()
    assert activate_cli(monkeypatch, *[a.replace("{db}", target()[0]) for a in bad]) == 2
    assert state_and_events() == before and before[0] == "draft"


def test_every_argument_is_required(monkeypatch):
    with pytest.raises(SystemExit):
        activate_cli(monkeypatch, "--reason", "x", "--confirm-database", target()[0])


@pytest.mark.parametrize("role", [r for r in (*ROLES, "hyperchat_migrator") if r != "public"])
def test_no_api_role_can_activate_enforcement(clean, role):
    """0088's full runtime list (0087's ledger poster included) and the migrator, each acting as itself."""
    two_passkeys(clean, "p4-e")  # even when the database would otherwise accept it
    with as_role(role) as conn:
        with pytest.raises(REFUSED):
            conn.execute("SELECT public.stepup_enforcement_activate('x', 'y')")
        if role != "hyperchat_readonly":
            with pytest.raises(REFUSED):
                conn.execute("UPDATE public.stepup_enforcement SET state = 'active', changed_by = 'x'")
    assert state_and_events()[0] == "draft"


def test_the_activation_function_is_owner_only_even_through_set_role(clean):
    with db("hyperchat_app") as conn:
        for target_role in ("hyperchat_owner", "hyperchat_migrator"):
            with pytest.raises(REFUSED):
                conn.execute(f"SET ROLE {target_role}")


FN = "public.stepup_enforcement_activate(text, text)"


def test_only_the_owner_can_execute_the_activation_function_a_catalog_sweep():
    """A sweep over every hyperchat role in the cluster (superusers aside) and PUBLIC, not a list, so a role 0095's list
    missed (or one added later) is caught too: EXECUTE is the owner's alone, the ledger poster included in the refusal."""
    with fixture_db() as conn:
        roles = [r[0] for r in conn.execute(
            "SELECT rolname::text FROM pg_catalog.pg_roles WHERE rolname LIKE 'hyperchat%%' AND NOT rolsuper ORDER BY 1")]
        assert {"hyperchat_owner", "hyperchat_ledger_poster", "hyperchat_stepup", "hyperchat_app"} <= set(roles)
        assert set(ROLES) - {"public"} <= set(roles)
        executes = {r for r in (*roles, "public") if conn.execute(
            "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (r, FN)).fetchone()[0]}
        owner, = conn.execute("SELECT pg_get_userbyid(proowner) FROM pg_proc WHERE oid = %s::regprocedure",
                              (FN,)).fetchone()
    assert executes == {"hyperchat_owner"} and owner == "hyperchat_owner", executes


def test_the_activation_function_is_an_invoker_with_the_standard_search_path():
    with fixture_db() as conn:
        definer, config = conn.execute("SELECT prosecdef, proconfig FROM pg_proc WHERE oid = %s::regprocedure",
                                       (FN,)).fetchone()
    assert definer is False and config == ["search_path=pg_catalog, pg_temp"]
