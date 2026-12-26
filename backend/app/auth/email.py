"""Transactional email (password reset, invites).

Backends: "disabled" (default: nothing is sent; only the template name is logged, never the link)
and "resend" (HTTPS API, the provider the old custom login already used). Templates are the
existing branded HTML files with their single {{ .ConfirmationURL }} placeholder.

With "resend", every template belongs to exactly one category (TEMPLATE_CATEGORY, fixed in code). A category sends
only when activated, from its own sender with its own domain-restricted key; an inactive category is refused before
any HTTP call and never re-routed through another one (docs/email-architecture-proposal.md). Outside production,
ResendSender also refuses, before any HTTP call, every recipient that is not on HYPERCHAT_EMAIL_RECIPIENT_ALLOWLIST.
"""

import hashlib
import html
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx

from app.core.config import EMAIL_ADDRESS, EMAIL_DEV_DOMAINS, Settings

log = logging.getLogger("hyperchat.email")
TEMPLATES = Path(__file__).parent / "templates"
SUBJECTS = {"reset-password": "Reset your HyperChat password", "invite": "You're invited to HyperChat",
            "verify-email": "Confirm your HyperChat email",
            "confirm-application": "Confirm your HyperChat creator application",
            "agency-owner-invite": "Your HyperChat Partner Program account",
            "confirm-application-agency": "Confirm your HyperChat creator application (agency invitation)",
            "agency-invitation-not-eligible": "About your HyperChat agency invitation",
            "agency-reset-password": "Reset your HyperChat partner portal password",
            "agency-application-status": "Your HyperChat Partner Program application",
            "creator-activated": "Your HyperChat page is live"}
# Every invitation, an admin's included, is onboarding; a password reset is authentication (owner decision). An
# account's address check is authentication; an application's is onboarding (migration 0051).
TEMPLATE_CATEGORY = {"reset-password": "authentication", "invite": "onboarding", "verify-email": "authentication",
                     "confirm-application": "onboarding", "agency-owner-invite": "onboarding",
                     "confirm-application-agency": "onboarding", "agency-invitation-not-eligible": "onboarding",
                     "agency-reset-password": "authentication", "agency-application-status": "onboarding",
                     "creator-activated": "onboarding"}
assert TEMPLATE_CATEGORY.keys() == SUBJECTS.keys() and set(TEMPLATE_CATEGORY.values()) <= EMAIL_DEV_DOMAINS.keys()
_MESSAGE_ID = re.compile(r"^[A-Za-z0-9._-]{1,100}\Z")  # Resend ids are UUIDs; anything else is not logged


@dataclass(frozen=True)
class Email:
    to: str
    template: str
    subject: str
    html: str
    text: str
    idempotency_key: str | None = None  # a stored delivery's own key (migration 0112); None: derived from the text


# Plain-text fallback: (what the link does, what to know). The link stays on line 4 (tests and operators read it there).
# The durations match the defaults reset_token_ttl_minutes=60 and invite_ttl_days=7 (pinned by tests).
TEXTS = {
    "invite": ("Open this link to accept the invitation and set your password:",
               "This invitation is for {to}. The link works once and expires in 7 days. If you weren't expecting "
               "it, ignore this email: nothing changes unless the link is used."),
    "agency-reset-password": ("Open this link to choose a new password for your HyperChat partner portal account:",
                              "This resets only the agency owner account, not any other HyperChat account. The link "
                              "works once and expires in 1 hour. If you didn't request it, ignore this email: your "
                              "password won't change."),
    "reset-password": ("Open this link to choose a new password:",
                       "The link expires in 1 hour. If you didn't request a password reset, ignore this email: "
                       "your password won't change."),
    "verify-email": ("Open this link to confirm your email address:",
                     "The link works once and expires in 1 hour. If you didn't sign in to HyperChat, ignore this "
                     "email: nothing changes unless the link is used."),
    "confirm-application": ("Open this link to confirm your creator application:",
                            "The link works once and expires in 1 hour. Unconfirmed applications are deleted after "
                            "7 days. If you didn't apply, ignore this email."),
    "agency-owner-invite": ("Open this link to set your password and open the HyperChat partner portal:",
                            "This invitation creates the agency owner account for {to}, separate from any other "
                            "HyperChat account. The link works once and expires in 7 days. If you didn't apply to "
                            "the Partner Program, ignore this email."),
    "confirm-application-agency": ("Open this link to confirm your creator application and the agency invitation:",
                                   "The application came through an invitation from the HyperChat partner agency "
                                   "{AgencyName}, with the creator agreement accepted. Confirming accepts that "
                                   "agreement and links your application to this agency. The link works once and "
                                   "expires in 1 hour. If you didn't apply or don't want this, ignore this email."),
    "agency-invitation-not-eligible": ("HyperChat:",
                                       "A HyperChat partner agency invited this address to apply as a creator. "
                                       "Agency invitations are only for creators who are new to HyperChat, and this "
                                       "address already belongs to a HyperChat account or an earlier creator "
                                       "application, so the invitation can't be used and an application made through "
                                       "it is not accepted. Your existing account or application is unchanged. The "
                                       "agency is only told that the invitation is not eligible, never why."),
    "agency-application-status": ("Check your application (this link works for 30 days, or until our next email about "
                                  "it):",
                                  "{Status}\n\nStatus on {AsOf}. If you didn't apply, ignore this email. Questions? "
                                  "Use the support contact on the HyperChat website."),
    "creator-activated": ("Your HyperChat creator page is now live. Open this link to go to your dashboard:",
                          "Your checks are complete and your public page is open to your supporters. You're receiving "
                          "this because this address owns the HyperChat creator account."),
}


