"""The DEV smoke suite's own rules (tests/e2e/smoke_policy.py): migration heads, the rehearsal's strict PASS / FAIL /
BLOCKED reporting, the admin MFA expectations without a verifier, production refusals, and the cleanup (fakes, and a
disposable database for the 0024 admin-fixture rule). Nothing here touches DEV or production."""

import os
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests" / "e2e"))
import smoke_policy as sp  # noqa: E402
from app.payments import verify  # noqa: E402
from tests.integration import db, fixture_db, requires_db, target  # noqa: E402

GOOD_STATUS = {"enforcement": "draft", "aal": 1, "mfa_required": False, "verifier": "not_configured",
               "credentials": None}


# ── migration heads ─────────────────────────────────────────────────────────────

def test_every_merged_revision_is_a_known_head_and_0028_is_accepted():
    versions = sorted(p.name.split("_", 1)[0] for p in
                      (Path(__file__).resolve().parents[2] / "database/migrations/versions").glob("[0-9]*_*.py"))
    # a new migration must be added to KNOWN_HEADS and to the verifier's head registry (no literal head here)
    assert sp.KNOWN_HEADS[-1] == versions[-1] == verify.EXPECTED_HEADS[-1]
    assert sp.head_check("0028", None)[0] and sp.head_check("0028", "0028")[0]  # DEV today
    assert sp.head_check("0029", None)[0] and sp.head_check("0029", "0029")[0]
    assert sp.head_check("0030", None)[0] and sp.head_check("0030", "0030")[0]
    assert sp.head_check("0031", None)[0] and sp.head_check("0031", "0031")[0]
    assert sp.head_check("0032", None)[0] and sp.head_check("0032", "0032")[0]
    assert sp.head_check("0033", None)[0] and sp.head_check("0033", "0033")[0]
    assert sp.head_check("0034", None)[0] and sp.head_check("0034", "0034")[0]


@pytest.mark.parametrize("head", ["9999", "0016", "", "abcd", "0028 ", "ERROR:  relation does not exist"])
def test_unknown_heads_always_fail(head):
    assert sp.head_check(head, None)[0] is False and sp.head_check(head, "0028")[0] is False


def test_in_the_rehearsal_an_older_known_head_fails():
    assert sp.head_check("0019", None)[0] is True  # an ordinary run on the deployed 0019 release
    ok, label = sp.head_check("0019", "0028")
    assert ok is False and "expects 0028" in label


@pytest.mark.parametrize("value, expected", [(None, None), ("", None), ("0028", "0028"), ("0024", "0024")])
def test_the_expected_head_must_be_known(value, expected):
    assert sp.parse_expect_head(value) == expected


@pytest.mark.parametrize("value", ["9999", "28", "latest", "0028;"])
def test_an_unknown_expected_head_is_refused(value):
    with pytest.raises(sp.SmokeError):
        sp.parse_expect_head(value)


# ── strict PASS / FAIL / BLOCKED ────────────────────────────────────────────────

def results(strict):
    lines = []
    return sp.Results(strict=strict, out=lines.append), lines


def test_in_the_rehearsal_a_core_check_can_never_be_blocked():
    r, lines = results(strict=True)
    r.check("core", "health", True)
    r.blocked("creator-lifecycle", "Creator lifecycle (KYC PR1)", "not deployed on DEV yet")
    assert r.counts() == (1, 1, 0) and r.exit_code() == 1
    assert lines[-1].startswith("FAIL") and "BLOCKED is not allowed in the rehearsal" in lines[-1]


def test_only_approved_external_integrations_stay_blocked():
    r, lines = results(strict=True)
    r.check("core", "health", True)
    r.blocked("blocked", "email delivery (reset, invites)", "Resend not configured (D8)", external=True)
    assert r.counts() == (1, 0, 1) and r.exit_code() == 0 and lines[-1].startswith("BLOCKED")


def test_outside_the_rehearsal_undeployed_features_stay_blocked_as_before():
    r, _ = results(strict=False)
    r.check("core", "health", True)
    r.blocked("kyc", "KYC enforcement (KYC PR4)", "not deployed on DEV yet")
    assert r.counts() == (1, 0, 1) and r.exit_code() == 0


def test_any_failure_or_an_empty_run_exits_nonzero():
    r, _ = results(strict=False)
    assert r.exit_code() == 1  # nothing ran: never a green result
    r.check("a", "ok", True)
    r.check("a", "bad", False, "boom")
    assert r.exit_code() == 1 and r.failed() == [("a", "bad", "FAIL", "boom")]


# ── MFA / KYC draft state and the verifier-less MFA contract ───────────────────

@pytest.mark.parametrize("kyc, mfa, ok", [("draft|0", "draft", True), ("active|1", "draft", False),
                                          ("draft|1", "draft", False), ("draft|0", "active", False),
                                          ("", "draft", False), ("draft|0", "ERROR: permission denied", False)])
def test_enforcement_must_be_draft_with_generation_0(kyc, mfa, ok):
    assert sp.enforcement_draft(kyc, mfa)[0] is ok


def test_the_admin_status_without_a_verifier_is_accepted():
    assert sp.mfa_status_ok(200, GOOD_STATUS)[0] is True
    assert sp.mfa_status_ok(200, {**GOOD_STATUS, "aal": 0})[0] is True


@pytest.mark.parametrize("status, change", [
    (200, {"enforcement": "active"}), (200, {"mfa_required": True}), (200, {"verifier": "ok"}),
    (200, {"verifier": "unavailable"}), (200, {"credentials": []}), (200, {"aal": 2}), (200, {"aal": True}),
    (200, {"aal": None}), (200, {"extra": 1}), (500, {}), (503, {}), (403, {}), (401, {})])
def test_a_wrong_admin_status_or_an_error_fails(status, change):
    assert sp.mfa_status_ok(status, {**GOOD_STATUS, **change})[0] is False
    assert sp.mfa_status_ok(200, "<html>error</html>")[0] is False


def test_a_ceremony_without_a_verifier_must_fail_closed_exactly():
    assert sp.ceremony_refused_safely(503, {"error": "Passkey verification is not configured",
                                            "reason": "stepup_not_configured"})[0] is True


@pytest.mark.parametrize("status, body", [
    (200, {"challenge_id": "x"}),                          # unexpected success: something answered a ceremony
    (201, {}), (500, {"error": "Internal Server Error"}), (502, {"reason": "stepup_not_configured"}),
    (503, {"reason": "stepup_unavailable"}),               # a configured but broken verifier is another state
    (503, {}), (403, {"reason": "stepup_not_configured"}), (503, "Service Unavailable")])
def test_unexpected_success_errors_or_other_reasons_fail(status, body):
    assert sp.ceremony_refused_safely(status, body)[0] is False


# ── never production ────────────────────────────────────────────────────────────

DEV_HEALTH = {"environment": "development"}


@pytest.mark.parametrize("db_name, api, health, local", [
    ("hyperchat", "https://api.quicktestspace.site", DEV_HEALTH, ""),
    ("hyperchat_restore_test", "https://api.quicktestspace.site", DEV_HEALTH, ""),
    ("hyperchat_dev", "https://api.hyperchat.space", DEV_HEALTH, ""),
    ("hyperchat_dev", "https://API.HYPERCHAT.SPACE:443/x", DEV_HEALTH, ""),
    ("hyperchat_dev", "https://hyperchat.space", DEV_HEALTH, ""),
    ("hyperchat_dev", "https://api.quicktestspace.site", DEV_HEALTH, "https://api.hyperchat.space"),
    ("hyperchat_dev", "https://api.quicktestspace.site", {"environment": "production"}, ""),
    ("hyperchat_dev", "https://api.quicktestspace.site", {}, "")])
def test_production_is_always_refused(db_name, api, health, local):
    assert sp.refusal(db_name, api, health, local)


def test_the_dev_environment_is_accepted():
    assert sp.refusal("hyperchat_dev", "https://api.quicktestspace.site", DEV_HEALTH, "/run/hyperchat-api.sock") is None


@pytest.mark.parametrize("local", ["/run/hyperchat-prod-api.sock", "http://127.0.0.1:8000", "127.0.0.1:8001"])
def test_the_local_check_is_only_ever_the_dev_socket(local):
    """NV5-2: the APIs listen only on their Unix sockets; the production one is refused, a TCP address is no API."""
    assert sp.refusal("hyperchat_dev", "https://api.quicktestspace.site", DEV_HEALTH, local)


SUITE = Path(__file__).resolve().parents[2] / "tests" / "e2e" / "smoke_dev_backend.py"


@pytest.mark.parametrize("env", [
    {"HYPERCHAT_SMOKE_API": "https://api.hyperchat.space"},
    {"HYPERCHAT_SMOKE_LOCAL": "https://api.hyperchat.space"},
    {"HYPERCHAT_SMOKE_LOCAL": "/run/hyperchat-prod-api.sock"},
    {"HYPERCHAT_SMOKE_DB": "hyperchat:5432"},
    {"HYPERCHAT_SMOKE_DB": "hyperchat_restore_test:5433"},
    {"HYPERCHAT_SMOKE_EXPECT_HEAD": "9999"}])
def test_the_suite_refuses_production_and_unknown_targets_before_any_request(env):
    """The real script, run as on the server: it must exit 2 (refused) before reading /health or touching a database
    (HYPERCHAT_SMOKE_LOCAL points at a missing socket, so a connection attempt would give another message)."""
    import os
    import subprocess
    run = subprocess.run([sys.executable, str(SUITE)], capture_output=True, text=True, timeout=60,
                         env={**os.environ, "HYPERCHAT_SMOKE_LOCAL": "/nonexistent/hyperchat-api.sock", **env})
    assert run.returncode == 2 and "REFUSED" in run.stderr, run.stderr[-300:]
    assert "cannot read the local health endpoint" not in run.stderr


# ── fixtures and cleanup (disposable database at head) ─────────────────────────

class FailingConn:
    """A runtime-role connection whose one statement fails, to prove the rest of the cleanup still runs."""

    def __init__(self, conn, fail_on):
        self.conn, self.fail_on = conn, fail_on

    def execute(self, sql, args=()):
        if self.fail_on in sql:
            raise psycopg.errors.QueryCanceled("injected failure")
        return self.conn.execute(sql, args)

    def transaction(self):
        return self.conn.transaction()


DOMAIN = "@smokeharness.invalid"
TAG = "authtest-sm0a0b0c"  # the harness run's tag (smoke_dev_backend.TAG: authtest-sm + 6 hex)
OTHER = "authtest-sm0f0f0f"  # another run's tag


def _now(conn):
    """The run's start as the database sees it, taken before the run's rows are written (cleanup() selects only rows
    created at or after it)."""
    return conn.execute("SELECT now()").fetchone()[0]


def _seed(owner, app):
    """A synthetic admin (owner only, since 0024), a synthetic streamer and creator, and real-looking rows that the
    cleanup must never touch."""
    from app.auth.passwords import hash_password
    admin = owner.execute(sp.ADMIN_INSERT, (TAG + "-admin" + DOMAIN, hash_password("Smoke-pw-12345"))).fetchone()[0]
    owner.execute("INSERT INTO public.users (email, role) VALUES (%s, 'streamer'), (%s, 'admin')",
                  (TAG + "-owner_a" + DOMAIN, "keep-admin@realkeep.invalid"))
    owner.execute("INSERT INTO public.users (email, role) VALUES (%s, 'streamer')", ("keep-owner@realkeep.invalid",))
    owner.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, status, kyc_track) VALUES "
                  "(%s, 'Smoke', 'active', 'legacy'), ('realkeep-smkharness', 'Keep', 'active', 'legacy')", (TAG + "a",))
    owner.execute("INSERT INTO public.user_signups (name, email, mobile_number) VALUES ('Smoke', %s, '+91 99999 00000')",
                  (TAG + "-signup" + DOMAIN,))
    for slug in (TAG + "a", "realkeep-smkharness"):  # what admin suspend / reactivate leaves (0020, 0023)
        _audit(owner, slug)
    return admin


def _audit(owner, slug):
    owner.execute("INSERT INTO public.creator_status_events (streamer_id, action, from_status, to_status) "
                  "SELECT id, 'suspend', 'active', 'suspended' FROM public.streamers WHERE streamer_slug = %s", (slug,))


def _audits(owner, slug_like):
    return owner.execute("SELECT count(*) FROM public.creator_status_events e JOIN public.streamers s "
                         "ON s.id = e.streamer_id WHERE s.streamer_slug LIKE %s", (slug_like,)).fetchone()[0]


def _drop_synthetic(owner):
    """Test teardown only (the schema owner, this harness's own rows)."""
    tags = [TAG + "%", OTHER + "%"]
    owner.execute("DELETE FROM public.system_alerts WHERE context->>'slug' LIKE ANY(%s)", (tags,))
    owner.execute("DELETE FROM public.kyc_account_pins WHERE user_id IN "
                  "(SELECT id FROM public.users WHERE email::text LIKE %s)", ("%" + DOMAIN,))
    owner.execute("DELETE FROM public.creator_status_events WHERE streamer_id IN "
                  "(SELECT id FROM public.streamers WHERE streamer_slug LIKE ANY(%s))", (tags,))
    owner.execute("DELETE FROM public.rate_limits WHERE ip_address LIKE ANY(%s)", (["%" + t for t in tags],))
    owner.execute("DELETE FROM public.streamers WHERE streamer_slug LIKE ANY(%s)", (tags,))
    owner.execute("DELETE FROM public.user_signups WHERE email LIKE %s", ("%" + DOMAIN,))
    owner.execute("DELETE FROM public.users WHERE email::text LIKE %s", ("%" + DOMAIN,))


def _real_rows(owner):
    return owner.execute("SELECT (SELECT count(*) FROM public.users WHERE email::text LIKE '%%@realkeep.invalid'), "
                         "(SELECT count(*) FROM public.streamers WHERE streamer_slug = 'realkeep-smkharness')"
                         ).fetchone() + (_audits(owner, "realkeep-smkharness"),)


def _drop_real(owner):
    owner.execute("DELETE FROM public.creator_status_events WHERE streamer_id IN "
                  "(SELECT id FROM public.streamers WHERE streamer_slug = 'realkeep-smkharness')")
    owner.execute("DELETE FROM public.streamers WHERE streamer_slug = 'realkeep-smkharness'")
    owner.execute("DELETE FROM public.users WHERE email::text LIKE '%%@realkeep.invalid'")


@requires_db
def test_since_0024_the_runtime_role_cannot_create_or_delete_the_synthetic_admin(strict_scratch_db):
    with fixture_db() as owner, db() as app:
        try:
            with pytest.raises(psycopg.Error):
                app.execute(sp.ADMIN_INSERT, (TAG + "-direct" + DOMAIN, None))
            admin = owner.execute(sp.ADMIN_INSERT, (TAG + "-direct" + DOMAIN, None)).fetchone()[0]
            with pytest.raises(psycopg.Error):
                app.execute("DELETE FROM public.users WHERE id = %s", (admin,))
        finally:
            owner.execute("DELETE FROM public.users WHERE email::text LIKE %s", ("%" + DOMAIN,))


def test_the_suite_creates_every_synthetic_user_as_the_schema_owner():
    src = SUITE.read_text(encoding="utf-8")
    body = src[src.index("def make_user("):src.index("def email(")]
    assert "with fixture_db() as c:" in body and "with db()" not in body
    assert body.count("USER_INSERT") == 1 and "INSERT INTO public.users" not in body


