"""Which database the services may open after a stop: the record beside the list of enabled units, and the rule that
restore-services.sh follows (docs/backup-recovery.md). Run by that script only, as root, with python3 -I -B.

  sql | inside                           the question for the server, and the one for each database
  names                                  the databases to ask the second question
  name dev|prod                          the name that the environment's database must have
  settings FILE                          name, port and login in one settings file, as systemd reads it
  look NAME LOGIN API                    what `stop` would write now; writes nothing. API: `systemctl is-active` of it
  stopped RECORD first|again NAME LOGIN API     what exists at the stop, and which database was in use. RECORD.last, if
                                         there is one: the record of the stop before
  begin RECORD NAME                      a restore into the new database NAME begins; from now on none is right
  made RECORD NAME                       NAME was made and is still empty
  finish RECORD NAME SET SHA256          it is complete: the new database is the right one
  right RECORD dev|prod OID NAME...      may the services start? NAME...: what the settings of each of them name
  opened RECORD                          the services are about to open it
  give-up RECORD                         back to the one that was in use, while the restored one was never opened
  original RECORD OID                    a person says which one was in use
  set BACKEND dev|prod PATH              is this a whole backup set of this environment? its sha256, its time, newer ones
  code FOLDER OWNER                      may only OWNER write in FOLDER, above it, and where its links lead?

The answers to both questions are the standard input, one after the other; a database without an answer is never taken
for an empty one. The record holds numbers (a rename never changes one), PostgreSQL's system identifier and the names of
the tables, and it is on the host, not in a database. It is for restores of a backup set (pg_dump) only, not for a copy
of a whole server. It compares tables; triggers, functions and rights have a check of their own. Each list of tables is
kept with the number of the migration at that time, also over the next stops: after a downgrade the newest list from that
number or before counts. After a restore the stored emails must have been started anew (email_delivery_restart(), migration
0112): until then their start time is the one that came out of the backup. The documented limits are in the internal design
record. Exit 0: yes, or written; 1: no, with the reason.
"""

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

# app.backup.databases.LISTING (a test compares them), and which server it is.
LISTING = """\
SELECT s.*, s.owner LIKE 'hyperchat%'
            OR EXISTS (SELECT FROM unnest(s.may_connect) AS r WHERE r LIKE 'hyperchat%') AS belongs
FROM (SELECT d.datname::text AS name, d.oid::bigint AS oid, pg_get_userbyid(d.datdba)::text AS owner,
             d.datconnlimit AS connection_limit, d.datconnlimit IN (0, -2) OR NOT d.datallowconn AS closed,
             ARRAY(SELECT r.rolname::text FROM pg_roles r
                   WHERE r.rolcanlogin AND has_database_privilege(r.oid, d.oid, 'CONNECT') ORDER BY 1) AS may_connect,
             ARRAY(SELECT DISTINCT a.usename::text FROM pg_stat_activity a
                   WHERE a.datid = d.oid AND a.usename LIKE 'hyperchat%' ORDER BY 1) AS connected
      FROM pg_database d WHERE d.oid >= 16384) s
ORDER BY s.name"""
SQL = ("SELECT json_build_object('server', (SELECT system_identifier::text FROM pg_control_system()), "
       f"'databases', (SELECT coalesce(json_agg(l), '[]') FROM ({' '.join(LISTING.split())}) l))")
CONTENT = ("users", "streamers", "donations", "payment_webhook_events")  # one row in one of them: the database is in use
KEY = ("alembic_version", "sessions", *CONTENT)
# Asked inside a database: its tables, the number of `sessions` (a new one when it is made anew), what alembic_version says,
# when the stored emails were started, and which of CONTENT have a row. query_to_xml, because a plain FROM on a missing table
# would be an error.
INSIDE = ("SELECT json_build_object('oid', (SELECT oid::bigint FROM pg_database WHERE datname = current_database()), "
          "'tables', (SELECT coalesce(json_agg(n.nspname || '.' || c.relname), '[]') FROM pg_class c "
          "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('r', 'p', 'f', 'm') "
          "AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'), "
          "'sessions', to_regclass('public.sessions')::oid::bigint, "
          "'version', CASE WHEN to_regclass('public.alembic_version') IS NOT NULL THEN "
          "query_to_xml('SELECT * FROM public.alembic_version LIMIT 2', false, false, '')::text END, "
          "'emails', CASE WHEN EXISTS (SELECT FROM pg_attribute WHERE attrelid = to_regclass('public.email_delivery_state') "
          "AND attname = 'start_at' AND atttypid = 'timestamptz'::regtype) THEN query_to_xml("  # a number: no time zone in it
          "'SELECT extract(epoch FROM start_at) AS start_at FROM public.email_delivery_state LIMIT 2', false, false, '')::text END, "
          f"'rows', (SELECT coalesce(json_agg(t), '[]') FROM unnest(ARRAY{list(CONTENT)}) t "
          "WHERE CASE WHEN to_regclass('public.' || t) IS NULL THEN false ELSE "
          "query_to_xml(format('SELECT 1 FROM public.%I LIMIT 1', t), false, false, '')::text LIKE '%<row%' END))")
