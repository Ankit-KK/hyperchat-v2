"""OBS use-cases (Phase 10). See app.routers.obs for the endpoints.

Rate limits (app.auth rate_limits table):
  claim / next      120 per minute per OBS token          session   30 per minute per OBS token
  donor picture     30 per minute per OBS token
  link shown again  10 per hour per creator, 30 per day per account (a copy without showing counts too)
  token create      10 per hour per creator               replay    30 per hour per creator (re-downloads)
Logs carry ids, kinds, counts and reason codes only: never tokens, URLs, donor names or messages.
"""

import logging
import secrets
import time
import uuid

from app.authz.dependencies import StreamerAccess
from app.auth.google import GoogleAuthError
from app.auth.service import AuthError
from app.core.errors import ApiError
from app.obs import confirm
from app.obs.media import SILENCE_PATH
from app.dashboard.moderation import actor_label
from app.obs.queue import AudioQueue, ClaimResult, NotReplayable, ReplayedJustNow, ReplayRateLimited
from app.obs.tokens import OwnerChanged, RevealRefused, TokenRepository, obs_urls
from app.realtime.auth import AUTH_ENDPOINT
from app.realtime.channels import OBS_SUFFIXES, channel_name, obs_channel_name, token_tag
from app.realtime.outbox import OVERLAY_SETTINGS
from app.realtime.payloads import RealtimeRepository, Rendered, Renderer, now_playing
from app.realtime.pusher import PusherApps
from app.security.audit import security_event
from app.security.crypto import sha256_hex
from app.security.dependencies import ObsCaller
from app.security.obs_token import obs_channel_allowed
from app.payments.rules import upload_key
from app.storage.r2 import PLAY_SECONDS, NotPlayable, StorageError

log = logging.getLogger("hyperchat.obs")
RATE_CLAIM = ("obs:claim", 120, 60)
RATE_SESSION = ("obs:session", 30, 60)
RATE_TOKEN_CREATE = ("obs:token-create", 10, 3600)
RATE_REVEAL_CREATOR = ("obs:link-reveal", 10, 3600)  # owner, 2026-12-16 (design values)
RATE_REVEAL_USER = ("obs:link-reveal-user", 30, 86400)
RATE_GOOGLE_CONFIRM = ("obs:link-google-confirm", 10, 3600)  # per account, counted when the confirmation starts
REVEAL_REFUSALS = {  # reason -> (status, message, code)
    "not_owner": (403, "Only the creator's owner can see an OBS link again", "obs_link_owner_only"),
    "sign_in_again": (403, "Sign out and sign in again to see this link", "sign_in_again"),
    "google_confirmation_required": (403, "Confirm with a fresh Google sign-in to see this link",
                                     "obs_link_google_confirmation_required"),
    "confirmation_used": (403, "That confirmation was already used: confirm again", "obs_link_confirmation_used"),
    "confirmation_not_yours": (403, "That confirmation is not for this account or creator: confirm again",
                               "obs_link_confirmation_not_yours"),
    "confirmation_invalid": (403, "That confirmation could not be read: confirm again", "obs_link_confirmation_invalid"),
    "auth_time_missing": (403, "Google did not say when you signed in: links cannot be shown",
                          "obs_link_auth_time_missing"),
    "auth_time_invalid": (403, "Google's sign-in time could not be read: links cannot be shown",
                          "obs_link_auth_time_invalid"),
    "auth_time_in_future": (403, "Google's sign-in time is in the future: links cannot be shown",
                            "obs_link_auth_time_in_future"),
    "auth_time_stale": (403, "Sign out of Google, sign in again, then confirm within 5 minutes",
                        "obs_link_auth_time_stale"),
    "not_found": (404, "OBS token not found", "obs_token_not_found"),
    "ended": (410, "This link has been replaced or revoked", "obs_link_ended"),
    "not_stored": (409, "This link cannot be shown again. It still works in OBS", "obs_link_not_stored"),
    "key_unavailable": (503, "OBS links cannot be shown right now", "obs_link_reveal_unavailable"),
    "restore_unverified": (503, "OBS links cannot be shown until the restore is verified. Make a new link",
                           "obs_link_restore_unverified"),
}
RATE_REPLAY = ("obs:replay", 30, 3600)
RATE_OVERLAY = ("obs:overlay", 60, 60)  # overlay settings, leaderboard + missed alert, per token
RATE_PICTURE = ("obs:picture", 30, 60)
POLL_SECONDS = 30  # the player's safety-net claim interval while idle (missed audio-ready events)
PICTURE_MINUTES = 5  # how long after its claim an alert's donor picture can be asked for


def _iso(value):
    return value.isoformat() if value is not None else None