@requires_db
def test_since_0118_every_account_is_written_by_the_owner_not_the_runtime_role(strict_scratch_db):
    """The E1 failure of 2026-10-24 (0027 refused the runtime role a creator-linked account), and since 0118 any
    account: the schema owner writes the synthetic ones, and the cleanup removes them."""
    with fixture_db() as owner, db() as app:
        try:
            started = _now(owner)
            creator = owner.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, status, kyc_track) "
                                    "VALUES (%s, 'Smoke', 'active', 'legacy') RETURNING id::text", (TAG + "b",)
                                    ).fetchone()[0]
            for name, linked_to in (("-linked-app", creator), ("-plain-app", None)):
                with pytest.raises(psycopg.errors.InsufficientPrivilege, match="permission denied for table users"):
                    app.execute(sp.USER_INSERT, (TAG + name + DOMAIN, None, "streamer", linked_to, True))
            with db("hyperchat_auth") as auth, pytest.raises(psycopg.errors.InsufficientPrivilege,
                                                             match="created only by an invitation"):  # 0027's guard
                auth.execute(sp.USER_INSERT, (TAG + "-linked-auth" + DOMAIN, None, "streamer", creator, True))
            linked = owner.execute(sp.USER_INSERT, (TAG + "-linked" + DOMAIN, None, "streamer", creator, True)).fetchone()[0]
            plain = owner.execute(sp.USER_INSERT, (TAG + "-plain" + DOMAIN, None, "user", None, True)).fetchone()[0]
            assert owner.execute("SELECT count(*) FROM public.users WHERE id IN (%s, %s)", (linked, plain)).fetchone()[0] == 2
            left = sp.cleanup(app, owner, DOMAIN, started, tag=TAG)
            assert left["users"] == 0 and left["creators"] == 0, left
        finally:
            _drop_synthetic(owner)


@requires_db
def test_the_suites_other_fixture_writes_are_accepted_at_head_while_mfa_is_draft(strict_scratch_db):
    """The fixture writes smoke_dev_backend.py makes besides users (same statements). The runtime role's: with MFA
    enforcement draft, 0027's guards take their legacy path for them. If enforcement were active they would need
    grants, which the rehearsal never activates (the suite itself requires draft). Accounts and invitations: the
    schema owner (0118)."""
    with fixture_db() as owner, db() as app:
        try:
            assert owner.execute("SELECT state FROM public.stepup_enforcement").fetchone()[0] == "draft"
            creator = owner.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, status, kyc_track) "
                                    "VALUES ('authtest-smkfix', 'Smoke', 'active', 'legacy') RETURNING id::text"
                                    ).fetchone()[0]
            admin = owner.execute(sp.ADMIN_INSERT, (TAG + "-fix-admin" + DOMAIN, None)).fetchone()[0]
            old = owner.execute(sp.USER_INSERT, (TAG + "-fix-old" + DOMAIN, None, "streamer", None, True)).fetchone()[0]
            owner.execute("UPDATE public.users SET streamer_id = %s WHERE id = %s", (creator, old))  # D13 migrated shape
            app.execute("UPDATE public.streamers SET soundboard_enabled = true WHERE id = %s", (creator,))
            owner.execute("UPDATE public.users SET email_verified_at = now() WHERE id = %s", (old,))  # D11
            owner.execute("INSERT INTO public.user_invites (email, role, token_hash, invited_by, expires_at) VALUES "
                          "(%s, 'streamer', %s, %s, now() + interval '1 day')",
                          (TAG + "-fix-inv" + DOMAIN, "a" * 64, admin))
            owner.execute("INSERT INTO public.user_invites (email, token_hash, expires_at) VALUES "
                          "(%s, %s, now() + interval '1 day')", (TAG + "-fix-inv2" + DOMAIN, "b" * 64))
            app.execute("INSERT INTO public.partner_api_keys (partner_slug, key_hash, key_prefix) VALUES "
                        "('authtest-smkfix-partner', %s, 'hc_smkfix')", ("c" * 64,))
            app.execute("UPDATE public.partner_api_keys SET revoked = true WHERE key_hash = %s", ("c" * 64,))
        finally:
            owner.execute("DELETE FROM public.partner_api_keys WHERE key_hash = %s", ("c" * 64,))
            owner.execute("DELETE FROM public.user_invites WHERE email::text LIKE %s", ("%" + DOMAIN,))
            owner.execute("DELETE FROM public.users WHERE email::text LIKE %s", ("%" + DOMAIN,))
            owner.execute("DELETE FROM public.streamers WHERE streamer_slug = 'authtest-smkfix'")


@requires_db
def test_cleanup_removes_every_synthetic_row_and_nothing_real(strict_scratch_db):
    with fixture_db() as owner, db() as app:
        try:
            started = _now(owner)
            _seed(owner, app)
            left = sp.cleanup(app, owner, DOMAIN, started, tag=TAG)
            assert left["users"] == 0 and left["creators"] == 0 and left["signups"] == 0, left
            assert _real_rows(owner) == (2, 1, 1)  # the admin and the owner outside the domain, the other creator, its audit
            assert _audits(owner, TAG + "%") == 0
        finally:
            _drop_real(owner)
            _drop_synthetic(owner)


@requires_db
def test_a_failing_cleanup_statement_does_not_skip_the_rest_and_is_reported(strict_scratch_db):
    with fixture_db() as owner, db() as app:
        try:
            started = _now(owner)
            _seed(owner, app)
            with pytest.raises(RuntimeError) as exc:
                sp.cleanup(app, FailingConn(owner, "DELETE FROM public.streamers"), DOMAIN, started, tag=TAG)
            message = str(exc.value)
            assert "DELETE FROM public.streamers" in message and "'creators': 0" not in message  # reported, with leftovers
            with db() as check:
                users = check.execute("SELECT count(*) FROM public.users WHERE email::text LIKE %s",
                                      ("%" + DOMAIN,)).fetchone()[0]
            assert users == 0  # the users (incl. the synthetic admin) were still removed, through the owner
            assert _real_rows(owner) == (2, 1, 1)
        finally:
            _drop_real(owner)
            _drop_synthetic(owner)


@requires_db
def test_the_e1_stop_of_2026_10_24_the_status_audit_must_go_before_its_creator(strict_scratch_db):
    """The second E1 stop: without the status-audit step, deleting the audited synthetic creator hits
    creator_status_events_streamer_id_fkey (ON DELETE RESTRICT since 0023), the creators stay and the cleanup reports
    it. A later cleanup with the step then removes everything (safe after a partial teardown); the real audit stays."""
    with fixture_db() as owner, db() as app:
        try:
            started = _now(owner)
            _seed(owner, app)
            assert owner.execute("SELECT confdeltype FROM pg_constraint WHERE conname = "
                                 "'creator_status_events_streamer_id_fkey'").fetchone()[0] == "r"
            with pytest.raises(RuntimeError) as exc:
                sp.cleanup(app, FailingConn(owner, "DELETE FROM public.creator_status_events"), DOMAIN,
                           started, tag=TAG)
            assert "DELETE FROM public.streamers: ForeignKeyViolation" in str(exc.value)
            assert "'creators': 1" in str(exc.value) and _audits(owner, TAG + "a") == 1
            left = sp.cleanup(app, owner, DOMAIN, started, tag=TAG)
            assert all(v == 0 for v in left.values()), left
            assert _audits(owner, TAG + "%") == 0 and _real_rows(owner) == (2, 1, 1)
        finally:
            _drop_real(owner)
            _drop_synthetic(owner)


@requires_db
def test_another_runs_audited_creator_and_its_audit_survive_this_runs_cleanup(strict_scratch_db):
    """Another run's creator WITH a status audit: neither the audit nor the creator (nor its other rows) is touched,
    and this run's cleanup succeeds."""
    with fixture_db() as owner, db() as app:
        try:
            started = _now(owner)
            _seed(owner, app)
            _seed_other_run(owner, app, audited=True)
            left = sp.cleanup(app, owner, DOMAIN, started, tag=TAG)
            assert all(v == 0 for v in left.values()), left
            assert _audits(owner, OTHER + "a") == 1 and _audits(owner, TAG + "a") == 0
            assert _other_run_rows(owner) == (1, 1, 1, 1, 1, 1, 1, 1)
            assert _real_rows(owner) == (2, 1, 1)
        finally:
            _drop_real(owner)
            _drop_other_run(owner)
            _drop_synthetic(owner)


@requires_db
def test_this_runs_audited_creator_is_still_reported_if_its_audit_step_fails_with_another_run_present(
        strict_scratch_db):
    """Partial teardown with another run present: this run's creator stays (reported, non-zero), the other run's rows
    are untouched, and a second cleanup finishes this run only."""
    with fixture_db() as owner, db() as app:
        try:
            started = _now(owner)
            _seed(owner, app)
            _seed_other_run(owner, app, audited=True)
            with pytest.raises(RuntimeError, match="DELETE FROM public.streamers: ForeignKeyViolation"):
                sp.cleanup(app, FailingConn(owner, "DELETE FROM public.creator_status_events"), DOMAIN,
                           started, tag=TAG)
            left = sp.cleanup(app, owner, DOMAIN, started, tag=TAG)
            assert all(v == 0 for v in left.values()), left
            assert _other_run_rows(owner) == (1, 1, 1, 1, 1, 1, 1, 1) and _audits(owner, OTHER + "a") == 1
        finally:
            _drop_real(owner)
            _drop_other_run(owner)
            _drop_synthetic(owner)


OTHER_ORDER = OTHER + "-0000000000a1"
OTHER_EMAILS = {k: f"{OTHER}-{k}{DOMAIN}" for k in ("owner_a", "invitee", "signup")}


def _seed_other_run(owner, app, audited: bool):
    """Another run's leftovers (tag OTHER): a creator with a donation, moderator and OBS token, its owner account, an
    invitation, a signup and a partner key, all in the shared synthetic namespace."""
    other = owner.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, status, kyc_track) VALUES "
                          "(%s, 'Other run', 'active', 'legacy') RETURNING id::text", (OTHER + "a",)).fetchone()[0]
    owner.execute("INSERT INTO public.users (email, role) VALUES (%s, 'user')", (OTHER_EMAILS["owner_a"],))
    owner.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, amount_inr, "
                  "payment_status, moderation_status) VALUES (%s, %s, 'Smoke Other', 10, 'INR', 10, "
                  "'success', 'pending')", (other, OTHER_ORDER))
    owner.execute("INSERT INTO public.streamers_moderators (streamer_id, mod_name) VALUES (%s, 'Smoke Mod')", (other,))
    owner.execute("INSERT INTO public.obs_tokens (streamer_id, token_hash) VALUES (%s, %s)", (other, "e" * 64))
    owner.execute("INSERT INTO public.user_invites (email, token_hash, expires_at) VALUES "
                  "(%s, %s, now() + interval '1 day')", (OTHER_EMAILS["invitee"], "d" * 64))
    owner.execute("INSERT INTO public.user_signups (name, email, mobile_number) VALUES ('Other', %s, '+91 99999 00001')",
                  (OTHER_EMAILS["signup"],))
    app.execute("INSERT INTO public.partner_api_keys (partner_slug, key_hash, key_prefix) VALUES "
                "(%s, %s, 'hc_zzother')", (OTHER + "-partner", "f" * 64))
    if audited:
        _audit(owner, OTHER + "a")
    return other


def _other_run_rows(owner):
    return owner.execute(
        "SELECT (SELECT count(*) FROM public.streamers WHERE streamer_slug = %(c)s), "
        "(SELECT count(*) FROM public.donations WHERE order_id = %(o)s), "
        "(SELECT count(*) FROM public.streamers_moderators m JOIN public.streamers s ON s.id = m.streamer_id "
        " WHERE s.streamer_slug = %(c)s), "
        "(SELECT count(*) FROM public.obs_tokens WHERE token_hash = %(h)s), "
        "(SELECT count(*) FROM public.users WHERE email = %(u)s), "
        "(SELECT count(*) FROM public.user_invites WHERE email = %(i)s), "
        "(SELECT count(*) FROM public.user_signups WHERE email = %(s)s), "
        "(SELECT count(*) FROM public.partner_api_keys WHERE partner_slug = %(p)s)",
        {"c": OTHER + "a", "o": OTHER_ORDER, "h": "e" * 64, "u": OTHER_EMAILS["owner_a"],
         "i": OTHER_EMAILS["invitee"], "s": OTHER_EMAILS["signup"], "p": OTHER + "-partner"}).fetchone()


def _drop_other_run(owner):
    owner.execute("DELETE FROM public.donations WHERE order_id = %s", (OTHER_ORDER,))
    owner.execute("DELETE FROM public.user_invites WHERE email = %s", (OTHER_EMAILS["invitee"],))
    owner.execute("DELETE FROM public.user_signups WHERE email = %s", (OTHER_EMAILS["signup"],))
    owner.execute("DELETE FROM public.partner_api_keys WHERE partner_slug = %s", (OTHER + "-partner",))
    owner.execute("DELETE FROM public.users WHERE email = %s", (OTHER_EMAILS["owner_a"],))


@requires_db
def test_another_runs_unaudited_rows_all_survive_this_runs_cleanup(strict_scratch_db):
    """Review of PR #96: another run's creator WITHOUT a status audit (and its donation, moderator, OBS token, account,
    invitation, signup and partner key) is never deleted by this run's cleanup, which itself succeeds."""
    with fixture_db() as owner, db() as app:
        try:
            started = _now(owner)
            _seed(owner, app)
            _seed_other_run(owner, app, audited=False)
            left = sp.cleanup(app, owner, DOMAIN, started, tag=TAG)
            assert all(v == 0 for v in left.values()), left  # this run's rows only
            assert _other_run_rows(owner) == (1, 1, 1, 1, 1, 1, 1, 1)
            assert _audits(owner, TAG + "%") == 0 and _real_rows(owner) == (2, 1, 1)
        finally:
            _drop_real(owner)
            _drop_other_run(owner)
            _drop_synthetic(owner)


@requires_db
def test_cleanup_after_a_partial_setup_or_an_empty_run_succeeds(strict_scratch_db):
    with fixture_db() as owner, db() as app:
        try:
            started = _now(owner)
            left = sp.cleanup(app, owner, DOMAIN, started, tag=TAG)  # nothing was created
            assert all(v == 0 for v in left.values()), left
            owner.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, status, kyc_track) VALUES "
                          "(%s, 'Partial', 'pending', 'legacy')", (TAG + "pend",))  # setup stopped after one creator
            left = sp.cleanup(app, owner, DOMAIN, started, tag=TAG)
            assert all(v == 0 for v in left.values()), left
        finally:
            _drop_synthetic(owner)


@pytest.mark.parametrize("tag", ["", "authtest-", "authtest-%", "authtest-ab", "authtest-smk%", "real-abcdef",
                                 "authtest-smk'x", "AUTHTEST-SMK", "authtest-smk", "authtest-sm0a0b0",
                                 "authtest-sm0a0b0c%", "authtest-sm0A0B0C", "devsmoke-", "devsmoke-0a0b0c",
                                 "devsmoke-%", "devsmoke-0a0b0c0d0e0f-x"])
def test_cleanup_refuses_a_broad_or_malformed_run_tag_before_any_statement(tag):
    class Recorder:
        def __init__(self):
            self.sql = []

        def execute(self, sql, args=()):
            self.sql.append(sql)

    app, owner = Recorder(), Recorder()
    with pytest.raises(ValueError):
        sp.cleanup(app, owner, DOMAIN, datetime.now(UTC), tag=tag)
    assert app.sql == [] and owner.sql == []


def test_the_suite_passes_its_own_run_tag_to_the_cleanup():
    src = SUITE.read_text(encoding="utf-8")
    assert 'TAG = "authtest-sm" + secrets.token_hex(3)' in src and sp.SUITE_TAG.fullmatch("authtest-sm0a1b2c")
    assert "cleanup(c, owner, DOMAIN, STARTED, tag=TAG, journal=JOURNAL)" in src
    assert 'f"{TAG}-{secrets.token_hex(6)}"' in src  # its orders: run_form's exact order form
    assert sp.run_form(TAG)["order"].fullmatch(TAG + "-" + "0a" * 6)
    auth = (SUITE.parent / "smoke_auth.py").read_text(encoding="utf-8")
    assert 'TAG = "devsmoke-" + secrets.token_hex(6)' in auth and sp.AUTH_TAG.fullmatch("devsmoke-" + "0a" * 6)
    assert 'cleanup(db, owner, "@authtest.invalid", STARTED, tag=TAG, journal=JOURNAL)' in auth
    assert '"devsmoke@authtest.invalid"' not in auth and '"nobody@authtest.invalid"' not in auth  # no fixed address


