"""End-to-end smoke suite for the DEPLOYED DEV backend: synthetic, self-cleaning, repeatable.

Runs ON THE VPS, as root, from a checkout of this repository at the deployed commit (it needs peer access to the DEV
database to seed and remove synthetic rows, systemctl and the logs):
    /opt/hyperchat/current/venv/bin/python tests/e2e/smoke_dev_backend.py
Environment (defaults = v2 development):
    HYPERCHAT_SMOKE_API       https://api.quicktestspace.site
    HYPERCHAT_SMOKE_DB        hyperchat_dev:5433          (refuses hyperchat and hyperchat_restore_test)
    HYPERCHAT_SMOKE_ORIGIN    https://app.quicktestspace.site   session tier: login, invite acceptance, signed-in writes
    HYPERCHAT_SMOKE_ADMIN_ORIGIN  (= HYPERCHAT_SMOKE_ORIGIN)   admin tier: the admin's sign-in and session, anonymous
                                                          /api/v1/admin/* and /api/v1/auth/mfa/* probes
    HYPERCHAT_SMOKE_DONOR_ORIGIN  (= HYPERCHAT_SMOKE_ORIGIN)   donor tier: donor POSTs under /api/v1/public/
    HYPERCHAT_SMOKE_JOURNAL_DIR   /var/lib/hyperchat-smoke   root-only run journals (0700 dir, 0600 files)
    HYPERCHAT_SMOKE_LOCAL     /run/hyperchat-api.sock     the DEV API's Unix socket (release / environment details;
                                                          root or group www-data, as the suite runs on the server)
    HYPERCHAT_SMOKE_MEDIA_PROTECTED 1 once the bucket is protected (the stored media URL must then be refused)
    HYPERCHAT_SMOKE_ENV_FILE  /etc/hyperchat/api.env      read only (bots flag, public contact values, R2)

Safety: refuses to run unless the API reports environment "development", the database is not a production or
restore database, the API is not api.hyperchat.space, and bots are disabled. It never changes configuration,
never creates a Razorpay order, never writes to R2 (except the approval-gated upload-cleanup section), never sends
email and never calls a TTS or transcription provider; checks that would need any of that are reported as BLOCKED with the credential or approval they need.
Approving a synthetic donation makes the worker publish realtime events to the DEV Pusher app (realtime is on in
DEV). The admin actions it tests also record operator alerts that the alert-delivery process posts to the DEV
operator Discord channel, about 7 per full run (ids and codes only, the synthetic run's): authority_changed x4
(user_updated is_active false and true, soundboard_revoked, email_recovered) and creator_created x3 (admin create,
application approval, D6 create). They are the off-host record of the action under test, so the suite keeps them;
nothing else leaves the server. Every synthetic row is recognizable by the run's tag (users
<TAG>-*@authtest.invalid, creators, orders and partners <TAG>*) and removed at the end, and the cleanup is verified. The synthetic accounts'
own rate-limit counters are cleared by exact key. The host's own ip:<addr> counters are shared with every other client
on the host, so they are never deleted: between sign-in blocks the two ip sign-in buckets get back only this run's own
counted hits (smoke_policy.OwnIpHits), the rest expire, and the run refuses (exit 2) right after its probe when the
address lacks the room the run needs (smoke_policy.ip_headroom). Nothing secret is printed.
Money: a run never credits money. Credited donations can never be deleted (0031) and their credit history outlives a
deleted creator, so the credited donations the suite reads, hides and unhides are the permanent DEV fixture's
(smoke_fixture.py, created once with an owner go; docs/operations/dev-smoke-fixture.md). The run refuses (exit 2) before
its first write unless the fixture is exactly in its starting state, restores what it changes through the API, and checks
the fixture again at the end. Its own donations stay uncredited; the cleanup never touches a database guard and refuses,
loudly, a credited donation or any credit history of the run's creators.
Feature sections (payments-account D6, payment-health D7, admin-email D11, owner-transfer D13, upload-cleanup D9,
public-config D5, ...) report BLOCKED while the deployed release predates them. upload-cleanup also writes and deletes a few synthetic
objects in the DEV R2 bucket, so it runs only with HYPERCHAT_SMOKE_R2=1 (an explicit approval) and otherwise reports
BLOCKED; it runs the deployed cleanup on this run's keys only, with the clock moved 25 hours ahead. The owner-transfer section moves a synthetic creator between two synthetic
users only; no real creator or account is touched.
Rehearsal mode: HYPERCHAT_SMOKE_EXPECT_HEAD=0028 (docs/operations/dev-rehearsal-0020-0028.md) requires the database
at exactly that head and turns every BLOCKED that is not an approved external integration (e.g. "not deployed on DEV
yet") into a FAIL. Rules: smoke_policy.py (tested in backend/tests/test_smoke_harness.py).
Origin tiers: each request carries the origin of its tier (smoke_policy.origin_tier); when the tiers differ, the
suite also checks that the wrong tier is refused (an admin sign-in from the session origin; a donor POST from the
admin origin, when the session, admin and donor origins are all distinct).
Run journal: one host lock in the journal directory (both suites and --recover; a second process refuses, exit 2).
Before its first write the run records itself (tag, start, pid, boot id, process start time, API, database); before
its first delete the cleanup journals the exact identities it resolved. The record becomes "clean" after a verified
clean cleanup, "kept" where the rows stay (every database but the disposable CI one: the accounts are switched off, the
rows are reported and never deleted), otherwise "dirty". A run refuses to start (exit 2) while any journal is "running"
(an interrupted run: the lock is held), "dirty", or cannot be trusted; `smoke_dev_backend.py --recover`
then cleans up exactly that run's rows
(smoke_policy.cleanup: exact identities, nothing when anything is ambiguous) and records the result.
Exit code: 0 = every runnable check passed (only approved external BLOCKED remain), 1 = a check failed, 2 = refused.
"""

import os
import re
import secrets
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
from app.auth.passwords import hash_password  # noqa: E402
from app.auth.service import ADMIN_SITE_ONLY  # noqa: E402
from app.auth.service import GENERIC_LOGIN_ERROR as GENERIC  # noqa: E402
from app.auth.tokens import sha256_hex  # noqa: E402
from app.payments.figures import GOAL_PROGRESS  # noqa: E402
import smoke_fixture  # noqa: E402
import smoke_policy  # noqa: E402
from smoke_policy import (ADMIN_INSERT, FEATURE_HEADS, USER_INSERT, Results, SmokeError, ceremony_refused_safely,  # noqa: E402
                          cleanup, enforcement_draft, head_at_least, head_check, mfa_status_ok, parse_expect_head,
                          rate_limit_keys, refusal, suite_ip)

API = os.environ.get("HYPERCHAT_SMOKE_API", "https://api.quicktestspace.site").rstrip("/")
LOCAL = os.environ.get("HYPERCHAT_SMOKE_LOCAL", "/run/hyperchat-api.sock")
DB_NAME, DB_PORT = os.environ.get("HYPERCHAT_SMOKE_DB", "hyperchat_dev:5433").split(":")
ENV_FILE = os.environ.get("HYPERCHAT_SMOKE_ENV_FILE", "/etc/hyperchat/api.env")
DSN = f"host=/var/run/postgresql port={DB_PORT} dbname={DB_NAME} user=hyperchat_app"
DOMAIN = smoke_policy.DOMAIN
TAG = "authtest-sm" + secrets.token_hex(3)  # this run's creators: <TAG>a, <TAG>b, <TAG>c
SOCKET = "1234.5678"
STARTED = datetime.now(UTC)

secrets_seen: list[str] = []  # tokens and passwords that must never appear in a log
EMAILS: set[str] = set()  # every synthetic address this run used: its rate-limit keys derive from them
REFUSED_INVITE: str | None = None  # guarded email: the invitation the allowlist refused (its id, for the log check)
SUITE_IP: str | None = None  # the address the API sees for this host (from the run's own probe row)


def refuse(why: str) -> None:
    print(f"REFUSED: {why}", file=sys.stderr)
    sys.exit(2)


try:
    EXPECT_HEAD = parse_expect_head(os.environ.get("HYPERCHAT_SMOKE_EXPECT_HEAD"))
except SmokeError as exc:
    refuse(str(exc))
try:
    ORIGINS = smoke_policy.parse_origins(os.environ)
except SmokeError as exc:
    refuse(str(exc))
ORIGIN = {"origin": ORIGINS["session"]}  # login, invite acceptance, signed-in writes
ADMIN_ORIGIN = {"origin": ORIGINS["admin"]}  # the admin session; anonymous /api/v1/admin/* and /auth/mfa/* probes
DONOR_ORIGIN = {"origin": ORIGINS["donor"]}  # donor POSTs under /api/v1/public/
if sys.argv[1:] not in ([], ["--recover"]):
    refuse("usage: smoke_dev_backend.py [--recover]")
RECOVER = sys.argv[1:] == ["--recover"]
R = Results(strict=EXPECT_HEAD is not None, out=lambda line: print(line, flush=True))
check, blocked = R.check, R.blocked


def db() -> psycopg.Connection:
    return psycopg.connect(DSN, autocommit=True)


def fixture_db() -> psycopg.Connection:
    """Synthetic creators and historical donations are written as the migrator (like the legacy import): the runtime
    role cannot create legacy-track creators and its only donation insert is checkout (migration 0020)."""
    conn = psycopg.connect(DSN.replace("user=hyperchat_app", "user=hyperchat_migrator"), autocommit=True)
    conn.execute("SET ROLE hyperchat_owner")
    return conn


def as_postgres(sql: str) -> str:
    out = subprocess.run(["runuser", "-u", "postgres", "--", "psql", "-X", "-At", "-p", DB_PORT, "-d", DB_NAME,
                          "-c", sql], capture_output=True, text=True, cwd="/")
    return (out.stdout or out.stderr).strip()


def password() -> str:
    pw = "Sm-" + secrets.token_urlsafe(18)
    secrets_seen.append(pw)
    return pw


def make_user(name: str, pw: str | None, role: str = "streamer", streamer_id: str | None = None,
              active: bool = True) -> str:
    with fixture_db() as c:  # since 0118 the general runtime role writes no account at all
        if role == "admin":
            return c.execute(ADMIN_INSERT, (email(name), hash_password(pw) if pw else None)).fetchone()[0]
        return c.execute(USER_INSERT, (email(name), hash_password(pw) if pw else None, role, streamer_id,
                                       active)).fetchone()[0]


def email(name: str) -> str:
    address = f"{TAG}-{name}{DOMAIN}"
    EMAILS.add(address)
    return address


def make_creator(suffix: str, owner: str | None) -> str:
    """An active legacy-track creator, as existing creators are after migration 0020."""
    with fixture_db() as c:
        return c.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, user_id, status, kyc_track, "
                         "kyc_baseline_owner_id) VALUES (%s, %s, %s, 'active', 'legacy', %s) RETURNING id::text",
                         (TAG + suffix, "Smoke " + suffix.upper(), owner, owner)).fetchone()[0]


def make_donation(streamer_id: str, donor: str, amount: int, moderation: str = "pending",
                  message: str | None = "Synthetic smoke message") -> str:
    """A paid, UNCREDITED donation of this run (pending or rejected): a run never credits money; the credited donations
    are the permanent fixture's (smoke_fixture.py). The cleanup refuses a credited one and never lifts the guard."""
    if moderation not in ("pending", "rejected"):
        raise SmokeError(f"a run never writes a credited donation (moderation {moderation!r}); use the fixture")
    with fixture_db() as c:
        return c.execute(
            "INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, amount_inr, "
            "payment_status, moderation_status, message, message_visible) VALUES (%s, %s, %s, %s, 'INR', %s, "
            "'success', %s, %s, true) RETURNING id::text",
            (streamer_id, f"{TAG}-{secrets.token_hex(6)}", donor, amount, amount, moderation, message)).fetchone()[0]


IP_HITS = smoke_policy.OwnIpHits()  # this run's own counted hits on the host's shared ip: sign-in buckets


def login_post(body: dict, headers: dict, timeout: float = 15) -> httpx.Response:
    """Every sign-in of the suite: the answer is counted toward this run's own ip: hits when login() gave it."""
    r = httpx.post(API + "/api/v1/auth/login", json=body, headers=headers, timeout=timeout)
    IP_HITS.note(r)
    return r


def reset_login_counters() -> None:
    """The suite signs in more often than the IP limit allows (20 per 15 minutes). Clear its synthetic accounts'
    sign-in counters (exact keys), and give the host's shared ip: buckets back only this run's own counted hits since
    the last reset (smoke_policy.OwnIpHits): the ip: rows are never deleted, other clients' hits stay."""
    with db() as c:
        smoke_policy.reset_login_counters(c, rate_limit_keys(EMAILS))
        IP_HITS.give_back(c)


class Session:
    """One signed-in browser: its own cookie jar, the CSRF header for writes."""

    def __init__(self, who: str, pw: str, origin: str | None = None):
        origin = {"origin": origin or ORIGINS["session"]}  # an admin's session lives on the admin origin only
        self.client = httpx.Client(base_url=API, timeout=20)
        r = self.client.post("/api/v1/auth/login", json={"email": email(who), "password": pw}, headers=origin)
        IP_HITS.note(r)
        self.status = r.status_code
        self.csrf = r.json().get("csrf_token", "") if r.status_code == 200 else ""
        self.headers = {**origin, "x-csrf-token": self.csrf}
        token = self.client.cookies.get("__Host-hc_session")
        secrets_seen.extend(t for t in (self.csrf, token) if t)

    def get(self, path, **kw):
        return self.client.get(path, **kw)

    def write(self, method, path, **kw):
        return self.client.request(method, path, headers={**self.headers, **kw.pop("headers", {})}, **kw)


