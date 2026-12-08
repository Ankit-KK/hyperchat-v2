// @vitest-environment jsdom
import { cleanup, render } from "@testing-library/react";
import axe from "axe-core";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../lib/browser-api", () => ({ browserApi: {} }));
const { SignIn } = await import("./sign-in");
const { AcceptInvite, ConfirmApplication, ForgotPassword, ResetPassword, VerifyEmail } =
  await import("./link-forms");

afterEach(cleanup);

const PAGES: [string, ReactNode][] = [
  ["sign-in", <SignIn key="s" />],
  ["invitation", <AcceptInvite key="a" token="t" />],
  ["forgot password", <ForgotPassword key="f" />],
  ["reset password", <ResetPassword key="r" token="t" />],
  ["verify email", <VerifyEmail key="v" token="t" />],
  ["confirm application", <ConfirmApplication key="c" token="t" />],
];

describe("the account-page frame", () => {
  it.each(PAGES)("%s: the ivory card on the smoke background, accessible, form first", async (_, page) => {
    const { container } = render(page);
    const card = container.querySelector(".hc-auth-card.hc-surface-ivory")!;
    expect(card).toBeTruthy();
    expect(card.querySelector("h1")).toBeTruthy();
    expect(container.querySelector("canvas.hc-smoke")!.getAttribute("aria-hidden")).toBe("true");
    for (const input of card.querySelectorAll("input:not([type=checkbox]):not([type=hidden])"))
      expect(input.getAttribute("placeholder")).toBe(" "); // the floating label needs :placeholder-shown
    // Contrast is checked from the tokens (packages/ui tokens.test.ts); jsdom computes no styles.
    const { violations } = await axe.run(container, { rules: { "color-contrast": { enabled: false } } });
    expect(violations).toEqual([]);
  });
});
