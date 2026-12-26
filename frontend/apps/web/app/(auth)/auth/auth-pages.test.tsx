// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// The browser client is replaced: each test sets what the API answers and records every call.
type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const calls: { method: string; path: string; body?: unknown; opts?: unknown }[] = [];
let answer: (path: string) => Result = () => ({ ok: true, status: 200, data: {} });
const ok = (data: unknown = {}): Result => ({ ok: true, status: 200, data });
const httpError = (status: number, error: string, code: string | null = null): Result => ({
  ok: false,
  error: { kind: status === 401 ? "unauthorized" : "http", status, error, code },
});
vi.mock("../../../lib/browser-api", () => ({
  browserApi: {
    post: async (path: string, body?: unknown, opts?: unknown) => {
      calls.push({ method: "POST", path, body, opts });
      return answer(path);
    },
    login: async (email: string, password: string) => {
      calls.push({ method: "POST", path: "/api/v1/auth/login", body: { email, password } });
      return answer("/api/v1/auth/login");
    },
    logout: async () => {
      calls.push({ method: "POST", path: "/api/v1/auth/logout" });
      return answer("/api/v1/auth/logout");
    },
    acceptInvite: async (token: string, password: string, username?: string) => {
      calls.push({
        method: "POST",
        path: "/api/v1/auth/invites/accept",
        body: { token, password, username },
      });
      return answer("/api/v1/auth/invites/accept");
    },
  },
}));

const { SignIn, googleErrorText } = await import("./sign-in");
const { AcceptInvite, ConfirmApplication, PartnerApplicationStatus, ResetPassword, VerifyEmail } =
  await import("./link-forms");

