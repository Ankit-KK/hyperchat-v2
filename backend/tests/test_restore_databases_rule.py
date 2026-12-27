"""deploy/tools/restore_databases.py: which database the services may open after a stop. The rule is plain Python and runs
everywhere; that the question gets PostgreSQL's real answer is tried on databases made here."""

import contextlib
import hashlib
import importlib.util
import json
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

from tests.backup.helpers import REPO
from tests.integration import PG_HOST, requires_db, target

TOOL = REPO / "deploy/tools/restore_databases.py"
spec = importlib.util.spec_from_file_location("restore_databases", TOOL)
rule = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rule)
OLD, NEW, SECOND = 16400, 16500, 16600


LIVE_NAME = "hyperchat_dev"
TABLES = [f"public.{t}" for t in json.loads(rule.TABLES.read_text(encoding="utf-8"))["tables"]]


def said(*numbers) -> str:
    """alembic_version as PostgreSQL prints it."""
    rows = "".join(f"<row>\n  <version_num>{n}</version_num>\n</row>\n\n" for n in numbers)
    return f'<table xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\n\n{rows}</table>\n'


def started(*times) -> str:
    """email_delivery_state.start_at as PostgreSQL prints it."""
    return said(*times).replace("version_num", "start_at")


BACKUP, ANEW = "1766700000.123456", "1766800000.654321"  # when the stored emails were started


def db(name, oid, *, closed=False, belongs=True, connected=(), lost=(), tables=None, rows=("users",), sessions=None, read=True, at=140,
       emails=None):
    """One database and what is in it: by default one in use, with every table. The stored emails are started anew before a
    start, so by default only an open one with the environment's name shows the later time."""
    emails = emails or (started(ANEW if name == "live" and not closed else BACKUP) if at >= 112 else None)
    tables = [t for t in TABLES if t.removeprefix("public.") not in lost] if tables is None else tables
    return {"name": LIVE_NAME if name == "live" else name, "oid": oid, "belongs": belongs, "closed": closed, "connected": list(connected),
            "in": {"oid": oid, "tables": tables, "sessions": (sessions or oid + 1) if "public.sessions" in tables else None,
                   "rows": list(rows), "version": said(f"{at:04}"), "emails": emails} if read else None}


def seen(*databases, server="7"):
    return {"server": server, "databases": [{k: v for k, v in d.items() if k != "in"} for d in databases],
            "inside": {d["oid"]: d["in"] for d in databases if d["in"]}}


def plus(answer, *databases):
    more = seen(*databases)
    return {**answer, "databases": answer["databases"] + more["databases"], "inside": {**answer["inside"], **more["inside"]}}


APP = "hyperchat_app"
RUNNING = seen(db("live", OLD, connected=[APP]))
LIVE = seen(db("live", OLD))
CLOSED = seen(db("live", OLD, closed=True))
SWITCHED = seen(db("before", OLD, closed=True), db("live", NEW))


def stopped(answer=RUNNING, *, first=True, name=LIVE_NAME, api="active"):
    return rule.stopped(answer, first, name, APP, api)


def finished(begun, answer, name="new", backup_set="set"):
    return rule.finish(rule.made(begun, answer, name), answer, name, backup_set, "ab")


def restored(record=None):
    return finished(rule.begin(record or stopped(), CLOSED, "new"), seen(db("live", OLD, closed=True), db("new", NEW)))


def facts(oid, *lost):
    """What the record says about a database of `db`."""
    return {"server": "7", "oid": oid, "sessions": oid + 1, "version": 140, "tables": sorted(t for t in TABLES if t.removeprefix("public.") not in lost)}


def right(record, answer, oid, names=(LIVE_NAME,)):
    return rule.right(record, answer, "dev", oid, list(names)).split()[0].strip(",")


def refuses(record, answer, oid, *names, why):
    with pytest.raises(rule.No, match=why):
        right(record, answer, oid, [LIVE_NAME if n == "live" else n for n in names or ["live"]])


def test_a_restored_database_is_accepted_after_the_switch_and_the_one_in_use_without_a_restore():
    assert right(restored(), SWITCHED, NEW, [LIVE_NAME] * 2) == "restored"
    assert right(stopped(), LIVE, OLD) == "original"


def test_the_old_database_is_refused_after_a_restore_whichever_number_is_typed():
    for answer in (LIVE, seen(db("live", OLD), db("new", NEW, closed=True)), seen(db("live", OLD), db("new", NEW))):
        for typed in (OLD, NEW):  # opened again, the switch forgotten
            with pytest.raises(rule.No):
                right(restored(), answer, typed)
    refuses(restored(), LIVE, OLD, why="right database is 16500, not 16400")


def test_the_switch_was_forgotten():
    refuses(restored(), seen(db("live", OLD, closed=True), db("new", NEW)), NEW, why="settings name hyperchat_dev")


def test_a_second_database_that_the_restore_did_not_make_is_refused():
    both = seen(db("before", OLD, closed=True), db("live", SECOND), db("new", NEW, closed=True))
    refuses(restored(), both, SECOND, why="right database is 16500")
    refuses(restored(), plus(SWITCHED, db("x", SECOND, closed=True)), NEW, why="x .16600. is new since the stop")
    # restored by hand, and then the old one started, or the new one
    record, by_hand = stopped(), seen(db("live", OLD), db("new", NEW))
    refuses(record, by_hand, OLD, why="new .16500. is new since the stop")
    refuses(record, by_hand, NEW, "new", why="right database is 16400")


def test_after_a_restore_every_other_database_must_be_closed_and_unused():
    record = restored()
    refuses(record, seen(db("before", OLD), db("live", NEW)), NEW, why="before .16400. is still open")
    refuses(record, seen(db("before", OLD, closed=True, connected=["hyperchat_app"]), db("live", NEW)), NEW, why="in use")
    assert right(record, plus(SWITCHED, db("other", 17000, belongs=False)), NEW) == "restored"
    # without a restore, one that was there at the stop is in nobody's way
    two = seen(db("live", OLD), db("legacy", 16390))
    assert right(stopped(seen(db("live", OLD, connected=[APP]), db("legacy", 16390))), two, OLD) == "original"


def test_one_service_with_another_database_is_enough_to_refuse():
    refuses(restored(), SWITCHED, NEW, "live", "before", "live", why="settings name before, hyperchat_dev")
    with pytest.raises(rule.No):
        right(restored(), SWITCHED, NEW, [])


@pytest.mark.parametrize("answer", [seen(), seen(db("live", NEW, closed=True)), seen(db("live", NEW, belongs=False))])
def test_a_missing_closed_or_foreign_database_is_refused(answer):
    refuses(restored(), answer, NEW, why="missing, closed or not")


def test_an_unfinished_restore_leaves_no_right_database():
    record = rule.begin(stopped(), CLOSED, "new")
    both = seen(db("live", OLD), db("new", NEW))
    for begun in (record, rule.made(record, both, "new")):
        for oid in (OLD, NEW):
            refuses(begun, both, oid, why="was not finished")


def test_a_restore_begins_only_beside_closed_databases_and_makes_a_new_one():
    record = stopped()
    for answer, why in ((LIVE, "still open"), (seen(db("live", OLD, closed=True, connected=["hyperchat_worker"])), "in use"),
                        (seen(db("live", OLD, closed=True), db("new", 17000, belongs=False)), "exists already")):
        with pytest.raises(rule.No, match=why):
            rule.begin(record, answer, "new")
    begun = rule.begin(record, CLOSED, "new")
    for answer in (CLOSED, seen(db("new", OLD)), seen(db("new", NEW), server="8")):
        with pytest.raises(rule.No, match="not the database that this restore made"):
            rule.made(begun, answer, "new")
    with pytest.raises(rule.No):  # finished twice, or never begun
        rule.finish(restored(), seen(db("new", SECOND)), "new", "set", "ab")
    with pytest.raises(rule.No):
        rule.finish(record, seen(db("new", NEW)), "new", "set", "ab")
    now = rule.made(begun, seen(db("new", NEW, tables=[])), "new")
    for answer in (seen(db("new", SECOND)), seen(db("new", NEW, tables=[])), seen(db("new", NEW, read=False)),
                   *(seen(db("new", NEW, lost=[t])) for t in NEEDED)):
        with pytest.raises(rule.No):  # another one has the name now; nothing was restored; no answer; not all of it
            rule.finish(now, answer, "new", "set", "ab")


