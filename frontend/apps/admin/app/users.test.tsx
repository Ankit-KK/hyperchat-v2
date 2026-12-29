// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, (...args: unknown[]) => Result>;
vi.mock("../lib/admin", async (original) => ({
  ...(await original<typeof import("../lib/admin")>()),
  users: Object.fromEntries(
    ["list", "change", "email", "revokeSessions"].map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name, args });
        return answers[name]!(...args);
      },
    ]),
  ),
}));
const stepUps: { expect: unknown }[] = [];
vi.mock("../lib/stepup", () => ({
  withStepUp: async (args: {
    send: (g: string | null) => Promise<Result>;
    expect: unknown;
    approve: (a: unknown) => Promise<boolean>;
  }) => {
    stepUps.push({ expect: args.expect });
    const approved = await args.approve({ ...(args.expect as object), params: { from: "api" } });
    return approved
      ? args.send("grant-1")
      : { ok: false, error: { kind: "http", status: 403, error: "not approved", code: "x" } };
  },
  grantHeaders: () => ({}),
}));
const { Users } = await import("./users");

const person = (over: object = {}) => ({
  id: "u2",
  email: "ravi@example.invalid",
  username: null,
  role: "streamer",
  streamer_id: "c1",
  is_active: true,
  has_password: true,
  locked: false,
  last_login_at: "2026-12-07T10:00:00Z",
  created_at: "2026-11-01T10:00:00Z",
  ...over,
});
const names = () => calls.map((c) => c.name);
const recheck = vi.fn();
const draft = { admin: "u1", enforcement: "draft", recheck };
const active = { admin: "u1", enforcement: "active", recheck };

beforeEach(() => {
  calls.length = 0;
  stepUps.length = 0;
  recheck.mockClear();
  sessionStorage.clear();
  localStorage.clear();
  answers = {
    list: () =>
      ok({
        total: 2,
        users: [
          person(),
          person({ id: "u1", email: "me@example.invalid", role: "admin", streamer_id: null }),
        ],
      }),
    change: () => ok({ user: person({ is_active: false }), changed: ["is_active"], sessions_revoked: 3 }),
    email: () =>
      ok({
        user: person(),
        changed: true,
        sessions_revoked: 1,
        reset_tokens_burned: 0,
        identities_removed: 1,
      }),
    revokeSessions: () => ok({ sessions_revoked: 2 }),
  };
});
afterEach(cleanup);

async function manage(ctx: typeof draft, email = "ravi@example.invalid") {
  render(<Users ctx={ctx} />);
  fireEvent.click(await screen.findByRole("button", { name: `Manage ${email}` }));
  return within(screen.getByRole("region", { name: email }));
}
const confirmPanel = () =>
  within(screen.getByRole("region", { name: /Confirm this change|Approve with your passkey/ }));