def wait_for(predicate, seconds: float = 60, step: float = 1.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    return None


# ── preconditions: DEV only, bots off ───────────────────────────────────────
why = refusal(DB_NAME, API, {"environment": "development"}, LOCAL)  # the URLs first, before any request
if why:
    refuse(why)
try:
    with httpx.Client(transport=httpx.HTTPTransport(uds=LOCAL), timeout=10) as on_socket:
        LOCAL_HEALTH = on_socket.get("http://localhost/health").json()
except (httpx.HTTPError, ValueError) as exc:
    refuse(f"cannot read the local health endpoint ({type(exc).__name__})")
why = refusal(DB_NAME, API, LOCAL_HEALTH if isinstance(LOCAL_HEALTH, dict) else {}, LOCAL)
if why:
    refuse(f"{why} ({LOCAL})")
env_text = Path(ENV_FILE).read_text() if Path(ENV_FILE).exists() else ""
bots_flag = re.search(r"^HYPERCHAT_BOTS_ENABLED=(.*)$", env_text, re.M)
if bots_flag and bots_flag.group(1).strip().lower() in ("1", "true", "yes", "on"):
    refuse("bots are enabled on DEV; this suite only runs with bots disabled")
# the deployed email and Google configuration decides what the invitation and sign-in checks must see; the suite never
# sends email: with Resend on, every synthetic address must be off the recipient allowlist (smoke_policy.email_mode)
CFG = smoke_policy.config_values(env_text)
try:
    EMAIL_MODE = smoke_policy.email_mode(CFG, [email("invitee"), email("pending"), email("reset")])
except ValueError as exc:
    refuse(str(exc))
with db() as c:
    if c.execute("SELECT current_database()").fetchone()[0] != DB_NAME:
        refuse("connected to an unexpected database")
try:
    JOURNALS = smoke_policy.journal_dir(os.environ.get("HYPERCHAT_SMOKE_JOURNAL_DIR") or smoke_policy.JOURNAL_DIR)
    smoke_policy.acquire_lock(JOURNALS)  # held until exit: both suites and --recover; before any journal is read
except (SmokeError, OSError) as exc:
    refuse(f"run journal: {exc}")
if RECOVER:
    with db() as c, fixture_db() as owner:
        sys.exit(smoke_policy.recover(c, owner, JOURNALS, "smoke_dev_backend", DB_NAME,
                                      out=lambda line: print(line, flush=True)))
why = smoke_policy.start_refusal(JOURNALS, "smoke_dev_backend")
if why:
    refuse(why)
# The permanent fixture (smoke_fixture.py) must be exactly as created, or the run refuses before its first write.
with fixture_db() as c:
    why = smoke_fixture.problems(c)
    FIXTURE_DONATIONS = smoke_fixture.donation_ids(c)
    FIXTURE_DAY = (c.execute("SELECT min(created_at) FROM public.donations WHERE id = ANY(%s::uuid[])",
                             (list(FIXTURE_DONATIONS.values()) or [None],)).fetchone()[0] or STARTED)
FIXTURE_DAY = (FIXTURE_DAY + timedelta(hours=5, minutes=30)).date().isoformat()  # export days are IST
if why:
    refuse("the smoke fixture is not in its starting state: " + "; ".join(why))
FIXTURE_TOUCHED: list[str] = []  # fixture donations this run changed and has not yet verified restored
JOURNAL = smoke_policy.journal_start(JOURNALS, "smoke_dev_backend", TAG, STARTED, API, DB_NAME)  # before any write

print(f"DEV backend smoke suite: run {TAG}, API {API}, release {LOCAL_HEALTH.get('release')}"
      + (f", REHEARSAL: expect head {EXPECT_HEAD}" if EXPECT_HEAD else ""), flush=True)
ids: dict[str, str] = {}
sessions: list[Session] = []
DONOR_PROBE = False  # set in the public section when the three origins are distinct
try:
    # ── core / platform ─────────────────────────────────────────────────────
    S = "core"
    pub = httpx.get(API + "/health", timeout=15)
    check(S, "public /health: status only (F5)", pub.status_code == 200
          and pub.json() == {"status": "ok", "database": {"status": "ok"}}, pub.text)
    release = Path("/opt/hyperchat/current/backend/RELEASE").read_text().strip() \
        if Path("/opt/hyperchat/current/backend/RELEASE").exists() else ""
    check(S, "local /health: release, environment, database", LOCAL_HEALTH.get("status") == "ok"
          and LOCAL_HEALTH.get("release") == release and LOCAL_HEALTH.get("database", {}).get("status") == "ok",
          str(LOCAL_HEALTH))
    for unit in ("hyperchat-api", "hyperchat-worker"):
        state = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True).stdout.strip()
        check(S, f"{unit} active", state == "active", state)
    head = as_postgres("SELECT version_num FROM alembic_version")
    ok, label = head_check(head, EXPECT_HEAD)
    check(S, label, ok, head)
    check(S, "bots disabled (HYPERCHAT_BOTS_ENABLED)", bool(bots_flag) and bots_flag.group(1).strip() == "false",
          bots_flag.group(1) if bots_flag else "missing")
    importer = "hyperchat_auth" if head_at_least(head, "0118") else "hyperchat_app"
    with db() as c:
        privs = c.execute("SELECT has_table_privilege(r, 'public.d1_hash_import_ledger', p) FROM (VALUES "
                          f"('{importer}','SELECT'),('{importer}','INSERT'),('{importer}','UPDATE'),"
                          f"('{importer}','DELETE'),('{importer}','TRUNCATE'),('hyperchat_worker','SELECT'),"
                          "('hyperchat_worker','INSERT'),('hyperchat_readonly','SELECT'),"
                          "('hyperchat_readonly','INSERT')) v(r, p)").fetchall()
    check(S, "0017 ledger privileges: the importer SELECT+INSERT only, worker none, readonly SELECT only",
          [p[0] for p in privs] == [True, True, False, False, False, False, False, True, False], str(privs))
    with db() as c:
        cols = {r[0] for r in c.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = "
                                        "'public' AND table_name = 'banned_donors'")}
    check(S, "0016 ban-audit columns present", {"unbanned_at", "unbanned_by_label", "unbanned_by_user_id"} <= cols,
          str(sorted(cols)))

    # ── synthetic fixtures ──────────────────────────────────────────────────
    # one failed sign-in for a synthetic address: its account-at-IP row tells which address the API sees for this host
    probe = login_post({"email": email("probe"), "password": "not-the-password-1"},
                       headers=ORIGIN, timeout=15)
    with db() as c:
        SUITE_IP = suite_ip(c, email("probe"))
        why = SUITE_IP and smoke_policy.ip_headroom(c, SUITE_IP)
        if not why and SUITE_IP:
            IP_HITS.begin(c, SUITE_IP)  # the probe's own hit came before the address was known: it expires on its own
    smoke_policy.journal_update(JOURNAL, suite_ip=SUITE_IP)  # for the record only: ip: rows are never deleted
    if why:
        refuse(why)  # before any further sign-in; the finally below still removes the probe's rows
    check(S, "this host's address identified (its shared ip: counters only get this run's own hits back)",
          probe.status_code == 401 and bool(SUITE_IP), f"{probe.status_code} {SUITE_IP}")
    reset_login_counters()
    pw = {k: password() for k in ("owner_a", "owner_b", "linked", "plain", "admin", "throttle", "change",
                                  "change_limit", "reset", "deact", "owner_c")}
    ids["owner_a"] = make_user("owner_a", pw["owner_a"])
    ids["owner_b"] = make_user("owner_b", pw["owner_b"])
    ids["a"] = make_creator("a", ids["owner_a"])
    ids["b"] = make_creator("b", ids["owner_b"])
    slug_a, slug_b = TAG + "a", TAG + "b"
    ids["linked"] = make_user("linked", pw["linked"], streamer_id=ids["a"])  # linked account = "moderator" access
    ids["plain"] = make_user("plain", pw["plain"], role="user")
    ids["admin"] = make_user("admin", pw["admin"], role="admin")
    ids["deact"] = make_user("deact", pw["deact"], active=False)
    for k in ("throttle", "change", "change_limit", "reset", "owner_c"):
        ids[k] = make_user(k, pw[k])

    # ── auth ────────────────────────────────────────────────────────────────
    S = "auth"
    owner_a = Session("owner_a", pw["owner_a"])
    sessions.append(owner_a)
    check(S, "login owner -> 200 with CSRF token", owner_a.status == 200 and len(owner_a.csrf) >= 32,
          str(owner_a.status))
    check(S, "session persists (GET /auth/session)", owner_a.get("/api/v1/auth/session").status_code == 200)
    r = owner_a.client.patch(f"/api/v1/dashboard/streamers/{slug_a}/settings", json={"tts_enabled": False},
                             headers=ORIGIN)
    check(S, "write without CSRF token -> 403", r.status_code == 403, r.text)
    r = login_post({"email": email("deact"), "password": pw["deact"]},
                   headers=ORIGIN, timeout=15)
    check(S, "deactivated account -> generic 401", r.status_code == 401 and r.json() == {"error": GENERIC}, r.text)

    # account-at-IP throttle (F2): 5 failures, then even the right password is refused, generically
    for _ in range(5):
        login_post({"email": email("throttle"), "password": "wrong-pass-123"},
                   headers=ORIGIN, timeout=15)
    r = login_post({"email": email("throttle"), "password": pw["throttle"]},
                   headers=ORIGIN, timeout=15)
    check(S, "account throttle: 6th attempt with the right password -> generic 401 (F2)",
          r.status_code == 401 and r.json() == {"error": GENERIC}, r.text)
    reset_login_counters()
    # IP throttle (F2/F9): 20 attempts from this IP, then a valid account is refused too
    for i in range(20):
        login_post({"email": email(f"nobody{i}"), "password": "x"},
                   headers=ORIGIN, timeout=15)
    r = login_post({"email": email("throttle"), "password": pw["throttle"]},
                   headers=ORIGIN, timeout=15)
    check(S, "IP throttle: 21st attempt -> generic 401 (F2/F9)",
          r.status_code == 401 and r.json() == {"error": GENERIC}, r.text)
    reset_login_counters()
    r = login_post({"email": email("throttle"), "password": pw["throttle"]},
                   headers=ORIGIN, timeout=15)
    check(S, "after the window is cleared the account signs in again", r.status_code == 200, r.text)

    # password change: wrong current, success, other sessions revoked, current kept, old password dead (F3/F10)
    ch1, ch2 = Session("change", pw["change"]), Session("change", pw["change"])
    sessions += [ch1, ch2]
    with fixture_db() as c:  # a reset link issued before the change must die with it (F10)
        burned = secrets.token_urlsafe(32)
        secrets_seen.append(burned)
        c.execute("INSERT INTO public.password_reset_tokens (user_id, token_hash, expires_at) VALUES "
                  "(%s, %s, now() + interval '30 minutes')", (ids["change"], sha256_hex(burned)))
    r = ch1.write("POST", "/api/v1/auth/password/change", json={"current_password": "wrong-pass-123",
                                                                "new_password": "Unused-Pass-4242"})
    check(S, "password change with wrong current password -> 400", r.status_code == 400, r.text)
    new_pw = password()
    r = ch1.write("POST", "/api/v1/auth/password/change", json={"current_password": pw["change"],
                                                                "new_password": new_pw})
    check(S, "password change -> 2xx", r.is_success, r.text)
    check(S, "the changing session stays signed in", ch1.get("/api/v1/auth/session").status_code == 200)
    check(S, "other sessions are revoked by a password change", ch2.get("/api/v1/auth/session").status_code == 401)
    reset_login_counters()
    r = login_post({"email": email("change"), "password": pw["change"]},
                   headers=ORIGIN, timeout=15)
    check(S, "old password no longer signs in", r.status_code == 401, r.text)
    r = httpx.post(API + "/api/v1/auth/password/reset", json={"token": burned, "new_password": "Attacker-Pass-42"},
                   timeout=15)
    check(S, "a reset link issued before a password change is dead (F10)", r.status_code == 400, r.text)

    # password-change limit (F3): 5 verifications per user per hour, then 429 even for the right password
    cl = Session("change_limit", pw["change_limit"])
    sessions.append(cl)
    for _ in range(5):
        cl.write("POST", "/api/v1/auth/password/change", json={"current_password": "wrong-pass-123",
                                                               "new_password": "Unused-Pass-4242"})
    r = cl.write("POST", "/api/v1/auth/password/change", json={"current_password": pw["change_limit"],
                                                               "new_password": "Unused-Pass-4243"})
    check(S, "password-change limit: 6th attempt -> 429 (F3)", r.status_code == 429, r.text)

    # reset lifecycle with email disabled: the link is issued here (as the mailer would), used once, sessions revoked
    rs = Session("reset", pw["reset"])
    sessions.append(rs)
    link, expired = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    secrets_seen += [link, expired]
    with fixture_db() as c:
        c.execute("INSERT INTO public.password_reset_tokens (user_id, token_hash, expires_at) VALUES "
                  "(%s, %s, now() + interval '30 minutes'), (%s, %s, now() - interval '1 minute')",
                  (ids["reset"], sha256_hex(link), ids["reset"], sha256_hex(expired)))
    r = httpx.post(API + "/api/v1/auth/password/forgot", json={"email": email("reset")}, timeout=15)
    check(S, "forgot password -> 202 (nothing sent: email disabled, or the address is not allow-listed / the "
             "category inactive; 'logs' checks no email left)", r.status_code == 202, r.text)
    r = httpx.post(API + "/api/v1/auth/password/reset", json={"token": expired, "new_password": "Reset-Pass-4242"},
                   timeout=15)
    check(S, "expired reset link -> 400", r.status_code == 400, r.text)
    reset_pw = password()
    r = httpx.post(API + "/api/v1/auth/password/reset", json={"token": link, "new_password": reset_pw}, timeout=15)
    check(S, "reset with a valid link -> 2xx", r.is_success, r.text)
    check(S, "a reset revokes every session", rs.get("/api/v1/auth/session").status_code == 401)
    r = httpx.post(API + "/api/v1/auth/password/reset", json={"token": link, "new_password": "Again-Pass-4242"},
                   timeout=15)
    check(S, "a used reset link cannot be reused", r.status_code == 400, r.text)
    reset_login_counters()
    r = login_post({"email": email("reset"), "password": reset_pw},
                   headers=ORIGIN, timeout=15)
    check(S, "the new password signs in", r.status_code == 200, r.text)

    # ── admin, invites, onboarding ──────────────────────────────────────────
    S = "admin"
    admin = Session("admin", pw["admin"], origin=ORIGINS["admin"])
    sessions.append(admin)
    check(S, "admin signs in", admin.status == 200, str(admin.status))
    if ORIGINS["admin"] != ORIGINS["session"]:  # the admin tier is enforced: the wrong tier is refused, live
        r = login_post({"email": email("admin"), "password": pw["admin"]},
                       headers=ORIGIN, timeout=15)  # wrong tier on purpose
        check(S, "admin sign-in from the session origin -> 403 (admin_off_admin_origin; reason checked in 'logs')",
              r.status_code == 403 and r.json() == {"error": ADMIN_SITE_ONLY} and "set-cookie" not in r.headers,
              f"{r.status_code} {r.text[:200]}")
        reset_login_counters()
    r = owner_a.get("/api/v1/admin/users")
    check(S, "non-admin -> 403 on /admin/users", r.status_code == 403, r.text)
    r = admin.get("/api/v1/admin/users", params={"limit": 5})
    check(S, "admin lists users", r.status_code == 200 and "users" in r.json(), r.text)
    r = admin.write("POST", "/api/v1/auth/invites", json={"email": email("invitee"), "role": "streamer"})
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    leaked = [k for k, v in (body.get("invite", body) or {}).items() if isinstance(v, str) and "token=" in v]
    if EMAIL_MODE == "disabled":
        check(S, "invite created with email disabled; no accept link returned (links off on DEV)",
              r.status_code in (200, 201) and not leaked, r.text)
    else:  # Resend on: the synthetic address is not allow-listed, so nothing is sent and the link is withdrawn
        # the reason code is never in the response (generic public error); the logs section proves it from the
        # security log (smoke_policy.invite_refusal_logged)
        ok, detail = smoke_policy.invite_refusal_response_ok(r.status_code, r.text)
        check(S, "invite to a non-allow-listed address: 502 with only the generic public error (no invite, link, "
              "reason code or address)", ok and not leaked, detail)
        r = admin.get("/api/v1/admin/invites", params={"status": "all", "limit": 200})
        sent = [i for i in r.json().get("invites", []) if i.get("email") == email("invitee")]
        check(S, "the undeliverable invitation exists once and was withdrawn (revoked)",
              r.status_code == 200 and [i.get("status") for i in sent] == ["revoked"], r.text[:300])
        REFUSED_INVITE = sent[0].get("id") if len(sent) == 1 else None
        # the admin list and revoke paths, on a pending invitation issued here as the mailer would (no email involved)
        with fixture_db() as c:
            c.execute("INSERT INTO public.user_invites (email, role, token_hash, invited_by, expires_at) VALUES "
                      "(%s, 'streamer', %s, %s, now() + interval '1 day')",
                      (email("pending"), sha256_hex(secrets.token_urlsafe(32)), ids["admin"]))
    target = email("invitee") if EMAIL_MODE == "disabled" else email("pending")
    r = admin.get("/api/v1/admin/invites")
    invites = [i for i in r.json().get("invites", []) if i.get("email") == target]
    check(S, "admin lists the invite", r.status_code == 200 and len(invites) == 1, r.text)
    if invites:
        r = admin.write("POST", f"/api/v1/admin/invites/{invites[0]['id']}/revoke")
        check(S, "admin revokes the invite", r.is_success, r.text)
    # accept flow, the link issued here as the mailer would
    inv, inv_expired = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    secrets_seen += [inv, inv_expired]
    with fixture_db() as c:
        c.execute("INSERT INTO public.user_invites (email, role, token_hash, invited_by, expires_at) VALUES "
                  "(%s, 'streamer', %s, %s, now() + interval '1 day'), "
                  "(%s, 'streamer', %s, %s, now() - interval '1 minute')",
                  (email("accepted"), sha256_hex(inv), ids["admin"], email("late"), sha256_hex(inv_expired),
                   ids["admin"]))
    accept_pw = password()
    acc = httpx.Client(base_url=API, timeout=20)
    r = acc.post("/api/v1/auth/invites/accept", json={"token": inv, "password": accept_pw}, headers=ORIGIN)
    check(S, "invite accept -> signed in, account created",
          r.is_success and acc.get("/api/v1/auth/session").status_code == 200, r.text)
    acc.close()
    r = httpx.post(API + "/api/v1/auth/invites/accept", json={"token": inv, "password": accept_pw}, headers=ORIGIN,
                   timeout=15)
    check(S, "an accepted invite cannot be reused", r.status_code in (400, 409), r.text)
    r = httpx.post(API + "/api/v1/auth/invites/accept", json={"token": inv_expired, "password": accept_pw},
                   headers=ORIGIN, timeout=15)
    check(S, "expired invite -> 400", r.status_code == 400, r.text)

    r = admin.write("POST", "/api/v1/admin/creators", json={"slug": TAG + "c", "name": "Smoke C",
                                                             "razorpay_account": "primary"})
    created = r.json().get("creator", {}) if r.is_success else {}
    ids["c"] = created.get("id", "")
    check(S, "admin onboards a creator (CRE-2)", r.status_code in (200, 201) and bool(ids["c"]), r.text)
    r = admin.write("POST", "/api/v1/admin/creators", json={"slug": TAG + "c", "name": "Again",
                                                             "razorpay_account": "primary"})
    check(S, "duplicate creator slug -> 409", r.status_code == 409, r.text)
    r = owner_a.write("POST", "/api/v1/admin/creators", json={"slug": TAG + "x", "name": "X",
                                                               "razorpay_account": "primary"})
    check(S, "non-admin cannot onboard a creator", r.status_code == 403, r.text)
    if ids["c"]:
        r = admin.write("POST", f"/api/v1/admin/creators/{ids['c']}/owner", json={"user_id": ids["owner_c"]})
        check(S, "admin assigns the owner of an unclaimed creator", r.is_success, r.text)
        r = admin.write("POST", f"/api/v1/admin/creators/{ids['c']}/owner", json={"user_id": ids["plain"]})
        check(S, "a claimed creator cannot be re-assigned (D13 default)", r.status_code == 409, r.text)
    # ── creator lifecycle (KYC PR1, migration 0020): synthetic creators only ──
    S2 = "creator-lifecycle"
    if ids["c"] and admin.write("POST", f"/api/v1/admin/creators/{ids['c']}/activate", json={}).status_code == 404:
        blocked(S2, "Creator lifecycle (KYC PR1)", "not deployed on DEV yet")
    elif ids["c"]:
        check(S2, "a new creator is pending and hidden like an unknown one", created.get("status") == "pending"
              and httpx.get(f"{API}/api/v1/public/streamers/{TAG}c", timeout=15).status_code == 404)
        r = admin.write("POST", f"/api/v1/admin/creators/{ids['c']}/activate", json={"expected_status": "pending"})
        check(S2, "activation is refused until the owner's KYC exists (409)", r.status_code == 409, r.text)
        life = make_creator("life", ids["owner_c"])
        r = admin.write("POST", f"/api/v1/admin/creators/{life}/suspend", json={"expected_status": "active",
                                                                                "reason": "smoke"})
        check(S2, "suspend an existing creator (audited)", r.is_success and r.json()["creator"]["status"] == "suspended")
        check(S2, "a suspended creator is hidden like an unknown one",
              httpx.get(f"{API}/api/v1/public/streamers/{TAG}life", timeout=15).status_code == 404)
        r = admin.write("POST", f"/api/v1/admin/creators/{life}/reactivate", json={"expected_status": "suspended"})
        check(S2, "reactivate it (eligible again)", r.is_success and r.json()["donation_block"] is None, r.text)
    # deactivation revokes sessions; reactivation restores access
    victim = Session("plain", pw["plain"])
    sessions.append(victim)
    r = admin.write("PATCH", f"/api/v1/admin/users/{ids['plain']}", json={"is_active": False})
    check(S, "admin deactivates a user", r.is_success, r.text)
    check(S, "the deactivated user's session is revoked", victim.get("/api/v1/auth/session").status_code == 401)
    r = admin.write("PATCH", f"/api/v1/admin/users/{ids['plain']}", json={"is_active": True})
    check(S, "admin reactivates the user", r.is_success, r.text)
    reset_login_counters()
    plain = Session("plain", pw["plain"])
    sessions.append(plain)
    check(S, "the reactivated user signs in", plain.status == 200, str(plain.status))
    r = admin.write("POST", f"/api/v1/admin/users/{ids['plain']}/sessions/revoke")
    check(S, "admin revokes a user's sessions", r.is_success and plain.get("/api/v1/auth/session").status_code == 401,
          r.text)
    reset_login_counters()
    plain = Session("plain", pw["plain"])
    linked = Session("linked", pw["linked"])
    owner_b = Session("owner_b", pw["owner_b"])
    sessions += [plain, linked, owner_b]

    # ── authorization ───────────────────────────────────────────────────────
    S = "authz"
    settings_a = f"/api/v1/dashboard/streamers/{slug_a}/settings"
    for who, sess, want in (("owner", owner_a, 200), ("linked account", linked, 200), ("admin", admin, 200),
                            ("other creator's owner", owner_b, 403), ("ordinary user", plain, 403)):
        code = sess.get(settings_a).status_code
        check(S, f"{who} -> {want} on creator A's dashboard", code == want if want == 200 else code in (403, 404),
              str(code))
    check(S, "anonymous -> 401 on the dashboard", httpx.get(API + settings_a, timeout=15).status_code == 401)
    mine = owner_a.get("/api/v1/me/streamers").json()
    check(S, "/me/streamers lists the owned creator", slug_a in str(mine), str(mine))
    check(S, "/me/streamers of an ordinary user lists nothing",
          slug_a not in str(plain.get("/api/v1/me/streamers").json()))
    code = owner_b.get(f"/api/v1/streamers/{slug_a}/access").status_code
    check(S, "cross-creator access check refused", code in (403, 404), str(code))
    check(S, "linked account access check allowed", linked.get(f"/api/v1/streamers/{slug_a}/access").status_code == 200)

    # ── creator dashboard ───────────────────────────────────────────────────
    S = "dashboard"
    # D-G (#117): goal_activated_at is server-owned; the client only activates the goal and the server stamps the time
    # migration 0046 replaced the moderation setting (one switch per mode): patch whichever this release serves
    mode_key, mode_value = (("text_approval_required", True) if "text_approval_required" in owner_a.get(settings_a).json()
                            else ("moderation_mode", "manual"))
    r = owner_a.write("PATCH", settings_a, json={mode_key: mode_value, "brand_color": "#123456",
                                                 "goal_is_active": True, "goal_name": "Smoke goal",
                                                 "goal_target_amount": 1000})
    check(S, "settings update (moderation, colour, goal)", r.is_success, r.text)
    got = owner_a.get(settings_a).json()
    check(S, "settings read back", str(got.get("brand_color", "")).lower() == "#123456"
          and got.get(mode_key) == mode_value, str(got)[:200])
    ok, detail = smoke_policy.goal_stamped_by_server(got.get("goal_activated_at"), STARTED, datetime.now(UTC))
    check(S, "D-G: the goal activation time was stamped by the server (this run's window, never client-chosen)",
          ok and got.get("goal_is_active") is True, detail)
    r = owner_a.write("PATCH", settings_a, json={"goal_activated_at": (STARTED - timedelta(hours=1)).isoformat()})
    check(S, "D-G: a client-sent goal_activated_at is refused (422) and the stamped time is unchanged",
          r.status_code == 422 and owner_a.get(settings_a).json().get("goal_activated_at") == got.get("goal_activated_at"),
          str(r.status_code))
    r = owner_a.write("PATCH", settings_a, json={"brand_color": "red"})
    check(S, "invalid settings value refused", r.status_code in (400, 422), r.text)
    # A run never credits money: approving (or auto-approving) a paid donation credits it, and a credited donation can
    # neither be deleted nor leave its creator without orphaning credit history. The credited donations are the
    # permanent fixture's (smoke_fixture.py, self-checked before the run): read, hidden and unhidden through the API by
    # this run's administrator (the fixture has no owner), never re-approved or rejected. This run's own donations
    # stay uncredited (pending, rejected or banned) and are deleted by the cleanup.
    d_ok, d_hide = FIXTURE_DONATIONS[smoke_fixture.SUPPORTER], FIXTURE_DONATIONS[smoke_fixture.HIDDEN]
    fixture_base = f"/api/v1/dashboard/streamers/{smoke_fixture.SLUG}"
    d_pend = make_donation(ids["a"], "Smoke Pending", 60, message="hide me too")
    d_rej = make_donation(ids["a"], "Smoke Rejected", 50)
    d_ban = make_donation(ids["a"], "Smoke Spammer", 20)
    d_b = make_donation(ids["b"], "Other Creator Donor", 40)
    base = f"/api/v1/dashboard/streamers/{slug_a}"
    q = owner_a.get(base + "/moderation/queue").json()
    check(S, "moderation queue lists the pending donations", all(d in str(q) for d in (d_pend, d_rej, d_ban)),
          str(q)[:200])
    r = admin.write("POST", f"{fixture_base}/donations/{d_ok}/moderation", json={"action": "approve"})
    check(S, "approve an approved donation -> unchanged (fixture; a run never credits money)",
          r.is_success and r.json().get("result") == "unchanged", r.text)
    r = owner_a.write("POST", f"{base}/donations/{d_rej}/moderation", json={"action": "reject"})
    check(S, "reject", r.is_success, r.text)
    r = linked.write("POST", f"{base}/donations/{d_pend}/moderation", json={"action": "hide_message"})
    check(S, "hide message (linked account)", r.is_success, r.text)
    r = linked.write("POST", f"{base}/donations/{d_pend}/moderation", json={"action": "unhide_message"})
    check(S, "unhide message (linked account)", r.is_success, r.text)
    FIXTURE_TOUCHED.append(d_hide)  # from here until the unhide is verified, the fixture may be hidden
    r = admin.write("POST", f"{fixture_base}/donations/{d_hide}/moderation", json={"action": "hide_message"})
    check(S, "hide a credited message (fixture)", r.is_success and r.json().get("result") == "applied", r.text)
    r = admin.write("POST", f"{fixture_base}/donations/{d_hide}/moderation", json={"action": "unhide_message"})
    check(S, "unhide it again (fixture restored through the API)",
          r.is_success and r.json().get("result") == "applied", r.text)
    with fixture_db() as c:
        left = smoke_fixture.problems(c)
    check(S, "the fixture is back in its exact starting state", not left, "; ".join(left))
    if not left:
        FIXTURE_TOUCHED.remove(d_hide)
    r = owner_b.write("POST", f"{base}/donations/{d_pend}/moderation", json={"action": "reject"})
    check(S, "other creator's owner cannot moderate", r.status_code in (403, 404), r.text)
    r = owner_a.write("POST", f"{base}/donations/{d_ok}/moderation", json={"action": "reject"})
    check(S, "the fixture's donation is not found under another creator", r.status_code == 404, r.text)
    r = owner_a.write("POST", f"/api/v1/dashboard/streamers/{slug_a}/donations/{d_b}/moderation",
                      json={"action": "approve"})
    check(S, "a donation of another creator is not found here", r.status_code == 404, r.text)
    r = owner_a.write("POST", f"{base}/donations/{d_ban}/moderation", json={"action": "ban_donor",
                                                                            "reason": "smoke test"})
    check(S, "ban donor", r.is_success, r.text)
    bans = owner_a.get(base + "/moderation/banned-donors").json()
    ban = next((b for b in bans.get("banned_donors", []) if b.get("donor_name") == "Smoke Spammer"), None)
    check(S, "ban list shows the ban (DASH-4)", ban is not None and ban.get("is_active") is True, str(bans)[:200])
    if ban:
        r = owner_a.write("POST", f"{base}/moderation/banned-donors/{ban['ban_id']}/unban")
        check(S, "unban by id", r.is_success, r.text)
        with db() as c:
            row = c.execute("SELECT is_active, unbanned_at IS NOT NULL, unbanned_by_label, unbanned_by_user_id::text "
                            "FROM public.banned_donors WHERE id = %s", (ban["ban_id"],)).fetchone()
        check(S, "0016: the unban is recorded on the ban row", row is not None and row[0] is False and row[1]
              and row[2] and row[3] == ids["owner_a"], str(row))
        r = owner_b.write("POST",
                          f"/api/v1/dashboard/streamers/{slug_b}/moderation/banned-donors/{ban['ban_id']}/unban")
        check(S, "another creator cannot unban it", r.status_code == 404, r.text)
    r = owner_a.get(base + "/donations", params={"limit": 20})
    check(S, "donation history of a creator with nothing approved lists nothing of the run",
          r.status_code == 200 and not any(d in r.text for d in (d_pend, d_rej, d_ban)), r.text[:200])
    r = admin.get(fixture_base + "/donations", params={"limit": 20})
    check(S, "donation history (fixture)", r.status_code == 200 and d_ok in r.text and d_hide in r.text, r.text[:200])
    r = owner_a.get(base + "/donations/stats")
    check(S, "donation stats",
          r.status_code == 200 and r.headers.get("content-type", "").startswith("application/json"), r.text[:200])
    today = (datetime.now(UTC) + timedelta(hours=5, minutes=30)).date().isoformat()  # export days are IST
    r = owner_a.get(base + "/donations/export.csv")
    check(S, "CSV export without a date range -> 400", r.status_code == 400, f"{r.status_code}")
    r = owner_a.get(base + "/donations/export.csv", params={"from": today, "to": today})
    check(S, "CSV export", r.status_code == 200 and "text/csv" in r.headers.get("content-type", ""),
          r.headers.get("content-type", ""))
    r = admin.get(fixture_base + "/donations/export.csv", params={"from": FIXTURE_DAY, "to": FIXTURE_DAY})
    check(S, "CSV export (fixture, its creation day)", r.status_code == 200
          and "text/csv" in r.headers.get("content-type", "") and smoke_fixture.SUPPORTER in r.text,
          r.headers.get("content-type", ""))
    r = owner_a.write("POST", f"{base}/moderators", json={"mod_name": "Smoke Mod", "telegram_user_id": "7000000001"})
    added = r.json() if r.is_success else {}
    mod_id = added.get("moderator_id") or added.get("moderator", {}).get("id") or added.get("id", "")
    check(S, "add moderator", r.status_code in (200, 201) and bool(mod_id), r.text)
    check(S, "list moderators", mod_id in owner_a.get(base + "/moderators").text)
    if mod_id:
        r = owner_a.write("PATCH", f"{base}/moderators/{mod_id}", json={"can_ban": True})
        check(S, "edit moderator permissions (DASH-12)",
              r.is_success and r.json().get("result") in ("applied", "unchanged"), r.text)
        r = owner_a.write("PATCH", f"{base}/moderators/{mod_id}", json={"can_ban": True})
        check(S, "same edit again -> unchanged", r.is_success and r.json().get("result") == "unchanged", r.text)
        r = owner_b.write("PATCH", f"/api/v1/dashboard/streamers/{slug_b}/moderators/{mod_id}", json={"can_ban": False})
        check(S, "another creator cannot edit it", r.status_code == 404, r.text)
        r = owner_a.write("DELETE", f"{base}/moderators/{mod_id}")
        check(S, "remove moderator", r.is_success, r.text)
    r = owner_a.get("/api/v1/me/terms")
    terms = r.json() if r.status_code == 200 else {}
    check(S, "terms status", r.status_code == 200 and bool(terms.get("current_version")), r.text)
    if terms.get("current_version"):
        r = owner_a.write("POST", "/api/v1/me/terms/accept", json={"version": terms["current_version"]})
        check(S, "terms accept", r.is_success and r.json().get("accepted") is True, r.text)
    r = owner_b.get(f"/api/v1/dashboard/streamers/{slug_b}/soundboard")
    check(S, "dashboard soundboard of a creator without it -> 403", r.status_code == 403, r.text[:200])
    # Custom Soundboard terms gate (D3): read-only soundboard checks; slot uploads would write R2 and stay BLOCKED.
    sb_terms = owner_a.get(base + "/soundboard/terms")
    if sb_terms.status_code == 404:  # the deployed release predates D3
        blocked(S, "Custom Soundboard terms gate (D3)", "not deployed on DEV yet; needs an approved DEV deploy")
        with db() as c:
            c.execute("UPDATE public.streamers SET soundboard_enabled = true WHERE id = %s", (ids["a"],))
        r = owner_a.get(base + "/soundboard")
        check(S, "dashboard soundboard read (pre-D3 release)", r.status_code == 200, r.text[:200])
    else:
        SB_VERSION = "soundboard-2026-10-13"
        st = sb_terms.json()
        check(S, "D3 status before eligibility: not eligible, not accepted, owner may accept",
              sb_terms.status_code == 200 and st.get("current_version") == SB_VERSION and st.get("eligible") is False
              and st.get("accepted") is False and st.get("usable") is False and st.get("can_accept") is True, str(st))
        sb_admin = f"/api/v1/admin/creators/{ids['a']}/soundboard"
        r = admin.write("PUT", sb_admin, json={"enabled": True})
        check(S, "D3 admin grants eligibility", r.status_code == 200 and r.json().get("changed") is True, r.text)
        check(S, "D3 non-admin cannot grant eligibility",
              owner_a.write("PUT", sb_admin, json={"enabled": True}).status_code == 403)
        st = owner_a.get(base + "/soundboard/terms").json()
        check(S, "D3 eligibility alone is not usable",
              st.get("eligible") is True and st.get("usable") is False, str(st))
        r = owner_a.get(base + "/soundboard")
        check(S, "D3 soundboard refused until the terms are accepted", r.status_code == 403
              and r.json().get("error") == "Accept the current Custom Soundboard terms first", r.text[:200])
        r = linked.write("POST", base + "/soundboard/terms/accept", json={"version": SB_VERSION})
        check(S, "D3 linked account cannot accept", r.status_code == 403, r.text)
        r = owner_a.write("POST", base + "/soundboard/terms/accept", json={"version": "soundboard-2026-07-14"})
        check(S, "D3 old version refused -> 409", r.status_code == 409, r.text)
        r = owner_a.write("POST", base + "/soundboard/terms/accept", json={"version": SB_VERSION})
        check(S, "D3 owner accepts the current version", r.status_code == 200 and r.json().get("usable") is True,
              r.text)
        r = owner_a.get(base + "/soundboard")
        check(S, "D3 soundboard usable once eligible and accepted", r.status_code == 200, r.text[:200])
        check(S, "D3 public soundboard served",
              httpx.get(f"{API}/api/v1/public/streamers/{slug_a}/soundboard", timeout=15).status_code == 200)
        r = admin.write("PUT", sb_admin, json={"enabled": False})
        check(S, "D3 admin revokes eligibility", r.status_code == 200 and r.json().get("changed") is True, r.text)
        r = owner_a.get(base + "/soundboard")
        check(S, "D3 revoked eligibility blocks the soundboard again", r.status_code == 403
              and r.json().get("error") == "Soundboard not enabled", r.text[:200])
        check(S, "D3 public soundboard no longer served",
              httpx.get(f"{API}/api/v1/public/streamers/{slug_a}/soundboard", timeout=15).status_code == 404)
        with db() as c:
            kept = c.execute("SELECT count(*) FROM public.soundboard_tnc_acceptances WHERE streamer_id = %s "
                             "AND terms_version = %s", (ids["a"], SB_VERSION)).fetchone()[0]
        check(S, "D3 revoking eligibility keeps the acceptance", kept == 1, str(kept))
        r = admin.write("PUT", sb_admin, json={"enabled": True})  # re-granted for the public checks below
        check(S, "D3 re-granted eligibility restores access with the kept acceptance",
              r.status_code == 200 and owner_a.get(base + "/soundboard").status_code == 200, r.text)
    r = admin.get(f"{fixture_base}/donations/{d_ok}/transcription")
    check(S, f"transcription status on a text donation answers {r.status_code} without a provider call",
          r.status_code in (200, 404, 409, 503), f"{r.status_code} {r.text[:150]}")

    # ── jobs / worker: the fixture's approval was processed (providers disabled -> silence fallback) ──
    # A fresh approval would credit money (see the dashboard section): the worker's processing of an approval is checked
    # on the fixture's own approval, enqueued once when it was created (smoke_fixture.create)
    S = "worker"
    def _audio_url(did: str):
        with db() as c:
            return c.execute("SELECT tts_audio_url FROM public.donations WHERE id = %s", (did,)).fetchone()[0]
    audio = wait_for(lambda: _audio_url(d_ok), 90)
    check(S, "worker processed the fixture's approval: audio URL set (providers off -> silence)", bool(audio),
          str(audio))
    with db() as c:
        job = c.execute("SELECT status, result->>'outcome', result->>'reason' FROM public.jobs WHERE kind = "
                        "'donation_audio' AND dedupe_key = %s ORDER BY created_at DESC LIMIT 1", (d_ok,)).fetchone()
    check(S, "donation_audio job succeeded with the silent outcome", job is not None and job[0] == "succeeded"
          and job[1] == "silent", str(job))

    # ── realtime ────────────────────────────────────────────────────────────
    S = "realtime"
    r = httpx.get(API + "/api/v1/realtime/config", params={"streamer": slug_a}, timeout=15)
    cfg = r.json() if r.status_code == 200 else {}
    check(S, "public config (key, cluster, auth endpoint)", r.status_code == 200 and {"key", "cluster"} <= set(cfg),
          r.text[:200])
    # NV-4b: the dashboard channel is per session; the name comes from the API, never built here
    rt = owner_a.get(f"{base}/realtime")
    dash_channel = rt.json().get("channel", "") if rt.status_code == 200 else ""
    check(S, "dashboard realtime config names this session's own channel (NV-4b)",
          dash_channel.startswith(f"private-{slug_a}-dashboard-s"), rt.text[:200])
    form = {"socket_id": SOCKET, "channel_name": dash_channel}
    r = owner_a.client.post("/api/v1/realtime/pusher/auth", data=form, headers=owner_a.headers)
    check(S, "dashboard channel auth for the owner", r.status_code == 200 and ":" in r.json().get("auth", ""), r.text)
    r = owner_a.client.post("/api/v1/realtime/pusher/auth", headers=owner_a.headers,
                            data={"socket_id": SOCKET, "channel_name": f"private-{slug_a}-dashboard"})
    check(S, "the legacy untagged dashboard name is refused for the owner", r.status_code == 403, r.text)
    code = owner_b.get(f"{base}/realtime").status_code
    check(S, "another creator's owner gets no dashboard realtime config", code in (403, 404), str(code))
    # owner B's own session tag (from the API) on creator A's slug: the tag matches, so only the access rule refuses
    rt_b = owner_b.get(f"/api/v1/dashboard/streamers/{slug_b}/realtime")
    b_channel = rt_b.json().get("channel", "") if rt_b.status_code == 200 else ""
    cross = b_channel.replace(f"private-{slug_b}-", f"private-{slug_a}-", 1)
    r = owner_b.client.post("/api/v1/realtime/pusher/auth", data={"socket_id": SOCKET, "channel_name": cross},
                            headers=owner_b.headers)
    check(S, "dashboard channel refused for another creator (own session tag, creator A's slug)",
          cross.startswith(f"private-{slug_a}-dashboard-s") and r.status_code == 403, r.text)
    r = owner_a.client.post("/api/v1/realtime/pusher/auth", data=form, headers=ORIGIN)
    check(S, "dashboard channel auth needs CSRF", bool(dash_channel) and r.status_code == 403, r.text)
    def _outbox_states(sid: str):
        with db() as c:
            rows = c.execute("SELECT status FROM public.realtime_outbox WHERE streamer_id = %s", (sid,)).fetchall()
        states = {r[0] for r in rows}
        return states if rows and states <= {"published", "skipped", "expired", "failed"} else None
    states = wait_for(lambda: _outbox_states(ids["a"]), 60, 2)
    check(S, "outbox events of the moderation actions were published by the worker (DEV Pusher)",
          states is not None and "published" in states and "failed" not in states, str(states))

    # ── OBS ─────────────────────────────────────────────────────────────────
    S = "obs"
    r = owner_a.write("POST", f"{base}/obs-tokens")
    tok_body = r.json() if r.status_code == 201 else {}
    media_url = tok_body.get("media_source_url", "")
    obs_token = parse_qs(urlsplit(media_url).query).get("token", [""])[0]
    secrets_seen.append(obs_token)
    token_id = tok_body.get("token", {}).get("id", "")
    check(S, "token created; shown once in the URLs; player URL keeps it in the #fragment",
          r.status_code == 201 and bool(obs_token) and "#token=" in tok_body.get("player_url", ""), r.text[:120])
    listing = owner_a.get(f"{base}/obs-tokens")
    check(S, "token list never contains the token", listing.status_code == 200 and token_id in listing.text
          and obs_token not in listing.text)
    hdr = {"x-obs-token": obs_token}
    obs_session = httpx.get(API + "/api/v1/obs/session", headers=hdr, timeout=15)
    check(S, "OBS session with the token", obs_session.status_code == 200)
    # NV-4: the token's own overlay channel names, as the session issues them (never built here)
    obs_realtime = (obs_session.json() if obs_session.status_code == 200 else {}).get("realtime") or {}
    obs_channels = obs_realtime.get("channels") or {}
    # Exposure cleanup: overlay settings and the leaderboard are OBS-token data for the TOKEN's creator.
    if httpx.get(API + "/api/v1/obs/overlay-config", timeout=15).status_code == 404:
        blocked(S, "OBS overlay-config / leaderboard (exposure cleanup)", "not deployed on DEV yet")
    else:
        for path in ("/api/v1/obs/overlay-config", "/api/v1/obs/leaderboard"):
            check(S, f"{path} without a token -> 401", httpx.get(API + path, timeout=15).status_code == 401)
            check(S, f"{path} with an invalid token -> 401", httpx.get(
                API + path, headers={"x-obs-token": "obs_" + "0" * 64}, timeout=15).status_code == 401)
        r = httpx.get(API + "/api/v1/obs/overlay-config", headers=hdr, params={"slug": slug_b}, timeout=15)
        check(S, "overlay-config: the token's creator, exactly the overlay settings",
              r.status_code == 200 and set(r.json()) == {
                  "brand_color", "alert_box_scale", "alert_overlay_id", "leaderboard_overlay_id", "goal_overlay_id",
                  "overlay_adjust_mode", "leaderboard_widget_enabled", "leaderboard_bg_enabled"}
              and r.headers.get("cache-control") == "no-store", r.text[:150])
        r = httpx.get(API + "/api/v1/obs/leaderboard", headers=hdr, timeout=15)
        check(S, "leaderboard: {enabled, top_donor} of the token's creator", r.status_code == 200
              and set(r.json()) == {"enabled", "top_donor"} and "latest" not in r.text, r.text[:150])
    # Creator A has no approved donation (a run never credits money), so its audio queue is empty. Playing an alert
    # needs an approved one: that is the fixture's, whose token would outlive the run (obs_tokens of a creator that is
    # not the run's are never deleted), so audio playback is not exercised here (docs/operations/dev-smoke-fixture.md).
    r = httpx.post(API + "/api/v1/obs/audio/claim", headers=hdr, timeout=15)
    check(S, "claim with nothing approved -> 204", r.status_code == 204, f"{r.status_code} {r.text[:150]}")
    r = owner_a.write("POST", f"{base}/donations/{d_rej}/replay")
    check(S, "replay of a donation that is not approved changes nothing", not r.is_success
          or httpx.post(API + "/api/v1/obs/audio/claim", headers=hdr, timeout=15).status_code == 204,
          f"{r.status_code} {r.text[:150]}")
    if os.environ.get("HYPERCHAT_SMOKE_MEDIA_PROTECTED") == "1":  # after the bucket is closed
        check(S, "the stored media URL itself is refused",
              str(audio).endswith("/system/silence.mp3")
              or httpx.get(str(audio), timeout=15).status_code in (401, 403, 404))
    r = httpx.get(API + "/api/v1/obs/audio/next", params={"token": obs_token}, timeout=15, follow_redirects=False)
    check(S, "next with an empty queue -> 204", r.status_code == 204, str(r.status_code))
    bad = httpx.get(API + "/api/v1/obs/session", headers={"x-obs-token": "obs_" + "0" * 64}, timeout=15)
    check(S, "invalid token -> 401", bad.status_code == 401, str(bad.status_code))
    alerts_channel = obs_channels.get("alerts", "")
    check(S, "OBS session names this token's own overlay channels (NV-4)",
          alerts_channel.startswith(f"private-{slug_a}-alerts-t"), str(obs_channels)[:200])
    form_alerts = {"socket_id": SOCKET, "channel_name": alerts_channel}
    r = httpx.post(API + "/api/v1/realtime/pusher/auth", data=form_alerts, headers=hdr, timeout=15)
    check(S, "OBS token authorizes its own overlay channel", r.status_code == 200, r.text)
    r = httpx.post(API + "/api/v1/realtime/pusher/auth",
                   data={"socket_id": SOCKET, "channel_name": f"private-{slug_a}-alerts"}, headers=hdr, timeout=15)
    check(S, "the legacy untagged overlay name is refused for the OBS token", r.status_code == 403, r.text)
    r = httpx.post(API + "/api/v1/realtime/pusher/auth", data=form, headers=hdr, timeout=15)
    check(S, "OBS token never authorizes the dashboard channel (the owner's session channel)",
          bool(form["channel_name"]) and r.status_code == 403, r.text)
    r = httpx.post(API + "/api/v1/realtime/pusher/auth", headers=hdr, timeout=15, data={
        "socket_id": SOCKET, "channel_name": alerts_channel.replace(f"private-{slug_a}-", f"private-{slug_b}-", 1)})
    check(S, "OBS token refused for another creator's channel (own token tag, creator B's slug)",
          bool(alerts_channel) and r.status_code == 403, r.text)
    r = owner_a.client.post("/api/v1/realtime/pusher/auth", data=form_alerts, headers={**owner_a.headers, **hdr})
    check(S, "session and OBS token together -> 400", r.status_code == 400, r.text)
    player = httpx.get(API + "/obs/player", timeout=15)
    check(S, "player page served with a Content-Security-Policy", player.status_code == 200
          and "default-src 'none'" in player.headers.get("content-security-policy", ""))
    r = owner_a.write("POST", f"{base}/obs-tokens")  # a second token: rotation schedules the first for revocation
    second_body = r.json() if r.status_code == 201 else {}
    second = parse_qs(urlsplit(second_body.get("media_source_url", "")).query).get("token", [""])[0]
    secrets_seen.append(second)
    second_id = second_body.get("token", {}).get("id", "")
    if second_id:
        with db() as c:
            c.execute("UPDATE public.obs_tokens SET expires_at = now() - interval '1 minute' WHERE id = %s",
                      (second_id,))
        check(S, "expired token -> 401", httpx.get(API + "/api/v1/obs/session", headers={"x-obs-token": second},
                                                   timeout=15).status_code == 401)
    r = owner_a.write("DELETE", f"{base}/obs-tokens/{token_id}")
    check(S, "revoke token", r.is_success, r.text)
    check(S, "revoked token -> 401", httpx.get(API + "/api/v1/obs/session", headers=hdr, timeout=15).status_code == 401)
    r = owner_b.write("DELETE", f"/api/v1/dashboard/streamers/{slug_b}/obs-tokens/{token_id}")
    check(S, "another creator cannot revoke it", r.status_code == 404, r.text)

    # ── public API ──────────────────────────────────────────────────────────
    S = "public"
    for path in ("", "/pricing", "/goal", "/soundboard"):
        r = httpx.get(f"{API}/api/v1/public/streamers/{slug_a}{path}", timeout=15)
        check(S, f"GET /public/streamers/<slug>{path or ''}", r.status_code == 200, f"{r.status_code} {r.text[:120]}")
    old = {p: httpx.get(f"{API}/api/v1/public/streamers/{slug_a}{p}", timeout=15) for p in ("/overlay-config",
                                                                                             "/leaderboard")}
    if all(r.status_code == 200 for r in old.values()):
        blocked(S, "Anonymous creator data minimized (exposure cleanup)", "not deployed on DEV yet")
    else:
        for p, r in old.items():
            check(S, f"anonymous {p} is gone (no overlay settings, no donor data)",
                  r.status_code == 404 and "alert" not in r.text and "top_donor" not in r.text, str(r.status_code))
        profile = httpx.get(f"{API}/api/v1/public/streamers/{slug_a}", timeout=15).json()
        e1 = {"slug", "name", "brand_color", "brand_logo_url", "background_url", "tts_enabled",
              "media_upload_enabled", "media_max_file_size_mb", "soundboard_enabled"}
        check(S, "profile: donor-page fields only (no leaderboard_widget_enabled)",  # 0047 adds the 3 switches only
              set(profile) in (e1, e1 | {"hypersound_enabled", "ai_sfx_enabled", "ai_music_enabled"}),
              str(sorted(profile)))
        g = httpx.get(f"{API}/api/v1/public/streamers/{slug_a}/goal", timeout=15).json()
        check(S, "goal: the public goal overlay's fields only (no goal_activated_at)", set(g) == {
            "active", "name", "target_amount_inr", "progress_inr", "brand_color", "goal_overlay_id"}, str(sorted(g)))
        pending = make_creator("pend", None)
        with fixture_db() as c:  # since 0023 a runtime role never writes a status (streamers_guard_activation)
            c.execute("UPDATE public.streamers SET status = 'pending' WHERE id = %s", (pending,))
            pslug = c.execute("SELECT streamer_slug FROM public.streamers WHERE id = %s", (pending,)).fetchone()[0]
        cfg = {ref: httpx.get(API + "/api/v1/realtime/config", params={"streamer": ref}, timeout=15)
               for ref in (pslug, TAG + "zz-unknown")}
        check(S, "realtime config: a pending creator looks exactly like an unknown one (404)",
              len({(r.status_code, r.text) for r in cfg.values()}) == 1
              and next(iter(cfg.values())).status_code == 404, str([r.status_code for r in cfg.values()]))
    goal = httpx.get(f"{API}/api/v1/public/streamers/{slug_a}/goal", timeout=15).json()
    check(S, "goal of a creator with nothing approved: active, no progress",
          goal.get("active") is True and goal.get("progress_inr") == 0, str(goal)[:200])
    with db() as c:  # the fixture is never public: its goal progress through the same figure (app.payments.figures)
        sid, since = c.execute("SELECT id, goal_activated_at FROM public.streamers WHERE streamer_slug = %s",
                               (smoke_fixture.SLUG,)).fetchone()
        progress = c.execute(GOAL_PROGRESS, (sid, since)).fetchone()[0]
    check(S, "goal progress counts the fixture's approved donations (500 + 30)", float(progress) == 530, str(progress))
    r = httpx.get(f"{API}/api/v1/public/streamers/{smoke_fixture.SLUG}", timeout=15)
    listed = httpx.get(f"{API}/api/v1/public/streamers", params={"q": smoke_fixture.SLUG}, timeout=15)
    check(S, "the fixture is never public: its page 404 and it is not listed",
          r.status_code == 404 and listed.status_code == 200 and smoke_fixture.SLUG not in listed.text,
          f"{r.status_code} {listed.status_code}")
    r = httpx.get(f"{API}/api/v1/public/streamers/{slug_b}/soundboard", timeout=15)
    check(S, "public soundboard of a creator without it -> 404", r.status_code == 404, str(r.status_code))
    check(S, "unknown creator -> 404",
          httpx.get(f"{API}/api/v1/public/streamers/{TAG}zz", timeout=15).status_code == 404)
    for path in ("/api/v1/public/hypersounds", "/api/v1/metrics/platform", "/api/v1/metrics/showcase"):
        r = httpx.get(API + path, timeout=15)
        check(S, f"GET {path}", r.status_code == 200, f"{r.status_code} {r.text[:120]}")
    signup = {"name": "Smoke Signup", "email": email("signup"), "mobile_number": "+91 90000 00000"}
    a = httpx.post(API + "/api/v1/public/signups", json=signup, headers=DONOR_ORIGIN, timeout=15)
    b = httpx.post(API + "/api/v1/public/signups", json=signup, headers=DONOR_ORIGIN, timeout=15)
    check(S, "signup form: repeated email gets the identical answer (D14)", a.status_code == b.status_code == 201
          and a.json() == b.json(), f"{a.status_code} {b.status_code}")
    r = httpx.post(API + "/api/v1/public/signups", json=signup, headers={"origin": "https://evil.invalid"}, timeout=15)
    check(S, "signup form from a foreign origin -> 403", r.status_code == 403, r.text)
    # the donor tier is separate: a trusted non-donor origin is refused, live. Only the admin origin is known not to be
    # donor-tier (the session origin may be: auth. is in both), so the check needs all three origins distinct.
    DONOR_PROBE = ORIGINS["session"] != ORIGINS["donor"] and ORIGINS["admin"] not in (ORIGINS["session"], ORIGINS["donor"])
    if DONOR_PROBE:
        r = httpx.post(API + "/api/v1/public/signups", json=signup, headers=ADMIN_ORIGIN, timeout=15)  # wrong tier on purpose
        check(S, "signup form from a non-donor origin -> 403 (bad_origin; reason checked in 'logs')",
              r.status_code == 403 and r.json() == {"error": "Request origin not allowed"}, r.text[:200])
    # ── owner identity verification (KYC PR3, migration 0022): no Didit call is ever made by the smoke ──
    S4 = "kyc"
    me = owner_a.get("/api/v1/me/kyc")
    if me.status_code == 404:
        blocked(S4, "Owner identity verification (KYC PR3)", "not deployed on DEV yet")
    else:
        base = {"approved", "state", "provider_status", "updated_at", "owns_creator", "available", "can_start"}
        pan = {"pan_status", "payout_hold", "pan_acknowledgement"}  # migration 0041's fields
        check(S4, "an owner sees their KYC state (never identity data)",
              me.status_code == 200 and set(me.json()) in (base, base | pan), me.text[:200])
        check(S4, "anonymous -> 401", httpx.get(API + "/api/v1/me/kyc", timeout=15).status_code == 401)
        unsigned = httpx.post(API + "/api/v1/webhooks/didit", content=b"{}",
                              headers={"content-type": "application/json"}, timeout=15)
        check(S4, "an unsigned Didit webhook is refused (401, or 503 while Didit is not configured)",
              unsigned.status_code in (401, 503), str(unsigned.status_code))
        if not me.json().get("available"):
            blocked(S4, "Didit session start", "no DEV Didit sandbox credentials configured (needs owner approval)",
                    external=True)
    # ── KYC enforcement (PR4, migration 0023): read-only; the smoke never activates, grants or restricts ──
    enforcement = admin.get("/api/v1/admin/kyc/enforcement")
    if enforcement.status_code == 404:
        blocked("kyc", "KYC enforcement (KYC PR4)", "not deployed on DEV yet")
    else:
        view = enforcement.json()
        check("kyc", f"enforcement state reported ({view['enforcement']['state']}, generation "
                     f"{view['enforcement']['generation']})", enforcement.status_code == 200, enforcement.text[:200])
        check("kyc", "the restore witness agrees with the database", view["witness"]["problem"] is None,
              str(view["witness"]))

    # ── admin MFA / step-up (0025-0028): no verifier on DEV, enforcement draft; nothing enrolled or activated ──
    S = "mfa"
    if not head_at_least(head, FEATURE_HEADS["mfa"]):
        blocked(S, "Admin step-up MFA (S1-S3, migrations 0025-0028)", "not deployed on DEV yet")
    else:
        MFA = "/api/v1/auth/mfa"
        mfa_rows = ("SELECT (SELECT count(*) FROM public.webauthn_credentials) || '|' || "
                    "(SELECT count(*) FROM public.stepup_challenges) || '|' || (SELECT count(*) FROM public.stepup_grants)")
        before = as_postgres(mfa_rows)
        draft_sql = ("SELECT state || '|' || generation FROM public.kyc_enforcement", "SELECT state FROM public.stepup_enforcement")
        ok, detail = enforcement_draft(*(as_postgres(q) for q in draft_sql))
        check(S, "KYC enforcement draft (generation 0) and MFA enforcement draft", ok, detail)
        endpoints = (("GET", "/status"), ("GET", "/credentials"), ("POST", "/registration/options"),
                     ("POST", "/registration/verify"), ("POST", "/assertion/options"), ("POST", "/assertion/verify"))
        anon = [(p, httpx.request(m, API + MFA + p, headers=ADMIN_ORIGIN, json={}, timeout=15).status_code)
                for m, p in endpoints]
        check(S, "anonymous -> 401 on every passkey endpoint", all(c == 401 for _, c in anon), str(anon))
        user = [(p, owner_a.write(m, MFA + p, json={}).status_code) for m, p in endpoints]
        check(S, "non-admin (signed in, CSRF) -> 403 on every passkey endpoint", all(c == 403 for _, c in user),
              str(user))
        r = admin.get(MFA + "/status")
        ok, detail = mfa_status_ok(r.status_code, r.json() if r.headers.get("content-type", "").startswith(
            "application/json") else r.text)
        check(S, "admin status: enforcement draft, no assurance, verifier not_configured, no credentials", ok, detail)
        r = admin.client.post(MFA + "/registration/options", headers=ADMIN_ORIGIN)
        check(S, "passkey registration without the CSRF token -> 403", r.status_code == 403, f"{r.status_code}")
        r = admin.client.post(MFA + "/registration/options", headers={**admin.headers, "origin": "https://evil.invalid"})
        # with the admin tier enforced the session answers only to the admin host (auth/dependencies.py optional_user),
        # so a foreign Origin sees "signed out" (401); without it the CSRF/origin guard refuses (403): refused either way
        check(S, "passkey registration from a foreign origin -> refused (401/403)", r.status_code in (401, 403),
              f"{r.status_code}")
        for path, body in (("/registration/options", None), ("/credentials", None),
                           ("/assertion/options", {"action": "session.aal2", "target": "session", "params": {}})):
            r = admin.get(MFA + path) if path == "/credentials" else admin.write("POST", MFA + path, json=body)
            ok, detail = ceremony_refused_safely(r.status_code, r.json() if r.headers.get(
                "content-type", "").startswith("application/json") else r.text)
            check(S, f"{path} without a verifier -> 503 stepup_not_configured (fails closed)", ok, detail)
        r = admin.get("/api/v1/admin/users", params={"limit": 1})
        check(S, "admin routes still work while MFA enforcement is draft", r.status_code == 200, r.text[:200])
        lifetime = as_postgres("SELECT bool_and(absolute_expires_at <= now() + interval '12 hours 5 minutes') "
                               f"FROM public.sessions WHERE user_id = '{ids['admin']}' AND revoked_at IS NULL")
        check(S, "admin sessions end within 12 h (A4)", lifetime == "t", lifetime)
        after = as_postgres(mfa_rows)
        check(S, "nothing enrolled: passkeys, challenges and grants unchanged", after == before and "|" in after,
              f"{before} -> {after}")
        ok, detail = enforcement_draft(*(as_postgres(q) for q in draft_sql))
        check(S, "enforcement still draft after the section (nothing activated)", ok, detail)

    # ── creator applications (KYC PR2, migration 0021): the synthetic signup above, synthetic creator only ──
    S3 = "applications"
    if admin.get("/api/v1/admin/applications").status_code == 404:
        blocked(S3, "Creator applications (KYC PR2)", "not deployed on DEV yet")
    else:
        with db() as c:
            app_id = c.execute("SELECT id::text FROM public.user_signups WHERE email = %s",
                               (email("signup"),)).fetchone()[0]
        if head_at_least(head, "0051"):  # email confirmation: the form's application waits until its link is opened
            with db() as c:
                waiting = c.execute("SELECT email_confirmed_at IS NULL FROM public.user_signups WHERE id = %s",
                                    (app_id,)).fetchone()[0]
            check(S3, "the signup form's application waits unconfirmed and hidden from admins (0051)",
                  waiting and admin.get(f"/api/v1/admin/applications/{app_id}").status_code == 404, str(waiting))
            with db() as c:  # stands in for the applicant opening the link (only its hash is stored); synthetic row
                c.execute("UPDATE public.user_signups SET email_confirmed_at = now() WHERE id = %s AND email = %s",
                          (app_id, email("signup")))
        check(S3, "the signup form created a submitted application (no account)",
              admin.get(f"/api/v1/admin/applications/{app_id}").json()["application"]["review_status"] == "submitted")
        check(S3, "anonymous / non-admin cannot read applications",
              httpx.get(API + "/api/v1/admin/applications", timeout=15).status_code == 401
              and owner_a.get("/api/v1/admin/applications").status_code == 403)
        r = admin.write("POST", f"/api/v1/admin/applications/{app_id}/approve",
                        json={"slug": TAG + "app", "name": "Smoke App", "razorpay_account": "primary"})
        created_app = r.json().get("creator", {}) if r.is_success else {}
        check(S3, "approval creates a PENDING creator (never active), hidden publicly",
              created_app.get("status") == "pending"
              and httpx.get(f"{API}/api/v1/public/streamers/{TAG}app", timeout=15).status_code == 404, r.text[:200])
        r = admin.write("POST", f"/api/v1/admin/applications/{app_id}/approve",
                        json={"slug": TAG + "app2", "name": "Again", "razorpay_account": "primary"})
        check(S3, "a repeat approval is 409 and creates nothing", r.status_code == 409, r.text[:200])
        r = admin.write("POST", f"/api/v1/admin/applications/{app_id}/notes", json={"note": "smoke note"})
        check(S3, "internal note recorded in the history", r.is_success
              and [e["action"] for e in r.json()["events"]] == ["approve", "note"], r.text[:200])
    r = httpx.post(f"{API}/api/v1/public/streamers/{slug_a}/upload-grant", json={"kind": "voice"}, headers=DONOR_ORIGIN,
                   timeout=15)
    grant = r.json() if r.status_code in (200, 201) else {}
    check(S, "upload grant issued (no upload, no R2 write)", r.status_code in (200, 201) and bool(grant), r.text[:150])
    secrets_seen.extend(v for v in grant.values() if isinstance(v, str) and len(v) > 20)
    r = httpx.post(f"{API}/api/v1/public/streamers/{slug_a}/upload-grant", json={"kind": "voice"},
                   headers={"origin": "https://evil.invalid"}, timeout=15)
    check(S, "upload grant from a foreign origin -> 403", r.status_code == 403, r.text)

    # ── payments without external calls ─────────────────────────────────────
    S = "payments"
    with db() as c:
        order = c.execute("SELECT order_id FROM public.donations WHERE id = %s", (d_rej,)).fetchone()[0]
    a = httpx.get(f"{API}/api/v1/public/donations/{order}/status", headers={"x-status-token": "0" * 43}, timeout=15)
    b = httpx.get(f"{API}/api/v1/public/donations/{TAG}-nonexistent/status", headers={"x-status-token": "0" * 43},
                  timeout=15)
    check(S, "status: wrong token and unknown order give the same 404", a.status_code == b.status_code == 404
          and a.json() == b.json(), f"{a.status_code} {b.status_code}")
    r = httpx.post(f"{API}/api/v1/public/donations/{order}/confirm", headers={**DONOR_ORIGIN, "x-status-token": "0" * 43},
                   json={"razorpay_payment_id": "pay_authtest", "razorpay_order_id": order,
                         "razorpay_signature": "0" * 64}, timeout=15)
    check(S, "confirm with a wrong status token -> 4xx before any provider call", 400 <= r.status_code < 500,
          f"{r.status_code} {r.text[:120]}")
    r = httpx.post(API + "/api/v1/webhooks/razorpay", content=b'{"event":"payment.captured"}',
                   headers={"x-razorpay-signature": "0" * 64, "content-type": "application/json"}, timeout=15)
    check(S, "webhook with a bad signature refused", 400 <= r.status_code < 500, f"{r.status_code} {r.text[:120]}")

    # ── partner API (D4, ClipWave): a synthetic DEV-only key; the real ClipWave keys are never read ──
    S = "partner"
    PARTNER = TAG + "-partner"  # "authtest-..." so the cleanup removes it, its signups and its rate-limit rows
    probe = httpx.post(API + "/api/v1/partner/streamers/check", json={"channel_name": slug_a}, timeout=15)
    if probe.status_code == 404:  # the deployed release predates D4
        blocked(S, "ClipWave partner API (D4)", "not deployed on DEV yet; needs an approved DEV deploy")
    else:
        pkey = f"hc_{PARTNER}_{secrets.token_hex(32)}"
        secrets_seen.append(pkey)
        with db() as c:
            c.execute("INSERT INTO public.partner_api_keys (partner_slug, key_hash, key_prefix) VALUES (%s, %s, %s)",
                      (PARTNER, sha256_hex(pkey), pkey[:12]))
        good = {"x-api-key": pkey}
        check_url, signup_url = API + "/api/v1/partner/streamers/check", API + "/api/v1/partner/signups"
        check(S, "D4 missing API key -> 401", probe.status_code == 401
              and probe.json() == {"error": "Invalid or missing API key"}, probe.text)
        r = httpx.post(check_url, json={"channel_name": slug_a}, headers={"x-api-key": "hc_x_" + "0" * 64}, timeout=15)
        check(S, "D4 unknown API key -> 401", r.status_code == 401, r.text)
        r = httpx.post(check_url, json={"channel_name": slug_a.upper()}, headers=good, timeout=15)
        check(S, "D4 creator check: existing synthetic creator -> exists, nothing else",
              r.status_code == 200 and r.json() == {"success": True, "exists": True,
                                                    "message": "This creator is already registered on HyperChat."},
              r.text)
        r = httpx.post(check_url, json={"channel_name": TAG + "zz-missing"}, headers=good, timeout=15)
        check(S, "D4 creator check: missing creator -> not exists", r.status_code == 200
              and r.json().get("exists") is False, r.text)
        signup = {"channel_name": "Smoke Partner Creator", "mobile_number": "9000000000",
                  "youtube_channel": "https://youtube.com/@smoke-partner", "email": email("partner")}
        r = httpx.post(signup_url, json={**signup, "partner_slug": "clipwave"}, headers=good, timeout=15)
        check(S, "D4 partner_slug cannot be supplied (spoofing refused)", r.status_code == 400
              and "partner_slug" in r.json().get("fields", {}), r.text)
        r = httpx.post(signup_url, json=signup, headers={**good, "user-agent": "hyperchat-smoke"}, timeout=15)
        check(S, "D4 signup recorded -> 201", r.status_code == 201 and r.json().get("success") is True, r.text)
        r = httpx.post(signup_url, json={**signup, "email": signup["email"].upper()}, headers=good, timeout=15)
        check(S, "D4 duplicate signup -> 200 duplicate", r.status_code == 200 and r.json().get("duplicate") is True,
              r.text)
        with db() as c:
            rows = c.execute("SELECT partner_slug, count(*) FROM public.partner_signups WHERE email = %s "
                             "GROUP BY partner_slug", (signup["email"],)).fetchall()
            users = c.execute("SELECT count(*) FROM public.users WHERE email::text = %s",
                              (signup["email"],)).fetchone()[0]
            c.execute("UPDATE public.partner_api_keys SET revoked = true WHERE key_hash = %s", (sha256_hex(pkey),))
        check(S, "D4 one signup stored under the key's partner; no user created", rows == [(PARTNER, 1)]
              and users == 0, str(rows))
        r = httpx.post(check_url, json={"channel_name": slug_a}, headers=good, timeout=15)
        check(S, "D4 revoked key -> 401", r.status_code == 401, r.text)

    # ── payments account model (D6): one 'primary' account; no Razorpay call, no order ──
    S = "payments-account"
    if not head_at_least(head, FEATURE_HEADS["payments-account"]):  # D6 arrived with migration 0018
        blocked(S, "Razorpay secondary retired (D6)", "not deployed on DEV yet; needs an approved DEV deploy")
    else:
        with db() as c:
            orders_before = c.execute("SELECT count(*) FROM public.donations WHERE provider_order_id IS NOT NULL "
                                      "AND created_at >= %s", (STARTED,)).fetchone()[0]
            ankit = c.execute("SELECT razorpay_account FROM public.streamers WHERE streamer_slug = 'ankit'").fetchone()
            defs = dict(c.execute("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conname IN "
                                  "('streamers_razorpay_account_check', 'donations_payment_account_check')").fetchall())
            accounts = c.execute("SELECT DISTINCT razorpay_account FROM public.streamers "
                                 "WHERE razorpay_account IS NOT NULL").fetchall()
        check(S, "D6 both account constraints allow only 'primary'", len(defs) == 2
              and all("'primary'" in d and "secondary" not in d for d in defs.values()), str(defs))
        check(S, "D6 no creator is on another account", accounts == [("primary",)], str(accounts))
        check(S, "D6 the ankit testing page is on primary (DEV primary = test mode)",
              ankit is not None and ankit[0] == "primary", str(ankit))
        r = admin.write("POST", "/api/v1/admin/creators", json={"slug": TAG + "d6", "name": "Smoke D6",
                                                                "razorpay_account": "secondary"})
        check(S, "D6 onboarding refuses 'secondary' -> 422", r.status_code == 422, r.text[:200])
        r = admin.write("POST", "/api/v1/admin/creators", json={"slug": TAG + "d6", "name": "Smoke D6",
                                                                "razorpay_account": "primary"})
        check(S, "D6 onboarding with the configured primary account -> 201", r.status_code == 201
              and r.json().get("creator", {}).get("razorpay_account") == "primary", r.text[:200])
        with db() as c:
            orders_after = c.execute("SELECT count(*) FROM public.donations WHERE provider_order_id IS NOT NULL "
                                     "AND created_at >= %s", (STARTED,)).fetchone()[0]
        check(S, "D6 no Razorpay order was created during this run", orders_after == orders_before == 0,
              f"{orders_before} -> {orders_after}")

    # ── payment health (D7): manual check only; the probe itself is never run by the smoke ──
    S = "payment-health"
    anon = httpx.get(API + "/api/v1/admin/payments/health", timeout=15)
    if anon.status_code == 404:  # the deployed release predates D7
        blocked(S, "Admin/manual payment-health check (D7)", "not deployed on DEV yet; needs an approved DEV deploy")
    else:
        check(S, "D7 health endpoint needs a session -> 401", anon.status_code == 401, str(anon.status_code))
        r = owner_a.get("/api/v1/admin/payments/health")
        check(S, "D7 health endpoint refused for a non-admin -> 403", r.status_code == 403, str(r.status_code))
        # -I -B: never write bytecode into the root-owned release (gate Z run 2 left 72 .pyc); -I drops cwd from
        # sys.path, so the backend directory is put back explicitly
        cli_help = subprocess.run(
            ["/opt/hyperchat/current/venv/bin/python", "-I", "-B", "-c",
             "import sys; sys.path.insert(0, '/opt/hyperchat/current/backend'); from app.cli import main; "
             "sys.exit(main(['--help']))"],
            capture_output=True, text=True, cwd="/opt/hyperchat/current/backend",
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "PYTHONDONTWRITEBYTECODE": "1"})
        check(S, "D7 CLI command payment-health is installed (help only, no probe)",
              cli_help.returncode == 0 and "payment-health" in cli_help.stdout, cli_help.stderr[-200:])
        blocked(S, "D7 admin health result and CLI probe",
                "BLOCKED_BY_APPROVAL: both call Razorpay (GET /payments?count=1, test mode on DEV)", external=True)

    # ── admin email correction (D11): synthetic users only, no email sent ───
    S = "admin-email"
    anon = httpx.put(f"{API}/api/v1/admin/users/{ids['plain']}/email", json={"email": email("d11x")},
                     headers=ADMIN_ORIGIN, timeout=15)
    if anon.status_code in (404, 405):  # the deployed release predates D11
        blocked(S, "Admin email correction (D11)", "not deployed on DEV yet; needs an approved DEV deploy")
    else:
        check(S, "D11 needs a session -> 401", anon.status_code == 401, str(anon.status_code))
        d11_pw = password()
        ids["d11"] = make_user("d11old", d11_pw)
        make_user("d11taken", None)
        old_reset = secrets.token_urlsafe(32)
        secrets_seen.append(old_reset)
        with fixture_db() as c:  # verified email, an open reset link, a linked Google identity, a pending invite elsewhere
            c.execute("UPDATE public.users SET email_verified_at = now() WHERE id = %s", (ids["d11"],))
            c.execute("INSERT INTO public.password_reset_tokens (user_id, token_hash, expires_at) VALUES "
                      "(%s, %s, now() + interval '30 minutes')", (ids["d11"], sha256_hex(old_reset)))
            c.execute("INSERT INTO public.user_identities (user_id, provider, provider_subject) "
                      "VALUES (%s, 'google', %s)", (ids["d11"], TAG + "-sub"))
            c.execute("INSERT INTO public.user_invites (email, token_hash, expires_at) VALUES "
                      "(%s, %s, now() + interval '1 day')", (email("d11inv"), sha256_hex(secrets.token_urlsafe(32))))
        d11 = Session("d11old", d11_pw)
        sessions.append(d11)
        url = f"/api/v1/admin/users/{ids['d11']}/email"
        r = owner_a.write("PUT", url, json={"email": email("d11new")})
        check(S, "D11 non-admin -> 403", r.status_code == 403, r.text[:200])
        r = admin.write("PUT", f"/api/v1/admin/users/{ids['admin']}/email", json={"email": email("d11self")})
        check(S, "D11 admin changing their own email -> 403", r.status_code == 403, r.text[:200])
        r = admin.write("PUT", url, json={"email": email("d11taken").upper()})
        check(S, "D11 address of another account (any case) -> 409", r.status_code == 409, r.text[:200])
        r = admin.write("PUT", url, json={"email": email("d11inv")})
        check(S, "D11 address with a pending invite -> 409", r.status_code == 409, r.text[:200])
        r = admin.write("PUT", url, json={"email": email("d11new"), "role": "admin"})
        check(S, "D11 unknown body field -> 422", r.status_code == 422, r.text[:200])
        check(S, "D11 refusals changed nothing (old session still valid)",
              d11.get("/api/v1/auth/session").status_code == 200)
        r = admin.write("PUT", url, json={"email": "  " + email("d11new").upper() + " "})
        body = r.json() if r.status_code == 200 else {}
        check(S, "D11 change -> 200 with counts (1 session, 1 reset link, 1 Google link)",
              body.get("changed") is True and body.get("user", {}).get("email") == email("d11new")
              and (body.get("sessions_revoked"), body.get("reset_tokens_burned"), body.get("identities_removed"))
              == (1, 1, 1), r.text[:300])
        with fixture_db() as c:
            row = c.execute("SELECT email::text, email_verified_at IS NULL, (SELECT count(*) FROM "
                            "public.user_identities WHERE user_id = %s) FROM public.users WHERE id = %s",
                            (ids["d11"], ids["d11"])).fetchone()
        check(S, "D11 stored lowercase, unverified, Google link removed", row == (email("d11new"), True, 0), str(row))
        check(S, "D11 the old session is revoked", d11.get("/api/v1/auth/session").status_code == 401)
        r = httpx.post(API + "/api/v1/auth/password/reset", json={"token": old_reset, "new_password": "Taken-Pass-42"},
                       timeout=15)
        check(S, "D11 the old reset link is dead", r.status_code == 400, r.text[:200])
        reset_login_counters()
        r = login_post({"email": email("d11old"), "password": d11_pw},
                       headers=ORIGIN, timeout=15)
        check(S, "D11 the old email no longer signs in", r.status_code == 401, r.text[:200])
        d11_new = Session("d11new", d11_pw)
        sessions.append(d11_new)
        check(S, "D11 the new email signs in with the unchanged password", d11_new.status == 200, str(d11_new.status))
        r = admin.write("PUT", url, json={"email": email("d11new").upper()})
        check(S, "D11 same address ignoring case -> 200 changed:false, nothing revoked",
              r.status_code == 200 and r.json().get("changed") is False and r.json().get("sessions_revoked") == 0
              and d11_new.get("/api/v1/auth/session").status_code == 200, r.text[:200])
        reset_login_counters()

    # ── creator ownership transfer (D13): synthetic users and creator only, no external call ──
    S = "owner-transfer"
    anon = httpx.post(f"{API}/api/v1/admin/creators/{ids['a']}/owner/transfer", headers=ADMIN_ORIGIN, timeout=15,
                      json={"user_id": ids["plain"], "expected_owner_id": ids["owner_a"]})
    if anon.status_code in (404, 405):  # the deployed release predates D13
        blocked(S, "Admin creator ownership transfer (D13)", "not deployed on DEV yet; needs an approved DEV deploy")
    else:
        check(S, "D13 needs a session -> 401", anon.status_code == 401, str(anon.status_code))
        check(S, "D13 database at migration 0019 or later (owner-specific soundboard terms)",
              head_at_least(head, FEATURE_HEADS["owner-transfer"]), head)
        d13_pw = {k: password() for k in ("d13old", "d13new")}
        ids["d13old"] = make_user("d13old", d13_pw["d13old"])
        ids["d13new"] = make_user("d13new", d13_pw["d13new"], role="user")
        ids["d13off"] = make_user("d13off", None, active=False)
        ids["d13"] = make_creator("d13", ids["d13old"])
        slug_d13 = TAG + "d13"
        with fixture_db() as c:  # migrated shape: owner linked both ways; eligible and accepted; history and an OBS token
            c.execute("UPDATE public.users SET streamer_id = %s WHERE id = %s", (ids["d13"], ids["d13old"]))
            c.execute("UPDATE public.streamers SET soundboard_enabled = true, razorpay_account = 'primary' "
                      "WHERE id = %s", (ids["d13"],))
            c.execute("INSERT INTO public.soundboard_tnc_acceptances (streamer_slug, streamer_id, user_id, "
                      "terms_version) VALUES (%s, %s, %s, 'soundboard-2026-10-13')",
                      (slug_d13, ids["d13"], ids["d13old"]))
            c.execute("INSERT INTO public.obs_tokens (streamer_id, token_hash) VALUES (%s, %s)",
                      (ids["d13"], sha256_hex(secrets.token_urlsafe(32))))
        make_donation(ids["d13"], "D13 donor", 150)

        def d13_snapshot() -> str:
            with db() as c:
                return str(c.execute("""
                    SELECT (SELECT to_jsonb(s) - 'user_id' - 'updated_at' FROM public.streamers s WHERE s.id = %(s)s),
                           (SELECT jsonb_agg(to_jsonb(d) ORDER BY d.id) FROM public.donations d
                            WHERE d.streamer_id = %(s)s),
                           (SELECT jsonb_agg(to_jsonb(t) ORDER BY t.id) FROM public.soundboard_tnc_acceptances t
                            WHERE t.streamer_id = %(s)s)""", {"s": ids["d13"]}).fetchone())

        def d13_account(key: str) -> tuple:
            with db() as c:
                return c.execute("SELECT email::text, role, is_active, streamer_id::text FROM public.users "
                                 "WHERE id = %s", (ids[key],)).fetchone()

        d13_old, d13_new = Session("d13old", d13_pw["d13old"]), Session("d13new", d13_pw["d13new"])
        sessions += [d13_old, d13_new]
        access = f"/api/v1/streamers/{slug_d13}/access"
        public_sb = f"{API}/api/v1/public/streamers/{slug_d13}"
        check(S, "D13 before: old owner has access, new owner does not",
              d13_old.get(access).status_code == 200 and d13_new.get(access).status_code == 403)
        check(S, "D13 before: soundboard usable (eligible + the owner's acceptance)",
              httpx.get(public_sb, timeout=15).json().get("soundboard_enabled") is True)
        url = f"/api/v1/admin/creators/{ids['d13']}/owner/transfer"
        r = owner_a.write("POST", url, json={"user_id": ids["d13new"], "expected_owner_id": ids["d13old"]})
        check(S, "D13 non-admin -> 403", r.status_code == 403, r.text[:200])
        r = admin.write("POST", url, json={"user_id": ids["d13new"], "expected_owner_id": ids["d13new"]})
        check(S, "D13 stale expected_owner_id -> 409", r.status_code == 409, r.text[:200])
        r = admin.write("POST", url, json={"user_id": ids["d13off"], "expected_owner_id": ids["d13old"]})
        check(S, "D13 inactive target -> 400", r.status_code == 400, r.text[:200])
        check(S, "D13 refusals changed nothing (old owner still has access)", d13_old.get(access).status_code == 200)
        before, new_before = d13_snapshot(), d13_account("d13new")
        r = admin.write("POST", url, json={"user_id": ids["d13new"], "expected_owner_id": ids["d13old"]})
        body = r.json() if r.status_code == 200 else {}
        check(S, "D13 transfer -> 200 (previous owner, 1 session revoked, unlinked, no active OBS token)",
              body.get("changed") is True and body.get("previous_owner_id") == ids["d13old"]
              and body.get("sessions_revoked") == 1 and body.get("old_owner_unlinked") is True
              and body.get("active_obs_tokens") == 0 and "@" not in r.text, r.text[:300])
        check(S, "D13 the old owner's session is revoked", d13_old.get("/api/v1/auth/session").status_code == 401)
        check(S, "D13 the old owner's link to this creator is cleared", d13_account("d13old")[3] is None)
        reset_login_counters()
        d13_old2 = Session("d13old", d13_pw["d13old"])
        sessions.append(d13_old2)
        check(S, "D13 the old owner signs in but has no access to the creator",
              d13_old2.status == 200 and d13_old2.get(access).status_code == 403)
        check(S, "D13 the new owner has access on the existing session", d13_new.get(access).status_code == 200)
        check(S, "D13 the new owner's account is untouched", d13_account("d13new") == new_before)
        check(S, "D13 creator, donations and acceptances unchanged", d13_snapshot() == before)
        with db() as c:  # 0121 (Q-126 R2): the transfer ended the link; its row stays
            links = c.execute("SELECT count(*), count(*) FILTER (WHERE is_active OR revoked_at IS NULL) "
                              "FROM public.obs_tokens WHERE streamer_id = %s", (ids["d13"],)).fetchone()
        check(S, "D13 the creator's OBS link ended with the transfer", tuple(links) == (1, 0), str(links))
        st = d13_new.get(f"/api/v1/dashboard/streamers/{slug_d13}/soundboard/terms").json()
        check(S, "D13 soundboard unusable until the new owner accepts",
              st.get("eligible") is True and st.get("usable") is False and st.get("can_accept") is True
              and httpx.get(public_sb, timeout=15).json().get("soundboard_enabled") is False, str(st))
        r = d13_new.write("POST", f"/api/v1/dashboard/streamers/{slug_d13}/soundboard/terms/accept",
                          json={"version": "soundboard-2026-10-13"})
        check(S, "D13 the new owner accepts and the soundboard is usable again",
              r.status_code == 200 and r.json().get("usable") is True
              and httpx.get(public_sb, timeout=15).json().get("soundboard_enabled") is True, r.text[:200])
        r = admin.write("POST", url, json={"user_id": ids["d13new"], "expected_owner_id": ids["d13new"]})
        check(S, "D13 transfer to the current owner -> 200 changed:false",
              r.status_code == 200 and r.json().get("changed") is False and r.json().get("sessions_revoked") == 0,
              r.text[:200])
        reset_login_counters()

    # ── abandoned-upload cleanup (D9): synthetic objects in the DEV bucket only, approval-gated ──
    S = "upload-cleanup"
    deployed = Path("/opt/hyperchat/current/backend/app/maintenance.py")
    if not (deployed.exists() and "def abandoned_uploads" in deployed.read_text()):
        blocked(S, "Abandoned-upload cleanup (D9)", "not deployed on DEV yet; needs an approved DEV deploy")
    elif os.environ.get("HYPERCHAT_SMOKE_R2") != "1":
        blocked(S, "Abandoned-upload cleanup (D9)",
                "BLOCKED_BY_APPROVAL: writes and deletes synthetic objects in the DEV R2 bucket (HYPERCHAT_SMOKE_R2=1)",
                external=True)
    else:
        import asyncio
        import uuid

        from app.cli import connection_factory
        from app.core.config import Settings
        from app.maintenance import abandoned_uploads
        from app.storage.r2 import build_object_store

        settings = Settings(_env_file=ENV_FILE)
        r2 = build_object_store(settings)
        slug_d9 = TAG + "d9"
        now = time.time()

        def up_key(prefix: str, ms: float, ext: str) -> str:
            return f"{prefix}/{slug_d9}_{int(ms * 1000)}_{secrets.token_hex(16)}.{ext}"

        orphan_voice = up_key("voice-messages", now - 25 * 3600, "webm")
        orphan_media = up_key("donation-media", now - 25 * 3600, "png")
        referenced = up_key("voice-messages", now - 25 * 3600, "webm")
        too_new = up_key("donation-media", now + 2 * 3600, "png")  # still young under the simulated clock below
        board = f"soundboards/{slug_d9}/{uuid.uuid4()}.mp3"
        mine = {orphan_voice, orphan_media, referenced, too_new}

        class OnlyThisRun:
            """The deployed cleanup, but it sees (and may delete) only this run's synthetic keys."""
            def public_url(self, k):
                return r2.public_url(k)

            async def list_uploads(self, prefix):
                return [o for o in await r2.list_uploads(prefix) if o.key in mine]

            async def delete_upload(self, k):
                assert k in mine, "refusing to delete a key this run did not create"
                await r2.delete_upload(k)

        async def d9() -> tuple:
            for k, t in ((orphan_voice, "audio/webm"), (orphan_media, "image/png"), (referenced, "audio/webm"),
                         (too_new, "image/png"), (board, "audio/mpeg")):
                await r2.put_object(k, b"synthetic", content_type=t)
            sid = make_creator("d9", None)
            make_donation(sid, "D9 donor", 50, message=None)  # 0046: a voice donation carries no message
            with db() as c:
                c.execute("UPDATE public.donations SET voice_message_url = %s WHERE streamer_id = %s",
                          (r2.public_url(referenced), sid))
            later = datetime.fromtimestamp(now + 25 * 3600, UTC)  # "a day later": the synthetic orphans are old
            dry = await abandoned_uploads(OnlyThisRun(), connection_factory(settings), dry_run=True, now=later)
            done = await abandoned_uploads(OnlyThisRun(), connection_factory(settings), dry_run=False, now=later)
            present = {k: await r2.head_upload(k) is not None for k in mine}
            board_kept = await r2.head_object(board) is not None
            for k in (referenced, too_new):  # remove what the cleanup rightly kept
                await r2.delete_upload(k)
            await r2.delete_object(board)
            left = [k for k in mine if await r2.head_upload(k) is not None] + (
                [board] if await r2.head_object(board) is not None else [])
            return dry, done, present, board_kept, left

        try:
            dry, done, present, board_kept, left = asyncio.run(d9())
        except Exception as exc:  # noqa: BLE001 - the reason class only
            check(S, "D9 cleanup run", False, type(exc).__name__)
        else:
            check(S, "D9 dry run: 2 eligible, 1 referenced, 1 too new, nothing deleted",
                  (dry["eligible"], dry["kept_referenced"], dry["kept_too_new"], dry["deleted"]) == (2, 1, 1, 0),
                  str(dry))
            check(S, "D9 old unreferenced voice and media deleted",
                  done["deleted"] == 2 and not present[orphan_voice] and not present[orphan_media], str(done))
            check(S, "D9 referenced and too-new uploads kept", present[referenced] and present[too_new], str(present))
            check(S, "D9 soundboard object never touched", board_kept)
            check(S, "D9 synthetic objects removed afterwards", left == [], str(len(left)))

    # ── public contact config (D5): anonymous read of the HYPERCHAT_PUBLIC_* values; nothing written ──
    S = "public-config"
    r = httpx.get(API + "/api/v1/public/config", timeout=15)
    if r.status_code == 404:
        blocked(S, "Public contact config (D5)", "not deployed on DEV yet; needs an approved DEV deploy")
    else:
        from pydantic import SecretStr

        from app.core.config import Settings

        cfg = Settings(_env_file=ENV_FILE)
        body = r.json() if r.status_code == 200 else {}
        contact = body.get("contact") if isinstance(body, dict) else None
        check(S, "D5 GET /api/v1/public/config anonymously -> 200, cacheable, no cookie",
              r.status_code == 200 and r.headers.get("cache-control") == "public, max-age=300"
              and "set-cookie" not in r.headers, f"{r.status_code} {r.headers.get('cache-control')}")
        check(S, "D5 only the allow-listed fields", set(body) == {"contact"} and isinstance(contact, dict)
              and set(contact) == {"name", "email", "phones", "discord_url"}, str(sorted(body))[:120])
        expected = {"name": cfg.public_contact_name or None, "email": cfg.public_contact_email or None,
                    "phones": [x for x in cfg.public_contact_phones.split(",") if x],
                    "discord_url": cfg.public_discord_url or None}
        check(S, "D5 values match the DEV configuration (null / [] when unset)", contact == expected,
              "configured: " + (", ".join(k for k, v in expected.items() if v) or "none"))
        secret_values = [v.get_secret_value() for v in (getattr(cfg, f) for f in type(cfg).model_fields)
                         if isinstance(v, SecretStr) and len(v.get_secret_value()) >= 8]
        check(S, "D5 no configured secret in the response", not [v for v in secret_values if v in r.text])
        check(S, "D5 read-only: POST -> 405",
              httpx.post(API + "/api/v1/public/config", json={}, headers=DONOR_ORIGIN, timeout=15).status_code == 405)
        check(S, "D5 no contact-form submission route", httpx.post(API + "/api/v1/public/contact", json={},
                                                                  headers=DONOR_ORIGIN, timeout=15).status_code == 404)

    # ── bots: disabled ──────────────────────────────────────────────────────
    S = "bots"
    for hook in ("telegram", "discord"):
        r = httpx.post(f"{API}/api/v1/webhooks/{hook}", json={}, timeout=15)
        check(S, f"{hook} webhook answers 503 while bots are disabled", r.status_code == 503, f"{r.status_code}")
    with db() as c:
        sent = c.execute("SELECT count(*) FROM public.moderator_notifications WHERE streamer_id = ANY(%s::uuid[]) "
                         "AND (status = 'sent' OR sent_at IS NOT NULL)", ([ids["a"], ids["b"]],)).fetchone()[0]
    check(S, "no bot message was sent for the synthetic creators", sent == 0, str(sent))

