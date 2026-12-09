import { NextRequest } from "next/server";
import { describe, expect, it, vi } from "vitest";
import { proxy } from "../proxy";
import { mediaOriginOf, securityHeaders } from "./headers";
import {
  DEFAULT_HOST_MAP,
  normalizeHost,
  parseHostMap,
  routeFor,
  safeNext,
  siblingOrigin,
  zoneFor,
} from "./hosts";

const map = parseHostMap(DEFAULT_HOST_MAP);

describe("host resolution", () => {
  it.each([
    ["quicktestspace.site", "public"],
    ["auth.quicktestspace.site", "auth"],
    ["DASHBOARD.quicktestspace.site:443", "dashboard"],
    ["overlay.quicktestspace.site.", "overlay"],
    ["auth.hyperchat.space", "auth"],
    ["dashboard.localhost:3000", "dashboard"],
    ["admin.quicktestspace.site", "public"], // the admin app is a separate deploy; here it is just unknown
    ["my-preview-abc.vercel.app", "public"],
    ["evil.example", "public"],
    ["[::1]:3000", "public"],
  ])("%s -> %s", (host, zone) => {
    expect(zoneFor(host, map)).toBe(zone);
  });

  it("defaults to public without a Host header", () => {
    expect(zoneFor(null, map)).toBe("public");
  });

  it("normalizes case, port, IPv6 brackets and the trailing dot", () => {
    expect(normalizeHost(" Auth.Example.COM.:8443 ")).toBe("auth.example.com");
    expect(normalizeHost("[::1]:3000")).toBe("[::1]");
  });

  it("refuses a malformed or unknown-zone map so a bad env var fails the deploy", () => {
    expect(() => parseHostMap("a.example=admin")).toThrow("bad WEB_HOST_MAP entry");
    expect(() => parseHostMap("a.example")).toThrow();
    expect(parseHostMap(" a.example = auth , ").get("a.example")).toBe("auth");
  });
});

describe("routes", () => {
  it("rewrites non-public zones under their internal segment", () => {
    expect(routeFor("dashboard", "/")).toEqual({ kind: "rewrite", pathname: "/dashboard" });
    expect(routeFor("overlay", "/alerts")).toEqual({ kind: "rewrite", pathname: "/obs/alerts" });
    expect(routeFor("public", "/tsukii")).toEqual({ kind: "next" });
  });

  it.each(["/auth", "/auth/invite", "/dashboard/x", "/OBS", "/obs/alerts"])(
    "blocks the internal path %s on every zone (except the auth host's own /auth link)",
    (path) => {
      for (const zone of ["public", "auth", "dashboard", "overlay"] as const) {
        if (zone === "auth" && path === "/auth") continue;
        expect(routeFor(zone, path)).toEqual({ kind: "notFound" });
      }
    },
  );

  it("redirects only the exact /auth path on the auth host (the API's Google failure link)", () => {
    expect(routeFor("auth", "/auth")).toEqual({ kind: "redirect", pathname: "/" });
    expect(routeFor("auth", "/AUTH/")).toEqual({ kind: "redirect", pathname: "/" });
    expect(routeFor("auth", "/auth/x")).toEqual({ kind: "notFound" });
  });

  it("accepts only path-only next targets", () => {
    expect(safeNext("/settings?tab=1")).toBe("/settings?tab=1");
    for (const bad of [null, "", "settings", "//evil.example", "/\\evil.example", "https://evil.example/"]) {
      expect(safeNext(bad)).toBe("/");
    }
  });

  it("maps auth and dashboard hosts onto each other, and nothing else", () => {
    expect(siblingOrigin("https://auth.quicktestspace.site", "dashboard")).toBe(
      "https://dashboard.quicktestspace.site",
    );
    expect(siblingOrigin("http://dashboard.localhost:3000", "auth")).toBe("http://auth.localhost:3000");
    expect(siblingOrigin("https://quicktestspace.site", "auth")).toBeNull();
    expect(siblingOrigin("https://my-app.vercel.app", "dashboard")).toBeNull();
    expect(siblingOrigin("https://dashboard.quicktestspace.site", "overlay")).toBe(
      "https://overlay.quicktestspace.site",
    );
    expect(siblingOrigin("https://auth.quicktestspace.site", "overlay")).toBeNull();
  });

  it("does not block slugs that merely start like an internal segment", () => {
    expect(routeFor("public", "/authentic")).toEqual({ kind: "next" });
    expect(routeFor("public", "/obsidian")).toEqual({ kind: "next" });
  });
});

