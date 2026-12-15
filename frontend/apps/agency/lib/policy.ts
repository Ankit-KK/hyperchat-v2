/**
 * The agency portal answers only on its own host (PLAN 3.10 D-A: its own origin, never shared with another tier, as
 * the API's HYPERCHAT_AGENCY_ORIGINS check requires): partners.quicktestspace.site, partners.hyperchat.space,
 * partners.localhost for local runs, or AGENCY_HOSTS when set. A Vercel preview URL is accepted only in a preview
 * deployment.
 */
export const DEFAULT_AGENCY_HOSTS =
  "partners.quicktestspace.site,partners.hyperchat.space,partners.localhost";

export function parseHosts(spec: string): Set<string> {
  return new Set(
    spec
      .split(",")
      .map((h) => h.trim().toLowerCase())
      .filter(Boolean),
  );
}

export function hostAllowed(
  host: string | null,
  allowed: Set<string>,
  vercelEnv: string | undefined,
): boolean {
  if (!host) return false;
  const bare = host.trim().toLowerCase().split(":")[0]!.replace(/\.$/, "");
  return allowed.has(bare) || (vercelEnv === "preview" && bare.endsWith(".vercel.app"));
}

/**
 * INVOICE_UPLOAD_ORIGIN, validated: an https origin with nothing else (http only for localhost), or null when unset.
 * A malformed value throws, so a bad deployment fails loudly instead of silently widening the CSP.
 */
export function uploadOrigin(value: string | undefined): string | null {
  if (!value) return null;
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    throw new Error(`INVOICE_UPLOAD_ORIGIN is not a URL: ${value}`);
  }
  const local = url.protocol === "http:" && ["localhost", "127.0.0.1"].includes(url.hostname);
  if ((url.protocol !== "https:" && !local) || value.replace(/\/$/, "") !== url.origin)
    throw new Error(`INVOICE_UPLOAD_ORIGIN must be an https origin without a path: ${value}`);
  return url.origin;
}

/**
 * Strict CSP: same-origin only, scripts and <style> by nonce, no third-party origin. connect-src adds the API and, when
 * configured, the private invoice store (the presigned PDF upload). Downloads are navigations, not fetches.
 */
export function agencyHeaders(
  nonce: string,
  apiOrigin: string,
  { dev, https, upload }: { dev: boolean; https: boolean; upload: string | null },
) {
  const csp = [
    "default-src 'self'",
    `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'${dev ? " 'unsafe-eval'" : ""}`,
    // Dev only: Next's dev overlay injects <style> without the nonce (and a nonce would void 'unsafe-inline').
    dev ? "style-src 'self' 'unsafe-inline'" : `style-src 'self' 'nonce-${nonce}'`,
    "img-src 'self' data:",
    "font-src 'self'",
    `connect-src 'self' ${apiOrigin}${upload ? ` ${upload}` : ""}`,
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'self'",
    "frame-ancestors 'none'",
    ...(https ? ["upgrade-insecure-requests"] : []),
  ].join("; ");
  return {
    "Content-Security-Policy": csp,
    "X-Robots-Tag": "noindex, nofollow",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
  };
}