TABLES = Path(__file__).resolve().parents[2] / "backend/app/backup/protected_objects.json"  # every table of this release
NAME = {"dev": "hyperchat_dev", "prod": "hyperchat"}  # app.backup.sets.ENV_DATABASE: the nightly backup takes no other
SETTINGS = {"HYPERCHAT_DB_HOST": r"(?:/var)?/run/postgresql", "HYPERCHAT_DB_NAME": "[a-z0-9_]+", "HYPERCHAT_DB_PORT": "[0-9]+",
            "HYPERCHAT_DB_USER": "[a-z0-9_]+"}


class No(Exception):
    """Not this database, or not now."""


def label(db: dict) -> str:
    return f"{db['name']} ({db['oid']})"


def answers(text: str) -> dict:
    """The server's answer and, under "inside", that of each database by its number."""
    found, at, read = [], 0, json.JSONDecoder()
    while text[at:].strip():
        at += len(text[at:]) - len(text[at:].lstrip())
        one, at = read.raw_decode(text, at)
        found.append(one)
    seen, *inside = found or [{}]
    return {"server": seen["server"], "databases": seen["databases"], "inside": {i["oid"]: i for i in inside}}


def mine(seen: dict) -> list[dict]:
    return [d for d in seen["databases"] if d["belongs"]]


def holds(seen: dict, db: dict) -> tuple[str, str]:
    """"empty", "content", or "unclear" and "damaged" with a sentence. Empty is only: no table at all; or every table of
    this release and no row in one of CONTENT."""
    inside = seen["inside"].get(db["oid"])
    if inside is None:
        return "damaged", f"{label(db)} cannot be read, so it is not called empty"
    if not inside["tables"]:
        return "empty", ""
    lost = [t for t in KEY if f"public.{t}" not in inside["tables"]]
    if lost:
        return "damaged", f"{label(db)} has tables, but not {', '.join(lost)}: perhaps damaged, so it is not called empty"
    if inside["rows"]:
        return "content", ""
    if {f"public.{t}" for t in json.loads(TABLES.read_text(encoding="utf-8"))["tables"]} - set(inside["tables"]):
        return "unclear", f"{label(db)} has no users or donations, but not every table of this release, so it is not called empty"
    return "empty", ""


def in_use(d: dict) -> bool:
    return not d["closed"] or bool(d["connected"])


def only_row(table: str | None, column: str, form: str) -> str | None:
    """What the one row of a query_to_xml answer says; None for no row, two, or another form."""
    row = rf"<table[^>]*>\s*<row>\s*<{column}>({form})</{column}>\s*</row>\s*</table>\s*"
    found = re.fullmatch(row, table or "")
    return found[1] if found else None


def version(inside: dict) -> int | None:
    """The number of the last migration; None unless alembic_version has one row, and it is a number."""
    number = only_row(inside.get("version"), "version_num", "[0-9]+")
    return None if number is None else int(number)


def emails(inside: dict) -> str | None:
    """When the stored emails were started. Compared only for "still the same": it is no question of clocks."""
    return only_row(inside.get("emails"), "start_at", "[0-9]+[.][0-9]+")


EMAILS_SINCE = 112  # the migration that made email_delivery_state
RESTART = 'sudo -u postgres psql -X -p <cluster port> -d "{}" -v ON_ERROR_STOP=1 -c "SELECT public.email_delivery_restart()"'
FACTS = ("server", "oid", "sessions", "version", "tables")


