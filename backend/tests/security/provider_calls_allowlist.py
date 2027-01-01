"""The allowed calls to the payment providers (Razorpay, Stripe). Read by test_provider_calls.py and
test_provider_client_requests.py.

A CHANGE OF ANY OF THESE THREE FILES NEEDS AN INDEPENDENT REVIEW (a weaker rule does the same as a new entry): by
someone other than its author, who reads the new call itself and not only this list. That also holds for a later change
that only adds its new file to CONNECTS, KEYS, ADDRESSES or PAYS. No test can enforce it; whoever merges has to check it. Never add an
entry only to make a test pass.

Every entry says what the call does and why it is allowed. A place is "<file>::<class>.<function>"; line numbers are left
out on purpose. Plain values only (no import, no computed value), so the file can be compared without running it.
"""

# The only files that may name a provider's address and send requests to it.
PROVIDER_FILES = {
    "backend/app/payments/razorpay.py": "the Razorpay client: orders, and reading orders and payments",
    "backend/app/payments/stripe.py": "the Stripe client: checkout sessions, and reading payments, refunds, disputes",
    "backend/app/ledger/settlement_sync_clients.py": "reads settlement reports of both providers; sends GET only",
}

# Requests that create, change or end something at a provider. Each is sent once, from this one function: "request" as
# the code writes it, "sent" with the version that the client puts in front. "fields" are all fields it may contain, with
# the value where it is always the same (None: it differs per donation); "headers" are all headers besides the usual ones.
MUTATIONS = {
    "backend/app/payments/razorpay.py::RazorpayClient.create_order": {
        "request": "POST /orders",
        "sent": "POST /v1/orders",
        "fields": {"amount": None, "currency": None, "receipt": None},
        "headers": [],
        "does": "asks Razorpay for an order that a donor can pay",
        "why": "a donation at Razorpay starts with an order; it moves no money by itself",
    },
    "backend/app/payments/stripe.py::StripeClient.create_session": {
        "request": "POST /checkout/sessions",
        "sent": "POST /v1/checkout/sessions",
        "fields": {
            "mode": "payment",
            "client_reference_id": None,
            "payment_method_types[0]": "card",
            "adaptive_pricing[enabled]": "false",
            "wallet_options[link][display]": "never",
            "line_items[0][quantity]": "1",
            "line_items[0][price_data][currency]": None,
            "line_items[0][price_data][unit_amount]": None,
            "line_items[0][price_data][product_data][name]": None,
            "metadata[order_id]": None,
            "success_url": None,
            "cancel_url": None,
        },
        "headers": ["Idempotency-Key"],
        "does": "opens a Stripe payment page for one donation",
        "why": "a donation at Stripe starts with a session; it moves no money by itself",
    },
    "backend/app/payments/stripe.py::StripeClient.expire_session": {
        "request": "POST /checkout/sessions/{}/expire",
        "sent": "POST /v1/checkout/sessions/{}/expire",
        "fields": {},
        "headers": [],
        "does": "closes a Stripe payment page that is still open",
        "why": "one donation must not be payable twice, and a page without a stored donation must not stay payable",
    },
}

