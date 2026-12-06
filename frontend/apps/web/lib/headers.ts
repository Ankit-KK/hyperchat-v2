import type { Zone } from "./hosts";

export type HeaderOptions = { nonce: string; apiOrigin: string; dev: boolean; https: boolean };

const RAZORPAY_CONNECT = "https://api.razorpay.com https://lumberjack.razorpay.com";
const RAZORPAY_FRAMES = "https://api.razorpay.com https://checkout.razorpay.com";

/**
 * Response headers per zone. Scripts need the per-request nonce ('strict-dynamic' lets Next's own chunks load).
 * Style attributes are allowed (creator colours, overlay animations); <style> elements need the nonce.
 * img-src allows any https origin until the public asset host is fixed (Phase 4, review §9.2 assets.).
 */
export function securityHeaders(
  zone: Zone,
  { nonce, apiOrigin, dev, https }: HeaderOptions,
): Record<string, string> {
  const csp = [
    "default-src 'self'",
    `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'${dev ? " 'unsafe-eval'" : ""}`,
    // Dev only: Next's dev overlay injects <style> without the nonce (and a nonce would void 'unsafe-inline').
    // checkout.js's own <style> is refused here on purpose; its rules ship in [slug]/razorpay-checkout.css.
    dev ? "style-src 'self' 'unsafe-inline'" : `style-src 'self' 'nonce-${nonce}'`,
    "style-src-attr 'unsafe-inline'",
    "img-src 'self' data: blob: https:",
    "font-src 'self'",
    // Donor checkout runs on the public host only: Razorpay Checkout's frame and its API (checkout.js itself loads
    // under 'strict-dynamic'). Razorpay publishes no host list; a real payment on DEV is still to be checked.
    zone === "public"
      ? `connect-src 'self' ${apiOrigin} ${RAZORPAY_CONNECT}`
      : `connect-src 'self' ${apiOrigin}`,
    ...(zone === "public" ? [`frame-src ${RAZORPAY_FRAMES}`] : []),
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