def test_no_smoke_statement_matches_the_whole_synthetic_namespace():
    """Every delete and leftover count is scoped to the run (tag / exact email), never 'authtest-%' or the bare
    domain, so another run's rows are never deleted."""
    import inspect
    import re
    sources = {"smoke_policy": inspect.getsource(sp)} | {
        p.name: p.read_text(encoding="utf-8") for p in sorted(SUITE.parent.glob("*.py"))}
    for name, src in sources.items():
        assert not re.search(r"authtest-%", src), name
        assert not re.search(r"LIKE '%%?@authtest\.invalid'", src), name
        assert "(d,)" not in src and "%(d)s" not in src, name


# The keys that refuse deleting a creator (anything but CASCADE / SET NULL), each with how the cleanup handles it.
BLOCKING_KEYS = {
    ("creator_status_events", "streamer_id"): "creator_status_events",  # deleted first, this run's creators only
    ("donations", "streamer_id"): "donations",  # deleted first
    ("user_signups", "streamer_id"): "user_signups",  # deleted first (an approved application's creator)
    ("kyc_grace_grants", "streamer_id"): None,  # the suite never grants, restricts or activates (KYC section is
    ("kyc_restrictions", "streamer_id"): None,  # read-only); a row here makes the delete fail and the suite FAIL
    ("kyc_enforcement_events", "streamer_id"): None,
    # 0039: the suite never uploads creator images (and its cleanup also runs on heads without the table)
    ("creator_image_uploads", "streamer_id"): None,
    # 0042: the suite never activates automatically (the operator switch stays off on DEV)
    ("onboarding_activations", "streamer_id"): None,
    # 0067: only an admin (step-up) records a creator rate (append-only, shipped empty); the suite never does
    ("ledger_creator_rates", "streamer_id"): None,
    # 0150: only the recorded owner's passkey records a reserve step; the suite never does
    ("ledger_creator_reserve_events", "streamer_id"): None,
    # 0150: only the payout calculation and a write-off write these two; the suite does neither
    ("ledger_reinstatement_marks", "streamer_id"): None,
    ("ledger_reinstatement_notes", "streamer_id"): None,
    # 0075: only the owner records an adjustment and only the NOLOGIN ledger role evaluates payouts; the suite never does
    ("ledger_adjustments", "streamer_id"): None,
    ("ledger_payout_instructions", "streamer_id"): None,
    # 0090: only the NOLOGIN ledger role closes a payout batch; the suite never does
    ("ledger_payout_batch_lines", "streamer_id"): None,
    # 0076: every checkout records a donation intent; deleted after the donations, before the creator
    ("donation_intents", "streamer_id"): "donation_intents",
    # 0110: permanent history, so it must block (a cascade or SET NULL would erase or change it). Only an administrator's
    # passkey approval writes a row; the suite never marks a creator (asserted below), so none of its creators has one
    ("creator_classification_events", "streamer_id"): None,
}


@requires_db
def test_every_key_that_blocks_deleting_a_creator_is_known_and_cleaned_first(strict_scratch_db):
    with fixture_db() as owner:
        rows = owner.execute(
            "SELECT c.conrelid::regclass::text, a.attname FROM pg_constraint c JOIN pg_attribute a "
            "ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey) WHERE c.contype = 'f' "
            "AND c.confrelid = 'public.streamers'::regclass AND c.confdeltype NOT IN ('c', 'n')").fetchall()
    assert {(t.removeprefix("public."), col) for t, col in rows} == set(BLOCKING_KEYS)
    import inspect
    src = inspect.getsource(sp.cleanup)
    creators = src.index('"DELETE FROM public.streamers')
    for table in filter(None, BLOCKING_KEYS.values()):
        assert -1 < src.index(f"DELETE FROM public.{table}") < creators, table
    suite = SUITE.read_text(encoding="utf-8")
    for table in ("kyc_grace_grants", "kyc_restrictions", "kyc_enforcement_events", "creator_image_uploads",
                  "onboarding_activations", "onboarding_auto_activate"):
        assert table not in suite
    assert "/images/" not in suite  # no image upload, so no creator_image_uploads row blocks the creator delete
    assert "/restrict" not in suite and "/grace" not in suite
    assert "creators/classification" not in suite and "creator_class" not in suite  # 0110



# ── schema-gated sections: "at or after" the feature's revision, never an exact head ──

VERSIONS = {p.name.split("_", 1)[0]: p.name for p in
            (Path(__file__).resolve().parents[2] / "database/migrations/versions").glob("[0-9]*_*.py")}


def test_each_gated_feature_names_the_migration_that_brought_it():
    assert VERSIONS[sp.FEATURE_HEADS["payments-account"]].startswith("0018_retire_secondary_razorpay")
    assert VERSIONS[sp.FEATURE_HEADS["owner-transfer"]].startswith("0019_owner_specific_soundboard_terms")
    assert VERSIONS[sp.FEATURE_HEADS["mfa"]].startswith("0025_stepup_core")


@pytest.mark.parametrize("section", sorted(sp.FEATURE_HEADS))
def test_a_gated_section_runs_at_its_revision_and_every_later_head(section):
    first = sp.KNOWN_HEADS.index(sp.FEATURE_HEADS[section])
    for i, head in enumerate(sp.KNOWN_HEADS):
        assert sp.head_at_least(head, sp.FEATURE_HEADS[section]) is (i >= first), head
    assert sp.head_at_least("0028", sp.FEATURE_HEADS[section]) is True
    assert sp.head_at_least("9999", sp.FEATURE_HEADS[section]) is False  # an unknown head never opens a gate


def _d6_section(head, strict, gate):
    """The suite's D6 branch, reported as the suite reports it."""
    r = sp.Results(strict=strict, out=lambda _line: None)
    if not gate(head):
        r.blocked("payments-account", "Razorpay secondary retired (D6)", "not deployed on DEV yet")
    else:
        r.check("payments-account", "D6 section executed", True)
    return r


def test_the_d6_section_executes_at_0028_in_the_rehearsal_instead_of_being_blocked():
    def gate(head):
        return sp.head_at_least(head, sp.FEATURE_HEADS["payments-account"])

    def old_gate(head):  # the previous rule
        return head in ("0018", "0019")

    assert _d6_section("0028", True, gate).counts() == (1, 0, 0)
    assert _d6_section("0028", True, old_gate).exit_code() == 1  # it would have failed the rehearsal


def test_the_suite_never_compares_heads_exactly_or_as_strings():
    import re
    src = SUITE.read_text(encoding="utf-8")
    assert not re.search(r"\bhead\s*(==|!=|<=|>=|<|>|in\s|not\s+in\s)", src)
    for section in sp.FEATURE_HEADS:
        assert f'FEATURE_HEADS["{section}"]' in src, section


def test_since_0023_the_suite_never_writes_a_creator_status_as_the_runtime_role():
    import re
    src = SUITE.read_text(encoding="utf-8")
    writes = list(re.finditer(r"UPDATE public\.streamers SET status", src))
    assert writes
    for m in writes:
        block = src[:m.start()].rsplit("with ", 1)[1]
        assert block.startswith("fixture_db()"), block[:40]


def test_the_suite_posts_only_issued_realtime_names_and_untagged_ones_only_as_refusals():
    """NV-4 / NV-4b: the server signs only per-token (-t<tag>) and per-session (-s<tag>) names, which the suite takes
    from /obs/session and /dashboard/streamers/<slug>/realtime. An untagged name may appear only in a check that it is
    refused (gate Z run 2: two FAILs from the stale private-<slug>-dashboard / -alerts names)."""
    import re
    src = SUITE.read_text(encoding="utf-8")
    untagged = list(re.finditer(r'"channel_name": f"private-\{\w+\}-(dashboard|alerts|audio|settings|leaderboard)"',
                                src))
    assert {m[1] for m in untagged} == {"dashboard", "alerts"}
    for m in untagged:
        label = src[m.end():].split("check(S, ", 1)[1].split("\n", 1)[0]
        assert "legacy untagged" in label and "refused" in label, label
    assert 'get(f"{base}/realtime")' in src and '.get("channels")' in src  # the names come from the API


def test_every_python_the_e2e_suites_start_writes_no_bytecode():
    """Gate Z runs the suites as root in the release tree: a child Python without -B wrote 72 root-owned .pyc files
    into it (run 2). Every Python child runs with -I -B and PYTHONDONTWRITEBYTECODE=1."""
    import ast
    calls = 0
    for path in sorted(SUITE.parent.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and ast.unparse(node.func) in ("subprocess.run", "subprocess.Popen",
                                                                              "subprocess.check_output")):
                continue
            argv = node.args[0]
            parts = [ast.unparse(e) for e in getattr(argv, "elts", [argv])]
            if not any("python" in p or "sys.executable" in p for p in parts):
                continue
            calls += 1
            assert "'-I'" in parts and "'-B'" in parts, (path.name, node.lineno)
            env = next((k.value for k in node.keywords if k.arg == "env"), None)
            assert env is not None and "'PYTHONDONTWRITEBYTECODE': '1'" in ast.unparse(env), (path.name, node.lineno)
    assert calls >= 1  # the D7 CLI help check


# ── rate limits: only this run's own counters are ever cleared ──────────────────

SUITE_IP, OTHER_IP = "198.51.100.10", "203.0.113.7"
REAL = "keep-real@realkeep.invalid"


def _sha(value):
    import hashlib
    return hashlib.sha256(value.lower().encode()).hexdigest()


def _seed_rate_limits(owner, app):
    """Synthetic users / creator / OBS token and this run's counters, plus counters of a real-looking account, another
    address, a real creator, token, order and partner. Returns (synthetic emails, synthetic pairs, unrelated pairs)."""
    syn_user = owner.execute("INSERT INTO public.users (email, role) VALUES (%s, 'streamer') RETURNING id::text",
                             (TAG + "-throttle" + DOMAIN,)).fetchone()[0]
    real_user = owner.execute("INSERT INTO public.users (email, role) VALUES (%s, 'streamer') RETURNING id::text",
                              (REAL,)).fetchone()[0]
    syn_c, real_c = (owner.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, status, kyc_track) "
                                   "VALUES (%s, 'X', 'active', 'legacy') RETURNING id::text", (slug,)).fetchone()[0]
                     for slug in (TAG + "c", "realkeep-smkrl"))
    owner.execute("INSERT INTO public.obs_tokens (streamer_id, token_hash) VALUES (%s, %s), (%s, %s)",
                  (syn_c, _sha("syn-token"), real_c, _sha("real-token")))
    emails = [TAG + "-throttle" + DOMAIN, TAG + "-probe" + DOMAIN]
    synthetic = [(f"acct:{_sha(emails[1])}:ip:{SUITE_IP}", "auth:login-account"),
                 (f"acct:{_sha(emails[0])}:ip:{SUITE_IP}", "auth:login-account-day"),
                 (f"email:{_sha(emails[0])}", "auth:reset-email"), (f"user:{syn_user}", "auth:password-change"),
                 (f"streamer:{syn_c}", "obs:token-create"), (f"obs:{_sha('syn-token')[:32]}", "obs:session"),
                 (f"order:{TAG}-nonexistent", "payment:poll"), (f"partner:{TAG}-partner", "partner:check")]
    unrelated = [(f"ip:{OTHER_IP}", "auth:login"), (f"ip:{OTHER_IP}", "signup:create"),
                 # the host's own address is shared with every other client on it: never deleted
                 (f"ip:{SUITE_IP}", "auth:login"), (f"ip:{SUITE_IP}", "auth:login-day"),
                 (f"ip:{SUITE_IP}", "signup:create"), (f"ip:{SUITE_IP}", "auth:verify-email"),
                 (f"acct:{_sha(REAL)}:ip:{SUITE_IP}", "auth:login-account"),  # a real account, even from this host
                 (f"acct:{_sha(REAL)}:ip:{OTHER_IP}", "auth:login-account"),
                 (f"email:{_sha(REAL)}", "auth:reset-email"), (f"user:{real_user}", "auth:password-change"),
                 (f"admin:{real_user}", "kyc:refresh"), (f"streamer:{real_c}", "obs:token-create"),
                 (f"obs:{_sha('real-token')[:32]}", "obs:session"), ("order:realkeep-1", "payment:poll"),
                 ("partner:realkeep", "partner:check"),
                 (f"order:{OTHER}-nonexistent", "payment:poll"), (f"partner:{OTHER}-partner", "partner:check"),  # another run
                 # look-alikes of this run's keys: an order of no donation of this run, a longer partner slug
                 (f"order:{TAG}-0000000000a1", "payment:poll"), (f"partner:{TAG}-partnerx", "partner:check"),
                 (f"order:{TAG}-nonexistentx", "payment:poll")]
    for key, endpoint in synthetic + unrelated:
        app.execute("INSERT INTO public.rate_limits (ip_address, endpoint, request_count) VALUES (%s, %s, 3)",
                    (key, endpoint))
    return emails, synthetic, unrelated


def _present(app, pairs):
    rows = {(k, e) for k, e in app.execute("SELECT ip_address, endpoint FROM public.rate_limits").fetchall()}
    return rows & set(pairs)


def _drop_rate_limit_fixtures(owner, app, synthetic, unrelated):
    for key, endpoint in synthetic + unrelated:
        app.execute("DELETE FROM public.rate_limits WHERE ip_address = %s AND endpoint = %s", (key, endpoint))
    owner.execute("DELETE FROM public.streamers WHERE streamer_slug IN (%s, 'realkeep-smkrl')", (TAG + "c",))
    owner.execute("DELETE FROM public.users WHERE email::text IN (%s, %s)", (TAG + "-throttle" + DOMAIN, REAL))


@requires_db
def test_setup_finds_this_hosts_key_and_resets_only_this_runs_sign_in_counters(strict_scratch_db):
    with fixture_db() as owner, db() as app:
        emails, synthetic, unrelated = _seed_rate_limits(owner, app)
        try:
            assert sp.suite_ip(app, emails[1]) == SUITE_IP  # from the run's own probe row
            assert sp.suite_ip(app, "never-used" + DOMAIN) is None
            sp.reset_login_counters(app, sp.rate_limit_keys(emails))
            assert _present(app, unrelated) == set(unrelated)
            login = [p for p in synthetic if p[1].startswith("auth:login")]
            assert not _present(app, login) and _present(app, synthetic) == set(synthetic) - set(login)
        finally:
            _drop_rate_limit_fixtures(owner, app, synthetic, unrelated)


@requires_db
def test_repeated_sign_in_resets_never_touch_other_counters(strict_scratch_db):
    with fixture_db() as owner, db() as app:
        emails, synthetic, unrelated = _seed_rate_limits(owner, app)
        try:
            for _ in range(5):  # the suite resets after every block of sign-ins
                sp.reset_login_counters(app, sp.rate_limit_keys(emails))
                assert _present(app, unrelated) == set(unrelated)
            assert app.execute("SELECT request_count FROM public.rate_limits WHERE ip_address = %s AND endpoint = "
                               "'auth:login'", (f"ip:{SUITE_IP}",)).fetchone()[0] == 3  # never reset, never deleted
        finally:
            _drop_rate_limit_fixtures(owner, app, synthetic, unrelated)


@requires_db
def test_cleanup_removes_this_runs_rate_limits_and_keeps_every_other_counter(strict_scratch_db):
    with fixture_db() as owner, db() as app:
        started = _now(owner)
        emails, synthetic, unrelated = _seed_rate_limits(owner, app)
        try:
            left = sp.cleanup(app, owner, DOMAIN, started, tag=TAG)
            assert left["rate limits (this run)"] == 0 and not _present(app, synthetic)
            assert _present(app, unrelated) == set(unrelated)
        finally:
            _drop_rate_limit_fixtures(owner, app, synthetic, unrelated)


