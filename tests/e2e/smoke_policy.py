"""Decision rules and fixtures of the DEV smoke suite (smoke_dev_backend.py), importable without side effects so
that backend/tests/test_smoke_harness.py can test them with fakes and a disposable database.

Strict rehearsal mode (HYPERCHAT_SMOKE_EXPECT_HEAD, e.g. 0028; docs/operations/dev-rehearsal-0020-0028.md):
  * the database must be at exactly that head (a known one), otherwise FAIL;
  * BLOCKED is allowed only for external integrations or approvals that are deliberately unavailable on DEV
    (blocked(..., external=True)); any other BLOCKED, e.g. "not deployed on DEV yet", becomes a FAIL.
Without it the suite keeps its earlier behaviour: any known head passes, undeployed features report BLOCKED.
"""

import hashlib
import json
import re
from datetime import datetime

# Every Alembic revision a DEV database may legitimately be at; anything else FAILs.
KNOWN_HEADS = ("0017", "0018", "0019", "0020", "0021", "0022", "0023", "0024", "0025", "0026", "0027", "0028",
               "0029", "0030", "0031", "0032", "0033", "0034", "0035", "0036", "0037",
               "0038", "0039", "0040", "0041", "0042", "0043", "0044", "0045", "0046", "0047", "0048", "0049", "0050",
               "0051", "0052", "0053", "0054", "0055", "0056", "0057", "0058", "0059", "0060",
               "0061", "0062", "0063", "0064", "0065", "0066",
               "0067", "0068", "0069", "0070",
               "0071", "0072", "0073", "0074", "0075",
               "0076", "0077", "0078", "0079", "0080", "0081", "0082",
               "0083", "0084", "0085", "0086", "0087", "0088", "0089", "0090", "0091", "0092", "0093", "0094",
               "0095", "0096", "0097", "0098", "0099", "0100", "0101", "0102",
               "0103", "0104", "0105", "0106", "0107", "0108", "0109", "0110", "0111",
               "0112", "0113", "0114", "0115", "0116", "0117", "0118", "0119", "0120", "0121", "0122", "0123", "0124",
               "0133", "0134", "0135", "0136", "0137", "0138", "0139", "0140",
               "0150", "0151", "0152", "0153", "0154", "0155", "0156", "0157",
               "9159")  # ledger L1, agency rates, F8 monitor, termination, Stripe reversals A,
               # ledger L2, commission accrual, invoicing, ledger payout shadow (W5), W1 intents and attempts,
               # invoice scan (D2), agency signups wiring (0078), agency password reset (0079),
               # agency suspension and holds (0080), agency margins (0081), PAN identity matching (0082),
               # W7 Stripe ledger shadow postings (0083), W4 B reversal alerts and payout blocks (0084),
               # W4 C Stripe H-BOTH, charge snapshots and the reconciliation block (0085),
               # E8 slug immutability (0086), ledger poster role (0087), W8 Stripe monitor, recovery and reconciler (0088),
               # refund queue app read (B5, 0089), payout batches (shadow, 0090), legal acceptance L-A (0091), L-C (0092),
               # admin ledger reads (shadow, 0093), settlement records (shadow evidence, 0094),
               # P4 administrator MFA enforcement activation function (owner-only, 0095),
               # M-LB1 Stripe poster switch (0096), payout export (0097), settlement FX records (A1, 0098),
               # A5 settlement sync (0099), payout-block reasons in the admin summary (0100),
               # platform reserve records (0101), creator fee hardening (0102), agency payout countries (0103),
               # agency verification (G7, 0104), agency eligibility writer (G2, 0105),
               # agency payment records (0106), alert delivery reliability (0107), agency classification (0108),
               # GP-07 creator gateway preference (0109), creator classification (0110),
               # payable balance read (0111),
               # stored transactional emails (0112),
               # administrators' commission releases (0113),
               # the admin account history (0114),
               # a revoked agency session is final (0115),
               # transcription allowance (0116),
               # recorded administrator = passkey holder (0117), creator sign-in data only through its role (0118),
               # agency profile and contacts (0119),
               # termination requests (0120),
               # own OBS links shown again (0121),
               # the payee verification's passkey covers what is recorded (0133),
               # audit records and who may write them (0135), a passkey for rejections and administrators' renames (0136),
               # an administrator's name only while they are signed in (0137),
               # an agency invoice that had a payment keeps its amount (0138),
               # an approval, its passkey and its session valid until the action is finished (0139, 0140),
               # Q92-G6 reconciler state (0153), Q92-G4 lost Razorpay refunds and disputes (0157),
               # creator fee read (0154),
               # settlement fee and tax evidence, settlement lines read, discrepancy currencies (0155),
               # settlement sync controls (0156), a second person for a closed dispute (9159, a placeholder number)
# 0018 D6, 0019 D13, 0020-0023 KYC PR1-PR4, 0024 admin auth boundary, 0025-0028 admin step-up (S1-S3, A5),
# 0029 payment integrity evidence (C1), 0030 donation history guard (D16), 0036 creator pricing limits (PAY-14),
# 0037 SEC-A step-up anchors + NV-3 applicant address, 0038 onboarding invite guard exception (PDP v1.1),
# 0039 creator image records, 0040 several Didit accounts, 0041 PAN evidence, 0042 automatic activation,
# 0043 pg_temp last in the SECURITY DEFINER payment search paths,
# 0044 new creators start unclaimed and not soundboard-enabled (step-up INSERT guard),
# 0045 suspensions and Didit account revocations in the KYC witness, revoked accounts' webhooks ignored,
# 0046 per-mode donation moderation, and only a text donation carries a message,
# 0047 AI sound effects and AI music inside the HyperSound option,
# 0048 a revoked Didit account's declines still veto, its approvals are refused,
# 0049 every creator has a unique, prefix-free, immutable order prefix (assigned when none is given),
# 0050 live ECB exchange rates (a rates table) and the rate each donation used,
# 0051 email verification: confirmed creator applications, verified accounts,
# 0052 payment authenticity P2 (inert): owner-only webhook secrets, the database signer and integrity parser,
# 0053 payment authenticity P4 (enforcement): only the signed webhook (verified in the database) or the
# single-operator recovery completes a donation,
# 0054 payment authenticity P5 (launch gate): outbox, jobs and alerts written through checked definers only,
# alert delivery and the SEC-06 payment monitor under their own roles,
# 0055 moderation-status audit guard, 0056 order_lookup redirect fix, 0057 every definer outcome in its CHECK,
# 0058 Stripe payments: Checkout, completed only by a Stripe webhook verified in the database,
# 0059 no runtime role deletes a donation (closes the order_lookup cascade bypass),
# 0060 recovery writes its realtime and job follow-ups through 0054's checked writers,
# 0065 the exchange-rate writer under its own role (hyperchat_rates), bounded against a 7-day reference,
# 0069 the captured-payment monitor alerts a second capture on a paid order (F8, monitor half)
# 0071 Stripe reversals stage A: Stripe refund / dispute evidence, refunds-only accounting
PRODUCTION_DATABASES = ("hyperchat", "hyperchat_restore_test")
PRODUCTION_HOSTS = ("api.hyperchat.space", "hyperchat.space")
PRODUCTION_SOCKETS = ("/run/hyperchat-prod-api.sock",)  # the production API's only listener (NV5-2)


class SmokeError(Exception):
    """A refused configuration (exit 2)."""


def parse_expect_head(value: str | None) -> str | None:
    """HYPERCHAT_SMOKE_EXPECT_HEAD: unset/empty = no rehearsal; otherwise it must name a known head."""
    if not value:
        return None
    if value not in KNOWN_HEADS:
        raise SmokeError(f"HYPERCHAT_SMOKE_EXPECT_HEAD={value!r} is not a known migration head")
    return value


def refusal(db_name: str, api: str, local_health: dict, local: str = "") -> str | None:
    """Why the suite must not run here (None: it may). Never production, never a non-development API."""
    if db_name in PRODUCTION_DATABASES:
        return "never against the production or restore database"
    for url in (api, local):
        host = url.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0].lower()
        if host in PRODUCTION_HOSTS or "hyperchat-prod" in url.lower() or url in PRODUCTION_SOCKETS:
            return "never against the production API"
    if local and not local.startswith("/"):
        return "HYPERCHAT_SMOKE_LOCAL must be the DEV API's Unix socket path (security audit run-5, NV5-2)"
    if local_health.get("environment") != "development":
        return "the API is not the development environment"
    return None


# Sections gated on the schema: the revision that brought each feature (database/migrations/versions). A gate is
# always "at or after" that revision, so the features stay tested at every later head (0028 included).
FEATURE_HEADS = {
    "payments-account": "0018",  # D6: 0018_retire_secondary_razorpay
    "owner-transfer": "0019",    # D13: 0019_owner_specific_soundboard_terms
    "mfa": "0025",               # admin step-up: 0025_stepup_core .. 0028
}


