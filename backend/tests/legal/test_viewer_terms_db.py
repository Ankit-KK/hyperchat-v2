"""Migration 0092 in the database (L-C), on a FRESH copy at head (verify_db): the donation intent's Viewer Interaction
Terms record, the operator switch, and what stays untouched (existing intents, later attempts, every other column)."""

import hashlib
import os
import secrets
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

OWNER, APP = "hyperchat_owner", "hyperchat_app"
NOW = datetime.now(UTC)
RUNTIME = ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_readonly",
           "hyperchat_stepup")


@pytest.fixture
def vdb(verify_db):
    @contextmanager
    def connect(role: str = OWNER):
        conn = psycopg.connect(make_conninfo(os.environ["HYPERCHAT_TEST_VERIFY_ADMIN"], dbname=verify_db),
                               autocommit=True)
        try:
            conn.execute(f"SET ROLE {role}")
            yield conn
        finally:
            conn.close()
    return connect


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def publish(c, key, version, effective):
    c.execute("SELECT public.legal_document_publish(%s, %s, %s, %s, %s, %s, %s, true, 'test-operator')",
              (key, version, sha(f"{key}:{version}"), "/" + key.replace("_", "-"), "b" * 40,
               effective - timedelta(days=1), effective))


def creator(c) -> str:
    return str(c.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, status, kyc_track) "
                         "VALUES (%s, 'V', 'active', 'legacy') RETURNING id", ("vt" + secrets.token_hex(4),)
                         ).fetchone()[0])


def intent(c, sid, version=None, digest=None, **extra) -> str:
    cols = {"streamer_id": sid, "status_token_hash": "0" * 64, "country_source": "test",
            "viewer_terms_version": version, "viewer_terms_sha256": digest, **extra}
    return str(c.execute(f"INSERT INTO public.donation_intents ({', '.join(cols)}) VALUES "
                         f"({', '.join(['%s'] * len(cols))}) RETURNING id", tuple(cols.values())).fetchone()[0])


def record(c, iid) -> tuple:
    return c.execute("SELECT i.viewer_terms_version, i.viewer_terms_sha256, d.document_key, "
                     "i.viewer_terms_accepted_at > now() - interval '1 minute' FROM public.donation_intents i "
                     "LEFT JOIN public.legal_documents d ON d.id = i.viewer_terms_document_id WHERE i.id = %s",
                     (iid,)).fetchone()


def switch(c, on: bool):
    c.execute("SELECT public.legal_set_viewer_terms_required(%s, 'test-operator', 'test reference')", (on,))


@contextmanager
def role(c, name):
    c.execute(f"SET ROLE {name}")
    try:
        yield
    finally:
        c.execute(f"SET ROLE {OWNER}")


def test_off_by_default_an_intent_without_a_confirmation_is_created_as_before(vdb):
    with vdb() as c:
        sid = creator(c)
        assert c.execute("SELECT count(*) FROM public.legal_viewer_terms_switch").fetchone()[0] == 0
        with role(c, APP):
            old = intent(c, sid)  # nothing published, switch off: as before 0092
        assert record(c, old) == (None, None, None, None)
        publish(c, "viewer_terms", "v1", NOW - timedelta(days=2))
        assert record(c, old) == (None, None, None, None)  # nothing backfilled
        with role(c, APP):
            assert record(c, intent(c, sid)) == (None, None, None, None)


def test_a_confirmation_must_name_the_current_version_and_the_server_stamps_it(vdb):
    with vdb() as c:
        sid = creator(c)
        with role(c, APP), pytest.raises(psycopg.Error) as refused:  # nothing published yet
            intent(c, sid, "v1", sha("viewer_terms:v1"))
        assert refused.value.sqlstate == "HCL03"
        publish(c, "viewer_terms", "v1", NOW - timedelta(days=2))
        publish(c, "viewer_terms", "v2", NOW + timedelta(days=5))  # published, not yet in effect
        with role(c, APP):
            for version, digest in (("v0", sha("viewer_terms:v1")), ("v1", sha("another")),
                                    ("v2", sha("viewer_terms:v2")), ("v1", None), (None, sha("viewer_terms:v1"))):
                with pytest.raises(psycopg.Error) as refused:
                    intent(c, sid, version, digest)
                assert refused.value.sqlstate in ("HCL03", "23514"), (version, digest)
            # a client-chosen document id or time is overwritten by the registry row and the server's clock
            doc = c.execute("SELECT id FROM public.legal_documents WHERE version = 'v2'").fetchone()[0]
            iid = intent(c, sid, "v1", sha("viewer_terms:v1"), viewer_terms_document_id=doc,
                         viewer_terms_accepted_at=datetime(2000, 1, 1, tzinfo=UTC))
        assert record(c, iid) == ("v1", sha("viewer_terms:v1"), "viewer_terms", True)


def test_the_switch_requires_a_confirmation_for_new_intents_only(vdb):
    with vdb() as c:
        sid = creator(c)
        with pytest.raises(psycopg.errors.CheckViolation, match="publish one first"):
            switch(c, True)
        with role(c, APP):
            started = intent(c, sid)  # a payment started before the rule is on
        publish(c, "viewer_terms", "v1", NOW - timedelta(days=2))
        switch(c, True)
        with role(c, APP):
            with pytest.raises(psycopg.Error) as refused:
                intent(c, sid)
            assert refused.value.sqlstate == "HCL02"
            accepted = intent(c, sid, "v1", sha("viewer_terms:v1"))
        assert record(c, started) == (None, None, None, None)  # the earlier intent keeps its (absent) record
        assert record(c, accepted)[:3] == ("v1", sha("viewer_terms:v1"), "viewer_terms")
        # every column but the record may still change (the owner's IP purge), the record never, not even the owner's
        c.execute("UPDATE public.donation_intents SET ip_hash = NULL WHERE id = %s", (accepted,))
        for change in ("viewer_terms_version = 'v9'", "viewer_terms_accepted_at = now() - interval '1 day'",
                       "viewer_terms_version = NULL, viewer_terms_sha256 = NULL, viewer_terms_document_id = NULL, "
                       "viewer_terms_accepted_at = NULL"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match="never changes"):
                c.execute(f"UPDATE public.donation_intents SET {change} WHERE id = %s", (accepted,))
        switch(c, False)
        with role(c, APP):
            assert record(c, intent(c, sid)) == (None, None, None, None)
        assert c.execute("SELECT array_agg(required ORDER BY id) FROM public.legal_viewer_terms_switch"
                         ).fetchone()[0] == [True, False]
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
            c.execute("DELETE FROM public.legal_viewer_terms_switch")


def test_runtime_roles_cannot_flip_the_switch_or_bypass_the_trigger(vdb):
    with vdb() as c:
        publish(c, "viewer_terms", "v1", NOW - timedelta(days=2))
    for name in RUNTIME:
        with vdb(name) as c:
            for stmt in ("SELECT public.legal_set_viewer_terms_required(true, 'x', 'y')",
                         "INSERT INTO public.legal_viewer_terms_switch (required, changed_by, approval_reference) "
                         "VALUES (false, 'x', 'y')",
                         "ALTER TABLE public.donation_intents DISABLE TRIGGER donation_intents_viewer_terms_guard"):
                with pytest.raises((psycopg.errors.InsufficientPrivilege, psycopg.errors.UndefinedFunction)):
                    c.execute(stmt)
    with vdb(APP) as c:
        assert c.execute("SELECT count(*) FROM public.legal_viewer_terms_switch").fetchone()[0] == 0  # may read
