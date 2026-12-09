import { defineConfig, devices } from "@playwright/test";

/**
 * One project per host and browser (review §8.2). Not run in CI: it needs deployed dev hosts or the apps running
 * locally. Base URLs default to the dev hosts; override each with E2E_<HOST>_URL, e.g. for a local run:
 *   E2E_PUBLIC_URL=http://localhost:3000 E2E_DASHBOARD_URL=http://dashboard.localhost:3000 pnpm --filter @hyperchat/e2e e2e
 *
 * Environment:
 *   E2E_BROWSERS        comma list of chromium, firefox, webkit (default chromium). Playwright refuses --browser when
 *                       the config defines projects, so the browser is part of each project: <host>-<browser>.
 *   E2E_HTTP_USER /     the DEV site password (nginx basic auth on every host but overlay and api). Typed into the
 *   E2E_HTTP_PASSWORD   environment at run time, never written to a file or committed. Both or neither.
 *   E2E_DEV=1           the deployed DEV website (deploy/README.md "DEV website on Oracle"): nginx sets
 *                       "X-Robots-Tag: noindex, nofollow" on every response and hides the apps' own value, so the
 *                       robots expectations follow it (tests/expect.ts). E2E_CREATOR_SLUG is then required.
 *   E2E_CREATOR_SLUG    an active creator on the API in use (no default under E2E_DEV: a guessed slug may not exist).
 */
const BROWSERS = {
  chromium: devices["Desktop Chrome"],
  firefox: devices["Desktop Firefox"],
  webkit: devices["Desktop Safari"],
};
type Browser = keyof typeof BROWSERS;

const browsers = (process.env.E2E_BROWSERS ?? "chromium")
  .split(",")
  .map((b) => b.trim())
  .filter(Boolean);
for (const b of browsers) {
  if (!(b in BROWSERS)) throw new Error(`E2E_BROWSERS: unknown browser "${b}" (chromium, firefox, webkit)`);
}

const user = process.env.E2E_HTTP_USER;
const password = process.env.E2E_HTTP_PASSWORD;
if (!user !== !password) throw new Error("E2E_HTTP_USER and E2E_HTTP_PASSWORD go together");

if (process.env.E2E_DEV === "1" && !process.env.E2E_CREATOR_SLUG) {
  throw new Error("E2E_DEV=1 needs E2E_CREATOR_SLUG: an active creator on DEV");
}

const host = (name: string, fallback: string) => process.env[`E2E_${name.toUpperCase()}_URL`] ?? fallback;
const HOSTS = [
  ["public", "https://quicktestspace.site"],
  ["auth", "https://auth.quicktestspace.site"],
  ["dashboard", "https://dashboard.quicktestspace.site"],
  ["overlay", "https://overlay.quicktestspace.site"],
  ["admin", "https://admin.quicktestspace.site"],
  ["partners", "https://partners.quicktestspace.site"],
] as const;

export default defineConfig({
  testDir: "./tests",
  retries: 0,
  reporter: "list",
  projects: HOSTS.flatMap(([name, fallback]) =>
    (browsers as Browser[]).map((browser) => ({
      name: `${name}-${browser}`,
      testMatch: `${name}.spec.ts`,
      use: {
        ...BROWSERS[browser],
        baseURL: host(name, fallback),
        // Sent only after a 401 challenge and only to this project's own origin, so no other host the page touches
        // (overlay, api, a third party) can ever receive the DEV password.
        ...(user && password
          ? { httpCredentials: { username: user, password, origin: new URL(host(name, fallback)).origin } }
          : {}),
      },
    })),
  ),
});
