"""Migration 0091 in the database: the registry, the records, their writers and the activation rule, on a FRESH copy
of the database at head (verify_db: an empty registry, nothing published), so registry rows never leak between tests.

Connections are the test cluster's admin plus SET ROLE (CI's HYPERCHAT_TEST_VERIFY_ADMIN), as the ledger tests do."""

import hashlib
import os
import secrets
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

OWNER, APP = "hyperchat_owner", "hyperchat_app"
RUNTIME = ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_readonly",
           "hyperchat_stepup")
CREATOR_KINDS = ("creator_terms", "privacy_policy", "refund_policy")
ACTION = {"creator_terms": "accepted", "privacy_policy": "acknowledged", "refund_policy": "acknowledged",
          "viewer_terms": "accepted"}
NOW = datetime.now(UTC)


@pytest.fixture
def ldb(verify_db):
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


def publish(c, key, version, effective, requires=True, published=None, text=None):
    return c.execute("SELECT public.legal_document_publish(%s, %s, %s, %s, %s, %s, %s, %s, 'test-operator')",
                     (key, version, sha(text or f"{key}:{version}"), "/" + key.replace("_", "-"), "b" * 40,
                      published or effective - timedelta(days=1), effective, requires)).fetchone()[0]


def publish_all(c, version="v1", effective=NOW - timedelta(days=30)):
    for key in CREATOR_KINDS:
        publish(c, key, version, effective)


def user(c, active=True) -> str:
    return str(c.execute("INSERT INTO public.users (email, role, is_active) VALUES (%s, 'streamer', %s) RETURNING id",
                         (f"legal-{secrets.token_hex(4)}@example.invalid", active)).fetchone()[0])


def session(c, uid, *, revoked=False, expired=False) -> str:
    later = NOW + (timedelta(days=-1) if expired else timedelta(days=1))
    return str(c.execute(
        "INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, absolute_expires_at, "
        "revoked_at) VALUES (%s, %s, 'x', %s, %s, %s) RETURNING id",
        (uid, secrets.token_hex(16), later, later, NOW if revoked else None)).fetchone()[0])


def record(c, uid, sid, key, version, *, action=None, digest=None, agent="legal-test/1.0"):
    return c.execute("SELECT public.legal_record(%s, %s, %s, %s, %s, %s, %s)",
                     (uid, sid, key, version, digest or sha(f"{key}:{version}"), action or ACTION[key],
                      agent)).fetchone()[0]


def status(c, uid, audience="creator") -> dict:
    return {r[0]: (r[2], r[7]) for r in c.execute("SELECT * FROM public.legal_status(%s, %s)", (uid, audience))}


def accept_all(c, uid, version="v1"):
    sid = session(c, uid)
    with ldb_role(c, APP):
        for key in CREATOR_KINDS:
            assert record(c, uid, sid, key, version) == "ok"


@contextmanager
def ldb_role(c, role):
    c.execute(f"SET ROLE {role}")
    try:
        yield
    finally:
        c.execute(f"SET ROLE {OWNER}")


def pending_creator(c, uid) -> str:
    slug = "legal" + secrets.token_hex(4)
    return str(c.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, user_id, status) "
                         "VALUES (%s, 'Legal Test', %s, 'pending') RETURNING id", (slug, uid)).fetchone()[0])


# ── what the migration writes, and what nothing writes ───────────────────────────────────────────────────────

def test_the_migration_writes_four_kinds_and_no_document_or_acceptance(ldb):
    with ldb() as c:
        assert c.execute("SELECT document_key, file_name, audience, action FROM public.legal_document_kinds "
                         "ORDER BY 1").fetchall() == [
            ("creator_terms", "terms-and-conditions.json", "creator", "accepted"),
            ("privacy_policy", "privacy-policy.json", "creator", "acknowledged"),
            ("refund_policy", "cancellation-refunds.json", "creator", "acknowledged"),
            ("viewer_terms", "viewer-terms.json", "viewer", "accepted")]
        assert c.execute("SELECT (SELECT count(*) FROM public.legal_documents), "
                         "(SELECT count(*) FROM public.legal_acceptances)").fetchone() == (0, 0)
        # no default can stand in for a choice: only the identity and the server's time have defaults
        assert c.execute("SELECT array_agg(attname::text ORDER BY attname) FROM pg_attribute WHERE attrelid = "
                         "'public.legal_acceptances'::regclass AND attnum > 0 AND (atthasdef OR attidentity <> '')"
                         ).fetchone()[0] == ["id", "recorded_at"]
        # an account, a legacy acceptance and a session create no record, and the legacy row counts for nothing
        uid = user(c)
        session(c, uid)
        c.execute("INSERT INTO public.terms_acceptances (user_id, accepted_version) VALUES (%s, '2026-07-03')", (uid,))
        publish_all(c)
        assert c.execute("SELECT count(*) FROM public.legal_acceptances").fetchone()[0] == 0
        assert status(c, uid) == {k: ("v1", False) for k in CREATOR_KINDS}