describe("headers", () => {
  const opts = { nonce: "n0nce", apiOrigin: "https://api.quicktestspace.site", dev: false, https: true };

  it("marks every host but public noindex, and auth no-referrer", () => {
    expect(securityHeaders("public", opts)["X-Robots-Tag"]).toBeUndefined();
    for (const zone of ["auth", "dashboard", "overlay"] as const) {
      expect(securityHeaders(zone, opts)["X-Robots-Tag"]).toBe("noindex");
    }
    expect(securityHeaders("auth", opts)["Referrer-Policy"]).toBe("no-referrer");
    expect(securityHeaders("dashboard", opts)["Referrer-Policy"]).toBe("strict-origin-when-cross-origin");
  });

  it("allows scripts only by nonce, connects only to the API, and is never framed", () => {
    const csp = securityHeaders("dashboard", opts)["Content-Security-Policy"]!;
    expect(csp).toContain("script-src 'self' 'nonce-n0nce' 'strict-dynamic';");
    expect(csp).not.toContain("unsafe-eval");
    expect(csp).toContain("connect-src 'self' https://api.quicktestspace.site wss://*.pusher.com;");
    expect(csp).toContain("frame-ancestors 'none'");
    // Pusher's websocket on the dashboard (live moderation) and the overlay (live alerts); auth reaches the API alone.
    expect(securityHeaders("auth", opts)["Content-Security-Policy"]).toContain(
      "connect-src 'self' https://api.quicktestspace.site;",
    );
    expect(securityHeaders("overlay", opts)["Content-Security-Policy"]).toContain(
      "connect-src 'self' https://api.quicktestspace.site wss://*.pusher.com;",
    );
    expect(securityHeaders("public", opts)["Content-Security-Policy"]).not.toContain("pusher");
    expect(securityHeaders("public", { ...opts, dev: true })["Content-Security-Policy"]).toContain(
      "'unsafe-eval'",
    );
  });

  it("lets only the public host play sounds: its own recordings (blob:) and the media bucket's https origin", () => {
    const base = "https://acct.r2.cloudflarestorage.com/hyperchat-dev-media";
    const media = { ...opts, mediaOrigin: mediaOriginOf(base) };
    expect(securityHeaders("public", media)["Content-Security-Policy"]).toContain(
      "media-src 'self' blob: https://acct.r2.cloudflarestorage.com;",
    );
    // The dashboard plays a donation's own voice or sound before moderation: the bucket only, never blob:.
    expect(securityHeaders("dashboard", media)["Content-Security-Policy"]).toContain(
      "media-src 'self' https://acct.r2.cloudflarestorage.com;",
    );
    expect(securityHeaders("dashboard", opts)["Content-Security-Policy"]).not.toContain("media-src");
    // Soundboard uploads: the dashboard may PUT to the media bucket's origin; no other host gains it.
    expect(securityHeaders("dashboard", media)["Content-Security-Policy"]).toContain(
      "connect-src 'self' https://api.quicktestspace.site wss://*.pusher.com https://acct.r2.cloudflarestorage.com;",
    );
    for (const zone of ["public", "auth", "overlay"] as const) {
      const csp = securityHeaders(zone, media)["Content-Security-Policy"]!;
      const connect = csp.split("; ").find((d) => d.startsWith("connect-src"));
      expect(connect).not.toContain("r2.cloudflarestorage.com");
    }
    for (const zone of ["auth", "overlay"] as const) {
      expect(securityHeaders(zone, media)["Content-Security-Policy"]).not.toContain("media-src");
    }
    // The overlay's donor pictures: signed on the media bucket, so img-src is exactly that origin (no https: wildcard).
    expect(securityHeaders("overlay", media)["Content-Security-Policy"]).toContain(
      "img-src 'self' https://acct.r2.cloudflarestorage.com;",
    );
    expect(securityHeaders("overlay", opts)["Content-Security-Policy"]).toContain("img-src 'self';");
    for (const zone of ["public", "auth", "dashboard"] as const) {
      expect(securityHeaders(zone, media)["Content-Security-Policy"]).toContain(
        "img-src 'self' data: blob: https:;",
      );
    }
    expect(securityHeaders("public", opts)["Content-Security-Policy"]).toContain("media-src 'self' blob:;");
    expect(mediaOriginOf("http://acct.r2.cloudflarestorage.com/b")).toBeNull();
    expect(mediaOriginOf(undefined)).toBeNull();
  });

  it("lets only the public host frame and call Razorpay Checkout", () => {
    const pub = securityHeaders("public", opts)["Content-Security-Policy"]!;
    expect(pub).toContain(
      "connect-src 'self' https://api.quicktestspace.site https://api.razorpay.com https://lumberjack.razorpay.com;",
    );
    expect(pub).toContain("frame-src https://api.razorpay.com https://checkout.razorpay.com;");
    expect(pub).toContain("style-src 'self' 'nonce-n0nce';"); // checkout.js's inline <style> stays refused
    expect(pub).toContain("frame-ancestors 'none'");
    for (const zone of ["auth", "dashboard", "overlay"] as const) {
      const csp = securityHeaders(zone, opts)["Content-Security-Policy"]!;
      expect(csp).not.toContain("razorpay");
      expect(csp).not.toContain("frame-src");
    }
  });
});