def render(template: str, to: str, url: str, *, idempotency_key: str | None = None, **values: str) -> Email:
    """`values` fill named placeholders ({{ .AgencyName }}), escaped in HTML like the address and the link."""
    body = (TEMPLATES / f"{template}.html").read_text(encoding="utf-8")
    body = body.replace("{{ .ConfirmationURL }}", html.escape(url, quote=True))
    body = body.replace("{{ .Email }}", html.escape(to, quote=True))
    for name, value in values.items():
        body = body.replace("{{ ." + name + " }}", html.escape(value, quote=True))
    if "{{" in body:  # a placeholder render() does not fill would reach the recipient verbatim
        raise ValueError(f"unfilled placeholder in the {template} template")
    action, note = TEXTS[template]
    text = f"{SUBJECTS[template]}\n\n{action}\n{url}\n\n{note.format(to=to, **values)}"
    return Email(to=to, template=template, subject=SUBJECTS[template], html=body, text=text,
                 idempotency_key=idempotency_key)


class EmailCategoryInactive(RuntimeError):
    """The template's category is not activated: nothing was sent, and nothing is sent from another category."""


class EmailRecipientNotAllowed(RuntimeError):
    """Outside production, the recipient is not on the allowlist: nothing was sent."""


def recipient_allowed(to: object, allowed: frozenset[str] | None) -> bool:
    """Production (None): any recipient. Elsewhere: exactly one plain address that is on the (lower-cased) allowlist."""
    if allowed is None:
        return True
    return isinstance(to, str) and EMAIL_ADDRESS.fullmatch(to) is not None and to.lower() in allowed


class EmailDeliveryError(RuntimeError):
    """The provider did not accept the message. reason: refused_auth | rejected | transient. For stored deliveries
    (app.email_delivery): outcome, what that says about the message, and code, a fixed code for the record."""

    def __init__(self, reason: str, outcome: str = "unclear", code: str = "send_error") -> None:
        super().__init__(f"email provider error ({reason})")
        self.reason, self.outcome, self.code = reason, outcome, code


def _classify(status: int) -> str:
    if status in (401, 403):  # wrong or revoked key, or a domain the key may not send from: permanent
        return "refused_auth"
    if status == 429 or status >= 500:
        return "transient"
    return "rejected"


def _outcome(resp: httpx.Response) -> str:
    """refused: this message will never be accepted. channel: the key, the sending domain, the quota or the rate, so
    nothing about this message. conflict: the key was used with another message. unclear: it may have been accepted.
    The body's error name is only compared with fixed names, never kept."""
    status = resp.status_code
    try:
        name = resp.json().get("name")
    except Exception:  # noqa: BLE001 - any unreadable body
        name = None
    if status == 409:
        return "unclear" if name == "concurrent_idempotent_requests" else "conflict"
    if status in (400, 413, 422, 451):
        return "channel" if name == "invalid_from_address" else "refused"
    return "channel" if 400 <= status < 500 and status != 408 else "unclear"