@pytest.mark.parametrize("was_open", [True, False])
def test_after_a_second_restore_only_the_last_one_is_right(was_open):
    first = rule.opened(restored()) if was_open else restored()
    closed = seen(db("before", OLD, closed=True), db("live", NEW, closed=True))
    record = rule.begin(first, closed, "newer")
    assert record["original"] == (facts(NEW) if was_open else {**facts(OLD), "emails": ANEW})  # an opened one is not asked again
    record = finished(record, plus(closed, db("newer", SECOND)), "newer")
    now = seen(db("before", OLD, closed=True), db("before2", NEW, closed=True), db("live", SECOND))
    assert right(record, now, SECOND) == "restored"
    refuses(record, now, NEW, why="right database is 16600")


def test_another_server_is_never_the_right_one():
    refuses(restored(), {**SWITCHED, "server": "8"}, NEW, why="another PostgreSQL server")
    # the damaged server was replaced by a new, empty one
    record = rule.begin(stopped(), seen(server="8"), LIVE_NAME)
    new = seen(db("live", OLD), server="8")  # numbers start again: the same as the old one's
    old = seen(db("live", OLD, emails=started(BACKUP)), server="8")
    assert right(finished(record, old, LIVE_NAME), new, OLD) == "restored"


def test_a_list_that_was_not_written_at_the_first_stop():
    """A host that was stopped by an older version, or PostgreSQL did not answer then: a restore is possible, but one of
    several databases is never called the one in use."""
    for answer in (RUNNING, LIVE, seen(db("live", OLD), db("new", NEW))):  # even if there is only one, or the API runs again
        late = stopped(answer, first=False)
        for typed in (OLD, NEW):
            refuses(late, answer, typed, why="NOT KNOWN which database is in use .this was not written down at the first stop")
    old = seen(db("before", OLD, closed=True), db("new", NEW, closed=True))
    record = finished(rule.begin(late, old, "newer"), plus(old, db("newer", SECOND)), "newer")
    assert right(record, plus(old, db("live", SECOND)), SECOND) == "restored"


EMPTY, HALF = {"rows": []}, {"tables": []}
ROWS = ("users", "streamers", "donations", "payment_webhook_events")  # written out: the rule's own list must not decide what is tried
NEEDED = ("alembic_version", "sessions", *ROWS)
STOPS = {  # what is there; what the API does; which state is written, and why
    "in use": (RUNNING, "active", "known", "hyperchat_dev .16400."),
    "a test database beside it": (seen(db("live", OLD, connected=[APP]), db("x", NEW)), "active", "known", "hyperchat_dev"),
    "an older release's tables": (seen(db("live", OLD, connected=[APP], lost=["email_deliveries"])), "active", "known", "hyperchat_dev"),
    "installed, nobody yet, the API runs": (seen(db("live", OLD, connected=[APP], **EMPTY)), "active", "known", "hyperchat_dev"),
    "the API is connected to another one": (seen(db("live", OLD), db("x", NEW, connected=[APP])), "active", "unknown", "connected to x .16500., and its settings name hyperchat_dev"),
    "to two": (seen(db("live", OLD, connected=[APP]), db("x", NEW, connected=[APP])), "active", "unknown", "connected to hyperchat_dev .16400., x"),
    "to none": (LIVE, "active", "unknown", "connected to no database"),
    "only the worker is": (seen(db("live", OLD, connected=["hyperchat_worker"])), "active", "unknown", "connected to no database"),
    "the API does not run": (RUNNING, "inactive", "unknown", "the API is inactive"),
    "in use, and damaged": (seen(db("live", OLD, connected=[APP], lost=["alembic_version"])), "active", "unknown", "perhaps damaged"),
    "in use, cannot be read": (seen(db("live", OLD, connected=[APP], read=False)), "active", "unknown", "cannot be read"),
    "no version, but donations": (seen(db("live", OLD, lost=["alembic_version"], rows=["donations"])), "failed", "unknown", "not alembic_version: perhaps damaged, so it is not called empty"),
    "no users, but donations": (seen(db("live", OLD, lost=["users"], rows=["donations"])), "failed", "unknown", "not users: perhaps damaged"),
    "no version, no rows left": (seen(db("live", OLD, lost=["alembic_version"], **EMPTY)), "failed", "unknown", "perhaps damaged"),
    "one table left": (seen(db("live", OLD, tables=["public.other"], rows=[])), "failed", "unknown", "perhaps damaged"),
    "a table in another place": (seen(db("live", OLD, tables=["old.donations"], rows=[])), "failed", "unknown", "perhaps damaged"),
    "another table is gone": (seen(db("live", OLD, lost=["ledger_entries"], **EMPTY)), "failed", "unknown", "not every table of this release"),
    **{f"only {t}": (seen(db("live", OLD, rows=[t])), "failed", "unknown", "the API is failed") for t in ROWS},
    **{f"no {t}": (seen(db("live", OLD, lost=[t], rows=[x for x in ROWS if x != t])), "failed", "unknown", f"not {t}: perhaps damaged") for t in NEEDED},
    "no answer from it": (seen(db("live", OLD, read=False)), "inactive", "unknown", "cannot be read, so it is not called empty"),
    "one empty, one in use": (seen(db("live", OLD, **EMPTY), db("x", NEW)), "inactive", "unknown", "the API is inactive"),
    "a new server": (seen(), "inactive", "new", "no database"),
    "a new server with an empty database": (seen(db("live", OLD, **HALF)), "inactive", "new", "no database"),
    "a new server, only the tables": (seen(db("live", OLD, **EMPTY)), "inactive", "new", "no database"),
    "another application's": (seen(db("other", 17000, belongs=False)), "inactive", "new", "no database"),
}


@pytest.mark.parametrize("case", STOPS)
def test_what_a_stop_writes_down(case):
    answer, api, state, why = STOPS[case]
    record = stopped(answer, api=api)
    assert record["state"] == state and re.search(why, record["why"]), record
    known = {**facts(OLD, *(["email_deliveries"] if case.startswith("an older") else [])), "emails": ANEW}
    assert record["original"] == (known if state == "known" else None)
    if state != "known":
        for d in answer["databases"]:
            with pytest.raises(rule.No, match="only `restore`" if state == "new" else "NOT KNOWN"):
                right(record, answer, d["oid"], [d["name"]])


def test_a_name_that_is_taken_and_when_the_advice_is_to_drop_it():
    record = stopped(seen(), api="inactive")
    for taken, advice in ((db("live", OLD, closed=True, **HALF), True), (db("live", OLD, closed=True, **EMPTY), True),
                          (db("live", OLD, closed=True), False), (db("live", OLD, closed=True, lost=["users"], **EMPTY), False),
                          (db("live", OLD, closed=True, read=False), False), (db("live", OLD, belongs=False, **HALF), False),
                          *((db("live", OLD, closed=True, rows=[t]), False) for t in ROWS)):
        with pytest.raises(rule.No, match="exists already") as why:
            rule.begin(record, seen(taken), LIVE_NAME)
        assert ("drop it" in str(why.value)) == advice, taken