describe("accounts", () => {
  it("deactivates only after saying who is signed out and what stops working, with the resulting values", async () => {
    const href = window.location.href;
    const panel = await manage(draft);
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
    await act(async () => {
      fireEvent.click(panel.getByRole("button", { name: "Deactivate…" }));
    });
    const words = confirmPanel();
    expect(
      words.getByText(
        /Set ravi@example.invalid to: creator account, DEACTIVATED, linked to the creator c1. They are signed out everywhere. A deactivated account cannot sign in/,
      ),
    ).toBeTruthy();
    expect(words.getByText("false")).toBeTruthy(); // is_active, as it will be
    expect(names()).not.toContain("change");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm and send" }));
    });
    expect(calls.find((c) => c.name === "change")!.args).toEqual(["u2", { is_active: false }, null]);
    expect(names().filter((n) => n === "list")).toHaveLength(2);
    expect(screen.getByText("Saved. 3 session(s) were ended.")).toBeTruthy();
    expect(window.location.href).toBe(href);
    expect(sessionStorage.length + localStorage.length).toBe(0);
  });

  it("changes an email through admin.user.email on that account, saying everything it ends", async () => {
    const panel = await manage(active);
    fireEvent.change(panel.getByLabelText("New email"), { target: { value: "Ravi.New@Example.invalid" } });
    await act(async () => {
      fireEvent.submit(panel.getByRole("button", { name: "Change email…" }).closest("form")!);
    });
    expect(stepUps[0]!.expect).toEqual({ action: "admin.user.email", target: "user:u2" });
    expect(
      screen.getByText(
        /signed out everywhere, their open reset and verification links stop working, their Google sign-in links are removed/,
      ),
    ).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Approve with passkey" }));
    });
    expect(calls.find((c) => c.name === "email")!.args).toEqual([
      "u2",
      "Ravi.New@Example.invalid",
      "grant-1",
    ]);
  });

  it("changes the kind through admin.user.change on that account when enforcement is active", async () => {
    const panel = await manage(active);
    fireEvent.change(panel.getByLabelText("Kind"), { target: { value: "user" } });
    await act(async () => {
      fireEvent.submit(panel.getByRole("button", { name: "Change kind…" }).closest("form")!);
    });
    expect(stepUps[0]!.expect).toEqual({ action: "admin.user.change", target: "user:u2" });
    expect(panel.queryByRole("option", { name: "Administrator" })).toBeNull(); // invitation only
  });

  it("always asks before signing an account out everywhere, never through a passkey", async () => {
    const panel = await manage(active);
    await act(async () => {
      fireEvent.click(panel.getByRole("button", { name: "Sign out everywhere…" }));
    });
    expect(
      confirmPanel().getByText(
        /Sign ravi@example.invalid out everywhere: every open session of this account ends/,
      ),
    ).toBeTruthy();
    expect(stepUps).toEqual([]);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm and send" }));
    });
    expect(calls.find((c) => c.name === "revokeSessions")!.args).toEqual(["u2"]);
  });

  it("offers no kind, state or email change on your own account, and warns before signing yourself out", async () => {
    const panel = await manage(draft, "me@example.invalid");
    expect(panel.getByText(/This is your own account/)).toBeTruthy();
    expect(panel.queryByRole("button", { name: /Deactivate|Change email|Change kind/ })).toBeNull();
    await act(async () => {
      fireEvent.click(panel.getByRole("button", { name: "Sign out everywhere…" }));
    });
    expect(screen.getByText(/your own account \(me@example.invalid\): you are signed out too/)).toBeTruthy();
  });

  it("with no clear answer reads again, says it may have gone through, and never resends", async () => {
    answers.revokeSessions = () => ({ ok: false, error: { kind: "timeout", error: "No answer" } });
    const panel = await manage(draft);
    await act(async () => {
      fireEvent.click(panel.getByRole("button", { name: "Sign out everywhere…" }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm and send" }));
    });
    expect(screen.getByText(/It may have gone through/)).toBeTruthy();
    expect(names().filter((n) => n === "revokeSessions")).toHaveLength(1);
    expect(names().filter((n) => n === "list")).toHaveLength(2);
  });

  it("says in the API's words that no session was ended, and claims nothing else", async () => {
    const text = "No session was ended, because another action had not finished.";
    answers.revokeSessions = () => ({
      ok: false,
      error: { kind: "http", status: 503, error: text, code: "sessions_busy" },
    });
    const panel = await manage(draft);
    await act(async () => {
      fireEvent.click(panel.getByRole("button", { name: "Sign out everywhere…" }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm and send" }));
    });
    expect(screen.getByText(text)).toBeTruthy();
    expect(screen.queryByText(/may have gone through/)).toBeNull();
    expect(names().filter((n) => n === "revokeSessions")).toHaveLength(1);
  });

  it("says a failed read could not be loaded and retries on request", async () => {
    answers.list = () => ({ ok: false, error: { kind: "network", error: "x" } });
    render(<Users ctx={draft} />);
    expect(await screen.findByText("Could not be loaded. Try again.")).toBeTruthy();
    answers.list = () => ok({ total: 0, users: [] });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    });
    expect(await screen.findByText("No accounts found.")).toBeTruthy();
  });
});

describe("switching accounts", () => {
  it("starts the next account's panel empty, and an approval left open for the first is never sent", async () => {
    answers.list = () =>
      ok({
        total: 2,
        users: [person(), person({ id: "u3", email: "bee@example.invalid", streamer_id: null })],
      });
    render(<Users ctx={draft} />);
    fireEvent.click(await screen.findByRole("button", { name: "Manage ravi@example.invalid" }));
    const a = within(screen.getByRole("region", { name: "ravi@example.invalid" }));
    fireEvent.change(a.getByLabelText("New email"), { target: { value: "typed-for-ravi@example.invalid" } });
    fireEvent.change(a.getByLabelText("Link to creator id"), { target: { value: "c-for-ravi" } });
    fireEvent.change(a.getByLabelText("Kind"), { target: { value: "user" } });
    await act(async () => {
      fireEvent.submit(a.getByRole("button", { name: "Change email…" }).closest("form")!);
    });
    expect(screen.getByRole("region", { name: "Confirm this change" })).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Manage bee@example.invalid" }));
    });
    expect(screen.queryByRole("region", { name: "Confirm this change" })).toBeNull();
    const b = within(screen.getByRole("region", { name: "bee@example.invalid" }));
    expect((b.getByLabelText("New email") as HTMLInputElement).value).toBe("");
    expect((b.getByLabelText("Link to creator id") as HTMLInputElement).value).toBe("");
    expect((b.getByLabelText("Kind") as HTMLSelectElement).value).toBe("streamer");
    expect(names()).not.toContain("email");
    expect(names()).not.toContain("change");
  });
});