@requires_db
@pytest.mark.parametrize("fail_on", ["DELETE FROM public.streamers", "DELETE FROM public.rate_limits"])
def test_a_partial_cleanup_failure_keeps_every_other_counter(strict_scratch_db, fail_on):
    with fixture_db() as owner, db() as app:
        started = _now(owner)
        emails, synthetic, unrelated = _seed_rate_limits(owner, app)
        try:
            with pytest.raises(RuntimeError) as exc:
                sp.cleanup(FailingConn(app, fail_on), FailingConn(owner, fail_on), DOMAIN, started, tag=TAG)
            assert fail_on in str(exc.value)
            assert _present(app, unrelated) == set(unrelated)
            if fail_on.endswith("rate_limits"):  # reported as left over, never deleted more broadly elsewhere
                assert "'rate limits (this run)': 0" not in str(exc.value)
            else:
                assert not _present(app, synthetic)
        finally:
            _drop_rate_limit_fixtures(owner, app, synthetic, unrelated)


def test_no_smoke_script_deletes_rate_limits_without_this_runs_keys():
    import re
    for script in sorted(SUITE.parent.glob("*.py")):
        src = script.read_text(encoding="utf-8")
        for m in re.finditer(r"DELETE FROM public\.rate_limits", src):
            statement = src[m.start():m.start() + 250]  # the statement and its scope, written on the next lines
            assert "ANY(%(exact)s)" in statement or "OWNED_RATE_LIMITS" in statement, (script.name, statement[:120])


# ── the DEV email and Google configuration (smoke_policy.config_values / email_mode / google_start_ok) ──────────
CID = "123456789012-abcdefghij0123456789.apps.googleusercontent.com"
REDIR = "https://api.quicktestspace.site/api/v1/auth/google/callback"
DEV_ENV = "\n".join([
    "HYPERCHAT_EMAIL_BACKEND=resend", "HYPERCHAT_EMAIL_ACTIVE_CATEGORIES=onboarding",
    "HYPERCHAT_BOT_RECIPIENT_ALLOWLIST=tg:1,dc:2",
    "HYPERCHAT_EMAIL_RECIPIENT_ALLOWLIST=a@example.invalid,B@example.invalid",
    f"HYPERCHAT_GOOGLE_CLIENT_ID={CID}", "HYPERCHAT_GOOGLE_CLIENT_SECRET=GOCSPX-never-read-value",
    f"HYPERCHAT_GOOGLE_REDIRECT_URI={REDIR}", "HYPERCHAT_EMAIL_ONBOARDING_RESEND_API_KEY=re_never_read"])
SYN = ["authtest-x1-invitee@authtest.invalid"]


def test_config_values_reads_only_the_listed_non_secret_names():
    cfg = sp.config_values(DEV_ENV)
    assert set(cfg) == set(sp.CONFIG_NAMES)
    assert "GOCSPX-never-read-value" not in repr(cfg) and "re_never_read" not in repr(cfg)
    assert cfg["HYPERCHAT_EMAIL_RECIPIENT_ALLOWLIST"] == "a@example.invalid,B@example.invalid"  # never the BOT_ one
    assert sp.config_values("HYPERCHAT_EMAIL_BACKEND=disabled\nHYPERCHAT_EMAIL_BACKEND=resend")["HYPERCHAT_EMAIL_BACKEND"] == "resend"


def test_email_mode_disabled_guarded_and_fail_closed():
    assert sp.email_mode({}, SYN) == "disabled"
    assert sp.email_mode({"HYPERCHAT_EMAIL_BACKEND": "disabled"}, SYN) == "disabled"
    assert sp.email_mode(sp.config_values(DEV_ENV), SYN) == "guarded"
    with pytest.raises(ValueError, match="allowlist"):  # a synthetic address deliverable: the suite must not run
        sp.email_mode({"HYPERCHAT_EMAIL_BACKEND": "resend", "HYPERCHAT_EMAIL_RECIPIENT_ALLOWLIST": "x@y.invalid," + SYN[0].upper()}, SYN)
    with pytest.raises(ValueError, match="unknown"):
        sp.email_mode({"HYPERCHAT_EMAIL_BACKEND": "smtp"}, SYN)


def _start(**over):
    q = {"client_id": CID, "redirect_uri": REDIR, "response_type": "code", "scope": "openid email profile",
         "state": "s" * 32, "nonce": "n" * 32, "code_challenge": "c" * 43, "code_challenge_method": "S256",
         "prompt": "select_account", **over}
    from urllib.parse import urlencode
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({k: v for k, v in q.items() if v is not None})


COOKIE = "__Host-hc_oauth=abc.def; HttpOnly; Max-Age=600; Path=/; SameSite=lax; Secure"


def test_google_start_expectation_follows_the_configuration():
    on, off = sp.config_values(DEV_ENV), {}
    assert sp.google_enabled(on) and not sp.google_enabled(off)
    assert sp.google_start_ok(404, "", "", off)[0]
    assert not sp.google_start_ok(302, _start(), COOKIE, off)[0]  # Google on although the file says off
    assert sp.google_start_ok(302, _start(), COOKIE, on)[0]
    assert not sp.google_start_ok(404, "", "", on)[0]  # configured but not answering


@pytest.mark.parametrize("location, cookie", [
    (_start(client_id="999-other.apps.googleusercontent.com"), COOKIE), (_start(redirect_uri="https://evil.example/cb"), COOKIE),
    (_start(code_challenge_method="plain"), COOKIE), (_start(code_challenge=None), COOKIE), (_start(nonce=None), COOKIE),
    (_start(state="short"), COOKIE), (_start(prompt=None), COOKIE), (_start(scope="openid"), COOKIE),
    (_start().replace("accounts.google.com", "accounts.google.com.evil.example"), COOKIE),
    (_start(), COOKIE.replace("; Secure", "")), (_start(), COOKIE.replace("; HttpOnly", "")),
    (_start(), COOKIE + "; Domain=quicktestspace.site"), (_start(), COOKIE.replace("SameSite=lax", "SameSite=none")),
    (_start(), COOKIE.replace("__Host-hc_oauth=abc.def", "hc_oauth=abc.def")), (_start(), "")])
def test_google_start_refuses_every_weakened_redirect_or_cookie(location, cookie):
    ok, detail = sp.google_start_ok(302, location, cookie, sp.config_values(DEV_ENV))
    assert not ok and CID not in detail and "abc.def" not in detail


def test_the_suites_assert_configuration_aware_email_and_google_behaviour():
    backend = SUITE.read_text(encoding="utf-8")
    auth = (SUITE.parent / "smoke_auth.py").read_text(encoding="utf-8")
    assert "Google sign-in disabled -> 404" not in auth and "google_start_ok(" in auth
    assert "smoke_policy.email_mode(" in backend and "invite_delivery_unconfirmed" in backend
    for src in (backend, auth):  # both suites prove that no email left the server during the run
        assert "no email left the server during the run" in src and "email_provider_contacts(" in src
        assert "'\"email sent\"' not in journal" not in src  # never back to the sent-only check
    # the check's verdict is the provider-contact count itself, not just a call next to it
    assert "not any(contacts.values())" in backend
    assert "not any(email_provider_contacts(journal).values())" in auth


def test_a_failed_provider_attempt_counts_as_an_email_that_left():
    from smoke_policy import email_provider_contacts
    line = lambda m: '{"level": "INFO", "message": "%s", "category": "onboarding"}' % m
    assert not any(email_provider_contacts(line("email refused: recipient not on the allowlist")).values())
    assert not any(email_provider_contacts(line("email refused: category inactive")).values())
    assert email_provider_contacts(line("email sent"))["email sent"] == 1
    assert email_provider_contacts(line("email send failed"))["email send failed"] == 1  # never hidden
    assert email_provider_contacts("") == {"email sent": 0, "email send failed": 0}


# ── invitation refused by the allowlist: generic public error, reason proved from the security log ──
ADMIN_ID, INVITE_ID = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
GENERIC_INVITE_ERROR = '{"error":"Invitation delivery could not be confirmed. Please retry."}'


def _log(msg, **fields):
    import json
    return json.dumps({"ts": "2026-10-27T18:00:00.000+00:00", "level": "WARNING", "logger": "x", "msg": msg, **fields})


def _refusal_journal(**override):
    lines = {
        "refused": _log("email refused: recipient not on the allowlist", category="onboarding", template="invite"),
        "unconfirmed": _log("invite_delivery_unconfirmed", security_event="invite_delivery_unconfirmed",
                            reason="EmailRecipientNotAllowed", user_id=ADMIN_ID, invite_id=INVITE_ID),
        "withdrawn": _log("invite_withdrawn", security_event="invite_withdrawn", user_id=ADMIN_ID, invite_id=INVITE_ID),
        "public": _log("auth_unavailable", security_event="auth_unavailable", reason="invite_delivery_unconfirmed",
                       status=502, path="/api/v1/auth/invites"),
        "noise": "uvicorn started (not json)",
    }
    lines.update(override)
    return "\n".join(v for v in lines.values() if v)


def test_invite_refusal_response_accepts_only_the_generic_502():
    from smoke_policy import invite_refusal_response_ok
    assert invite_refusal_response_ok(502, GENERIC_INVITE_ERROR)[0]
    bad = [
        (201, '{"invite_id": "x", "expires_at": "y"}'),  # the invitation was created
        (502, '{"error":"Invitation delivery could not be confirmed. Please retry.","reason":"invite_delivery_unconfirmed"}'),
        (502, '{"error":"Invitation delivery could not be confirmed. Please retry.","invite_id":"x"}'),
        (502, '{"error":"Something else"}'),
        (502, '{"error":"Invitation delivery could not be confirmed. Please retry. token=abc"}'),
        (502, '{"error":"Invitation delivery could not be confirmed. Please retry.","to":"authtest-sm1-invitee@authtest.invalid"}'),
        (502, "Bad Gateway"),  # a proxy error, not the API's refusal
        (500, GENERIC_INVITE_ERROR),
    ]
    for status, text in bad:
        ok, detail = invite_refusal_response_ok(status, text)
        assert not ok, (status, text)
        assert "authtest" not in detail and "token" not in detail  # the detail never echoes the body


def test_invite_refusal_reason_is_proved_from_the_security_log():
    from smoke_policy import invite_refusal_logged
    assert invite_refusal_logged(_refusal_journal(), ADMIN_ID, INVITE_ID)[0]
    wrong = {
        "no unconfirmed event": ({"unconfirmed": None}, ADMIN_ID, INVITE_ID),
        "provider was tried": ({"unconfirmed": _log("invite_delivery_unconfirmed", security_event="invite_delivery_unconfirmed",
                                                   reason="EmailDeliveryError", user_id=ADMIN_ID, invite_id=INVITE_ID)},
                               ADMIN_ID, INVITE_ID),
        "another invitation": ({}, ADMIN_ID, "33333333-3333-3333-3333-333333333333"),
        "another admin": ({}, "44444444-4444-4444-4444-444444444444", INVITE_ID),
        "unknown admin": ({}, None, INVITE_ID),
        "unknown invitation": ({}, ADMIN_ID, None),
        "two refusals": ({"extra": _log("invite_delivery_unconfirmed", security_event="invite_delivery_unconfirmed",
                                        reason="EmailRecipientNotAllowed", user_id=ADMIN_ID, invite_id="x")},
                         ADMIN_ID, INVITE_ID),
        "an invitation was created": ({"created": _log("invite_created", security_event="invite_created",
                                                       user_id=ADMIN_ID)}, ADMIN_ID, INVITE_ID),
        "not withdrawn": ({"withdrawn": None}, ADMIN_ID, INVITE_ID),
        "withdraw failed": ({"failed": _log("invite_withdraw_failed", security_event="invite_withdraw_failed",
                                            reason="not_open", user_id=ADMIN_ID, invite_id=INVITE_ID)},
                            ADMIN_ID, INVITE_ID),
        "no allowlist refusal line": ({"refused": None}, ADMIN_ID, INVITE_ID),
        "refusal of another template": ({"refused": _log("email refused: recipient not on the allowlist",
                                                         template="reset-password")}, ADMIN_ID, INVITE_ID),
        "public 502 not recorded": ({"public": None}, ADMIN_ID, INVITE_ID),
        "public 502 for another path": ({"public": _log("auth_unavailable", security_event="auth_unavailable",
                                                        reason="invite_delivery_unconfirmed", status=502,
                                                        path="/api/v1/admin/applications/x/invite")},
                                        ADMIN_ID, INVITE_ID),
    }
    for name, (override, admin, invite) in wrong.items():
        ok, detail = invite_refusal_logged(_refusal_journal(**override), admin, invite)
        assert not ok, name
        assert ADMIN_ID not in detail and INVITE_ID not in detail  # counts only


def test_the_backend_suite_checks_the_generic_response_and_the_logged_reason():
    backend = SUITE.read_text(encoding="utf-8")
    assert '"invite_delivery_unconfirmed" in r.text' not in backend  # the reason code is never in the response
    assert "smoke_policy.invite_refusal_response_ok(r.status_code, r.text)" in backend
    assert 'REFUSED_INVITE = sent[0].get("id") if len(sent) == 1 else None' in backend
    assert 'smoke_policy.invite_refusal_logged(journal, ids.get("admin"), REFUSED_INVITE)' in backend


# ── D-G (#117): goal_activated_at is server-owned; the suite only activates the goal and checks the server's stamp ──
_START = datetime(2026, 11, 2, 15, 0, tzinfo=UTC)
_NOW = datetime(2026, 11, 2, 15, 5, tzinfo=UTC)


@pytest.mark.parametrize("value, ok", [
    ("2026-11-02T15:02:00+00:00", True),             # stamped inside this run
    ("2026-11-02T14:59:00+00:00", True),             # inside the clock slack before the start
    ("2026-11-02T14:00:00+00:00", False),            # backdated (what a client could have sent before D-G)
    ("2026-11-02T16:00:00+00:00", False),            # in the future
    ("2026-11-02T15:02:00", False),                  # no time zone
    (None, False), ("", False), ("not a time", False),
])
def test_the_goal_activation_must_be_the_servers_stamp_within_this_run(value, ok):
    assert sp.goal_stamped_by_server(value, _START, _NOW)[0] is ok


def test_the_suite_never_sends_goal_activated_at_except_to_check_the_422_refusal():
    backend = SUITE.read_text(encoding="utf-8")
    writes = [line for line in backend.splitlines() if "goal_activated_at" in line and ".write(" in line]
    assert len(writes) == 1 and 'json={"goal_activated_at"' in writes[0]   # only the refusal probe sends it
    refusal = backend[backend.index(writes[0]):]
    assert 'r.status_code == 422' in refusal[:400]                       # ... and it must be refused
    assert "smoke_policy.goal_stamped_by_server(got.get(\"goal_activated_at\"), STARTED, datetime.now(UTC))" in backend
    activation = backend[backend.index('"goal_is_active": True, "goal_name": "Smoke goal"') - 200:][:400]
    assert "goal_activated_at" not in activation.split("check(S")[0]    # the activation PATCH carries no time


# ── origin tiers: separate session, admin and donor origins ─────────────────────────────────────────────────────

def test_the_admin_and_donor_origins_default_to_the_session_origin():
    assert sp.parse_origins({}) == dict.fromkeys(("session", "admin", "donor"), "https://app.quicktestspace.site")
    one = {"HYPERCHAT_SMOKE_ORIGIN": "https://auth.quicktestspace.site/"}  # a trailing slash is not a path
    assert sp.parse_origins(one) == dict.fromkeys(("session", "admin", "donor"), "https://auth.quicktestspace.site")
    tiers = sp.parse_origins({**one, "HYPERCHAT_SMOKE_ADMIN_ORIGIN": "https://admin.quicktestspace.site",
                              "HYPERCHAT_SMOKE_DONOR_ORIGIN": "https://quicktestspace.site", "HYPERCHAT_SMOKE_X": "y"})
    assert tiers == {"session": "https://auth.quicktestspace.site", "admin": "https://admin.quicktestspace.site",
                     "donor": "https://quicktestspace.site"}
    assert sp.parse_origins({"HYPERCHAT_SMOKE_ADMIN_ORIGIN": ""})["admin"] == "https://app.quicktestspace.site"
    assert sp.parse_origin("x", "http://localhost:3000") == "http://localhost:3000"
    assert sp.parse_origin("x", "https://admin.example.test:8443") == "https://admin.example.test:8443"