def facts(seen: dict, oid: int) -> dict:
    """What `right` compares later."""
    inside = seen["inside"][oid]
    return {"server": seen["server"], "oid": oid, "sessions": inside["sessions"], "version": version(inside),
            "tables": sorted(inside["tables"]), "emails": emails(inside)}


def one_database(a: dict, b: dict) -> bool:
    return all(a[k] == b[k] for k in ("server", "oid", "sessions"))


def emails_started_anew(want: dict, inside: dict, db: dict, chosen: bool) -> None:
    """No, while the stored emails are as the backup had them: they could be sent a second time. `want` holds the time as it
    was right after pg_restore, or when a person chose the database. A set from before 0112 has none: its table is new."""
    now, then, at, was = emails(inside), want.get("emails"), version(inside), want.get("version")
    if at is not None and at < EMAILS_SINCE:
        return
    if now is None:
        raise No(f"{label(db)}: the start time of the stored emails (email_delivery_state) is missing or cannot be read. Tell the owner")
    if then is None and (was is None or was >= EMAILS_SINCE):
        raise No(f"the record does not say how the stored emails of {label(db)} were after the restore, so nobody can tell whether "
                 "they were started anew. Only `restore` leads on from here")
    if now == then:
        raise No(f"the stored emails of {label(db)} were not started anew since " +
                 ("this database was chosen (if it was done before that, do it once more)" if chosen else "the restore") +
                 f". Run: {RESTART.format(db['name'])}")


def lists(record: dict) -> list[dict]:
    """Every list of tables in the record that has a number, one for each number of a database: the latest."""
    every = [*record["lists"], record["original"], record["restore"] if "set" in (record["restore"] or {}) else None]
    short = [{k: x[k] for k in FACTS} for x in every if x]
    return list({(x["server"], x["oid"], x["sessions"], int(x["version"])): {**x, "version": int(x["version"]), "tables": sorted(x["tables"])}
                 for x in short if x["version"] is not None}.values())


def earlier(path: Path) -> list[dict]:
    """The lists of the stop before. Without them a stop goes on all the same."""
    try:
        return lists(json.loads(path.read_text(encoding="utf-8")))
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        return []


def state(seen: dict, name: str, login: str, api: str) -> tuple[str, dict | None, str]:
    """known: the running API is connected to the one database that its settings name. new: there is none, or all are
    empty. unknown: everything else."""
    connected = [d for d in mine(seen) if login in d["connected"]] if api == "active" else []
    if [d["name"] for d in connected] == [name]:
        db = connected[0]
        kind, why = holds(seen, db)
        if kind == "damaged":
            return "unknown", None, why
        return "known", facts(seen, db["oid"]), label(db)
    if connected:
        return "unknown", None, f"the API is connected to {', '.join(map(label, connected))}, and its settings name {name}"
    found = [holds(seen, d) for d in mine(seen)]
    if all(kind == "empty" for kind, _ in found):
        return "new", None, "no database of the environment has any content"
    return "unknown", None, "; ".join([f"the API is {api}, and connected to no database", *(why for _, why in found if why)])


SAYS = {"known": "the database in use is known", "new": "a new server: only `restore` makes a database that can be started",
        "unknown": "it is NOT KNOWN which database is in use"}


def stopped(seen: dict, first: bool, name: str, login: str, api: str, before: list[dict] | tuple = ()) -> dict:
    """Written later than the first stop, nobody can say any more which one the services used. `before`: earlier lists; one of
    another server or of tables that were made anew is not taken over."""
    what, original, why = state(seen, name, login, api) if first else ("unknown", None, "this was not written down at the first stop")
    oids = [d["oid"] for d in mine(seen)]
    return {"state": what, "why": why, "listed": {"server": seen["server"], "oids": oids}, "server": seen["server"],
            "before": oids, "made": [], "original": original, "chosen": False, "restore": None,
            "lists": [x for x in before if x["server"] == seen["server"] and seen["inside"].get(x["oid"], x)["sessions"] == x["sessions"]]}


