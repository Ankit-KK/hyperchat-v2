// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const signedOut: Result = {
  ok: false,
  error: { kind: "unauthorized", status: 401, error: "Not signed in", code: null },
};
const calls: string[] = [];
let answers: Record<string, () => Result | Promise<Result>>;
vi.mock("../lib/api", () => ({
  adminApi: {
    session: async () => (calls.push("session"), answers.session!()),
    login: async () => (calls.push("login"), answers.login!()),
    logout: async () => (calls.push("logout"), answers.logout!()),
    get: async (path: string) => (calls.push(`GET ${path}`), answers[`GET ${path}`]!()),
    post: async (path: string) => (calls.push(`POST ${path}`), answers[`POST ${path}`]!()),
  },
}));
const verifySession = vi.fn(async () => ({ ok: true, data: { aal: 2 } }));
vi.mock("../lib/stepup", () => ({ verifySession, registerPasskey: vi.fn() }));
// The screens have their own tests (screens.test.tsx); here only whether the shell lets them show.
vi.mock("./applications", async (original) => ({
  ...(await original<typeof import("./applications")>()),
  Applications: () => <p>applications screen</p>,
}));
vi.mock("./alert-delivery-banner", () => ({ AlertDeliveryBanner: () => null }));
vi.mock("./invites", () => ({ Invites: () => <p>invitations screen</p> }));
const { AdminShell } = await import("./admin-shell");

const admin = {
  csrf_token: "t",
  user: { id: "u1", email: "admin@example.invalid", role: "admin", streamer_id: null, username: null },
};
const status = (over: object = {}) =>
  ok({
    enforcement: "active",
    aal: 2,
    mfa_required: false,
    verifier: "ok",
    credentials: [{ fingerprint: "SHA256:ab", status: "active" }],
    ...over,
  });

beforeEach(() => {
  calls.length = 0;
  verifySession.mockClear();
  answers = {
    session: () => ok(admin),
    login: () => ok(admin),
    "GET /api/v1/auth/mfa/status": () => status(),
    logout: () => ok({ success: true }),
    "GET /api/v1/auth/mfa/credentials": () => ok({ credentials: [] }),
  };
});
afterEach(cleanup);

const home = () => screen.queryByRole("heading", { name: "Administration" });

