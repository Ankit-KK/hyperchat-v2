"""Which databases on this PostgreSQL server belong to the HyperChat environment, and which one a restore step may work
on (docs/backup-recovery.md, "Which databases belong to the environment").

A database belongs to it when a HyperChat role owns it or a HyperChat login role may connect to it. PostgreSQL answers
that: there is no list of names and no option. A restore step works on one database while every other database of the
environment is closed to the services (connection limit 0) and none of them is connected to it.
"""

import psycopg
from psycopg.rows import dict_row

# The runbook gives the operator this same text for psql (tests/backup/test_restore_check.py compares them).
# Below 16384 are the databases PostgreSQL itself makes (postgres, template0, template1); it gives no other database such
# a number, whatever its name. Limit -2: the remains of an interrupted DROP DATABASE, which nobody can open.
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


class WrongDatabase(Exception):
    """This is not the one open database of the environment. The text names every database that is in the way."""


def identity(conn: psycopg.Connection) -> dict:
    """Which database this is: a rename changes the name, never the oid."""
    name, oid, versioned = conn.execute(
        "SELECT datname, oid::bigint, to_regclass('public.alembic_version') IS NOT NULL "
        "FROM pg_database WHERE datname = current_database()").fetchone()
    row = conn.execute("SELECT version_num FROM public.alembic_version").fetchone() if versioned else None
    return {"name": name, "oid": oid, "migration": row[0] if row else None}


def listing(conn: psycopg.Connection) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(LISTING).fetchall()


def require_only_open(conn: psycopg.Connection) -> list[dict]:
    """The other databases of the server, as the step's answer shows them; WrongDatabase unless the connected one is the
    only open database of the environment."""
    here = conn.info.dbname
    this, others, wrong = None, [], []
    for db in listing(conn):
        label = f"{db['name']} (oid {db['oid']})"
        if db["name"] == here:
            this = db
            if not db["belongs"]:
                wrong.append(f"{label}, the connected one, does not belong to the HyperChat environment")
            elif db["closed"]:
                wrong.append(f"{label}, the connected one, is closed to the services: it is not the restored one")
            continue
        others.append({k: db[k] for k in ("name", "oid", "belongs", "closed")})
        if db["belongs"] and not db["closed"]:
            wrong.append(f"{label} belongs to the environment too and is open to the services")
        elif db["belongs"] and db["connected"]:
            wrong.append(f"{label} is closed, but still in use by {', '.join(db['connected'])}")
    if this is None:
        wrong.append(f"{here}, the connected one, is one of PostgreSQL's own databases")
    if wrong:
        raise WrongDatabase("; ".join(wrong))
    return others