# Who may use them, step by step up to the route: {function: {place that uses it: (how often, why)}}.
CALLERS = {
    "backend/app/payments/razorpay.py::RazorpayClient.create_order": {
        "backend/app/payments/service.py::PaymentService._start_attempt": (1, "the order of a new attempt"),
        "tests/e2e/smoke_integrations.py::check_razorpay": (1, "one test order of INR 1, by an operator's tool"),
    },
    "tests/e2e/smoke_integrations.py::check_razorpay": {
        "tests/e2e/smoke_integrations.py::main": (1, "after the tool's own refusals"),
    },
    "backend/app/payments/stripe.py::StripeClient.create_session": {
        "backend/app/payments/service.py::PaymentService._stripe_checkout": (1, "the payment page of a new attempt"),
    },
    "backend/app/payments/stripe.py::StripeClient.expire_session": {
        "backend/app/payments/service.py::PaymentService._stripe_checkout": (1, "the donation could not be stored"),
        "backend/app/payments/attempts.py::close_stripe_attempt": (1, "the donor pays another way"),
    },
    "backend/app/payments/service.py::PaymentService._stripe_checkout": {
        "backend/app/payments/service.py::PaymentService._start_attempt": (1, "the donor pays with Stripe"),
    },
    "backend/app/payments/service.py::PaymentService._start_attempt": {
        "backend/app/payments/service.py::PaymentService.checkout": (1, "the first attempt of a donation"),
        "backend/app/payments/service.py::PaymentService.next_attempt": (1, "a later attempt of the same donation"),
    },
    "backend/app/payments/service.py::PaymentService.next_attempt": {
        "backend/app/payments/attempts.py::new_attempt": (1, "after the earlier attempt is closed"),
    },
    "backend/app/payments/attempts.py::close_stripe_attempt": {
        "backend/app/payments/attempts.py::new_attempt": (1, "an open Stripe page is closed first"),
    },
    "backend/app/payments/attempts.py::new_attempt": {
        "backend/app/payments/service.py::<module>": (1, "the import"),
        "backend/app/payments/service.py::PaymentService.attempt": (1, "the service's own entry for it"),
    },
    "backend/app/payments/service.py::PaymentService.checkout": {
        "backend/app/routers/payments.py::checkout": (1, "the donation page's route"),
    },
    "backend/app/payments/service.py::PaymentService.attempt": {
        "backend/app/routers/payments.py::attempt": (1, "the donation page's route"),
    },
}

# Where every path above ends: two routes, and one tool that a person starts by hand. No worker, no timer and no command
# of the application is among them.
ENTRY_POINTS = {
    "backend/app/routers/payments.py::checkout": {
        "route": "checkout_router.post /{slug}/donations",
        "does": "POST /api/v1/public/streamers/{slug}/donations: a donor starts a donation",
        "why": "trusted origin and a limit per address; the only way to a first attempt",
    },
    "backend/app/routers/payments.py::attempt": {
        "route": "donations_router.post /{order_id}/attempts",
        "does": "POST /api/v1/public/donations/{order_id}/attempts: the same donor pays another way",
        "why": "trusted origin, a limit per address and the donation's own status token",
    },
    "tests/e2e/smoke_integrations.py::check_razorpay": {
        "does": "an operator's check on DEV: one read of the payments, and only if also asked for, one order of INR 1",
        "why": "off without two switches; refuses anything but development settings and a test key, so no real money "
               "(tests/e2e/integration_policy.py, shown by backend/tests/test_smoke_integrations.py)",
    },
}

# Uses of the same names that have nothing to do with a payment provider: {(place, name): (how often, why)}.
SAME_NAME = {
    ("backend/app/auth/service.py::AuthService.issue_session", "create_session"): (1, "a sign-in session"),
    ("backend/app/kyc/service.py::KycService.start", "create_session"): (1, "an identity check at Didit"),
}

