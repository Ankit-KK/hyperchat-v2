// @vitest-environment jsdom
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
let answer: Result;
vi.mock("../lib/admin", async (original) => ({
  ...(await original<typeof import("../lib/admin")>()),
  ops: { alertDelivery: async () => answer },
}));
const { AlertDeliveryBanner } = await import("./alert-delivery-banner");

const healthy = () => ({
  failing_since: null as string | null,
  last_error: null as string | null,
  last_success_at: new Date().toISOString(),
  last_active_at: new Date().toISOString() as string | null,
  waiting: 0,
  waiting_critical: 0,
  oldest_waiting_at: null,
  needs_manual_resolution: 0,
  expired: 0,
  given_up_before_upgrade: 1,
  acknowledged: 0,
});
const recheck = vi.fn();
const show = async (over: object | null) => {
  if (over) answer = { ok: true, status: 200, data: { ...healthy(), ...over } };
  await act(async () => {
    render(<AlertDeliveryBanner ctx={{ admin: "a", enforcement: "active", recheck }} />);
  });
  return document.body.textContent ?? "";
};
beforeEach(() => recheck.mockClear());
afterEach(cleanup);

describe("AlertDeliveryBanner", () => {
  it("shows nothing while alerts are delivered", async () => {
    expect(await show({})).toBe("");
  });

  it("says since when Discord refuses alerts, and how many wait", async () => {
    const text = await show({
      failing_since: "2026-12-03T10:00:00Z",
      last_error: "discord_not_found",
      waiting: 4,
      waiting_critical: 1,
    });
    expect(screen.getByRole("alert")).toBeTruthy();
    expect(text).toContain("(discord_not_found)");
    expect(text).toContain("Waiting: 4, of which critical: 1.");
  });

  it("says when the delivery process is silent or never ran", async () => {
    expect(await show({ last_active_at: new Date(Date.now() - 6 * 60_000).toISOString() })).toContain(
      "silent since",
    );
    cleanup();
    expect(await show({ last_active_at: null })).toContain("has never run");
  });

  it("names critical alerts that need the owner even when delivery works again", async () => {
    expect(await show({ needs_manual_resolution: 2 })).toContain("need the owner's decision: 2.");
  });

  it("never reads a failed check as healthy, and a lost session goes back to the shell", async () => {
    answer = { ok: false, error: { kind: "network", status: 0, error: "x", code: null } };
    expect(await show(null)).toContain("could not be checked");
    cleanup();
    answer = { ok: false, error: { kind: "unauthorized", status: 401, error: "x", code: null } };
    await show(null);
    expect(recheck).toHaveBeenCalled();
  });
});
