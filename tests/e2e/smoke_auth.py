"""End-to-end smoke check of a DEPLOYED API's authentication over public HTTPS.

Runs on the VPS from a checkout of this repository (it needs peer access to the API's database
to create one synthetic account):
    /opt/hyperchat/current/venv/bin/python tests/e2e/smoke_auth.py
Environment (defaults = v2 development):
    HYPERCHAT_SMOKE_API   https://api.quicktestspace.site
    HYPERCHAT_SMOKE_DB    hyperchat_dev:5433   (never hyperchat or hyperchat_restore_test)
    HYPERCHAT_SMOKE_SAMESITE  lax              expected SameSite of the session cookie: the secure
                                               default; the v2 dev API uses "none" (cross-site dev)
    HYPERCHAT_SMOKE_ORIGIN    https://app.quicktestspace.site   a session-tier origin the API trusts
                                               (auth. or dashboard.); production only at cutover
    HYPERCHAT_SMOKE_JOURNAL_DIR  /var/lib/hyperchat-smoke   root-only run journals (as smoke_dev_backend.py)
The synthetic account (devsmoke-<run hex>@authtest.invalid) and its sessions are deleted afterwards by exact
identity (smoke_policy.cleanup); the password is random per run and nothing secret is printed. Its sign-ins count on
the host's shared ip:<addr> counters, which are never deleted (they expire). The run takes the smoke host lock and is
journaled before its first write: a run refuses to start (exit 2) while another holds the lock or any journal is
running, dirty or untrusted, and `smoke_auth.py --recover` removes exactly that run's rows. Exit code 0 = every check
passed.
"""

import os
import secrets
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx
import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
from app.auth.passwords import hash_password  # noqa: E402
from app.auth.service import GENERIC_LOGIN_ERROR as GENERIC  # noqa: E402
from app.auth.tokens import sha256_hex  # noqa: E402
import smoke_policy  # noqa: E402
from smoke_policy import (  # noqa: E402
    SmokeError, cleanup, config_values, email_provider_contacts, google_start_ok, refusal, suite_ip)

API = os.environ.get("HYPERCHAT_SMOKE_API", "https://api.quicktestspace.site").rstrip("/")
DB_NAME, DB_PORT = os.environ.get("HYPERCHAT_SMOKE_DB", "hyperchat_dev:5433").split(":")
if DB_NAME in ("hyperchat", "hyperchat_restore_test"):
    sys.exit("refusing to create test accounts in production or the restore source")
if refusal(DB_NAME, API, {"environment": "development"}):  # the production API host, whatever the database
    sys.exit("refusing the production API")
# the deployed Google configuration decides what /google/start must answer (only non-secret names are read)
ENV_FILE = os.environ.get("HYPERCHAT_SMOKE_ENV_FILE", "/etc/hyperchat/api.env")
CFG = config_values(Path(ENV_FILE).read_text()) if Path(ENV_FILE).exists() else {}
SAMESITE = os.environ.get("HYPERCHAT_SMOKE_SAMESITE", "lax").strip().lower()
if SAMESITE not in ("lax", "strict", "none"):
    sys.exit("HYPERCHAT_SMOKE_SAMESITE must be lax, strict or none")
try:
    FRONT = smoke_policy.parse_origins(os.environ)["session"]  # this suite is session-tier only
except SmokeError as exc:
    sys.exit(str(exc))
ORIGIN = {"origin": FRONT}
if sys.argv[1:] not in ([], ["--recover"]):
    sys.exit("usage: smoke_auth.py [--recover]")
TAG = "devsmoke-" + secrets.token_hex(6)  # this run's addresses only (smoke_policy.AUTH_TAG)
EMAIL = f"{TAG}@authtest.invalid"
NOBODY = f"{TAG}-nobody@authtest.invalid"  # the unknown account of the probes: never created
STARTED = datetime.now(UTC)
PASSWORD = secrets.token_urlsafe(18)  # never printed
DSN = f"host=/var/run/postgresql port={DB_PORT} dbname={DB_NAME} user=hyperchat_app"
results = []