# What the clients' public functions may read: {function: (requests sent, what for)}. {} stands for an id.
READS = {
    "backend/app/payments/razorpay.py::RazorpayClient.evidence": (
        ["GET /v1/orders/{}"], "one object by whatever path is given, only ever with GET"),
    "backend/app/payments/razorpay.py::RazorpayClient.order_payments": (
        ["GET /v1/orders/{}/payments"], "the payments of one order"),
    "backend/app/payments/razorpay.py::RazorpayClient.fetch_payment": (["GET /v1/payments/{}"], "one payment"),
    "backend/app/payments/razorpay.py::RazorpayClient.captured_payments": (
        ["GET /v1/payments"], "the captured payments of a period"),
    "backend/app/payments/razorpay.py::RazorpayClient.probe": (["GET /v1/payments"], "are the credentials valid"),
    "backend/app/payments/razorpay.py::ReadOnlyRazorpayClient.refunds": (["GET /v1/refunds"], "the refunds of a period"),
    "backend/app/payments/razorpay.py::ReadOnlyRazorpayClient.disputes": (["GET /v1/disputes"], "the disputes of a period"),
    "backend/app/payments/razorpay.py::ReadOnlyRazorpayClient.dated_payment": (
        ["GET /v1/payments/{}"], "one payment and the answer's time, for the owner's record"),
    "backend/app/payments/razorpay.py::ReadOnlyRazorpayClient.dated_refunds": (
        ["GET /v1/payments/{}/refunds"], "the refunds of one payment, for the owner's record"),
    "backend/app/payments/razorpay.py::ReadOnlyRazorpayClient.dated_dispute": (
        ["GET /v1/disputes/{}"],
        "one dispute: for the owner's record, and the monitor's daily read of one too old to be listed"),
    "backend/app/payments/stripe.py::StripeClient.list_created": (
        ["GET /v1/checkout/sessions", "GET /v1/disputes", "GET /v1/refunds"], "one of three lists for a period"),
    "backend/app/payments/stripe.py::StripeClient.retrieve_raw": (
        ["GET /v1/charges/{}"], "one object by whatever path is given, only ever with GET"),
    "backend/app/payments/stripe.py::StripeClient.session_state": (
        ["GET /v1/checkout/sessions/{}"], "the state of a payment page"),
    "backend/app/payments/stripe.py::StripeClient.payment_intent_status": (
        ["GET /v1/payment_intents/{}"], "the state of a payment"),
    "backend/app/payments/stripe.py::ReadOnlyStripeClient.dated_session": (
        ["GET /v1/checkout/sessions/{}"], "one payment page and the answer's time, for the owner's record"),
    "backend/app/payments/stripe.py::ReadOnlyStripeClient.dated_intent": (
        ["GET /v1/payment_intents/{}"], "one payment, for the owner's record"),
    "backend/app/payments/stripe.py::ReadOnlyStripeClient.dated_charge": (
        ["GET /v1/charges/{}"], "one charge, for the owner's record"),
    "backend/app/payments/stripe.py::ReadOnlyStripeClient.dated_refunds": (
        ["GET /v1/refunds"], "the refunds of one payment, for the owner's record"),
    "backend/app/payments/stripe.py::ReadOnlyStripeClient.dated_disputes": (
        ["GET /v1/disputes"], "the disputes of one payment, for the owner's record"),
    "backend/app/payments/stripe.py::StaticCountry.country": ([], "asks nobody: the configured country"),
    "backend/app/payments/stripe.py::CloudflareCountry.country": ([], "asks nobody: the country of the request"),
    "backend/app/ledger/settlement_sync_clients.py::RazorpaySettlementClient.settlements": (
        ["GET /v1/settlements", "GET /v1/settlements/recon/combined"], "settlements and their lines"),
    "backend/app/ledger/settlement_sync_clients.py::StripeSettlementClient.settlements": (
        ["GET /v1/payouts", "GET /v1/balance_transactions"], "bank transfers to us, and their lines"),
}

