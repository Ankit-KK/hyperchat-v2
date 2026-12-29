"""After a restore, before the API starts: the operator holds every creator whose owner the restored database calls
verified (docs/kyc-rollout.md, "Limits": Didit results are not in the restore witness). Synthetic rows only; the
restored database is simply one that knows the approval and nothing newer."""

import os
import uuid

import psycopg
import pytest

from app.kyc.operator import main as operator_main
from tests.backup.test_restore_links import disposable, people
from tests.integration import db, fixture_db, make_streamer, requires_db
from tests.kyc.test_enforcement_db import (  # noqa: F401 (fixtures)
    A,
    activate,
    block,
    confirm,
    enf,
    events,
    grant,
    lift,
    operator,
    owner_user,
    refused,
    standard_creator,
    state,
    verify,
)
from tests.kyc.test_kyc_db import WF, kyc, unconfigure  # noqa: F401 (fixture)

pytestmark = requires_db


def hold(app, *more: str, detail: str = "restore test", database: tuple[str, str] | None = None) -> int:
    return operator(app, "hold-approved", "--operator", "ops-test", "--detail", detail, *more,
                    *(database or confirm()))


def approved_creator(name: str) -> tuple[str, str]:
    """(user id, id of their active creator)."""
    uid = owner_user(name)
    verify(uid)
    return uid, standard_creator(f"authtest-{name}", uid, status="active")


def restrictions(sid: str) -> list[tuple]:
    with db() as conn:
        return conn.execute("SELECT id::text, reason, note, created_by FROM public.kyc_restrictions WHERE "
                            "streamer_id = %s AND lifted_at IS NULL", (sid,)).fetchall()


def activation_block(sid: str) -> str | None:
    with db() as conn:
        return conn.execute("SELECT public.kyc_activation_block(%s)", (sid,)).fetchone()[0]


def lines(app) -> int:
    with open(app.witness.path, encoding="utf-8") as f:
        return len(f.readlines())


def test_every_creator_of_an_approved_owner_is_held_and_nobody_else(enf, capsys):
    graced = make_streamer("authtest-rh-grace", user_id=owner_user("rh-grace"))
    assert grant(enf, graced) == 0
    activate(enf)
    approved = owner_user("rh-approved")
    verify(approved)
    live = standard_creator("authtest-rh-live", approved, status="active")
    pending = standard_creator("authtest-rh-pending", approved)
    declined = standard_creator("authtest-rh-declined", owner_user("rh-declined"), status="active")
    assert (block(live), activation_block(pending)) == (None, None)  # a consistent witness
    capsys.readouterr()
    assert hold(enf) == 3  # done, but somebody on grace must be checked
    out = capsys.readouterr().out
    assert (block(live), activation_block(pending)) == ("restricted", "restricted") and refused(live)
    assert restrictions(live)[0][0] in out and restrictions(pending)[0][0] in out
    assert [line.split()[4] for line in out.splitlines() if line.startswith("NOT HELD")] == ["authtest-rh-grace"]
    assert block(declined) == "kyc_required" and restrictions(declined) == []
    assert block(graced) is None and events(graced) == ["grace_granted"]  # a grant is given once: never revoke it here
    _, reason, note, created_by = restrictions(live)[0]
    assert reason == "admin_hold" and "ops-test" in note and "restore test" in note and created_by is None
    assert enf.witness.seen()["generation"] == state()[1]  # recorded: a second restore cannot lose the holds unseen


def test_a_creator_on_grace_is_held_by_id_and_that_ends_the_grace(enf):
    graced = make_streamer("authtest-rh-byid", user_id=owner_user("rh-byid"))
    assert grant(enf, graced) == 0
    activate(enf)
    assert hold(enf) == 3 and block(graced) is None
    assert hold(enf, "--creator", graced, "--creator", graced) == 0  # named twice: held once
    assert block(graced) == "restricted" and "grace_revoked" in events(graced)
    (rid,) = [r[0] for r in restrictions(graced)]
    assert lift(enf, graced, rid) == 0 and block(graced) == "kyc_required"


def test_one_creator_that_cannot_be_held_undoes_all(enf):
    activate(enf)
    _, sid = approved_creator("rh-all")
    generation, recorded = state()[1], lines(enf)
    assert hold(enf, "--creator", str(uuid.uuid4())) == 2
    assert (restrictions(sid), state()[1], lines(enf)) == ([], generation, recorded)


@pytest.mark.parametrize("detail", ["", "   ", "x" * 490])
def test_a_note_that_is_empty_or_too_long_changes_nothing(enf, detail):
    activate(enf)
    _, sid = approved_creator("rh-note")
    generation = state()[1]
    assert hold(enf, detail=detail) == 2 and restrictions(sid) == [] and state()[1] == generation


def test_a_missing_witness_file_with_recorded_history_refuses(enf):
    activate(enf)
    _, sid = approved_creator("rh-nofile")
    os.remove(enf.witness.path)
    assert hold(enf) == 2 and restrictions(sid) == []


def test_a_missing_witness_file_without_history_refuses_and_is_not_created(enf):
    _, sid = approved_creator("rh-nohistory")
    os.remove(enf.witness.path)
    assert state() == ("draft", 0)
    assert hold(enf) == 2 and restrictions(sid) == [] and state() == ("draft", 0)
    assert not os.path.exists(enf.witness.path)  # made by root, the API could not read it


