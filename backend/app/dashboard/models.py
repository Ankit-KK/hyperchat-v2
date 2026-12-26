"""Request and response models for the creator dashboard API.

Fixed field sets (extra fields are forbidden) and snake_case names, as in the public API. Request
models use strict types: booleans must be JSON booleans and integers JSON integers.
"""

from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    model_validator,
)

from app.dashboard import validation as v


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ── G1 settings ─────────────────────────────────────────────────────────────────

class DashboardSettings(_Model):  # D-R1
    slug: str
    name: str
    status: str  # pending / active / rejected (never the rejection reason)
    # migration 0046: a moderator approves this mode's donations before they play. HyperSounds have no switch: they
    # are always auto-approved
    text_approval_required: bool   # text messages and plain donations
    voice_approval_required: bool  # audio (voice) messages
    media_approval_required: bool  # images / GIFs
    telegram_moderation_enabled: bool
    discord_moderation_enabled: bool
    tts_enabled: bool
    tts_language_boost: str | None
    el_voice_id: str | None
    media_upload_enabled: bool
    # PAY-14: the creator's own minimums (null = the platform floor applies) and tiers, served as stored;
    # voice_tiers [] = the platform tiers apply (as the public pricing endpoint shows them)
    message_min_amount: float | None
    voice_min_amount: float | None
    media_min_amount: float | None
    message_char_tiers: Any  # jsonb as stored (legacy rows may hold any shape; checkout skips malformed entries)
    voice_tiers: list[dict]
    brand_color: str | None
    alert_box_scale: float | None
    alert_overlay_id: int
    leaderboard_overlay_id: int
    goal_overlay_id: int
    overlay_adjust_mode: bool
    leaderboard_bg_enabled: bool
    leaderboard_widget_enabled: bool
    goal_name: str | None
    goal_target_amount: float | None
    goal_is_active: bool
    goal_activated_at: datetime | None
    # migration 0047: the HyperSound option (library sound, AI sound effect, AI music)
    hypersound_enabled: bool
    ai_sfx_enabled: bool
    ai_music_enabled: bool
    ai_sfx_min_amount: float | None    # null = the platform floor (Rs 50)
    ai_music_min_amount: float | None  # null = the platform floor (Rs 150)
    ai_sfx_seconds: int
    ai_music_seconds: int
    # GP-07 (migration 0109): the gateway the creator would like donors to see first; null = none. It only reorders
    # what a donor is offered: the donor's country (India and unknown: Razorpay only) and each gateway's own
    # eligibility always prevail, and it never makes a gateway available
    preferred_gateway: Literal["razorpay", "stripe"] | None


def _overlay(maximum: int):
    return Annotated[StrictInt, Field(ge=0, le=maximum)]


# PAY-14 tiers: amounts in whole INR (streamer_voice_tiers.min_amount_inr is an integer). Types here (422); the
# D-M3b bounds, counts and ordering are validation.pricing_rules (400 naming the field).
class CharTier(_Model):
    min_amount: StrictInt
    max_chars: StrictInt


class VoiceTier(_Model):
    min_amount: StrictInt
    max_duration_seconds: StrictInt


_Amount = Annotated[float, Field(strict=True, allow_inf_nan=False)]


class SettingsPatch(_Model):  # D-M1 body
    """Any subset of the writable settings; an absent field is left unchanged. JSON null is only
    accepted for the nullable setting el_voice_id. goal_activated_at is server-owned (D-G): not a field here."""

    text_approval_required: StrictBool | None = None
    voice_approval_required: StrictBool | None = None
    media_approval_required: StrictBool | None = None
    telegram_moderation_enabled: StrictBool | None = None
    discord_moderation_enabled: StrictBool | None = None
    tts_enabled: StrictBool | None = None
    alert_box_scale: Annotated[float, Field(strict=True, allow_inf_nan=False),
                               AfterValidator(v.alert_box_scale)] | None = None
    goal_is_active: StrictBool | None = None
    goal_name: Annotated[StrictStr, AfterValidator(v.goal_name)] | None = None
    goal_target_amount: Annotated[float, Field(strict=True, gt=0, le=v.GOAL_TARGET_MAX,
                                               allow_inf_nan=False)] | None = None
    media_upload_enabled: StrictBool | None = None
    tts_language_boost: Annotated[StrictStr, AfterValidator(v.tts_language)] | None = None
    alert_overlay_id: _overlay(v.ALERT_OVERLAY_MAX) | None = None
    leaderboard_overlay_id: _overlay(v.LEADERBOARD_OVERLAY_MAX) | None = None
    overlay_adjust_mode: StrictBool | None = None
    leaderboard_bg_enabled: StrictBool | None = None
    goal_overlay_id: _overlay(v.GOAL_OVERLAY_MAX) | None = None
    brand_color: Annotated[StrictStr, AfterValidator(v.brand_color)] | None = None
    leaderboard_widget_enabled: StrictBool | None = None
    el_voice_id: Annotated[StrictStr | None, AfterValidator(v.el_voice_id)] = None
    message_min_amount: _Amount | None = None
    voice_min_amount: _Amount | None = None
    media_min_amount: _Amount | None = None
    message_char_tiers: list[CharTier] | None = None  # [] clears the tiers (no character limit)
    voice_tiers: list[VoiceTier] | None = None        # [] clears the tiers (the platform tiers apply)
    hypersound_enabled: StrictBool | None = None
    ai_sfx_enabled: StrictBool | None = None
    ai_music_enabled: StrictBool | None = None
    ai_sfx_min_amount: _Amount | None = None
    ai_music_min_amount: _Amount | None = None
    ai_sfx_seconds: Annotated[StrictInt, Field(ge=v.AI_SFX_SECONDS[0], le=v.AI_SFX_SECONDS[1])] | None = None
    ai_music_seconds: Annotated[StrictInt, Field(ge=v.AI_MUSIC_SECONDS[0], le=v.AI_MUSIC_SECONDS[1])] | None = None
    preferred_gateway: Literal["razorpay", "stripe"] | None = None  # GP-07; JSON null clears it

    @model_validator(mode="before")
    @classmethod
    def _no_nulls(cls, data):
        if isinstance(data, dict):
            nulls = sorted(k for k, val in data.items()
                           if val is None and k in cls.model_fields and k not in v.NULLABLE_SETTINGS)
            if nulls:
                raise ValueError(f"{', '.join(nulls)} cannot be null")
        return data

    def changes(self) -> dict:
        """Only the fields the client sent, with their validated (canonical) values."""
        dumped = self.model_dump(include=self.model_fields_set)  # tiers as plain dicts
        return {k: dumped[k] for k in v.WRITABLE_SETTINGS if k in self.model_fields_set}