describe("proxy", () => {
  const call = (url: string) => proxy(new NextRequest(url, { headers: { host: new URL(url).host } }));

  it("rewrites the dashboard host and sets its headers", () => {
    const res = call("https://dashboard.quicktestspace.site/");
    expect(res.headers.get("x-middleware-rewrite")).toBe("https://dashboard.quicktestspace.site/dashboard");
    expect(res.headers.get("x-robots-tag")).toBe("noindex");
    expect(res.headers.get("content-security-policy")).toMatch(/'nonce-[A-Za-z0-9+/=]+'/);
  });

  it("takes the public host's media-src from HYPERCHAT_MEDIA_BASE_URL", async () => {
    vi.stubEnv("HYPERCHAT_MEDIA_BASE_URL", "https://acct.r2.cloudflarestorage.com/hyperchat-dev-media");
    vi.resetModules();
    try {
      const fresh = (await import("../proxy")).proxy;
      const at = (url: string) => fresh(new NextRequest(url, { headers: { host: new URL(url).host } }));
      expect(at("https://quicktestspace.site/tsukii").headers.get("content-security-policy")).toContain(
        "media-src 'self' blob: https://acct.r2.cloudflarestorage.com;",
      );
      expect(at("https://dashboard.quicktestspace.site/").headers.get("content-security-policy")).toContain(
        "media-src 'self' https://acct.r2.cloudflarestorage.com;",
      );
      expect(at("https://auth.quicktestspace.site/").headers.get("content-security-policy")).not.toContain(
        "media-src",
      );
    } finally {
      vi.unstubAllEnvs();
      vi.resetModules();
    }
  });

  it("redirects the API's Google failure link to the sign-in page, error kept", () => {
    const res = call("https://auth.quicktestspace.site/auth?error=no_account");
    expect(res.status).toBe(307);
    expect(res.headers.get("location")).toBe("https://auth.quicktestspace.site/?error=no_account");
  });

  it("answers 404 for an internal path on the public host", () => {
    const res = call("https://quicktestspace.site/dashboard");
    expect(res.status).toBe(404);
    expect(res.headers.get("x-middleware-rewrite")).toBeNull();
  });

  it("marks an unmapped host noindex even though it serves the public site", () => {
    expect(call("https://my-app-git-main.vercel.app/").headers.get("x-robots-tag")).toBe("noindex");
    expect(call("https://quicktestspace.site/").headers.get("x-robots-tag")).toBeNull();
  });

  it("passes the public host through with a fresh nonce per request", () => {
    const a = call("https://quicktestspace.site/tsukii").headers.get("content-security-policy");
    const b = call("https://quicktestspace.site/tsukii").headers.get("content-security-policy");
    expect(a).not.toBe(b);
  });
});