def test_tables_that_were_made_anew_are_noticed():
    """pg_restore --clean by hand: into the one in use, into the restored one before `start`, into the one from before."""
    anew = seen(db("live", OLD, sessions=99))
    refuses(stopped(), anew, OLD, why="made anew")
    refuses(stopped(), seen(db("live", OLD, lost=["sessions"])), OLD, why="made anew")
    refuses(stopped(), seen(db("live", OLD, read=False)), OLD, why="cannot be read")
    refuses(restored(), seen(db("before", OLD, closed=True), db("live", NEW, sessions=99)), NEW, why="made anew")
    closed = seen(db("before", OLD, closed=True), db("live", NEW, closed=True))
    back = rule.give_up(rule.begin(rule.opened(restored()), closed, "newer"), closed)
    assert right(back, SWITCHED, NEW) == "original"
    refuses(back, seen(db("before", OLD, closed=True), db("live", NEW, sessions=99)), NEW, why="made anew")


OTHERS = ("donation_reversals", "ledger_entries")  # not among the few that the rule always wants


@pytest.mark.parametrize("gone", [*NEEDED[2:], "alembic_version", *OTHERS])
def test_a_database_that_lost_a_table_is_refused_with_its_sessions_unchanged(gone):
    """In use, restored, chosen by a person, and the restored one that a second restore was given up for."""
    why = f"has tables, but not {gone}:" if gone in NEEDED else f"has lost tables since this was written down: public.{gone}[.] Only"
    refuses(stopped(), seen(db("live", OLD, lost=[gone])), OLD, why=why)
    before = db("before", OLD, closed=True)
    refuses(restored(), seen(before, db("live", NEW, lost=[gone])), NEW, why=why)
    chosen = rule.original(stopped(LIVE, first=False), CLOSED, OLD)
    assert right(chosen, LIVE, OLD) == "chosen"
    refuses(chosen, seen(db("live", OLD, lost=[gone])), OLD, why=why)
    closed = seen(before, db("live", NEW, closed=True))
    back = rule.give_up(rule.begin(rule.opened(restored()), closed, "newer"), closed)
    refuses(back, seen(before, db("live", NEW, lost=[gone])), NEW, why=why)


def in_use(at, *lost, **how):
    """The database in use after this migration. At 96 the tables of OTHERS were not made yet."""
    return seen(db("live", OLD, connected=[APP], at=at, lost=[*lost, *(OTHERS if at < 120 else ())], **how))


def again(record, answer):
    """A complete start, and the next first stop."""
    return rule.stopped(answer, True, LIVE_NAME, APP, "active", rule.lists(json.loads(json.dumps(record))))


@pytest.mark.parametrize("between", [0, 1, 3])
def test_after_a_downgrade_the_list_of_the_stop_at_that_version_counts(between):
    record = again(stopped(in_use(96)), in_use(140))
    for _ in range(between):
        record = again(record, in_use(140))
    assert [x["version"] for x in rule.lists(record)] == [96, 140]
    assert rule.right(record, in_use(96), "dev", OLD, [LIVE_NAME]) == "original, no restore"
    refuses(record, in_use(96, "email_deliveries"), OLD, why="lost tables since this was written down: public.email_deliveries[.]")
    for at in (140, 141):  # not lower: the full list
        refuses(record, in_use(at, *OTHERS), OLD, why="lost tables since .*public.donation_reversals, public.ledger_entries[.]")


def test_after_a_downgrade_the_highest_list_that_is_not_above_it_counts():
    record = again(again(stopped(in_use(96)), in_use(120)), in_use(140))
    assert right(record, in_use(110), OLD) == "original"  # the tables of 120 are gone again
    refuses(record, in_use(110, "email_deliveries"), OLD, why="public.email_deliveries[.]")
    for at in (120, 130):
        refuses(record, in_use(at, OTHERS[1]), OLD, why=f"public.{OTHERS[1]}[.]")
    # two stops at one version: the later list
    record = again(again(stopped(in_use(96)), in_use(96, "email_deliveries")), in_use(140))
    assert right(record, in_use(96, "email_deliveries"), OLD) == "original"


def test_a_downgrade_without_an_earlier_list_is_said_and_the_few_tables_are_wanted():
    for record in (stopped(in_use(140)), again(stopped(in_use(120)), in_use(140))):  # none at all; only a later one
        said = rule.right(record, in_use(96), "dev", OLD, [LIVE_NAME])
        assert said.startswith("original, no restore. NOTE: after a downgrade to 0096") and "\n" not in said
        assert "Compare the protected objects before anybody is let in" in said and all(t in said for t in NEEDED)
        for gone in NEEDED[2:]:
            refuses(record, in_use(96, gone), OLD, why=f"not {gone}:")


def test_the_numbers_of_the_migrations_rise_along_their_chain():
    """The rule takes a lower number for an older state, so a migration that runs later needs a higher number."""
    files = list((REPO / "database/migrations/versions").glob("*.py"))
    form = re.compile(r'^revision = "([0-9]{4})"\ndown_revision = (?:"([0-9]{4})"|None)$', re.M)
    steps = [form.findall(f.read_text(encoding="utf-8")) for f in files]
    assert len(files) > 100 and all(len(s) == 1 for s in steps)
    assert [f"{n} runs after {before}" for ((n, before),) in steps if before >= n] == []


@pytest.mark.parametrize("version", [said(), said("0096", "0140"), said("0096", "0096"), said("x"), said("0096x"), said(""), said("-1"), said(" 96"),
                                     said("0096").replace("version_num", "id"), "0096", "", None])
def test_a_version_that_cannot_be_read_never_leads_to_a_shorter_list(version):
    record = again(stopped(in_use(96)), in_use(140))
    answer = in_use(96)
    answer["inside"][OLD]["version"] = version
    refuses(record, answer, OLD, why="lost tables since .*public.ledger_entries[.]")
    full = in_use(140)
    full["inside"][OLD]["version"] = version
    assert right(record, full, OLD) == "original"
    # not readable at the stop: the same
    record = stopped(full)
    assert record["original"]["version"] is None and rule.lists(record) == []
    refuses(record, in_use(96), OLD, why="lost tables since")


def test_a_list_of_another_database_is_not_used():
    first = stopped(in_use(96))
    for change in ({"oid": SECOND}, {"sessions": 99}, {"server": "8"}):
        other = {**first, "original": {**first["original"], **change}}
        for record in (again(other, in_use(140)), {**stopped(in_use(140)), "lists": rule.lists(other)}):
            assert "NOTE: after a downgrade" in rule.right(record, in_use(96, "email_deliveries"), "dev", OLD, [LIVE_NAME]), change
    # made anew, or from another server: not even taken over
    for answer in (in_use(140, sessions=99), {**in_use(140), "server": "8"}):
        assert again(first, answer)["lists"] == [] and again(first, in_use(140))["lists"] == rule.lists(first)
    # but one of a database that did not answer is kept
    assert again(first, seen(db("live", OLD, connected=[APP], read=False)))["lists"] == rule.lists(first)


def test_the_list_from_the_end_of_a_restore_and_of_a_chosen_database_count_too():
    def new(at, *lost):
        return seen(db("before", OLD, closed=True), db("live", NEW, connected=[APP], at=at, lost=[*lost, *(OTHERS if at < 120 else ())]))
    begun = rule.begin(stopped(), CLOSED, "new")
    done = rule.opened(finished(begun, seen(db("live", OLD, closed=True), db("new", NEW, at=96, lost=OTHERS))))
    assert right(done, new(96), NEW) == "restored"
    record = again(done, new(140))
    assert right(record, new(96), NEW) == "original"
    refuses(record, new(96, "email_deliveries"), NEW, why="public.email_deliveries[.]")
    # what was in use before a second restore keeps its number
    closed = seen(db("before", OLD, closed=True), db("live", NEW, closed=True, at=96, lost=OTHERS))
    assert rule.begin(done, closed, "newer")["original"]["version"] == 96
    # an unfinished restore has no list
    assert [x["oid"] for x in rule.lists(begun)] == [OLD]
    late = seen(db("live", OLD, closed=True, at=96, lost=OTHERS))
    chosen = rule.original(stopped(in_use(96), first=False), late, OLD)
    record = again(chosen, in_use(140))
    refuses(record, in_use(96, "email_deliveries"), OLD, why="public.email_deliveries[.]")