def begin(record: dict, seen: dict, name: str) -> dict:
    for d in seen["databases"]:
        if d["name"] == name:
            raise No(f"{name} exists already, and a restore makes a new database" + (
                ". It is empty: close it and choose another name, or drop it [APPROVAL]" if d["belongs"] and holds(seen, d)[0] == "empty" else ""))
    for d in mine(seen):
        if in_use(d):
            raise No(f"{label(d)} is still open or in use: close every database of the environment first")
    was = record["restore"]  # one that the services opened is what they go back to, not the one from before it
    back = {}
    if was and was.get("opened"):
        back = {"original": {k: was[k] for k in FACTS}, "chosen": False}
    return {**record, **back, "server": seen["server"], "before": [d["oid"] for d in mine(seen)], "restore": {"name": name}}


def new_one(record: dict, seen: dict, name: str) -> dict:
    found = [d for d in seen["databases"] if d["name"] == name and d["oid"] not in record["before"]]
    if seen["server"] != record["server"] or not found or (record["restore"] or {}).get("name") != name or "set" in record["restore"]:
        raise No(f"{name} is not the database that this restore made")
    return found[0]


def made(record: dict, seen: dict, name: str) -> dict:
    oid = new_one(record, seen, name)["oid"]
    return {**record, "made": [*record["made"], oid], "restore": {"name": name, "server": seen["server"], "oid": oid}}


def finish(record: dict, seen: dict, name: str, backup_set: str, sha256: str) -> dict:
    db = new_one(record, seen, name)
    if db["oid"] != record["restore"].get("oid"):
        raise No(f"{label(db)} is not the database that this restore made")
    kind, why = holds(seen, db)
    if kind == "damaged" or not seen["inside"][db["oid"]]["tables"]:
        raise No(why or f"{label(db)} has no tables")
    return {**record, "restore": {**record["restore"], **facts(seen, db["oid"]), "set": backup_set, "sha256": sha256}}


def right(record: dict, seen: dict, env: str, typed: int, names: list[str]) -> str:
    """"restored", "chosen" (by a person) or "original"; No unless the services would open the one that they may open."""
    restore = record["restore"]
    if restore and "set" not in restore:
        raise No(f"the restore into {restore['name']} was not finished: no database is the right one")
    want = restore or record["original"]
    if want is None:
        raise No(f"{SAYS[record['state']]} ({record['why']})")
    if seen["server"] != want["server"]:
        raise No("this is another PostgreSQL server than the one in the record")
    if typed != want["oid"]:
        raise No(f"the right database is {want['oid']}, not {typed}")
    db = next((d for d in mine(seen) if d["oid"] == want["oid"]), None)
    if db is None or db["closed"]:
        raise No(f"the database {want['oid']} is missing, closed or not the environment's")
    for d in mine(seen):
        if d is db:
            continue
        if seen["server"] != record["server"] or d["oid"] not in (*record["before"], *record["made"]):
            raise No(f"{label(d)} is new since the stop and was not made by `restore`")
        if (restore or record["chosen"] or d["oid"] in record["made"]) and in_use(d):
            raise No(f"{label(d)} is still open or in use")
    if not names or any(n != db["name"] for n in names):
        raise No(f"the settings name {', '.join(sorted(set(names))) or 'nothing'}, but the right database is {label(db)}")
    if db["name"] != NAME[env]:
        raise No(f"the right database must have the name {NAME[env]}: rename it, do not change the settings")
    if want["oid"] not in seen["inside"] or seen["inside"][want["oid"]]["sessions"] != want["sessions"]:
        raise No(f"the tables of {label(db)} were made anew since, or cannot be read: only `restore` leads on from here")
    kind, why = holds(seen, db)
    if kind == "damaged":
        raise No(why)
    wanted, now, note = want["tables"], version(seen["inside"][want["oid"]]), ""
    if None not in (now, want.get("version")) and now < want["version"]:  # a downgrade took tables away; unreadable is not lower
        older = [x for x in record["lists"] if one_database(x, want) and x["version"] <= now]
        wanted = max(older, key=lambda x: x["version"])["tables"] if older else []
        note = "" if older else (
            f". NOTE: after a downgrade to {now:04}, and no list of tables from then or before is there: only {', '.join(KEY)} were "
            "looked for. Compare the protected objects before anybody is let in")
    gone = sorted(set(wanted) - set(seen["inside"][want["oid"]]["tables"]))
    if gone:
        raise No(f"{label(db)} has lost tables since this was written down: {', '.join(gone)}. Only `restore` leads on from here")
    if restore or record["chosen"]:
        emails_started_anew(want, seen["inside"][want["oid"]], db, not restore)
    return (f"restored from {restore['set']}" if restore else "chosen by a person" if record["chosen"] else "original, no restore") + note