@pytest.mark.parametrize("value", [
    "http://app.quicktestspace.site", "http://localhost.evil.example", "http://127.0.0.1:3000",
    "https://app.quicktestspace.site/admin", "https://app.quicktestspace.site//", "https://app.quicktestspace.site?x=1",
    "https://app.quicktestspace.site#x", "https://user@app.quicktestspace.site", "https://:pw@app.quicktestspace.site",
    "ftp://app.quicktestspace.site", "app.quicktestspace.site", "https://", "https://:443", "*",
    "https://APP.quicktestspace.site", "https://app.quicktestspace.site:99999", "https://app.quicktestspace.site:x",
    "https://app.quicktestspace.site https://evil.example"])
@pytest.mark.parametrize("var", sorted(sp.ORIGIN_VARS.values()))
def test_every_tier_origin_is_validated_as_an_origin(var, value):
    with pytest.raises(sp.SmokeError, match=var):
        sp.parse_origins({var: value})


@pytest.mark.parametrize("url, tier", [
    ("/api/v1/admin/users", "admin"), ("/api/v1/admin", "admin"), ("/api/v1/auth/mfa/status", "admin"),
    ("/api/v1/auth/mfa", "admin"), ("https://api.quicktestspace.site/api/v1/admin/creators/x/owner/transfer", "admin"),
    ("/api/v1/administrators", "session"), ("/api/v1/auth/mfa-x", "session"), ("/api/v1/auth/login", "session"),
    ("/api/v1/auth/invites/accept", "session"), ("/api/v1/dashboard/streamers/a/settings", "session"),
    ("/api/v1/public/signups", "donor"), ("https://api.quicktestspace.site/api/v1/public/streamers/a/upload-grant", "donor"),
    ("/api/v1/public/donations/o/confirm", "donor"), ("/api/v1/public/config", "donor"),
    ("/api/v1/public/agency-applications", "donor"), ("/api/v1/publicx", "session")])
def test_requests_are_routed_to_their_tiers_origin(url, tier):
    assert sp.origin_tier(url) == tier


def _origin_calls(path):
    """(line, header name, tier of the request's path, deliberate) of every call in a suite that sends ORIGIN,
    ADMIN_ORIGIN or DONOR_ORIGIN and names its path; '# wrong tier on purpose' marks the deliberate refusal probes."""
    import ast
    src = path.read_text(encoding="utf-8")
    lines = src.splitlines()
    found = []
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, ast.Call):
            continue
        headers = next((k.value for k in node.keywords if k.arg == "headers"), None)
        if headers is None:
            continue
        names = {n.id for n in ast.walk(headers) if isinstance(n, ast.Name)} & {"ORIGIN", "ADMIN_ORIGIN", "DONOR_ORIGIN"}
        args = " ".join(ast.unparse(a) for a in node.args)
        if ast.unparse(node.func) == "login_post":  # the suite's one sign-in helper
            args = "'/api/v1/auth/login' " + args
        paths = re.findall(r"/api/v1/[A-Za-z0-9_/{}\-\[\]'.]*", args) or (["/api/v1/auth/mfa"] if "MFA" in args else [])
        if not names or not paths:
            continue
        wrong = any("wrong tier on purpose" in lines[i] for i in range(node.lineno - 1, node.end_lineno))
        assert len(names) == 1, (path.name, node.lineno)
        found.append((node.lineno, names.pop(), sp.origin_tier(paths[0]), wrong))
    return found


def test_the_backend_suite_sends_each_request_from_its_tiers_origin():
    want = {"session": "ORIGIN", "admin": "ADMIN_ORIGIN", "donor": "DONOR_ORIGIN"}
    calls = _origin_calls(SUITE)
    routed = [(line, name, tier) for line, name, tier, wrong in calls if not wrong]
    assert [c for c in routed if c[1] != want[c[2]]] == []
    assert {tier for _, _, tier in routed} == {"session", "admin", "donor"} and len(routed) >= 25, routed
    # the deliberate probes: the admin login from the session origin, and a donor POST from the admin origin
    assert sorted((name, tier) for _, name, tier, wrong in calls if wrong) == [("ADMIN_ORIGIN", "donor"),
                                                                               ("ORIGIN", "session")]
    src = SUITE.read_text(encoding="utf-8")
    # the admin session is the only session on the admin origin; every other one signs in on the session origin
    sessions = re.findall(r"\bSession\((.*)\)", src)
    assert [s for s in sessions if "origin=" in s] == ['"admin", pw["admin"], origin=ORIGINS["admin"]']
    # the two live refusals run only when the tiers differ; their reasons are proved from the security log
    assert 'if ORIGINS["admin"] != ORIGINS["session"]:' in src and "if DONOR_PROBE:" in src
    # the donor probe uses only the admin origin (the session origin may be donor-tier too) and needs all three distinct
    assert ('DONOR_PROBE = ORIGINS["session"] != ORIGINS["donor"] and ORIGINS["admin"] not in (ORIGINS["session"], '
            'ORIGINS["donor"])') in src
    assert 'reason="admin_off_admin_origin"' in src and 'security_event="signup_rejected", reason="bad_origin"' in src
    assert 'r.json() == {"error": ADMIN_SITE_ONLY}' in src
    assert src.count('"https://evil.invalid"') == 3  # the foreign-origin refusals are unchanged


def test_smoke_auth_stays_session_tier():
    auth = SUITE.parent / "smoke_auth.py"
    calls = _origin_calls(auth)
    assert calls and {(name, tier) for _, name, tier, _ in calls} == {("ORIGIN", "session")}
    src = auth.read_text(encoding="utf-8")
    assert "ADMIN_ORIGIN" not in src and "DONOR_ORIGIN" not in src
    assert 'smoke_policy.parse_origins(os.environ)["session"]' in src


def test_a_bad_tier_origin_refuses_the_suite_before_any_request():
    import os
    import subprocess
    run = subprocess.run([sys.executable, str(SUITE)], capture_output=True, text=True, timeout=60,
                         env={**os.environ, "HYPERCHAT_SMOKE_LOCAL": "/nonexistent/hyperchat-api.sock",
                              "HYPERCHAT_SMOKE_ADMIN_ORIGIN": "https://admin.quicktestspace.site/panel"})
    assert run.returncode == 2 and "HYPERCHAT_SMOKE_ADMIN_ORIGIN must be an origin" in run.stderr, run.stderr[-300:]


# ── run journal ──────────────────────────────────────────────────────────────────────────────────────────────────
posix = pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX permissions (CI runs on Linux)")
_STARTED = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)


@posix
def test_the_journal_directory_is_created_root_only_and_records_the_run(tmp_path):
    import json
    import stat
    d = sp.journal_dir(str(tmp_path / "journal"))
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
    path = sp.journal_start(d, "smoke_dev_backend", TAG, _STARTED, "https://api.quicktestspace.site", "hyperchat_dev")
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600 and path.name == f"smoke_dev_backend-{TAG}.json"
    record = json.loads(path.read_text())
    assert record == {"suite": "smoke_dev_backend", "tag": TAG, "started": _STARTED.isoformat(), "pid": os.getpid(),
                      "boot_id": record["boot_id"], "proc_start": record["proc_start"],
                      "api": "https://api.quicktestspace.site", "db": "hyperchat_dev", "state": "running"}
    if os.path.exists("/proc/self/stat"):  # Linux: the run's identity beyond its pid
        assert re.fullmatch(r"[0-9a-f-]{36}", record["boot_id"]) and record["proc_start"] > 0
        assert record["proc_start"] == sp.run_identity()["proc_start"]
    assert sp.journal_finish(path, {"users": 0, "creators": 0}) == "clean"
    assert json.loads(path.read_text())["state"] == "clean"
    assert sp.journal_finish(path, {"users": 1, "creators": 0}) == "dirty"
    assert json.loads(path.read_text())["leftovers"] == {"users": 1, "creators": 0}
    assert sp.journal_finish(path, None, ["cleanup refused"]) == "dirty"
    assert sp.journal_finish(path, {"users": 0}, ["a problem"]) == "dirty"  # never clean with a problem
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600 and [p.name for p in d.iterdir()] == [path.name]
    assert sp.journals(d, "smoke_dev_backend") == [(path, json.loads(path.read_text()))]  # trusted as written


@posix
def test_a_journal_directory_of_another_user_or_writable_by_others_is_refused(tmp_path):
    d = tmp_path / "journal"
    sp.journal_dir(str(d))
    with pytest.raises(sp.SmokeError, match="not owned"):
        sp.journal_dir(str(d), uid=os.getuid() + 1)
    for mode in (0o770, 0o702, 0o777):
        os.chmod(d, mode)
        with pytest.raises(sp.SmokeError, match="writable by group or others"):
            sp.journal_dir(str(d))
    os.chmod(d, 0o755)  # readable is fine; only writable is refused
    assert sp.journal_dir(str(d)) == d
    (tmp_path / "file").write_text("")
    with pytest.raises(sp.SmokeError, match="not a directory"):
        sp.journal_dir(str(tmp_path / "file"))
    (tmp_path / "link").symlink_to(d)
    with pytest.raises(sp.SmokeError, match="not a directory"):
        sp.journal_dir(str(tmp_path / "link"))


@posix
def test_a_run_refuses_to_start_after_an_interrupted_or_dirty_run(tmp_path):
    d = sp.journal_dir(str(tmp_path / "journal"))
    assert sp.start_refusal(d, "smoke_dev_backend") is None
    path = sp.journal_start(d, "smoke_dev_backend", TAG, _STARTED, "api", "hyperchat_dev")
    # with the lock held, "running" is an interrupted run, whatever its pid now is (no liveness guess)
    why = sp.start_refusal(d, "smoke_dev_backend")
    assert why and path.name in why and "(running;" in why and "--recover" in why and f"pid {os.getpid()}" in why
    assert sp.start_refusal(d, "smoke_auth") is None  # another suite's trusted journals are its own
    sp.journal_finish(path, {"users": 2})
    why = sp.start_refusal(d, "smoke_dev_backend")
    assert why and "(dirty;" in why and "--recover" in why
    sp.journal_finish(path, {"users": 0})
    assert sp.start_refusal(d, "smoke_dev_backend") is None  # clean


def _journal_variants(d, path):
    """(label, writer) pairs: each makes the journal at `path` untrusted in one way."""
    import json
    good = json.loads(path.read_text())

    def write(record, mode=0o600, raw=None):
        path.unlink()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT, mode)
        with os.fdopen(fd, "w") as f:
            f.write(raw if raw is not None else json.dumps(record))
        os.chmod(path, mode)
    yield "unreadable", lambda: write(None, raw="{not json")
    yield "not an object", lambda: write([good])
    for field in sp.JOURNAL_FIELDS:
        yield f"missing {field}", lambda f=field: write({k: v for k, v in good.items() if k != f})
    yield "unknown state", lambda: write({**good, "state": "corrupt"})
    yield "foreign tag", lambda: write({**good, "tag": "authtest-sm%"})
    yield "name mismatch", lambda: write({**good, "suite": "smoke_auth"})
    yield "bad start", lambda: write({**good, "started": "yesterday"})
    yield "naive start", lambda: write({**good, "started": "2026-12-12T10:00:00"})
    yield "group-readable", lambda: write(good, 0o640)
    yield "a link", lambda: (path.unlink(), (d / "target.txt").write_text(json.dumps(good)),
                             path.symlink_to(d / "target.txt"))


@posix
def test_any_untrusted_journal_blocks_every_run_and_is_never_recovered(tmp_path):
    d = sp.journal_dir(str(tmp_path / "journal"))
    path = sp.journal_start(d, "smoke_dev_backend", TAG, _STARTED, "api", "hyperchat_dev")
    sp.journal_finish(path, {"users": 0})
    import json
    clean = path.read_text()
    for label, make in _journal_variants(d, path):
        make()
        for suite in ("smoke_dev_backend", "smoke_auth"):  # fail closed for both suites
            why = sp.start_refusal(d, suite)
            assert why and "(invalid:" in why, (label, why)
        lines = []
        assert sp.recover(None, None, d, "smoke_dev_backend", "hyperchat_dev", out=lines.append) == 1, label
        assert any("not recoverable here (invalid" in line and "nothing touched" in line for line in lines), lines
        for extra in d.glob("target.txt"):
            extra.unlink()
        path.unlink()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(clean)
    assert sp.start_refusal(d, "smoke_dev_backend") is None and json.loads(path.read_text())["state"] == "clean"
    assert sp.start_refusal(d, "smoke_dev_backend", uid=os.getuid() + 1)  # another owner's journal: untrusted


@posix
def test_the_host_lock_admits_one_smoke_process_at_a_time(tmp_path):
    pytest.importorskip("fcntl")
    d = sp.journal_dir(str(tmp_path / "journal"))
    held = sp.acquire_lock(d)
    try:
        import stat
        assert stat.S_IMODE(os.stat(d / sp.LOCK_NAME).st_mode) == 0o600
        with pytest.raises(sp.SmokeError, match="holds"):  # a second open file description in this process conflicts
            sp.acquire_lock(d)
        assert sp._LOCK == held
    finally:
        os.close(held)
        sp._LOCK = None
    os.close(sp.acquire_lock(d))  # released with its file: free again
    sp._LOCK = None


def test_both_suites_lock_before_reading_any_journal():
    for name, suite in (("smoke_dev_backend.py", "smoke_dev_backend"), ("smoke_auth.py", "smoke_auth")):
        src = (SUITE.parent / name).read_text(encoding="utf-8")
        lock = src.index("smoke_policy.acquire_lock(JOURNALS)")
        assert src.index("smoke_policy.journal_dir(") < lock < src.index("smoke_policy.recover(")
        assert lock < src.index("smoke_policy.start_refusal(JOURNALS") < src.index("smoke_policy.journal_start(")
        assert "alive" not in src and "pid_alive" not in src, name


def test_both_suites_journal_before_their_first_write_and_offer_recovery():
    backend = SUITE.read_text(encoding="utf-8")
    start = backend.index('JOURNAL = smoke_policy.journal_start(JOURNALS, "smoke_dev_backend"')
    assert backend.index("if RECOVER:") < backend.index("why = smoke_policy.start_refusal(JOURNALS") < start
    assert start < backend.index("probe = login_post(") and start < backend.index('ids["owner_a"] = make_user(')
    assert "smoke_policy.journal_finish(JOURNAL, left, problems)" in backend
    assert "smoke_policy.journal_update(JOURNAL, suite_ip=SUITE_IP)" in backend
    auth = (SUITE.parent / "smoke_auth.py").read_text(encoding="utf-8")
    start = auth.index('JOURNAL = smoke_policy.journal_start(JOURNALS, "smoke_auth"')
    assert auth.index("why = smoke_policy.start_refusal(JOURNALS") < start < auth.index("INSERT INTO public.users")
    assert 'smoke_policy.recover(db, owner, JOURNALS, "smoke_auth", DB_NAME)' in auth
    assert "smoke_policy.journal_finish(JOURNAL, left, problems)" in auth


# ── exact identities: the suite's names and forms ────────────────────────────────────────────────────────────────

def test_every_synthetic_address_and_creator_of_the_suite_has_an_exact_form():
    src = SUITE.read_text(encoding="utf-8")
    names = set(re.findall(r'\b(?:email|make_user|Session)\("(\w+)"', src))
    for block in re.findall(r"password\(\) for k in \(([^)]*)\)", src) + re.findall(r"for k in \(([^)]*)\):", src):
        names |= set(re.findall(r'"(\w+)"', block))
    assert 'email(f"nobody{i}")' in src and "for i in range(20):" in src
    names |= {f"nobody{i}" for i in range(20)}
    assert names == set(sp.USER_NAMES), names ^ set(sp.USER_NAMES)
    suffixes = set(re.findall(r'make_creator\("(\w+)"', src)) | set(re.findall(r'TAG \+ "(\w+)"', src))
    created = {s for s in suffixes if not s.startswith("zz")}  # zz*: look-ups of an unknown creator, never created
    assert created == set(sp.CREATOR_SUFFIXES), created ^ set(sp.CREATOR_SUFFIXES)
    assert 'PARTNER = TAG + "-partner"' in src and '{TAG}-nonexistent/status' in src
    assert {s for s, owned in sp.CREATOR_SUFFIXES.items() if not owned} == {"pend", "d9", "app", "app2", "d6", "x"}
    assert 'make_creator("pend", None)' in src and 'make_creator("d9", None)' in src


