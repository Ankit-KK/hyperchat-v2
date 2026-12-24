"""Environment-based settings.

Every value comes from environment variables prefixed with ``HYPERCHAT_`` (on the VPS:
``/etc/hyperchat/api.env``, loaded by systemd). Nothing secret is stored in the repository.
"""

import json
import re
import unicodedata
import uuid
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal
from email.utils import parseaddr
from urllib.parse import urlsplit

from psycopg.conninfo import make_conninfo
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.origins import OriginError, is_development_origin, normalize_origin, parse_origins

# Written by the deploy step next to the code (see deploy/README in backend/README.md).
_RELEASE_FILE = Path(__file__).resolve().parents[2] / "RELEASE"
_R2_ACCOUNT = re.compile(r"^[A-Za-z0-9]{1,64}\Z")  # becomes part of a host name: no dots, slashes or ports
_R2_BUCKET = re.compile(r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]\Z")
RAZORPAY_ACCOUNTS = ("primary",)  # values of streamers.razorpay_account (D6: secondary retired)
PUSHER_GROUPS = (1, 2, 3, 4)  # configurable Pusher apps (streamers.pusher_group 5..10 use group 1)
# Email category -> its DEV/test sending domain (each verified separately in Resend). Production takes each category's
# owner-approved domain from HYPERCHAT_EMAIL_<CATEGORY>_VERIFIED_DOMAIN instead, and none of these.
EMAIL_DEV_DOMAINS = {"onboarding": "onboarding.quicktestspace.site", "authentication": "auth.quicktestspace.site",
                     "notifications": "notifications.quicktestspace.site",
                     "payments": "payments.quicktestspace.site", "support": "support.quicktestspace.site"}
_EMAIL_DEV_ZONES = {d.partition(".")[2] for d in EMAIL_DEV_DOMAINS.values()}  # refused in production with every subdomain
_EMAIL_DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+")
# One plain ASCII address (no display name, list, wildcard or whitespace): an allowlist entry and an allowed recipient.
EMAIL_ADDRESS = re.compile(r"[A-Za-z0-9.!#$%&'+/=?^_`{|}~-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")
_PUSHER_APP_ID = re.compile(r"^[0-9]{1,20}\Z")
_PUSHER_KEY = re.compile(r"^[A-Za-z0-9]{1,64}\Z")
_PUSHER_CLUSTER = re.compile(r"^[a-z0-9]{1,20}\Z")  # becomes part of a host name (api-<cluster>.pusher.com)
# D5 public contact details (GET /api/v1/public/config).
_DISCORD_INVITE = re.compile(r"^https://(?i:discord\.gg|(?:www\.)?discord\.com/invite)/[A-Za-z0-9-]{2,32}\Z")
_CONTACT_EMAIL = re.compile(r"^[a-z0-9._%+-]{1,64}@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}\Z")
_PHONE = re.compile(r"^\+?[0-9 ()-]{4,24}\Z")
MAX_CONTACT_PHONES = 5


def _secret_value(value: SecretStr | None) -> str:
    return value.get_secret_value().strip() if value is not None else ""


DIDIT_ACCOUNT_ID = re.compile(r"^[a-z][a-z0-9-]{1,31}\Z")  # migration 0040's account ids


def _didit_extra_keys(value: SecretStr | None) -> dict[str, str]:
    raw = _secret_value(value)
    if not raw:
        return {}
    try:
        keys = json.loads(raw)
    except ValueError:
        raise ValueError("Refusing to start: HYPERCHAT_DIDIT_EXTRA_API_KEYS must be a JSON object") from None
    if not isinstance(keys, dict) or not all(
            isinstance(k, str) and DIDIT_ACCOUNT_ID.match(k) and k != "primary" and isinstance(v, str) and v.strip()
            for k, v in keys.items()):
        raise ValueError("Refusing to start: HYPERCHAT_DIDIT_EXTRA_API_KEYS maps account ids (not 'primary') to keys")
    return {k: v.strip() for k, v in keys.items()}


def _uuid(value: str | None) -> str | None:
    try:
        return str(uuid.UUID(value)) if value else None
    except ValueError:
        return None


def _https_url(value: str, *, allow_path: bool) -> str | None:
    """Normalized https URL without credentials, query or fragment (and without path unless allowed)."""
    try:
        parts = urlsplit(value)
        port_ok = parts.port is None or 0 < parts.port < 65536
    except ValueError:
        return None
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.password is not None
            or parts.query or parts.fragment or not port_ok or "\\" in value or any(c.isspace() for c in value)):
        return None
    path = parts.path.rstrip("/")
    if path and not allow_path:
        return None
    return f"https://{parts.netloc}{path}"


