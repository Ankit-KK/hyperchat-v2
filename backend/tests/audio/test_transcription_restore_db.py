"""Migration 0116 after a restore: no allowance comes back (docs/backup-recovery.md, "Transcription after a restore").
Real dumps into new databases on the test server, and a private cluster for a promotion and a copy of the data files."""

import importlib.util
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest

from tests import integration
from tests.audio.test_reversed_transcription_db import claimed, voice  # noqa: F401
from tests.audio.test_transcription_allowance_db import RESERVE, ask, calls, requests, restart
from tests.backup.test_restore_check import _pg_bin, _server_major
from tests.integration import PG_HOST, db, fixture_db, make_donation, make_streamer, requires_db, target
from tests.jobs.test_jobs_db import JobQueue, factory, run, tx_client  # noqa: F401

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
REPO = Path(__file__).resolve().parents[3]
ADMIN = os.environ.get("PGUSER", "postgres")


@pytest.fixture(scope="module")
def migration():
    (path,) = (REPO / "database" / "migrations" / "versions").glob("0116_*.py")
    spec = importlib.util.spec_from_file_location("m0116", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def pg_bin():
    major = _server_major()
    found = _pg_bin(major)
    if found is None:
        pytest.skip(f"no PostgreSQL {major} binaries matching the test server (pg_dump, initdb)")
    return found


@pytest.fixture
def restores(pg_bin, tmp_path, monkeypatch):
    port, made = target()[1], []
    conn = ["-h", PG_HOST, "-p", str(port), "-U", ADMIN]

    def admin():
        return psycopg.connect(host=PG_HOST, port=port, user=ADMIN, dbname="postgres", autocommit=True)

    def tool(name: str, *argv) -> None:
        r = subprocess.run([str(pg_bin / name), *map(str, argv)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[-800:]

    class Restores:
        def dump(self, database: str) -> Path:
            archive = tmp_path / f"{secrets.token_hex(4)}.dump"
            tool("pg_dump", *conn, "-Fc", "-f", archive, database)
            return archive

        def restore(self, archive: Path, database: str, *flags: str) -> None:
            tool("pg_restore", "--exit-on-error", *flags, *conn, "-d", database, archive)

        def into_new(self, archive: Path) -> str:
            made.append(f"hc_tx_{secrets.token_hex(4)}")
            with admin() as c:
                c.execute(f'CREATE DATABASE "{made[-1]}" OWNER hyperchat_owner')
            self.restore(archive, made[-1])
            return made[-1]

        def use(self, database: str) -> None:
            """db(), fixture_db() and factory() now open this database."""
            monkeypatch.setattr(integration, "TARGET", f"{database}:{port}")

        def alembic(self, database: str, *command: str) -> None:
            r = subprocess.run([sys.executable, "-m", "alembic", *command], cwd=REPO / "database", text=True,
                               capture_output=True, env={**os.environ, "HYPERCHAT_MIGRATION_DSN": "postgresql+psycopg://"
                               f"hyperchat_migrator@/{database}?host={PG_HOST}&port={port}"})
            assert r.returncode == 0, r.stderr[-800:]
    yield Restores()
    monkeypatch.undo()  # the other fixtures clean up the test database, not a restored one
    with admin() as c:
        for name in made:
            c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def state() -> dict:
    with fixture_db() as conn:
        return conn.execute("SELECT public.transcription_state()").fetchone()[0]


def new_voice_donation() -> str:
    did = make_donation(make_streamer("authtest-after-" + secrets.token_hex(4)), 100, moderation="approved")
    with fixture_db() as conn:
        conn.execute("UPDATE public.donations SET voice_message_url = 'https://media.example.test/v.webm' WHERE id = %s",
                     (did,))
    return did


def stopped_until_the_restart_and_old_donations_refused_for_good(old: str) -> None:
    assert state()["stopped"] is True and ask(old) == ["stopped"] and ask(new_voice_donation()) == ["stopped"]
    restart()
    after = state()
    assert after["stopped"] is False and after["donations_after"] == 0 and ask(old) == ["too_old"]
    assert ask(new_voice_donation()) == ["accepted"]  # only what arrives after the line


def test_a_set_with_0116_that_is_older_than_the_latest_calls(tx_client, voice, restores):  # noqa: F811
    """The set knows 1 of 3 calls; calls made after it are lost with the old database."""
    _, did, *_ = voice
    ask(did)
    job = claimed(did)
    assert run(JobQueue(factory()).finish(job, "failed", result=None, last_error="provider_timeout"))
    assert ask(new_voice_donation()) == ["accepted"]  # a job that waits at the time of the set
    restores.use(restores.into_new(restores.dump(target()[0])))
    assert len(calls(did)) == requests(did) == 1  # the set's own records came back
    waiting = run(JobQueue(factory()).claim("w", ["transcription"]))
    with db() as conn:
        assert conn.execute(RESERVE, (waiting.id, waiting.claim_no)).fetchone()[0] == {"result": "stopped"}
    stopped_until_the_restart_and_old_donations_refused_for_good(did)
    with db() as conn:
        assert conn.execute(RESERVE, (waiting.id, waiting.claim_no)).fetchone()[0] == {"result": "too_old"}
    assert len(calls(did)) == 1


def test_a_set_from_before_0116_that_is_upgraded(tx_client, voice, restores, migration):  # noqa: F811
    """No records at all in the set: without the stop every old donation would start at zero."""
    _, did, *_ = voice
    before = restores.into_new(restores.dump(target()[0]))
    restores.use(before)
    with fixture_db() as conn, conn.transaction():  # this copy only: earlier tests' proofs, which 0117 refuses to drop
        conn.execute("ALTER TABLE public.stepup_actor_records DISABLE TRIGGER USER")
        conn.execute("DELETE FROM public.stepup_actor_records")
        conn.execute("ALTER TABLE public.stepup_actor_records ENABLE TRIGGER USER")
    restores.alembic(before, "downgrade", migration.down_revision)  # nothing is recorded yet, so it may
    restored = restores.into_new(restores.dump(before))
    restores.use(restored)
    with fixture_db() as conn:
        assert conn.execute("SELECT to_regclass('public.transcription_calls')").fetchone()[0] is None
    restores.alembic(restored, "upgrade", "0116")
    assert state()["restarted_at"] is None
    stopped_until_the_restart_and_old_donations_refused_for_good(did)


def test_a_clean_restore_into_the_same_database(tx_client, voice, restores):  # noqa: F811
    """pg_restore --clean: the same server and database, but the tables are new ones."""
    _, did, *_ = voice
    name = restores.into_new(restores.dump(target()[0]))
    restores.use(name)
    restart()
    assert state()["stopped"] is False
    restores.restore(restores.dump(name), name, "--clean", "--if-exists")
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.transcription_restarts").fetchone()[0] > 0
    assert state()["stopped"] is True
    restart()
    assert ask(did) == ["too_old"] and ask(new_voice_donation()) == ["accepted"]


# ── the same data files: a private cluster with 0116's own functions ────────

@pytest.fixture
def cluster(pg_bin):
    """Private clusters on Unix sockets, stopped and deleted afterwards."""
    if sys.platform == "win32":
        pytest.skip("needs a POSIX system")
    if os.geteuid() == 0 and not shutil.which("runuser"):
        pytest.skip("needs runuser as root")
    base, running = Path("/tmp") / f"hc-tx-{secrets.token_hex(4)}", set()  # short: a socket path is limited
    base.mkdir(mode=0o700)
    as_user = []
    if os.geteuid() == 0:
        shutil.chown(base, "nobody")
        as_user = ["runuser", "-u", "nobody", "--"]

    class Cluster:
        def run(self, *argv) -> None:
            subprocess.run([*as_user, *map(str, argv)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           cwd="/tmp", timeout=120)

        def init(self, name: str) -> Path:
            self.run(pg_bin / "initdb", "-D", base / name, "-U", "postgres", "-A", "trust", "--no-sync")
            return base / name

        def start(self, data: Path) -> None:
            self.run(pg_bin / "pg_ctl", "-D", data, "-l", data / "log", "-w", "-o",
                     f"-c listen_addresses='' -c unix_socket_directories={data} -c fsync=off", "start")
            running.add(data)

        def stop(self, data: Path) -> None:
            self.run(pg_bin / "pg_ctl", "-D", data, "-m", "fast", "-w", "stop")
            running.discard(data)

        def copy(self, data: Path, name: str) -> Path:
            self.run("cp", "-a", data, base / name)
            return base / name

        def connect(self, data: Path) -> psycopg.Connection:
            return psycopg.connect(f"host={data} user=postgres dbname=postgres", autocommit=True)
    c = Cluster()
    yield c
    for data in list(running):
        c.stop(data)
    shutil.rmtree(base)


@pytest.fixture
def copied(cluster, migration):
    """copied(name): a stopped copy of a cluster in which transcription runs and one donation is eligible."""
    data = cluster.init("first")
    cluster.start(data)
    with cluster.connect(data) as conn:
        conn.execute("CREATE TABLE public.donations (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), "
                     "created_at timestamptz NOT NULL DEFAULT now())")
        for sql in (migration.TABLES_SQL, migration.DATABASE_SQL, migration.BLOCK_SQL, migration.RESTART_SQL):
            conn.execute(sql)
        conn.execute("SELECT public.transcription_restart()")
        conn.execute("INSERT INTO public.donations DEFAULT VALUES")
        assert block(conn) is None
        identity = conn.execute("SELECT public.transcription_database()").fetchone()[0].split(":")
    cluster.stop(data)
    return lambda name: (cluster.copy(data, name), identity)


def block(conn) -> str | None:
    return conn.execute("SELECT public.transcription_block((SELECT max(created_at) FROM public.donations))").fetchone()[0]


def test_a_promotion_stops_it_at_once_without_waiting_for_a_checkpoint(cluster, copied):
    data, before = copied("standby")
    cluster.run("touch", data / "standby.signal")
    cluster.start(data)
    with cluster.connect(data) as conn:
        assert conn.execute("SELECT pg_is_in_recovery()").fetchone()[0] and block(conn) == "stopped"  # not readable yet
        # in one statement batch with the promotion: no checkpoint of ours in between
        assert conn.execute("SELECT pg_promote(true, 60)").fetchone()[0]
        now, control = conn.execute("SELECT public.transcription_database(), timeline_id FROM pg_control_checkpoint()"
                                    ).fetchone()
        print("directly after the promotion: identity", now.split(":")[3], "control file timeline", control)
        assert now.split(":")[:3] == before[:3] and now.split(":")[3] != before[3]
        assert block(conn) == "stopped"
        conn.execute("SELECT public.transcription_restart()")
        assert block(conn) == "too_old"


def test_a_copy_of_the_data_files_is_not_noticed_but_a_restart_still_blocks(cluster, copied):
    """The limit that the runbook covers: nothing inside the database tells a snapshot from the original."""
    data, _ = copied("snapshot")
    cluster.start(data)
    with cluster.connect(data) as conn:
        assert block(conn) is None
        conn.execute("SELECT public.transcription_restart()")
        assert block(conn) == "too_old"