def test_tables_may_be_added_and_one_that_was_missing_before_is_not_asked_for():
    more = [*TABLES, "public.of_the_next_release"]
    assert right(stopped(), seen(db("live", OLD, tables=more)), OLD) == "original"
    older = seen(db("live", OLD, connected=[APP], lost=OTHERS))
    assert right(stopped(older), seen(db("live", OLD, lost=OTHERS)), OLD) == "original"
    assert right(stopped(older), LIVE, OLD) == "original"
    refuses(stopped(older), seen(db("live", OLD, lost=["donations", *OTHERS])), OLD, why="not donations")
    with pytest.raises(KeyError):  # a record without the list is not taken for one with nothing to compare
        right({**stopped(), "original": {k: v for k, v in facts(OLD).items() if k != "tables"}}, LIVE, OLD)


def test_the_right_database_must_have_the_environments_name():
    """The name changed in all settings, not on the database: the nightly backup would not find it."""
    refuses(restored(), seen(db("live", OLD, closed=True), db("new", NEW)), NEW, "new", why="must have the name hyperchat_dev")
    with pytest.raises(rule.No, match="must have the name hyperchat:"):
        rule.right(restored(), SWITCHED, "prod", NEW, [LIVE_NAME])
    from app.backup.sets import ENV_DATABASE
    assert rule.NAME == ENV_DATABASE


def test_giving_up_leads_back_only_while_the_restored_one_was_never_opened():
    both = seen(db("live", OLD, closed=True), db("new", NEW, closed=True))
    record = restored()
    begun = rule.begin(stopped(), CLOSED, "new")  # interrupted right after the database was made
    for r in (record, begun, rule.made(begun, both, "new")):
        back = rule.give_up(r, both)
        assert right(back, seen(db("live", OLD), db("new", NEW, closed=True)), OLD) == "original"
        refuses(back, seen(db("live", OLD), db("new", NEW)), OLD, why="new .16500. is still open")  # it stays closed
        with pytest.raises(rule.No, match="no restore has begun"):
            rule.give_up(back, both)
        with pytest.raises(rule.No, match="new .16500. is still open or in use"):
            rule.give_up(r, seen(db("live", OLD, closed=True), db("new", NEW)))
    was_open = rule.opened(record)
    assert rule.opened(was_open) == was_open  # the first time counts
    with pytest.raises(rule.No, match="have opened new .16500. since 20"):
        rule.give_up(was_open, both)
    for state in (stopped(first=False), stopped(seen(db("live", OLD, **HALF)), api="inactive")):
        with pytest.raises(rule.No, match="nothing to go back to"):
            rule.give_up(restored(state), both)
    with pytest.raises(rule.No, match="another PostgreSQL server"):
        rule.give_up(record, {**both, "server": "8"})


NOT_ANEW = "were not started anew since the restore[.] Run: sudo -u postgres psql .* -d .hyperchat_dev. .*SELECT public.email_delivery_restart"


def switched(**live):
    return seen(db("before", OLD, closed=True), db("live", NEW, **live))


def test_after_a_restore_the_stored_emails_must_have_been_started_anew():
    record = restored()
    assert record["restore"]["emails"] == BACKUP
    refuses(record, switched(emails=started(BACKUP)), NEW, why=NOT_ANEW)
    assert right(record, switched(), NEW) == "restored"
    # opened, and stopped again before the start was complete: the same record, and it is not asked again
    assert right(rule.opened(record), switched(), NEW) == "restored"
    # started, and a new stop: no restore since then, so what waits may go on waiting
    later = again(record, switched(connected=[APP]))
    assert right(later, switched(), NEW) == "original"
    # another restore after that: asked again
    closed = seen(db("before", OLD, closed=True), db("live", NEW, closed=True))
    second = finished(rule.begin(later, closed, "newer"), plus(closed, db("newer", SECOND)), "newer")
    gone = db("before", OLD, closed=True), db("before2", NEW, closed=True)
    refuses(second, seen(*gone, db("live", SECOND, emails=started(BACKUP))), SECOND, why=NOT_ANEW)
    assert right(second, seen(*gone, db("live", SECOND)), SECOND) == "restored"


def test_a_database_that_was_never_restored_is_not_asked_for_its_emails():
    same = seen(db("live", OLD, emails=started(ANEW)))
    assert right(stopped(), same, OLD) == "original"
    # nor after the restore was given up, whether the services had opened an earlier one or none
    both = seen(db("live", OLD, closed=True), db("new", NEW, closed=True))
    assert right(rule.give_up(restored(), both), plus(same, db("new", NEW, closed=True)), OLD) == "original"
    closed = seen(db("before", OLD, closed=True), db("live", NEW, closed=True))
    back = rule.give_up(rule.begin(rule.opened(restored()), closed, "newer"), closed)
    assert right(back, switched(emails=started(BACKUP)), NEW) == "original"


def test_a_chosen_database_needs_its_emails_started_anew_after_the_choice():
    chosen = rule.original(stopped(LIVE, first=False), CLOSED, OLD)
    as_chosen = seen(db("live", OLD, emails=started(BACKUP)))
    refuses(chosen, as_chosen, OLD, why="since this database was chosen .if it was done before that, do it once more.. Run: sudo")
    assert right(chosen, LIVE, OLD) == "chosen"
    both = seen(db("live", OLD, closed=True), db("new", NEW, closed=True))
    # the old one again after the restored one was opened
    old_again = rule.original(rule.opened(restored()), both, OLD)
    refuses(old_again, plus(as_chosen, db("new", NEW, closed=True)), OLD, why="since this database was chosen")
    # and it still does when a restore after the choice is given up
    back = rule.give_up(finished(rule.begin(chosen, CLOSED, "new"), both), both)
    refuses(back, plus(as_chosen, db("new", NEW, closed=True)), OLD, why="since this database was chosen")


@pytest.mark.parametrize("at, now, accepted", [
    (96, 96, True), (96, 111, True),  # there are no stored emails yet
    (96, 140, True), (111, 112, True),  # migrated since: the table is new
    (112, 140, False), (112, 112, False),
])
def test_a_set_from_before_the_stored_emails_is_not_asked(at, now, accepted):
    lost = OTHERS if at < 120 else ()
    begun = rule.begin(stopped(), CLOSED, "new")
    record = finished(begun, seen(db("live", OLD, closed=True), db("new", NEW, at=at, lost=lost)))
    answer = switched(at=now, lost=lost, emails=started(BACKUP) if now >= 112 else None)
    if accepted:
        assert right(record, answer, NEW) == "restored"
    else:
        refuses(record, answer, NEW, why=NOT_ANEW)


@pytest.mark.parametrize("emails", ["", started(), started(BACKUP, ANEW), started("infinity"), started("x"), "<table></table>"])
def test_emails_that_cannot_be_read_are_refused(emails):
    record = restored()
    for at in ({}, {"at": "x"}):  # and with a migration number that cannot be read
        answer = switched()
        answer["inside"][NEW] = {**answer["inside"][NEW], "emails": emails, **({"version": said("x")} if at else {})}
        refuses(record, answer, NEW, why="is missing or cannot be read[.] Tell the owner")
        answer["inside"][NEW]["emails"] = None  # no such table
        refuses(record, answer, NEW, why="is missing or cannot be read[.] Tell the owner")


