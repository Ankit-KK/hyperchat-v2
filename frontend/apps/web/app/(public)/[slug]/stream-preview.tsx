"use client";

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

/**
 * "This is how it looks on stream" (the website's Creator Edition StreamPreview at 57a072f119, row B8): the same
 * AlertBox OBS draws, with the viewer's own draft over the creator's picture, so the preview cannot show anything
 * the overlay would not. Settings: the creator's colour from the public API; its alert size is not public, so the
 * neutral default (1) is used.
 */
export function StreamPreview({
  draft,
  brandColor,
  background,
}: {
  draft: Draft;
  brandColor: string | null;
  background: string | null;
}) {
  return (
    <figure className="m-0 space-y-2">
      <div
        className="relative aspect-video w-full overflow-hidden rounded-[10px] border border-border/70 bg-[#1a1714]"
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
        <div className="relative p-[4%] text-foreground">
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
      <figcaption className="text-xs text-muted-foreground">
        On stream: your draft as the alert would show it. Nothing is sent until you pay.
      </figcaption>
    </figure>
  );
}