except Exception as exc:  # noqa: BLE001 - report, then always clean up
    check("suite", "runs to completion", False, f"{type(exc).__name__}: {exc}")
finally:
    for s in sessions:
        s.client.close()
    # Let in-flight worker jobs of the synthetic donations finish before their rows go.
    def _open_jobs():
        with db() as c:
            n = c.execute("SELECT count(*) FROM public.jobs j JOIN public.donations d ON d.id::text = j.dedupe_key "
                          "JOIN public.streamers s ON s.id = d.streamer_id WHERE s.streamer_slug LIKE %s "
                          "AND j.status IN ('queued', 'running')", (TAG + "%",)).fetchone()[0]
        return n == 0
    wait_for(_open_jobs, 60)
    left, problems = None, []
    try:
        with db() as c, fixture_db() as owner:
            IP_HITS.give_back(c)  # the last segment's own sign-ins
            left = cleanup(c, owner, DOMAIN, STARTED, tag=TAG, journal=JOURNAL)
        print("cleanup left: " + ", ".join(f"{k}={v}" for k, v in left.items()), flush=True)
        if isinstance(left, smoke_policy.Kept):
            check("cleanup", "the synthetic rows stay in this database (only a disposable one is emptied) and nobody can "
                  "sign in with them", smoke_policy.cleanup_state(left) == "kept", str(left.open))
        else:
            check("cleanup", "no synthetic row left", smoke_policy.cleanup_state(left) == "clean", str(left))
    except Exception as exc:  # noqa: BLE001 - a failed cleanup is a FAIL with what is left, never silent
        left, problems = getattr(exc, "left", None), getattr(exc, "problems", []) or [f"{type(exc).__name__}: {exc}"]
        check("cleanup", "no synthetic row left", False, f"{type(exc).__name__}: {exc}")
    with fixture_db() as owner:  # the fixture is never cleaned up: it must be exactly as the run found it
        fixture_left = smoke_fixture.problems(owner)
    check("cleanup", "the permanent fixture is exactly as the run found it", not fixture_left and not FIXTURE_TOUCHED,
          "; ".join(fixture_left) + (f" (this run hid {FIXTURE_TOUCHED}: unhide through the dashboard API)"
                                     if FIXTURE_TOUCHED else ""))
    state = smoke_policy.journal_finish(JOURNAL, left, problems)
    print(f"run journal {JOURNAL}: {state}" + ("" if state in ("clean", "kept") else "; run again with --recover"), flush=True)