def _token_view(row: dict, can_show: bool = False) -> dict:
    return {"id": row["id"], "state": row["state"], "created_at": _iso(row["created_at"]),
            "last_used_at": _iso(row["last_used_at"]), "usage_count": row["usage_count"],
            "expires_at": _iso(row["expires_at"]), "revoked_at": _iso(row["revoked_at"]),
            "can_show": can_show and row["state"] == "active" and row["token_key_id"] is not None}


class ObsService:
    def __init__(self, *, tokens: TokenRepository, queue: AudioQueue, realtime: RealtimeRepository, apps: PusherApps,
                 realtime_enabled: bool, public_base: str | None, limiter, store=None) -> None:
        self.tokens, self.queue, self.realtime, self.apps = tokens, queue, realtime, apps
        self.realtime_enabled, self.public_base, self.limiter = realtime_enabled, public_base, limiter
        self.store = store

    async def _limit(self, key: str, rate: tuple[str, int, int]) -> None:
        bucket, limit, window = rate
        if not await self.limiter.hit_rate_limit(key, bucket, limit, window):
            raise ApiError(429, "Too many requests", "rate_limited")

    @staticmethod
    def _token_key(caller: ObsCaller) -> str:
        return f"obs:{sha256_hex(caller.token)[:32]}"

    # ── dashboard: token management ──────────────────────────────────────────
    async def create_token(self, access: StreamerAccess, api_base: str) -> dict:
        await self._limit(f"streamer:{access.streamer.id}", RATE_TOKEN_CREATE)
        try:
            token, row, rotated = await self.tokens.create(access.streamer.id, access.streamer.user_id)
        except OwnerChanged:
            raise ApiError(409, "This creator's owner has changed: no link was made", "creator_owner_changed") from None
        log.info("obs token created", extra={"streamer_id": access.streamer.id, "token_id": row["id"],
                                             "rotated": rotated, "via": access.via})
        return {"token": _token_view(row, self._can_show(access)), "previous_tokens_revoking": rotated, **obs_urls(api_base, token)}

    def _can_show(self, access: StreamerAccess) -> bool:
        return access.via == "owner" and bool(self.tokens.keys)

    async def reveal_link(self, access: StreamerAccess, token_id: str, api_base: str,
                          confirmation: dict | None = None, google_confirm: bool = False) -> dict:
        """The links again, for the creator's present owner only: never a linked account, a moderator or an
        administrator (an administrator's access is admin access, also to a creator of their own). `confirmation` is
        the signature-checked Google confirmation cookie, honoured only when `google_confirm` (the switch) is on."""
        user_id, streamer_id = access.current.user.id, access.streamer.id
        refusal = None
        if not google_confirm:
            confirmation = None
        elif confirmation is not None:
            refusal = confirm.confirmation_problem(confirmation, user_id, access.current.session.id, streamer_id)
            if refusal is not None:
                confirmation = None
        try:
            if access.via != "owner":
                raise RevealRefused("not_owner")
            try:
                token_id = str(uuid.UUID(token_id))
            except ValueError:
                raise RevealRefused("not_found") from None
            if not self.tokens.keys:
                raise RevealRefused("key_unavailable")
            await self._limit(f"streamer:{streamer_id}", RATE_REVEAL_CREATOR)
            await self._limit(f"user:{user_id}", RATE_REVEAL_USER)
            token = await self.tokens.reveal(streamer_id, token_id, user_id, access.current.session.id, confirmation,
                                             refusal)
        except RevealRefused as exc:
            security_event("obs_link_reveal_refused", reason=exc.reason, streamer_id=streamer_id, user_id=user_id,
                           level=logging.ERROR if exc.reason == "key_unavailable" else logging.WARNING)
            raise ApiError(*REVEAL_REFUSALS[exc.reason]) from None
        security_event("obs_link_revealed", level=logging.INFO, streamer_id=streamer_id, user_id=user_id)
        return obs_urls(api_base, token)

    async def google_confirm_start(self, access: StreamerAccess, google, redirect_uri: str) -> tuple[str, dict]:
        """(Google's URL, the state to sign into the callback's cookie): the creator's present owner only."""
        user_id = access.current.user.id
        if access.via != "owner":
            security_event("obs_link_confirm_refused", reason="not_owner", streamer_id=access.streamer.id,
                           user_id=user_id)
            raise ApiError(*REVEAL_REFUSALS["not_owner"])
        await self._limit(f"user:{user_id}", RATE_GOOGLE_CONFIRM)
        state = {"s": secrets.token_urlsafe(24), "n": secrets.token_urlsafe(24), "v": secrets.token_urlsafe(48),
                 "u": user_id, "x": access.current.session.id, "c": access.streamer.id}
        return google.authorization_url(state["s"], state["n"], state["v"], redirect_uri=redirect_uri,
                                        claims=confirm.CLAIMS), state

    async def google_confirm_callback(self, state: dict | None, code: str | None, returned_state: str | None,
                                      google, redirect_uri: str) -> dict:
        """The confirmation to sign into its cookie; ApiError (a reason code, nothing else) otherwise."""
        def refuse(reason: str, streamer_id: str | None = None, user_id: str | None = None):
            security_event("obs_link_confirm_refused", reason=reason, streamer_id=streamer_id, user_id=user_id)
            raise ApiError(403, "The confirmation failed: start again", reason)

        if state is None or not returned_state or not secrets.compare_digest(str(state.get("s", "")), returned_state):
            refuse("invalid_state")
        streamer_id, user_id = state["c"], state["u"]
        if not code:
            refuse("google_cancelled", streamer_id, user_id)
        try:
            identity = await google.exchange(code, state["v"], state["n"], redirect_uri=redirect_uri)
        except GoogleAuthError as exc:
            refuse(f"google_{exc.reason}", streamer_id, user_id)
        problem = confirm.auth_time_problem(identity.auth_time, time.time())
        if problem is not None:
            refuse(problem, streamer_id, user_id)
        if not await self.tokens.google_confirmable(streamer_id, user_id, state["x"], identity.subject):
            refuse("not_the_owners_google_account", streamer_id, user_id)
        security_event("obs_link_confirmed", level=logging.INFO, streamer_id=streamer_id, user_id=user_id)
        return confirm.new_confirmation(state["u"], state["x"], state["c"], identity.subject, identity.auth_time)

    async def list_tokens(self, access: StreamerAccess) -> dict:
        can_show = self._can_show(access)
        return {"tokens": [_token_view(r, can_show) for r in await self.tokens.list(access.streamer.id)]}

    async def revoke_token(self, access: StreamerAccess, token_id: str) -> dict:
        try:
            token_id = str(uuid.UUID(token_id))
        except ValueError:
            raise ApiError(404, "OBS token not found", "obs_token_not_found") from None
        row = await self.tokens.revoke(access.streamer.id, token_id)
        if row is None:
            raise ApiError(404, "OBS token not found", "obs_token_not_found")
        log.info("obs token revoked", extra={"streamer_id": access.streamer.id, "token_id": token_id})
        return {"token": _token_view(row)}

    # ── dashboard: replay ────────────────────────────────────────────────────
    async def replay(self, access: StreamerAccess, donation_id: str) -> dict:
        try:
            donation_id = str(uuid.UUID(donation_id))
        except ValueError:
            raise ApiError(404, "Donation not found", "donation_not_found") from None
        await self._limit(f"streamer:{access.streamer.id}", RATE_REPLAY)
        try:
            await self.queue.replay(access.streamer.id, donation_id, actor_user_id=access.current.user.id,
                                    actor_label=actor_label(access.current.user))
        except LookupError:
            raise ApiError(404, "Donation not found", "donation_not_found") from None
        except NotReplayable:
            raise ApiError(409, "Only approved donations with audio that were not fully refunded can be replayed",
                           "not_replayable") from None
        except ReplayRateLimited:  # the database's own count (migration 0054)
            raise ApiError(429, "Too many requests", "rate_limited") from None
        except ReplayedJustNow:
            raise AuthError(409, "This alert was replayed a moment ago. Wait a few seconds to replay it again",
                            "replayed_just_now", code="replayed_just_now") from None
        log.info("donation audio replay queued", extra={"streamer_id": access.streamer.id, "donation_id": donation_id})
        return {"result": "queued", "donation_id": donation_id}

    # ── OBS: player session and claims ───────────────────────────────────────
    async def session(self, caller: ObsCaller) -> dict:
        await self._limit(self._token_key(caller), RATE_SESSION)
        realtime = None
        streamer = await self.realtime.streamer_by_slug(caller.info.streamer_slug)
        app = self.apps.resolve(streamer["pusher_group"]) if streamer and self.realtime_enabled else None
        if app is not None:
            slug, tag = caller.info.streamer_slug, token_tag(sha256_hex(caller.token))
            channels = {suffix: obs_channel_name(slug, suffix, tag) for suffix in OBS_SUFFIXES}  # this token's own (NV-4)
            realtime = {"key": app.key, "cluster": app.cluster, "auth_endpoint": AUTH_ENDPOINT,
                        "audio_channel": channels["audio"], "channels": channels}
        return {"streamer": {"slug": caller.info.streamer_slug, "name": caller.info.streamer_name},
                "realtime": realtime, "claim_endpoint": "/api/v1/obs/audio/claim", "poll_seconds": POLL_SECONDS,
                "silence_url": SILENCE_PATH}

    # ── OBS: overlay settings and leaderboard (initial state of the private settings / leaderboard channels) ──
    async def _overlay_streamer(self, caller: ObsCaller, obs_tokens, channel: str) -> dict:
        """The token's own creator (never a slug from the request), if the token may read that channel."""
        await self._limit(self._token_key(caller), RATE_OVERLAY)
        if not await obs_channel_allowed(obs_tokens, caller.token, caller.info,
                                         channel_name(caller.info.streamer_slug, channel)):
            raise ApiError(403, "Forbidden", "channel_not_allowed")
        streamer = await self.realtime.streamer(caller.info.streamer_id)
        if streamer is None:
            raise ApiError(404, "Streamer not found", "streamer_not_found")
        return streamer

    async def overlay_config(self, caller: ObsCaller, obs_tokens) -> dict:
        """Exactly what settings-updated carries on private-{slug}-settings."""
        s = await self._overlay_streamer(caller, obs_tokens, "settings")
        return {k: float(s[k]) if k == "alert_box_scale" and s[k] is not None else s[k] for k in OVERLAY_SETTINGS}

    async def leaderboard(self, caller: ObsCaller, obs_tokens) -> dict:
        """Top donor (approved donations' running totals) while the creator shows the leaderboard widget."""
        s = await self._overlay_streamer(caller, obs_tokens, "leaderboard")
        top = await self.realtime.top_donor(caller.info.streamer_id) if s["leaderboard_widget_enabled"] else None
        return {"enabled": bool(s["leaderboard_widget_enabled"]),
                "top_donor": {"name": top["name"], "total_amount_inr": float(top["total_amount"])} if top else None}

    async def current_alert(self, caller: ObsCaller, obs_tokens) -> dict:
        """The alert an overlay that just (re)connected may have missed: the newest one, rendered from the current state
        by the publisher's renderer, with the same event_id (docs/obs-alert-recovery.md)."""
        await self._overlay_streamer(caller, obs_tokens, "alerts")
        event = await self.realtime.latest_alert(caller.info.streamer_id)
        rendered = await Renderer(self.realtime).render(event) if event else None
        return {"alert": {"event": event.event, "data": rendered.data} if isinstance(rendered, Rendered) else None}

    async def claim(self, caller: ObsCaller) -> ClaimResult:
        await self._limit(self._token_key(caller), RATE_CLAIM)
        if self.store is None or not self.store.can_sign:  # before the claim: nothing is consumed
            raise ApiError(503, "Media playback is not available", "media_signing_unavailable")
        try:
            result = await self.queue.claim(caller.info.streamer_id, caller.info.streamer_slug, self.public_base,
                                            self.store)
        except StorageError as exc:  # the claim rolled back
            log.warning("media signing failed", extra={"reason": str(exc)})
            raise ApiError(503, "Media playback is not available", "media_signing_unavailable") from None
        if result.item is not None or result.skipped:
            log.info("obs audio claimed", extra={
                "streamer_id": caller.info.streamer_id, "skipped_unservable": result.skipped,
                "donation_id": result.item.donation["id"] if result.item else None,
                "kind": result.item.kind if result.item else None})
        return result

    async def picture(self, caller: ObsCaller, donation_id: str) -> dict:
        """One signed URL for the donor picture of an alert the token's creator is playing: the creator's own paid,
        approved donation, claimed for playback in the last PICTURE_MINUTES, whose picture is this creator's own
        upload (the same rule as the claim). Every other case is the same 404. The URL is never logged or stored;
        events carry identifiers only (docs/media-access.md)."""
        await self._limit(self._token_key(caller), RATE_PICTURE)
        if self.store is None or not self.store.can_sign:
            raise ApiError(503, "Media playback is not available", "media_signing_unavailable")
        missing = ApiError(404, "Picture not found", "picture_not_found")
        try:
            donation_id = str(uuid.UUID(donation_id))
        except ValueError:
            raise missing from None
        url = await self.queue.recent_picture(caller.info.streamer_id, donation_id, PICTURE_MINUTES)
        try:
            upload_key(url or "", self.public_base or "", caller.info.streamer_slug, "media")
        except ApiError:
            raise missing from None
        try:
            signed = self.store.presign_get(url, expires_in=PLAY_SECONDS)
        except NotPlayable:
            raise missing from None
        except StorageError as exc:
            log.warning("media signing failed", extra={"reason": str(exc)})
            raise ApiError(503, "Media playback is not available", "media_signing_unavailable") from None
        return {"media_url": signed, "expires_in": PLAY_SECONDS}

    @staticmethod
    def claim_body(result: ClaimResult) -> dict:
        item = result.item
        return {"donation_id": item.donation["id"], "kind": item.kind, "audio_url": item.audio_url,
                "display": now_playing(item.donation, item.kind)}
