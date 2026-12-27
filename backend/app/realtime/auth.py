"""Pusher private-channel authorization and client configuration (D8, D12).

POST /api/v1/realtime/pusher/auth   {socket_id, channel_name} (form or JSON), exactly ONE credential:
  OBS token  (x-obs-token header, or ?token= for the OBS browser source)
             -> overlay channels only (alerts, audio, settings, leaderboard), and only this token's own
                per-token names (private-{slug}-{suffix}-t{token_tag}: app.realtime.channels, NV-4), exactly
                within the token's scope
                (obs_tokens.pusher_channel_scope, else the default scope of the token's own creator) AND for
                the token's own creator. Never the dashboard channel, whatever a stored scope says.
  session    (cookie) + Origin + CSRF (x-csrf-token)
             -> the dashboard channel only, for the owner, the linked account or an admin (app.authz rules:
                unclaimed creators are admin-only, inactive users are refused).
  Rejected: both or neither credential, malformed socket ids, unknown/presence/encrypted/public channels.
  Limits: 30 requests/min per credential (token hash or user id); without a token also 60/min per IP. A request
          with an unknown token never gets here (app.obs.gate).
  Answer: {"auth": "<key>:<HMAC-SHA256(secret, socket_id:channel)>"} signed with the creator's Pusher app.

GET /api/v1/realtime/config?streamer=<slug>   {key, cluster, auth_endpoint}: public by Pusher's design.

Both answer 503 while realtime is disabled or no Pusher app serves the creator. Every refusal is a
SecurityError: a security event with the reason code, never the token, cookie or CSRF value.
"""

from app.authz.access import StreamerRef, access_via, denial_reason, parse_streamer_ref
from app.realtime.channels import channel_name, dashboard_channel_name, parse_private, session_tag, token_tag, valid_socket_id
from app.realtime.payloads import RealtimeRepository
from app.realtime.pusher import PusherApps, channel_auth
from app.security.audit import security_event
from app.security.crypto import sha256_hex
from app.security.dependencies import SecurityError
from app.security.obs_token import ObsTokenInfo, ObsTokenStore, obs_channel_allowed

AUTH_ENDPOINT = "/api/v1/realtime/pusher/auth"
OVERLAY_SUFFIXES = frozenset({"alerts", "audio", "settings", "leaderboard"})
RATE_IP = ("realtime:auth", 60, 60)
RATE_CREDENTIAL = ("realtime:auth:credential", 30, 60)
RATE_CONFIG = ("realtime:config", 60, 60)


