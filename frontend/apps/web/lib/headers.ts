import type { Zone } from "./hosts";

/** `mediaOrigin`: the media bucket's origin (signed HyperSound previews play from it); none means no previews. */
export type HeaderOptions = {
  nonce: string;
  apiOrigin: string;
  dev: boolean;
  https: boolean;
  mediaOrigin?: string | null;
};

/** The origin of `HYPERCHAT_MEDIA_BASE_URL` (`https://<account>.r2.cloudflarestorage.com/<bucket>`), https only. */
export function mediaOriginOf(base: string | undefined): string | null {
  try {
    const url = new URL(base ?? "");
    return url.protocol === "https:" ? url.origin : null;
  } catch {
    return null;
  }
}

const RAZORPAY_CONNECT = "https://api.razorpay.com https://lumberjack.razorpay.com";
const PUSHER_CONNECT = "wss://*.pusher.com";
const RAZORPAY_FRAMES = "https://api.razorpay.com https://checkout.razorpay.com";

/**
 * Response headers per zone. Scripts need the per-request nonce ('strict-dynamic' lets Next's own chunks load).
 * Style attributes are allowed (creator colours, overlay animations); <style> elements need the nonce.
 * img-src allows any https origin until the public asset host is fixed (Phase 4, review §9.2 assets.).
 */
export function securityHeaders(
  zone: Zone,
  { nonce, apiOrigin, dev, https, mediaOrigin }: HeaderOptions,
): Record<string, string> {
  const csp = [
    "default-src 'self'",
    `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'${dev ? " 'unsafe-eval'" : ""}`,
    // Dev only: Next's dev overlay injects <style> without the nonce (and a nonce would void 'unsafe-inline').
    // checkout.js's own <style> is refused here on purpose; its rules ship in [slug]/razorpay-checkout.css.
    dev ? "style-src 'self' 'unsafe-inline'" : `style-src 'self' 'nonce-${nonce}'`,
    "style-src-attr 'unsafe-inline'",
    // The OBS overlay shows only donor pictures, signed on the media bucket: exactly that origin.
    zone === "overlay"
      ? `img-src 'self'${mediaOrigin ? ` ${mediaOrigin}` : ""}`
      : "img-src 'self' data: blob: https:",
    "font-src 'self'",
    // Donor checkout runs on the public host only: Razorpay Checkout's frame and its API (checkout.js itself loads
    // under 'strict-dynamic'). Razorpay publishes no host list; a real payment on DEV is still to be checked.
    // The dashboard's live moderation updates: Pusher's websocket (ws-<cluster>.pusher.com; the cluster comes from
    // the API at runtime, so the host is a wildcard). Dashboard host only. Also the dashboard's soundboard uploads:
    // a presigned PUT signed against the same R2 endpoint as the signed media, so exactly the media bucket's origin.
    zone === "public"
      ? `connect-src 'self' ${apiOrigin} ${RAZORPAY_CONNECT}`
      : zone === "dashboard"
        ? `connect-src 'self' ${apiOrigin} ${PUSHER_CONNECT}${mediaOrigin ? ` ${mediaOrigin}` : ""}`
        : // The OBS overlay's live alerts, goal and leaderboard: the same Pusher websocket, nothing else.
          zone === "overlay"
          ? `connect-src 'self' ${apiOrigin} ${PUSHER_CONNECT}`
          : `connect-src 'self' ${apiOrigin}`,
    ...(zone === "public" ? [`frame-src ${RAZORPAY_FRAMES}`] : []),
    // Public host only. HyperSound previews: the API signs a bucket URL for a minute, so only that bucket's origin.
    // blob: the donor hears their own voice recording before sending it (a local object URL, never fetched).
    ...(zone === "public" ? [`media-src 'self' blob:${mediaOrigin ? ` ${mediaOrigin}` : ""}`] : []),
    // Dashboard: the creator hears a voice message or sound before moderating it (signed bucket URLs only, no blob:).
    ...(zone === "dashboard" && mediaOrigin ? [`media-src 'self' ${mediaOrigin}`] : []),
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
    ...(https ? ["upgrade-insecure-requests"] : []),
  ].join("; ");
  const headers: Record<string, string> = {
    "Content-Security-Policy": csp,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": zone === "auth" ? "no-referrer" : "strict-origin-when-cross-origin",
  };
  // SEO policy: only the public host (landing and active creator pages) may be indexed.
  if (zone !== "public") headers["X-Robots-Tag"] = "noindex";
  return headers;
}
