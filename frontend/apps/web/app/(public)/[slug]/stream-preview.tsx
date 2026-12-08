"use client";

import { useEffect, useRef, useState } from "react";
import { AlertBox } from "../../(overlay)/obs/alerts/alerts";
import type { Kind } from "./kinds";

/** What the viewer has drafted so far; nothing here is sent anywhere. */
export type Draft = {
  name: string;
  amount: number;
  currency: string;
  kind: Kind;
  message: string;
  /** A local object URL of the chosen picture (media kind), or null. */
  picture: string | null;
  /** The message is read aloud for this amount (the creator's TTS minimum). */
  spoken: boolean;
  /** No amount typed yet: `amount` is the kind's minimum, shown as an example. */
  example: boolean;
};

// The OBS alert's kind line for each donation kind (obs/alerts/alerts.tsx KIND): a message with no audio of its own is
// "silence"; AI sounds are made after the payment, so the preview shows the alert without one.
const ALERT_KIND: Record<Kind, (d: Draft) => string> = {
  text: (d) => (d.spoken ? "tts" : "silence"),
  voice: () => "voice",
  hypersound: () => "hypersound",
  media: () => "silence",
  ai_sfx: () => "silence",
  ai_music: () => "silence",
};

/** OBS draws the alert on a 1920x1080 browser source (OverlayFrame: 16 px padding, box centred at the top). */
const STAGE_W = 1920;
const STAGE_H = 1080;
/** Below this the alert's text would be unreadable (under ~10 px), so the alert alone is enlarged and the caption says so. */
const READABLE = 0.55;

/**
 * "This is how it looks on stream" (the website's Creator Edition StreamPreview at 57a072f119, row B8): the same
 * AlertBox OBS draws, on a 1920x1080 stage scaled to the frame's width, so it keeps the proportions it has in OBS.
 * The frame may be lower than 16:9 (a CSS max-height): the stage is then cropped at the bottom, never squeezed.
 * `draft` null: the scene without an alert (while a payment is checked, nothing built from an empty draft is shown).
 * Settings: the creator's colour from the public API; its alert size is not public, so the neutral default (1) is used.
 */
export function StreamPreview({
  draft,
  brandColor,
  background,
  className,
}: {
  draft: Draft | null;
  brandColor: string | null;
  background: string | null;
  className?: string;
}) {
  const frame = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(0);
  useEffect(() => {
    const el = frame.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(([entry]) => setWidth(entry?.contentRect.width ?? 0));
    observer.observe(el);
    return () => observer.disconnect();
  }, []);
  const scale = width / STAGE_W;
  const enlarge = scale > 0 && scale < READABLE ? READABLE / scale : 1;
  return (
    <figure className="m-0 space-y-2">
      <div
        ref={frame}
        className={`hc-stage relative aspect-video w-full overflow-hidden rounded-[10px] border border-border/70 ${className ?? ""}`}
        style={{ "--hc-brand": brandColor ?? "#b8702f" } as React.CSSProperties}
        aria-hidden="true"
      >
        {background && (
          // eslint-disable-next-line @next/next/no-img-element -- remote creator images; width/height prevent layout shift
          <img
            src={background}
            alt=""
            width={1920}
            height={1080}
            fetchPriority="high"
            className="absolute inset-0 size-full object-cover opacity-80"
          />
        )}
        {draft && (
          <div
            className="absolute left-0 top-0 p-4 text-foreground"
            style={{
              width: STAGE_W,
              height: STAGE_H,
              transform: `scale(${scale})`,
              transformOrigin: "top left",
              visibility: width ? "visible" : "hidden", // not drawn at the wrong size before the frame is measured
            }}
          >
            <div style={{ transform: `scale(${enlarge})`, transformOrigin: "top center" }}>
              <AlertBox
                alert={{
                  id: "preview",
                  name: draft.name || "You",
                  amount: draft.amount,
                  currency: draft.currency,
                  message: draft.kind === "text" ? draft.message || null : null,
                  kind: ALERT_KIND[draft.kind](draft),
                  hasPicture: !!draft.picture,
                }}
                picture={draft.picture}
                settings={{ brand_color: brandColor, alert_box_scale: null }}
                guide={false}
              />
            </div>
          </div>
        )}
      </div>
      <figcaption className="text-xs text-muted-foreground">
        {!draft
          ? "On stream: alerts from viewers appear over this scene."
          : `On stream: your draft as the alert would show it${enlarge > 1 ? ", enlarged here to be readable" : ""}.` +
            (draft.example ? " The amount is an example until you enter one." : "") +
            " Nothing is sent until you pay."}
      </figcaption>
    </figure>
  );
}