# Files that may open a connection or start a program: {(file, library): why}.
CONNECTS = {
    ("backend/app/payments/razorpay.py", "httpx"): "the Razorpay client",
    ("backend/app/payments/stripe.py", "httpx"): "the Stripe client",
    ("backend/app/ledger/settlement_sync_clients.py", "httpx"): "the settlement readers",
    ("backend/app/audio/providers.py", "httpx"): "speech, sound and transcription services",
    ("backend/app/auth/email.py", "httpx"): "sends email through Resend",
    ("backend/app/auth/google.py", "httpx"): "sign-in with Google",
    ("backend/app/bots/clients.py", "httpx"): "Telegram and Discord messages",
    ("backend/app/kyc/didit.py", "httpx"): "identity checks at Didit",
    ("backend/app/public/exchange_rates.py", "httpx"): "daily exchange rates",
    ("backend/app/public/revalidate.py", "httpx"): "tells the website that a page changed",
    ("backend/app/realtime/pusher.py", "httpx"): "live events through Pusher",
    ("backend/app/stepup/client.py", "httpx"): "the step-up service on this machine's own socket",
    ("backend/app/worker.py", "httpx"): "the client given to the website notifier",
    ("backend/app/storage/r2.py", "boto3"): "media storage",
    ("backend/app/storage/r2.py", "botocore"): "media storage: settings and errors",
    ("backend/app/backup/offsite.py", "boto3"): "backup storage",
    ("backend/app/backup/offsite.py", "botocore"): "backup storage: settings and errors",
    ("backend/app/backup/offsite.py", "subprocess"): "gpg and ssh-keygen",
    ("backend/app/backup/restore_check.py", "socket"): "a free number for a local socket's name",
    ("backend/app/backup/restore_check.py", "subprocess"): "a throwaway PostgreSQL on this machine",
    ("backend/app/jobs/runner.py", "socket"): "this machine's name",
    ("backend/app/legal/operator.py", "subprocess"): "git, for the reviewed text",
    ("backend/app/agency/invoice_scan.py", "create_subprocess_exec"): "the file scanner",
    ("deploy/invoice-scan/pdf_check.py", "subprocess"): "qpdf",
    ("deploy/tools/check_media_access.py", "http.client"): "asks our own media address for a file",
    ("tests/e2e/smoke_auth.py", "httpx"): "asks our own API on DEV",
    ("tests/e2e/smoke_auth.py", "subprocess"): "journalctl",
    ("tests/e2e/smoke_dev_backend.py", "httpx"): "asks our own API on DEV",
    ("tests/e2e/smoke_dev_backend.py", "subprocess"): "psql, systemctl, journalctl and our own command's help",
    ("tests/e2e/nginx_ratelimit_check.sh", "curl"): "asks a throwaway nginx on the same machine",
    ("tests/e2e/restore_start_service.sh", "curl"): "asks a throwaway service on the same machine",
    (".github/scripts/pgdg-install.sh", "curl"): "PostgreSQL's package key",
    (".github/scripts/secret-scan.sh", "curl"): "the secret scanner's program file",
    (".github/workflows/ci.yml", "curl"): "installs curl for the scripts it runs",
    (".github/workflows/dev-website-build.yml", "curl"): "asks the website it has just built, on the same machine",
    ("deploy/backup/hyperchat-offsite-notify", "curl"): "the backup's alarm and sign of life; addresses from a root file",
    ("deploy/pgpolicy/hyperchat-pgcheck-notify", "curl"): "the package check's alarm; address from a root file",
    ("deploy/pay15-6b/common.sh", "curl"): "our own health page",
    ("deploy/tools/api-socket-install.sh", "curl"): "our own health page",
    ("deploy/tools/api-socket-rollback.sh", "curl"): "our own health page",
    ("deploy/tools/restore-services.sh", "curl"): "our own health page",
    ("docs/operations/dev-permission-repair/apply.sh", "curl"): "our own health page",
    ("docs/operations/dev-permission-repair/mocktest.sh", "curl"): "writes a stand-in for curl",
    ("docs/operations/dev-permission-repair/reconcile.sh", "curl"): "our own health page",
    ("docs/operations/dev-permission-repair/rollback.sh", "curl"): "our own health page",
    ("docs/operations/prod-permission-repair/apply.sh", "curl"): "our own health page",
    ("docs/operations/prod-permission-repair/mocktest.sh", "curl"): "writes a stand-in for curl",
    ("docs/operations/prod-permission-repair/reconcile.sh", "curl"): "our own health page",
    ("docs/operations/prod-permission-repair/rollback.sh", "curl"): "our own health page",
    ("frontend/openapi/openapi.json", "curl"): "a word in the description of the health page",
}