def owner_db() -> psycopg.Connection:
    """The schema owner (as smoke_dev_backend.fixture_db): resolves and verifies this run's identities before the
    cleanup, which needs to read every financial and audit table that could reference them."""
    conn = psycopg.connect(DSN.replace("user=hyperchat_app", "user=hyperchat_migrator"), autocommit=True)
    conn.execute("SET ROLE hyperchat_owner")
    return conn


def check(name, ok):
    results.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name)


try:
    JOURNALS = smoke_policy.journal_dir(os.environ.get("HYPERCHAT_SMOKE_JOURNAL_DIR") or smoke_policy.JOURNAL_DIR)
    smoke_policy.acquire_lock(JOURNALS)  # held until exit: both suites and --recover; before any journal is read
except (SmokeError, OSError) as exc:
    print(f"REFUSED: run journal: {exc}", file=sys.stderr)
    sys.exit(2)
with psycopg.connect(DSN, autocommit=True) as db:
    assert db.execute("select current_database()").fetchone()[0] == DB_NAME
if sys.argv[1:] == ["--recover"]:
    with psycopg.connect(DSN, autocommit=True) as db, owner_db() as owner:
        sys.exit(smoke_policy.recover(db, owner, JOURNALS, "smoke_auth", DB_NAME))
why = smoke_policy.start_refusal(JOURNALS, "smoke_auth")
if why:
    print(f"REFUSED: {why}", file=sys.stderr)
    sys.exit(2)
JOURNAL = smoke_policy.journal_start(JOURNALS, "smoke_auth", TAG, STARTED, API, DB_NAME)  # before any write
with owner_db() as db:  # since 0118 the general runtime role writes no account at all
    db.execute("INSERT INTO public.users (email, password_hash, role) VALUES (%s, %s, 'streamer')",
               (EMAIL, hash_password(PASSWORD)))

seen_tokens = []
try:
    with httpx.Client(base_url=API, timeout=15) as c:
        r = c.get("/api/v1/auth/session")
        check("GET /session without cookie -> 401", r.status_code == 401)
        r = c.post("/api/v1/auth/login", json={"email": EMAIL, "password": PASSWORD},
                   headers={"origin": "https://evil.invalid"})
        check("login from foreign Origin -> 403", r.status_code == 403)
        a = c.post("/api/v1/auth/login", json={"email": EMAIL, "password": "wrong-" + PASSWORD}, headers=ORIGIN)
        b = c.post("/api/v1/auth/login", json={"email": NOBODY, "password": "x"}, headers=ORIGIN)
        check("wrong password / unknown email -> identical generic 401",
              a.status_code == b.status_code == 401 and a.json() == b.json() == {"error": GENERIC})

        r = c.post("/api/v1/auth/login", json={"email": EMAIL, "password": PASSWORD},
                   headers={**ORIGIN, "x-forwarded-for": "203.0.113.9"})
        check("login -> 200", r.status_code == 200)
        ck = r.headers.get("set-cookie", "")
        low = ck.lower()
        check(f"cookie __Host-hc_session; Secure; HttpOnly; SameSite={SAMESITE}; Path=/; no Domain",
              ck.startswith("__Host-hc_session=") and "secure" in low and "httponly" in low
              and f"samesite={SAMESITE}" in low and "path=/" in low and "domain=" not in low)
        check("CORS echoes allowed origin with credentials",
              r.headers.get("access-control-allow-origin") == FRONT
              and r.headers.get("access-control-allow-credentials") == "true")
        csrf = r.json()["csrf_token"]
        token = c.cookies.get("__Host-hc_session")
        seen_tokens += [token, csrf]

        with owner_db() as db:
            row = db.execute("SELECT s.token_hash, host(s.ip_address) FROM public.sessions s JOIN public.users u "
                             "ON u.id = s.user_id WHERE u.email = %s", (EMAIL,)).fetchone()
        check("DB stores only SHA-256 of the session token", row[0] == sha256_hex(token) and row[0] != token)
        check("spoofed X-Forwarded-For ignored (recorded IP is the real client)", row[1] not in (None, "203.0.113.9"))

        r = c.get("/api/v1/auth/session")
        check("GET /session with cookie -> 200 + same CSRF token", r.status_code == 200 and r.json()["csrf_token"] == csrf)
        check("POST /logout without CSRF token -> 403", c.post("/api/v1/auth/logout", headers=ORIGIN).status_code == 403)
        check("POST /logout with wrong CSRF token -> 403",
              c.post("/api/v1/auth/logout", headers={**ORIGIN, "x-csrf-token": "0" * 64}).status_code == 403)
        check("POST /logout with CSRF token but foreign Origin -> 403",
              c.post("/api/v1/auth/logout", headers={"origin": "https://evil.invalid", "x-csrf-token": csrf}).status_code == 403)
        check("POST /invites as non-admin -> 403",
              c.post("/api/v1/auth/invites", json={"email": NOBODY},
                     headers={**ORIGIN, "x-csrf-token": csrf}).status_code == 403)
        r = c.post("/api/v1/auth/password/forgot", json={"email": EMAIL})
        r2 = c.post("/api/v1/auth/password/forgot", json={"email": NOBODY})
        check("forgot password -> 202, identical for unknown email",
              r.status_code == r2.status_code == 202 and r.json() == r2.json())
        g = httpx.get(API + "/api/v1/auth/google/start", follow_redirects=False, timeout=15)
        ok, _ = google_start_ok(g.status_code, g.headers.get("location", ""), g.headers.get("set-cookie", ""), CFG)
        check("Google sign-in start as configured (on: 302 to Google with this client, PKCE, __Host- state cookie;"
              " off: 404)", ok)
        r = c.post("/api/v1/auth/logout", headers={**ORIGIN, "x-csrf-token": csrf})
        check("POST /logout with Origin + CSRF -> 200", r.status_code == 200)
        check("session revoked after logout -> 401", c.get("/api/v1/auth/session").status_code == 401)
        replay = httpx.get(API + "/api/v1/auth/session", headers={"cookie": f"__Host-hc_session={token}"}, timeout=15)
        check("replayed revoked cookie -> 401", replay.status_code == 401)
        pre = httpx.options(API + "/api/v1/auth/login", headers={**ORIGIN, "access-control-request-method": "POST"},
                            timeout=15)
        check("CORS preflight from frontend origin -> 200", pre.status_code == 200
              and pre.headers.get("access-control-allow-origin") == FRONT)