const assign = vi.fn();
beforeEach(() => {
  calls.length = 0;
  answer = () => ok();
  assign.mockReset();
  vi.stubGlobal("location", { origin: "https://auth.quicktestspace.site", assign });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const type = (label: string | RegExp, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
const submit = (name: string | RegExp) => fireEvent.click(screen.getByRole("button", { name }));

describe("sign-in", () => {
  it("shows only fixed sentences for ?error=, never the query value", () => {
    expect(googleErrorText("no_account")).toBe("No HyperChat account uses this Google address.");
    expect(googleErrorText("<img src=x onerror=alert(1)>")).toBe("Google sign-in failed. Please try again.");
    expect(googleErrorText(undefined)).toBeNull();
    render(<SignIn error="<b>injected</b>" />);
    expect(screen.queryByText(/injected/)).toBeNull();
    expect(screen.getByRole("alert").textContent).toBe("Google sign-in failed. Please try again.");
  });

  it("signs in and opens the dashboard host at a safe next path", async () => {
    answer = () => ok({ user: { role: "streamer", email: "a@example.invalid" }, csrf_token: "t" });
    render(<SignIn next="/settings?tab=1" />);
    type("Email", "a@example.invalid");
    type("Password", "pw");
    submit("Sign in");
    expect(await screen.findByText(/Opening your dashboard/)).toBeTruthy();
    expect(assign).toHaveBeenCalledWith("https://dashboard.quicktestspace.site/settings?tab=1");
  });

  it("ignores an off-site next and passes only a path to Google sign-in", async () => {
    answer = () => ok({ user: { role: "streamer" }, csrf_token: "t" });
    render(<SignIn next="//evil.example/x" />);
    const google = screen.getByRole("link", { name: "Sign in with Google" }).getAttribute("href")!;
    expect(new URL(google).searchParams.get("redirect")).toBe("/");
    type("Email", "a@example.invalid");
    type("Password", "pw");
    submit("Sign in");
    await screen.findByText(/Opening your dashboard/);
    expect(assign).toHaveBeenCalledWith("https://dashboard.quicktestspace.site/");
  });

  it("does not send an administrator to the creator dashboard", async () => {
    answer = () => ok({ user: { role: "admin" }, csrf_token: "t" });
    render(<SignIn />);
    type("Email", "a@example.invalid");
    type("Password", "pw");
    submit("Sign in");
    expect(await screen.findByText("Administrators sign in on the admin site.")).toBeTruthy();
    expect(assign).not.toHaveBeenCalled();
    // The admin session the login just set is ended before the refusal is shown.
    expect(calls.map((c) => c.path)).toEqual(["/api/v1/auth/login", "/api/v1/auth/logout"]);
  });

  it("says so when the administrator's session could not be ended", async () => {
    answer = (path) =>
      path.endsWith("/logout") ? httpError(503, "Busy.") : ok({ user: { role: "admin" }, csrf_token: "t" });
    render(<SignIn />);
    type("Email", "a@example.invalid");
    type("Password", "pw");
    submit("Sign in");
    expect((await screen.findByRole("alert")).textContent).toMatch(/Sign-out did not complete: Busy\./);
    expect(assign).not.toHaveBeenCalled();
  });

  it("shows the API's generic failure, and offers a new link for an unconfirmed email", async () => {
    answer = () => httpError(403, "Check your email.", "email_verification_sent");
    render(<SignIn />);
    type("Email", "new@example.invalid");
    type("Password", "pw");
    submit("Sign in");
    expect((await screen.findByRole("alert")).textContent).toBe("Check your email.");
    answer = () => ({ ok: true, status: 202, data: {} });
    submit("Send a new confirmation link");
    await screen.findByText(/a new link has been sent/);
    expect(calls.at(-1)).toMatchObject({
      path: "/api/v1/auth/email/resend",
      body: { email: "new@example.invalid" },
    });
  });

  it("has no accessibility violations", async () => {
    const { container } = render(<SignIn error="no_account" />);
    const result = await axe.run(container, { rules: { "color-contrast": { enabled: false } } });
    expect(result.violations).toEqual([]);
  });
});

describe("email links", () => {
  it("never spends a token on page load: only a click confirms", async () => {
    render(<VerifyEmail token="tok" />);
    expect(calls).toEqual([]);
    submit("Confirm my email");
    await screen.findByText(/Your email is confirmed/);
    expect(calls).toEqual([
      { method: "POST", path: "/api/v1/auth/email/verify", body: { token: "tok" }, opts: undefined },
    ]);
  });

  it("confirms an application without credentials and offers a new link on failure", async () => {
    answer = () => httpError(400, "This confirmation link is invalid or has expired.", "email_not_verified");
    render(<ConfirmApplication token="tok" />);
    submit("Confirm my application");
    expect((await screen.findByRole("alert")).textContent).toMatch(/invalid or has expired/);
    expect(calls[0]).toMatchObject({ path: "/api/v1/public/signups/confirm", opts: { credentials: "omit" } });
    answer = () => ok();
    type("Email", "a@example.invalid");
    submit("Send a new link");
    await screen.findByText(/a new link has been sent/);
    expect(calls[1]).toMatchObject({ path: "/api/v1/public/signups/resend", opts: { credentials: "omit" } });
  });

  it("shows a partner application's status on a click, without credentials", async () => {
    answer = () =>
      ok({
        status: "rejected",
        message: "We can't accept it.",
        applied_at: "2026-12-01T20:00:00Z",
        decided_at: "2026-12-05T10:00:00Z",
      });
    render(<PartnerApplicationStatus token="tok" />);
    expect(calls).toEqual([]);
    submit("Show the status");
    await screen.findByText("We can't accept it. Applied on 2 December 2026, decided on 5 December 2026.");
    expect(calls).toEqual([
      {
        method: "POST",
        path: "/api/v1/public/agency-applications/status",
        body: { token: "tok" },
        opts: { credentials: "omit" },
      },
    ]);
    answer = () =>
      ok({ status: "submitted", message: "Waiting.", applied_at: "2026-12-01T10:00:00Z", decided_at: null });
    submit("Show the status");
    await screen.findByText("Waiting. Applied on 1 December 2026.");
    answer = () => httpError(400, "This link is invalid or no longer works.");
    submit("Show the status");
    expect((await screen.findByRole("alert")).textContent).toMatch(/invalid or no longer works/);
  });

  it("says the link is incomplete when the token is missing", () => {
    render(<ResetPassword />);
    expect(screen.getByRole("alert").textContent).toMatch(/link is incomplete/);
  });

  it("checks that the passwords match before calling the API", async () => {
    render(<ResetPassword token="tok" />);
    type("New password", "one");
    type("Repeat the password", "two");
    submit("Save the new password");
    expect((await screen.findByRole("alert")).textContent).toBe("The passwords do not match.");
    expect(calls).toEqual([]);
  });

  it("accepts an invitation and opens the dashboard", async () => {
    answer = () => ok({ user: { role: "streamer" }, csrf_token: "t" });
    render(<AcceptInvite token="inv" />);
    type("Password", "secret-password");
    type("Repeat the password", "secret-password");
    submit("Create my account");
    await screen.findByText(/Opening your dashboard/);
    expect(calls[0]).toMatchObject({ body: { token: "inv", password: "secret-password", username: "" } });
    expect(assign).toHaveBeenCalledWith("https://dashboard.quicktestspace.site/");
  });
});
