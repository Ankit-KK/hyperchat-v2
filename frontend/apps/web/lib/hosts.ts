/**
 * Host routing for apps/web (review §3.1, §9.3): one deploy serves the public site, auth., dashboard. and overlay.
 * The Host header picks a zone; every zone except public lives under an internal path segment that the proxy
 * rewrites to. The segments are reserved creator slugs (backend/app/admin/service.py RESERVED_SLUGS), so no creator
 * page can ever collide with them, and the proxy answers 404 when one is requested directly on any host (except the
 * auth host's exact `/auth`, the API's Google failure link, which redirects to `/`).
 */
export type Zone = "public" | "auth" | "dashboard" | "overlay";

export const ZONE_SEGMENT: Record<Exclude<Zone, "public">, string> = {
  auth: "auth",
  dashboard: "dashboard",
  overlay: "obs",
};

/** Used when WEB_HOST_MAP is unset: the dev hosts (review §9.3), the production hosts, and *.localhost for local runs. */
export const DEFAULT_HOST_MAP = [
  "quicktestspace.site=public",
  "app.quicktestspace.site=public",
  "auth.quicktestspace.site=auth",
  "dashboard.quicktestspace.site=dashboard",
  "overlay.quicktestspace.site=overlay",
  "hyperchat.space=public",
  "auth.hyperchat.space=auth",
  "dashboard.hyperchat.space=dashboard",
  "overlay.hyperchat.space=overlay",
  "localhost=public",
  "auth.localhost=auth",
  "dashboard.localhost=dashboard",
  "overlay.localhost=overlay",
].join(",");

/** www hosts are not served: they redirect permanently to their apex, the canonical host (owner decision R3). */
export const WWW_REDIRECTS = new Map([
  ["www.hyperchat.space", "hyperchat.space"],
  ["www.quicktestspace.site", "quicktestspace.site"],
]);

/** The https apex URL a www request redirects to (path and query kept), or null for any other host. */
export function wwwRedirect(host: string | null, url: URL): string | null {
  const apex = host && WWW_REDIRECTS.get(normalizeHost(host));
  return apex ? `https://${apex}${url.pathname}${url.search}` : null;
}

const ZONES = new Set<Zone>(["public", "auth", "dashboard", "overlay"]);
const INTERNAL = new RegExp(`^/(${Object.values(ZONE_SEGMENT).join("|")})(/|$)`, "i");

/** Parses "host=zone,host=zone"; a malformed entry or unknown zone throws, so a bad env var fails loudly. */
export function parseHostMap(spec: string): Map<string, Zone> {
  const map = new Map<string, Zone>();
  for (const entry of spec
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean)) {
    const [host, zone, ...rest] = entry.split("=").map((s) => s.trim());
    if (!host || !zone || rest.length || !ZONES.has(zone as Zone))
      throw new Error(`bad WEB_HOST_MAP entry: ${entry}`);
    map.set(normalizeHost(host), zone as Zone);
  }
  return map;
}

/** Lower case, no port, no trailing dot. */
export function normalizeHost(host: string): string {
  const h = host.trim().toLowerCase();
  const bare = h.startsWith("[") ? h.slice(0, h.indexOf("]") + 1) : h.split(":")[0]!;
  return bare.replace(/\.$/, "");
}

/** Unknown or missing hosts (Vercel preview URLs included) get the public site: the zone with the least privilege. */
export function zoneFor(host: string | null, map: Map<string, Zone>): Zone {
  return (host && map.get(normalizeHost(host))) || "public";
}

export type Route =
  | { kind: "notFound" }
  | { kind: "next" }
  | { kind: "rewrite"; pathname: string }
  | { kind: "redirect"; pathname: string };

export function routeFor(zone: Zone, pathname: string): Route {
  // The API sends a failed Google sign-in to {auth}/auth?error= (backend routers/auth.py): send it to the sign-in
  // page, query kept. Only this exact path is redirected; nothing under it is ever served.
  if (zone === "auth" && /^\/auth\/?$/i.test(pathname)) return { kind: "redirect", pathname: "/" };
  if (INTERNAL.test(pathname)) return { kind: "notFound" }; // never reachable by its internal path, on any host
  if (zone === "public") return { kind: "next" };
  return { kind: "rewrite", pathname: `/${ZONE_SEGMENT[zone]}${pathname === "/" ? "" : pathname}` };
}

/** A path-only redirect target (`?next=`): one leading slash, no "//" and no backslash, the API's own rule. */
export function safeNext(next: string | null | undefined): string {
  return next && next.startsWith("/") && !next.startsWith("//") && !next.includes("\\") ? next : "/";
}

/**
 * The same deployment's origin for another zone, from the browser's own origin: auth.X <-> dashboard.X, and
 * dashboard.X -> overlay.X (the OBS links). Every mapped host set follows that naming (DEFAULT_HOST_MAP); any other
 * origin gets null and the caller stays where it is (or shows no link).
 */
const SIBLING_FROM = { auth: "dashboard", dashboard: "auth", overlay: "dashboard" } as const;
export function siblingOrigin(origin: string, to: "auth" | "dashboard" | "overlay"): string | null {
  const from = SIBLING_FROM[to];
  const url = new URL(origin);
  if (!url.hostname.startsWith(`${from}.`)) return null;
  url.hostname = `${to}.${url.hostname.slice(from.length + 1)}`;
  return url.origin;
}

/**
 * The public host's origin for a page on auth. or dashboard. (links back to the website): the same name without that
 * label, kept only if the host map calls it public (*.localhost counts: the built-in map's localhost entries). The port
 * is kept; http only for localhost. Anything else gets null, and the caller shows no link.
 */
export function publicOriginFor(host: string | null, map: Map<string, Zone>): string | null {
  if (!host) return null;
  const name = normalizeHost(host);
  const match = /^(?:auth|dashboard)\.(.+)$/.exec(name);
  if (!match || map.get(match[1]!) !== "public") return null;
  const port = /:(\d+)$/.exec(host.trim())?.[1];
  const local = match[1] === "localhost" || match[1]!.endsWith(".localhost");
  return `${local ? "http" : "https"}://${match[1]}${port ? `:${port}` : ""}`;
}

/** The host map this deployment serves (WEB_HOST_MAP, else the built-in one). */
export const hostMap = () => parseHostMap(process.env.WEB_HOST_MAP || DEFAULT_HOST_MAP);
