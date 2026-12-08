"use client";

import { creatorApi } from "./creator-api";

/**
 * A minimal Pusher client (protocol 7) for one private dashboard channel: connect, authorize the channel through the
 * API (session + CSRF), subscribe, answer pings, and report the dashboard's two events. It only says "something
 * changed": the caller then reloads from the API, which stays the authority. Without it (not configured, blocked,
 * dropped) the caller polls and offers a manual refresh.
 * shortcut: no presence channels, no client events, no buffering; add pusher-js if the dashboard ever needs those.
 */
export type LiveState = "off" | "connecting" | "live";
export const LIVE_EVENTS = new Set(["new-donation", "donation-updated"]); // backend/app/realtime/outbox.py
const RETRY_MS = [5_000, 10_000, 30_000, 60_000];

export function connectLive(
  creatorId: string,
  onChange: () => void,
  onState: (state: LiveState) => void,
  Socket: typeof WebSocket = WebSocket,
): () => void {
  let stopped = false;
  let socket: WebSocket | null = null;
  let retry: ReturnType<typeof setTimeout> | undefined;
  let attempts = 0;

  /** Off for now, and another try later (at most once a minute): a dropped network must not end live updates. */
  function later() {
    onState("off");
    if (stopped) return;
    retry = setTimeout(() => void open(), RETRY_MS[Math.min(attempts++, RETRY_MS.length - 1)]);
  }

  async function open() {
    if (stopped) return;
    onState("connecting");
    const config = await creatorApi.realtime(creatorId);
    if (stopped) return;
    if (!config.ok) return later(); // 503 (not configured) or a failed read: try again later; the caller polls
    const { key, cluster, channel } = config.data;
    if (!/^[A-Za-z0-9]+$/.test(key) || !/^[a-z0-9-]+$/.test(cluster)) return later();
    const ws = new Socket(
      `wss://ws-${cluster}.pusher.com/app/${key}?protocol=7&client=hyperchat-dashboard&version=1.0&flash=false`,
    );
    socket = ws;
    ws.onmessage = (message) => void handle(ws, channel, String(message.data));
    ws.onclose = () => {
      if (socket !== ws) return;
      socket = null;
      later();
    };
  }

  async function handle(ws: WebSocket, channel: string, raw: string) {
    let msg: { event?: string; channel?: string; data?: unknown };
    try {
      msg = JSON.parse(raw);
    } catch {
      return;
    }
    const data = typeof msg.data === "string" ? safeParse(msg.data) : msg.data;
    if (msg.event === "pusher:connection_established") {
      const socketId = (data as { socket_id?: unknown })?.socket_id;
      if (typeof socketId !== "string") return ws.close();
      const auth = await creatorApi.pusherAuth(socketId, channel);
      if (stopped || socket !== ws) return;
      if (!auth.ok || typeof auth.data.auth !== "string") return ws.close();
      ws.send(JSON.stringify({ event: "pusher:subscribe", data: { channel, auth: auth.data.auth } }));
    } else if (msg.event === "pusher_internal:subscription_succeeded" && msg.channel === channel) {
      attempts = 0;
      onState("live");
      onChange(); // whatever happened while not subscribed (a first connect or a reconnect) is read once
    } else if (msg.event === "pusher:ping") {
      ws.send(JSON.stringify({ event: "pusher:pong", data: {} }));
    } else if (msg.channel === channel && msg.event && LIVE_EVENTS.has(msg.event)) {
      onChange();
    }
  }

  void open();
  return () => {
    stopped = true;
    clearTimeout(retry);
    socket?.close();
    socket = null;
  };
}

function safeParse(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}
