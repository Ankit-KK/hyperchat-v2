import type { Schemas } from "@hyperchat/api-client";
import { notFound } from "next/navigation";
import { cache } from "react";
import { creatorTag, serverApi } from "../../../lib/api";
import { isMarketingName } from "../../../lib/marketing";

export type Creator = Schemas["PublicStreamer"];
export type Pricing = Schemas["Pricing"];
export type Goal = Schemas["Goal"];

/** The canonical host (owner decision R3): creator pages are always canonical on the apex. */
export const SITE_ORIGIN = "https://hyperchat.space";

// The API's slug rule (backend/app/public/service.py): anything else cannot be a creator, so the API is not asked.
export const SLUG = /^[a-z0-9][a-z0-9_-]{0,63}$/;

/** Thrown when the API cannot answer (network, timeout, 5xx): the page shows "unavailable", never "not found". */
export class CreatorUnavailable extends Error {}

/**
 * One API call per request, shared by generateMetadata, the page and the Open Graph image. The API serves active
 * creators only and answers 404 for every other one, so it alone decides what exists.
 */
export const loadCreator = cache(async (slug: string): Promise<Creator> => {
  // A marketing name is forwarded to the website before it gets here; never treat one as a creator either way.
  if (!SLUG.test(slug) || isMarketingName(slug)) notFound();
  const read = (fresh: boolean) =>
    serverApi({ fresh, tags: [creatorTag(slug)] }).get("/api/v1/public/streamers/{slug}", {
      params: { slug },
    });
  let result = await read(false);
  if (
    result.ok &&
    [result.data.brand_logo_url, result.data.background_url].some((url) => signedUrlExpired(url))
  ) {
    result = await read(true); // a long-stale cache entry: its signed pictures no longer load
  }
  if (result.ok) return result.data;
  if (result.error.kind === "http" && result.error.status === 404) notFound();
  throw new CreatorUnavailable(`creator page unavailable: ${result.error.error}`);
});

/** Pricing and goal are extras: when either call fails the page still renders, without that section. */
export async function loadExtras(slug: string): Promise<{ pricing: Pricing | null; goal: Goal | null }> {
  const api = serverApi({ tags: [creatorTag(slug)] });
  const [pricing, goal] = await Promise.all([
    api.get("/api/v1/public/streamers/{slug}/pricing", { params: { slug } }),
    api.get("/api/v1/public/streamers/{slug}/goal", { params: { slug } }),
  ]);
  return { pricing: pricing.ok ? pricing.data : null, goal: goal.ok && goal.data.active ? goal.data : null };
}

/** True for a signed media URL (`X-Amz-Date` + `X-Amz-Expires`) that has expired or expires within a minute. */
export function signedUrlExpired(url: string | null | undefined, now: number = Date.now()): boolean {
  const date = /[?&]X-Amz-Date=(\d{4})(\d\d)(\d\d)T(\d\d)(\d\d)(\d\d)Z/.exec(url ?? "");
  const life = /[?&]X-Amz-Expires=(\d+)/.exec(url ?? "");
  if (!date || !life) return false;
  const [, y, mo, d, h, mi, s] = date.map(Number);
  return now >= Date.UTC(y!, mo! - 1, d!, h!, mi!, s!) + (Number(life[1]) - 60) * 1000;
}

/**
 * An image the page may load: absolute https only. A legacy `/assets/...` path (the old site's bundle, now the
 * marketing website's) or anything else gets the placeholder instead.
 */
export function imageSrc(url: string | null | undefined): string | null {
  return url && /^https:\/\/[^/]/i.test(url) ? url : null;
}

/**
 * The picture the server itself fetches for the share card (next/og): only one under the platform's media base,
 * `HYPERCHAT_MEDIA_BASE_URL` (the bucket's S3 address, `https://<account>.r2.cloudflarestorage.com/<bucket>`, where
 * the API's signed picture URLs point), so a creator-set URL never makes the server fetch another
 * host (security audit 2026-11-26). Unset or not https: no picture, and the card draws the initial instead.
 */
export function ogImageSrc(
  url: string | null | undefined,
  base: string | undefined = process.env.HYPERCHAT_MEDIA_BASE_URL,
): string | null {
  const src = imageSrc(url);
  const prefix = base ? `${base.replace(/\/+$/, "")}/` : "";
  return src && /^https:\/\/[^/]+\//i.test(prefix) && src.startsWith(prefix) ? src : null;
}

/**
 * The share card's picture as a data URL, fetched here and not by next/og: the URL is signed, and next/og logs the
 * URL of a picture it cannot load. Any failure, or WebP (next/og draws nothing for it): null (the card draws the
 * initial), and nothing is logged.
 */
export async function pictureData(url: string | null, get: typeof fetch = fetch): Promise<string | null> {
  if (!url) return null;
  try {
    const response = await get(url, {
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(5_000),
    });
    const type = response.headers.get("content-type") ?? "";
    if (!response.ok || !/^image\/(png|jpeg|gif)$/.test(type)) return null;
    return `data:${type};base64,${Buffer.from(await response.arrayBuffer()).toString("base64")}`;
  } catch {
    return null;
  }
}

const COPPER_HUE = 28; // #B8702F, the palette's copper

/**
 * The creator's colour for decorative accents only (rings, bars), never text. Copper when unset or malformed, and
 * when it is a strong colour more than 45° of hue from copper (purple, blue, green), so pages stay on the warm
 * palette. Near-greys (chroma under 15%) and warm reds, oranges and ambers are kept as the creator chose them.
 */
export function accentColor(color: string | null | undefined): string {
  const copper = "var(--hc-color-primary)";
  if (!color || !/^#(?:[0-9a-f]{3}|[0-9a-f]{6})$/i.test(color)) return copper;
  const hex = color.length === 4 ? color.replace(/[0-9a-f]/gi, "$&$&") : color;
  const [r, g, b] = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255) as [number, number, number];
  const max = Math.max(r, g, b);
  const chroma = max - Math.min(r, g, b);
  if (chroma < 0.15) return color;
  const hue =
    60 * (max === r ? ((g - b) / chroma + 6) % 6 : max === g ? (b - r) / chroma + 2 : (r - g) / chroma + 4);
  const distance = Math.min(Math.abs(hue - COPPER_HUE), 360 - Math.abs(hue - COPPER_HUE));
  return distance <= 45 ? color : copper;
}

export function formatAmount(amount: number, currency: string): string {
  try {
    return new Intl.NumberFormat("en-IN", { style: "currency", currency, maximumFractionDigits: 2 }).format(
      amount,
    );
  } catch {
    return `${amount} ${currency}`; // an unknown currency code
  }
}

export function description(name: string): string {
  return `Support ${name} with live interactions and stream alerts on HyperChat.`;
}
