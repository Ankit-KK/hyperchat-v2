"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";
import { connectPusher, type LiveChannel, type LiveState } from "../../../lib/pusher";
import { overlayApi, takeToken, type ObsSession, type OverlayApi } from "./overlay-api";

/**
 * What every OBS view shares: the token (overlay-api.ts), the token's session (its creator and its own channel names),
 * a transparent page, and live updates. A view re-reads its state from the API after every (re)subscription and,
 * while not live, every POLL_MS; events in between are applied as they come. On stream nothing is ever shown for a
 * failure: only a missing, malformed or refused link says so, because that is what the creator sees while setting up.
 */
export const POLL_MS = 60_000; // per token the API allows 30 session and 60 overlay reads a minute (obs/service.py)
const SESSION_RETRY_MS = 30_000;
const BAD_LINK = "This OBS link does not work. Copy a new one from your HyperChat dashboard.";

export type Obs =
  { kind: "starting" } | { kind: "bad-link" } | { kind: "ready"; api: OverlayApi; session: ObsSession };

export function useObs(): Obs {
  const [obs, setObs] = useState<Obs>({ kind: "starting" });
  useEffect(() => {
    const token = takeToken();
    let live = true;
    let retry: ReturnType<typeof setTimeout> | undefined;
    if (!token) {
      queueMicrotask(() => live && setObs({ kind: "bad-link" }));
      return () => void (live = false);
    }
    const api = overlayApi(token);
    async function start() {
      const r = await api.session();
      if (!live) return;
      if (r.ok) return setObs({ kind: "ready", api, session: r.data });
      if (r.error.kind === "unauthorized") return setObs({ kind: "bad-link" }); // revoked, expired or unknown
      retry = setTimeout(() => void start(), SESSION_RETRY_MS); // no answer, 429 or 503: quietly later
    }
    void start();
    return () => {
      live = false;
      clearTimeout(retry);
    };
  }, []);
  return obs;
}

/**
 * Live updates for a ready view: `channels` from the session, `reread` after each subscription and while not live,
 * `onEvent` for each event. The callbacks may change between renders without reconnecting.
 */
export function useLive(
  obs: Obs,
  channels: (api: OverlayApi, session: ObsSession) => LiveChannel[],
  reread: () => void,
  onEvent: (channel: string, event: string, data: unknown) => void,
) {
  const latest = useRef({ channels, reread, onEvent });
  useEffect(() => {
    latest.current = { channels, reread, onEvent };
  });
  useEffect(() => {
    if (obs.kind !== "ready") return;
    let state: LiveState = "off";
    const poll = setInterval(() => state !== "live" && latest.current.reread(), POLL_MS);
    const realtime = obs.session.realtime;
    const stop = realtime
      ? connectPusher({
          client: "hyperchat-overlay",
          setup: async () => ({
            key: realtime.key,
            cluster: realtime.cluster,
            channels: latest.current.channels(obs.api, obs.session),
          }),
          onState: (next) => void (state = next),
          onSubscribed: () => latest.current.reread(),
          onEvent: (channel, event, data) => latest.current.onEvent(channel, event, data),
        })
      : () => undefined;
    latest.current.reread(); // the first state, before (or without) realtime
    return () => {
      clearInterval(poll);
      stop();
    };
  }, [obs]);
}

/** Drops an event seen before (Pusher may deliver twice) and a truncated payload (the caller re-reads instead). */
export function useFresh() {
  const seen = useRef(new Set<string>());
  return (data: unknown): data is Record<string, unknown> => {
    if (!data || typeof data !== "object") return false;
    const id = (data as { event_id?: unknown }).event_id;
    if (typeof id === "string") {
      if (seen.current.has(id)) return false;
      seen.current.add(id);
      if (seen.current.size > 200) seen.current = new Set([id]);
    }
    return (data as { truncated?: unknown }).truncated !== true;
  };
}

/** A transparent page for an OBS Browser Source; the root layout's background is the website's. */
export function OverlayFrame({ obs, label, children }: { obs: Obs; label: string; children?: ReactNode }) {
  useEffect(() => {
    const { documentElement: html, body } = document;
    html.style.background = "transparent";
    body.style.background = "transparent";
  }, []);
  return (
    <main aria-label={label} className="min-h-screen overflow-hidden bg-transparent p-4 text-white">
      {obs.kind === "bad-link" ? (
        <p className="w-fit rounded-md bg-black/70 px-3 py-2 text-sm">{BAD_LINK}</p>
      ) : (
        obs.kind === "ready" && children
      )}
    </main>
  );
}