class RealtimeService:
    def __init__(self, *, enabled: bool, apps: PusherApps, repo: RealtimeRepository, obs_tokens: ObsTokenStore,
                 limiter) -> None:
        self.enabled, self.apps, self.repo, self.obs_tokens, self.limiter = enabled, apps, repo, obs_tokens, limiter

    @property
    def available(self) -> bool:
        return self.enabled and bool(self.apps.groups)

    def require_available(self) -> None:
        if not self.available:
            raise SecurityError(503, "Realtime is not available", "realtime_unavailable")

    async def limit(self, key: str, rate: tuple[str, int, int]) -> None:
        bucket, limit, window = rate
        if not await self.limiter.hit_rate_limit(key, bucket, limit, window):
            raise SecurityError(429, "Too many requests", "rate_limited")

    @staticmethod
    def parse(socket_id: str, channel: str) -> tuple[str, str, str | None]:
        if not valid_socket_id(socket_id):
            raise SecurityError(400, "Invalid socket_id", "bad_socket_id")
        parsed = parse_private(channel)
        if parsed is None:
            raise SecurityError(403, "Forbidden", "channel_not_allowed")
        return parsed

    def _sign(self, pusher_group: int | None, socket_id: str, channel: str) -> dict:
        app = self.apps.resolve(pusher_group)
        if app is None:
            raise SecurityError(503, "Realtime is not available", "pusher_not_configured")
        return {"auth": channel_auth(app, socket_id, channel)}

    async def authorize_obs(self, token: str, info: ObsTokenInfo, socket_id: str, channel: str,
                            slug: str, suffix: str, tag: str | None) -> dict:
        await self.limit(f"obs:{sha256_hex(token)[:32]}", RATE_CREDENTIAL)
        # NV-4: only this token's own channels; the scope (stored as untagged names) is checked on the base name
        if suffix not in OVERLAY_SUFFIXES or slug != info.streamer_slug or tag != "t" + token_tag(sha256_hex(token)) \
                or not await obs_channel_allowed(self.obs_tokens, token, info, channel_name(slug, suffix)):
            security_event("realtime_channel_denied", reason="obs_scope", streamer_id=info.streamer_id)
            raise SecurityError(403, "Forbidden", "channel_not_allowed")
        streamer = await self.repo.streamer_by_slug(slug)
        if streamer is None or streamer["id"] != info.streamer_id:
            raise SecurityError(403, "Forbidden", "channel_not_allowed")
        return self._sign(streamer["pusher_group"], socket_id, channel)

    async def authorize_session(self, user, socket_id: str, channel: str, slug: str, suffix: str,
                                assure_admin=None, tag: str | None = None, session_id: str | None = None,
                                require_legal=None) -> dict:
        """`assure_admin` (async, no arguments) runs when the access is an administrator's: the admin assurance rule
        (app.auth.dependencies.require_admin_assurance). `require_legal` (async, no arguments) runs for every other
        access: the legal records (app.legal.access.require_legal_acceptance, migration 0091)."""
        await self.limit(f"user:{user.id}", RATE_CREDENTIAL)
        # NV-4b: only this session's own dashboard channel (the publisher sends to sessions with access right now)
        if suffix != "dashboard" or session_id is None or tag != "s" + session_tag(session_id):
            raise SecurityError(403, "Forbidden", "channel_not_allowed")
        streamer = await self.repo.streamer_by_slug(slug)
        if streamer is None:
            raise SecurityError(403, "Forbidden", "channel_not_allowed")
        ref = StreamerRef(id=streamer["id"], slug=streamer["slug"], name=streamer["name"], user_id=streamer["user_id"])
        via = access_via(user, ref)
        if via is None:
            reason = denial_reason(user, ref)
            security_event("realtime_channel_denied", reason=reason, user_id=user.id, streamer_id=ref.id)
            raise SecurityError(403, "Forbidden", reason)
        if via == "admin":
            if assure_admin is None:  # fail closed: a caller that cannot check assurance never signs for an admin
                raise SecurityError(403, "Forbidden", "assurance_unchecked")
            await assure_admin()
        else:
            if require_legal is None:  # fail closed, as for assure_admin
                raise SecurityError(403, "Forbidden", "legal_unchecked")
            await require_legal()
        return self._sign(streamer["pusher_group"], socket_id, channel)

    async def dashboard_config(self, slug: str, session_id: str) -> dict:
        found = await self.repo.streamer_by_slug(slug)
        app = self.apps.resolve(found["pusher_group"]) if found else None
        if app is None:
            raise SecurityError(503, "Realtime is not available", "pusher_not_configured")
        return {"key": app.key, "cluster": app.cluster, "auth_endpoint": AUTH_ENDPOINT,
                "channel": dashboard_channel_name(slug, session_id)}

    async def config(self, streamer: str) -> dict:
        ref = parse_streamer_ref(streamer)
        found = await self.repo.streamer_by_slug(ref.slug) if ref is not None and ref.slug else None
        if found is None or found["status"] != "active":  # unknown, pending and rejected look the same (D3)
            raise SecurityError(404, "Streamer not found", "streamer_not_found")
        app = self.apps.resolve(found["pusher_group"])
        if app is None:
            raise SecurityError(503, "Realtime is not available", "pusher_not_configured")
        return {"key": app.key, "cluster": app.cluster, "auth_endpoint": AUTH_ENDPOINT}
