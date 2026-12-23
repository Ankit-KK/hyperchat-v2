"use client";

import { useEffect, useRef, useState } from "react";
import { OverlayFrame, useFresh, useLive, useObs } from "../overlay";
import { colour, money, plain, type OverlaySettings } from "../overlay-api";

/**
 * The alerts overlay: what plays now, from the token's own alerts channel. `audio-now-playing` is sent when the API's
 * audio player (/obs/player, decision D2, its own Browser Source) starts an item; `vaani-celebration` on payment. The
 * look follows the creator's colour, alert size and positioning guides (overlay settings, live). One default style:
 * the numbered legacy styles (alert_overlay_id) are not rebuilt here. The event carries identifiers only: when the
 * donation has a picture, the text shows at once and the picture is added when POST /obs/donations/{id}/picture signs
 * it; a refusal or no answer leaves a text-only alert.
 * An alert that started before this overlay was connected is read once after each subscription and shown like a live one
 * (docs/obs-alert-recovery.md).
 * shortcut: no end event or duration exists, so an alert shows SHOW_MS or until the next one; use the item's length
 * if the API ever sends it.
 */
export const SHOW_MS = 10_000;
const KIND: Record<string, string> = {
  tts: "Message",
  voice: "Voice message",
  hypersound: "HyperSound",
  silence: "Message", // a message with no audio of its own (backend realtime/payloads.py AUDIO_KINDS)
};

/** The last alert shown in this OBS source, so a reload does not show it again: a random event id, never the token. */
const LAST_SHOWN = "hyperchat-last-alert";
const lastShown = {
  get: () => {
    try {
      return sessionStorage.getItem(LAST_SHOWN);
    } catch {
      return null; // storage is blocked: a reload may repeat an alert
    }
  },
  set: (id: string) => {
    try {
      sessionStorage.setItem(LAST_SHOWN, id);
    } catch {
      // as above
    }
  },
};

export type Alert = {
  id: string;
  name: string;
  amount: number;
  currency: string;
  message: string | null;
  kind: string;
  /** The donation has a picture of its own: the event only says so, the address is asked for. */
  hasPicture: boolean;
};

function alertFrom(event: string, data: Record<string, unknown>): Alert | null {
  const d = (event === "audio-now-playing" ? data.donation : data) as Record<string, unknown> | undefined;
  if (!d || typeof d.name !== "string" || typeof d.amount !== "number" || typeof d.currency !== "string")
    return null;
  return {
    id: String(d.id ?? d.donation_id ?? data.event_id),
    name: d.name,
    amount: d.amount,
    currency: d.currency,
    message: typeof d.message === "string" ? d.message : null,
    kind: event === "vaani-celebration" ? "celebration" : String(d.kind ?? ""),
    // SRP-RAW-URLS: has_media replaces the stored address; an API from before that change still sends media_url.
    hasPicture:
      event === "audio-now-playing" &&
      typeof d.id === "string" &&
      (d.has_media === true || typeof d.media_url === "string"),
  };
}

export function AlertsOverlay() {
  const obs = useObs();
  const fresh = useFresh();
  const [settings, setSettings] = useState<OverlaySettings | null>(null);
  const [alert, setAlert] = useState<Alert | null>(null);
  const [picture, setPicture] = useState<{ id: string; url: string } | null>(null);
  const hide = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => clearTimeout(hide.current), []);
  const shows = useRef(0);

  function show(event: string, data: Record<string, unknown>) {
    const next = alertFrom(event, data);
    const id = data.event_id;
    if (!next || (typeof id === "string" && id === lastShown.get())) return; // shown before a reload
    shows.current += 1;
    if (typeof id === "string") lastShown.set(id);
    setAlert(next);
    if (next.hasPicture && obs.kind === "ready")
      void obs.api.picture(next.id).then((url) => url && setPicture({ id: next.id, url }));
    clearTimeout(hide.current);
    hide.current = setTimeout(() => setAlert(null), SHOW_MS);
  }

  async function recover() {
    if (obs.kind !== "ready") return;
    const before = shows.current;
    const r = await obs.api.currentAlert();
    const missed = r.ok ? r.data.alert : null;
    // A live alert that came in meanwhile is the newer one.
    if (!missed || shows.current !== before) return;
    const data: unknown = missed.data;
    if (fresh(data)) show(missed.event, data);
  }

  useLive(
    obs,
    (api, session) =>
      (session.realtime ? [session.realtime.channels.alerts, session.realtime.channels.settings] : []).map(
        api.channel,
      ),
    () => {
      if (obs.kind !== "ready") return;
      void obs.api.settings().then((r) => r.ok && setSettings(r.data));
      void recover();
    },
    (_channel, event, data) => {
      if (!fresh(data)) return;
      if (event === "settings-updated")
        return setSettings((s) => ({ ...(s ?? {}), ...data }) as OverlaySettings);
      if (event !== "audio-now-playing" && event !== "vaani-celebration") return;
      show(event, data);
    },
  );

  const sample: Alert = {
    id: "guide",
    name: "Viewer name",
    amount: 100,
    currency: "INR",
    message: "Alerts appear here.",
    kind: "tts",
    hasPicture: false,
  };
  const shown = alert ?? (settings?.overlay_adjust_mode ? sample : null);
  return (
    <OverlayFrame obs={obs} label="HyperChat alerts">
      {shown && (
        <AlertBox
          alert={shown}
          picture={alert && picture?.id === alert.id ? picture.url : null}
          settings={settings}
          guide={!alert}
        />
      )}
    </OverlayFrame>
  );
}

export function AlertBox({
  alert,
  picture,
  settings,
  guide,
}: {
  alert: Alert;
  picture: string | null;
  settings: OverlaySettings | null;
  guide: boolean;
}) {
  const accent = colour(settings?.brand_color);
  const scale =
    typeof settings?.alert_box_scale === "number" && settings.alert_box_scale > 0
      ? settings.alert_box_scale
      : 1;
  return (
    <div className="flex justify-center">
      <section
        aria-live="polite"
        style={{
          borderColor: accent,
          transform: `scale(${Math.min(scale, 2)})`,
          transformOrigin: "top center",
        }}
        className={`w-full max-w-md rounded-xl border-4 bg-black/75 px-5 py-4 text-center shadow-lg ${guide ? "border-dashed" : ""}`}
      >
        {guide && <p className="mb-1 text-xs uppercase tracking-wide opacity-80">Positioning guide</p>}
        {picture && (
          // eslint-disable-next-line @next/next/no-img-element -- a 120-second signed bucket URL, not an optimisable asset
          <img src={picture} alt="" className="mx-auto mb-2 max-h-40 max-w-full rounded-md" />
        )}
        <p className="text-2xl font-bold" style={{ color: accent }}>
          {plain(alert.name)} sent {money(alert.amount, alert.currency)}
        </p>
        {KIND[alert.kind] && <p className="text-sm opacity-80">{KIND[alert.kind]}</p>}
        {alert.kind === "celebration" && <p className="text-sm opacity-80">Thank you!</p>}
        {alert.message && <p className="mt-2 break-words text-lg">{plain(alert.message)}</p>}
      </section>
    </div>
  );
}
