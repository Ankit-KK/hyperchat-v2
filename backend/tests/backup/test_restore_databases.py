"""app.backup.databases: a restore step works only on the one open database of the environment. The rule is tried on
databases made here; the test server has many others, so `only` limits the real listing to the named ones."""

import os
import re
import secrets
from types import SimpleNamespace

import psycopg
import pytest

from app.backup import databases, obs_links, sessions
from tests.backup.helpers import REPO
from tests.integration import PG_HOST, requires_db, target


def only(monkeypatch, *names) -> None:
    """The real answers of PostgreSQL, for these databases alone (default: the connected one)."""
    real = databases.listing
    monkeypatch.setattr(databases, "listing",
                        lambda conn: [d for d in real(conn) if d["name"] in (names or (conn.info.dbname,))])


def db(name, *, belongs=True, closed=False, connected=()):
    return {"name": name, "oid": sum(map(ord, name)), "belongs": belongs, "closed": closed, "connected": list(connected)}


@pytest.mark.parametrize("others, refusal", [
    ([db("old", closed=True)], None),
    ([db("old", closed=True), db("unrelated", belongs=False)], None),
    ([db("unrelated", belongs=False, connected=["somebody"])], None),
    ([], None),
    ([db("old")], "old (oid 319) belongs to the environment too and is open"),
    ([db("old", closed=True, connected=["hyperchat_app"])], "still in use by hyperchat_app"),
])
def test_the_rule_for_the_other_databases(monkeypatch, others, refusal):
    monkeypatch.setattr(databases, "listing", lambda conn: [db("restored"), *others])
    conn = SimpleNamespace(info=SimpleNamespace(dbname="restored"))
    if refusal is None:
        assert [d["name"] for d in databases.require_only_open(conn)] == [d["name"] for d in others]
        return
    with pytest.raises(databases.WrongDatabase) as why:
        databases.require_only_open(conn)
    assert refusal in str(why.value)


@pytest.mark.parametrize("listed, refusal", [
    ([db("here", closed=True)], "is closed to the services"),
    ([db("here", belongs=False)], "does not belong"),
    ([], "one of PostgreSQL's own databases"),
])
def test_the_rule_for_the_connected_database(monkeypatch, listed, refusal):
    monkeypatch.setattr(databases, "listing", lambda conn: listed)
    with pytest.raises(databases.WrongDatabase, match=re.escape(refusal)):
        databases.require_only_open(SimpleNamespace(info=SimpleNamespace(dbname="here")))


def test_every_role_the_repository_makes_is_recognised_by_the_listing():
    """The rule goes by the prefix. A role with another one, made by roles.sql, a migration, a deploy script or the
    application, must fail here."""
    roles = (REPO / "deploy/postgres/roles.sql").read_text(encoding="utf-8")
    listed = re.findall(r"^\s+\('([^']+)',\s+(?:true|false)\)", roles, re.M)
    assert len(listed) >= 17 and all(n.startswith("hyperchat") for n in listed)
    assert roles.count("CREATE ROLE") == 1 and "format('CREATE ROLE %I" in roles  # the names of that list, no others
    made = re.compile(r"\b(?:create|alter)\s+(?:role|user|group)\s+(?:if\s+not\s+exists\s+)?[\"']?([^\s\"';]+)|(createuser)", re.I)
    allowed = {("roles.sql", "%I"), ("0008_auth_invites.py", "in")}  # the list above; a sentence in a docstring
    seen = 0
    for top in ("database", "deploy", "backend/app"):
        for f in (REPO / top).rglob("*"):
            if f.suffix not in (".sql", ".py", ".sh") or "tests" in f.parts:
                continue
            for name, tool in made.findall(f.read_text(encoding="utf-8")):
                seen += 1
                assert (f.name, name) in allowed or name.startswith("hyperchat"), f"{f.name}: {name or tool}"
    assert seen >= 30


