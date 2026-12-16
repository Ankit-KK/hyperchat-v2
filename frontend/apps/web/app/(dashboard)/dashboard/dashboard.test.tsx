// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const session = vi.fn();
const logout = vi.fn(async () => ({ ok: true, status: 200, data: {} }));
vi.mock("../../../lib/browser-api", () => ({ browserApi: { session, logout, post: vi.fn() } }));
// CreatorHome has its own tests (onboarding.test.tsx), including where it shows Account; here it shows the Account
// node the shell gives it, so sign-out is tested as the shell wires it.
vi.mock("./onboarding", () => ({ CreatorHome: ({ account }: { account: unknown }) => account }));
const { default: DashboardShell } = await import("./page");

const assign = vi.fn();
beforeEach(() => {
  assign.mockReset();
  vi.stubGlobal("location", {
    origin: "https://dashboard.quicktestspace.site",
    pathname: "/settings",
    search: "?tab=1",
    assign,
  });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("dashboard session", () => {
  it("sends a signed-out visitor to the auth host and back here", async () => {
    session.mockResolvedValueOnce({
      ok: false,
      error: { kind: "unauthorized", status: 401, error: "Not signed in", code: null },
    });
    render(<DashboardShell />);
    await screen.findByText("You are not signed in.");
    expect(assign).toHaveBeenCalledWith(
      "https://auth.quicktestspace.site/?next=" + encodeURIComponent("/settings?tab=1"),
    );
  });

  it("stays signed in and says so when sign-out fails", async () => {
    session.mockResolvedValueOnce({
      ok: true,
      status: 200,
      data: { user: { email: "a@example.invalid" }, csrf_token: "t" },
    });
    logout.mockResolvedValueOnce({
      ok: false,
      error: { kind: "network", error: "The API could not be reached" },
    } as never);
    render(<DashboardShell />);
    fireEvent.click(await screen.findByRole("button", { name: "Sign out" }));
    expect((await screen.findByRole("alert")).textContent).toMatch(/Sign-out did not complete/);
    expect(assign).not.toHaveBeenCalled();
    expect(screen.getByText("Signed in as a@example.invalid.")).toBeTruthy();
  });

  it("signs out everywhere and returns to the sign-in page", async () => {
    session.mockResolvedValueOnce({
      ok: true,
      status: 200,
      data: { user: { email: "a@example.invalid" }, csrf_token: "t" },
    });
    render(<DashboardShell />);
    fireEvent.click(await screen.findByRole("button", { name: "Sign out everywhere" }));
    await screen.findByText("You are not signed in.");
    expect(logout).toHaveBeenCalledWith(true);
    expect(assign).toHaveBeenCalledWith("https://auth.quicktestspace.site/");
  });
});
