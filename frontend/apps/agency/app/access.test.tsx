// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// The agency API is replaced; each test sets the answers. onRestricted keeps the portal's listener so a test can fire it.
type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const refused = (status: number, error: string, code: string | null = null): Result => ({
  ok: false,
  error: { kind: "http", status, error, code },
});
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, (...args: unknown[]) => Result>;
let restrictedListener: (() => void) | null = null;
vi.mock("../lib/api", () => ({
  // One function per name, made once: the portal's reads depend on the function's identity.
  agency: Object.fromEntries(
    [
      "session",
      "login",
      "logout",
      "dashboard",
      "invitations",
      "invite",
      "revoke",
      "invoices",
      "upload",
      "submit",
      "document",
      "forgotPassword",
      "resetPassword",
    ].map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name, args });
        return (answers[name] ?? (() => ok({})))(...args);
      },
    ]),
  ),
  onRestricted: (listener: () => void) => {
    restrictedListener = listener;
    return () => (restrictedListener = null);
  },
}));
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: vi.fn() }) }));
const { Portal } = await import("./portal");
const { ResetPassword } = await import("./reset-password/reset-form");
const { FORGOT_SENT } = await import("./forgot-password");

const session = (status: string, portal_access: string, extra: object = {}) =>
  ok({
    account: { id: "a1", email: "owner@bright.example", role: "owner" },
    agency: { id: "g1", name: "Bright Talent", status, portal_access, ...extra },
    session_expires_at: "2026-12-30T00:00:00Z",
    csrf_token: "c",
  });
const names = () => calls.map((c) => c.name);
const tabs = () =>
  screen
    .getAllByRole("button")
    .filter((b) => b.closest("nav"))
    .map((b) => b.textContent);
const click = (name: string | RegExp) =>
  act(async () => {
    fireEvent.click(screen.getByRole("button", { name }));
  });
const submitForm = (button: string) =>
  act(async () => {
    fireEvent.submit(screen.getByRole("button", { name: button }).closest("form")!);
  });
const accessible = async () => {
  const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
  expect(violations).toEqual([]);
};