def test_no_option_or_setting_can_wave_a_database_through():
    for module in ("databases", "sessions", "obs_links", "links", "rights"):
        text = (REPO / f"backend/app/backup/{module}.py").read_text(encoding="utf-8")
        assert not re.search(r"\bos\b|getenv|get_settings", text), module
        assert set(re.findall(r'add_argument\("(--[a-z0-9-]+)"', text)) <= {
            "--dsn", "--confirm-database", "--check-only", "--set-before-0063",
            *(["--partner-key"] if module == "links" else [])}, module  # names one more thing to end


@requires_db
def test_the_databases_of_the_environment_as_postgresql_answers(monkeypatch, capsys):
    _, port = target()
    user, tag = os.environ.get("PGUSER", "postgres"), f"hc_restorecheck_{secrets.token_hex(4)}"
    new, old, apart, public, owned = (f"{tag}_{n}" for n in ("new", "old", "apart", "public", "owned"))
    names = (new, old, apart, public, owned)
    kept = f"{tag}_kept"  # the old database's name after the switch
    visitor = f"{tag}_visitor"  # a login role that is not HyperChat's

    def connect(name, role=user):
        return psycopg.connect(host=PG_HOST, port=port, user=role, dbname=name, autocommit=True)

    def main(name, module=sessions):
        code = module.main(["--dsn", f"host={PG_HOST} port={port} user={user} dbname={name}", "--confirm-database", name,
                            "--check-only"])
        return code, capsys.readouterr()

    with connect("postgres") as admin:
        try:
            for name in names:
                admin.execute(f'CREATE DATABASE "{name}"' + ("" if name in (apart, public) else " OWNER hyperchat_owner"))
            for name in (new, old, apart, owned):
                admin.execute(f'REVOKE ALL ON DATABASE "{name}" FROM PUBLIC')
            for name in (new, old):
                admin.execute(f'GRANT CONNECT ON DATABASE "{name}" TO hyperchat_app')

            admin.execute(f'CREATE ROLE "{visitor}" LOGIN')
            admin.execute(f'GRANT CONNECT ON DATABASE "{apart}" TO "{visitor}"')

            def hyperchat(name):
                return [r for r in listed[name]["may_connect"] if r.startswith("hyperchat")]

            listed = {d["name"]: d for d in databases.listing(admin)}
            assert not {"postgres", "template0", "template1"} & set(listed)  # by number, not by name
            assert {n: listed[n]["belongs"] for n in names} == {new: True, old: True, apart: False, public: True,
                                                                owned: True}
            assert hyperchat(new) == ["hyperchat_app"] and hyperchat(owned) == [] and "hyperchat_app" in hyperchat(public)
            assert visitor in listed[apart]["may_connect"] and visitor not in listed[new]["may_connect"]  # shown, not ours
            assert not any(listed[n]["closed"] for n in names)

            only(monkeypatch, new, old, apart, kept)
            with connect(old, "hyperchat_app") as service:
                for module in (sessions, obs_links):
                    code, (out, err) = main(new, module)
                    assert code == 2 and out == "" and f"{old} (oid {listed[old]['oid']}) belongs" in err, err
                admin.execute(f'ALTER DATABASE "{old}" CONNECTION LIMIT 0')
                assert service.execute("SELECT 1").fetchone() == (1,)  # an open connection stays ...
                with pytest.raises(psycopg.OperationalError):
                    connect(old, "hyperchat_app")  # ... a new one is refused
                code, (out, err) = main(new)
                assert code == 2 and out == "" and "still in use by hyperchat_app" in err
                service_pid = service.info.backend_pid
            for _ in range(100):  # the server ends the backend a moment after the client has gone
                if not admin.execute("SELECT 1 FROM pg_stat_activity WHERE pid = %s", (service_pid,)).fetchone():
                    break
                admin.execute("SELECT pg_sleep(0.05)")

            for module in (sessions, obs_links):  # the closed one is never the target
                code, (out, err) = main(old, module)
                assert code == 2 and out == "" and "the connected one, is closed to the services" in err
                assert f"{new} (oid {listed[new]['oid']}) belongs" in err
            code, (out, err) = main(new)  # now only the empty database itself is wrong
            assert code == 2 and "public.sessions" in err and "oid" not in err
            code, (out, err) = main(new, obs_links)
            assert code == 2 and "public.obs_tokens" in err and "oid" not in err

            with connect(new) as conn:
                conn.execute("CREATE TABLE public.sessions (revoked_at timestamptz)")
                conn.execute("CREATE TABLE public.agency_sessions (revoked_at timestamptz)")
            code, (out, err) = main(new)
            assert code == 0 and f'"name": "{old}"' in out and f'"name": "{apart}"' in out, err
            code, (out, err) = main(apart)
            assert code == 2 and "does not belong to the HyperChat environment" in err

            # the switch: a rename moves neither the oid nor the closing
            admin.execute(f'ALTER DATABASE "{old}" RENAME TO "{kept}"')
            admin.execute(f'ALTER DATABASE "{new}" RENAME TO "{old}"')
            after = {d["name"]: d for d in databases.listing(admin)}
            assert set(after) == {old, apart, kept}
            assert after[kept]["oid"] == listed[old]["oid"] and after[kept]["closed"] and after[kept]["belongs"]
            assert after[old]["oid"] == listed[new]["oid"] and not after[old]["closed"]
            with pytest.raises(psycopg.OperationalError):
                connect(kept, "hyperchat_app")
            code, (out, err) = main(old)
            assert code == 0 and f'"name": "{old}", "oid": {listed[new]["oid"]}' in out and f'"name": "{kept}"' in out, err
            # giving up the restore opens it again: its new name does not hide it from the rule
            admin.execute(f'ALTER DATABASE "{kept}" CONNECTION LIMIT -1')
            for module in (sessions, obs_links):
                code, (out, err) = main(old, module)
                assert code == 2 and out == "" and f"{kept} (oid {listed[old]['oid']}) belongs" in err, err
            with connect(kept, "hyperchat_app") as service:
                assert service.execute("SELECT 1").fetchone() == (1,)
        finally:
            for name in (*names, kept):
                admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            admin.execute(f'DROP ROLE IF EXISTS "{visitor}"')