def _message_id(resp: httpx.Response) -> str:
    """The provider's message id from a 2xx body, or "" when it is missing, malformed or not a plain id. Never raises:
    the message was accepted, and unreadable metadata must not turn that into a failure (an invitation's link would
    then be revoked)."""
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001 - any unreadable body
        return ""
    value = body.get("id") if isinstance(body, dict) else None
    return value if isinstance(value, str) and _MESSAGE_ID.fullmatch(value) else ""


class EmailSender(Protocol):
    async def send(self, email: Email) -> str | None:
        """The provider's message id, if it gave one."""


class DisabledSender:
    async def send(self, email: Email) -> None:
        log.warning("email suppressed (email_backend=disabled)", extra={"template": email.template})

    async def aclose(self) -> None:
        pass


class ResendSender:
    def __init__(self, api_key: str, sender: str, client: httpx.AsyncClient | None = None,
                 category: str | None = None, *, allowed_recipients: frozenset[str] | None) -> None:
        # Required: None (production, no restriction) or the allowlist; Settings.email_allowed_recipients picks it.
        self._allowed = allowed_recipients
        self._key = api_key
        self._from = sender
        self._owns_client = client is None  # an injected client belongs to the caller, who closes it
        self._client = client or httpx.AsyncClient(timeout=10.0)
        self._category = category

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def send(self, email: Email) -> str:
        # No recipient identifier in P0: an unkeyed hash of an address is reversible by guessing (owner review).
        fields = {"category": self._category, "template": email.template}
        if not recipient_allowed(email.to, self._allowed):  # before any HTTP: the provider never sees the address
            log.warning("email refused: recipient not on the allowlist", extra=fields)
            raise EmailRecipientNotAllowed()
        # The same message (same link) always carries the same key, so a repeated send is not delivered twice.
        idempotency = email.idempotency_key or hashlib.sha256(
            f"{email.template}\0{email.to}\0{email.text}".encode()).hexdigest()
        try:
            resp = await self._client.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {self._key}", "Idempotency-Key": idempotency},
                json={"from": self._from, "to": [email.to], "subject": email.subject, "html": email.html,
                      "text": email.text},
            )
        except httpx.HTTPError as exc:
            log.error("email send failed", extra={**fields, "reason": "transient", "error": type(exc).__name__})
            raise EmailDeliveryError("transient", "unclear", "no_answer") from None
        if resp.status_code >= 300:
            reason = _classify(resp.status_code)
            log.error("email send failed", extra={**fields, "status": resp.status_code, "reason": reason})
            raise EmailDeliveryError(reason, _outcome(resp), f"http_{resp.status_code}")
        message_id = _message_id(resp)
        log.info("email sent", extra={**fields, "status": resp.status_code, "provider_message_id": message_id})
        return message_id


class CategorySender:
    """Routes each email by its template's category to that category's own sender; refuses inactive categories."""

    def __init__(self, senders: dict[str, EmailSender]) -> None:
        self._senders = senders

    async def send(self, email: Email) -> str | None:
        category = TEMPLATE_CATEGORY[email.template]
        sender = self._senders.get(category)
        if sender is None:
            log.warning("email refused: category inactive", extra={"category": category, "template": email.template})
            raise EmailCategoryInactive(category)
        return await sender.send(email)

    async def aclose(self) -> None:
        for sender in self._senders.values():
            close = getattr(sender, "aclose", None)
            if close is not None:
                await close()


def sender_from_settings(settings: Settings, client: httpx.AsyncClient | None = None) -> EmailSender:
    if settings.email_backend != "resend":
        return DisabledSender()
    senders: dict[str, EmailSender] = {}
    allowed = settings.email_allowed_recipients
    for category in settings.email_categories:  # each checked at startup (Settings._validate_email_categories)
        sender, key, _ = settings.email_category(category)
        senders[category] = ResendSender(key, sender, client, category=category, allowed_recipients=allowed)
    if senders and allowed == frozenset():
        log.warning("email recipient allowlist is empty: every email is refused (HYPERCHAT_EMAIL_RECIPIENT_ALLOWLIST)")
    return CategorySender(senders)
