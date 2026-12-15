import { expect, test } from "@playwright/test";
import { robots } from "./expect";

test("the auth host shell loads with noindex and no referrer", async ({ page }) => {
  const response = await page.goto("/");
  expect(response?.status()).toBe(200);
  expect(response?.headers()["x-robots-tag"]).toBe(robots("noindex"));
  expect(response?.headers()["referrer-policy"]).toBe("no-referrer");
});