class Settings(BaseSettings):
    # hide_input_in_errors: a refused configuration must never echo the environment (secrets) into logs.
    model_config = SettingsConfigDict(env_prefix="HYPERCHAT_", extra="ignore", hide_input_in_errors=True)

    app_env: Literal["development", "test", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    enable_docs: bool = False

    @model_validator(mode="after")
    def _refuse_docs_in_production(self) -> "Settings":
        """T23: /docs and /openapi.json publish every route and schema; production never serves them."""
        if self.enable_docs and self.app_env == "production":
            raise ValueError("Refusing to start: HYPERCHAT_ENABLE_DOCS is for DEV and test only")
        return self

    db_enabled: bool = True
    # host may be a Unix-socket directory (e.g. /var/run/postgresql) for peer authentication.
    db_host: str = "/var/run/postgresql"
    db_port: int = 5433
    db_name: str = "hyperchat_dev"
    db_user: str = "hyperchat_app"  # runtime role: DML only (see deploy/postgres/roles.sql)
    db_password: SecretStr | None = None
    # KYC PR4: the admin creator status transition runs on its own role (deploy/postgres/roles.sql), which may only
    # execute public.kyc_change_creator_status. Unset: activate / suspend / reactivate answer 503.
    db_lifecycle_user: str | None = None
    db_lifecycle_password: SecretStr | None = None
    # Migration 0024: the authentication flows (sign-in, sessions, password change / reset, invites, identities,
    # admin user management) run on their own role; hyperchat_app cannot write admin credentials or sessions.
    # Unset: those flows use the general role, so admins cannot sign in (non-admin sign-in still works).
    db_auth_user: str | None = None
    db_auth_password: SecretStr | None = None
    # S2: the step-up (passkey) verifier's Unix socket (deploy/systemd/hyperchat[-prod]-stepup.socket). Unset: the
    # passkey endpoints answer 503 and nothing can be approved; while MFA enforcement is 'draft' admin access works.
    stepup_socket: str | None = None
    # Human-readable label shown in logs and /health so nobody mistakes dev data for production.
    db_label: str = "DEV"
    db_connect_timeout: int = 5
    db_pool_min: int = 1
    db_pool_max: int = 4  # the worker's and alert delivery's one pool
    # The API's pools, per process (gate P-12; budget in docs/operations/request-limits.md). payments / obs 0: they use
    # the general pool, which should then be 4 again. auth and agency connect as hyperchat_auth.
    db_pool_general: int = Field(3, ge=1, le=20)
    db_pool_payments: int = Field(2, ge=0, le=20)
    db_pool_obs: int = Field(2, ge=0, le=20)
    db_pool_auth: int = Field(2, ge=1, le=20)
    db_pool_agency: int = Field(2, ge=1, le=20)
    # Gate P-12: limits per account and for strangers, in the memory of each API process. Off until the rollout.
    request_limits_enabled: bool = False
    # A session's last use is written at most once in this many seconds (administrators: 60 at most); 0: every request.
    session_touch_seconds: int = Field(300, ge=0, le=3600)
    # A key over its limit is refused from memory until its window ends, at most this long; 0: always ask PostgreSQL.
    rate_limit_memory_seconds: int = Field(60, ge=0, le=60)

    # ── Server-to-server security (app.security). Optional so the app still boots without
    #    them; every mechanism fails closed when its secret is missing. ──────────────────
    upload_grant_secret: SecretStr | None = None  # signs single-use donor upload grants
    # Donor upload limits (docs/uploads-api.md). Per-IP daily limits count issued upload grants and are enforced;
    # the creator and global quotas are REPORT-ONLY (a security event when a window first goes over).
    upload_voice_daily_per_ip: int = Field(50, ge=1, le=100_000)
    upload_media_daily_per_ip: int = Field(30, ge=1, le=100_000)
    upload_creator_hourly_quota: int = Field(120, ge=1, le=1_000_000)
    upload_creator_daily_mb_quota: int = Field(500, ge=1, le=1_000_000)
    upload_global_hourly_quota: int = Field(3000, ge=1, le=10_000_000)
    # Media deletion by `app.cli cleanup` (donor uploads, soundboard objects, creator images). HELD BY DEFAULT: every
    # media step only reports until HOLD=false, set after the deployment gates (deploy/README.md); set it back
    # during a migration, a restore or a media preload. Soundboard objects also need
    # SOUNDBOARD_CLEANUP_DELETE_BUCKET to name exactly HYPERCHAT_R2_BUCKET: the operator's statement that this
    # bucket belongs to this environment alone.
    media_cleanup_hold: bool = True
    soundboard_cleanup_delete_bucket: str = ""

    # ── FastAPI-managed authentication (app.auth) ───────────────────────────────────
    # Signs CSRF tokens and the short-lived OAuth state cookie. Without it, no sessions are issued.
    auth_secret: SecretStr | None = None
    frontend_url: str = "https://hyperchat.space"  # reset/invite links and OAuth redirects
    # Extra browser origins trusted for credentialed CORS and the Origin check, besides the frontend's
    # own origin: comma-separated exact origins, e.g. "http://localhost:5173" for local development.
    allowed_origins: str = ""
    # PDP v2.0 G1 origin tiers (docs/admin-auth-boundary.md "Origin tiers"): comma-separated exact origins, validated
    # like HYPERCHAT_ALLOWED_ORIGINS. Unset (empty), each tier is browser_origins, i.e. exactly today's flat trust.
    admin_origins: str = ""  # /api/v1/admin/*, /api/v1/auth/mfa/* and every request carrying an admin session
    session_origins: str = ""  # auth. and dashboard.: credentialed CORS, login and the CSRF Origin check
    donor_origins: str = ""  # public site: donor POST Origin checks; CORS without credentials
    overlay_origins: str = ""  # overlay.: OBS-token requests (besides the API's own origin); CORS without credentials
    # PDP v2.0 G2: where each kind of link points. Unset (empty), each is HYPERCHAT_FRONTEND_URL.
    public_url: str = ""  # public pages (no backend-built link uses it yet)
    auth_url: str = ""  # invite and password-reset links, the Google sign-in failure page
    dashboard_url: str = ""  # Google sign-in success, the KYC return URL, bot dashboard links
    # PDP v2.0 G3: absolute origins the Google sign-in ?redirect= may name. Unset, only the dashboard URL's origin.
    google_redirect_origins: str = ""
    # Partner Program (agencies, app.agency): the agency terms an applicant must accept, exactly this version and the
    # SHA-256 (lowercase hex) of the text the frontend shows. Either unset: the agency application form answers 503.
    agency_terms_version: str = Field("", pattern=r"^([A-Za-z0-9._-]{1,64})?$")
    agency_terms_sha256: str = Field("", pattern=r"^([0-9a-f]{64})?$")
    # The creator agreement an invited creator accepts in the application form (CR-07, migration 0078): exactly this
    # version and the SHA-256 of the text the form shows. Either unset: an agency-linked application answers 503.
    agency_creator_agreement_version: str = Field("", pattern=r"^([A-Za-z0-9._-]{1,64})?$")
    agency_creator_agreement_sha256: str = Field("", pattern=r"^([0-9a-f]{64})?$")
    # The agency portal (app.agency.auth): its own origin tier (https://partners.hyperchat.space), disjoint from every
    # other tier. Unset: the portal answers 503; it never falls back to the shared frontend origins.
    agency_origins: str = ""
    agency_session_cookie_name: str = "__Host-hc_agency"  # its own cookie, never the main session's
    # D5: contact details the frontend shows (GET /api/v1/public/config). Intentionally PUBLIC; unset = null / [].
    # Checked at startup: a malformed value refuses to start rather than being shown.
    public_contact_name: str = ""
    public_contact_email: str = ""
    public_contact_phones: str = ""  # comma-separated, at most 5
    public_discord_url: str = ""  # a Discord invite: https://discord.gg/<code> or https://discord.com/invite/<code>
    session_cookie_name: str = "__Host-hc_session"  # __Host-: Secure, Path=/, no Domain
    # "lax" whenever frontend and API are same-site (production). "none" only for cross-site development
    # and never in production.
    session_cookie_samesite: Literal["lax", "strict", "none"] = "lax"
    session_idle_days: int = 7
    session_absolute_days: int = 30
    # Administrators (post-S3 A4, the approved MFA plan): enforced in the database on every request, not by the cookie.
    admin_session_idle_hours: int = Field(default=2, ge=1, le=24)
    admin_session_absolute_hours: int = Field(default=12, ge=1, le=24)
    password_min_length: int = 8  # new passwords only; existing ones (min 6 before) still log in
    password_max_length: int = 128
    reset_token_ttl_minutes: int = 60
    invite_ttl_days: int = 7
    auth_return_invite_links: bool = False  # dev convenience: include the accept URL in the admin response
    # Onboarding Stage 2 Phase A (docs/onboarding.md): the worker invites approved applicants itself. Off by default.
    auto_invite_enabled: bool = False
    auto_invite_poll_seconds: int = Field(default=60, ge=10, le=3600)
    # Stage 5 Phase B (migration 0042): how often the worker checks for creators to activate. Whether it activates
    # at all is the database's operator switch (onboarding_settings.auto_activation, off by default), not a setting.
    auto_activation_poll_seconds: int = Field(default=60, ge=10, le=3600)
    # Migration 0050 (owner 2026-11-29): the worker fetches the ECB's daily rates (app.public.exchange_rates). Off by
    # default (tests and development never reach the network); until the first fetch the built-in table prices.
    # The loop checks every poll whether a fetch is due (24 h after the newest one), so a failure retries next poll.
    exchange_rates_enabled: bool = False
    exchange_rates_poll_seconds: int = Field(default=3600, ge=60, le=86400)
    # Ledger poster (app.ledger.poster, shadow only): its own unit and role hyperchat_ledger_poster. Off by default. One pass
    # runs each step's pending writer in batches of ledger_poster_batch postings, at most ledger_poster_max_batches.
    ledger_poster_enabled: bool = False
    ledger_poster_batch: int = Field(default=100, ge=1, le=1000)
    ledger_poster_max_batches: int = Field(default=10, ge=1, le=100)
    # M-LB1 gate 2: the poster calls the gated Stripe walker only when true. Gate 1, the owner's switch in the database
    # (ledger_stripe_posting_switch, no row = off), still decides whether anything is posted.
    ledger_poster_stripe_enabled: bool = False

    email_backend: Literal["disabled", "resend"] = "disabled"
    # Used only by the opt-in delivery check (tests/e2e/smoke_integrations.py); the API sends per category (below).
    resend_api_key: SecretStr | None = None
    email_from: str = "HyperChat <no-reply@hyperchat.space>"
    # ── Transactional email by category (docs/email-architecture-proposal.md). The template decides the category
    #    in code (app.auth.email.TEMPLATE_CATEGORY); a category sends only when listed here, with its own sender
    #    and its own domain-restricted Resend key. Never a fallback to another category. Empty = nothing is sent.
    email_active_categories: str = ""
    email_onboarding_from: str = ""
    email_onboarding_resend_api_key: SecretStr | None = None
    email_onboarding_verified_domain: str = ""  # set by the operator only after Resend shows the domain verified
    # (in production it must also be the sending domain the owner approved for this category; nothing is built in)
    email_authentication_from: str = ""
    email_authentication_resend_api_key: SecretStr | None = None
    email_authentication_verified_domain: str = ""
    email_notifications_from: str = ""
    email_notifications_resend_api_key: SecretStr | None = None
    email_notifications_verified_domain: str = ""
    email_payments_from: str = ""
    email_payments_resend_api_key: SecretStr | None = None
    email_payments_verified_domain: str = ""
    email_support_from: str = ""
    email_support_resend_api_key: SecretStr | None = None
    email_support_verified_domain: str = ""
    # Outside production, the ONLY recipients any category may send to: comma-separated addresses, matched exactly after
    # lower-casing (no wildcard; a plus-address is another address). Empty = every email is refused. Production: empty.
    email_recipient_allowlist: str = ""

    google_client_id: str | None = None
    google_client_secret: SecretStr | None = None
    google_redirect_uri: str | None = None  # e.g. https://api.hyperchat.space/api/v1/auth/google/callback
    # Q-126: a creator whose account signs in with Google confirms with a FRESH Google sign-in (auth_time at most
    # 5 minutes old) before an OBS link is shown again. Off by default; independent of the OBS link key credential.
    # Needs Google's "session age claims" setting on this client and the callback below registered there (owner).
    obs_link_google_confirm_enabled: bool = False
    obs_link_google_redirect_uri: str | None = None  # e.g. https://api.hyperchat.space/api/v1/dashboard/obs-links/google/callback

    # ── Cloudflare R2 object storage (app.storage). Uploads answer 503 until all of these are set.
    #    One bucket per environment; the key must be scoped to that bucket only. ──────────────
    r2_account_id: SecretStr | None = None
    r2_access_key_id: SecretStr | None = None
    r2_secret_access_key: SecretStr | None = None
    # A second token, "Object Read only" on the same bucket: signs the short-lived media GET URLs (never the write one).
    # Unset: nothing can be played (OBS, previews and dashboard media answer 503).
    r2_read_access_key_id: SecretStr | None = None
    r2_read_secret_access_key: SecretStr | None = None
    r2_bucket: str | None = None
    # Identifier prefix of stored object URLs (the bucket is private; it need not resolve: docs/media-access.md).
    r2_public_base_url: str | None = None
    # S3 API endpoint; default https://<account_id>.r2.cloudflarestorage.com
    r2_endpoint: str | None = None
    # ── Private agency invoice store (Partner Program, migration 0074): its OWN bucket and least-privilege key on the
    #    same S3 endpoint, never public. Invoice routes answer 503 until all are set and the bucket differs from
    #    r2_bucket. ──────────────
    invoice_store_bucket: str | None = None
    invoice_store_access_key_id: SecretStr | None = None
    invoice_store_secret_access_key: SecretStr | None = None
    # Owner decision D2 (migration 0077): the invoice PDF scanner (python -m app.agency.invoice_scan, its own unit and
    # role). Off by default: then, or without the store, every invoice document stays quarantined.
    invoice_scan_enabled: bool = False
    # Partner G2 (migration 0105): the agency commission eligibility writer (python -m app.agency.eligibility, run by
    # the ledger poster's unit). Off by default; the database also refuses while its 'eligibility' switch record is off.
    agency_eligibility_enabled: bool = False
    # Partner item 12 (migration 0106): the admin payment-record routes. Off by default (503); the database also refuses
    # while its 'payments' switch record is off. A record moves no money.
    agency_payments_enabled: bool = False

    # ── Razorpay (app.payments): one account, 'primary' (D6); test vs live is the environment's job.
    #    Checkout is "on hold" until its key id and key secret are set; webhooks are refused (401) until its
    #    webhook secret is set. Startup refuses live keys (rzp_live_) outside production and test keys
    #    (rzp_test_) in production, so a test key can never take real donations and DEV can never charge. ──
    razorpay_primary_key_id: SecretStr | None = None
    razorpay_primary_key_secret: SecretStr | None = None
    razorpay_primary_webhook_secret: SecretStr | None = None

    # ── Stripe (migration 0058, app.payments.stripe): Checkout for donors outside India; off until the key is
    #    set. Startup refuses a live key (sk_live_ / rk_live_) outside production and a test key in production. The
    #    webhook secret is NOT here: it lives only in the database (stripe_webhook_secrets, owner only).
    stripe_secret_key: SecretStr | None = None
    # The trusted donor country until a geo-IP vendor is chosen: one fixed ISO 3166 alpha-2 code for every request,
    # for DEV testing only (refused in production). Unset = unknown = Stripe is never offered. Never a request value.
    payment_static_country: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")
    # Register P-3 (W2): trust Cloudflare's CF-IPCountry and CF-Connecting-IP for requests whose nginx hop is a
    # Cloudflare edge (app.core.proxy). OFF by default; turn on only after every V-CF step passes and the owner's go
    # (docs/operations/cloudflare-country-validation.md). Off: country unknown, client address as today.
    cloudflare_trust_enabled: bool = False
    # W1 / migration 0076 (register OD-F1, OD-G1): the currencies Stripe takes and each one's minimum donation, a JSON
    # object {"USD": "25.00", ...}. Empty (the default) = Stripe takes nothing. No minimum is built in: the values wait
    # for the commercial validation (G4, G8). INR is refused here (OD-F1: INR stays on Razorpay until the owner says).
    stripe_currency_minimums: dict[str, Decimal] = Field(default_factory=dict)
    # OD-S2: a separate read-only restricted key (rk_, Checkout Sessions, PaymentIntents and Charges read; the card-country
    # signal (P-2) reads the charge) used to confirm that an attempt can no longer be paid before a gateway switch, and for
    # the card-country risk signal. The checkout key above should itself be a restricted key with only Checkout Session
    # write. Unset = no switch away from Stripe, and no card country.
    stripe_readonly_key: SecretStr | None = None
    # A5 / migration 0099 (app.ledger.settlement_sync, its own unit and role hyperchat_settle): settlement credentials,
    # used for reads only. Unset (default) = the sync refuses to run and contacts no provider. The Stripe key must be a
    # restricted key (rk_) with read access to payouts and balance transactions only. A Razorpay key CANNOT be scoped
    # read-only: the client only sends GETs, but the key itself could write, so it is a dedicated key stored only in
    # the sync unit's environment file (owner input).
    settlement_sync_razorpay_key_id: SecretStr | None = None
    settlement_sync_razorpay_key_secret: SecretStr | None = None
    settlement_sync_stripe_key: SecretStr | None = None
    settlement_sync_interval_hours: int = Field(default=6, ge=1, le=168)
    settlement_sync_lookback_days: int = Field(default=7, ge=1, le=90)  # the first sync's window (no watermark yet)
    # OD-S01-3 (a): the pepper of the routing record's IP hash (HMAC-SHA256); unset = no IP hash is stored
    routing_ip_pepper: SecretStr | None = None

    @model_validator(mode="after")
    def _refuse_stripe_keys_of_the_wrong_mode(self) -> "Settings":
        """As Razorpay's: live keys only in production, test keys never there; a fixed country never in production
        (it would route every donor, Indian ones included, as that country). Variable names only, never values."""
        from app.payments.stripe import key_mode
        key = _secret_value(self.stripe_secret_key)
        expected = "live" if self.app_env == "production" else "test"
        if key and key_mode(key) != expected:
            raise ValueError(f"Refusing to start: HYPERCHAT_STRIPE_SECRET_KEY must be a {expected}-mode Stripe "
                             "secret or restricted key here")
        if self.payment_static_country and self.app_env == "production":
            raise ValueError("Refusing to start: HYPERCHAT_PAYMENT_STATIC_COUNTRY is for DEV and test only")
        if self.payment_static_country and self.cloudflare_trust_enabled:
            raise ValueError("Refusing to start: set HYPERCHAT_PAYMENT_STATIC_COUNTRY or "
                             "HYPERCHAT_CLOUDFLARE_TRUST_ENABLED, not both")
        readonly = _secret_value(self.stripe_readonly_key)
        if readonly and (not readonly.startswith("rk_") or key_mode(readonly) != expected):
            raise ValueError(f"Refusing to start: HYPERCHAT_STRIPE_READONLY_KEY must be a {expected}-mode Stripe "
                             "restricted key (rk_) here")
        from app.payments.stripe import TWO_DECIMAL
        for currency, minimum in self.stripe_currency_minimums.items():
            if currency == "INR":
                raise ValueError("Refusing to start: HYPERCHAT_STRIPE_CURRENCY_MINIMUMS lists INR (OD-F1: INR stays "
                                 "on Razorpay)")
            if currency not in TWO_DECIMAL or not minimum > 0:
                raise ValueError("Refusing to start: HYPERCHAT_STRIPE_CURRENCY_MINIMUMS needs supported currencies "
                                 "with positive minimums")
        pepper = _secret_value(self.routing_ip_pepper)
        if pepper and len(pepper) < 32:
            raise ValueError("Refusing to start: HYPERCHAT_ROUTING_IP_PEPPER needs at least 32 characters")
        sync = _secret_value(self.settlement_sync_stripe_key)
        if sync and (not sync.startswith("rk_") or key_mode(sync) != expected):
            raise ValueError(f"Refusing to start: HYPERCHAT_SETTLEMENT_SYNC_STRIPE_KEY must be a {expected}-mode "
                             "Stripe restricted key (rk_) here, never a secret key")
        rzp = _secret_value(self.settlement_sync_razorpay_key_id)
        if rzp and not rzp.startswith("rzp_live_" if expected == "live" else "rzp_test_"):
            raise ValueError(f"Refusing to start: HYPERCHAT_SETTLEMENT_SYNC_RAZORPAY_KEY_ID must be a {expected}-mode "
                             "Razorpay key here")
        return self

    # ── Didit identity verification (KYC PR3, app.kyc). Creator OWNERS verify their identity; starting one is
    #    unavailable (503) until the API key and workflow id are set. The webhook secret is NOT here: it lives only in
    #    the database (public.kyc_provider_config, unreadable by the API's role), which verifies every webhook itself.
    #    DEV uses a Didit SANDBOX application, production a LIVE one (refused otherwise, below), so a sandbox result
    #    can never count in production.
    didit_api_key: SecretStr | None = None
    didit_workflow_id: str | None = None   # not secret; must equal the workflow in kyc_provider_config
    didit_environment: Literal["sandbox", "live"] | None = None
    didit_api_base: str = "https://verification.didit.me"
    # Migration 0040 (several Didit accounts): the API keys of the accounts other than 'primary', a JSON object
    # {"<account id>": "<api key>"} (ids as in public.kyc_provider_accounts). Their workflows and webhook secrets live
    # in the database; an account without a key here answers 503 to the users pinned to it.
    didit_extra_api_keys: SecretStr | None = None
    # KYC PR4 restore witness (app.kyc.witness): an append-only file OUTSIDE PostgreSQL holding the highest KYC
    # enforcement generation / state seen. Unset: only the untouched pre-rollout database is accepted.
    kyc_witness_path: str | None = None
    # Migration 0082 (OD-P9), DISABLED unless both are set AND the database policy is enabled by the owner: a
    # root-only credential file holding the PAN identity HMAC key (never in the database or the repository) and its
    # label. A new key makes older fingerprints stop matching (the verdict becomes 'unavailable').
    pan_identity_key_file: str | None = None
    pan_identity_key_id: str | None = None

    @property
    def didit_configured(self) -> bool:
        return bool(_secret_value(self.didit_api_key) and _uuid(self.didit_workflow_id) and self.didit_environment)

    def didit_api_keys(self) -> dict[str, str]:
        """{account id: API key}: 'primary' from HYPERCHAT_DIDIT_API_KEY, the others from HYPERCHAT_DIDIT_EXTRA_API_KEYS."""
        keys = dict(_didit_extra_keys(self.didit_extra_api_keys))
        if _secret_value(self.didit_api_key):
            keys["primary"] = _secret_value(self.didit_api_key)
        return keys

    @model_validator(mode="after")
    def _refuse_the_wrong_didit_environment(self) -> "Settings":
        expected = "live" if self.app_env == "production" else "sandbox"
        if self.didit_environment is not None and self.didit_environment != expected:
            raise ValueError(f"Refusing to start: HYPERCHAT_DIDIT_ENVIRONMENT must be {expected!r} here")
        if self.didit_workflow_id and not _uuid(self.didit_workflow_id):
            raise ValueError("Refusing to start: HYPERCHAT_DIDIT_WORKFLOW_ID must be a UUID")
        if _https_url(self.didit_api_base, allow_path=False) != self.didit_api_base.rstrip("/"):
            raise ValueError("Refusing to start: HYPERCHAT_DIDIT_API_BASE must be an https origin")
        _didit_extra_keys(self.didit_extra_api_keys)  # refuses a malformed value at start
        return self

    # ── Background jobs and audio (Phase 8: app.jobs, app.audio). Paid providers are only ever called by
    #    the worker, and only when HYPERCHAT_AUDIO_PROVIDERS_ENABLED=true AND the provider's key is set;
    #    otherwise every donation gets the silent fallback and transcription answers 503. ─────────
    audio_providers_enabled: bool = False
    minimax_api_key: SecretStr | None = None
    elevenlabs_api_key: SecretStr | None = None
    sarvam_api_key: SecretStr | None = None
    # HMAC key pseudonymising supporter names in tts_moderation_audit. Without it moderation fails closed
    # (no provider call: silent audio).
    tts_moderation_hash_key: SecretStr | None = None
    minimax_default_voice_id: str = "moss_audio_3e9334b7-e32a-11f0-ba34-ee3bcee0a7c9"  # legacy default voice
    worker_concurrency: int = 2

    # ── Realtime (Phase 9: app.realtime). Events are always written to public.realtime_outbox with the change
    #    that caused them; the worker publishes them to Pusher only when HYPERCHAT_REALTIME_ENABLED=true and the
    #    creator's Pusher group (streamers.pusher_group) is configured (unconfigured groups use group 1).
    #    Otherwise events are marked 'skipped' and the channel-auth/config endpoints answer 503. ──────────
    realtime_enabled: bool = False
    realtime_publish_rate: float = 50.0  # Pusher messages per second per worker process
    pusher_app_id_1: str | None = None
    pusher_key_1: str | None = None
    pusher_secret_1: SecretStr | None = None
    pusher_cluster_1: str | None = None
    pusher_app_id_2: str | None = None
    pusher_key_2: str | None = None
    pusher_secret_2: SecretStr | None = None
    pusher_cluster_2: str | None = None
    pusher_app_id_3: str | None = None
    pusher_key_3: str | None = None
    pusher_secret_3: SecretStr | None = None
    pusher_cluster_3: str | None = None
    pusher_app_id_4: str | None = None
    pusher_key_4: str | None = None
    pusher_secret_4: SecretStr | None = None
    pusher_cluster_4: str | None = None

    # Phase 10 (P10-D13): creators whose "!vaani" donations play the celebration instead of an alert (comma-separated
    # slugs; legacy: ankit and captain_vaani). Empty = nobody.
    vaani_creators: str = "ankit,captain_vaani"

    # PAY-15 (D17, stage 6a-4): evidence-based refund / dispute accounting. OFF by default. Evaluation runs only when
    # this is true AND the database state is 'active' (read inside each evaluation transaction); with it true the API
    # refuses to start unless the database carries migration 0035 (app/payments/switch.py).
    payment_accounting_enabled: bool = False
    # W4 B (OD-3 (a), migration 0084): a processed refund at or above this INR amount (in paise, pro rata of the
    # donation's amount_inr) alerts as an error, below it as info; a full refund is always an error. app.paymonitor.
    payment_refund_alert_inr_paise: int = Field(500_000, ge=0, le=10**12)
    # Payment authenticity P3 (migration 0052): also check each webhook with the database's signer and integrity
    # parser and alert on any difference (app/payments/shadow.py). OFF by default; switch it on only after the
    # owner has provisioned the webhook secret (etl.razorpay_webhook_secret). The answer is always today's.
    payment_db_shadow_enabled: bool = False

    @property
    def vaani_slugs(self) -> frozenset[str]:
        return frozenset(s.strip().lower() for s in self.vaani_creators.split(",") if s.strip())

    # ── Moderation bots (Phase 11: app.bots). OFF by default. Outside production, messages go ONLY to the recipient
    #    ids in HYPERCHAT_BOT_RECIPIENT_ALLOWLIST (Telegram chat ids, Discord user / channel ids): the DEV database
    #    holds real moderators' ids. DEV uses its own test bots: never the legacy production bot or application. ──
    bots_enabled: bool = False
    telegram_bot_token: SecretStr | None = None
    telegram_webhook_secret: SecretStr | None = None  # X-Telegram-Bot-Api-Secret-Token (setWebhook secret_token)
    discord_bot_token: SecretStr | None = None
    discord_public_key: str | None = None  # the application's Ed25519 public key (hex)
    discord_application_id: str | None = None
    bot_recipient_allowlist: str = ""
    # Outside production the bots also act ONLY for these creator slugs (notifications, commands, button presses):
    # an allow-listed tester is often a moderator of real DEV creators too, and /pending would hand them live buttons.
    bot_creator_allowlist: str = ""

    @property
    def bot_recipients(self) -> frozenset[str] | None:
        """None = no restriction (production only); otherwise the allow-listed recipient ids (possibly empty)."""
        if self.app_env == "production":
            return None
        return frozenset(i.strip() for i in self.bot_recipient_allowlist.split(",") if i.strip())

    @property
    def bot_creators(self) -> frozenset[str] | None:
        """None = no restriction (production only); otherwise the allow-listed creator slugs (possibly empty)."""
        if self.app_env == "production":
            return None
        return frozenset(s.strip().lower() for s in self.bot_creator_allowlist.split(",") if s.strip())

    # Operator failure alerts (docs/alerting.md): the Discord channel that receives them, posted with the bot token
    # above. Unset (default) = alerts are only recorded in system_alerts; nothing is sent.
    alert_discord_channel_id: str | None = None
    # Set: app.alert_delivery refuses to start (wrong_bot) unless its token is this bot's (Discord GET /users/@me).
    alert_discord_bot_id: str | None = None
    alert_poll_seconds: float = Field(30.0, ge=5, le=3600)  # the worker's alert loop interval (and retry backoff base)

    # G7 (PDP v2.0 section 5.6): the worker asks the Next.js app to revalidate a creator's page when its data changes
    # (app.public.revalidate, docs/frontend-revalidation.md). Off unless both are set. The URL is the frontend's
    # revalidate route (https, or http on localhost for development); the secret (32+ characters) is shared with the
    # frontend only and never logged.
    frontend_revalidate_url: str = ""
    frontend_revalidate_secret: SecretStr | None = None
    frontend_revalidate_poll_seconds: float = Field(10.0, ge=1, le=300)

    @field_validator("frontend_revalidate_url")
    @classmethod
    def _revalidate_url(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return ""
        parts = urlsplit(value)
        local = parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")
        if not (parts.scheme == "https" or local) or not parts.hostname or parts.username or parts.password                 or parts.query or parts.fragment:
            raise ValueError("HYPERCHAT_FRONTEND_REVALIDATE_URL must be an https URL (http only on localhost), "
                             "without credentials, query or fragment")
        return value

    @field_validator("frontend_revalidate_secret")
    @classmethod
    def _revalidate_secret(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and value.get_secret_value().strip() and len(value.get_secret_value().strip()) < 32:
            raise ValueError("HYPERCHAT_FRONTEND_REVALIDATE_SECRET must be at least 32 characters")
        return value

    @property
    def frontend_revalidate_configured(self) -> bool:
        return bool(self.frontend_revalidate_url and _secret_value(self.frontend_revalidate_secret))

    @field_validator("alert_discord_channel_id", "alert_discord_bot_id")
    @classmethod
    def _alert_channel(cls, value: str | None, info) -> str | None:
        value = (value or "").strip()
        if value and not re.fullmatch(r"[0-9]{15,21}", value):
            raise ValueError(f"HYPERCHAT_{info.field_name.upper()} must be a Discord id (15-21 digits)")
        return value or None

    @property
    def telegram_configured(self) -> bool:
        return bool(_secret_value(self.telegram_bot_token) and _secret_value(self.telegram_webhook_secret))

    @property
    def discord_configured(self) -> bool:
        key = (self.discord_public_key or "").strip()
        return bool(_secret_value(self.discord_bot_token) and re.fullmatch(r"[0-9a-fA-F]{64}", key))

    @field_validator("public_contact_name")
    @classmethod
    def _contact_name(cls, value: str) -> str:
        value = value.strip()
        if len(value) > 80 or any(unicodedata.category(c).startswith("C") for c in value):
            raise ValueError("HYPERCHAT_PUBLIC_CONTACT_NAME: at most 80 characters, no control characters")
        return value

    @field_validator("public_contact_email")
    @classmethod
    def _contact_email(cls, value: str) -> str:
        value = value.strip().lower()
        if value and (len(value) > 254 or not _CONTACT_EMAIL.match(value)):
            raise ValueError("HYPERCHAT_PUBLIC_CONTACT_EMAIL is not a valid email address")
        return value

    @field_validator("public_contact_phones")
    @classmethod
    def _contact_phones(cls, value: str) -> str:
        phones = [" ".join(p.split()) for p in value.split(",") if p.strip()]
        for phone in phones:
            if not (_PHONE.match(phone) and 6 <= sum(c.isdigit() for c in phone) <= 15):
                raise ValueError("HYPERCHAT_PUBLIC_CONTACT_PHONES: comma-separated numbers of 6-15 digits "
                                 "(+, spaces, parentheses and hyphens allowed)")
        if len(phones) > MAX_CONTACT_PHONES:
            raise ValueError(f"HYPERCHAT_PUBLIC_CONTACT_PHONES: at most {MAX_CONTACT_PHONES} numbers")
        return ",".join(phones)

    @field_validator("public_discord_url")
    @classmethod
    def _discord_url(cls, value: str) -> str:
        value = value.strip()
        url = _https_url(value, allow_path=True) if value else ""
        if value and not (url and _DISCORD_INVITE.match(url)):
            raise ValueError("HYPERCHAT_PUBLIC_DISCORD_URL must be https://discord.gg/<code> or "
                             "https://discord.com/invite/<code> (no query, fragment or credentials)")
        return url

    @field_validator("realtime_publish_rate")
    @classmethod
    def _publish_rate_range(cls, value: float) -> float:
        if not 1 <= value <= 1000:
            raise ValueError("HYPERCHAT_REALTIME_PUBLISH_RATE must be between 1 and 1000")
        return value

    def pusher_group(self, group: int) -> tuple[str, str, str, str] | None:
        """(app id, key, secret, cluster) of a configured and valid Pusher group 1..4, else None. Never log it."""
        if group not in PUSHER_GROUPS:
            return None
        app_id = (getattr(self, f"pusher_app_id_{group}") or "").strip()
        key = (getattr(self, f"pusher_key_{group}") or "").strip()
        secret = _secret_value(getattr(self, f"pusher_secret_{group}"))
        cluster = (getattr(self, f"pusher_cluster_{group}") or "").strip()
        if not (_PUSHER_APP_ID.match(app_id) and _PUSHER_KEY.match(key) and secret and _PUSHER_CLUSTER.match(cluster)):
            return None
        return app_id, key, secret, cluster

    def pusher_config_problems(self) -> list[str]:
        """Names (never values) of the partly set or invalid Pusher groups' variables."""
        problems = []
        for g in PUSHER_GROUPS:
            names = (f"app_id_{g}", f"key_{g}", f"secret_{g}", f"cluster_{g}")
            values = [getattr(self, f"pusher_{n}") for n in names]
            if any(v is not None and (_secret_value(v) if isinstance(v, SecretStr) else v.strip()) for v in values) \
                    and self.pusher_group(g) is None:
                problems.append(f"HYPERCHAT_PUSHER_*_{g}")
        return problems

    @property
    def pusher_groups_configured(self) -> list[int]:
        return [g for g in PUSHER_GROUPS if self.pusher_group(g) is not None]

    @field_validator("worker_concurrency")
    @classmethod
    def _worker_concurrency_range(cls, value: int) -> int:
        if not 1 <= value <= 16:
            raise ValueError("HYPERCHAT_WORKER_CONCURRENCY must be between 1 and 16")
        return value

    def provider_key(self, name: str) -> str:
        """The API key of 'minimax', 'elevenlabs' or 'sarvam' ("" when unset). Never log it."""
        return _secret_value({"minimax": self.minimax_api_key, "elevenlabs": self.elevenlabs_api_key,
                              "sarvam": self.sarvam_api_key}[name])

    def audio_provider_names(self) -> list[str]:
        """Providers the worker may call (names only, for logs)."""
        if not self.audio_providers_enabled:
            return []
        return [n for n in ("minimax", "elevenlabs", "sarvam") if self.provider_key(n)]

    @property
    def google_enabled(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret and self.google_redirect_uri)

    @property
    def obs_link_google_confirm_ready(self) -> bool:
        return bool(self.obs_link_google_confirm_enabled and self.google_enabled and self.obs_link_google_redirect_uri)

    @field_validator("r2_bucket", "r2_public_base_url", "r2_endpoint", "invoice_store_bucket", mode="before")
    @classmethod
    def _blank_is_unset(cls, value):
        if isinstance(value, str):
            value = value.strip()
            return value or None  # an empty line in the env file means "not set"
        return value

    @property
    def r2_endpoint_url(self) -> str | None:
        """S3 API endpoint (explicit, or derived from the account id); None when invalid or unset."""
        if self.r2_endpoint:
            return _https_url(self.r2_endpoint, allow_path=False)
        account = _secret_value(self.r2_account_id)
        return f"https://{account}.r2.cloudflarestorage.com" if account and _R2_ACCOUNT.match(account) else None

    @property
    def r2_public_base(self) -> str | None:
        """Public read base for object URLs, without trailing slash; None when invalid or unset."""
        return _https_url(self.r2_public_base_url, allow_path=True) if self.r2_public_base_url else None

    @property
    def r2_signing_configured(self) -> bool:
        read = _secret_value(self.r2_read_access_key_id)
        return bool(read and _secret_value(self.r2_read_secret_access_key)
                    and read != _secret_value(self.r2_access_key_id))  # never the write credential

    def r2_config_problems(self) -> list[str]:
        """Names (never values) of the R2 variables that are missing or invalid."""
        problems = []
        if not self.r2_endpoint_url:
            problems.append("HYPERCHAT_R2_ENDPOINT" if self.r2_endpoint else "HYPERCHAT_R2_ACCOUNT_ID")
        if not _secret_value(self.r2_access_key_id):
            problems.append("HYPERCHAT_R2_ACCESS_KEY_ID")
        if not _secret_value(self.r2_secret_access_key):
            problems.append("HYPERCHAT_R2_SECRET_ACCESS_KEY")
        if not (self.r2_bucket and _R2_BUCKET.match(self.r2_bucket)):
            problems.append("HYPERCHAT_R2_BUCKET")
        if not self.r2_public_base:
            problems.append("HYPERCHAT_R2_PUBLIC_BASE_URL")
        return problems

    @property
    def r2_configured(self) -> bool:
        return not self.r2_config_problems()

    def invoice_store_config_problems(self) -> list[str]:
        """Names (never values) of the private invoice store variables that are missing or invalid."""
        problems = []
        if not self.r2_endpoint_url:
            problems.append("HYPERCHAT_R2_ENDPOINT" if self.r2_endpoint else "HYPERCHAT_R2_ACCOUNT_ID")
        if not _secret_value(self.invoice_store_access_key_id):
            problems.append("HYPERCHAT_INVOICE_STORE_ACCESS_KEY_ID")
        if not _secret_value(self.invoice_store_secret_access_key):
            problems.append("HYPERCHAT_INVOICE_STORE_SECRET_ACCESS_KEY")
        if not (self.invoice_store_bucket and _R2_BUCKET.match(self.invoice_store_bucket)
                and self.invoice_store_bucket != self.r2_bucket):  # never the public media bucket
            problems.append("HYPERCHAT_INVOICE_STORE_BUCKET")
        return problems

    @property
    def invoice_store_configured(self) -> bool:
        return not self.invoice_store_config_problems()

    @property
    def upload_grants_configured(self) -> bool:
        return bool(_secret_value(self.upload_grant_secret))

    def razorpay_credentials(self, account: str) -> tuple[str, str, str]:
        """(key id, key secret, webhook secret) of an account in RAZORPAY_ACCOUNTS; "" for unset values."""
        if account not in RAZORPAY_ACCOUNTS:
            raise ValueError("unknown Razorpay account")
        return (_secret_value(getattr(self, f"razorpay_{account}_key_id")),
                _secret_value(getattr(self, f"razorpay_{account}_key_secret")),
                _secret_value(getattr(self, f"razorpay_{account}_webhook_secret")))

    @model_validator(mode="after")
    def _refuse_razorpay_keys_of_the_wrong_mode(self) -> "Settings":
        """Live keys only in production, test keys never in production (D6). Variable names only, never values."""
        production = self.app_env == "production"
        wrong = "rzp_test_" if production else "rzp_live_"
        found = [f"HYPERCHAT_RAZORPAY_{a.upper()}_KEY_ID" for a in RAZORPAY_ACCOUNTS
                 if self.razorpay_credentials(a)[0].startswith(wrong)]
        if found and production:
            raise ValueError(f"Refusing to start: test Razorpay keys in production: {found}")
        if found:
            raise ValueError(f"Refusing to start: live Razorpay keys outside production: {found}")
        return self

    @property
    def email_categories(self) -> tuple[str, ...]:
        """The activated email categories, as listed (names checked at startup)."""
        return tuple(dict.fromkeys(c.strip().lower() for c in self.email_active_categories.split(",") if c.strip()))

    @property
    def email_allowed_recipients(self) -> frozenset[str] | None:
        """None in production (no restriction); elsewhere the normalized allowlist (empty: nothing may be sent)."""
        if self.app_env == "production":
            return None
        return frozenset(e.strip().lower() for e in self.email_recipient_allowlist.split(",") if e.strip())

    @model_validator(mode="after")
    def _validate_email_recipient_allowlist(self) -> "Settings":
        """Entry positions only in the refusal, never addresses."""
        raw = self.email_recipient_allowlist.strip()
        if not raw:
            return self
        if self.app_env == "production":
            raise ValueError("Refusing to start: HYPERCHAT_EMAIL_RECIPIENT_ALLOWLIST is for DEV and test only "
                             "(it must be empty in production)")
        bad = [i for i, entry in enumerate(raw.split(","), 1) if not EMAIL_ADDRESS.fullmatch(entry.strip())]
        if bad:
            raise ValueError(f"Refusing to start: HYPERCHAT_EMAIL_RECIPIENT_ALLOWLIST entries {bad} are not plain "
                             "email addresses (comma-separated, no names, wildcards or empty entries)")
        return self

    def email_category(self, category: str) -> tuple[str, str, str]:
        """(from, Resend key, verified domain) of a category in EMAIL_DEV_DOMAINS; "" for unset values."""
        if category not in EMAIL_DEV_DOMAINS:
            raise ValueError("unknown email category")
        return (getattr(self, f"email_{category}_from").strip(),
                _secret_value(getattr(self, f"email_{category}_resend_api_key")),
                getattr(self, f"email_{category}_verified_domain").strip().lower())

    @model_validator(mode="after")
    def _validate_email_categories(self) -> "Settings":
        """Every activated category needs its own key and a sender on its own, operator-verified domain: the category's
        DEV domain, or in production the configured one, never a DEV domain. Variable names only in the refusal, never
        values."""
        active = self.email_categories
        unknown = [c for c in active if c not in EMAIL_DEV_DOMAINS]
        if unknown:
            raise ValueError(f"Refusing to start: unknown HYPERCHAT_EMAIL_ACTIVE_CATEGORIES entries: {unknown}")
        keys: dict[str, str] = {}
        for category in active:
            sender, key, verified = self.email_category(category)
            name, domain = f"HYPERCHAT_EMAIL_{category.upper()}", EMAIL_DEV_DOMAINS[category]
            shown = domain
            if self.app_env == "production":
                if not _EMAIL_DOMAIN.fullmatch(verified):
                    raise ValueError(f"Refusing to start: {name}_VERIFIED_DOMAIN is missing or not a domain name (the "
                                     "approved production sending domain, verified in Resend)")
                if any(verified == zone or verified.endswith(f".{zone}") for zone in _EMAIL_DEV_ZONES):
                    raise ValueError(f"Refusing to start: {name}_VERIFIED_DOMAIN is a DEV domain (production)")
                domain, shown = verified, f"{name}_VERIFIED_DOMAIN"
            address = parseaddr(sender)[1].strip().lower()
            if verified != domain:
                raise ValueError(f"Refusing to start: {name}_VERIFIED_DOMAIN must be {domain} (verified in Resend)")
            if address.rpartition("@")[2] != domain or not address.partition("@")[0]:
                raise ValueError(f"Refusing to start: {name}_FROM must be an address on {shown}")
            if not key.startswith("re_"):
                raise ValueError(f"Refusing to start: {name}_RESEND_API_KEY is missing or not a Resend key")
            if key in keys:
                raise ValueError(f"Refusing to start: {name}_RESEND_API_KEY is the same key as "
                                 f"HYPERCHAT_EMAIL_{keys[key].upper()}_RESEND_API_KEY (one key per category)")
            keys[key] = category
        return self

    @model_validator(mode="after")
    def _refuse_test_data_in_production(self) -> "Settings":
        label = self.db_label.upper()
        if self.app_env == "production" and ("TEST" in label or "DEV" in label):
            raise ValueError("Refusing to start: production environment pointed at a TEST/DEV database.")
        return self

    @model_validator(mode="after")
    def _refuse_invite_links_in_production(self) -> "Settings":
        # Security audit F6: the accept URL would let the inviting admin set the password of any password-less
        # (e.g. migrated) account without access to its mailbox. A development convenience only.
        if self.app_env == "production" and self.auth_return_invite_links:
            raise ValueError("Refusing to start: HYPERCHAT_AUTH_RETURN_INVITE_LINKS is not allowed in production.")
        return self

    @model_validator(mode="after")
    def _validate_browser_origins(self) -> "Settings":
        try:
            origins = (self.browser_origins | self.admin_tier | self.session_tier | self.donor_tier
                       | self.overlay_tier | self.google_redirect_tier
                       | {_url_origin(u) for u in (self.public_link_url, self.auth_link_url, self.dashboard_link_url)})
        except OriginError as exc:
            raise ValueError(str(exc)) from None
        try:
            agency = self.agency_tier
        except OriginError as exc:
            raise ValueError(str(exc)) from None
        shared = agency & (self.browser_origins | self.admin_tier | self.session_tier | self.donor_tier
                           | self.overlay_tier)
        if shared:  # the agency portal's origin is its own (CR-11): never trusted for anything else
            raise ValueError(f"Refusing to start: HYPERCHAT_AGENCY_ORIGINS overlaps another origin tier: {sorted(shared)}")
        if agency and (self.agency_session_cookie_name == self.session_cookie_name
                       or not self.agency_session_cookie_name.startswith("__Host-")):
            raise ValueError("Refusing to start: HYPERCHAT_AGENCY_SESSION_COOKIE_NAME must be its own __Host- cookie")
        origins = origins | agency
        if self.app_env == "production":
            dev = sorted(o for o in origins if is_development_origin(o))
            if dev:
                raise ValueError(f"Refusing to start: development origins in production: {dev}")
            if self.session_cookie_samesite == "none":
                raise ValueError("Refusing to start: SameSite=None is not allowed in production.")
        return self

    @property
    def browser_origins(self) -> frozenset[str]:
        """Every origin trusted for credentialed browser requests (frontend + HYPERCHAT_ALLOWED_ORIGINS)."""
        return frozenset((_url_origin(self.frontend_url), *parse_origins(self.allowed_origins)))

    def _tier(self, value: str) -> frozenset[str]:
        # An explicitly set tier is exactly its list: never widened by the frontend origin.
        return frozenset(parse_origins(value)) if value.strip() else self.browser_origins

    @property
    def admin_tier(self) -> frozenset[str]:
        return self._tier(self.admin_origins)

    @property
    def admin_tier_enforced(self) -> bool:
        """Only an explicit HYPERCHAT_ADMIN_ORIGINS turns on the read-side rule (an admin session answers only to an
        admin-tier Origin), so a deploy without it behaves exactly as before the tiers existed."""
        return bool(self.admin_origins.strip())

    @property
    def session_tier(self) -> frozenset[str]:
        return self._tier(self.session_origins)

    @property
    def donor_tier(self) -> frozenset[str]:
        return self._tier(self.donor_origins)

    @property
    def overlay_tier(self) -> frozenset[str]:
        return self._tier(self.overlay_origins)

    @property
    def agency_tier(self) -> frozenset[str]:
        """The agency portal's origins; empty (the portal off) when unset, never widened to the frontend origin."""
        return frozenset(parse_origins(self.agency_origins))

    @property
    def agency_link_url(self) -> str:
        """The first configured agency origin (the portal's links), or "" when unset."""
        origins = parse_origins(self.agency_origins)
        return origins[0] if origins else ""

    @property
    def public_link_url(self) -> str:
        return (self.public_url.strip() or self.frontend_url).rstrip("/")

    @property
    def auth_link_url(self) -> str:
        return (self.auth_url.strip() or self.frontend_url).rstrip("/")

    @property
    def dashboard_link_url(self) -> str:
        return (self.dashboard_url.strip() or self.frontend_url).rstrip("/")

    @property
    def google_redirect_tier(self) -> frozenset[str]:
        if self.google_redirect_origins.strip():
            return frozenset(parse_origins(self.google_redirect_origins))
        return frozenset({_url_origin(self.dashboard_link_url)})

    @property
    def release(self) -> str:
        try:
            return _RELEASE_FILE.read_text().strip() or "unknown"
        except OSError:
            return "dev"

    def db_conninfo(self, *, role: str | None = None) -> str:
        """libpq connection string for the runtime role, or role="lifecycle" / "auth". Contains the password if one
        is configured: never log it."""
        user, password = {None: (self.db_user, self.db_password),
                          "lifecycle": (self.db_lifecycle_user, self.db_lifecycle_password),
                          "auth": (self.db_auth_user, self.db_auth_password)}[role]
        params = {
            "host": self.db_host,
            "port": self.db_port,
            "dbname": self.db_name,
            "user": user,
            "connect_timeout": self.db_connect_timeout,
            "application_name": f"hyperchat-api-{role}" if role else "hyperchat-api",
        }
        if password is not None:
            params["password"] = password.get_secret_value()
        return make_conninfo(**params)


def _url_origin(url: str) -> str:
    parts = urlsplit(url.strip())
    return normalize_origin(f"{parts.scheme}://{parts.netloc}")


@lru_cache
def get_settings() -> Settings:
    return Settings()
