// @vitest-environment jsdom
import type { ApiResult } from "@hyperchat/api-client";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { adminApi } from "../lib/api";
import { describe as words, useApproval, useGuard } from "./approval";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("what an approval says", () => {
  const close = (cause: string) =>
    words({ action: "agency.close", target: "agency:g1", params: { cause } }, 'the agency "Bright Talent"');
  it.each(["agency_request", "admin_decision"])(
    "closing an agency (%s): its people can still sign in and submit invoices",
    (cause) => {
      expect(close(cause)).toMatch(
        /is signed out, but can sign in again to see its balance and submit invoices for what it earned, unless a for-cause hold keeps it locked out/,
      );
      expect(close(cause)).not.toMatch(/cannot sign in/);
    },
  );
  it("closing an agency for cause: its people are locked out", () => {
    expect(close("for_cause")).toMatch(/is signed out and cannot sign in again/);
    expect(close("for_cause")).not.toMatch(/can sign in again|submit invoices/);
  });

  it.each(["agency.application.approve", "agency.application.reject"])(
    "%s: the applicant is told the decision by email, without the reason",
    (action) => {
      const said = words({ action, target: "agency-application:a1", params: {} });
      expect(said).toMatch(/told the decision by email .*without/);
      expect(said).not.toMatch(/no email/i);
    },
  );
  it("only the first activation of a creator emails its owner", () => {
    const said = (action: string) => words({ action, target: "creator:c1", params: {} });
    expect(said("creator.activate")).toMatch(/owner is told by email/);
    expect(said("creator.reactivate")).not.toMatch(/email/);
  });
});

describe("the new owner in an approval", () => {
  const owner = { id: "u1", email: "new@example.invalid", role: "admin" };
  const said = (user_id: string) =>
    words({ action: "creator.owner.assign", target: "creator:c1", params: { user_id } }, "Tsukii", owner);
  it("is named only for exactly the account that was read", () => {
    expect(said("u1")).toMatch(/The new owner is new@example\.invalid \(administrator\)\./);
    expect(said("u2")).not.toMatch(/new@example/);
    expect(said("u2")).toMatch(/account u2/);
  });
});

describe("useApproval", () => {
  it("declines an approval that is still open when another one starts, so no caller is left waiting", async () => {
    let approve!: ReturnType<typeof useApproval>["approve"];
    function Host() {
      const a = useApproval();
      approve = a.approve;
      return <>{a.panel}</>;
    }
    render(<Host />);
    let first: Promise<boolean> | undefined;
    act(() => {
      first = approve({ action: "application.reopen", target: "application:a", params: {} });
    });
    act(() => {
      void approve({ action: "application.reopen", target: "application:b", params: {} });
    });
    await expect(first!).resolves.toBe(false);
    expect(screen.getByText("application:b")).toBeTruthy(); // only the newest one is shown
    expect(screen.queryByText("application:a")).toBeNull();
  });
});

describe("useGuard on a page that read enforcement as active", () => {
  const expected = { action: "agency.close", target: "agency:g1" };
  const preview = { cause: "agency_request" };
  const approveButton = () => screen.queryByRole("button", { name: "Approve with passkey" });
  const press = (name: string) =>
    act(async () => {
      fireEvent.click(screen.getByRole("button", { name }));
    });
  /** Starts the change; `api` is the API's answer to a request without a grant. */
  async function start(api: ApiResult<string>) {
    const send = vi.fn<(grant: string | null) => Promise<ApiResult<string>>>(async () => api);
    let guard!: ReturnType<typeof useGuard>["guard"];
    function Host() {
      const g = useGuard({ admin: "u1", enforcement: "active", recheck: () => {} });
      guard = g.guard;
      return <>{g.panel}</>;
    }
    render(<Host />);
    let result!: Promise<ApiResult<string>>;
    await act(async () => {
      result = guard(expected, preview, send, { who: "Bright Talent" });
    });
    return { send, result };
  }
  const needsPasskey = (params: Record<string, unknown>): ApiResult<string> => ({
    ok: false,
    error: {
      kind: "http",
      status: 403,
      error: "Approve this action with your passkey",
      code: null,
      reason: "step_up_required",
      step_up: { ...expected, params },
    },
  });
  const options = () =>
    vi.spyOn(adminApi, "post").mockResolvedValue({ ok: false, error: { kind: "network", error: "stopped" } });

  it("sends nothing before it was approved, also when the API is back in draft", async () => {
    const { send, result } = await start({ ok: true, status: 200, data: "closed" } as ApiResult<string>);
    expect(send).not.toHaveBeenCalled();
    expect(screen.getByText('"agency_request"')).toBeTruthy();
    await press("Approve with passkey");
    expect(send.mock.calls).toEqual([[null]]);
    expect((await result).ok).toBe(true);
  });

  it("sends nothing at all when it is cancelled", async () => {
    const { send, result } = await start({ ok: true, status: 200, data: "closed" } as ApiResult<string>);
    await press("Cancel");
    expect((await result).ok).toBe(false);
    expect(send).not.toHaveBeenCalled();
  });

  it("asks once when the API wants a passkey for the same values", async () => {
    const post = options();
    const { result } = await start(needsPasskey(preview));
    await press("Approve with passkey");
    await result;
    expect(approveButton()).toBeNull();
    expect(post.mock.calls.map((c) => c.slice(0, 2))).toEqual([
      ["/api/v1/auth/mfa/assertion/options", { ...expected, params: preview }],
    ]);
  });

  it("asks again with the API's values when they differ from the ones shown", async () => {
    const post = options();
    const { result } = await start(needsPasskey({ cause: "for_cause" }));
    await press("Approve with passkey");
    expect(screen.getByText('"for_cause"')).toBeTruthy();
    expect(post).not.toHaveBeenCalled();
    await press("Cancel");
    expect((await result).ok).toBe(false);
    expect(post).not.toHaveBeenCalled();
  });
});