def head_at_least(head: str, revision: str) -> bool:
    """True when the database is at a known head at or after `revision` (Alembic order, not string order). A feature
    that arrived with a revision is present at every later one: never test for an exact older head."""
    return head in KNOWN_HEADS and KNOWN_HEADS.index(head) >= KNOWN_HEADS.index(revision)


def head_check(head: str, expect: str | None) -> tuple[bool, str]:
    """(ok, label). Unknown heads always fail; in a rehearsal only the expected head passes."""
    if head not in KNOWN_HEADS:
        return False, f"database at an unknown migration head ({head!r})"
    if expect is not None and head != expect:
        return False, f"database at {head}, the rehearsal expects {expect}"
    return True, f"database at a known migration head ({head})" + (" = rehearsal target" if expect else "")


class Results:
    """PASS / FAIL / BLOCKED rows, the printed lines, and the exit code (1 when any FAIL)."""

    def __init__(self, strict: bool, out=print):
        self.strict, self.rows, self.out = strict, [], out

    def check(self, section: str, name: str, ok: bool, detail: str = "") -> bool:
        ok = bool(ok)
        detail = re.sub(r"(X-Amz-[A-Za-z-]+=)[^&\s\"']+", r"\1***", detail)  # signed media URLs are credentials
        self.rows.append((section, name, "PASS" if ok else "FAIL", "" if ok else detail[:300]))
        self.out(f"{'PASS' if ok else 'FAIL'}  [{section}] {name}" + ("" if ok else f"  -- {detail[:300]}"))
        return ok

    def blocked(self, section: str, name: str, why: str, external: bool = False) -> None:
        if self.strict and not external:  # a rehearsal never accepts a missing core feature as BLOCKED
            self.check(section, name, False, f"BLOCKED is not allowed in the rehearsal: {why}")
            return
        self.rows.append((section, name, "BLOCKED", why))
        self.out(f"BLOCKED [{section}] {name}  -- {why}")

    def counts(self) -> tuple[int, int, int]:
        return tuple(sum(1 for r in self.rows if r[2] == k) for k in ("PASS", "FAIL", "BLOCKED"))

    def failed(self) -> list[tuple[str, str, str, str]]:
        return [r for r in self.rows if r[2] == "FAIL"]

    def exit_code(self) -> int:
        return 1 if self.failed() or not self.rows else 0


# ── admin MFA / step-up (migrations 0025-0028) without a verifier ───────────────────────────────────────────

def mfa_status_ok(status: int, body) -> tuple[bool, str]:
    """GET /api/v1/auth/mfa/status as an admin, verifier not installed, enforcement draft (app.stepup.service.status):
    200 {"enforcement": "draft", "aal": <2, "mfa_required": false, "verifier": "not_configured", "credentials": null}."""
    want = {"enforcement": "draft", "mfa_required": False, "verifier": "not_configured", "credentials": None}
    if status != 200 or not isinstance(body, dict):
        return False, f"{status} {str(body)[:200]}"
    aal = body.get("aal")
    ok = set(body) == {*want, "aal"} and all(body[k] == v for k, v in want.items()) \
        and isinstance(aal, int) and not isinstance(aal, bool) and aal < 2
    return ok, str(body)


def ceremony_refused_safely(status: int, body) -> tuple[bool, str]:
    """A passkey ceremony without a verifier: exactly 503 with reason stepup_not_configured (app.routers.mfa)."""
    ok = status == 503 and isinstance(body, dict) and body.get("reason") == "stepup_not_configured"
    return ok, f"{status} {str(body)[:200]}"


def enforcement_draft(kyc_row: str, mfa_row: str) -> tuple[bool, str]:
    """Rows read with psql -At: kyc_enforcement 'state|generation', stepup_enforcement 'state'."""
    return kyc_row == "draft|0" and mfa_row == "draft", f"kyc={kyc_row!r} mfa={mfa_row!r}"


# ── the DEV email and Google configuration the suites must expect (read from api.env, names listed here only) ──
# Only these non-secret settings are ever read; client secrets and API keys are never parsed or printed.
CONFIG_NAMES = ("HYPERCHAT_EMAIL_BACKEND", "HYPERCHAT_EMAIL_ACTIVE_CATEGORIES", "HYPERCHAT_EMAIL_RECIPIENT_ALLOWLIST",
                "HYPERCHAT_GOOGLE_CLIENT_ID", "HYPERCHAT_GOOGLE_REDIRECT_URI")


def config_values(env_text: str) -> dict[str, str]:
    """The CONFIG_NAMES settings of an api.env text (exact names; the last assignment wins, as dotenv does)."""
    found: dict[str, str] = {}
    for line in env_text.splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and name in CONFIG_NAMES:
            found[name] = value.strip()
    return found


def email_mode(cfg: dict[str, str], synthetic: list[str]) -> str:
    """"disabled": nothing can be sent. "guarded": Resend, and every synthetic address is off the recipient allowlist,
    so an invitation to one is refused before any provider call and withdrawn (502 invite_delivery_unconfirmed).
    Raises when a synthetic address would be deliverable or the backend is unknown: the suite must never send."""
    backend = (cfg.get("HYPERCHAT_EMAIL_BACKEND") or "disabled").lower()
    if backend == "disabled":
        return "disabled"
    if backend != "resend":
        raise ValueError(f"unknown email backend {backend!r}")
    allowed = {a.strip().lower() for a in (cfg.get("HYPERCHAT_EMAIL_RECIPIENT_ALLOWLIST") or "").split(",") if a.strip()}
    if any(s.strip().lower() in allowed for s in synthetic):
        raise ValueError("a synthetic address is on the email recipient allowlist; the suite would send email")
    return "guarded"


# app.auth.email logs these only after a request to the provider (Resend): a delivered and a failed attempt alike
PROVIDER_CONTACT = ("email sent", "email send failed")


def email_provider_contacts(journal: str) -> dict[str, int]:
    """How often the JSON journal shows a provider request; any non-zero count means an email left (or tried to leave)
    the server. A failed attempt counts too: it still handed an address to the provider."""
    return {m: journal.count(f'"{m}"') for m in PROVIDER_CONTACT}


# app.auth.service.create_invite when the email cannot be confirmed: the API answers only this generic message
# (app.main AuthError handler: {"error": ...}); the reason code is recorded in the security log, never in the response.
INVITE_UNCONFIRMED_ERROR = "Invitation delivery could not be confirmed. Please retry."


def invite_refusal_response_ok(status: int, text: str) -> tuple[bool, str]:
    """POST /api/v1/auth/invites to a non-allow-listed address: exactly 502 {"error": <the generic message>}. The exact
    body excludes everything else: an invitation (other status or invite id), a link or token, the reason code, an
    address. The detail names the status and the body's keys only."""
    try:
        body = json.loads(text)
    except ValueError:
        body = None
    ok = status == 502 and body == {"error": INVITE_UNCONFIRMED_ERROR}
    keys = sorted(body) if isinstance(body, dict) else type(body).__name__
    return ok, f"{status} body keys {keys}"


def journal_events(journal: str) -> list[dict]:
    """The JSON lines of a journal read with -o cat (app.core.logging); anything else is skipped."""
    events = []
    for line in journal.splitlines():
        if line.startswith("{"):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                events.append(event)
    return events


def invite_refusal_logged(journal: str, admin_id: str | None, invite_id: str | None) -> tuple[bool, str]:
    """The security log proves why the invitation was refused (app.auth.service.create_invite, app.auth.email): for THIS
    admin and THIS invitation exactly one invite_delivery_unconfirmed with reason EmailRecipientNotAllowed (the
    allowlist refused before any provider request; any other reason means the provider was tried) and one
    invite_withdrawn; no invite_created and no invite_withdraw_failed by this admin; the 'email refused' line for the
    invite template; and the public 502 recorded as auth_unavailable with the reason code. Detail: counts only."""
    events = journal_events(journal)
    mine = [e for e in events if admin_id and e.get("user_id") == admin_id]
    count = lambda name, **want: sum(1 for e in mine if e.get("security_event") == name
                                     and all(e.get(k) == v for k, v in want.items()))
    unconfirmed = [e for e in mine if e.get("security_event") == "invite_delivery_unconfirmed"]
    refused = sum(1 for e in events if e.get("msg") == "email refused: recipient not on the allowlist"
                  and e.get("template") == "invite")
    public = sum(1 for e in events if e.get("security_event") == "auth_unavailable"
                 and e.get("reason") == "invite_delivery_unconfirmed" and e.get("status") == 502
                 and e.get("path") == "/api/v1/auth/invites")
    seen = {
        "unconfirmed": len(unconfirmed),
        "unconfirmed_allowlist_this_invite": count("invite_delivery_unconfirmed", reason="EmailRecipientNotAllowed",
                                                   invite_id=invite_id),
        "withdrawn_this_invite": count("invite_withdrawn", invite_id=invite_id),
        "created": count("invite_created"), "withdraw_failed": count("invite_withdraw_failed"),
        "email_refused": refused, "public_502": public,
    }
    ok = (bool(admin_id) and bool(invite_id) and seen["unconfirmed"] == 1 and seen["unconfirmed_allowlist_this_invite"] == 1
          and seen["withdrawn_this_invite"] == 1 and seen["created"] == 0 and seen["withdraw_failed"] == 0
          and refused >= 1 and public >= 1)
    return ok, str(seen)


