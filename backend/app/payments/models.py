"""Request bodies. Unknown fields are refused (422), e.g. a client-chosen media_type."""

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.legal.viewer import ViewerTermsConfirmation


class CheckoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=500)  # sanitised and cut to 100 characters
    amount: Decimal
    currency: str = Field(default="INR", max_length=8)
    message: str | None = Field(default=None, max_length=5000)  # sanitised and cut to 500 characters
    voice_message_url: str | None = Field(default=None, max_length=1000)
    hypersound_url: str | None = Field(default=None, max_length=1000)
    media_url: str | None = Field(default=None, max_length=1000)
    # the same three attachments by identifier (app.security.media_ids); the URLs stay until every page sends these
    sound_id: str | None = Field(default=None, max_length=64)
    voice_upload_id: str | None = Field(default=None, max_length=64)
    media_upload_id: str | None = Field(default=None, max_length=64)
    # migration 0047: an AI sound effect or AI music inside the HyperSound option, with the donor's prompt
    ai_kind: Literal["sfx", "music"] | None = None
    ai_prompt: str | None = Field(default=None, max_length=5000)  # sanitised; at most 500 characters after that
    # migration 0058: which gateway the donor picked; routing (app.payments.stripe.gateways) decides if it is allowed
    gateway: Literal["razorpay", "stripe"] = "razorpay"
    # migration 0092 (L-C): the Viewer Interaction Terms version and hash the donor confirmed (app.legal.viewer)
    viewer_terms: ViewerTermsConfirmation | None = None


class ConfirmRequest(BaseModel):
    """What Razorpay Checkout hands the page after a payment (its handler response)."""
    model_config = ConfigDict(extra="forbid")
    razorpay_payment_id: str = Field(max_length=64)
    razorpay_signature: str = Field(max_length=128)


class AttemptRequest(BaseModel):
    """Migration 0076: another way to pay the same donation (a new attempt of its intent)."""
    model_config = ConfigDict(extra="forbid")
    gateway: Literal["razorpay", "stripe"]