@pytest.mark.parametrize("tag, ok", [(TAG, True), ("authtest-sm" + "ab12cd", True), ("devsmoke-" + "ab" * 6, True),
                                     ("authtest-smab12cdx", False), ("authtest-smab12c", False)])
def test_run_form_accepts_only_the_two_suites_tags(tag, ok):
    if ok:
        assert sp.run_form(tag)["emails"]
    else:
        with pytest.raises(ValueError):
            sp.run_form(tag)


# ── identity resolution, ambiguity refusal and the exact cleanup (disposable database) ─────────────────────────────

def _user(owner, name, tag=TAG, created=None, streamer_id=None, email=None):
    return owner.execute(
        "INSERT INTO public.users (email, role, streamer_id, created_at) VALUES (%s, 'streamer', %s, "
        "coalesce(%s, now())) RETURNING id::text", (email or f"{tag}-{name}{DOMAIN}", streamer_id, created)).fetchone()[0]


def _creator(owner, slug, user_id=None, created=None):
    return owner.execute(
        "INSERT INTO public.streamers (streamer_slug, streamer_name, status, kyc_track, user_id, created_at) VALUES "
        "(%s, 'Smoke', 'active', 'legacy', %s, coalesce(%s, now())) RETURNING id::text",
        (slug, user_id, created)).fetchone()[0]


def _counts(owner):
    """Every synthetic and real-looking row these tests write, to prove a refused cleanup deleted nothing."""
    return owner.execute(
        "SELECT (SELECT count(*) FROM public.users WHERE email::text LIKE %(d)s OR email::text LIKE '%%@realkeep.invalid'),"
        " (SELECT count(*) FROM public.streamers WHERE streamer_slug LIKE ANY(%(s)s)),"
        " (SELECT count(*) FROM public.donations d JOIN public.streamers s ON s.id = d.streamer_id"
        "   WHERE s.streamer_slug LIKE ANY(%(s)s)),"
        " (SELECT count(*) FROM public.user_signups WHERE email LIKE %(d)s),"
        " (SELECT count(*) FROM public.rate_limits WHERE ip_address LIKE ANY(%(r)s)),"
        " (SELECT count(*) FROM public.system_alerts WHERE context->>'slug' LIKE ANY(%(s)s))",
        {"d": "%" + DOMAIN, "s": [TAG + "%", OTHER + "%", "realkeep-%"], "r": ["%" + TAG + "%", "%realkeep%"]}).fetchone()


ALERT = "INSERT INTO public.system_alerts (source, severity, message, context) VALUES ('smoke', 'info', 'x', %s)"


def _seed_run(owner, app):
    """A small run of TAG: owner and admin, an owned creator with a donation and rate-limit rows, a signup, its
    creator_created alert and four authority_changed alerts (retained audit evidence)."""
    from psycopg.types.json import Jsonb
    owner_a = _user(owner, "owner_a")
    admin = owner.execute(sp.ADMIN_INSERT, (f"{TAG}-admin{DOMAIN}", None)).fetchone()[0]
    a = _creator(owner, TAG + "a", owner_a)
    order = f"{TAG}-0a0b0c0d0e0f"
    donation = owner.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, "
                             "amount_inr, payment_status, moderation_status) VALUES (%s, %s, 'Smoke', 10, 'INR', 10, "
                             "'success', 'pending') RETURNING id::text", (a, order)).fetchone()[0]
    owner.execute("INSERT INTO public.user_signups (name, email, mobile_number) VALUES ('Smoke', %s, '+91 99999 00000')",
                  (f"{TAG}-signup{DOMAIN}",))
    for key in (f"user:{owner_a}", f"streamer:{a}", f"order:{order}"):
        app.execute("INSERT INTO public.rate_limits (ip_address, endpoint) VALUES (%s, 'smoke:test')", (key,))
    owner.execute(ALERT, (Jsonb({"kind": "creator_created", "slug": TAG + "a"}),))
    for action in ("user_updated", "user_updated", "soundboard_revoked", "email_recovered"):
        owner.execute(ALERT, (Jsonb({"kind": "authority_changed", "action": action, "actor": admin,
                                     "slug": TAG + "a", "target": owner_a}),))
    return {"owner_a": owner_a, "admin": admin, "a": a, "donation": donation, "order": order}


@pytest.fixture
def run_db(strict_scratch_db):
    with fixture_db() as owner, db() as app:
        try:
            yield owner, app
        finally:
            owner.execute("DELETE FROM public.kyc_account_pins WHERE account_id = 'dev' AND user_id IN "
                          "(SELECT id FROM public.users WHERE email::text LIKE %s)", ("%" + DOMAIN,))
            owner.execute("DELETE FROM public.user_signups WHERE email = 'keep-signup@realkeep.invalid'")
            owner.execute("DELETE FROM public.rate_limits WHERE endpoint = 'smoke:test'")  # these tests' own rows
            owner.execute("DELETE FROM public.creator_image_uploads WHERE streamer_id IN "
                          "(SELECT id FROM public.streamers WHERE streamer_slug LIKE %s)", (TAG + "%",))
            owner.execute("DELETE FROM public.donations WHERE order_id LIKE ANY(%s) OR streamer_id IN (SELECT id FROM "
                          "public.streamers WHERE streamer_slug LIKE ANY(%s))",
                          ([TAG + "%", OTHER + "%", "realkeep-%"], [TAG + "%", OTHER + "%", "realkeep-%"]))
            owner.execute("UPDATE public.users SET streamer_id = NULL WHERE email::text LIKE %s", ("%" + DOMAIN,))
            owner.execute("DELETE FROM public.streamers WHERE streamer_slug LIKE 'realkeep-%%'")
            owner.execute("DELETE FROM public.users WHERE email::text LIKE '%%@realkeep.invalid'")
            _drop_synthetic(owner)


@requires_db
def test_resolution_selects_only_the_exact_forms_created_since_the_run_started(run_db):
    owner, app = run_db
    started = _now(owner)
    ids = _seed_run(owner, app)
    early = started - timedelta(hours=1)
    lookalikes = [_user(owner, None, email=f"{TAG}x-owner_a{DOMAIN}"),  # another tag's look-alike
                  _user(owner, None, email=f"{TAG}-owner_z{DOMAIN}"),   # not a name the suite uses
                  _creator(owner, TAG + "x-a"), _creator(owner, TAG + "aa"),
                  _user(owner, "plain", created=early), _creator(owner, TAG + "b", created=early)]  # older than the run
    r = sp.resolve(owner, TAG, started, DOMAIN)
    assert sorted(r["users"]) == sorted([ids["owner_a"], ids["admin"]])
    assert r["creators"] == [ids["a"]] and r["slugs"] == [TAG + "a"]
    assert r["donations"] == [ids["donation"]] and r["orders"] == [ids["order"]] and len(r["signups"]) == 1
    assert not set(lookalikes) & set(r["users"] + r["creators"])
    assert sorted(r["problems"]) == sorted([f"user {TAG}-plain{DOMAIN} was created before this run started",
                                            f"creator {TAG}b was created before this run started"])
    keys = sp.owned_rate_limits(r)
    assert {f"user:{ids['owner_a']}", f"admin:{ids['admin']}", f"streamer:{ids['a']}", f"order:{ids['order']}",
            f"order:{TAG}-nonexistent", f"partner:{TAG}-partner"} <= set(keys["exact"])
    assert not [k for k in keys["exact"] if k.startswith("ip:")]  # the host's shared address: never
    assert not [k for k in keys["exact"] if "%" in k]
    assert all(re.fullmatch(r"acct:[0-9a-f]{64}:ip:%", p) for p in keys["prefixes"])  # by exact address hash
    probe = f"acct:{_sha(TAG + '-probe' + DOMAIN)}:ip:198.51.100.10"
    for key in (probe, probe + "x", probe.replace(":ip:", ":ip:%"), f"acct:{_sha(TAG + 'x-probe' + DOMAIN)}:ip:1.2.3.4"):
        app.execute("INSERT INTO public.rate_limits (ip_address, endpoint) VALUES (%s, 'smoke:test')", (key,))
    exact = sp.exact_rate_keys(owner, keys)
    assert probe in exact and not [k for k in exact if k.startswith("acct:") and ":ip:" in k and k != probe]


def _refusal_case(owner, ids, case):
    if case == "creator owned by a user that is not the run's":
        real = _user(owner, None, email="keep-owner@realkeep.invalid")
        owner.execute("UPDATE public.streamers SET user_id = %s WHERE id = %s", (real, ids["a"]))
        return "is owned by a user that is not this run's"
    if case == "an owner on a creator the suite never gives one":
        _creator(owner, TAG + "d6", ids["owner_a"])
        return "has an owner, but the suite never gives it one"
    if case == "the run's user owns a creator that is not the run's":
        _creator(owner, "realkeep-owned", ids["owner_a"])
        return "own 1 creator(s) that are not this run's"
    if case == "the run's user is linked to a creator that is not the run's":
        real = _creator(owner, "realkeep-linked")
        owner.execute("UPDATE public.users SET streamer_id = %s WHERE id = %s", (real, ids["owner_a"]))
        return "is linked to a creator that is not this run's"
    if case == "a candidate older than the run":
        _user(owner, "plain", created=_now(owner) - timedelta(days=1))
        return "was created before this run started"
    if case == "financial or audit evidence about the run's user":
        owner.execute("INSERT INTO public.kyc_account_pins (user_id, account_id) VALUES (%s, 'dev')", (ids["owner_a"],))
        return "row(s) of public.kyc_account_pins (financial or audit evidence) reference this run's users"
    if case == "a blocking key the cleanup does not handle":
        owner.execute("INSERT INTO public.creator_image_uploads (streamer_id, kind, state, variants) VALUES "
                      "(%s, 'profile', 'ready', '[{}]')", (ids["a"],))
        return "row(s) of public.creator_image_uploads (a blocking key the cleanup does not handle) reference this run's streamers"
    if case == "an application of someone else points at the run's creator":
        owner.execute("INSERT INTO public.user_signups (name, email, mobile_number, streamer_id, review_status) "
                      "VALUES ('Real', 'keep-signup@realkeep.invalid', '+91 99999 00002', %s, 'approved')", (ids["a"],))
        return "application(s) that are not this run's point at this run's creators"
    raise AssertionError(case)


@requires_db
@pytest.mark.parametrize("case", [
    "creator owned by a user that is not the run's", "an owner on a creator the suite never gives one",
    "the run's user owns a creator that is not the run's", "the run's user is linked to a creator that is not the run's",
    "a candidate older than the run", "financial or audit evidence about the run's user",
    "a blocking key the cleanup does not handle", "an application of someone else points at the run's creator"])
def test_an_ambiguous_run_is_refused_and_nothing_is_deleted(run_db, case):
    owner, app = run_db
    started = _now(owner)
    ids = _seed_run(owner, app)
    expected = _refusal_case(owner, ids, case)
    before = _counts(owner)
    with pytest.raises(sp.CleanupRefused) as exc:
        sp.cleanup(app, owner, DOMAIN, started, tag=TAG)
    assert any(expected in p for p in exc.value.problems), exc.value.problems
    assert "nothing deleted" in str(exc.value) and exc.value.left["users"] >= 1 and exc.value.left["creators"] >= 1
    assert _counts(owner) == before


@requires_db
def test_every_key_to_the_runs_rows_that_the_cleanup_does_not_delete_itself_is_checked(strict_scratch_db):
    """The evidence and blocking-key rule covers the real schema: every key to users, creators or donations is
    deleted by the cleanup, removed or cleared with its parent, or checked before anything is deleted."""
    with fixture_db() as owner:
        rows = owner.execute(
            "SELECT t.relname, c.confdeltype FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid "
            "WHERE c.contype = 'f' AND c.confrelid = ANY(ARRAY['public.users', 'public.streamers', "
            "'public.donations']::regclass[])").fetchall()
    checked = {t for t, d in rows if sp.EVIDENCE_TABLES.search(t) or (d in ("r", "a") and t not in sp.HANDLED_TABLES)}
    for table in ("kyc_sessions", "kyc_events", "payment_integrity_events", "donation_reversals",
                  "stripe_charge_snapshots", "ledger_payout_instructions", "payout_accounts", "agency_invoices",
                  "payment_refund_confirmations", "creator_image_uploads", "onboarding_activations",
                  "payment_webhook_events", "kyc_account_pins"):
        assert table in checked, table
    assert {t for t, d in rows if d in ("r", "a")} <= checked | sp.HANDLED_TABLES
    import inspect
    src = inspect.getsource(sp.cleanup) + inspect.getsource(sp.delete_donations)
    for table in sp.HANDLED_TABLES:
        assert f"DELETE FROM public.{table}" in src, table


@requires_db
def test_cleanup_deletes_only_the_resolved_rows_and_keeps_the_authority_changed_alerts(run_db):
    from psycopg.types.json import Jsonb
    owner, app = run_db
    started = _now(owner)
    ids = _seed_run(owner, app)
    _seed_other_run(owner, app, audited=False)
    for slug in (OTHER + "a", TAG + "x-a"):  # another run's and a look-alike's creator_created alerts stay
        owner.execute(ALERT, (Jsonb({"kind": "creator_created", "slug": slug}),))
    lookalike = _user(owner, None, email=f"{TAG}x-owner_a{DOMAIN}")
    for key in (f"order:{TAG}-0000000000a1", f"partner:{TAG}x", f"user:{lookalike}"):
        app.execute("INSERT INTO public.rate_limits (ip_address, endpoint) VALUES (%s, 'smoke:test')", (key,))
    try:
        left = sp.cleanup(app, owner, DOMAIN, started, tag=TAG)
        assert all(v == 0 for v in left.values()), left
        kinds = owner.execute("SELECT context->>'kind', context->>'slug', count(*) FROM public.system_alerts "
                              "WHERE context->>'slug' LIKE ANY(%s) GROUP BY 1, 2 ORDER BY 1, 2",
                              ([TAG + "%", OTHER + "%"],)).fetchall()
        assert kinds == [("authority_changed", TAG + "a", 4), ("creator_created", TAG + "x-a", 1),
                         ("creator_created", OTHER + "a", 1)]
        assert owner.execute("SELECT count(*) FROM public.users WHERE id = ANY(%s::uuid[])",
                             ([ids["owner_a"], ids["admin"]],)).fetchone()[0] == 0
        assert owner.execute("SELECT count(*) FROM public.users WHERE id = %s", (lookalike,)).fetchone()[0] == 1
        assert sorted(k for (k,) in owner.execute("SELECT ip_address FROM public.rate_limits WHERE ip_address LIKE ANY(%s)",
                                                  ([f"%{TAG}%", f"user:{lookalike}"],)).fetchall()) == sorted(
            [f"order:{TAG}-0000000000a1", f"partner:{TAG}x", f"user:{lookalike}"])
        assert _other_run_rows(owner) == (1, 1, 1, 1, 1, 1, 1, 1)
    finally:
        _drop_other_run(owner)
        owner.execute("DELETE FROM public.rate_limits WHERE ip_address = %s", (f"user:{lookalike}",))


def test_the_cleanup_deletes_by_exact_lists_only():
    import inspect
    src = inspect.getsource(sp.cleanup) + inspect.getsource(sp.delete_donations)
    deletes = ["".join(re.findall(r'"([^"]*)"', m[0])) for m in re.finditer(r'"DELETE FROM [^"]*"(?:\s*"[^"]*")*', src)]
    assert len(deletes) >= 14, deletes
    for statement in deletes:
        if " WHERE " in statement:
            assert "LIKE" not in statement and "= ANY(%" in statement, statement
    assert not any("authority_changed" in s for s in deletes)  # never deleted
    assert "'kind' = 'creator_created'" in src and "'slug' = ANY(%s::text[])" in src