# ── logs: no token, CSRF value, OBS token, reset/invite link or password anywhere ──
since = STARTED.strftime("%Y-%m-%d %H:%M:%S")
journal = subprocess.run(["journalctl", "-u", "hyperchat-api", "-u", "hyperchat-worker", "--since", since,
                          "--utc", "-o", "cat"], capture_output=True, text=True).stdout
nginx = ""
for path in ("/var/log/nginx/access.log", "/var/log/nginx/error.log"):
    try:
        nginx += Path(path).read_text(errors="replace")[-2_000_000:]
    except OSError:
        pass
leaks = [s for s in secrets_seen if s and (s in journal or s in nginx)]
check("logs", "no secret in the API/worker journal or the nginx logs (F1/F1-R)", not leaks, f"{len(leaks)} leaked")
contacts = smoke_policy.email_provider_contacts(journal)
check("logs", "no email left the server during the run (no 'email sent' or 'email send failed' in the journal)",
      not any(contacts.values()), str(contacts))
if EMAIL_MODE == "guarded":
    check("logs", "the synthetic invitation was refused by the recipient allowlist ('email refused' logged, no address)",
          "email refused: recipient not on the allowlist" in journal and not any(e in journal for e in EMAILS),
          "refusal line missing, or a synthetic address in the journal")
    ok, detail = smoke_policy.invite_refusal_logged(journal, ids.get("admin"), REFUSED_INVITE)
    check("logs", "the security log records the refusal reason: invite_delivery_unconfirmed (EmailRecipientNotAllowed) "
          "for this invitation, withdrawn, never created", ok, detail)