# Files that read a provider's key or secret, or get a client or an account that holds one: {(file, what): why}.
KEYS = {
    ("backend/app/core/config.py", "secret"): "the settings themselves, and the check of their mode",
    ("backend/app/main.py", "accounts"): "the API's Razorpay accounts",
    ("backend/app/main.py", "client"): "builds the API's clients",
    ("backend/app/main.py", "secret"): "the two Stripe keys for those clients",
    ("backend/app/cli.py", "accounts"): "the health and reconcile commands; both only read",
    ("backend/app/cli.py", "client"): "the health and reconcile commands; both only read",
    ("backend/app/paymonitor.py", "accounts"): "the payment monitor; it only reads",
    ("backend/app/paymonitor.py", "client"): "the payment monitor; it only reads",
    ("backend/app/paymonitor.py", "secret"): "the payment monitor's own key",
    ("backend/app/worker.py", "accounts"): "only the names of the accounts that are set up",
    ("backend/app/ledger/settlement_sync.py", "client"): "the settlement readers",
    ("backend/app/ledger/settlement_sync_clients.py", "secret"): "builds the settlement readers with their own keys",
    ("backend/app/payments/accounts.py", "accounts"): "builds the accounts from the settings",
    ("backend/app/payments/accounts.py", "client"): "the health check of an account",
    ("backend/app/payments/accounts.py", "secret"): "builds the accounts from the settings",
    ("backend/app/payments/attempts.py", "secret"): "the public key id for the donor's page; the secret is not used",
    ("backend/app/payments/lost_reversals.py", "client"): "the owner's record; only the two read-only clients",
    ("backend/app/payments/lost_reversals.py", "secret"): "the account of a payment, and the read-only Stripe key's name",
    ("backend/app/payments/razorpay.py", "accounts"): "the account whose key a request uses",
    ("backend/app/payments/razorpay.py", "secret"): "signs in at Razorpay; checks signatures",
    ("backend/app/payments/reconcile.py", "secret"): "the account of a donation, to read its order",
    ("backend/app/payments/recover.py", "accounts"): "reads one payment again for an operator",
    ("backend/app/payments/recover.py", "client"): "reads one payment again for an operator",
    ("backend/app/payments/recover.py", "secret"): "the account of that payment",
    ("backend/app/payments/service.py", "accounts"): "the donation service",
    ("backend/app/payments/service.py", "client"): "the donation service",
    ("backend/app/payments/service.py", "secret"): "the account of a donation; webhook signatures",
    ("backend/app/payments/verify.py", "secret"): "the names of the webhook secrets' tables, never a row",
    ("database/etl/mapping.py", "secret"): "names of old columns, no key",
    ("database/etl/rehearsal.py", "secret"): "names of old columns, no key",
    ("database/etl/razorpay_webhook_secret.py", "secret"): "an operator stores a webhook secret",
    ("database/etl/stripe_webhook_secret.py", "secret"): "an operator stores a webhook secret",
    ("tests/e2e/smoke_integrations.py", "accounts"): "the account for the check above",
    ("tests/e2e/smoke_integrations.py", "client"): "the client for the check above",
    ("tests/e2e/smoke_integrations.py", "secret"): "its mode, and the values that may never be printed",
    ("backend/app/backup/protected_objects.json", "secret"): "the names of a table and its function, no key",
    ("deploy/settlement-sync.env.example", "secret"): "empty lines for the settlement readers' own keys",
    ("deploy/systemd/hyperchat-paymonitor-stripe.service", "secret"): "hands the monitor its own key",
    ("deploy/systemd/hyperchat-prod-paymonitor-stripe.service", "secret"): "hands the monitor its own key",
}

