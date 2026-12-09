"""Payments (Phase 7). See docs/payments-api.md.

  POST /api/v1/public/streamers/{slug}/donations     checkout: Razorpay order + pending donation
  GET  /api/v1/public/donations/{order_id}/status    payment status (X-Status-Token header)
  POST /api/v1/public/donations/{order_id}/confirm   Razorpay Checkout handler result (X-Status-Token)
  GET  /api/v1/public/streamers/{slug}/payment-options  the gateways this donor may pick (0076)
  POST /api/v1/public/donations/{order_id}/attempts  another way to pay the same donation (X-Status-Token; 0076)
  POST /api/v1/webhooks/razorpay                     Razorpay webhooks (signature, no Origin)
  POST /api/v1/webhooks/stripe                       Stripe webhooks (Stripe-Signature, verified in PostgreSQL; 0058)

Donor routes are public (no cookies) and rate limited per IP; the two POSTs also need a trusted Origin.
The status token is only ever read from the X-Status-Token header, never from the URL.
"""

from datetime import UTC, datetime

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import JSONResponse

from app.auth.dependencies import client_ip
from app.core.errors import ApiError
from app.payments.models import AttemptRequest, CheckoutRequest, ConfirmRequest
from app.payments.service import STRIPE_WEBHOOK_MAX_BYTES, WEBHOOK_MAX_BYTES, PaymentService
from app.security.audit import security_event

checkout_router = APIRouter(prefix="/api/v1/public/streamers", tags=["payments"])
donations_router = APIRouter(prefix="/api/v1/public/donations", tags=["payments"])
webhooks_router = APIRouter(prefix="/api/v1/webhooks", tags=["webhooks"])
NO_STORE = {"Cache-Control": "no-store"}  # status tokens and per-order state


def _service(request: Request) -> PaymentService:
    service = getattr(request.app.state, "payments", None)
    if service is None:
        raise ApiError(503, "Payments are not available", "payments_not_configured")
    return service


def _guard(action: str, *, origin: bool):
    async def dependency(request: Request) -> PaymentService:
        if origin:
            value = request.headers.get("origin")
            if not value or value not in request.app.state.settings.donor_tier:
                security_event("payment_rejected", reason="bad_origin", client_ip=client_ip(request))
                raise ApiError(403, "Request origin not allowed", "bad_origin")
        service = _service(request)
        await service.check_rate(action, client_ip(request))
        return service
    return dependency


@checkout_router.post("/{slug}/donations", status_code=201)
async def checkout(slug: str, body: CheckoutRequest, request: Request,
                   service: PaymentService = Depends(_guard("checkout", origin=True))):
    return JSONResponse(await service.checkout(slug, body, client_ip(request)), status_code=201, headers=NO_STORE)


@checkout_router.get("/{slug}/payment-options")
async def payment_options(slug: str, request: Request,
                          service: PaymentService = Depends(_guard("status", origin=False))):
    return JSONResponse(await service.payment_options(slug, client_ip(request)), headers=NO_STORE)


@donations_router.post("/{order_id}/attempts", status_code=201)
async def attempt(order_id: str, body: AttemptRequest, request: Request,
                  service: PaymentService = Depends(_guard("checkout", origin=True))):
    result = await service.attempt(order_id, request.headers.get("x-status-token"), body.gateway, client_ip(request))
    return JSONResponse(result, status_code=200 if result.get("reused") else 201, headers=NO_STORE)


@donations_router.get("/{order_id}/status")
async def status(order_id: str, request: Request, service: PaymentService = Depends(_guard("status", origin=False))):
    result = await service.status(order_id, request.headers.get("x-status-token"), client_ip(request))
    return JSONResponse(result, headers=NO_STORE)


@donations_router.post("/{order_id}/confirm")
async def confirm(order_id: str, body: ConfirmRequest, request: Request,
                  service: PaymentService = Depends(_guard("confirm", origin=True))):
    result = await service.confirm(order_id, request.headers.get("x-status-token"), body, client_ip(request))
    return JSONResponse(result, headers=NO_STORE)


@webhooks_router.post("/razorpay")
async def razorpay_webhook(request: Request):
    """Server to server: no Origin, no cookies. The raw body is capped, then its signature checked, before
    it is parsed. 2xx = done (including unknown orders and verified mismatches); 502 = please redeliver."""
    received_at = datetime.now(UTC)
    service = _service(request)
    body = await _capped_body(request, WEBHOOK_MAX_BYTES)
    result = await service.webhook(body, request.headers.get("x-razorpay-signature"),
                                   request.headers.get("x-razorpay-event-id"), received_at)
    return JSONResponse(result, headers=NO_STORE)


@webhooks_router.post("/stripe")
async def stripe_webhook(request: Request, background: BackgroundTasks):
    """Migration 0058, as the Razorpay webhook: server to server, the raw body capped, then verified inside
    PostgreSQL (Stripe-Signature) before anything is parsed or written."""
    received_at = datetime.now(UTC)
    service = _service(request)
    body = await _capped_body(request, STRIPE_WEBHOOK_MAX_BYTES)
    # P-2: the card-country read runs after this response is sent (background.add_task)
    result = await service.stripe_webhook(body, request.headers.get("stripe-signature"), received_at,
                                          background.add_task)
    return JSONResponse(result, headers=NO_STORE)


async def _capped_body(request: Request, cap: int) -> bytes:
    """The raw body, refused (413) beyond `cap` bytes before it is buffered past it."""
    too_large = ApiError(413, "Payload too large", "webhook_too_large")
    length = request.headers.get("content-length")
    if length is not None and (not length.isascii() or not length.isdigit() or int(length) > cap):
        raise too_large
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > cap:
            raise too_large
    return bytes(body)
