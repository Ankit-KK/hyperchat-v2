import logging
import time
import uuid
from contextlib import asynccontextmanager

import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.admin.applications import ApplicationRepository, ApplicationService
from app.admin.repository import AdminRepository
from app.admin.service import AdminService
from app.auth.repository import AuthRepository
from app.auth.service import AuthError, AuthService
from app.authz.repository import AuthzRepository
from app.core.body_limit import BodyLimit
from app.core.config import get_settings
from app.core.errors import install_api_error_handler
from app.core.logging import configure_logging
from app.core.proxy import UnixSocketProxyHeaders
from app.dashboard.repository import DashboardRepository
from app.dashboard.service import DashboardService
from app.db.pool import Database, single_connection_factory
from app.public.repository import PublicRepository
from app.public.service import PublicService
from app.partners.repository import PartnerRepository
from app.agency.applications import AgencyApplicationRepository, AgencyApplicationService
from app.agency.auth import AgencyAuthRepository, AgencyAuthService
from app.public.signups import SignupRepository
from app.audio.repository import AudioRepository
from app.audio.transcriptions import TranscriptionService
from app.jobs.queue import JobQueue
from app.kyc.enforcement import EnforcementRepository, EnforcementService
from app.alerts import Alerts
from app.launch_gate import launch_readiness
from app.kyc.service import KycRepository, KycService
from app.kyc.witness import KycWitness
from app.payments.accounts import AccountHealth, PaymentAccounts
from app.payments.payouts_routes import admin_payouts_router
from app.payments.razorpay import RazorpayClient
from app.payments.repository import PaymentRepository
from app.payments.service import PaymentService
from app.payments.stripe import CloudflareCountry, StaticCountry, StripeClient
from app.payments.switch import PreconditionError, require_hardening
from app.bots.clients import TelegramClient
from app.bots.discord import DiscordBot
from app.bots.repository import BotRepository
from app.bots.telegram import TelegramBot
from app.obs.queue import AudioQueue
from app.obs.service import ObsService
from app.obs.tokens import TokenRepository
from app.legal.access import LegalRepository
from app.realtime.auth import RealtimeService
from app.realtime.payloads import RealtimeRepository
from app.realtime.pusher import PusherApps
from app.routers import (
    admin,
    agency,
    agency_invitations,
    agency_invoices,
    agency_portal,
    agency_profile,
    agency_termination,
    agency_agreements,
    agency_roster,
    admin_ledger,
    admin_reads,
    auth,
    bots,
    creator_images,
    dashboard,
    health,
    ledger_fee_rates,
    ledger_settlement_sync,
    ledger_settlements,
    kyc,
    mfa,
    obs,
    partners,
    payments,
    public,
    realtime,
    signups,
    soundboard,
    streamers,
    transcriptions,
    uploads,
)
from app.security.audit import security_event
from app.security.cors import CorsMiddleware
from app.security.dependencies import SecurityStores, install_security_error_handler
from app.security.no_store import NoStore
from app.security.pg_stores import PostgresNonceStore, PostgresObsTokenStore, PostgresPartnerKeyStore
from app.security.request_limits import RequestLimits
from app.soundboard.library import HypersoundLibrary
from app.stepup.client import StepupClient
from app.stepup.grants import StepUpError
from app.stepup.service import MfaService
from app.soundboard.repository import SoundboardRepository
from app.soundboard.service import SoundboardService
from app.soundboard.playback import PlaybackRepository, PlaybackService
from app.storage.r2 import build_invoice_store, build_object_store
from app.uploads.service import PublicCreators, UploadLimits, UploadService