@pytest.mark.parametrize("version", [112, 140, None])
def test_a_record_without_the_emails_of_the_restore_is_refused(version):
    """Written by an older version of the script, or they could not be read then."""
    record = restored()
    for known in ({"emails": None}, {}):
        restore = {**{k: v for k, v in record["restore"].items() if k != "emails"}, "version": version, **known}
        refuses({**record, "restore": restore}, SWITCHED, NEW, why="the record does not say how the stored emails .* Only `restore` leads on")


def test_a_person_may_name_the_database_only_when_nothing_else_knows_it():
    late = stopped(seen(db("live", OLD), db("x", SECOND)), first=False)
    closed = seen(db("live", OLD, closed=True), db("x", SECOND, closed=True))

    def no(record, answer, oid, why):
        with pytest.raises(rule.No, match=why):
            rule.original(record, answer, oid)
    chosen = rule.original(late, closed, OLD)
    open_again = seen(db("live", OLD), db("x", SECOND, closed=True))
    assert right(chosen, open_again, OLD) == "chosen"
    refuses(chosen, seen(db("live", OLD), db("x", SECOND)), OLD, why="x .16600. is still open")
    refuses(chosen, open_again, SECOND, why="right database is 16400")
    assert rule.original(chosen, closed, SECOND)["original"]["oid"] == SECOND  # another approval, another number
    no(late, closed, NEW, "not in the list")
    no(late, plus(closed, db("new", NEW, closed=True)), NEW, "not in the list")
    no(late, {**closed, "server": "8"}, OLD, "not in the list")
    no(late, seen(db("live", OLD), db("x", SECOND)), OLD, "x .16600. is still open")
    no(late, seen(db("x", SECOND, closed=True)), OLD, "missing")
    for t in ROWS:  # content in one of them is enough
        assert rule.original(late, seen(db("live", OLD, closed=True, rows=[t]), db("x", SECOND, closed=True)), OLD)["chosen"]
    for gone in (HALF, EMPTY, {"read": False}, *({"lost": [t]} for t in NEEDED)):
        no(late, seen(db("live", OLD, closed=True, **gone), db("x", SECOND, closed=True)), OLD, "empty")
    no(stopped(), CLOSED, OLD, "is known")
    no(stopped(seen(db("live", OLD, **HALF)), api="inactive"), CLOSED, OLD, "a new server")
    # the restored one was live: the old one again, and the restored one stays closed
    both = seen(db("live", OLD, closed=True), db("new", NEW, closed=True))
    no(restored(), both, OLD, "is known")
    back = rule.original(rule.opened(restored()), both, OLD)
    assert right(back, seen(db("live", OLD), db("new", NEW, closed=True)), OLD) == "chosen"
    no(rule.opened(restored()), both, NEW, "not in the list")
    # and after a second restore that was live too: the first restored one, which the stop could not list
    third = plus(seen(db("before", OLD, closed=True), db("before2", NEW, closed=True)), db("live", SECOND, closed=True))
    second = finished(rule.begin(rule.opened(restored()), both, "live2"), plus(both, db("live2", SECOND)), "live2")
    assert rule.original(rule.opened(second), third, NEW)["original"]["oid"] == NEW


PLAIN = ("HYPERCHAT_DB_HOST=/var/run/postgresql", "HYPERCHAT_DB_PORT=5433", "HYPERCHAT_DB_NAME=hyperchat_dev", "HYPERCHAT_DB_USER=hyperchat_app")


def test_settings_that_can_be_read_in_one_way_only():
    text = "\n".join(["# HYPERCHAT_DB_NAME=other", ";HYPERCHAT_DB_NAME=other", *PLAIN, "HYPERCHAT_DB_NAME_OLD=x", 'SECRET="a=b"', "LIST='[\"a\", \"b\"]'", 'NONE=""', ""])
    assert rule.settings(text) == "hyperchat_dev 5433 hyperchat_app"
    assert rule.settings("\n".join(PLAIN[:3])) == "hyperchat_dev 5433 none"


@pytest.mark.parametrize("change", [
    lambda t: t + "\nHYPERCHAT_DB_NAME=other", lambda t: t + "\nHYPERCHAT_DB_NAME=hyperchat_dev", lambda t: t + "\n  HYPERCHAT_DB_NAME=other",
    lambda t: t + "\nHYPERCHAT_DB_NAME = other", lambda t: t + "\nexport HYPERCHAT_DB_NAME=other", lambda t: t + "\rHYPERCHAT_DB_NAME=other",
    lambda t: t.replace("NAME=hyperchat_dev", "NAME='hyperchat_dev'"), lambda t: t.replace("NAME=hyperchat_dev", "NAME=hyperchat_dev x"),
    lambda t: t.replace("HYPERCHAT_DB_NAME=hyperchat_dev", ""), lambda t: t.replace("NAME=hyperchat_dev", "NAME="),
    lambda t: t.replace("HYPERCHAT_DB_NAME", " HYPERCHAT_DB_NAME"), lambda t: t.replace("HYPERCHAT_DB_PORT=5433", ""),
    lambda t: t.replace("/var/run/postgresql", "10.0.0.1"), lambda t: t.replace("HYPERCHAT_DB_HOST=/var/run/postgresql", ""),
    lambda t: t + "\nHYPERCHAT_DB_USER=postgres", lambda t: "OTHER=x\\\n" + t, lambda t: 'OTHER="x\n' + t + '\n"',
    # it looks complete, and systemd reads on: an escaped quote does not end it, a third one opens the next part
    lambda t: 'OTHER="abc\\"\n' + t + '\n"', lambda t: 'OTHER="x""\n' + t + '\n"', lambda t: "OTHER='x''\n" + t + "\n'",
])
def test_settings_that_systemd_may_read_in_another_way_are_refused(change):
    with pytest.raises(rule.No) as why:
        rule.settings(change("\n".join(PLAIN)))
    assert "other" not in str(why.value) and "10.0.0.1" not in str(why.value)  # no value is shown


@pytest.mark.skipif(os.name == "nt", reason="needs owners and modes of a POSIX file system")
def test_code_that_another_user_could_change_is_refused(tmp_path):
    folder = tmp_path / "code"
    (folder / "backend/app/backup").mkdir(parents=True)
    (folder / "venv/bin").mkdir(parents=True)
    python, outside = folder / "venv/bin/python", tmp_path / "outside"
    outside.mkdir()
    (outside / "python3").write_text("")
    python.symlink_to("../../../outside/python3")
    module = folder / "backend/app/backup/links.py"
    module.write_text("")
    for d in [p for p in (tmp_path, *tmp_path.rglob("*")) if not p.is_symlink()]:
        d.chmod(0o755)
    me = os.getuid()
    rule.code(str(folder), me, str(tmp_path))
    with pytest.raises(rule.No, match="another user"):
        rule.code(str(folder), me + 1, str(tmp_path))
    for path in (module, module.parent, folder, tmp_path, outside, outside / "python3"):
        for mode in (0o775, 0o757):
            path.chmod(mode)
            with pytest.raises(rule.No, match="can change"):
                rule.code(str(folder), me, str(tmp_path))
            path.chmod(0o755)
    (folder / "venv/lib").symlink_to(outside)
    with pytest.raises(rule.No, match="leads to a folder outside"):
        rule.code(str(folder), me, str(tmp_path))
    with pytest.raises(rule.No, match="does not hold"):
        rule.code(str(outside), me, str(tmp_path))


def tool(*args, answer="") -> tuple[int, str]:
    r = subprocess.run([sys.executable, "-I", "-B", str(TOOL), *map(str, args)], input=answer, capture_output=True, text=True)
    assert "Traceback" not in r.stderr, r.stderr
    return r.returncode, r.stdout.strip()