def google_enabled(cfg: dict[str, str]) -> bool:
    """The API enables Google sign-in when the client id, secret and redirect URI are all set (Settings.google_enabled);
    the secret is never read here, so a set client id AND redirect URI stand for the three."""
    return bool(cfg.get("HYPERCHAT_GOOGLE_CLIENT_ID")) and bool(cfg.get("HYPERCHAT_GOOGLE_REDIRECT_URI"))


def google_start_ok(status: int, location: str, set_cookie: str, cfg: dict[str, str]) -> tuple[bool, str]:
    """GET /api/v1/auth/google/start, logged out. Google off: 404. Google on: 302 to Google's authorization endpoint for
    THIS client and redirect URI, code flow, openid email profile, PKCE S256, state and nonce, account chooser, and the
    state cookie __Host-hc_oauth (Secure, HttpOnly, SameSite=Lax, Path=/, no Domain). The detail never holds a value."""
    if not google_enabled(cfg):
        return status == 404, f"{status} (Google off: expected 404)"
    from urllib.parse import parse_qsl, urlsplit
    p = urlsplit(location or "")
    q = dict(parse_qsl(p.query))
    attrs = [a.strip().lower() for a in (set_cookie or "").split(";")]
    ok = (status == 302 and (p.scheme, p.netloc, p.path) == ("https", "accounts.google.com", "/o/oauth2/v2/auth")
          and q.get("client_id") == cfg["HYPERCHAT_GOOGLE_CLIENT_ID"] and q.get("redirect_uri") == cfg["HYPERCHAT_GOOGLE_REDIRECT_URI"]
          and q.get("response_type") == "code" and q.get("scope") == "openid email profile"
          and q.get("code_challenge_method") == "S256" and len(q.get("code_challenge", "")) == 43
          and len(q.get("state", "")) >= 30 and len(q.get("nonce", "")) >= 30 and q.get("prompt") == "select_account"
          and attrs[:1] and attrs[0].startswith("__host-hc_oauth=") and len(attrs[0]) > len("__host-hc_oauth=")
          and {"secure", "httponly", "samesite=lax", "path=/"} <= set(attrs) and not any(a.startswith("domain") for a in attrs))
    return bool(ok), f"{status} (Google on: expected 302 to Google with this client, PKCE and a __Host- state cookie)"


def goal_stamped_by_server(value: object, started: datetime, now: datetime, slack_s: int = 120) -> tuple[bool, str]:
    """D-G (#117): after this run activates its goal, goal_activated_at must be the server's activation time: set,
    and between this run's start and now (minus/plus a small clock slack; the suite runs on the API's host). A backdated
    or client-chosen time, a missing one or garbage fails. The detail names only the verdict."""
    try:
        stamped = datetime.fromisoformat(str(value))
    except ValueError:
        return False, "goal_activated_at missing or not a timestamp"
    if stamped.tzinfo is None:
        return False, "goal_activated_at has no time zone"
    lo, hi = started.timestamp() - slack_s, now.timestamp() + slack_s
    return lo <= stamped.timestamp() <= hi, "inside this run's window" if lo <= stamped.timestamp() <= hi else "outside this run's window"


# ── this run's own rate-limit state ───────────────────────────────────────────────────────────────────────
# public.rate_limits is keyed by (ip_address, endpoint), where ip_address holds the limiter key (app.auth.service,
# app.obs, app.realtime, app.kyc, app.stepup, app.payments, app.uploads, app.routers): ip:<addr>,
# acct:<sha256(email)>:ip:<addr>, acct:<sha256(email)>, email:<sha256(email)>, user:<id>, admin:<id>, streamer:<id>, obs:<sha256(token)[:32]>,
# order:<order id>, partner:<slug>. The suite only ever deletes keys that belong to this run, each exact: its synthetic
# emails, users, creators, OBS tokens, orders and partner (resolved by exact identity: owned_rate_limits). It NEVER
# deletes an ip:<addr> row: that key is the host's own address (nginx's $remote_addr), shared with every other client
# on the host, so nobody can prove whose hits it holds. The sign-in buckets on it only get this run's own counted hits
# back (OwnIpHits); every other ip-keyed counter is left to expire. Real users' counters are never cleared.

def _sha(value: str) -> str:
    return hashlib.sha256(value.strip().lower().encode("utf-8")).hexdigest()  # as app.auth.service hashes emails


def rate_limit_keys(emails) -> dict:
    """Parameters for reset_login_counters / owned_rate_limits: exact keys of the run's synthetic addresses, and
    acct:<exact hash>:ip:% prefixes. Never an ip:<addr> key (shared, see above)."""
    hashes = sorted({_sha(e) for e in emails})
    exact = [f"email:{h}" for h in hashes] + [f"acct:{h}" for h in hashes]  # acct:<h> = the account-wide bucket
    return {"exact": exact, "prefixes": [f"acct:{h}:ip:%" for h in hashes]}


def suite_ip(conn, probe_email: str) -> str | None:
    """The address the API saw for this run: from the account-at-IP row of the run's own failed probe login."""
    row = conn.execute("SELECT ip_address FROM public.rate_limits WHERE ip_address LIKE %s ORDER BY created_at DESC "
                       "LIMIT 1", (f"acct:{_sha(probe_email)}:ip:%",)).fetchone()
    return row[0].split(":ip:", 1)[1] if row and ":ip:" in row[0] else None


# app.auth.service.LOGIN_LIMITS, the "ip" kind: (bucket, limit, window seconds). login() counts both before anything else.
IP_LOGIN_BUCKETS = (("auth:login", 20, 15 * 60), ("auth:login-day", 100, 24 * 3600))
# The most own sign-ins smoke_dev_backend makes between two give-backs in a segment that must not be IP-throttled (the
# deliberate 20+1 IP-throttle segment is excluded: its checks pass throttled or not); a test recounts the suite.
SEGMENT_LOGINS = 8
SEGMENT_NEED = {"auth:login": SEGMENT_LOGINS, "auth:login-day": 21}  # the day bucket also carries the 21-hit segment
# The other ip:<addr> buckets one run hits (bucket, limit, window seconds, the run's hits, its call path): nothing gives
# these back, they expire, so the run needs that much room up front (a test recounts the suite's calls).
RUN_IP_NEED = (("signup:create", 5, 3600, 2, "/api/v1/public/signups"),
               ("auth:reset", 10, 3600, 1, "/api/v1/auth/password/forgot"),
               ("auth:reset-confirm", 20, 3600, 5, "/api/v1/auth/password/reset"),
               ("auth:invite-accept", 20, 3600, 3, "/api/v1/auth/invites/accept"))


def login_counted(status: int, body) -> bool:
    """True only for an answer login() itself gave (it counts every ip bucket before anything else): 200, its 401,
    or its two 403s (admin off the admin origin, email verification sent). The router's origin refusal (403
    bad_origin) and a 422 answer before login() and count nothing; anything else is unsure, so not counted."""
    from app.auth.service import ADMIN_SITE_ONLY, CHECK_EMAIL, GENERIC_LOGIN_ERROR
    error = body.get("error") if isinstance(body, dict) else None
    return (status == 200 and isinstance(body, dict) and "csrf_token" in body
            or status == 401 and error == GENERIC_LOGIN_ERROR
            or status == 403 and error in (ADMIN_SITE_ONLY, CHECK_EMAIL))


def _ip_row(conn, key: str, bucket: str):
    return conn.execute("SELECT request_count, window_start FROM public.rate_limits WHERE ip_address = %s "
                        "AND endpoint = %s", (key, bucket)).fetchone()