finally:
    # this run's one account (resolved by its exact address, verified, deleted by id) and only its two synthetic
    # addresses' counters (smoke_policy); the host's shared ip: counters are never deleted, they expire on their own
    left, problems = None, []
    try:
        with psycopg.connect(DSN, autocommit=True) as db, owner_db() as owner:
            ip = suite_ip(db, NOBODY)
            smoke_policy.journal_update(JOURNAL, suite_ip=ip)  # for the record only
            left = cleanup(db, owner, "@authtest.invalid", STARTED, tag=TAG, journal=JOURNAL)
    except Exception as exc:  # noqa: BLE001 - a failed cleanup is a FAIL with what is left, never silent
        left, problems = getattr(exc, "left", None), getattr(exc, "problems", []) or [f"{type(exc).__name__}: {exc}"]
        print(f"cleanup failed: {exc}")
    print("cleanup left:", left)
    kept = isinstance(left, smoke_policy.Kept)  # not a disposable database: the account stays, switched off
    check("cleanup: this run's synthetic account is " + ("switched off, its sessions and counters are gone" if kept
                                                        else "gone, with its sessions and counters"),
          left is not None and not problems and smoke_policy.cleanup_state(left) in ("clean", "kept"))
    state = smoke_policy.journal_finish(JOURNAL, left, problems)
    print(f"run journal {JOURNAL}: {state}" + ("" if state in ("clean", "kept") else "; run again with --recover"))

journal = subprocess.run(["journalctl", "-u", "hyperchat-api", "--since", "-15min", "-o", "cat"],
                         capture_output=True, text=True).stdout
check("no session token, CSRF token or password in the service journal",
      all(t and t not in journal for t in seen_tokens) and PASSWORD not in journal)
check("no email left the server during the run (no 'email sent' or 'email send failed' in the journal)",
      not any(email_provider_contacts(journal).values()))
failed = [n for n, ok in results if not ok]
print(f"{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