@requires_db
def test_the_flag_for_an_older_set_is_refused_from_that_migration_on(monkeypatch, capsys):
    _, port = target()
    user, name = os.environ.get("PGUSER", "postgres"), f"hc_restorecheck_{secrets.token_hex(6)}"
    dsn = f"host={PG_HOST} port={port} user={user} dbname={name}"
    only(monkeypatch)
    with psycopg.connect(host=PG_HOST, port=port, user=user, dbname="postgres", autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}" OWNER hyperchat_owner')
        try:
            with psycopg.connect(dsn, autocommit=True) as conn:
                conn.execute("CREATE TABLE public.sessions (revoked_at timestamptz)")
                conn.execute("INSERT INTO public.sessions VALUES (NULL)")
                for migration in (None, "0063", "0121", "0062"):  # None: no migration number at all
                    if migration == "0063":
                        conn.execute("CREATE TABLE public.alembic_version AS SELECT ''::text AS version_num")
                    if migration:
                        conn.execute("UPDATE public.alembic_version SET version_num = %s", (migration,))
                    code = sessions.main(["--dsn", dsn, "--confirm-database", name, "--set-before-0063"])
                    out, err = capsys.readouterr()
                    ended = conn.execute("SELECT revoked_at IS NOT NULL FROM public.sessions").fetchone()[0]
                    if migration == "0062":
                        assert code == 0 and ended
                    else:
                        assert code == 2 and out == "" and "--set-before-0063 does not apply" in err and not ended, err
        finally:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