class OwnIpHits:
    """This run's own counted hits on the host's shared ip:<addr> sign-in buckets, per segment. begin() snapshots each
    bucket (count, window) or notes it absent; give_back() subtracts at most this segment's own hits and at most what
    the bucket grew since the snapshot, in the same window only, and never below the snapshot; then begins again."""

    def __init__(self):
        self.addr, self.own, self.start = None, 0, {}

    def note(self, response) -> None:
        try:
            body = response.json()
        except ValueError:
            body = None
        self.own += login_counted(response.status_code, body)

    def begin(self, conn, addr: str) -> None:
        self.addr, self.own = addr, 0
        self.start = {b: _ip_row(conn, f"ip:{addr}", b) for b, _, _ in IP_LOGIN_BUCKETS}

    def give_back(self, conn) -> dict[str, int]:
        if not self.addr:
            return {}
        key, given = f"ip:{self.addr}", {}
        for bucket, _, _ in IP_LOGIN_BUCKETS:
            now, start = _ip_row(conn, key, bucket), self.start.get(bucket)
            k, base = 0, 0 if start is None else start[0]
            if now is not None and (start is None or start[1] == now[1]):  # a rolled-over window: nothing is ours
                k = min(self.own, max(now[0] - base, 0))
            if k:
                # one statement: the window must still be the one just read, and the count never drops below base
                k = k if conn.execute(
                    "UPDATE public.rate_limits SET request_count = request_count - LEAST(%s, GREATEST(request_count - "
                    "%s, 0)) WHERE ip_address = %s AND endpoint = %s AND window_start = %s",
                    (k, base, key, bucket, now[1])).rowcount else 0
            given[bucket] = k
        self.begin(conn, self.addr)
        return given


def ip_headroom(conn, addr: str, need: dict = SEGMENT_NEED) -> str | None:
    """Why the run must not start (None: it may): the host's shared ip:<addr> buckets already hold so many hits (in
    their current window) that the suite's largest sign-in segment, or its other ip-limited calls, would trip a
    limit."""
    over = []
    buckets = [(b, lim, w, need[b]) for b, lim, w in IP_LOGIN_BUCKETS] + [n[:4] for n in RUN_IP_NEED]
    for bucket, limit, window, needed in buckets:
        row = conn.execute("SELECT request_count FROM public.rate_limits WHERE ip_address = %s AND endpoint = %s "
                           "AND window_start >= now() - make_interval(secs => %s)", (f"ip:{addr}", bucket, window)
                           ).fetchone()
        count = row[0] if row else 0
        if count + needed > limit:
            over.append(f"{bucket} holds {count} hit(s), the suite needs {needed} more, the limit is {limit}")
    return None if not over else (f"not enough sign-in headroom on this host's shared address ({'; '.join(over)}); "
                                  "the counters are never cleared by the smoke: wait for the window to pass")


ACCOUNT_AT_IP = re.compile(r"acct:([0-9a-f]{64}):ip:[0-9A-Fa-f.:]+")  # acct:<sha256(email)>:ip:<IPv4 or IPv6>


def exact_rate_keys(conn, keys: dict) -> list[str]:
    """keys["exact"] plus the existing acct:<hash>:ip:<addr> keys of this run's address hashes: the prefixes only FIND
    them; each must fullmatch with one of the run's exact hashes, and only the exact keys are ever deleted."""
    hashes = {p.removeprefix("acct:").removesuffix(":ip:%") for p in keys["prefixes"]}
    found = conn.execute("SELECT DISTINCT ip_address FROM public.rate_limits WHERE ip_address LIKE ANY(%s::text[])",
                         (keys["prefixes"],)).fetchall()
    matched = [k for (k,) in found if (m := ACCOUNT_AT_IP.fullmatch(k)) and m[1] in hashes]
    return sorted(k for k in set(keys["exact"]) | set(matched) if not k.startswith("ip:"))  # shared: never deleted


def reset_login_counters(conn, keys: dict) -> int:
    """Clear the sign-in counters of this run's synthetic accounts (exact keys), nothing else; the host's shared ip:
    buckets only get this run's own hits back (OwnIpHits.give_back)."""
    return conn.execute("DELETE FROM public.rate_limits WHERE endpoint LIKE 'auth:login%%' "
                        "AND ip_address = ANY(%(exact)s)", {"exact": exact_rate_keys(conn, keys)}).rowcount


# ── synthetic fixtures and cleanup ─────────────────────────────────────────────────────────────────────────

ADMIN_INSERT = ("INSERT INTO public.users (email, password_hash, role, is_active) VALUES (%s, %s, 'admin', true) "
                "RETURNING id::text")
# Since migrations 0024 (administrators) and 0118 (every account) the general runtime role writes no account: synthetic
# ones are created and removed through the schema owner (smoke_dev_backend.fixture_db), like the integration tests do.
USER_INSERT = ("INSERT INTO public.users (email, password_hash, role, streamer_id, is_active) VALUES (%s, %s, %s, %s, %s) "
               "RETURNING id::text")


# ── origin tiers (app.core.config: session_tier, admin_tier, donor_tier) ────────────────────────────────────────
# Login and credentialed writes need a session-tier origin (auth., dashboard.); an admin login and every request of an
# admin session an admin-tier one (admin.: app.auth.service login, app.auth.dependencies); donor POSTs a donor-tier one
# (the public site: app.routers public / payments / signups / uploads / agency, all under /api/v1/public/).
ADMIN_PATHS = ("/api/v1/admin", "/api/v1/auth/mfa")  # app.security.cors.ADMIN_PATHS
DONOR_PREFIX = "/api/v1/public/"
DEFAULT_ORIGIN = "https://app.quicktestspace.site"
ORIGIN_VARS = {"session": "HYPERCHAT_SMOKE_ORIGIN", "admin": "HYPERCHAT_SMOKE_ADMIN_ORIGIN",
               "donor": "HYPERCHAT_SMOKE_DONOR_ORIGIN"}


def parse_origin(name: str, value: str) -> str:
    """An origin exactly: scheme://host[:port], lower case, no path, query, fragment or user info; https, or http
    only for localhost. Raises SmokeError naming the variable."""
    from urllib.parse import urlsplit
    v = value.strip().removesuffix("/")
    p = urlsplit(v)
    try:
        port = p.port
    except ValueError:
        port = -1
    ok = (p.scheme == "https" or (p.scheme == "http" and p.hostname == "localhost")) and bool(p.hostname) \
        and port != -1 and "@" not in p.netloc and v == f"{p.scheme}://{p.netloc}" and v == v.lower()
    if not ok:
        raise SmokeError(f"{name} must be an origin such as https://app.quicktestspace.site (got {value!r})")
    return v


def parse_origins(env) -> dict[str, str]:
    """{"session", "admin", "donor"} origins from the environment. The admin and donor origins default to the session
    origin (HYPERCHAT_SMOKE_ORIGIN), so a single-origin run behaves as before the tiers."""
    session = parse_origin(ORIGIN_VARS["session"], env.get(ORIGIN_VARS["session"]) or DEFAULT_ORIGIN)
    return {"session": session, **{tier: parse_origin(ORIGIN_VARS[tier], env.get(ORIGIN_VARS[tier]) or session)
                                   for tier in ("admin", "donor")}}


def origin_tier(url: str) -> str:
    """The tier an anonymous request's Origin must come from, by path (a signed-in request uses its session's)."""
    from urllib.parse import urlsplit
    path = urlsplit(url).path or url
    if any(path == p or path.startswith(p + "/") for p in ADMIN_PATHS):
        return "admin"
    return "donor" if path.startswith(DONOR_PREFIX) else "session"


def logged(journal: str, **fields) -> int:
    """How many JSON journal events carry every given field value (e.g. security_event and reason)."""
    return sum(1 for e in journal_events(journal) if all(e.get(k) == v for k, v in fields.items()))


# ── run journal: every run is recorded before its first write, so an interrupted run is found and recovered ─────
JOURNAL_DIR = "/var/lib/hyperchat-smoke"  # root-only; HYPERCHAT_SMOKE_JOURNAL_DIR overrides


def journal_dir(path: str, uid: int | None = None) -> "Path":
    """The journal directory, created 0700 when missing. Refused (SmokeError) unless it is a real directory owned by
    the running uid and not writable by group or others."""
    import os
    import stat
    from pathlib import Path
    d = Path(path)
    if not d.exists():
        d.mkdir(mode=0o700, parents=True)
        os.chmod(d, 0o700)
    st = os.lstat(d)
    uid = os.getuid() if uid is None else uid
    if not stat.S_ISDIR(st.st_mode):
        raise SmokeError(f"journal directory {d} is not a directory")
    if st.st_uid != uid:
        raise SmokeError(f"journal directory {d} is not owned by uid {uid}")
    if st.st_mode & 0o022:
        raise SmokeError(f"journal directory {d} is writable by group or others")
    return d