# Names looked up while the program runs, which reading cannot follow: {place: (how often, why it is no payment call)}.
LOOKUPS = {
    "backend/app/core/config.py::Settings.email_category": (3, "a setting by its group"),
    "backend/app/core/config.py::Settings.pusher_config_problems": (1, "a setting by its group"),
    "backend/app/core/config.py::Settings.pusher_group": (4, "a setting by its group"),
    "backend/app/core/config.py::Settings.razorpay_credentials": (3, "a setting by its account; it is read, not called"),
    "backend/app/core/logging.py::<module>": (1, "the fields of a log record"),
    "backend/app/core/logging.py::JsonFormatter.format": (1, "the fields of a log record"),
    "backend/app/dashboard/models.py::ModeratorPermissionsPatch._not_empty_no_nulls": (1, "a field of the request"),
    "backend/app/dashboard/service.py::DashboardService.update_moderator": (1, "a field of the request"),
    "backend/app/payments/shadow.py::python_evidence": (1, "a field of a parsed webhook"),
    "backend/app/routers/admin.py::update_user": (1, "a field of the request"),
    "backend/app/routers/creator_images.py::service_for": (1, "one of three services named in the same line"),
    "backend/app/soundboard/service.py::SoundboardService.apply": (1, "a field of the request"),
    "backend/app/stepup/service.py::MfaService._call": (1, "a function of the step-up client, no payment client"),
    "tests/e2e/smoke_dev_backend.py::<module>": (
        1, "every secret setting, the providers' too: only to show that none is in a public answer"),
}

# A provider's address outside the clients: {(file, address): (how often, why)}.
ADDRESSES = {
    ("frontend/apps/web/app/(public)/[slug]/checkout-support.ts", "checkout.razorpay.com"): (
        1, "the donor's browser loads Razorpay's payment window; it gets only the public key id and the order"),
    ("frontend/apps/web/lib/headers.ts", "api.razorpay.com"): (
        2, "what a browser on the donation page may contact and show; the website itself sends nothing there"),
    ("frontend/apps/web/lib/headers.ts", "checkout.razorpay.com"): (1, "the same rule for the browser"),
    ("frontend/apps/web/lib/headers.ts", "lumberjack.razorpay.com"): (1, "the same rule for the browser"),
}

# Where a path ends like our two routes that start a payment: {(file, end, method): (how often, why)}. Whoever sends a
# POST to them makes a provider order without touching a client. The method is empty when it stands on another line. Also:
# who names the operator's tool that can create a test order, or its switch.
PAYS = {
    ("backend/app/routers/payments.py", "/donations", "POST"): (1, "the route itself"),
    ("backend/app/routers/payments.py", "/donations", ""): (1, "the start of its group's paths"),
    ("backend/app/routers/payments.py", "/attempts", "POST"): (1, "the route itself"),
    ("frontend/apps/web/app/(public)/[slug]/donor-api.ts", "/donations", "POST"): (1, "the donor starts a donation"),
    ("frontend/apps/web/app/(public)/[slug]/donor-api.ts", "/attempts", ""): (1, "the donor pays another way"),
    ("frontend/apps/web/app/(public)/[slug]/donate-panel.tsx", "/donations", ""): (1, "a comment behind a line of code"),
    ("frontend/openapi/openapi.json", "/donations", ""): (3, "the description of the API: this route and two that read"),
    ("frontend/openapi/openapi.json", "/attempts", ""): (1, "the description of the API"),
    ("frontend/packages/api-client/src/schema.d.ts", "/donations", ""): (3, "the same description as types"),
    ("frontend/packages/api-client/src/schema.d.ts", "/attempts", ""): (1, "the same description as types"),
    ("backend/app/routers/admin_reads.py", "/donations", "GET"): (1, "another route: the list for administrators"),
    ("backend/app/routers/dashboard.py", "/donations", "GET"): (1, "another route: a creator's list"),
    ("frontend/apps/admin/lib/admin.ts", "/donations", "GET"): (1, "reads the list for administrators"),
    ("frontend/apps/web/app/(dashboard)/dashboard/creator-api.ts", "/donations", "GET"): (1, "reads a creator's list"),
    ("tests/e2e/smoke_dev_backend.py", "/donations", "GET"): (2, "reads a creator's list, twice"),
    ("tests/e2e/integration_policy.py", "HYPERCHAT_SMOKE_RAZORPAY_ORDER"): (5, "decides whether the tool may order"),
}