beforeEach(() => {
  calls.length = 0;
  restrictedListener = null;
  answers = {
    dashboard: () => ok({ agency: {}, invitations: { total: 0 }, affiliations: { total: 0 } }),
    invitations: () => ok({ invitations: [] }),
    invoices: () => ok({ balance: [], invoices: [] }),
  };
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("a suspended agency (0080)", () => {
  it("reads everything, says it is suspended without a cause, and offers no invitation", async () => {
    // Fields the session does not carry today, as if a later API sent them: the portal shows none of them.
    answers.session = () =>
      session("suspended", "full", {
        hold_reason: "for_cause_hold",
        pan_match: "mismatch",
        cause: "for_cause",
      });
    render(<Portal />);
    await screen.findByText(/Your agency is suspended/);
    expect(tabs()).toEqual([
      "Overview",
      "Creators",
      "Agreements",
      "Creator invitations",
      "Invoices",
      "Profile",
    ]);
    expect(document.body.textContent).not.toMatch(/for_cause|mismatch|hold_reason|pan_match|PAN/);
    await click("Creator invitations");
    expect(screen.getByText(/New invitations are not available while the agency is not active/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Create the invitation link" })).toBeNull();
    await accessible();
  });

  it("offers no invoice submission", async () => {
    answers.session = () => session("suspended", "full");
    render(<Portal />);
    await screen.findByText(/Your agency is suspended/);
    await click("Invoices");
    await screen.findByText("Only an active agency can submit invoices.");
  });
});

describe("a closed agency with restricted access (0080, OD-P5)", () => {
  it("shows the invoices only, says it is closed, and still lets it submit", async () => {
    answers.session = () => session("closed", "restricted");
    render(<Portal />);
    await screen.findByText(/Your agency is closed/);
    expect(tabs()).toEqual(["Invoices"]);
    expect(names()).not.toContain("dashboard"); // a refused route is never asked
    expect(names()).not.toContain("invitations");
    expect(screen.queryByText("Only an active agency can submit invoices.")).toBeNull();
    await accessible();
  });

  it("reads the session again when a call answers agency_restricted, and leaves the closed sections", async () => {
    answers.session = () => session("active", "full");
    render(<Portal />);
    await screen.findByRole("button", { name: "Creator invitations" });
    answers.session = () => session("closed", "restricted");
    await act(async () => restrictedListener!());
    await screen.findByText(/Your agency is closed/);
    expect(names().filter((n) => n === "session")).toHaveLength(2);
    expect(tabs()).toEqual(["Invoices"]);
  });
});

describe("owner password reset (0079)", () => {
  it("asks for a link from the sign-in screen and always says the same sentence", async () => {
    answers.session = () => ({
      ok: false,
      error: { kind: "unauthorized", status: 401, error: "Not signed in" },
    });
    answers.forgotPassword = () => ok({ message: "anything the API says" });
    render(<Portal />);
    await screen.findByRole("button", { name: "Forgot your password?" });
    await click("Forgot your password?");
    fireEvent.change(screen.getByLabelText("Email"), { target: { value: "owner@bright.example" } });
    await submitForm("Send the reset link");
    expect(calls.find((c) => c.name === "forgotPassword")!.args).toEqual(["owner@bright.example"]);
    expect(screen.getByText(FORGOT_SENT)).toBeTruthy();
    await accessible();
    await click("Back to sign in");
    expect(screen.getByRole("button", { name: "Sign in" })).toBeTruthy();
  });

  it("shows a refusal of the request as itself (a rate limit), never as sent", async () => {
    answers.session = () => ({
      ok: false,
      error: { kind: "unauthorized", status: 401, error: "Not signed in" },
    });
    answers.forgotPassword = () => refused(429, "Too many requests. Please try again later.");
    render(<Portal />);
    await screen.findByRole("button", { name: "Forgot your password?" });
    await click("Forgot your password?");
    fireEvent.change(screen.getByLabelText("Email"), { target: { value: "owner@bright.example" } });
    await submitForm("Send the reset link");
    expect(screen.getByRole("alert").textContent).toBe("Too many requests. Please try again later.");
  });

  it("sets the new password once with the link, then takes the token out of the address", async () => {
    const replaceState = vi.spyOn(window.history, "replaceState");
    answers.resetPassword = () => ok({ message: "Password has been reset." });
    render(<ResetPassword token="t0k" />);
    fireEvent.change(screen.getByLabelText("New password"), { target: { value: "a long new password" } });
    fireEvent.change(screen.getByLabelText("Repeat the new password"), { target: { value: "different" } });
    await submitForm("Set the new password");
    expect(screen.getByRole("alert").textContent).toBe("The passwords do not match.");
    expect(names()).not.toContain("resetPassword");
    fireEvent.change(screen.getByLabelText("Repeat the new password"), {
      target: { value: "a long new password" },
    });
    await submitForm("Set the new password");
    expect(calls.find((c) => c.name === "resetPassword")!.args).toEqual(["t0k", "a long new password"]);
    expect(replaceState).toHaveBeenCalledWith(null, "", "/reset-password");
    expect(screen.getByText(/every session of this account is signed out/)).toBeTruthy();
    expect(screen.getByRole("link", { name: "Sign in to the partner portal" }).getAttribute("href")).toBe(
      "/",
    );
    replaceState.mockRestore();
  });

  it("shows the API's sentence for a spent or expired link and keeps the token for nothing else", async () => {
    answers.resetPassword = () =>
      refused(400, "Invalid or expired reset link. Please request a new one.", "bad_token");
    render(<ResetPassword token="old" />);
    fireEvent.change(screen.getByLabelText("New password"), { target: { value: "a long new password" } });
    fireEvent.change(screen.getByLabelText("Repeat the new password"), {
      target: { value: "a long new password" },
    });
    await submitForm("Set the new password");
    expect(screen.getByRole("alert").textContent).toBe(
      "Invalid or expired reset link. Please request a new one.",
    );
    await accessible();
  });

  it("says the link is incomplete without a token, and offers no form", () => {
    render(<ResetPassword />);
    expect(screen.getByRole("alert").textContent).toMatch(/This link is incomplete/);
    expect(screen.queryByLabelText("New password")).toBeNull();
  });
});