LOCK_NAME = "smoke.lock"
_LOCK = None  # the held lock's file; closing it (or the process ending) releases the lock


def acquire_lock(d):
    """One host-wide, non-blocking lock in the journal directory, shared by both suites and --recover, held for the
    process lifetime. Taken before any journal is read, so a "running" journal is always an interrupted run."""
    global _LOCK
    import fcntl  # POSIX only: the suites run on the Linux hosts
    import os
    fd = os.open(d / LOCK_NAME, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise SmokeError(f"another smoke run or --recover holds {d / LOCK_NAME}; wait for it to finish") from None
    _LOCK = fd
    return fd


def run_identity(pid: int | None = None) -> dict:
    """This boot (/proc/sys/kernel/random/boot_id) and the process start time (/proc/<pid>/stat field 22): with the
    pid, they identify the run; None where /proc does not exist."""
    import os
    pid = os.getpid() if pid is None else pid
    try:
        boot = open("/proc/sys/kernel/random/boot_id", encoding="ascii").read().strip()
        start = int(open(f"/proc/{pid}/stat", encoding="ascii").read().rsplit(")", 1)[1].split()[19])
    except OSError:
        boot = start = None
    return {"pid": pid, "boot_id": boot, "proc_start": start}


def _write_journal(path, record: dict) -> None:
    import os
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(record, f, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    if hasattr(os, "O_DIRECTORY"):  # the rename itself must survive a crash
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)


JOURNAL_FIELDS = ("suite", "tag", "started", "pid", "boot_id", "proc_start", "api", "db", "state")
JOURNAL_STATES = ("running", "clean", "kept", "dirty")


def _journal_problem(path, record, uid: int) -> str | None:
    """Why a journal cannot be trusted (None: it can): not a regular 0600 file of `uid`, not a JSON object, a missing
    field, an unknown state, or a suite, tag, name or start that do not fit together."""
    import os
    import stat
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or stat.S_IMODE(st.st_mode) != 0o600:
        return f"not a regular 0600 file of uid {uid}"
    if not isinstance(record, dict):
        return "not a JSON object"
    if missing := [f for f in JOURNAL_FIELDS if f not in record]:
        return "missing " + ", ".join(missing)
    if record["state"] not in JOURNAL_STATES:
        return f"unknown state {record['state']!r}"
    tag = record["tag"]
    if not (isinstance(tag, str) and (SUITE_TAG.fullmatch(tag) or AUTH_TAG.fullmatch(tag))
            and path.name == f"{record['suite']}-{tag}.json"):
        return "suite, tag and file name do not match"
    try:
        if datetime.fromisoformat(record["started"]).tzinfo is None:
            return "start has no time zone"
    except (TypeError, ValueError):
        return "start is not a timestamp"
    return None


def journals(d, suite: str | None = None, uid: int | None = None) -> list[tuple]:
    """(path, record) of every journal in the directory (of `suite` when given; an untrusted one of any suite is always
    listed). An untrusted journal (_journal_problem) is reported as state "invalid" with the reason: fail closed."""
    import os
    uid = os.getuid() if uid is None else uid
    found = []
    for path in sorted(d.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            why = _journal_problem(path, record, uid)
        except (OSError, ValueError) as exc:
            record, why = {}, f"unreadable ({type(exc).__name__})"
        if why:
            found.append((path, {**(record if isinstance(record, dict) else {}), "state": "invalid", "invalid": why}))
        elif suite is None or record["suite"] == suite:
            found.append((path, record))
    return found


def blocking_journals(d, suite: str, uid: int | None = None) -> list[tuple]:
    """Earlier runs that block a normal run: "running" (with the lock held, an interrupted run), "dirty", or any
    journal that cannot be trusted ("invalid")."""
    return [(p, r) for p, r in journals(d, suite, uid) if r["state"] in ("running", "dirty", "invalid")]


def start_refusal(d, suite: str, uid: int | None = None) -> str | None:
    """Why a normal run must not start (None: it may), with how to recover."""
    bad = blocking_journals(d, suite, uid)
    if not bad:
        return None
    runs = ", ".join(f"{p.name} ({r['state']}{': ' + r['invalid'] if r['state'] == 'invalid' else ''}; pid "
                     f"{r.get('pid')}, boot {r.get('boot_id')}, start {r.get('proc_start')})" for p, r in bad)
    return (f"earlier smoke run(s) were not cleaned up: {runs}. Run {suite} again with --recover to remove their exact "
            f"synthetic rows (journals in {d}); a run it cannot clean safely stays dirty with the reason, and an "
            f"invalid journal is never guessed at: inspect it by hand")


def journal_start(d, suite: str, tag: str, started: datetime, api: str, db: str) -> "Path":
    path = d / f"{suite}-{tag}.json"
    _write_journal(path, {"suite": suite, "tag": tag, "started": started.isoformat(), **run_identity(),
                          "api": api, "db": db, "state": "running"})
    return path


def journal_update(path, **changes) -> dict:
    record = json.loads(path.read_text(encoding="utf-8"))
    record.update(changes)
    _write_journal(path, record)
    return record


def journal_finish(path, left: dict | None, problems: list[str] | None = None) -> str:
    """"clean" only after a verified clean cleanup (every leftover count 0, no problem); "kept" when the synthetic rows
    stay by rule and nobody can sign in with them any more (Kept); otherwise "dirty"."""
    state = cleanup_state(left) if left is not None and not problems else "dirty"
    journal_update(path, state=state, leftovers=left, problems=problems or [])
    return state


# ── exact test-run identities and their cleanup ───────────────────────────────────────────────────────────────
DOMAIN = "@authtest.invalid"
SUITE_TAG = re.compile(r"authtest-sm[0-9a-f]{6}")  # smoke_dev_backend.TAG
AUTH_TAG = re.compile(r"devsmoke-[0-9a-f]{12}")  # smoke_auth.TAG
# Every address smoke_dev_backend makes (<tag>-<name><domain>); a test keeps this in step with the suite.
USER_NAMES = ("probe", "invitee", "pending", "reset", "owner_a", "owner_b", "linked", "plain", "admin", "deact",
              "throttle", "change", "change_limit", "owner_c", "accepted", "late", "signup", "partner", "d11x",
              "d11old", "d11new", "d11taken", "d11self", "d11inv", "d13old", "d13new", "d13off",
              *(f"nobody{i}" for i in range(20)))
# Every creator slug suffix (<tag><suffix>) and whether the suite may give that creator an owner (always one of its own
# users); the others are created unclaimed (admin onboarding, application approval: 0044) and must stay so.
CREATOR_SUFFIXES = {"a": True, "b": True, "c": True, "life": True, "d13": True,
                    "pend": False, "app": False, "app2": False, "d6": False, "d9": False, "x": False}
# Tables whose rows are financial or audit evidence: a reference to this run's rows refuses the whole cleanup.
EVIDENCE_TABLES = re.compile(r"ledger|payout|kyc_|payment_integrity|stripe_|refund|reversal|invoice|agency")
# Tables cleanup() deletes from itself (or that are the deleted rows): their keys to the run's rows are handled.
HANDLED_TABLES = frozenset({"users", "streamers", "donations", "user_signups", "creator_status_events",
                            "donation_intents", "user_invites", "tts_moderation_audit", "jobs"})


# The owner's database role deletes a run's rows only in the throwaway database of .github/scripts/setup-test-db.sh, and
# only once ci-identity-capture.sh has marked it. DEV is not on the list and is not to be added: it holds restored V1
# records, and an elevated deletion there needs its own reviewed procedure and approval (owner, 2026-12-22), never a
# database name.
DISPOSABLE_DATABASES, DISPOSABLE_MARK = frozenset({"hyperchat_ci"}), "hyperchat-ci-disposable:"


def disposable(owner) -> bool:
    name, mark = owner.execute("SELECT datname, shobj_description(oid, 'pg_database') FROM pg_database "
                               "WHERE datname = current_database()").fetchone()
    return name in DISPOSABLE_DATABASES and (mark or "").startswith(DISPOSABLE_MARK)


class Kept(dict):
    """What a cleanup left in a database that is not disposable: the synthetic rows, on purpose. `open` counts what must
    be 0 there: active accounts, live sessions, unused invitations, partner keys and this run's counters."""
    open: dict


def cleanup_state(left: dict) -> str:
    if isinstance(left, Kept):
        return "kept" if all(v == 0 for v in left.open.values()) else "dirty"
    return "clean" if all(v == 0 for v in left.values()) else "dirty"


class CleanupError(RuntimeError):
    """A cleanup that did not finish clean; .left holds what stayed, .problems why nothing was deleted."""

    def __init__(self, message: str, left: dict, problems: list[str] | None = None):
        super().__init__(message)
        self.left, self.problems = left, problems or []


class CleanupRefused(CleanupError):
    """Ambiguous identities: nothing was deleted."""


def run_form(tag: str, domain: str = DOMAIN) -> dict:
    """The exact synthetic identities a run with this tag can create. ValueError for anything else."""
    if SUITE_TAG.fullmatch(tag):
        return {"emails": {f"{tag}-{n}{domain}" for n in USER_NAMES},
                "slugs": {tag + s: owned for s, owned in CREATOR_SUFFIXES.items()},
                "partner": tag + "-partner", "order": re.compile(re.escape(tag) + r"-[0-9a-f]{12}"),
                "orders": [tag + "-nonexistent"]}  # the status probe of an unknown order
    if AUTH_TAG.fullmatch(tag):
        return {"emails": {f"{tag}{domain}", f"{tag}-nobody{domain}"}, "slugs": {}, "partner": None,
                "order": None, "orders": []}
    raise ValueError(f"not a synthetic run tag: {tag!r}")


def resolve(owner, tag: str, started: datetime, domain: str = DOMAIN) -> dict:
    """This run's rows by exact identity. The tag only FINDS candidates; a candidate is selected only when it is
    exactly a synthetic form of this tag, and one created before `started` is a problem (never selected)."""
    form = run_form(tag, domain)
    emails, problems = sorted(form["emails"]), []

    def pick(kind, rows, exact):  # rows: (key, label, created_at, ...)
        chosen = []
        for row in rows:
            if not exact(row[1]):
                continue  # a look-alike of another tag: not this run's
            if row[2] < started:
                problems.append(f"{kind} {row[1]} was created before this run started")
                continue
            chosen.append(row)
        return chosen

    users = pick("user", owner.execute(
        "SELECT id::text, email::text, created_at, streamer_id::text FROM public.users WHERE email::text LIKE %s",
        (tag + "%",)).fetchall(), lambda e: e in form["emails"])
    creators = pick("creator", owner.execute(
        "SELECT id::text, streamer_slug, created_at, user_id::text FROM public.streamers WHERE streamer_slug LIKE %s",
        (tag + "%",)).fetchall() if form["slugs"] else [], lambda s: s in form["slugs"])
    creator_ids = [c[0] for c in creators]
    donations = owner.execute("SELECT id::text, order_id, created_at FROM public.donations "
                              "WHERE streamer_id = ANY(%s::uuid[])", (creator_ids,)).fetchall()
    for d in donations:  # all of a run's creators' donations go with them; any other shape is not the suite's
        if not (form["order"] and form["order"].fullmatch(d[1] or "")) or d[2] < started:
            problems.append(f"donation {d[1]} of this run's creator is not a synthetic donation of this run")
    invites = pick("invitation", owner.execute(
        "SELECT id::text, email::text, created_at FROM public.user_invites WHERE email::text = ANY(%s::text[])",
        (emails,)).fetchall(), lambda e: True)
    signups = pick("signup", owner.execute(
        "SELECT id::text, email, created_at FROM public.user_signups WHERE email = ANY(%s::text[])", (emails,)).fetchall(),
        lambda e: True)
    partner = [form["partner"]] if form["partner"] else []
    psignups = pick("partner signup", owner.execute(
        "SELECT id::text, coalesce(partner_slug, '') || ' ' || email, created_at FROM public.partner_signups "
        "WHERE partner_slug = ANY(%s::text[]) OR email = ANY(%s::text[])", (partner, emails)).fetchall(), lambda e: True)
    pkeys = pick("partner key", owner.execute(
        "SELECT id::text, partner_slug, created_at FROM public.partner_api_keys WHERE partner_slug = ANY(%s::text[])",
        (partner,)).fetchall(), lambda e: True)
    obs = [r[0] for r in owner.execute("SELECT left(token_hash, 32) FROM public.obs_tokens "
                                       "WHERE streamer_id = ANY(%s::uuid[])", (creator_ids,)).fetchall()]
    return {"tag": tag, "form": form, "problems": problems, "emails": emails,
            "users": [u[0] for u in users], "user_emails": [u[1] for u in users],
            "user_links": {u[0]: u[3] for u in users},
            "creators": creator_ids, "slugs": [c[1] for c in creators], "owners": {c[1]: c[3] for c in creators},
            "donations": [d[0] for d in donations], "orders": [d[1] for d in donations],
            "invites": [i[0] for i in invites], "signups": [s[0] for s in signups],
            "partner_signups": [p[0] for p in psignups], "partner_keys": [k[0] for k in pkeys],
            "partners": [k[1] for k in pkeys], "obs": obs}


def ambiguities(owner, r: dict) -> list[str]:
    """Human-readable reasons the resolved rows must not be deleted (empty: safe). Any problem refuses the whole
    cleanup: a creator owned by someone else, a run's user tied to another creator, a candidate older than the run,
    financial or audit evidence about the run's users, creators or donations, or a blocking key no step handles."""
    from psycopg import sql
    problems = list(r["problems"])
    users, creators = set(r["users"]), set(r["creators"])
    for slug, owner_id in r["owners"].items():
        if owner_id is not None and owner_id not in users:
            problems.append(f"creator {slug} is owned by a user that is not this run's")
        elif owner_id is not None and not r["form"]["slugs"][slug]:
            problems.append(f"creator {slug} has an owner, but the suite never gives it one")
    for uid, link in r["user_links"].items():
        if link is not None and link not in creators:
            problems.append(f"this run's user {uid} is linked to a creator that is not this run's")
    (n,) = owner.execute("SELECT count(*) FROM public.streamers WHERE user_id = ANY(%s::uuid[]) "
                         "AND NOT id = ANY(%s::uuid[])", (r["users"], r["creators"])).fetchone()
    if n:
        problems.append(f"this run's users own {n} creator(s) that are not this run's")
    (n,) = owner.execute("SELECT count(*) FROM public.user_signups WHERE streamer_id = ANY(%s::uuid[]) "
                         "AND NOT id = ANY(%s::uuid[])", (r["creators"], r["signups"])).fetchone()
    if n:
        problems.append(f"{n} application(s) that are not this run's point at this run's creators")
    # 0031: credit history has no foreign key and outlives its creator. A run's creator with any credit event would
    # leave orphaned history (verifier Erratum-1), so its cleanup is refused, loudly, with nothing deleted.
    (n,) = owner.execute("SELECT CASE WHEN to_regclass('public.donation_credit_events') IS NULL THEN 0 ELSE "
                         "(SELECT count(*) FROM public.donation_credit_events WHERE streamer_id = ANY(%s::uuid[])) END",
                         (r["creators"],)).fetchone()
    if n:
        problems.append(f"{n} donation_credit_events row(s) belong to this run's creators: a run never credits money "
                        "(use the permanent fixture, smoke_fixture.py); deleting them would orphan credit history")
    keys = owner.execute(
        "SELECT n.nspname, t.relname, a.attname, c.confrelid::regclass::text, fa.attname, c.confdeltype "
        "FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid JOIN pg_namespace n ON n.oid = t.relnamespace "
        "JOIN LATERAL unnest(c.conkey, c.confkey) k(ck, fk) ON true "
        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.ck "
        "JOIN pg_attribute fa ON fa.attrelid = c.confrelid AND fa.attnum = k.fk "
        "WHERE c.contype = 'f' AND c.confrelid = ANY(ARRAY['public.users', 'public.streamers', "
        "'public.donations']::regclass[]) ORDER BY 1, 2, 3").fetchall()
    values = {("users", "id"): r["users"], ("streamers", "id"): r["creators"],
              ("streamers", "streamer_slug"): r["slugs"], ("donations", "id"): r["donations"]}
    for schema, table, col, ref, refcol, deltype in keys:
        evidence = bool(EVIDENCE_TABLES.search(table))
        if not evidence and (deltype not in ("r", "a") or table in HANDLED_TABLES):
            continue
        ids = values.get((ref.removeprefix("public."), refcol))
        if ids is None:
            problems.append(f"{schema}.{table}.{col} references {ref}.{refcol}, which the cleanup cannot check")
            continue
        if not ids:
            continue
        (n,) = owner.execute(sql.SQL("SELECT count(*) FROM {}.{} WHERE {}::text = ANY(%s)").format(
            sql.Identifier(schema), sql.Identifier(table), sql.Identifier(col)), (ids,)).fetchone()
        if n:
            why = "financial or audit evidence" if evidence else "a blocking key the cleanup does not handle"
            problems.append(f"{n} row(s) of {schema}.{table} ({why}) reference this run's {ref.removeprefix('public.')}")
    return problems


def owned_rate_limits(r: dict) -> dict:
    """The rate-limit keys of the resolved identities (app.* limiter keys): user:/admin:<user id>,
    streamer:<creator id>, obs:<token hash>, order:<order id>, partner:<slug>, the run's addresses' email:/acct: keys;
    plus acct:<hash>:ip:% prefixes that exact_rate_keys turns into exact keys. Never ip:<addr> (shared)."""
    keys = rate_limit_keys(r["emails"])
    keys["exact"] += ([f"user:{u}" for u in r["users"]] + [f"admin:{u}" for u in r["users"]]
                      + [f"streamer:{c}" for c in r["creators"]] + [f"obs:{h}" for h in r["obs"]]
                      + [f"order:{o}" for o in r["orders"] + r["form"]["orders"]]
                      + [f"partner:{p}" for p in ([r["form"]["partner"]] if r["form"]["partner"] else [])])
    return keys


LEFTOVERS = """
    SELECT (SELECT count(*) FROM public.users WHERE id = ANY(%(users)s::uuid[])),
           (SELECT count(*) FROM public.sessions WHERE user_id = ANY(%(users)s::uuid[])),
           (SELECT count(*) FROM public.password_reset_tokens WHERE user_id = ANY(%(users)s::uuid[])),
           (SELECT count(*) FROM public.user_invites WHERE id = ANY(%(invites)s::uuid[])),
           (SELECT count(*) FROM public.user_signups WHERE id = ANY(%(signups)s::uuid[])),
           (SELECT count(*) FROM public.streamers WHERE id = ANY(%(creators)s::uuid[])),
           (SELECT count(*) FROM public.donations WHERE id = ANY(%(donations)s::uuid[])),
           (SELECT count(*) FROM public.streamers_moderators WHERE streamer_id = ANY(%(creators)s::uuid[])),
           (SELECT count(*) FROM public.banned_donors WHERE streamer_id = ANY(%(creators)s::uuid[])),
           (SELECT count(*) FROM public.obs_tokens WHERE streamer_id = ANY(%(creators)s::uuid[])),
           (SELECT count(*) FROM public.jobs WHERE dedupe_key = ANY(%(donations)s::text[])),
           (SELECT count(*) FROM public.soundboard_tnc_acceptances WHERE streamer_id = ANY(%(creators)s::uuid[])),
           (SELECT count(*) FROM public.partner_api_keys WHERE id = ANY(%(partner_keys)s::uuid[])),
           (SELECT count(*) FROM public.partner_signups WHERE id = ANY(%(partner_signups)s::uuid[])),
           (SELECT count(*) FROM public.rate_limits WHERE ip_address = ANY(%(exact)s)),
           (SELECT count(*) FROM public.system_alerts WHERE context->>'kind' = 'creator_created'
             AND context->>'slug' = ANY(%(slugs)s::text[]))
"""
LEFTOVER_LABELS = ("users", "sessions", "reset tokens", "invites", "signups", "creators", "donations",
                   "moderators", "bans", "OBS tokens", "jobs", "soundboard terms acceptances", "partner keys",
                   "partner signups", "rate limits (this run)", "creator_created alerts")


# The resolved identity set a cleanup journals before its first delete (recovery unions it with a fresh resolution).
IDENTITY_FIELDS = ("users", "user_emails", "creators", "slugs", "orders", "donations", "partners", "invites", "signups",
                   "partner_signups", "partner_keys", "obs", "rate_keys")


UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_ID_TABLES = {"users": "users", "creators": "streamers", "donations": "donations", "invites": "user_invites",
              "signups": "user_signups", "partner_signups": "partner_signups", "partner_keys": "partner_api_keys"}


def merge_journaled(owner, r: dict, prior) -> list[str]:
    """Union the identities an earlier attempt journaled into the fresh resolution `r` (in place), so rows and keys of
    parents already deleted stay findable. Nothing is taken on trust: every value must have this run's exact form
    (address, slug, order, partner, id or key shape), and a journaled id that still exists but no longer resolves as
    this run's is a problem. Returns the problems (non-empty: nothing may be deleted, nothing was merged)."""
    form = r["form"]
    if not isinstance(prior, dict) or set(prior) - set(IDENTITY_FIELDS) or not all(
            isinstance(v, list) and all(isinstance(x, str) for x in v) for v in prior.values()):
        return ["the journaled identities are malformed"]
    shapes = {"user_emails": lambda v: v in form["emails"], "slugs": lambda v: v in form["slugs"],
              "orders": lambda v: v in form["orders"] or bool(form["order"] and form["order"].fullmatch(v)),
              "partners": lambda v: v == form["partner"], "obs": lambda v: bool(re.fullmatch(r"[0-9a-f]{32}", v)),
              **{k: lambda v: bool(UUID.fullmatch(v)) for k in _ID_TABLES}}
    problems = [f"journaled {k} {v!r} is not a form of this run" for k, check in shapes.items()
                for v in prior.get(k, []) if not check(v)]
    if problems:
        return problems
    for k, table in _ID_TABLES.items():
        extra = sorted(set(prior.get(k, [])) - set(r[k]))
        (n,) = owner.execute(f"SELECT count(*) FROM public.{table} WHERE id = ANY(%s::uuid[])", (extra,)).fetchone()
        if n:
            problems.append(f"{n} journaled {k} still exist but no longer resolve as this run's")
    if problems:
        return problems
    merged = {k: sorted(set(r[k]) | set(prior.get(k, []))) for k in IDENTITY_FIELDS if k in r}
    allowed = set(owned_rate_limits({**r, **merged})["exact"])
    hashes = {_sha(e) for e in form["emails"]}
    problems = [f"journaled rate key {k!r} is not one of this run's keys" for k in prior.get("rate_keys", [])
                if k not in allowed and not ((m := ACCOUNT_AT_IP.fullmatch(k)) and m[1] in hashes)]
    if not problems:
        r.update(merged, journaled_rate_keys=prior.get("rate_keys", []))
    return problems


def delete_donations(conn, r: dict, started: datetime) -> int:
    """Delete this run's donations, with their jobs and moderation audit, in ONE transaction on the owner connection
    (autocommit, so a real BEGIN). A run never credits money (the credited donations it reads are the permanent
    fixture's, smoke_fixture.py), so every donation here must have credited_inr = 0: the 0031 delete guard stays ON and
    is never touched, and a credited donation stops the cleanup loudly (CleanupError, nothing deleted) instead.
    Inside, under the table lock, each donation still there is re-checked: an id resolved for this run, the exact
    synthetic order form, created at or after `started`, a creator of this run, nothing credited; any other row of
    those creators, or a delete count that differs, aborts the transaction (nothing deleted)."""
    if not r["donations"] and not r["creators"]:
        return 0
    with conn.transaction():
        conn.execute("SET LOCAL lock_timeout = '5s'")
        # blocks every concurrent insert, update and delete of donations until the end of the transaction
        conn.execute("LOCK TABLE public.donations IN SHARE ROW EXCLUSIVE MODE")
        rows = conn.execute("SELECT id::text, order_id, created_at, streamer_id::text, credited_inr <> 0 "
                            "FROM public.donations WHERE id = ANY(%s::uuid[]) OR streamer_id = ANY(%s::uuid[])",
                            (r["donations"], r["creators"])).fetchall()
        ids, creators, order = set(r["donations"]), set(r["creators"]), r["form"]["order"]
        for did, order_id, created, streamer, credited in rows:
            if not (did in ids and order and order.fullmatch(order_id or "") and created >= started
                    and streamer in creators):
                raise CleanupError(f"donation {order_id} changed since it was resolved; nothing deleted", {})
            if credited:
                raise CleanupError(f"donation {order_id} is credited: a run never credits money, and a credited "
                                   "donation is never deleted (the delete guard stays on); nothing deleted", {})
        found = [row[0] for row in rows]
        conn.execute("DELETE FROM public.tts_moderation_audit WHERE donation_id = ANY(%s::uuid[])", (found,))
        # 0054: no runtime role deletes jobs; the owner removes the synthetic donations' jobs
        conn.execute("DELETE FROM public.jobs WHERE dedupe_key = ANY(%s::text[])", (r["donations"],))
        n = conn.execute("DELETE FROM public.donations WHERE id = ANY(%s::uuid[])", (found,)).rowcount
        if n != len(found):
            raise CleanupError(f"deleted {n} donation(s), expected {len(found)}; rolled back", {})
    return n


STILL_OPEN = """
    SELECT (SELECT count(*) FROM public.users WHERE id = ANY(%(users)s::uuid[]) AND is_active),
           (SELECT count(*) FROM public.sessions WHERE user_id = ANY(%(users)s::uuid[]) AND revoked_at IS NULL),
           (SELECT count(*) FROM public.user_invites WHERE id = ANY(%(invites)s::uuid[]) AND accepted_at IS NULL
             AND revoked_at IS NULL),
           (SELECT count(*) FROM public.partner_api_keys WHERE id = ANY(%(partner_keys)s::uuid[])),
           (SELECT count(*) FROM public.rate_limits WHERE ip_address = ANY(%(exact)s))
"""
STILL_OPEN_LABELS = ("active users", "live sessions", "unused invites", "partner keys", "rate limits (this run)")


def cleanup(app, owner, domain: str, started: datetime, *, tag: str, journal=None) -> dict[str, int]:
    """Remove this run's synthetic rows and its own rate-limit rows, and return what is left (verified, by the same
    exact lists). Resolve first (resolve), refuse on any ambiguity (ambiguities: CleanupRefused, nothing deleted), then
    every DELETE is `= ANY(%s)` on the resolved ids, slugs or keys: never a pattern. The run's authority_changed
    alerts are kept (the off-host record of the admin actions under test); its creator_created alerts are removed.
    Each statement runs on its own (autocommit) so one failure cannot skip the rest; a failure raises CleanupError
    after the leftover count. The interrupted-run recovery (recover) uses this same path.
    Only in a disposable database (disposable()). Anywhere else nothing is deleted through the owner: the rows stay,
    their accounts are switched off, their sessions and invitations revoked, the partner key and the counters removed, and the
    answer is Kept.
    With `journal`, the identities a previous attempt journaled are unioned in (so user:<id> or obs:<hash> keys and
    creator_created alerts stay findable after their parent rows are gone), and the set is journaled (fsynced) before
    the first delete."""
    run_form(tag, domain)  # ValueError before any statement for a broad or malformed tag
    r = resolve(owner, tag, started, domain)
    record = json.loads(journal.read_text(encoding="utf-8")) if journal else {}
    journal_problems = merge_journaled(owner, r, record["identities"]) if "identities" in record else []
    keys = {"exact": sorted(set(exact_rate_keys(owner, owned_rate_limits(r)))
                            | {k for k in r.get("journaled_rate_keys", []) if not k.startswith("ip:")})}
    params = {k: r[k] for k in ("users", "invites", "signups", "creators", "donations", "partner_keys",
                                "partner_signups", "slugs")} | keys

    def left() -> dict[str, int]:
        return dict(zip(LEFTOVER_LABELS, owner.execute(LEFTOVERS, params).fetchone()))

    problems = journal_problems + ambiguities(owner, r)
    if problems:
        raise CleanupRefused("cleanup refused, nothing deleted: " + "; ".join(problems), left(), problems)
    if journal:
        journal_update(journal, identities={**{k: r[k] for k in IDENTITY_FIELDS if k in r}, "rate_keys": keys["exact"]})

    def intents(conn, ids):  # 0076: a checkout's intent (no runtime DELETE; RESTRICT on its creator); gated by head
        if conn.execute("SELECT to_regclass('public.donation_intents') IS NOT NULL").fetchone()[0]:
            conn.execute("DELETE FROM public.donation_intents WHERE streamer_id = ANY(%s::uuid[])", (ids,))

    steps = [
        (app, "DELETE FROM public.rate_limits WHERE ip_address = ANY(%(exact)s)", keys),  # never ip: (exact_rate_keys)
        (app, "DELETE FROM public.user_invites WHERE id = ANY(%s::uuid[])", (r["invites"],)),
        # review history is append-only for the runtime roles (migration 0021)
        (owner, "DELETE FROM public.application_events WHERE signup_id = ANY(%s::uuid[])", (r["signups"],)),
        (app, "DELETE FROM public.user_signups WHERE id = ANY(%s::uuid[])", (r["signups"],)),
        # with their jobs and moderation audit, in one verified transaction (delete_donations)
        (owner, lambda conn, _: delete_donations(conn, r, started), "DELETE FROM public.donations", None),
        (owner, intents, "DELETE FROM public.donation_intents", r["creators"]),
        # the status audit is append-only for the runtime roles (0020) and blocks deleting its creator (RESTRICT, 0023)
        (owner, "DELETE FROM public.creator_status_events WHERE streamer_id = ANY(%s::uuid[])", (r["creators"],)),
        # cascades its rows; through the owner: no runtime role deletes a creator (0135)
        (owner, "DELETE FROM public.streamers WHERE id = ANY(%s::uuid[])", (r["creators"],)),
        # 0049: this run's admin creates and approvals each record a creator_created alert (no FK to the creator);
        # the authority_changed alerts stay (retained audit evidence)
        (owner, "DELETE FROM public.system_alerts WHERE context->>'kind' = 'creator_created' "
                "AND context->>'slug' = ANY(%s::text[])", (r["slugs"],)),
        # users through the owner: since 0024 the runtime roles may not delete an administrator (cascades sessions,
        # tokens, identities and step-up rows)
        (owner, "DELETE FROM public.users WHERE id = ANY(%s::uuid[])", (r["users"],)),
        (app, "DELETE FROM public.partner_signups WHERE id = ANY(%s::uuid[])", (r["partner_signups"],)),
        (app, "DELETE FROM public.partner_api_keys WHERE id = ANY(%s::uuid[])", (r["partner_keys"],)),
    ]
    keep = not disposable(owner)
    if keep:
        steps = [
            (app, "DELETE FROM public.rate_limits WHERE ip_address = ANY(%(exact)s)", keys),
            (app, "UPDATE public.user_invites SET revoked_at = now() WHERE id = ANY(%s::uuid[]) AND accepted_at IS NULL "
                  "AND revoked_at IS NULL", (r["invites"],)),
            (app, "DELETE FROM public.partner_api_keys WHERE id = ANY(%s::uuid[])", (r["partner_keys"],)),
            (owner, "UPDATE public.users SET is_active = false WHERE id = ANY(%s::uuid[]) AND is_active", (r["users"],)),
            (owner, "UPDATE public.sessions SET revoked_at = now() WHERE user_id = ANY(%s::uuid[]) "
                    "AND revoked_at IS NULL", (r["users"],)),
        ]
    errors = []
    for conn, statement, *args in steps:
        label = statement if isinstance(statement, str) else args[0]
        try:
            if isinstance(statement, str):
                conn.execute(statement, args[0])
            else:
                statement(conn, args[1])
        except CleanupError as exc:  # a donation changed under the cleanup: stop, delete nothing further
            errors.append(f"{label.split(' WHERE')[0]}: {exc}")
            break
        except Exception as exc:  # noqa: BLE001 - keep cleaning; reported below
            errors.append(f"{label.split(' WHERE')[0]}: {type(exc).__name__}")
    remaining = left()
    if errors:
        raise CleanupError("cleanup statements failed: " + "; ".join(errors) + f"; left {remaining}", remaining)
    if keep:
        remaining = Kept(remaining)
        remaining.open = dict(zip(STILL_OPEN_LABELS, owner.execute(STILL_OPEN, params).fetchone()))
    return remaining


def recover(app, owner, d, suite: str, db_name: str, domain: str = DOMAIN, out=print, uid: int | None = None) -> int:
    """--recover (with the lock held): clean every blocking journal of `suite` through cleanup() (the same exact path
    as a run, with the journaled identities), and record the result; 0 when every one is now clean, 1 otherwise. An
    invalid journal or one of another database is refused untouched; ip: counters are never touched (the run's own
    hit counts are gone with its process)."""
    bad = blocking_journals(d, suite, uid)
    failed = 0
    for path, record in bad:
        tag = record.get("tag", path.name)
        if record["state"] == "invalid" or record.get("db") != db_name:
            out(f"RECOVER {path.name}: not recoverable here ({record['state']}: {record.get('invalid', '')}; "
                f"database {record.get('db')!r}); nothing touched")
            failed += 1
            continue
        out(f"RECOVER {tag}: run pid {record['pid']}, boot {record['boot_id']}, process start {record['proc_start']}")
        try:
            left = cleanup(app, owner, domain, datetime.fromisoformat(record["started"]), tag=tag, journal=path)
        except CleanupError as exc:
            journal_finish(path, exc.left, exc.problems or [str(exc)])
            out(f"RECOVER {tag}: dirty: {exc}")
            failed += 1
            continue
        except (ValueError, KeyError) as exc:
            journal_update(path, state="dirty", problems=[f"unrecoverable journal: {type(exc).__name__}: {exc}"])
            out(f"RECOVER {tag}: dirty: unrecoverable journal ({exc})")
            failed += 1
            continue
        state = journal_finish(path, left)
        out(f"RECOVER {tag}: {state}: " + ", ".join(f"{k}={v}" for k, v in left.items()))
        failed += state not in ("clean", "kept")
    if not bad:
        out(f"RECOVER: no {suite} run needs recovery")
    return 1 if failed else 0