@requires_db
@posix
def test_recover_cleans_an_interrupted_run_and_records_it(run_db, tmp_path):
    import json
    owner, app = run_db
    started = _now(owner)
    ids = _seed_run(owner, app)
    d = sp.journal_dir(str(tmp_path / "journal"))
    name, _ = target()
    path = sp.journal_start(d, "smoke_dev_backend", TAG, started, "api", name)
    sp.journal_update(path, suite_ip="198.51.100.10")
    app.execute("INSERT INTO public.rate_limits (ip_address, endpoint, request_count) VALUES "
                "('ip:198.51.100.10', 'auth:login', 7)")  # the shared address: recovery never touches it
    other = sp.journal_start(d, "smoke_dev_backend", OTHER, started, "api", "another_db")
    sp.journal_finish(other, {"users": 1})
    lines = []
    try:
        assert sp.recover(app, owner, d, "smoke_dev_backend", name, DOMAIN, out=lines.append
                          ) == 1  # the other database's journal stays dirty
        assert json.loads(path.read_text())["state"] == "clean" and json.loads(other.read_text())["state"] == "dirty"
        assert any(line.startswith(f"RECOVER {TAG}: clean") for line in lines), lines
        assert any(line.startswith(f"RECOVER smoke_dev_backend-{OTHER}.json: not recoverable here")
                   for line in lines), lines
        assert any(line.startswith(f"RECOVER {TAG}: run pid {os.getpid()}, boot ") for line in lines), lines
        assert owner.execute("SELECT count(*) FROM public.users WHERE id = ANY(%s::uuid[])",
                             ([ids["owner_a"], ids["admin"]],)).fetchone()[0] == 0
        assert owner.execute("SELECT count(*) FROM public.system_alerts WHERE context->>'kind' = 'authority_changed' "
                             "AND context->>'slug' = %s", (TAG + "a",)).fetchone()[0] == 4
        assert sp.start_refusal(d, "smoke_dev_backend")  # the other database's run
        lines.clear()
        assert sp.recover(app, owner, d, "smoke_dev_backend", name, DOMAIN, out=lines.append
                          ) == 1 and not any(TAG in line for line in lines)  # done once
    finally:
        assert owner.execute("SELECT request_count FROM public.rate_limits WHERE ip_address = 'ip:198.51.100.10'"
                             ).fetchall() == [(7,)]
        owner.execute("DELETE FROM public.rate_limits WHERE ip_address = 'ip:198.51.100.10'")


@requires_db
@posix
def test_recover_refuses_an_ambiguous_run_and_leaves_it_dirty_with_the_reason(run_db, tmp_path):
    import json
    owner, app = run_db
    started = _now(owner)
    ids = _seed_run(owner, app)
    owner.execute("INSERT INTO public.kyc_account_pins (user_id, account_id) VALUES (%s, 'dev')", (ids["owner_a"],))
    d = sp.journal_dir(str(tmp_path / "journal"))
    name, _ = target()
    path = sp.journal_start(d, "smoke_dev_backend", TAG, started, "api", name)
    before = _counts(owner)
    assert sp.recover(app, owner, d, "smoke_dev_backend", name, DOMAIN, out=lambda _: None) == 1
    record = json.loads(path.read_text())
    assert record["state"] == "dirty" and any("kyc_account_pins" in p for p in record["problems"])
    assert _counts(owner) == before


@requires_db
def test_the_smoke_auth_run_resolves_and_removes_only_its_own_address(strict_scratch_db):
    tag = "devsmoke-" + "0a" * 6
    with fixture_db() as owner, db() as app:
        started = _now(owner)
        mine = owner.execute("INSERT INTO public.users (email, role) VALUES (%s, 'streamer') RETURNING id::text",
                             (f"{tag}{DOMAIN}",)).fetchone()[0]
        other = owner.execute("INSERT INTO public.users (email, role) VALUES (%s, 'streamer') RETURNING id::text",
                              (f"{tag}x{DOMAIN}",)).fetchone()[0]  # a look-alike
        try:
            r = sp.resolve(owner, tag, started, DOMAIN)
            assert r["users"] == [mine] and r["creators"] == [] and r["problems"] == []
            left = sp.cleanup(app, owner, DOMAIN, started, tag=tag)
            assert all(v == 0 for v in left.values()), left
            assert owner.execute("SELECT count(*) FROM public.users WHERE id = %s", (other,)).fetchone()[0] == 1
        finally:
            owner.execute("DELETE FROM public.users WHERE email::text LIKE %s", (tag + "%",))


# ── the host's shared ip: sign-in counters: only this run's own counted hits are ever given back ─────────────────

class _Answer:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        if self._body is None:
            raise ValueError("no JSON")
        return self._body


def test_only_answers_login_itself_gave_count_as_own_ip_hits():
    from app.auth.service import ADMIN_SITE_ONLY, CHECK_EMAIL, GENERIC_LOGIN_ERROR
    counted = [(200, {"user": {}, "csrf_token": "x"}), (401, {"error": GENERIC_LOGIN_ERROR}),
               (403, {"error": ADMIN_SITE_ONLY}), (403, {"error": CHECK_EMAIL, "code": "email_verification_sent"})]
    not_counted = [(403, {"error": "Request origin not allowed"}),  # the router's origin check, before login()
                   (422, {"detail": []}), (429, None), (500, None), (502, None), (200, {"user": {}}),
                   (401, {"error": "Not signed in"}), (403, None), (401, None)]
    hits = sp.OwnIpHits()
    for status, body in counted + not_counted:
        hits.note(_Answer(status, body))
    assert hits.own == len(counted)
    assert all(sp.login_counted(s, b) for s, b in counted) and not any(sp.login_counted(s, b) for s, b in not_counted)


def test_every_sign_in_of_the_suite_is_counted_and_no_ip_counter_is_ever_deleted():
    src = SUITE.read_text(encoding="utf-8")
    assert src.count('"/api/v1/auth/login"') == 2  # login_post and Session: the only two sign-in call sites
    assert 'httpx.post(API + "/api/v1/auth/login", json=body, headers=headers, timeout=timeout)\n    IP_HITS.note(r)' in src
    assert 'headers=origin)\n        IP_HITS.note(r)' in src
    reset = src[src.index("def reset_login_counters"):src.index("class Session")]
    assert "rate_limit_keys(EMAILS)" in reset and "IP_HITS.give_back(c)" in reset
    # headroom before any further sign-in, right after the probe that reveals the address
    probe = src.index("probe = login_post(")
    assert probe < src.index("smoke_policy.ip_headroom(c, SUITE_IP)") < src.index("IP_HITS.begin(c, SUITE_IP)") \
        < src.index('owner_a = Session("owner_a"')
    assert src.index("IP_HITS.give_back(c)  # the last segment's own sign-ins") < src.index("left = cleanup(c, owner")
    for script in sorted(SUITE.parent.glob("*.py")):
        text = script.read_text(encoding="utf-8")
        assert "f\"ip:{" not in text or script.name == "smoke_policy.py", script.name
    policy = (SUITE.parent / "smoke_policy.py").read_text(encoding="utf-8")
    assert "DELETE FROM public.rate_limits WHERE ip_address LIKE" not in policy
    assert 'if not k.startswith("ip:")' in policy  # exact_rate_keys and the journaled keys drop any ip: key


def test_the_segment_sign_in_count_covers_the_suite():
    """SEGMENT_LOGINS is at least the most sign-ins between two resets, except the deliberate IP-throttle segment."""
    src = SUITE.read_text(encoding="utf-8")
    body = src[src.index("    probe = login_post("):src.index("finally:\n    for s in sessions")]
    segments, n, text, loop, loop_indent = [], 0, "", 1, -1
    for line in body.splitlines():
        if "reset_login_counters()" in line:
            segments.append((n, text))
            n, text = 0, ""
            continue
        text += line + "\n"
        indent = len(line) - len(line.lstrip())
        if line.strip() and indent <= loop_indent:
            loop, loop_indent = 1, -1  # out of the loop body
        if m := re.match(r"(\s*)for \w+ in range\((\d+)\):", line):
            loop, loop_indent = int(m[2]), len(m[1])
            continue
        n += (line.count("login_post(") + len(re.findall(r"\bSession\(", line))) * loop
    segments.append((n, text))
    marker = "# IP throttle (F2/F9)"
    throttle = [c for c, text in segments if marker in text]
    assert throttle == [21]  # the deliberate one: 20 failures and the refused 21st
    assert max(c for c, text in segments if marker not in text) == sp.SEGMENT_LOGINS
    assert sp.SEGMENT_NEED == {"auth:login": sp.SEGMENT_LOGINS, "auth:login-day": 21}
    assert [b for b, _, _ in sp.IP_LOGIN_BUCKETS] == ["auth:login", "auth:login-day"]
    from app.auth.service import LOGIN_LIMITS
    assert [(b, lim, w) for k, b, lim, w in LOGIN_LIMITS if k == "ip"] == list(sp.IP_LOGIN_BUCKETS)
    for bucket, limit, window, need, path in sp.RUN_IP_NEED:  # every call of the path counts (a conservative need)
        assert src.count(path + '"') == need + (2 if bucket == "signup:create" else 0), bucket  # + 2 refused origins
    from app.routers.signups import RATE
    assert RATE == sp.RUN_IP_NEED[0][:3]


ADDR = "198.51.100.77"


def _bucket(conn, bucket="auth:login"):
    return conn.execute("SELECT request_count, window_start FROM public.rate_limits WHERE ip_address = %s "
                        "AND endpoint = %s", (f"ip:{ADDR}", bucket)).fetchone()


def _hit(conn, n=1, bucket="auth:login"):
    """n hits as app.auth.repository.count_rate_limit counts them (same window; no rollover in a test)."""
    for _ in range(n):
        conn.execute("INSERT INTO public.rate_limits (ip_address, endpoint, request_count, window_start) "
                     "VALUES (%s, %s, 1, now()) ON CONFLICT (ip_address, endpoint) DO UPDATE SET "
                     "request_count = public.rate_limits.request_count + 1", (f"ip:{ADDR}", bucket))


def _own(hits, conn, n, bucket=None):
    for _ in range(n):
        for b in ([bucket] if bucket else ["auth:login", "auth:login-day"]):
            _hit(conn, 1, b)
        hits.note(_Answer(401, {"error": "Invalid email or password, or too many attempts. Please try again later."}))


@pytest.fixture
def ip_db(strict_scratch_db):
    with db() as app:
        app.execute("DELETE FROM public.rate_limits WHERE ip_address = %s", (f"ip:{ADDR}",))
        try:
            yield app
        finally:
            app.execute("DELETE FROM public.rate_limits WHERE ip_address = %s", (f"ip:{ADDR}",))


@requires_db
def test_a_foreign_count_on_the_shared_address_survives_every_reset(ip_db):
    app = ip_db
    _hit(app, 6)  # another client on the host, before the run
    _hit(app, 9, "auth:login-day")
    hits = sp.OwnIpHits()
    hits.begin(app, ADDR)
    for own, foreign in ((5, 2), (21, 0), (3, 4), (0, 1)):  # segments, with foreign hits in between
        _own(hits, app, own)
        _hit(app, foreign)
        _hit(app, foreign, "auth:login-day")
        given = hits.give_back(app)
        assert given == {"auth:login": own, "auth:login-day": own}, given
    assert _bucket(app)[0] == 6 + 2 + 4 + 1 and _bucket(app, "auth:login-day")[0] == 9 + 2 + 4 + 1
    assert hits.own == 0  # the next segment starts from zero


@requires_db
def test_give_back_is_capped_by_the_growth_and_never_drops_below_the_snapshot(ip_db):
    app = ip_db
    _hit(app, 5)
    hits = sp.OwnIpHits()
    hits.begin(app, ADDR)
    _hit(app, 2, "auth:login")  # the bucket grew by 2 only
    for _ in range(10):  # yet 10 answers were noted (e.g. the row was cleaned meanwhile, or a miscount)
        hits.note(_Answer(200, {"csrf_token": "x"}))
    assert hits.give_back(app)["auth:login"] == 2 and _bucket(app)[0] == 5


@requires_db
def test_a_bucket_absent_at_the_segment_start_gives_back_at_most_its_count(ip_db):
    app = ip_db
    hits = sp.OwnIpHits()
    hits.begin(app, ADDR)
    assert hits.start == {"auth:login": None, "auth:login-day": None}
    _own(hits, app, 3, "auth:login")
    _hit(app, 1)  # a foreign hit after the row appeared
    assert hits.give_back(app) == {"auth:login": 3, "auth:login-day": 0}  # min(own 3, count 4); no day row at all
    assert _bucket(app)[0] == 1


@requires_db
def test_a_rolled_over_window_gives_back_nothing(ip_db):
    app = ip_db
    _hit(app, 4)
    hits = sp.OwnIpHits()
    hits.begin(app, ADDR)
    _own(hits, app, 3, "auth:login")
    app.execute("UPDATE public.rate_limits SET window_start = window_start + interval '1 second', request_count = 1 "
                "WHERE ip_address = %s AND endpoint = 'auth:login'", (f"ip:{ADDR}",))  # a new window began
    assert hits.give_back(app)["auth:login"] == 0 and _bucket(app)[0] == 1


@requires_db
def test_give_back_without_a_known_address_touches_nothing(ip_db):
    app = ip_db
    _hit(app, 3)
    hits = sp.OwnIpHits()
    _own(hits, app, 2, "auth:login")  # the probe: before the address is known
    assert hits.give_back(app) == {} and _bucket(app)[0] == 5


@requires_db
def test_the_run_refuses_without_sign_in_headroom_on_the_shared_address(ip_db):
    app = ip_db
    assert sp.ip_headroom(app, ADDR) is None  # no row: full headroom
    _hit(app, 20 - sp.SEGMENT_LOGINS)
    assert sp.ip_headroom(app, ADDR) is None  # exactly enough
    _hit(app, 1)
    why = sp.ip_headroom(app, ADDR)
    assert why and "auth:login holds 13 hit(s)" in why and "never cleared" in why
    app.execute("UPDATE public.rate_limits SET window_start = now() - interval '16 minutes' WHERE ip_address = %s "
                "AND endpoint = 'auth:login'", (f"ip:{ADDR}",))
    assert sp.ip_headroom(app, ADDR) is None  # an expired window holds nothing
    _hit(app, 80, "auth:login-day")
    assert "auth:login-day holds 80" in sp.ip_headroom(app, ADDR)
    app.execute("DELETE FROM public.rate_limits WHERE ip_address = %s", (f"ip:{ADDR}",))
    _hit(app, 3, "signup:create")
    assert sp.ip_headroom(app, ADDR) is None  # 3 + the run's 2 = the limit of 5
    _hit(app, 1, "signup:create")
    assert "signup:create holds 4" in sp.ip_headroom(app, ADDR)


@requires_db
def test_cleanup_never_touches_the_shared_address(run_db, tmp_path):
    owner, app = run_db
    started = _now(owner)
    _seed_run(owner, app)
    for bucket in ("auth:login", "auth:login-day", "signup:create", "auth:verify-email"):
        app.execute("INSERT INTO public.rate_limits (ip_address, endpoint, request_count) VALUES (%s, %s, 11)",
                    (f"ip:{ADDR}", bucket))
    try:
        if hasattr(os, "getuid"):  # an ip: key in a journal is refused, never deleted
            d = sp.journal_dir(str(tmp_path / "journal"))
            path = sp.journal_start(d, "smoke_dev_backend", TAG, started, "api", target()[0])
            sp.journal_update(path, suite_ip=ADDR, identities={"rate_keys": [f"ip:{ADDR}"]})
            with pytest.raises(sp.CleanupRefused, match="is not one of this run's keys"):
                sp.cleanup(app, owner, DOMAIN, started, tag=TAG, journal=path)
        left = sp.cleanup(app, owner, DOMAIN, started, tag=TAG)
        assert all(v == 0 for v in left.values()), left
        assert owner.execute("SELECT count(*) FROM public.rate_limits WHERE ip_address = %s AND request_count = 11",
                             (f"ip:{ADDR}",)).fetchone()[0] == 4
    finally:
        app.execute("DELETE FROM public.rate_limits WHERE ip_address = %s", (f"ip:{ADDR}",))


# ── the donation delete: one verified transaction; the credit guard is never touched ────────────────────────────────