def test_identity_results_without_a_configuration_refuse(enf, capsys):
    activate(enf)
    _, sid = approved_creator("rh-noconfig")
    generation, recorded = state()[1], lines(enf)
    unconfigure()
    assert hold(enf) == 2 and "Didit configuration" in capsys.readouterr().err
    assert hold(enf, "--creator", sid) == 2
    assert (restrictions(sid), state()[1], lines(enf)) == ([], generation, recorded)


def test_without_configuration_and_results_there_is_nobody_to_hold(tmp_path, monkeypatch, capsys):
    witness = tmp_path / "kyc.witness"
    witness.touch()
    with disposable("head") as (name, dsn):  # the shared test database keeps the sessions of other tests
        with psycopg.connect(dsn, autocommit=True) as conn:
            user = people(conn)["user"]
            monkeypatch.setenv("HYPERCHAT_MIGRATION_DSN", dsn)
            monkeypatch.setenv("HYPERCHAT_KYC_WITNESS_PATH", str(witness))
            command = ["hold-approved", "--operator", "ops-test", "--detail", "t", "--confirm-database", name]
            assert operator_main(command) == 0
            out = capsys.readouterr().out
            assert "held " not in out and "NOT HELD" not in out
            conn.execute("INSERT INTO public.kyc_sessions (user_id, vendor_data, session_id, workflow_id, environment) "
                         "VALUES (%s, %s, gen_random_uuid(), %s, 'sandbox')", (user, user, WF))
            assert operator_main(command) == 2  # the first result makes the difference
            assert conn.execute("SELECT count(*) FROM public.kyc_restrictions").fetchone()[0] == 0


def test_an_administrators_restriction_with_the_same_words_is_not_a_hold(enf):
    activate(enf)
    _, sid = approved_creator("rh-words")
    r = enf.admin.post(f"{A}/creators/{sid}/kyc/restrictions", headers=enf.boss,
                       json={"reason": "admin_hold", "note": "Restore hold by ops-test: restore test"})
    assert r.status_code in (200, 201), r.text
    assert hold(enf) == 0 and sorted(row[3] is None for row in restrictions(sid)) == [False, True]


def test_after_the_hold_a_refresh_records_the_decline_and_the_lift_does_not_free_the_creator(kyc, enf):  # noqa: F811
    activate(enf)
    uid = owner_user("rh-declined-later")
    session = verify(uid)
    sid = standard_creator("authtest-rh-declined-later", uid, status="active")
    assert hold(enf) == 0
    kyc.fake.decisions[session] = {"session_id": session, "status": "Declined"}
    r = enf.admin.post(f"{A}/users/{uid}/kyc/refresh", headers=enf.boss)
    assert (r.status_code, r.json()["refresh"]) == (200, "applied"), r.text
    assert lift(enf, sid, restrictions(sid)[0][0]) == 0 and block(sid) == "kyc_required"


def test_a_second_run_adds_nothing_and_an_older_restriction_does_not_replace_the_hold(enf):
    activate(enf)
    uid = owner_user("rh-twice")
    verify(uid)
    sid = standard_creator("authtest-rh-twice", uid, status="active")
    with fixture_db() as conn:  # an older, unrelated restriction: lifting that one must not free the creator
        older = conn.execute("SELECT public.kyc_restrict_creator(%s, 'owner_dispute', NULL, NULL)::text",
                             (sid,)).fetchone()[0]
    with db() as conn:
        before = conn.execute("SELECT count(*) FROM public.kyc_restrictions").fetchone()[0]
    assert hold(enf, database=("--confirm-database", "another_database")) == 2
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.kyc_restrictions").fetchone()[0] == before
    assert hold(enf) == 0
    generation = state()[1]
    assert hold(enf) == 0 and state()[1] == generation
    (added,) = [r[0] for r in restrictions(sid) if r[0] != older]
    assert lift(enf, sid, older) == 0 and block(sid) == "restricted"
    assert lift(enf, sid, added, note="Didit checked") == 0 and block(sid) is None  # the way back: the existing lift


def test_a_restore_mismatch_does_not_stop_the_hold_and_the_hold_does_not_clear_the_mismatch(enf):
    activate(enf)
    uid = owner_user("rh-behind")
    verify(uid)
    sid = standard_creator("authtest-rh-behind", uid, status="active")
    enf.witness.record("active", state()[1] + 5, "0" * 64, action="lost_by_the_restore")
    recorded = lines(enf)
    code = hold(enf)
    assert block(sid) == "restricted" and code == 0
    assert lines(enf) == recorded  # a mismatch is never re-anchored by the hold
    rid = restrictions(sid)[0][0]
    assert lift(enf, sid, rid) == 2  # nothing is loosened before the acknowledgement
    assert operator(enf, "acknowledge-restore", "--operator", "ops-test", "--detail", "reconciled", *confirm()) == 0
    assert block(sid) == "restricted"  # the acknowledgement does not end the hold
    assert lift(enf, sid, rid, note="Didit checked") == 0 and block(sid) is None
