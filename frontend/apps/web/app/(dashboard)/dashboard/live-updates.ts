"use client";

import { connectPusher, type LiveState } from "../../../lib/pusher";
import { creatorApi } from "./creator-api";

/**
 * Live dashboard updates: this session's own private channel (GET .../realtime), authorized through the API (session
 * + CSRF). It only says "something changed": the caller then reloads from the API, which stays the authority. Without
 * it (not configured, blocked, dropped) the caller polls and offers a manual refresh. The client is lib/pusher.ts.
 */
export type { LiveState };
export const LIVE_EVENTS = new Set(["new-donation", "donation-updated"]); // backend/app/realtime/outbox.py

export function connectLive(
  creatorId: string,
  onChange: () => void,
  onState: (state: LiveState) => void,
  Socket: typeof WebSocket = WebSocket,
): () => void {
  return connectPusher({
    client: "hyperchat-dashboard",
    Socket,
    onState,
    setup: async () => {
      const config = await creatorApi.realtime(creatorId);
      if (!config.ok) return null; // 503 (not configured) or a failed read: tried again later; the caller polls
      const { key, cluster, channel } = config.data;
      return {
        key,
        cluster,
        channels: [
          {
            name: channel,
            authorize: async (socketId) => {
              const auth = await creatorApi.pusherAuth(socketId, channel);
              return auth.ok && typeof auth.data.auth === "string" ? auth.data.auth : null;
            },
          },
        ],
      };
    },
    onSubscribed: onChange, // whatever happened while not subscribed (a first connect or a reconnect) is read once
    onEvent: (_channel, event) => LIVE_EVENTS.has(event) && onChange(),
  });
}
