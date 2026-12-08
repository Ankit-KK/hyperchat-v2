/**
 * The message kinds and their rules, kept out of the client modules so the server-rendered page (the pricing card)
 * and the form use the same ones.
 */
import type { Creator, Pricing } from "./creator";

/** The platform's picture cap (backend/app/uploads/media.py MEDIA_MAX_BYTES). */
export const MEDIA_MAX_BYTES = 10 * 1024 * 1024;

/** The creator's picture limit, capped by the platform's (media_limit_bytes); 0 means pictures are off. */
export function mediaLimitBytes(creator: Creator): number {
  const mb = creator.media_max_file_size_mb;
  return mb == null ? MEDIA_MAX_BYTES : Math.min(MEDIA_MAX_BYTES, Math.floor(mb * 1024 * 1024));
}

/** What a donor sends with the payment. */
export type Kind = "text" | "voice" | "media" | "hypersound" | "ai_sfx" | "ai_music";

/** The owner's own short names (2026-12-08), the same in the tabs, the review and the price list. */
export const KIND_LABELS: Record<Kind, string> = {
  text: "Text",
  voice: "Voice",
  media: "Media",
  hypersound: "HyperSound",
  ai_sfx: "AI Sound",
  ai_music: "AI Music",
};

/** The kinds this creator takes: the API refuses the others (403), so they are never offered. */
export function kindsFor(creator: Creator): Kind[] {
  return [
    "text",
    "voice", // no creator switch: the creator's voice tiers set its length
    ...(creator.media_upload_enabled && mediaLimitBytes(creator) > 0 ? (["media"] as const) : []),
    ...(creator.hypersound_enabled ? (["hypersound"] as const) : []),
    ...(creator.ai_sfx_enabled ? (["ai_sfx"] as const) : []),
    ...(creator.ai_music_enabled ? (["ai_music"] as const) : []),
  ];
}

export function minimumFor(prices: Pricing, kind: Kind): number {
  return {
    text: prices.min_text,
    voice: prices.min_voice,
    media: prices.min_media,
    hypersound: prices.min_hypersound,
    ai_sfx: prices.min_ai_sfx,
    ai_music: prices.min_ai_music,
  }[kind];
}