def test_an_empty_registry_and_a_missing_kind_refuse(ldb):
    with ldb() as c:
        uid = user(c)
        assert status(c, uid) == {k: (None, False) for k in CREATOR_KINDS}  # never "nothing to accept"
        sid = session(c, uid)
        with ldb_role(c, APP):
            assert record(c, uid, sid, "creator_terms", "v1") == "not_published"
        streamer = pending_creator(c, uid)
        assert c.execute("SELECT public.legal_activation_block(%s)", (streamer,)).fetchone()[0] == \
            "legal_acceptance_required"
        publish(c, "creator_terms", "v1", NOW - timedelta(days=3))
        publish(c, "privacy_policy", "v1", NOW - timedelta(days=3))
        with ldb_role(c, APP):
            assert record(c, uid, sid, "creator_terms", "v1") == "ok"
            assert record(c, uid, sid, "privacy_policy", "v1") == "ok"
        assert status(c, uid) == {"creator_terms": ("v1", True), "privacy_policy": ("v1", True),
                                  "refund_policy": (None, False)}  # one kind missing: still outstanding
        assert c.execute("SELECT public.legal_activation_block(%s)", (streamer,)).fetchone()[0] == \
            "legal_acceptance_required"


# ── the writer ───────────────────────────────────────────────────────────────────────────────────────────────

def test_record_checks_version_hash_action_and_a_live_session_of_that_account(ldb):
    with ldb() as c:
        publish_all(c)
        uid, other = user(c), user(c)
        live, revoked, expired, others = (session(c, uid), session(c, uid, revoked=True),
                                          session(c, uid, expired=True), session(c, other))
        with ldb_role(c, APP):
            assert record(c, uid, live, "creator_terms", "v0") == "version_mismatch"
            assert record(c, uid, live, "creator_terms", "v1", digest=sha("another text")) == "version_mismatch"
            assert record(c, uid, live, "creator_terms", "v1", action="acknowledged") == "wrong_action"
            assert record(c, uid, live, "privacy_policy", "v1", action="accepted") == "wrong_action"
            assert record(c, uid, live, "no_such_doc", "v1", action="accepted") == "unknown_document"
            for sid in (revoked, expired, others, str(secrets.token_hex(16)[:8]) + "-0000-0000-0000-000000000000"):
                assert record(c, uid, sid, "creator_terms", "v1") == "no_session"
        assert c.execute("SELECT count(*) FROM public.legal_acceptances").fetchone()[0] == 0
        with ldb_role(c, APP):
            assert record(c, uid, live, "creator_terms", "v1", agent="a" * 900) == "ok"
            assert record(c, uid, live, "creator_terms", "v1") == "already"
        row = c.execute("SELECT a.user_id::text, a.document_key, a.version, a.sha256, a.action, a.session_id::text, "
                        "length(a.user_agent), a.recorded_at > now() - interval '1 minute', a.document_id = d.id "
                        "FROM public.legal_acceptances a JOIN public.legal_documents d ON d.document_key = "
                        "a.document_key AND d.version = a.version").fetchall()
        assert row == [(uid, "creator_terms", "v1", sha("creator_terms:v1"), "accepted", live, 512, True, True)]
        c.execute("UPDATE public.users SET is_active = false WHERE id = %s", (uid,))
        with ldb_role(c, APP):
            assert record(c, uid, live, "privacy_policy", "v1") == "no_session"