class SettingsUpdate(_Model):  # D-M1 response
    settings: DashboardSettings
    changed: list[str]


class DisplayNameUpdate(_Model):  # D-M8 body (T19)
    name: Annotated[StrictStr, Field(max_length=1000), AfterValidator(v.display_name)]


class DisplayNameResult(_Model):  # D-M8
    result: Literal["applied", "unchanged"]  # unchanged: already that name (no record, no quota used)
    name: str
    changes_remaining: int  # in the rolling window, after this request


# ── Agency partnership (Partner Program PDP 4.2) ─────────────────────────────────

class AgencyPartnership(_Model):
    agency_name: str
    status: Literal["pending", "active", "closed", "terminated"]  # review stages are one "pending"; never a reason
    accepted_at: datetime           # when the creator accepted the partnership agreement
    terminated_at: datetime | None  # when an administrator ended it


class CreatorAgency(_Model):  # D-R9
    partnership: AgencyPartnership | None  # None: this creator did not join through an agency


class CreatorReserve(_Model):  # D-R10 (migration 0125)
    kind: Literal["amount", "rate"]
    amount_inr_paise: int | None  # kind amount
    rate_bp: int | None           # kind rate: basis points of every donation that arrives after `since`
    applies_to: Literal["earnings_before", "donations_after"]
    since: datetime
    changed_at: datetime
    reason: str                   # the text written for the creator, never the internal reason
    release_condition: str
    review_on: date
    review_overdue: bool          # nothing ends by itself


class CreatorReserves(_Model):
    reserves: list[CreatorReserve]


# ── G2 donations ────────────────────────────────────────────────────────────────

class DonationItem(_Model):  # D-R2 row (hidden messages included: the creator moderates them, D8)
    donation_id: str
    donor_name: str
    amount: float
    currency: str
    amount_inr: float
    message: str | None
    message_visible: bool
    has_voice: bool  # is a file stored; never its address. To play or show it: POST .../{id}/media
    has_tts: bool
    has_hypersound: bool  # a stored HyperSound only; an AI sound is ai_kind
    has_media: bool
    # For pages opened before has_* existed: they only test whether these are set. The fixed word, never an address.
    # To be removed in a later PR; its precondition is in the internal design record.
    voice_message_url: Literal["stored"] | None
    tts_audio_url: Literal["stored"] | None
    hypersound_url: Literal["stored"] | None
    media_url: Literal["stored"] | None
    media_type: str | None
    moderation_status: str
    created_at: datetime
    # migration 0047: an AI sound effect / music request. The prompt is the donor's text: shown here (and to admins),
    # never on stream; null when moderation blocked it (ai_blocked: the alert played silence)
    ai_kind: Literal["sfx", "music"] | None
    ai_prompt: str | None
    ai_blocked: bool
    # PAY-15 stage 5 (S5-D1): the donation's own reversal figures and a coarse flag; never hold codes, F-BOTH,
    # provider references or reasons (operators see those in payment-integrity-report)
    reversed_inr: float
    net_inr: float
    reversal_flag: Literal["reversed", "dispute_open", "under_review"] | None


class DonationPage(_Model):  # D-R2
    donations: list[DonationItem]
    next_cursor: str | None
    has_more: bool