def told(answer) -> str:
    """As psql prints it: the server's answer, then one of each database, over several lines."""
    return "\n".join(json.dumps(x, indent=1) for x in ({k: v for k, v in answer.items() if k != "inside"}, *answer["inside"].values()))


NOW = ("first", LIVE_NAME, APP, "active")


def test_the_commands_keep_the_record_on_the_host(tmp_path):
    record = tmp_path / "dev.databases"
    code, said = tool("right", record, "dev", OLD, LIVE_NAME, answer=told(LIVE))
    assert code == 1 and "no record" in said
    assert tool("look", *NOW[1:], answer=told(RUNNING)) == (0, "the database in use is known: hyperchat_dev (16400)")
    code, said = tool("look", *NOW[1:3], "inactive", answer=told(RUNNING))
    assert code == 1 and "NOT KNOWN" in said and list(tmp_path.iterdir()) == []
    code, said = tool("stopped", record, *NOW, answer=told(RUNNING))
    assert code == 0 and "is known" in said
    assert tool("right", record, "dev", OLD, LIVE_NAME, answer=told(LIVE)) == (0, "original, no restore")
    assert tool("begin", record, "new", answer=told(LIVE))[0] == 1
    before = record.read_bytes()
    for answer in ("", "null", "[]", "{}", "psql: error"):  # no answer is never a yes, and changes nothing
        for args in (("right", record, "dev", OLD, LIVE_NAME), ("begin", record, "new"), ("stopped", record, *NOW), ("give-up", record),
                     ("original", record, OLD), ("made", record, "new"), ("look", *NOW[1:])):
            assert tool(*args, answer=answer)[0] == 1, (args[0], answer)
    assert record.read_bytes() == before
    assert tool("begin", record, "new", answer=told(CLOSED)) == (0, "")
    assert tool("right", record, "dev", OLD, LIVE_NAME, answer=told(LIVE))[0] == 1
    now = told(seen(db("live", OLD, closed=True), db("new", NEW, closed=True)))
    assert tool("made", record, "new", answer=now) == tool("finish", record, "new", "set", "ab", answer=now) == (0, str(NEW))
    assert tool("right", record, "dev", NEW, LIVE_NAME, answer=told(SWITCHED)) == (0, "restored from set")
    kept = record.read_bytes()
    assert tool("give-up", record, answer=now) == (0, "") and json.loads(record.read_text())["restore"] is None
    record.write_bytes(kept)
    assert tool("opened", record) == (0, "") and tool("give-up", record, answer=now)[0] == 1
    code, said = tool("original", record, OLD, answer=now)
    assert code == 0 and "new (16500) was open since 20" in said and json.loads(record.read_text())["chosen"] is True
    for damaged in ("{}", "", '{"restore": null, "original": null}'):
        record.write_text(damaged)
        assert tool("right", record, "dev", NEW, LIVE_NAME, answer=told(SWITCHED))[0] == 1
    assert [p.name for p in tmp_path.iterdir()] == ["dev.databases"]
    env = tmp_path / "api.env"
    env.write_text("\n".join(PLAIN))
    assert tool("settings", env) == (0, "hyperchat_dev 5433 hyperchat_app") and tool("settings", tmp_path / "none.env")[0] == 1


def test_the_record_of_the_stop_before_is_used_and_never_needed(tmp_path):
    record, last = tmp_path / "dev.databases", tmp_path / "dev.databases.last"
    none = "no list of tables from an earlier stop"
    code, said = tool("stopped", record, *NOW, answer=told(in_use(96)))
    assert code == 0 and none in said  # there is no earlier record
    whole = record.read_text()
    record.replace(last)
    code, said = tool("stopped", record, *NOW, answer=told(in_use(140)))
    assert code == 0 and "is known" in said and none not in said
    down = told(in_use(96, "email_deliveries"))
    code, said = tool("right", record, "dev", OLD, LIVE_NAME, answer=down)
    assert code == 1 and "public.email_deliveries" in said
    parts = json.loads(whole)
    for damaged in ("", "{", whole[:100], "null", "[]", "{}", json.dumps({**parts, "original": {"oid": OLD}}), json.dumps({**parts, "lists": 5}),
                    json.dumps({**parts, "original": {**parts["original"], "tables": 5}}), json.dumps({**parts, "original": {**parts["original"], "version": "x"}})):
        last.write_text(damaged)
        code, said = tool("stopped", record, *NOW, answer=told(in_use(140)))
        assert code == 0 and "is known" in said and none in said, damaged
        code, said = tool("right", record, "dev", OLD, LIVE_NAME, answer=down)
        assert code == 0 and "NOTE: after a downgrade" in said, damaged
    last.write_bytes(b"\xff\xfe")
    assert tool("stopped", record, *NOW, answer=told(in_use(140)))[0] == 0


def test_which_databases_are_asked():
    answer = seen(db("live", OLD), db("other", 17000, belongs=False), db("host=10.0.0.1", NEW), db("-c", SECOND))
    assert tool("names", answer=told(answer)) == (0, LIVE_NAME)  # psql would take the others for something else


def test_only_a_whole_set_of_this_environment_is_restored(tmp_path):
    sha = hashlib.sha256(b"PGDMP").hexdigest()

    def make(stamp):
        base = f"hyperchat_dev_{stamp}"
        (tmp_path / f"{base}.dump").write_bytes(b"PGDMP")
        (tmp_path / f"{base}.dump.sha256").write_text(f"{sha}  {base}.dump\n")
        (tmp_path / f"{base}.manifest.json").write_text(json.dumps({
            "format": 1, "database": "hyperchat_dev", "created_at": stamp, "environment": "dev",
            "dump": {"file": f"{base}.dump", "sha256": sha}}))
        return base
    base, backend = make("20261226T000000Z"), REPO / "backend"
    make("20261225T000000Z")
    code, said = tool("set", backend, "dev", tmp_path / base)
    assert code == 0 and said.splitlines()[:2] == [sha, "2026-12-26 00:00"] and len(said.splitlines()) == 3 and "days" in said
    assert "wrong_environment" in tool("set", backend, "prod", tmp_path / base)[1]
    newer, broken = make("20261227T010203Z"), make("20261228T000000Z")
    (tmp_path / f"{broken}.dump").write_bytes(b"other")
    said = tool("set", backend, "dev", tmp_path / base)[1].splitlines()
    assert said[3:] == [f"newer, but not whole: {broken} (dump_checksum_mismatch)", f"NEWER and whole: {newer}"]
    (tmp_path / f"{base}.dump").write_bytes(b"PGDMP2")
    code, said = tool("set", backend, "dev", tmp_path / base)
    assert code == 1 and "dump_checksum_mismatch" in said


def test_the_question_is_the_one_of_the_restore_steps():
    from app.backup.databases import LISTING
    assert rule.LISTING == LISTING and " ".join(LISTING.split()) in rule.SQL
    for question in (rule.SQL, rule.INSIDE):
        assert question.startswith("SELECT ") and ";" not in question and "\n" not in question