def test_runtime_roles_cannot_write_records_or_documents_and_nobody_changes_them(ldb):
    with ldb() as c:
        publish_all(c)
        uid = user(c)
        accept_all(c, uid)
        doc = c.execute("SELECT id FROM public.legal_documents WHERE document_key = 'creator_terms'").fetchone()[0]
    for role in RUNTIME:
        with ldb(role) as c:
            for stmt, args in (
                ("INSERT INTO public.legal_acceptances (user_id, document_id, document_key, version, sha256, action, "
                 "session_id) VALUES (%s, %s, 'creator_terms', 'v1', %s, 'accepted', gen_random_uuid())",
                 (uid, doc, sha("creator_terms:v1"))),
                ("UPDATE public.legal_acceptances SET recorded_at = now()", None),
                ("DELETE FROM public.legal_acceptances", None),
                ("INSERT INTO public.legal_documents (document_key, version, sha256, public_path, website_commit, "
                 "published_at, effective_at, requires_acceptance, recorded_by) VALUES ('creator_terms', 'v9', %s, "
                 "'/x', %s, now(), now(), true, 'x')", (sha("x"), "c" * 40)),
                ("UPDATE public.legal_documents SET requires_acceptance = false", None),
                ("DELETE FROM public.legal_document_kinds", None),
                ("SELECT public.legal_document_publish('creator_terms', 'v9', %s, '/x', %s, now(), now(), true, 'x')",
                 (sha("x"), "c" * 40)),
                ("INSERT INTO public.terms_acceptances (user_id, accepted_version) VALUES (%s, 'x')", (uid,)),
                ("UPDATE public.terms_acceptances SET user_agent = 'x'", None),
                ("DELETE FROM public.terms_acceptances", None),
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute(stmt, args)
            if role != APP:  # the API's role is the only one that may record or read the status
                for fn in ("SELECT public.legal_status(gen_random_uuid(), 'creator')",
                           "SELECT public.legal_record(gen_random_uuid(), gen_random_uuid(), 'a', 'b', 'c', 'd', 'e')"):
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        c.execute(fn)
    with ldb() as c:  # the owner too: append-only by trigger
        for stmt in ("UPDATE public.legal_acceptances SET user_agent = 'x'", "DELETE FROM public.legal_acceptances",
                     "TRUNCATE public.legal_acceptances CASCADE", "UPDATE public.legal_documents SET version = 'x'",
                     "DELETE FROM public.legal_documents", "UPDATE public.legal_document_kinds SET action = 'accepted'",
                     "TRUNCATE public.legal_document_kinds CASCADE"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
                c.execute(stmt)
        assert c.execute("SELECT count(*) FROM public.legal_acceptances").fetchone()[0] == 3
        # records and legacy history outlive no account silently: the account cannot be deleted
        c.execute("INSERT INTO public.terms_acceptances (user_id, accepted_version) VALUES (%s, 'old')", (uid,))
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            c.execute("DELETE FROM public.users WHERE id = %s", (uid,))
        other = user(c)
        c.execute("INSERT INTO public.terms_acceptances (user_id, accepted_version) VALUES (%s, 'old')", (other,))
        with pytest.raises(psycopg.errors.ForeignKeyViolation):  # was ON DELETE CASCADE before 0091
            c.execute("DELETE FROM public.users WHERE id = %s", (other,))


# ── publishing and versions ──────────────────────────────────────────────────────────────────────────────────

def test_publishing_keeps_history_in_order(ldb):
    with ldb() as c:
        with pytest.raises(psycopg.errors.CheckViolation, match="must require acceptance"):
            publish(c, "creator_terms", "v1", NOW - timedelta(days=10), requires=False)
        publish(c, "creator_terms", "v1", NOW - timedelta(days=10))
        for at in (NOW - timedelta(days=10), NOW - timedelta(days=11)):
            with pytest.raises(psycopg.errors.CheckViolation, match="history is never reordered"):
                publish(c, "creator_terms", "v2", at)
        with pytest.raises(psycopg.errors.UniqueViolation):
            publish(c, "creator_terms", "v1", NOW - timedelta(days=5))
        # the same text again under a new version is allowed (the website may go back to an earlier text)
        publish(c, "creator_terms", "v2", NOW - timedelta(days=5), text="creator_terms:v1")
        for bad in ({"published": NOW}, ):  # effective before published
            with pytest.raises(psycopg.errors.CheckViolation):
                publish(c, "creator_terms", "v3", NOW - timedelta(days=1), **bad)


def test_a_version_that_needs_acceptance_asks_again_and_a_correction_keeps_records(ldb):
    with ldb() as c:
        publish_all(c, effective=NOW - timedelta(days=30))
        uid = user(c)
        accept_all(c, uid)
        sid = session(c, uid)
        assert all(ok for _, ok in status(c, uid).values())
        # a correction: the current version moves, the old record stays valid, the old version cannot be recorded
        publish(c, "creator_terms", "v2", NOW - timedelta(days=20), requires=False)
        assert status(c, uid)["creator_terms"] == ("v2", True)
        with ldb_role(c, APP):
            assert record(c, uid, sid, "creator_terms", "v1") == "version_mismatch"
            assert record(c, uid, sid, "creator_terms", "v2") == "ok"  # a later version is valid too
        # a future version that needs acceptance counts only once effective
        publish(c, "creator_terms", "v3", NOW + timedelta(days=10))
        assert status(c, uid)["creator_terms"] == ("v2", True)
        with ldb_role(c, APP):
            assert record(c, uid, sid, "creator_terms", "v3") == "version_mismatch"
        # an effective version that needs acceptance asks again
        publish(c, "privacy_policy", "v2", NOW - timedelta(days=1))
        assert status(c, uid)["privacy_policy"] == ("v2", False)
        streamer = pending_creator(c, uid)
        assert c.execute("SELECT public.legal_activation_block(%s)", (streamer,)).fetchone()[0] == \
            "legal_acceptance_required"
        with ldb_role(c, APP):
            assert record(c, uid, sid, "privacy_policy", "v2") == "ok"
        assert all(ok for _, ok in status(c, uid).values())
        assert c.execute("SELECT public.legal_activation_block(%s)", (streamer,)).fetchone()[0] is None
        # the viewer kind is another audience: never part of the creator gate
        assert status(c, uid, "viewer") == {"viewer_terms": (None, False)}


# ── the activation rule ──────────────────────────────────────────────────────────────────────────────────────

def test_only_a_first_activation_needs_the_owners_records(ldb):
    with ldb() as c:
        publish_all(c)
        owner = user(c)
        streamer = pending_creator(c, owner)
        with pytest.raises(psycopg.Error, match="accepted the current legal documents") as refused:
            c.execute("UPDATE public.streamers SET status = 'active' WHERE id = %s", (streamer,))
        assert refused.value.sqlstate == "HCL01"
        ownerless = pending_creator(c, None)
        with pytest.raises(psycopg.Error) as refused:
            c.execute("UPDATE public.streamers SET status = 'active' WHERE id = %s", (ownerless,))
        assert refused.value.sqlstate == "HCL01"
        assert c.execute("SELECT public.legal_activation_block(%s)", (ownerless,)).fetchone()[0] == "no_owner"
        # an existing active creator: never deactivated, suspended and reactivated without any record
        active = str(c.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, user_id, status, kyc_track, "
                               "kyc_baseline_owner_id) VALUES (%s, 'Old', %s, 'active', 'legacy', %s) RETURNING id",
                               ("legal" + secrets.token_hex(4), owner, owner)).fetchone()[0])
        c.execute("UPDATE public.streamers SET status = 'suspended' WHERE id = %s", (active,))
        c.execute("UPDATE public.streamers SET status = 'active' WHERE id = %s", (active,))
        c.execute("UPDATE public.streamers SET streamer_name = 'Renamed' WHERE id = %s", (streamer,))  # not a status
        accept_all(c, owner)
        c.execute("UPDATE public.streamers SET status = 'active' WHERE id = %s", (streamer,))
        assert c.execute("SELECT status FROM public.streamers WHERE id = %s", (streamer,)).fetchone()[0] == "active"


def test_the_onboarding_rule_reports_the_legal_block_last(ldb):
    with ldb() as c:
        publish_all(c)
        owner = user(c)
        streamer = pending_creator(c, owner)
        block = c.execute("SELECT public.onboarding_activation_block(%s)", (streamer,)).fetchone()[0]
        assert block == "not_application_created"  # every earlier condition still answers first
        src = c.execute("SELECT prosrc FROM pg_proc WHERE oid = 'public.onboarding_activation_block(uuid)'::regprocedure"
                        ).fetchone()[0]
        assert src.index("'background_missing'") < src.index("legal_activation_block") < src.index("END")
        assert c.execute("SELECT proacl::text[] FROM pg_proc WHERE oid = "
                         "'public.onboarding_activation_block(uuid)'::regprocedure").fetchone()[0] == [
            "hyperchat_owner=X/hyperchat_owner", "hyperchat_app=X/hyperchat_owner"]
