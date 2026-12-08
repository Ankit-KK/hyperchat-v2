"use client";

import { useState, type ReactNode } from "react";
import type { Creator, Pricing } from "./creator";
import { DonatePanel } from "./donate-panel";
import { StreamPreview, type Draft } from "./stream-preview";

/**
 * The creator page as one scene (owner's layout brief, 2026-12-08; Creator Edition direction): the identity, the
 * on-stream preview and the form share the first screen on desktop; on phones the identity and the form's heading are
 * one row, the form comes first and the preview moves into the review sheet. One form in the DOM at every size, so a
 * draft survives rotation and resizing; the preview only reads the draft the form reports (null: no alert is drawn).
 */
export function CreatorScene({
  creator,
  pricing,
  accent,
  background,
  identity,
  more,
}: {
  creator: Creator;
  pricing: Pricing | null;
  accent: string;
  background: string | null;
  identity: ReactNode;
  more: ReactNode;
}) {
  const [draft, setDraft] = useState<Draft | null>(null);
  return (
    <div className="hc-scene">
      <div className="hc-scene-id">{identity}</div>
      <div className="hc-scene-stage">
        <StreamPreview draft={draft} brandColor={creator.brand_color} background={background} />
      </div>
      <section aria-labelledby="send-heading" className="hc-scene-form">
        {/* Phones: the identity row already says "Send to {name}", so this heading is for screen readers only there. */}
        <h2 id="send-heading" className="text-[clamp(1.25rem,2.4vw,2rem)] leading-tight phone:sr-only">
          Send an interaction
        </h2>
        <p className="mt-1 hidden text-sm text-muted-foreground roomy:block">
          It appears live on {creator.name}&apos;s stream.
        </p>
        <DonatePanel
          creator={creator}
          pricing={pricing}
          accent={accent}
          background={background}
          onDraft={setDraft}
        />
      </section>
      <div className="hc-scene-more">{more}</div>
    </div>
  );
}
