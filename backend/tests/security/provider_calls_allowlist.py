"""The allowed calls to the payment providers (Razorpay, Stripe). Read by test_provider_calls.py and
test_provider_client_requests.py.

A CHANGE OF ANY OF THESE THREE FILES NEEDS AN INDEPENDENT REVIEW (a weaker rule does the same as a new entry): by
someone other than its author, who reads the new call itself and not only this list. That also holds for a later change
that only adds its new file to CONNECTS or KEYS. No test can enforce it; whoever merges has to check it. Never add an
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

# Where every path above ends. No worker, timer or command-line program is among them.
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
    "backend/app/payments/stripe.py::StripeClient.list_created": (
        ["GET /v1/checkout/sessions", "GET /v1/disputes", "GET /v1/refunds"], "one of three lists for a period"),
    "backend/app/payments/stripe.py::StripeClient.retrieve_raw": (
        ["GET /v1/charges/{}"], "one object by whatever path is given, only ever with GET"),
    "backend/app/payments/stripe.py::StripeClient.session_state": (
        ["GET /v1/checkout/sessions/{}"], "the state of a payment page"),
    "backend/app/payments/stripe.py::StripeClient.payment_intent_status": (
        ["GET /v1/payment_intents/{}"], "the state of a payment"),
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
}