@pytest.fixture
def server(monkeypatch, tmp_path):
    """Two database names on the test server, and a release that has only the few tables made here."""
    user, port = os.environ.get("PGUSER", "postgres"), target()[1]
    a, b = (f"hc_rule_{secrets.token_hex(4)}" for _ in range(2))
    names = (a, b, f"{a}_old")
    monkeypatch.setattr(rule, "NAME", {"dev": a})
    (tmp_path / "tables.json").write_text(json.dumps({"tables": dict.fromkeys(NEEDED)}))
    monkeypatch.setattr(rule, "TABLES", tmp_path / "tables.json")

    script = (REPO / "deploy/tools/restore-services.sh").read_text(encoding="utf-8")
    options = re.search("PGOPTIONS='([^']*)' psql ", script)[1]  # the script's own connection

    def connect(name="postgres", login=user, **how):
        return psycopg.connect(host=PG_HOST, port=port, dbname=name, user=login, autocommit=True, **how)
    with connect() as conn:
        def do(statement, name=None):
            with connect(name) if name else contextlib.nullcontext(conn) as c:
                c.execute(statement)

        def answer():
            got = conn.execute(rule.SQL).fetchone()[0]
            got["databases"] = [d for d in got["databases"] if d["name"] in names]
            texts = [json.dumps(got)]
            for d in got["databases"]:
                with connect(d["name"], options=options) as inside:  # also into a closed one: a superuser is not held by the limit
                    texts.append(json.dumps(inside.execute(rule.INSIDE).fetchone()[0]))
            return rule.answers("\n".join(texts))
        try:
            do(f'CREATE DATABASE "{a}"')
            yield SimpleNamespace(a=a, b=b, do=do, answer=answer, connect=connect, user=user, port=port)
        finally:
            for name in names:
                conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


MAKE = "; ".join(f"CREATE TABLE public.{t} (id int)" for t in NEEDED)


def test_the_release_has_every_table_that_the_rule_asks_for():
    assert (rule.CONTENT, rule.KEY) == (ROWS, NEEDED) and {f"public.{t}" for t in NEEDED} <= set(TABLES)


def test_the_units_and_the_settings_templates_have_the_form_that_the_rule_wants():
    """Otherwise `look` and `start` would refuse on a host that was set up as deploy/README.md says."""
    deploy = Path(__file__).resolve().parents[2] / "deploy"
    services = re.findall(r'"\$U-([a-z-]+)\.service"', (deploy / "tools/restore-services.sh").read_text(encoding="utf-8").split("\nBAD=0", 1)[0])
    files = [deploy / f"systemd/{u}-{s}.service" for u in ("hyperchat", "hyperchat-prod") for s in sorted(set(services))]
    files = [f for f in files if f.exists()]
    assert len(files) >= 20
    for unit in files:
        text = unit.read_text(encoding="utf-8")
        assert len(re.findall("^EnvironmentFile=/etc/", text, re.M)) == len(re.findall("^EnvironmentFile=", text, re.M)) == 1, unit.name
        assert not re.search("^Environment=.*HYPERCHAT_DB_", text, re.M), unit.name
    templates = [f for f in deploy.glob("*.example") if "HYPERCHAT_DB_NAME=" in f.read_text(encoding="utf-8")]
    assert len(templates) >= 11
    for template in templates:
        name = rule.settings(template.read_text(encoding="utf-8")).split()[0]
        assert name == rule.NAME["prod" if ".production." in template.name else "dev"], template.name


@requires_db
def test_postgresql_knows_an_empty_database_from_a_damaged_one(server):
    def now():
        answer = server.answer()
        return rule.holds(answer, answer["databases"][0])
    assert now()[0] == "empty"
    server.do(MAKE, server.a)
    assert now()[0] == "empty"
    for table in ROWS:
        server.do(f"INSERT INTO public.{table} VALUES (1)", server.a)
        assert now()[0] == "content", table
        for gone in set(NEEDED) - {table}:
            server.do(f"ALTER TABLE public.{gone} RENAME TO away", server.a)
            assert now()[0] == "damaged", gone
            server.do(f"ALTER TABLE public.away RENAME TO {gone}", server.a)
        server.do(f"DELETE FROM public.{table}", server.a)
        assert now()[0] == "empty", table
    server.do("DROP TABLE public.alembic_version", server.a)
    assert now()[0] == "damaged"


@requires_db
def test_the_migrated_database_has_every_table_of_this_release():
    name, port = target()
    with psycopg.connect(host=PG_HOST, port=port, dbname=name, user=os.environ.get("PGUSER", "postgres")) as conn:
        inside = conn.execute(rule.INSIDE).fetchone()[0]
    assert set(TABLES) <= set(inside["tables"]) and inside["sessions"]


@requires_db
def test_the_version_is_the_one_in_alembic_version(server):
    def now():
        answer = server.answer()
        return rule.version(answer["inside"][answer["databases"][0]["oid"]])
    assert now() is None  # no such table
    server.do(MAKE, server.a)
    assert now() is None  # a table of another form
    server.do("DROP TABLE public.alembic_version; CREATE TABLE public.alembic_version (version_num varchar(32) NOT NULL PRIMARY KEY)", server.a)
    assert now() is None
    server.do("INSERT INTO public.alembic_version VALUES ('0096')", server.a)
    assert now() == 96
    server.do("INSERT INTO public.alembic_version VALUES ('0140')", server.a)
    assert now() is None
    server.do("DELETE FROM public.alembic_version WHERE version_num = '0096'", server.a)
    assert now() == 140
    for text in ("", "0140x", "<b>", "0140 "):
        server.do(f"UPDATE public.alembic_version SET version_num = '{text}'", server.a)
        assert now() is None, text
    name, port = target()  # and in a migrated one
    with psycopg.connect(host=PG_HOST, port=port, dbname=name, user=server.user) as conn:
        want = conn.execute("SELECT version_num FROM public.alembic_version").fetchone()[0]
        assert rule.version(conn.execute(rule.INSIDE).fetchone()[0]) == int(want)


@requires_db
def test_after_a_downgrade_in_postgresql_the_list_of_that_version_counts(server):
    a = server.a
    server.do(MAKE + "; DROP TABLE public.alembic_version; CREATE TABLE public.alembic_version (version_num varchar(32)); "
              "INSERT INTO public.alembic_version VALUES ('0096'); CREATE TABLE public.early (id int)", a)

    def stop(before=()):
        with server.connect(a, APP):
            return rule.stopped(server.answer(), True, a, APP, "active", before)
    first = stop()
    server.do("CREATE TABLE public.late (id int); UPDATE public.alembic_version SET version_num = '0140'", a)
    record = stop(rule.lists(first))
    oid = record["original"]["oid"]
    server.do("DROP TABLE public.late", a)
    with pytest.raises(rule.No, match="public.late"):
        rule.right(record, server.answer(), "dev", oid, [a])
    server.do("UPDATE public.alembic_version SET version_num = '0096'", a)
    assert rule.right(record, server.answer(), "dev", oid, [a]) == "original, no restore"
    server.do("DROP TABLE public.early", a)
    with pytest.raises(rule.No, match="public.early"):
        rule.right(record, server.answer(), "dev", oid, [a])


@requires_db
def test_postgresql_says_when_the_stored_emails_were_started(server):
    def now():
        answer = server.answer()
        return rule.emails(answer["inside"][answer["databases"][0]["oid"]])
    server.do(MAKE, server.a)
    assert now() is None  # no such table
    server.do("CREATE TABLE public.email_delivery_state (id int)", server.a)
    assert now() is None  # a table of another form, and the question is still answered
    server.do("DROP TABLE public.email_delivery_state; CREATE TABLE public.email_delivery_state (start_at timestamptz)", server.a)
    assert now() is None
    server.do("INSERT INTO public.email_delivery_state VALUES ('2026-12-26 00:00:00.000001+00')", server.a)
    first = now()
    assert first == "1798243200.000001"
    server.do(f"ALTER DATABASE \"{server.a}\" SET timezone = 'Asia/Kolkata'")
    assert now() == first
    server.do("UPDATE public.email_delivery_state SET start_at = start_at + interval '1 microsecond'", server.a)
    assert now() not in (None, first)
    server.do("INSERT INTO public.email_delivery_state VALUES (now())", server.a)
    assert now() is None