describe("admin shell", () => {
  it("opens for a signed-in administrator whose session has the assurance the API asks for", async () => {
    render(<AdminShell />);
    expect(await screen.findByRole("heading", { name: "Administration" })).toBeTruthy();
    expect(screen.getByText("Signed in as admin@example.invalid.")).toBeTruthy();
    const { violations } = await axe.run(document.body);
    expect(violations).toEqual([]);
  });

  it("signs in from the form, then reads the session again", async () => {
    let signedIn = false;
    answers.session = () => (signedIn ? ok(admin) : signedOut);
    answers.login = () => ((signedIn = true), ok(admin));
    render(<AdminShell />);
    await screen.findByRole("heading", { name: "Sign in" });
    expect(home()).toBeNull();
    fireEvent.change(screen.getByLabelText("Email"), { target: { value: "admin@example.invalid" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "pw" } });
    await act(async () => {
      fireEvent.submit(screen.getByRole("button", { name: "Sign in" }).closest("form")!);
    });
    expect(await screen.findByRole("heading", { name: "Administration" })).toBeTruthy();
    await waitFor(() =>
      expect(calls).toEqual([
        "session",
        "login",
        "session",
        "GET /api/v1/auth/mfa/status",
        "GET /api/v1/auth/mfa/credentials",
      ]),
    );
  });

  it("stays closed without the assurance the API asks for, and offers the passkey", async () => {
    answers["GET /api/v1/auth/mfa/status"] = () => status({ aal: 1, mfa_required: true });
    render(<AdminShell />);
    await screen.findByText(/Verify with your passkey to open/);
    expect(home()).toBeNull();
    answers["GET /api/v1/auth/mfa/status"] = () => status();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Verify with your passkey" }));
    });
    expect(verifySession).toHaveBeenCalledWith(expect.anything(), "u1", undefined);
    expect(await screen.findByRole("heading", { name: "Administration" })).toBeTruthy();
  });

  it("stays closed when the passkey status cannot be read", async () => {
    answers["GET /api/v1/auth/mfa/status"] = () => ({
      ok: false,
      error: { kind: "http", status: 503, error: "Passkey verification is not configured", code: null },
    });
    render(<AdminShell />);
    await screen.findByText(/administration stays closed/);
    expect(home()).toBeNull();
  });

  it("shows nothing of the administration to an account that is not an administrator", async () => {
    answers.session = () => ok({ ...admin, user: { ...admin.user, role: "streamer" } });
    render(<AdminShell />);
    await screen.findByText(/is not an administrator account/);
    expect(home()).toBeNull();
    expect(calls).not.toContain("GET /api/v1/auth/mfa/status");
    // the API refuses a sign-out from this site for such an account; signing in as an administrator works
    expect(screen.queryByRole("button", { name: "Sign out" })).toBeNull();
    expect(screen.getByRole("heading", { name: "Sign in" })).toBeTruthy();
  });

  it("signs out and shows the sign-in form", async () => {
    render(<AdminShell />);
    await screen.findByRole("heading", { name: "Administration" });
    answers.session = () => signedOut;
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    });
    expect(screen.getByRole("heading", { name: "Sign in" })).toBeTruthy();
    expect(home()).toBeNull();
    expect(calls).toContain("logout");
  });

  it("keeps the administration open and says so when the API could not sign out", async () => {
    // the API's 503 while another action of the same person is unfinished: the session is still live
    const text =
      "You are still signed in, because another action of yours had not finished. Please try again in a moment.";
    answers.logout = () => ({ ok: false, error: { kind: "http", status: 503, error: text, code: null } });
    render(<AdminShell />);
    await screen.findByRole("heading", { name: "Administration" });
    const before = calls.filter((c) => c === "session").length;
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    });
    expect(screen.getByText(text)).toBeTruthy();
    expect(home()).toBeTruthy();
    expect(calls.filter((c) => c === "session")).toHaveLength(before);

    answers.logout = () => ok({ success: true });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    });
    await act(async () => {
      fireEvent.submit(screen.getByRole("button", { name: "Sign in" }).closest("form")!);
    });
    expect(await screen.findByRole("heading", { name: "Administration" })).toBeTruthy();
    expect(screen.queryByText(text)).toBeNull(); // the old message is gone after signing in again
  });

  it.each([
    ["no answer", { kind: "timeout", error: "No answer within 20000 ms" }],
    ["a 502 on the way", { kind: "http", status: 502, error: "Bad gateway", code: null }],
    [
      "a success that cannot be read",
      { kind: "http", status: 200, error: "The API answered with an unreadable body", code: null },
    ],
  ])("closes and reads the session again after %s: the sign-out may have happened", async (_name, error) => {
    answers.logout = () => ({ ok: false, error });
    render(<AdminShell />);
    await screen.findByRole("heading", { name: "Administration" });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    });
    expect(home()).toBeNull();
    answers.session = () => signedOut;
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    });
    expect(screen.getByRole("heading", { name: "Sign in" })).toBeTruthy();
  });

  it("sends one sign-out while the first is unanswered", async () => {
    let finish!: (r: Result) => void;
    answers.logout = () => new Promise<Result>((resolve) => (finish = resolve));
    render(<AdminShell />);
    await screen.findByRole("heading", { name: "Administration" });
    const button = screen.getByRole<HTMLButtonElement>("button", { name: "Sign out" });
    await act(async () => {
      fireEvent.click(button);
    });
    expect(button.disabled).toBe(true);
    fireEvent.click(button);
    expect(calls.filter((c) => c === "logout")).toHaveLength(1);
    await act(async () => finish(ok({ success: true })));
    expect(screen.getByRole("heading", { name: "Sign in" })).toBeTruthy();
  });
});

describe("own passkeys", () => {
  it("adds each passkey's dates to the list", async () => {
    answers["GET /api/v1/auth/mfa/credentials"] = () =>
      ok({
        credentials: [
          {
            fingerprint: "SHA256:ab",
            status: "active",
            created_at: "2026-12-01T10:00:00Z",
            approved_at: "2026-12-02T10:00:00Z",
            last_used_at: null,
            revoked_at: null,
          },
        ],
      });
    render(<AdminShell />);
    const dates = await screen.findByText(/^Added .* · approved /);
    expect(dates.textContent).not.toMatch(/last used|revoked/);
  });

  it("keeps the list and opens administration when the dates cannot be read", async () => {
    answers["GET /api/v1/auth/mfa/credentials"] = () => ({
      ok: false,
      error: { kind: "http", status: 503, error: "unavailable" },
    });
    render(<AdminShell />);
    expect(await screen.findByRole("heading", { name: "Administration" })).toBeTruthy();
    expect(screen.getByText("SHA256:ab")).toBeTruthy();
    expect(screen.queryByText(/^Added /)).toBeNull();
  });
});
