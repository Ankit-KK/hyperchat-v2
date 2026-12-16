import { expect, test } from "@playwright/test";
import { robots } from "./expect";

test("the dashboard host is noindex and its session bootstrap finishes", async ({ page }) => {
  const response = await page.goto("/");
  expect(response?.headers()["x-robots-tag"]).toBe(robots("noindex"));
  // Signed out, the page goes to the auth host's sign-in; signed in, it stays. Either way the check ends.
  await expect(page.getByText("Checking your session…")).toBeHidden();
});