def opened(record: dict) -> dict:
    if not record["restore"] or record["restore"].get("opened"):
        return record
    return {**record, "restore": {**record["restore"], "opened": f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S UTC}"}}


def give_up(record: dict, seen: dict) -> dict:
    restore, original = record["restore"], record["original"]
    if not restore:
        raise No("no restore has begun")
    if restore.get("opened"):
        raise No(f"the services have opened {restore['name']} ({restore['oid']}) since {restore['opened']}: what came in since then would be lost")
    if original is None:
        raise No(f"there is nothing to go back to: {SAYS[record['state']]}")
    if seen["server"] != original["server"]:
        raise No("this is another PostgreSQL server than the one in the record")
    left = [d for d in mine(seen) if d["oid"] in record["made"] or d["name"] == restore["name"] and d["oid"] not in record["before"]]
    for d in left:
        if in_use(d):
            raise No(f"{label(d)} is still open or in use: close it first")
    return {**record, "restore": None, "made": sorted({*record["made"], *(d["oid"] for d in left)})}


def original(record: dict, seen: dict, typed: int) -> dict:
    since = (record["restore"] or {}).get("opened")
    if record["state"] == "new":
        raise No(SAYS["new"])
    if record["state"] == "known" and not since:
        raise No("the database in use is known: `start` takes it, or `give-up` leads back to it")
    listed, back = record["listed"], record["original"] or {}
    if (seen["server"], typed) != (back.get("server"), back.get("oid")) and (seen["server"] != listed["server"] or typed not in listed["oids"]):
        raise No(f"{typed} is not in the list of databases that the stop wrote")
    db = next((d for d in mine(seen) if d["oid"] == typed), None)
    if db is None:
        raise No(f"the database {typed} is missing or not the environment's")
    kind, why = holds(seen, db)
    if kind in ("empty", "damaged"):
        raise No(why or f"{label(db)} is empty")
    for d in mine(seen):
        if d is not db and in_use(d):
            raise No(f"{label(d)} is still open or in use: close every other database of the environment first")
    return {**record, "state": "unknown", "why": f"a person chose {typed}", "chosen": True, "restore": None,
            "original": facts(seen, typed)}


def settings(text: str) -> str:
    """Name, port and login. systemd also takes spaces before a name, quotes, and values over several lines, and of two
    lines the last: here each of them is one plain line NAME=value, or there is no answer. Values are not printed."""
    lines = re.split(r"[\r\n]", text)
    for line in lines:
        value = line.partition("=")[2].strip()
        quote = value[:1] if value[:1] in ("'", '"') else ""  # it ends at the next one, and more may follow; not at \"
        if line.endswith("\\") or quote and (value.count(quote) != 2 or value[-1] != quote or "\\" in value):
            raise No("a value runs over several lines")
    got = {}
    for key, form in SETTINGS.items():
        said = [line for line in lines if re.search(rf"(?<![A-Z_]){key}(?![A-Z_])", line) and line.lstrip()[:1] not in ("#", ";")]
        if key == "HYPERCHAT_DB_USER" and not said:  # not every service has it
            said = [f"{key}=none"]
        if len(said) != 1 or not re.fullmatch(f"{key}={form}", said[0]):
            raise No(f"{key} must be there once, as {key}=value and nothing else on the line")
        got[key] = said[0].partition("=")[2]
    return " ".join(got[f"HYPERCHAT_DB_{x}"] for x in ("NAME", "PORT", "USER"))


def backup_set(backend: str, env: str, path: str) -> str:
    sys.path.insert(0, backend)
    from app.backup.sets import SetError, complete_sets, load
    folder, base = os.path.split(path)
    try:
        this = load(folder, base, expect_env=env)
    except SetError as why:
        raise No(f"not a whole backup set of {env}: {why}") from why
    at = datetime.strptime(this.manifest["created_at"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    hours = int((datetime.now(timezone.utc) - at).total_seconds() // 3600)
    out = [this.manifest["dump"]["sha256"], f"{at:%Y-%m-%d %H:%M}", f"{base} was made on {at:%Y-%m-%d at %H:%M UTC}, {hours // 24} days and {hours % 24} hours ago"]
    for other in complete_sets(folder, this.database):
        if other > base:
            try:
                load(folder, other, expect_env=env)
                out.append(f"NEWER and whole: {other}")
            except SetError as why:
                out.append(f"newer, but not whole: {other} ({why})")
    return "\n".join(out)


def code(folder: str, owner: int, top: str = "/") -> None:
    """Nobody but `owner` can change what runs from here: every file, every folder up to `top`, and the target of each link."""
    seen, todo = set(), [Path(folder)]
    if not todo[0].is_absolute() or not all((todo[0] / x).exists() for x in ("backend/app/backup", "venv/bin/python")):
        raise No(f"{folder} does not hold backend/ and venv/bin/python")
    inside = [Path(at) / name for at, dirs, files in os.walk(folder) for name in (*dirs, *files)]
    todo += inside
    while todo:
        path = Path(os.path.normpath(todo.pop()))
        if path in seen:
            continue
        seen.add(path)
        info = path.lstat()
        link = path.is_symlink()
        if info.st_uid != owner or not link and info.st_mode & 0o022:
            raise No(f"another user than the administrator can change {path}")
        if link:
            if path.is_dir() and not path.resolve().is_relative_to(Path(folder).resolve()):
                raise No(f"{path} leads to a folder outside {folder}")
            todo.append(path.parent / os.readlink(path))
        if str(path) != top and path != path.parent:
            todo.append(path.parent)


def write(path: Path, record: dict) -> None:
    """Whole or not at all, and on disk."""
    new = path.with_name(path.name + ".new")
    with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(record, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(new, path)
    if os.name == "posix":
        folder = os.open(path.parent, os.O_RDONLY)
        os.fsync(folder)
        os.close(folder)


def answer(command: str, args: list[str]) -> str:
    if command in ("sql", "inside"):
        return SQL if command == "sql" else INSIDE
    if command == "name":
        return NAME[args[0]]
    if command == "names":  # a name that psql could read as something else is left out: then it counts as not read
        return "\n".join(d["name"] for d in mine(answers(sys.stdin.read())) if re.fullmatch("[a-z_][a-z0-9_]*", d["name"]))
    if command == "settings":
        return settings(Path(args[0]).read_text(encoding="utf-8", errors="surrogateescape"))
    if command == "set":
        return backup_set(*args)
    if command == "code":
        return code(args[0], int(args[1]), *args[2:]) or ""
    if command == "look":
        what, _, why = state(answers(sys.stdin.read()), *args)
        if what != "known":
            raise No(f"{SAYS[what]} ({why})")
        return f"{SAYS[what]}: {why}"
    path = Path(args.pop(0))
    seen = [] if command == "opened" else [answers(sys.stdin.read())]
    if command == "stopped":
        before = earlier(path.with_name(path.name + ".last"))
        record = stopped(*seen, args[0] == "first", *args[1:], before)
        write(path, record)
        return f"{SAYS[record['state']]}: {record['why']}" + ("" if record["lists"] else "; no list of tables from an earlier stop")
    if not path.is_file():
        raise No("there is no record of the databases at the stop: run `stop` once more")
    record = json.loads(path.read_text(encoding="utf-8"))
    if command == "right":
        return right(record, *seen, args[0], int(args[1]), args[2:])
    change = {"begin": begin, "made": made, "finish": finish, "opened": opened, "give-up": give_up, "original": original}[command]
    changed = change(record, *seen, *(map(int, args) if command == "original" else args))
    write(path, changed)
    if command == "original" and (record["restore"] or {}).get("opened"):
        return "{name} ({oid}) was open since {opened}: what came in since then is only there".format(**record["restore"])
    return str(changed["restore"]["oid"]) if command in ("made", "finish") else ""


def main(argv: list[str]) -> int:
    try:
        said = answer(argv[0], argv[1:])
    except No as why:
        print(why)
        return 1
    except (ValueError, KeyError, TypeError, AttributeError, OSError) as why:
        print(f"the record, the settings or PostgreSQL's answer cannot be read ({type(why).__name__})")
        return 1
    if said:
        print(said)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
