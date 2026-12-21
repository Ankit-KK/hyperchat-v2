// Q-126 Q8 (#411 B3): an OBS link shown on the dashboard never reaches analytics or any third party.
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import { describe, expect, it } from "vitest";
import { securityHeaders } from "../../../lib/headers";

const WEB = join(__dirname, "../../..");
const FRONTEND = join(WEB, "../..");
const ANALYTICS =
  /(@vercel\/analytics|@vercel\/speed-insights|googletagmanager|google-analytics|gtag\(|dataLayer|posthog|mixpanel|plausible|@segment\/|amplitude|@sentry\/|hotjar|clarity\.ms|sendBeacon)/i;

function sources(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (name === "node_modules" || name === ".next") return [];
    if (statSync(path).isDirectory()) return sources(path);
    return /\.(tsx?|mjs|css)$/.test(name) && !/\.test\.tsx?$/.test(name) ? [path] : [];
  });
}

describe("no analytics on the page that shows OBS links", () => {
  const opts = { nonce: "n0nce", apiOrigin: "https://api.example.test", dev: false, https: true };

  it("depends on no analytics or error-reporting package", () => {
    for (const pkg of [join(FRONTEND, "package.json"), join(WEB, "package.json")]) {
      const json = JSON.parse(readFileSync(pkg, "utf-8"));
      const names = Object.keys({ ...json.dependencies, ...json.devDependencies });
      expect(
        names.filter((n) => ANALYTICS.test(n)),
        pkg,
      ).toEqual([]);
    }
  });

  it("loads no third-party script and sends no beacon from its own code", () => {
    const found = [WEB, join(FRONTEND, "packages/ui"), join(FRONTEND, "packages/api-client/src")]
      .flatMap(sources)
      .filter((file) => {
        const text = readFileSync(file, "utf-8");
        return ANALYTICS.test(text) || /from "next\/script"|<script[^>]*\bsrc=/.test(text);
      })
      .map((file) => relative(FRONTEND, file));
    expect(found).toEqual([]);
  });

  it("lets the dashboard run only its own scripts and connect only to the API, Pusher and the media bucket", () => {
    const csp = securityHeaders("dashboard", { ...opts, mediaOrigin: "https://acct.r2.example.test" })[
      "Content-Security-Policy"
    ]!;
    const directive = (name: string) =>
      csp
        .split("; ")
        .find((d) => d.startsWith(`${name} `))
        ?.split(" ")
        .slice(1);
    // no host source: a script from anywhere else (an analytics tag included) is refused by the browser
    expect(directive("script-src")).toEqual(["'self'", "'nonce-n0nce'", "'strict-dynamic'"]);
    // fetch, XHR, WebSocket and navigator.sendBeacon all fall under connect-src
    expect(directive("connect-src")).toEqual([
      "'self'",
      "https://api.example.test",
      "wss://*.pusher.com",
      "https://acct.r2.example.test",
    ]);
    expect(directive("default-src")).toEqual(["'self'"]);
    expect(directive("form-action")).toEqual(["'self'"]);
    expect(securityHeaders("dashboard", opts)["Referrer-Policy"]).toBe("strict-origin-when-cross-origin");
  });
});