class DonationStats(_Model):  # D-R3: every paid donation, any moderation status
    total_revenue_inr: float   # PAY-15 stage 4: NET of applied refunds / lost disputes (app.payments.figures)
    total_donations: int       # a count: reversals never change it (D1)
    today_revenue_inr: float
    month_revenue_inr: float
    total_reversed_inr: float  # what was reversed from those donations (revenue + reversed = gross)
    today_reversed_inr: float
    month_reversed_inr: float
    timezone: str
    as_of: datetime


# ── G3 moderation ───────────────────────────────────────────────────────────────

class QueueItem(DonationItem):  # D-R5 row and the D-M2 result
    approved_at: datetime | None
    approved_by_label: str | None
    is_donor_banned: bool


class QueuePage(_Model):  # D-R5
    donations: list[QueueItem]
    pending_count: int
    next_cursor: str | None
    has_more: bool


class ModerationRequest(_Model):  # D-M2 body
    action: Literal["approve", "reject", "hide_message", "unhide_message", "ban_donor"]
    reason: Annotated[StrictStr, Field(max_length=500)] | None = None  # ban_donor only (stored as the ban reason)


class BannedDonor(_Model):  # D-R8 row and the D-M6 result (the donor name is what the creator already sees)
    ban_id: str
    donor_name: str
    banned_by_name: str | None
    reason: str | None
    is_active: bool
    created_at: datetime
    unbanned_at: datetime | None
    unbanned_by_label: str | None


class BannedDonorList(_Model):  # D-R8
    banned_donors: list[BannedDonor]
    total: int
    truncated: bool  # more active bans exist than were returned


class UnbanResult(_Model):  # D-M6
    result: Literal["applied", "unchanged"]  # unchanged: the ban was already lifted
    bans_lifted: int  # active bans of this donor name now inactive (legacy data may hold duplicates)
    ban: BannedDonor


class ModerationResult(_Model):  # D-M2
    result: Literal["applied", "unchanged"]
    action: str
    previous_status: str
    new_status: str
    donation: QueueItem


# ── G4 moderators ───────────────────────────────────────────────────────────────

class Moderator(_Model):  # D-R6 row (Telegram / Discord identities; no web access in Phase 5)
    moderator_id: str
    mod_name: str
    telegram_user_id: str | None
    discord_user_id: str | None
    role: str
    can_approve: bool
    can_reject: bool
    can_hide_message: bool
    can_ban: bool
    can_replay: bool
    is_active: bool
    created_at: datetime
    last_action_at: datetime | None


class ModeratorList(_Model):  # D-R6
    moderators: list[Moderator]


class ModeratorCreate(_Model):  # D-M3 body (permissions keep their column defaults; editing them is D-M7)
    mod_name: Annotated[StrictStr, AfterValidator(v.mod_name)]
    telegram_user_id: Annotated[StrictStr | None, AfterValidator(v.mod_identifier)] = None
    discord_user_id: Annotated[StrictStr | None, AfterValidator(v.mod_identifier)] = None

    @model_validator(mode="after")
    def _one_identifier(self):
        if self.telegram_user_id is None and self.discord_user_id is None:
            raise ValueError("telegram_user_id or discord_user_id is required")
        return self


class ModeratorPermissionsPatch(_Model):  # D-M7 body: only the fields to change; none may be null
    role: Literal["owner", "moderator", "viewer"] | None = None
    can_approve: StrictBool | None = None
    can_reject: StrictBool | None = None
    can_hide_message: StrictBool | None = None
    can_ban: StrictBool | None = None
    can_replay: StrictBool | None = None

    @model_validator(mode="after")
    def _not_empty_no_nulls(self):
        if not self.model_fields_set:
            raise ValueError("at least one of role, can_approve, can_reject, can_hide_message, can_ban, can_replay")
        if any(getattr(self, f) is None for f in self.model_fields_set):
            raise ValueError("fields cannot be null")
        return self


class ModeratorPermissionsResult(_Model):  # D-M7
    result: Literal["applied", "unchanged"]
    changed: list[str]
    moderator: Moderator


class ModeratorRemoval(_Model):  # D-M4
    result: Literal["removed", "unchanged"]
    moderator: Moderator


# ── G5 legal documents (migration 0091: the registry, docs/legal-acceptance.md) ───────────────────────────

class LegalDocument(_Model):
    """One kind of document for creators and its current version (None: no version is effective yet)."""
    document_key: str
    action: Literal["accepted", "acknowledged"]
    version: str | None
    sha256: str | None
    public_path: str | None  # the page on the official website (hyperchat-frontend)
    published_at: datetime | None
    effective_at: datetime | None
    satisfied: bool  # this account holds a valid record


class TermsStatus(_Model):
    is_admin: bool
    complete: bool  # nothing outstanding (always true for an administrator)
    documents: list[LegalDocument]


class TermsRecord(_Model):
    """Body of POST /api/v1/me/terms/accept and /acknowledge: exactly the version and hash the account was shown."""
    document_key: Annotated[StrictStr, Field(min_length=1, max_length=40)]
    version: Annotated[StrictStr, Field(min_length=1, max_length=40)]
    sha256: Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")]