log = logging.getLogger("hyperchat.api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    log.info(
        "starting hyperchat-api",
        extra={"release": settings.release, "environment": settings.app_env, "db_label": settings.db_label},
    )
    if settings.app_env != "production":
        log.warning("non-production database", extra={"db_label": settings.db_label})
    if settings.db_enabled and not settings.db_auth_user:  # 0024, Q-16; before the pool opens, or shutdown hangs
        raise PreconditionError("Refusing to start: HYPERCHAT_DB_AUTH_USER is not set (nobody could sign in)")
    app.state.db = Database(settings, split=True)
    # From here on a failed startup check runs the same cleanup as a shutdown: the pools are closed and the
    # error propagates, so the process exits instead of hanging on the pool's open tasks.
    try:
        await app.state.db.open()
        if settings.payment_accounting_enabled:  # PAY-15 6a-4: accounting on needs 0035's hardening in this database
            if not app.state.db.enabled:
                raise PreconditionError("Refusing to start: HYPERCHAT_PAYMENT_ACCOUNTING_ENABLED is true without a database")
            await require_hardening(app.state.db.connection)
        store = build_object_store(settings)  # None until every R2 variable is set and valid
        app.state.invoice_store = build_invoice_store(settings)  # the private agency invoice store (0074) or None: 503
        app.state.hypersounds = HypersoundLibrary(store, settings.upload_grant_secret)
        payment_accounts = PaymentAccounts.from_settings(settings)
        if app.state.db.enabled:
            # Sign-in and the agency portal wait for a connection of their own small pools as hyperchat_auth, so neither
            # can use up the role's connection limit for the other. HYPERCHAT_DB_AUTH_USER is set (checked above).
            auth_db = await app.state.db.role_pool("auth", "auth", settings.db_pool_auth)
            agency_db = (await app.state.db.role_pool("agency", "auth", settings.db_pool_agency)
                         if settings.agency_tier else None)
            app.state.auth = AuthService.from_settings(settings, AuthRepository(
                app.state.db.connection, auth_db, touch_seconds=settings.session_touch_seconds,
                refusal_seconds=settings.rate_limit_memory_seconds))
            app.state.authz = AuthzRepository(app.state.db.connection)
            lifecycle = single_connection_factory(settings.db_conninfo(role="lifecycle")) \
                if settings.db_lifecycle_user else None  # KYC PR4: creator status transitions only
            app.state.admin = AdminService(AdminRepository(app.state.db.connection, lifecycle, auth_db),
                                           payment_accounts=frozenset(payment_accounts.summary()["payments"]),
                                           pusher_groups=tuple(settings.pusher_groups_configured))
            app.state.admin.alerts = Alerts(app.state.db.connection)  # authority_changed: off-host restore record
            app.state.kyc = KycService.from_settings(KycRepository(app.state.db.connection), settings,
                                                     limiter=app.state.auth.repo,  # 503 until Didit is configured
                                                     alerts=Alerts(app.state.db.connection))
            app.state.applications = ApplicationService(
                ApplicationRepository(app.state.db.connection, lifecycle, auth_db),
                admin=app.state.admin, auth=app.state.auth)
            conn = app.state.db.connection
            witness = KycWitness(settings.kyc_witness_path)  # KYC PR4: restore detection outside PostgreSQL
            app.state.kyc_enforcement = EnforcementService(EnforcementRepository(conn), witness)
            app.state.admin.enforcement = app.state.kyc_enforcement
            app.state.public = PublicService(PublicRepository(conn), witness=witness,
                                             production=settings.app_env == "production", store=store)
            app.state.signups = SignupRepository(conn)
            app.state.agency_applications = AgencyApplicationService(AgencyApplicationRepository(conn))
            # the agency portal (G02): off without its own origin tier and the hyperchat_auth connection
            app.state.agency_auth = (AgencyAuthService(
                settings, AgencyAuthRepository(agency_db, touch_seconds=settings.session_touch_seconds),
                app.state.auth.repo) if agency_db is not None else None)
            app.state.partners = PartnerRepository(conn)
            app.state.dashboard = DashboardService(DashboardRepository(conn))
            app.state.legal = LegalRepository(conn)  # migration 0091: the creator gate fails closed without it
            # S2: the isolated passkey verifier, over its Unix socket only (None: the passkey endpoints answer 503).
            stepup = StepupClient(settings.stepup_socket) if settings.stepup_socket else None
            app.state.mfa = MfaService(stepup, app.state.auth.repo)
            log.info("stepup", extra={"stepup_configured": stepup is not None})
            app.state.security = SecurityStores(PostgresNonceStore(conn), PostgresObsTokenStore(conn),
                                                PostgresPartnerKeyStore(conn, touch_seconds=settings.session_touch_seconds))
            # Donor uploads reuse the public creator lookup, the request_nonces store and the auth rate limiter.
            app.state.uploads = UploadService(
                grant_secret=settings.upload_grant_secret, creators=PublicCreators(app.state.public),
                nonces=app.state.security.nonces, limiter=app.state.auth.repo, store=store,
                limits=UploadLimits.from_settings(settings))
            app.state.soundboard = SoundboardService(SoundboardRepository(conn), store, limiter=app.state.auth.repo)
            # Phase 8: the API only enqueues transcription jobs; the worker (python -m app.worker) runs them.
            app.state.transcriptions = TranscriptionService(
                AudioRepository(conn), JobQueue(conn), app.state.auth.repo,
                available=store is not None and "sarvam" in settings.audio_provider_names())
            razorpay = RazorpayClient()
            app.state.payments = PaymentService(
                public=app.state.public, repo=PaymentRepository(conn, vaani_creators=settings.vaani_slugs,
                                                             accounting=settings.payment_accounting_enabled),
                accounts=payment_accounts, client=razorpay,
                health=AccountHealth(razorpay), library=app.state.hypersounds, store=store, limiter=app.state.auth.repo,
                alerts=Alerts(app.state.db.connection), db_shadow=settings.payment_db_shadow_enabled,
                # migration 0054 (SEC-03 / SEC-06): production checkout opens only while payment_launch_readiness is ready
                launch_gate=(lambda gateway="razorpay": launch_readiness(app.state.db.connection, gateway))
                if settings.app_env == "production" else None,
                # migration 0058: Stripe Checkout (off without a key) and the trusted-country stub (unset: unknown)
                stripe=StripeClient(settings.stripe_secret_key.get_secret_value())
                if settings.stripe_secret_key and settings.stripe_secret_key.get_secret_value() else None,
                # register P-3 (W2): Cloudflare's country only behind its trust gate (off by default)
                countries=CloudflareCountry() if settings.cloudflare_trust_enabled
                else StaticCountry(settings.payment_static_country), frontend_url=settings.frontend_url,
                # migration 0076 (W1): the read-only rk_ key for attempt finality (OD-S2), Stripe's currencies and
                # minimums (OD-F1 / OD-G1) and the routing record's IP pepper (OD-S01-3)
                stripe_reader=StripeClient(settings.stripe_readonly_key.get_secret_value())
                if settings.stripe_readonly_key and settings.stripe_readonly_key.get_secret_value() else None,
                stripe_minimums=settings.stripe_currency_minimums,
                ip_pepper=settings.routing_ip_pepper.get_secret_value() if settings.routing_ip_pepper else None)
            # Phase 9: channel authorization and client config; events are published by the worker.
            app.state.realtime = RealtimeService(
                enabled=settings.realtime_enabled, apps=PusherApps.from_settings(settings), repo=RealtimeRepository(conn),
                obs_tokens=app.state.security.obs_tokens, limiter=app.state.auth.repo)
            # Phase 10: OBS token management, the audio queue (claim / Media Source / replay) and the player's session.
            app.state.obs = ObsService(
                tokens=TokenRepository(conn, auth_db), queue=AudioQueue(conn), realtime=RealtimeRepository(conn),
                apps=PusherApps.from_settings(settings), realtime_enabled=settings.realtime_enabled,
                public_base=settings.r2_public_base if store is not None else None, limiter=app.state.auth.repo,
                store=store)
            app.state.playback = PlaybackService(
                public=app.state.public, soundboard=app.state.soundboard, library=app.state.hypersounds, store=store,
                repo=PlaybackRepository(conn), limiter=app.state.auth.repo)
            # Phase 11: bot webhooks only exist while bots are enabled AND the platform is configured (D13).
            bot_repo, moderation_repo = BotRepository(conn), DashboardRepository(conn)
            public_base = settings.r2_public_base if store is not None else None
            if settings.bots_enabled and settings.telegram_configured:
                app.state.telegram_bot = TelegramBot(
                    secret=settings.telegram_webhook_secret.get_secret_value().strip(),
                    client=TelegramClient(settings.telegram_bot_token.get_secret_value().strip()), repo=bot_repo,
                    moderation=moderation_repo, nonces=app.state.security.nonces, limiter=app.state.auth.repo,
                    recipients=settings.bot_recipients, frontend_url=settings.dashboard_link_url, public_base=public_base,
                    creators=settings.bot_creators, store=store)
            if settings.bots_enabled and settings.discord_configured:
                app.state.discord_bot = DiscordBot(public_key=settings.discord_public_key.strip(), repo=bot_repo,
                                                   moderation=moderation_repo, nonces=app.state.security.nonces,
                                                   creators=settings.bot_creators)
        log.info("authentication", extra={"auth_configured": settings.auth_secret is not None,
                                          "email_backend": settings.email_backend,
                                          # Category names and domains only, never keys or senders' secrets.
                                          "email_categories": {c: settings.email_category(c)[2]
                                                               for c in settings.email_categories},
                                          "google_enabled": settings.google_enabled})
        # Variable names only, never values.
        log.info("uploads", extra={"upload_grants_configured": settings.upload_grants_configured,
                                   "r2_configured": settings.r2_configured,
                                   "r2_signing_configured": settings.r2_signing_configured,
                                   "r2_missing_or_invalid": settings.r2_config_problems()})
        # Account names only, never key ids or secrets.
        log.info("payments", extra={"razorpay_accounts": payment_accounts.summary()})
        log.info("audio", extra={"providers_enabled": settings.audio_providers_enabled,
                                 "providers": settings.audio_provider_names()})
        # Group numbers and variable names only, never keys or secrets.
        log.info("realtime", extra={"realtime_enabled": settings.realtime_enabled,
                                    "pusher_groups": settings.pusher_groups_configured,
                                    "pusher_invalid": settings.pusher_config_problems()})
        # Booleans and counts only, never tokens, secrets or recipient ids.
        log.info("bots", extra={"bots_enabled": settings.bots_enabled, "telegram_configured": settings.telegram_configured,
                                "discord_configured": settings.discord_configured,
                                "recipient_allowlist": None if settings.bot_recipients is None else len(settings.bot_recipients),
                                "creator_allowlist": None if settings.bot_creators is None else len(settings.bot_creators)})
        log.info("obs", extra={"audio_queue_window_hours": 24, "vaani_creators": len(settings.vaani_slugs)})
        yield
    finally:
        mfa = getattr(app.state, "mfa", None)
        if mfa is not None and mfa.client is not None:
            await mfa.client.aclose()
        auth = getattr(app.state, "auth", None)
        close_email = getattr(getattr(auth, "sender", None), "aclose", None)  # the email clients this app created
        if close_email is not None:
            await close_email()
        await app.state.db.close()
        log.info("stopped hyperchat-api")


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)

    docs = settings.enable_docs
    app = FastAPI(
        title="HyperChat API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs else None,
    )

    app.state.settings = settings
    access = logging.getLogger("hyperchat.access")

    @app.middleware("http")
    async def request_log(request: Request, call_next):
        request_id = uuid.uuid4().hex[:16]
        start = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        access.info(
            "request",
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,  # no query string: may contain tokens
                "status": response.status_code,
                "duration_ms": round((time.perf_counter() - start) * 1000, 1),
            },
        )
        return response

    install_security_error_handler(app)
    install_api_error_handler(app)

    @app.exception_handler(StepUpError)
    async def _stepup_error(request: Request, exc: StepUpError) -> JSONResponse:
        if exc.status >= 500:
            security_event("stepup_unavailable", reason=exc.reason, status=exc.status, path=request.url.path)
        return JSONResponse(exc.body(), status_code=exc.status)

    @app.exception_handler(AuthError)
    async def _auth_error(request: Request, exc: AuthError) -> JSONResponse:
        if exc.status >= 500:
            security_event("auth_unavailable", reason=exc.reason, status=exc.status, path=request.url.path)
        return JSONResponse(exc.body(), status_code=exc.status)

    @app.exception_handler(psycopg.DataError)
    async def _nul_character(request: Request, exc: psycopg.DataError) -> JSONResponse:
        """psycopg refuses text with a NUL character before it sends anything: the input's fault. Every other data
        error (a value out of range, a wrong cast, an unreadable result) can be ours and stays a 500."""
        if exc.sqlstate is not None or "NUL (0x00)" not in str(exc):
            raise exc
        security_event("nul_character_refused", status=400, path=request.url.path)
        return JSONResponse({"error": "Invalid input"}, status_code=400)

    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(mfa.router)
    app.include_router(streamers.router)
    app.include_router(admin.router)
    app.include_router(admin_reads.router)
    app.include_router(admin_ledger.router)
    app.include_router(public.streamers_router)
    app.include_router(public.metrics_router)
    app.include_router(public.config_router)
    app.include_router(signups.router)
    app.include_router(partners.router)
    app.include_router(partners.admin_router)
    app.include_router(agency.public_router)
    app.include_router(agency.admin_router)
    app.include_router(agency_portal.portal_router)
    app.include_router(agency_portal.admin_agencies_router)
    app.include_router(agency_profile.portal_profile_router)
    app.include_router(agency_profile.admin_profile_router)
    app.include_router(agency_termination.portal_termination_router)
    app.include_router(agency_termination.creator_termination_router)
    app.include_router(agency_termination.admin_termination_router)
    app.include_router(agency_roster.router)
    app.include_router(agency_agreements.router)
    app.include_router(agency_invitations.invitations_router)
    app.include_router(agency_invitations.affiliations_router)
    app.include_router(agency_invoices.portal_invoices_router)
    app.include_router(agency_invoices.admin_invoices_router)
    app.include_router(agency_invoices.admin_agency_invoicing_router)
    app.include_router(admin_payouts_router)  # 0090: shadow payout batches
    app.include_router(ledger_settlements.router)
    app.include_router(ledger_settlement_sync.router)
    app.include_router(ledger_fee_rates.router)
    app.include_router(uploads.router)
    app.include_router(soundboard.hypersounds_router)
    app.include_router(payments.checkout_router)
    app.include_router(payments.donations_router)
    app.include_router(payments.webhooks_router)
    app.include_router(dashboard.dashboard_router)
    app.include_router(transcriptions.router)
    app.include_router(realtime.router)
    app.include_router(realtime.dashboard_router)
    app.include_router(obs.obs_router)
    app.include_router(obs.dashboard_router)
    app.include_router(obs.player_router)
    app.include_router(bots.router)
    app.include_router(dashboard.me_router)
    app.include_router(soundboard.soundboard_router)
    app.include_router(creator_images.router)
    app.include_router(kyc.me_router)
    app.include_router(kyc.webhook_router)
    app.include_router(kyc.admin_router)
    app.include_router(kyc.enforcement_router)
    # Before any route reads or parses a body (run-6 NV6-3); inside CORS, so a 413 still carries its headers.
    app.add_middleware(BodyLimit)
    # Before the body is read, inside CORS (a browser can read the 429): the connection pool and the request limits.
    app.add_middleware(RequestLimits, enabled=settings.request_limits_enabled,
                       session_cookie=settings.session_cookie_name, agency_cookie=settings.agency_session_cookie_name)
    # Outside RequestLimits, which answers its 429 itself: private answers are never cached, whoever made them (P-5).
    app.add_middleware(NoStore)
    # Outermost: preflights are answered before routing, every response gets CORS headers.
    app.add_middleware(CorsMiddleware, allowed_origins=settings.session_tier | settings.admin_tier,
                       admin_origins=settings.admin_tier, public_origins=settings.donor_tier | settings.overlay_tier,
                       agency_origins=settings.agency_tier)
    # Outside even CORS: the client address (and scheme) of a request that came through nginx's Unix socket (NV5-2).
    # Register P-3 (W2): Cloudflare's viewer address and country only with the trust gate on (default off).
    app.add_middleware(UnixSocketProxyHeaders, cloudflare=settings.cloudflare_trust_enabled)
    return app


app = create_app()
