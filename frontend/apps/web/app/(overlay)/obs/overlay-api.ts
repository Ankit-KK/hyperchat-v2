"use client";

import { createApiClient, type ApiResult, type Schemas } from "@hyperchat/api-client";
import { API_BASE_URL } from "../../../lib/api";
import type { LiveChannel } from "../../../lib/pusher";

/**
 * The overlay host's API calls (phase 4). An OBS link carries its token in the URL #fragment, which the browser never
 * sends: it is read once, kept in memory only, and sent as x-obs-token. In a normal browser the fragment then leaves
 * the address bar; inside OBS (window.obsstudio, set by obs-browser before page scripts run) it stays, because OBS
 * reloads the page's current URL on a refresh and there is no address bar to hide it from. Never a query
 * string, a log or browser storage. Every call is `credentials: "omit"`: the API answers the overlay origin without
 * cookies (public CORS tier), and a session cookie next to a token is refused (two_credentials). The OBS answers are
 * untyped dicts in the OpenAPI document, so they are typed here from backend/app/obs/service.py.
 */
export type ObsSession = {
  streamer: { slug: string; name: string };
  realtime: {
    key: string;
    cluster: string;
    channels: { alerts: string; audio: string; settings: string; leaderboard: string };
  } | null;
};
/** backend/app/realtime/outbox.py OVERLAY_SETTINGS (GET /obs/overlay-config and settings-updated). */
export type OverlaySettings = {
  brand_color: string | null;
  alert_box_scale: number | null;
  alert_overlay_id: number;
  leaderboard_overlay_id: number;
  goal_overlay_id: number;
  overlay_adjust_mode: boolean;
  leaderboard_widget_enabled: boolean;
  leaderboard_bg_enabled: boolean;
};
export type Leaderboard = { enabled: boolean; top_donor: { name: string; total_amount_inr: number } | null };
export type Goal = Schemas["Goal"];

const TOKEN = /^obs_[0-9a-f]{64}$|^[A-Za-z0-9_-]{16,200}$/; // backend/app/obs/static/player.js
let taken: string | null | undefined; // read once per page load: a second effect run finds the fragment gone

/** The token from #token=…; outside OBS the fragment then leaves the address bar. null when missing or malformed. */
export function takeToken(): string | null {
  if (taken !== undefined) return taken;
  const value = new URLSearchParams(window.location.hash.slice(1)).get("token") ?? "";
  const inObs = "obsstudio" in window; // OBS refreshes reload the current URL: the token must survive them
  if (window.location.hash && !inObs) window.history.replaceState(null, "", window.location.pathname);
  taken = TOKEN.test(value) ? value : null;
  return taken;
}
/** Tests only: forget the token read on this page load. */
export const forgetToken = () => (taken = undefined);

const omit = { credentials: "omit" as const };
const cast = <T>(r: ApiResult<unknown>) => r as ApiResult<T>;

export function overlayApi(token: string) {
  const api = createApiClient({
    baseUrl: API_BASE_URL,
    init: { headers: { "x-obs-token": token }, cache: "no-store" },
  });
  // The public goal is read without the token: it never goes where it is not needed.
  const anon = createApiClient({ baseUrl: API_BASE_URL, init: { cache: "no-store" } });
  return {
    session: async () => cast<ObsSession>(await api.get("/api/v1/obs/session", omit)),
    settings: async () => cast<OverlaySettings>(await api.get("/api/v1/obs/overlay-config", omit)),
    leaderboard: async () => cast<Leaderboard>(await api.get("/api/v1/obs/leaderboard", omit)),
    goal: (slug: string) => anon.get("/api/v1/public/streamers/{slug}/goal", { ...omit, params: { slug } }),
    /**
     * The signed donor picture of an alert playing now (backend PR #307), or null for any refusal or no answer.
     * shortcut: hand-typed and sent with fetch, because that route is not in this stack's generated client yet; use
     * the typed client once #307 is merged and the stack is rebased.
     */
    picture: async (donationId: string): Promise<string | null> => {
      try {
        const r = await fetch(
          `${API_BASE_URL}/api/v1/obs/donations/${encodeURIComponent(donationId)}/picture`,
          {
            method: "POST",
            headers: { "x-obs-token": token, accept: "application/json" },
            credentials: "omit",
            cache: "no-store",
            signal: AbortSignal.timeout(10_000),
          },
        );
        if (!r.ok) return null;
        const body: unknown = await r.json();
        const url = (body as { media_url?: unknown })?.media_url;
        return typeof url === "string" && url.startsWith("https://") ? url : null;
      } catch {
        return null;
      }
    },
    /** A private overlay channel of this token's own (the names come from the session). */
    channel: (name: string): LiveChannel => ({
      name,
      authorize: async (socketId) => {
        const r = cast<{ auth?: unknown }>(
          await api.post("/api/v1/realtime/pusher/auth", { socket_id: socketId, channel_name: name }, omit),
        );
        return r.ok && typeof r.data.auth === "string" ? r.data.auth : null;
      },
    }),
  };
}
export type OverlayApi = ReturnType<typeof overlayApi>;

/** Stored text is entity-encoded by the API (payments/rules.py sanitize); shown as plain text, never as HTML. */
export const plain = (text: string) =>
  text
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&#x27;/g, "'")
    .replace(/&amp;/g, "&");

/** A creator colour only as #rrggbb; anything else falls back to HyperChat's own. */
export const colour = (value: unknown) =>
  typeof value === "string" && /^#[0-9a-fA-F]{6}$/.test(value) ? value : "#c8743a";

export const money = (amount: number, currency: string) => {
  try {
    return new Intl.NumberFormat("en-IN", { style: "currency", currency, maximumFractionDigits: 2 }).format(
      amount,
    );
  } catch {
    return `${currency} ${amount}`;
  }
};
