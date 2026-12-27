"""Q-126: a creator whose account signs in with Google confirms with a FRESH Google sign-in before an OBS link is shown
again (owner, 2026-12-16 and 2026-12-20). A Google browser session alone never counts: Google offers no forced
re-authentication, so the ID token's auth_time (when the person last signed in to Google) must be at most 5 minutes
old, asked for with OpenID Connect's claims request (Google's "session age claims" setting on the client).

  start     GET  /api/v1/dashboard/streamers/{streamer}/obs-tokens/confirm/google   (the owner, signed in)
            -> Google, with a new state, nonce and PKCE verifier and the claims request; they and the user, session
               and creator are in a signed, 10-minute, HttpOnly cookie on the callback's path only
  callback  GET  /api/v1/dashboard/obs-links/google/callback
            -> the ID token is verified as for sign-in (one verifier: app.auth.google); then auth_time must be an
               integer, not in the future beyond 60 s and not older than 300 s; the Google subject must be the one
               linked to the account that owns the creator, with the session still live. A pass sets the confirmation:
               signed, 5 minutes, HttpOnly, SameSite=Strict, sent only to the dashboard's creator routes.
  reveal    spends the confirmation inside the reveal's own transaction (public.request_nonces: once), bound to the
            same user, session, creator and Google subject, and only while auth_time is still at most 300 s old.

Missing, invalid, future-dated or stale auth_time refuses; so does every other mismatch. Nothing here logs a token,
a cookie or an e-mail address: reason codes and ids only. Off unless Settings.obs_link_google_confirm_enabled.
"""

import secrets
import time

AUTH_TIME_MAX_AGE = 300  # seconds (owner, Q-126 D2)
CLOCK_SKEW = 60  # seconds an auth_time may be ahead of this server's clock
STATE_SECONDS = 600
CONFIRM_SECONDS = 300
CLAIMS = {"id_token": {"auth_time": {"essential": True}}}
STATE_COOKIE = "hc_obs_google_state"
CONFIRM_COOKIE = "hc_obs_confirm"
CALLBACK_PATH = "/api/v1/dashboard/obs-links/google/callback"
CONFIRM_PATH = "/api/v1/dashboard/streamers"  # every creator's reveal route, nothing else
NONCE_PREFIX = "obs-link-confirm:"


def auth_time_problem(auth_time, now: float) -> str | None:
    """None when auth_time proves a Google sign-in within the last 5 minutes; otherwise the refusal's reason."""
    if auth_time is None:
        return "auth_time_missing"
    if type(auth_time) is not int or auth_time <= 0:
        return "auth_time_invalid"
    if auth_time > now + CLOCK_SKEW:
        return "auth_time_in_future"
    if auth_time < now - AUTH_TIME_MAX_AGE:
        return "auth_time_stale"
    return None


def new_confirmation(user_id: str, session_id: str, streamer_id: str, subject: str, auth_time: int) -> dict:
    return {"j": secrets.token_urlsafe(24), "u": user_id, "x": session_id, "c": streamer_id, "g": subject,
            "t": auth_time}


def confirmation_problem(conf: dict | None, user_id: str, session_id: str, streamer_id: str,
                         now: float | None = None) -> str | None:
    """None when this (already signature-checked) confirmation is for exactly this user, session and creator and its
    auth_time is still fresh; otherwise the refusal's reason. Spending it is the reveal transaction's job."""
    if conf is None:
        return "google_confirmation_required"
    if not all(isinstance(conf.get(k), str) and conf.get(k) for k in ("j", "u", "x", "c", "g")):
        return "confirmation_invalid"
    if (conf["u"], conf["x"], conf["c"]) != (user_id, session_id, streamer_id):
        return "confirmation_not_yours"
    return auth_time_problem(conf.get("t"), time.time() if now is None else now)