def _guard_enabled():
    with fixture_db() as other:  # a second connection: what everyone else sees
        return other.execute("SELECT tgenabled FROM pg_trigger WHERE tgname = 'donations_credit_delete_guard' "
                             "AND tgrelid = 'public.donations'::regclass").fetchone()


def _donations_of(owner, ids):
    return owner.execute("SELECT count(*) FROM public.donations WHERE id = ANY(%s::uuid[])", (ids,)).fetchone()[0]


class Recording(FailingConn):
    """The owner connection, recording every statement."""

    def __init__(self, conn):
        super().__init__(conn, None)
        self.sql = []

    def execute(self, sql, args=()):
        self.sql.append(sql)
        return self.conn.execute(sql, args)


@requires_db
@pytest.mark.parametrize("fail_on", ["DELETE FROM public.donations", "DELETE FROM public.jobs",
                                     "SELECT id::text, order_id"])
def test_a_failure_inside_the_donation_delete_deletes_nothing_and_the_guard_stays_on(run_db, fail_on):
    owner, app = run_db
    started = _now(owner)
    ids = _seed_run(owner, app)
    assert _guard_enabled() == ("O",)
    r = sp.resolve(owner, TAG, started, DOMAIN)
    with pytest.raises(psycopg.errors.QueryCanceled):
        sp.delete_donations(FailingConn(owner, fail_on), r, started)
    assert _guard_enabled() == ("O",) and _donations_of(owner, [ids["donation"]]) == 1
    rec = Recording(owner)
    assert sp.delete_donations(rec, r, started) == 1 and _guard_enabled() == ("O",)
    assert _donations_of(owner, [ids["donation"]]) == 0
    assert not [q for q in rec.sql if re.search(r"ALTER\s+TABLE|TRIGGER|session_replication_role", q, re.I)], rec.sql


def _credit(owner, donation):
    """Approve (credit, through the 0031 writer) as the owner: what a run must never do."""
    owner.execute("UPDATE public.donations SET moderation_status = 'approved' WHERE id = %s", (donation,))
    assert owner.execute("SELECT credited_inr FROM public.donations WHERE id = %s", (donation,)).fetchone()[0] > 0


def _uncredit(owner, donation):
    """Test teardown: reject it (the writer debits it), so the guard lets the teardown delete it."""
    owner.execute("UPDATE public.donations SET moderation_status = 'rejected' WHERE id = %s", (donation,))


@requires_db
def test_a_credited_donation_of_the_run_stops_the_delete_loudly_and_the_guard_stays_on(run_db):
    owner, app = run_db
    started = _now(owner)
    ids = _seed_run(owner, app)
    r = sp.resolve(owner, TAG, started, DOMAIN)
    _credit(owner, ids["donation"])
    try:
        with pytest.raises(sp.CleanupError, match="is credited"):
            sp.delete_donations(owner, r, started)
        assert _guard_enabled() == ("O",) and _donations_of(owner, [ids["donation"]]) == 1
    finally:
        _uncredit(owner, ids["donation"])


@requires_db
def test_a_run_creator_with_any_credit_history_refuses_the_whole_cleanup(run_db):
    """Credited then debited (net 0, nothing credited now): its credit events would still be orphaned."""
    owner, app = run_db
    started = _now(owner)
    ids = _seed_run(owner, app)
    _credit(owner, ids["donation"])
    _uncredit(owner, ids["donation"])
    before = _counts(owner)
    with pytest.raises(sp.CleanupRefused, match="donation_credit_events"):
        sp.cleanup(app, owner, DOMAIN, started, tag=TAG)
    assert _counts(owner) == before and _guard_enabled() == ("O",)


ORPHANS = ("SELECT count(*) FROM public.donation_credit_events e "
           "WHERE NOT EXISTS (SELECT 1 FROM public.streamers s WHERE s.id = e.streamer_id)")


@requires_db
def test_a_run_against_the_database_leaves_no_orphaned_credit_history(run_db):
    """A run's money comes from the permanent fixture; its own donations stay uncredited. After the cleanup no credit
    event names a creator that no longer exists, and the fixture is untouched."""
    import smoke_fixture as sf
    owner, app = run_db
    slug = "smokefixture-harness"
    with owner.transaction():
        sf.create(owner, slug)
    try:
        orphans = owner.execute(ORPHANS).fetchone()[0]
        started = _now(owner)
        ids = _seed_run(owner, app)
        run_creators = [ids["a"]]
        assert sp.cleanup(app, owner, DOMAIN, started, tag=TAG)["creators"] == 0
        assert owner.execute(ORPHANS).fetchone()[0] == orphans
        assert owner.execute("SELECT count(*) FROM public.donation_credit_events WHERE streamer_id = ANY(%s::uuid[])",
                             (run_creators,)).fetchone()[0] == 0
        assert sf.problems(owner, slug) == [] and _guard_enabled() == ("O",)
    finally:
        _drop_fixture(owner, slug)


def _drop_fixture(owner, slug):
    """Test teardown of a scratch fixture: debit through the writer (reject), then delete; the guard stays on."""
    owner.execute("UPDATE public.donations SET moderation_status = 'rejected' WHERE order_id LIKE %s", (slug + "-%",))
    owner.execute("DELETE FROM public.jobs WHERE dedupe_key IN (SELECT id::text FROM public.donations "
                  "WHERE order_id LIKE %s)", (slug + "-%",))
    owner.execute("DELETE FROM public.donations WHERE order_id LIKE %s", (slug + "-%",))
    owner.execute("DELETE FROM public.streamers WHERE streamer_slug = %s", (slug,))


def test_no_smoke_script_ever_disables_a_trigger_or_a_guard():
    """CI grep guard: nothing under tests/e2e may switch a database guard off (owner decision 2026-12-14)."""
    root = Path(__file__).resolve().parents[2] / "tests" / "e2e"
    pattern = re.compile(r"DISABLE\s+(TRIGGER|RULE|ROW\s+LEVEL)|session_replication_role|NO\s+FORCE\s+ROW", re.I)
    hits = [f"{f.name}:{n}" for f in sorted(root.iterdir()) if f.suffix in (".py", ".sh", ".sql")
            for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1) if pattern.search(line)]
    assert not hits, hits
    assert len([f for f in root.iterdir() if f.suffix == ".py"]) >= 5  # the guard really scanned the suites


def test_the_suite_never_writes_a_credited_donation_of_its_own():
    src = (Path(__file__).resolve().parents[2] / "tests" / "e2e" / "smoke_dev_backend.py").read_text(encoding="utf-8")
    calls = re.findall(r"make_donation\(([^)]*)\)", src)
    assert calls and not [c for c in calls if "approved" in c], calls
    assert 'if moderation not in ("pending", "rejected")' in src


@requires_db
@pytest.mark.parametrize("change", ["moved to another creator", "order renamed", "a new donation of the creator"])
def test_a_donation_that_changed_since_resolution_aborts_the_delete(run_db, change):
    owner, app = run_db
    started = _now(owner)
    ids = _seed_run(owner, app)
    r = sp.resolve(owner, TAG, started, DOMAIN)
    other = _creator(owner, "realkeep-moved")
    added = None
    if change == "moved to another creator":
        owner.execute("UPDATE public.donations SET streamer_id = %s WHERE id = %s", (other, ids["donation"]))
    elif change == "order renamed":
        owner.execute("UPDATE public.donations SET order_id = 'realkeep-order-1' WHERE id = %s", (ids["donation"],))
    else:
        added = owner.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, "
                              "amount_inr, payment_status, moderation_status) VALUES (%s, %s, 'Smoke', 10, 'INR', 10, "
                              "'success', 'pending') RETURNING id::text", (ids["a"], f"{TAG}-0f0f0f0f0f0f")).fetchone()[0]
    with pytest.raises(sp.CleanupError, match="changed since it was resolved"):
        sp.delete_donations(owner, r, started)
    assert _guard_enabled() == ("O",)
    assert _donations_of(owner, [ids["donation"]] + ([added] if added else [])) == (2 if added else 1)
    owner.execute("DELETE FROM public.donations WHERE streamer_id = %s", (other,))


class CrashAfter(FailingConn):
    """A connection whose process 'dies' right after one statement ran (KeyboardInterrupt is not an Exception, so the
    cleanup does not catch it, as with a kill)."""

    def execute(self, sql, args=()):
        result = self.conn.execute(sql, args)
        if self.fail_on in sql:
            raise KeyboardInterrupt("killed")
        return result


@requires_db
@posix
@pytest.mark.parametrize("why", ["another name", "no mark"])
def test_a_database_that_is_not_disposable_keeps_every_row_and_nobody_can_sign_in(run_db, tmp_path, monkeypatch, why):
    """DEV holds real records: the owner's role deletes nothing there, whatever its name says. The run's rows stay and
    are reported, its accounts are off, and the journal does not block the next run."""
    import json
    owner, app = run_db
    if why == "another name":
        monkeypatch.setattr(sp, "DISPOSABLE_DATABASES", frozenset({"hyperchat_other"}))
    else:
        monkeypatch.setattr(sp, "DISPOSABLE_MARK", "another mark")
    started = _now(owner)
    ids = _seed_run(owner, app)
    owner.execute("INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, "
                  "absolute_expires_at) VALUES (%s, 'smk-kept', 'x', now() + interval '1 day', now() + interval '1 day')",
                  (ids["admin"],))
    before = _counts(owner)
    d = sp.journal_dir(str(tmp_path / "journal"))
    path = sp.journal_start(d, "smoke_dev_backend", TAG, started, "api", target()[0])
    left = sp.cleanup(app, owner, DOMAIN, started, tag=TAG, journal=path)
    assert isinstance(left, sp.Kept) and left["creators"] == 1 and left["users"] == 2, left
    assert set(left.open.values()) == {0}, left.open
    after = _counts(owner)
    assert after[:4] + after[5:] == before[:4] + before[5:]  # all but this run's own counters
    assert owner.execute("SELECT count(*) FROM public.users u LEFT JOIN public.sessions s ON s.user_id = u.id AND "
                         "s.revoked_at IS NULL WHERE u.id = ANY(%s::uuid[]) AND (u.is_active OR s.id IS NOT NULL)",
                         ([ids["owner_a"], ids["admin"]],)).fetchone()[0] == 0
    assert owner.execute("SELECT is_active FROM public.users WHERE email = 'keep-admin@realkeep.invalid'"
                         ).fetchone() in (None, (True,))
    assert sp.journal_finish(path, left) == "kept" and json.loads(path.read_text())["state"] == "kept"
    assert sp.start_refusal(d, "smoke_dev_backend") is None
    left.open["active users"] = 1
    assert sp.journal_finish(path, left) == "dirty"  # access left open is never "kept"


def test_only_the_ci_database_is_disposable():
    assert sp.DISPOSABLE_DATABASES == {"hyperchat_ci"}  # never DEV (owner, 2026-12-22)


@requires_db
@posix
def test_a_cleanup_killed_midway_is_finished_by_recover_from_the_journaled_identities(run_db, tmp_path):
    import json
    owner, app = run_db
    started = _now(owner)
    ids = _seed_run(owner, app)
    d = sp.journal_dir(str(tmp_path / "journal"))
    name, _ = target()
    path = sp.journal_start(d, "smoke_dev_backend", TAG, started, "api", name)
    with pytest.raises(KeyboardInterrupt):
        sp.cleanup(app, CrashAfter(owner, "DELETE FROM public.streamers"), DOMAIN, started, tag=TAG, journal=path)
    record = json.loads(path.read_text())
    assert record["state"] == "running"  # killed: the run never finished
    journaled = record["identities"]  # written (and fsynced) before the first delete
    assert journaled["slugs"] == [TAG + "a"] and journaled["creators"] == [ids["a"]]
    assert f"user:{ids['owner_a']}" in journaled["rate_keys"] and journaled["donations"] == [ids["donation"]]
    assert sp.resolve(owner, TAG, started, DOMAIN)["slugs"] == []  # a fresh resolution no longer finds the creator
    orphan = "SELECT count(*) FROM public.system_alerts WHERE context->>'kind' = %s AND context->>'slug' = %s"
    assert owner.execute(orphan, ("creator_created", TAG + "a")).fetchone()[0] == 1  # only the journal knows it
    assert "(running;" in sp.start_refusal(d, "smoke_dev_backend")
    lines = []
    assert sp.recover(app, owner, d, "smoke_dev_backend", name, DOMAIN, out=lines.append) == 0, lines
    assert json.loads(path.read_text())["state"] == "clean"
    assert owner.execute(orphan, ("creator_created", TAG + "a")).fetchone()[0] == 0
    assert owner.execute(orphan, ("authority_changed", TAG + "a")).fetchone()[0] == 4
    assert owner.execute("SELECT count(*) FROM public.users WHERE id = ANY(%s::uuid[])",
                         ([ids["owner_a"], ids["admin"]],)).fetchone()[0] == 0
    assert sp.start_refusal(d, "smoke_dev_backend") is None and _guard_enabled() == ("O",)


@requires_db
@posix
@pytest.mark.parametrize("case", ["a real user's id", "a real creator's slug", "a foreign rate key", "malformed",
                                  "a non-uuid id", "an unknown field"])
def test_recover_refuses_journaled_identities_that_are_not_provably_the_runs(run_db, tmp_path, case):
    import json
    owner, app = run_db
    started = _now(owner)
    ids = _seed_run(owner, app)
    real = _user(owner, None, email="keep-journal@realkeep.invalid")
    real_c = _creator(owner, "realkeep-journal")
    identities = {"a real user's id": {"users": [real]}, "a real creator's slug": {"slugs": ["realkeep-journal"]},
                  "a foreign rate key": {"rate_keys": [f"user:{real}"]}, "malformed": {"users": real},
                  "a non-uuid id": {"users": ["x'); DROP TABLE public.users; --"]},
                  "an unknown field": {"emails": ["keep-journal@realkeep.invalid"]}}[case]
    app.execute("INSERT INTO public.rate_limits (ip_address, endpoint) VALUES (%s, 'smoke:test')", (f"user:{real}",))
    d = sp.journal_dir(str(tmp_path / "journal"))
    name, _ = target()
    path = sp.journal_start(d, "smoke_dev_backend", TAG, started, "api", name)
    sp.journal_update(path, identities=identities)
    before = _counts(owner)
    lines = []
    assert sp.recover(app, owner, d, "smoke_dev_backend", name, DOMAIN, out=lines.append) == 1, lines
    record = json.loads(path.read_text())
    assert record["state"] == "dirty" and record["problems"], record
    assert _counts(owner) == before
    assert owner.execute("SELECT count(*) FROM public.users WHERE id = ANY(%s::uuid[])",
                         ([real, ids["owner_a"]],)).fetchone()[0] == 2
    assert owner.execute("SELECT count(*) FROM public.streamers WHERE id = %s", (real_c,)).fetchone()[0] == 1
    assert owner.execute("SELECT count(*) FROM public.rate_limits WHERE ip_address = %s", (f"user:{real}",)
                         ).fetchone()[0] == 1


@requires_db
def test_a_changed_donation_stops_the_cleanup_before_anything_else_is_deleted(run_db):
    owner, app = run_db
    started = _now(owner)
    ids = _seed_run(owner, app)

    class ChangeAfterResolution(FailingConn):  # the donation moves between resolution and the delete
        def execute(self, sql, args=()):
            if "LOCK TABLE public.donations" in sql:
                with fixture_db() as other:
                    other.execute("UPDATE public.donations SET order_id = 'realkeep-order-2' WHERE id = %s",
                                  (ids["donation"],))
            return self.conn.execute(sql, args)
    with pytest.raises(sp.CleanupError) as exc:
        sp.cleanup(app, ChangeAfterResolution(owner, None), DOMAIN, started, tag=TAG)
    assert "changed since it was resolved" in str(exc.value)
    assert _guard_enabled() == ("O",)
    for table, key in (("donations", ids["donation"]), ("streamers", ids["a"]), ("users", ids["owner_a"])):
        assert owner.execute(f"SELECT count(*) FROM public.{table} WHERE id = %s", (key,)).fetchone()[0] == 1, table
