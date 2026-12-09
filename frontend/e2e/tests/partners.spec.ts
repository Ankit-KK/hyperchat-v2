import { expect, test } from "@playwright/test";
import { robots } from "./expect";

// The partner portal (apps/agency). Until the Partner Program is switched on, the API answers 503 and the portal
// shows its "down" state; once on, a signed-out visitor gets the sign-in form. Either way the shell loads.
test("the partner portal shell loads with a nonce CSP, no referrer and noindex", async ({ page }) => {
  const response = await page.goto("/");
  expect(response?.status()).toBe(200);
  expect(response?.headers()["x-robots-tag"]).toBe(robots("noindex, nofollow"));
  expect(response?.headers()["referrer-policy"]).toBe("no-referrer");
  expect(response?.headers()["content-security-policy"]).toContain("'nonce-");
  await expect(
    page.getByRole("heading", { name: /^(HyperChat partner portal|Sign in to your agency)$/ }),
  ).toBeVisible();
});