@requires_db
@pytest.mark.parametrize("waiting", [True, False])
def test_the_real_restart_after_a_real_restore_is_what_start_waits_for(waiting, tmp_path):
    """A migrated database, dumped and restored; with an email that waits, and with none: that makes no difference."""
    from tests.backup.test_restore_check import _pg_bin, _server_major
    from tests.backup.test_restore_links import disposable
    major = _server_major()
    tools = _pg_bin(major)
    if tools is None:
        pytest.skip(f"no PostgreSQL {major} binaries matching the test server")  # ci_guard.py knows this text
    how = ["-h", PG_HOST, "-p", str(target()[1]), "-U", os.environ.get("PGUSER", "postgres")]
    dump = str(tmp_path / "set.dump")

    def inside(conn):
        return conn.execute(rule.INSIDE).fetchone()[0]

    def asked(want, conn):
        rule.emails_started_anew(want, inside(conn), {"name": "x", "oid": want["oid"]}, False)
    with disposable("head") as source, disposable() as copy:
        with psycopg.connect(source[1], autocommit=True) as conn:
            if waiting:
                conn.execute("INSERT INTO public.email_deliveries (kind, subject_id, status_shown, as_of) "
                             "VALUES ('application_received', gen_random_uuid(), 'submitted', now())")
            before = rule.emails(inside(conn))
        subprocess.run([str(tools / "pg_dump"), "-Fc", *how, "-f", dump, source[0]], check=True, timeout=120)
        subprocess.run([str(tools / "pg_restore"), "--exit-on-error", "--single-transaction", *how, "-d", copy[0], dump], check=True, timeout=120)
        with psycopg.connect(copy[1], autocommit=True) as conn:
            answer = inside(conn)
            want = rule.facts({"server": "7", "inside": {answer["oid"]: answer}}, answer["oid"])
            assert want["emails"] == before is not None and want["version"] >= rule.EMAILS_SINCE
            for _ in range(2):  # asking changes nothing
                with pytest.raises(rule.No, match="not started anew since the restore"):
                    asked(want, conn)
            assert conn.execute("SELECT public.email_delivery_restart()").fetchone()[0] == int(waiting)
            asked(want, conn)
            conn.execute("INSERT INTO public.email_deliveries (kind, subject_id, status_shown, as_of) "
                         "VALUES ('application_received', gen_random_uuid(), 'submitted', now())")
            asked(want, conn)  # an email that waits since then is in nobody's way
            assert conn.execute("SELECT count(*) FROM public.email_deliveries WHERE state = 'waiting'").fetchone()[0] == 1


@requires_db
def test_postgresql_shows_where_the_api_is_connected(server):
    server.do(MAKE, server.a)
    server.do(f'CREATE DATABASE "{server.b}"')
    server.do(MAKE + "; INSERT INTO public.users VALUES (1)", server.b)

    def now():
        return rule.state(server.answer(), server.a, APP, "active")
    assert now()[0] == "unknown"
    with server.connect(server.a, APP):
        what, original, _ = now()
        assert what == "known" and original["sessions"]  # nobody signed up yet, but it is in use
        with server.connect(server.b, APP):
            assert now()[0] == "unknown"
    with server.connect(server.b, APP):  # the settings name another one
        assert now()[0] == "unknown"


@requires_db
def test_postgresql_answers_the_question_and_a_rename_changes_nothing(server):
    a, b, answer = server.a, server.b, server.answer
    server.do(MAKE, a)
    with server.connect(a, APP):
        record = rule.stopped(answer(), True, a, APP, "active")
    old = record["original"]["oid"]
    assert rule.right(record, answer(), "dev", old, [a]).startswith("original")
    with pytest.raises(rule.No, match="still open"):
        rule.begin(record, answer(), b)
    server.do(f'ALTER DATABASE "{a}" CONNECTION LIMIT 0')
    record = rule.begin(record, answer(), b)
    server.do(f'CREATE DATABASE "{b}"')
    record = rule.made(record, answer(), b)
    server.do(MAKE + "; CREATE TABLE public.more (id int); CREATE TABLE public.email_delivery_state (start_at timestamptz); "
              "INSERT INTO public.email_delivery_state VALUES ('2026-12-26 00:00:00+00')", b)
    record = rule.finish(record, answer(), b, "set", "ab")
    new = record["restore"]["oid"]
    with pytest.raises(rule.No, match="settings name"):
        rule.right(record, answer(), "dev", new, [a])
    server.do(f'ALTER DATABASE "{a}" RENAME TO "{a}_old"')
    server.do(f'ALTER DATABASE "{b}" RENAME TO "{a}"')
    with pytest.raises(rule.No, match="not started anew since the restore"):
        rule.right(record, answer(), "dev", new, [a])
    server.do("UPDATE public.email_delivery_state SET start_at = start_at + interval '1 microsecond'", a)
    assert rule.right(record, answer(), "dev", new, [a]).startswith("restored")
    for table in ("donations", "more", "email_delivery_state"):  # one that the rule always wants, and two that the record knows
        server.do(f"ALTER TABLE public.{table} RENAME TO away", a)
        with pytest.raises(rule.No, match=table):
            rule.right(record, answer(), "dev", new, [a])
        server.do(f"ALTER TABLE public.away RENAME TO {table}", a)
    assert rule.right(record, answer(), "dev", new, [a]).startswith("restored")
    server.do(f'ALTER DATABASE "{a}_old" CONNECTION LIMIT -1')
    for typed in (new, old):
        with pytest.raises(rule.No):
            rule.right(record, answer(), "dev", typed, [a])


@requires_db
def test_what_somebody_made_in_a_database_does_not_answer_for_postgresql(server):
    server.do(MAKE + "; INSERT INTO public.donations VALUES (1)", server.a)
    before = server.answer()
    server.do("CREATE FUNCTION public.to_regclass(text) RETURNS regclass LANGUAGE sql AS 'SELECT NULL::regclass'; "
              "CREATE FUNCTION public.current_database() RETURNS name LANGUAGE sql AS 'SELECT ''other''::name'", server.a)
    server.do(f'ALTER DATABASE "{server.a}" SET search_path = public, pg_catalog')
    with server.connect(server.a) as conn:  # without the option they do answer
        assert conn.execute("SELECT to_regclass('public.sessions') IS NULL, current_database()::text").fetchone() == (True, "other")
    assert server.answer() == before and rule.holds(before, before["databases"][0])[0] == "content"


@requires_db
def test_a_set_loaded_by_hand_makes_the_tables_anew(server, tmp_path):
    from tests.backup.test_restore_check import _pg_bin, _server_major
    major = _server_major()
    tools = _pg_bin(major)
    if tools is None:
        pytest.skip(f"no PostgreSQL {major} binaries matching the test server")  # ci_guard.py knows this text

    def program(name, *args):
        subprocess.run([str(tools / name), "-h", PG_HOST, "-p", str(server.port), "-U", server.user, *args], check=True, timeout=60)
    server.do(MAKE + "; INSERT INTO public.users VALUES (1)", server.a)
    dump = str(tmp_path / "a.dump")
    program("pg_dump", "-Fc", "-f", dump, server.a)
    with server.connect(server.a, APP):
        record = rule.stopped(server.answer(), True, server.a, APP, "active")
    oid = record["original"]["oid"]
    server.do("VACUUM FULL public.sessions", server.a)
    server.do("ALTER TABLE public.sessions ADD COLUMN more text DEFAULT 'x'", server.a)
    program("pg_restore", "--data-only", "-d", server.a, dump)  # rows alone keep the numbers
    assert rule.right(record, server.answer(), "dev", oid, [server.a]).startswith("original")
    program("pg_restore", "--clean", "-d", server.a, dump)
    with pytest.raises(rule.No, match="made anew"):
        rule.right(record, server.answer(), "dev", oid, [server.a])
