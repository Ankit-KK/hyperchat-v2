// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const calls: { path: string; body?: unknown; opts?: unknown }[] = [];
let answer: () => Result;
vi.mock("../../../lib/browser-api", () => ({
  browserApi: {
    post: async (path: string, body?: unknown, opts?: unknown) => {
      calls.push({ path, body, opts });
      return answer();
    },
  },
}));
const { ApplyForm, EMAIL, MOBILE } = await import("./apply-form");
const { default: Page } = await import("./page");

beforeEach(() => {
  calls.length = 0;
  answer = () => ({ ok: true, status: 201, data: { status: "received" } });
});
afterEach(cleanup);

const type = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
function fill() {
  type("Name", "  Tsukii ");
  type("Email", "Tsukii@Example.com");
  type("Mobile number", "+91 98765 43210");
  type("YouTube channel (optional)", "https://youtube.com/@tsukii");
}
const send = () =>
  act(async () => {
    fireEvent.submit(screen.getByRole("button", { name: "Send my application" }).closest("form")!);
  });

describe("creator application (/apply)", () => {
  it("sends the application once, by POST without cookies, and says to confirm the email", async () => {
    render(<ApplyForm />);
    expect(screen.getByRole("button", { name: "Send my application" }).closest("form")!.method).toBe("post");
    fill();
    await send();
    expect(calls).toEqual([
      {
        path: "/api/v1/public/signups",
        body: {
          name: "Tsukii",
          email: "Tsukii@Example.com",
          mobile_number: "+91 98765 43210",
          youtube_channel: "https://youtube.com/@tsukii",
          instagram_handle: null,
        },
        opts: { credentials: "omit" },
      },
    ]);
    expect(screen.getByText(/Check your email for a link to confirm your application/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Send my application" })).toBeNull(); // cannot be sent twice
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("shows the API's sentence when refused, and a plain one for invalid fields", async () => {
    render(<ApplyForm />);
    fill();
    answer = () => ({
      ok: false,
      error: {
        kind: "http",
        status: 429,
        error: "Too many signups. Please try again later.",
        code: "rate_limited",
      },
    });
    await send();
    expect(screen.getByText("Too many signups. Please try again later.")).toBeTruthy();
    answer = () => ({
      ok: false,
      error: { kind: "http", status: 422, error: "Request failed (HTTP 422)", code: null },
    });
    await send();
    expect(screen.getByText("Some details are not valid. Check each field and try again.")).toBeTruthy();
  });

  it("links the Creator Terms and Privacy Policy on the public host", () => {
    render(<Page />);
    expect(screen.getByRole("link", { name: "Creator Terms" }).getAttribute("href")).toBe(
      "/terms-and-conditions",
    );
    expect(screen.getByRole("link", { name: "Privacy Policy" }).getAttribute("href")).toBe("/privacy-policy");
  });

  it("uses patterns a browser can compile (the v flag), matching what the backend accepts", () => {
    const browser = (p: string) => new RegExp(`^(?:${p})$`, "v");
    expect(browser(MOBILE).test("+91 (98765) 43210")).toBe(true);
    expect(browser(MOBILE).test("98765x43210")).toBe(false);
    expect(browser(EMAIL).test("a.b+c@example.co.in")).toBe(true);
    expect(browser(EMAIL).test("a@b")).toBe(false);
  });
});