if ORIGINS["admin"] != ORIGINS["session"]:
    n = smoke_policy.logged(journal, security_event="login_rejected", reason="admin_off_admin_origin",
                            user_id=ids.get("admin"))
    check("logs", "the admin sign-in from the session origin was refused as admin_off_admin_origin", n >= 1, str(n))
if DONOR_PROBE:  # two refusals: the foreign origin's and the admin origin's
    n = smoke_policy.logged(journal, security_event="signup_rejected", reason="bad_origin")
    check("logs", "the signups from a foreign and from a non-donor origin were refused as bad_origin", n >= 2, str(n))

# ── checks this environment cannot run (credentials / approval) ─────────────
for name, why in (
        ("email delivery (reset, invites)", "this suite never sends email; real delivery is owner-run (C1, C2 on DEV)"),
        ("Google OAuth sign-in", "the interactive Google sign-in is owner-run (C3 on DEV); smoke_auth checks /start"),
        ("TTS generation (MiniMax / ElevenLabs), AI sound effects and music", "provider keys and budget not configured (D8)"),
        ("voice transcription (Sarvam)", "Sarvam key not configured (D8)"),
        ("Razorpay checkout / order creation", "creates Razorpay test-mode orders: needs owner approval"),
        ("payment status poll / confirm with a real test payment (PAY-7)", "owner-run test-mode checkout"),
        ("voice / media / soundboard uploads to R2 (PAY-11 smoke)", "writes R2 objects: needs owner approval"),
        ("bots: Telegram / Discord messages", "bots stay disabled on DEV"),
        ("hosted Supabase rehearsal (D1)", "production-readiness work; separate approval (G1-G6)")):
    blocked("blocked", name, why, external=True)

passed, failed_n, blocked_n = R.counts()
print(f"\n{passed} passed, {failed_n} failed, {blocked_n} blocked (need credentials or approval)"
      + (f"; rehearsal target {EXPECT_HEAD}" if EXPECT_HEAD else ""))
for section, name, _, detail in R.failed():
    print(f"  FAILED [{section}] {name}: {detail}")
sys.exit(R.exit_code())
