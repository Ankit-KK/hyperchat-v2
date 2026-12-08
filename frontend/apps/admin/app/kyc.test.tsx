// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, (...args: unknown[]) => Result>;
const fake = (names: string[], prefix: string) =>
  Object.fromEntries(
    names.map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name: `${prefix}${name}`, args });
        return answers[`${prefix}${name}`]!(...args);
      },
    ]),
  );
vi.mock("../lib/admin", async (original) => ({
  ...(await original<typeof import("../lib/admin")>()),
  kyc: fake(
    [
      "creator",
      "restrict",
      "revokeGrace",
      "user",
      "refresh",
      "clearHold",
      "enforcement",
      "events",
      "preview",
    ],
    "",
  ),
  creators: fake(["list"], "creators."),
  users: fake(["list"], "users."),
}));
const stepUps: { expect: unknown }[] = [];
vi.mock("../lib/stepup", () => ({
  withStepUp: async (args: {
    send: (g: string | null) => Promise<Result>;
    expect: unknown;
    approve: (a: unknown) => Promise<boolean>;
  }) => {
    stepUps.push({ expect: args.expect });
    const approved = await args.approve({ ...(args.expect as object), params: { hold_id: "h1" } });
    return approved
      ? args.send("grant-1")
      : { ok: false, error: { kind: "http", status: 403, error: "no", code: "x" } };
  },
  grantHeaders: () => ({}),
}));
const { Kyc } = await import("./kyc");

const creatorView = (over: object = {}) => ({
  streamer_id: "c1",
  streamer_slug: "tsukii",
  status: "active",
  kyc_track: "legacy",
  owner_id: "u2",
  owner_is_baseline: true,
  owner_active: true,
  owner_kyc_approved: false,
  open_restrictions: 0,
  grace_expires_at: "2026-12-20T00:00:00Z",
  block_now: null,
  block_when_active: "kyc_required",
  block_when_closed: null,
  restrictions: [],
  grace_grants: [
    {
      id: "g1",
      granted_at: "2026-12-01T00:00:00Z",
      expires_at: "2099-12-20T00:00:00Z",
      granted_by: "op",
      reason: "legacy",
      revoked_at: null,
      revoke_reason: null,
    },
  ],
  ...over,
});
const userView = (over: object = {}) => ({
  approved: true,
  state: "approved",
  provider_status: "Approved",
  updated_at: "2026-12-01T00:00:00Z",
  pan_status: "non_pan",
  payout_hold: { held: true, reason: "non_pan_kyc", since: "2026-12-01T00:00:00Z" },
  sessions: [
    {
      session_id: "didit-session-1",
      provider_status: "Approved",
      approved_at: null,
      created_at: "2026-12-01T00:00:00Z",
      check_statuses: {},
    },
  ],
  events: [],
  ...over,
});
const names = () => calls.map((c) => c.name);
const recheck = vi.fn();
const draft = { admin: "u1", enforcement: "draft", recheck };
const active = { admin: "u1", enforcement: "active", recheck };

beforeEach(() => {
  calls.length = 0;
  stepUps.length = 0;
  sessionStorage.clear();
  localStorage.clear();
  answers = {
    enforcement: () =>
      ok({
        enforcement: {
          state: "draft",
          generation: 1,
          grace_max_days: 30,
          activated_at: null,
          closed_at: null,
        },
        open_grace_grants: 1,
        open_restrictions: 0,
        witness: { configured: true, problem: null },
        new_donations_fail_closed: false,
      }),
    events: () =>
      ok({
        events: [
          {
            action: "grace_granted",
            streamer_id: "c1",
            operator: "op",
            detail: null,
            created_at: "2026-12-01T00:00:00Z",
          },
        ],
      }),
    preview: () =>
      ok({
        summary: {
          creators: 3,
          eligible_now: 3,
          eligible_when_active: 2,
          eligible_when_closed: 3,
          would_lose_new_donations_when_active: 1,
          grace_candidates: 1,
          without_owner: 0,
          owner_changed: 0,
        },
        creators: [
          { streamer_id: "c1", streamer_slug: "tsukii", block_now: null, block_when_active: "kyc_required" },
        ],
      }),
    creator: () => ok(creatorView()),
    restrict: () => ok(creatorView({ open_restrictions: 1 })),
    revokeGrace: () => ok({ ...creatorView({ grace_grants: [] }), revoked: 1 }),
    user: () => ok(userView()),
    refresh: () => ok({ ...userView(), refresh: "unchanged" }),
    clearHold: () => ok(userView({ payout_hold: { held: false, reason: null, since: null } })),
    "creators.list": () =>
      ok({
        total: 1,
        creators: [{ id: "c1", slug: "tsukii", name: "Tsukii", status: "active", claimed: true }],
      }),
    "users.list": () =>
      ok({ total: 1, users: [{ id: "u2", email: "ravi@example.invalid", role: "streamer" }] }),
  };
});
afterEach(cleanup);

async function pickCreator(ctx = draft) {
  render(<Kyc ctx={ctx} />);
  await screen.findByText("Enforcement: draft");
  fireEvent.change(screen.getByLabelText("Creator name or address"), { target: { value: "tsu" } });
  await act(async () => {
    fireEvent.submit(screen.getByLabelText("Creator name or address").closest("form")!);
  });
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Tsukii (/tsukii)" }));
  });
  return within(await screen.findByRole("region", { name: /^Tsukii/ }));
}
async function pickAccount(ctx = draft) {
  render(<Kyc ctx={ctx} />);
  await screen.findByText("Enforcement: draft");
  fireEvent.change(screen.getByLabelText("Email or username"), { target: { value: "ravi" } });
  await act(async () => {
    fireEvent.submit(screen.getByLabelText("Email or username").closest("form")!);
  });
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "ravi@example.invalid" }));
  });
  return within(await screen.findByRole("region", { name: "ravi@example.invalid" }));
}
const panel = () =>
  within(screen.getByRole("region", { name: /Confirm this change|Approve with your passkey/ }));

describe("KYC", () => {
  it("shows enforcement with its preview and events, and offers no way to change it", async () => {
    render(<Kyc ctx={draft} />);
    expect(await screen.findByText("Enforcement: draft")).toBeTruthy();
    expect(screen.getByText(/Only HyperChat's operator can activate or close enforcement/)).toBeTruthy();
    expect(screen.getByText(/would lose new donations when active: \/tsukii/i)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /activate|close|grant|lift/i })).toBeNull();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("pages the enforcement events past 50, asking for the second page with offset 50", async () => {
    const event = (n: number) => ({
      action: `event_${n}`,
      streamer_id: "c1",
      operator: null,
      detail: null,
      created_at: "2026-12-01T00:00:00Z",
    });
    answers.events = (offset) =>
      ok({ events: Array.from({ length: offset === 0 ? 50 : 2 }, (_, n) => event(Number(offset) + n + 1)) });
    render(<Kyc ctx={draft} />);
    expect(await screen.findByText("1-50")).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Next" }));
    });
    expect(await screen.findByText("51-52")).toBeTruthy();
    expect(screen.getByText(/event_52/)).toBeTruthy();
    expect(calls.filter((c) => c.name === "events").map((c) => c.args)).toEqual([[0], [50]]);
    expect((screen.getByRole("button", { name: "Next" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("restricts a creator only after saying what stops, sends it once even with enforcement active", async () => {
    const view = await pickCreator(active);
    expect(view.getByText("owner's identity not verified", { exact: false })).toBeTruthy();
    expect(view.queryByRole("button", { name: /Lift/ })).toBeNull(); // operator only
    await act(async () => {
      fireEvent.submit(view.getByRole("button", { name: "Restrict…" }).closest("form")!);
    });
    expect(
      panel().getByText(
        /stops taking new donations and cannot be activated until HyperChat's operator lifts the restriction/,
      ),
    ).toBeTruthy();
    expect(stepUps).toEqual([]);
    expect(names()).not.toContain("restrict");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm and send" }));
    });
    expect(calls.filter((c) => c.name === "restrict").map((c) => c.args)).toEqual([
      ["c1", { reason: "identity_concern", note: null }],
    ]);
    expect(names().filter((n) => n === "creator")).toHaveLength(2); // read back
  });

  it("never sends a restriction twice when the answer is unclear (the API adds one on every call)", async () => {
    answers.restrict = () => ({
      ok: false,
      error: {
        kind: "http",
        status: 503,
        error: "The change was saved but the restore witness could not be written",
        code: null,
      },
    });
    const view = await pickCreator();
    await act(async () => {
      fireEvent.submit(view.getByRole("button", { name: "Restrict…" }).closest("form")!);
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm and send" }));
    });
    expect(screen.getByText(/The change was saved but .* It may have gone through/)).toBeTruthy();
    expect(names().filter((n) => n === "restrict")).toHaveLength(1);
  });

  it("ends grace only with a reason and after saying who stops taking donations", async () => {
    const view = await pickCreator();
    fireEvent.change(view.getByLabelText("Reason for ending grace (required)"), {
      target: { value: "Owner  changed" },
    });
    await act(async () => {
      fireEvent.submit(view.getByRole("button", { name: "End grace…" }).closest("form")!);
    });
    expect(
      panel().getByText(/End all of "Tsukii" \(\/tsukii\)'s KYC grace.*Reason: Owner changed/),
    ).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm and send" }));
    });
    expect(calls.find((c) => c.name === "revokeGrace")!.args).toEqual(["c1", "Owner changed"]);
    expect(screen.getByText("1 grace grant(s) ended.")).toBeTruthy();
  });

  it("releases a payout hold through kyc.payout_hold.clear on that account", async () => {
    const view = await pickAccount(active);
    expect(view.getByText(/verified without a PAN card/)).toBeTruthy();
    expect(document.body.textContent).not.toContain("didit-session-1"); // provider ids are not shown
    fireEvent.change(view.getByLabelText("Reason for releasing the payout hold (required)"), {
      target: { value: "PAN checked by hand" },
    });
    await act(async () => {
      fireEvent.submit(view.getByRole("button", { name: "Release payout hold…" }).closest("form")!);
    });
    expect(stepUps[0]!.expect).toEqual({ action: "kyc.payout_hold.clear", target: "user:u2" });
    expect(screen.getByText(/Release the payout hold of ravi@example.invalid/)).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Approve with passkey" }));
    });
    expect(calls.find((c) => c.name === "clearHold")!.args).toEqual(["u2", "PAN checked by hand", "grant-1"]);
    expect(sessionStorage.length + localStorage.length).toBe(0);
  });

  it("asks before a refresh and says it never approves", async () => {
    const view = await pickAccount(active);
    await act(async () => {
      fireEvent.click(view.getByRole("button", { name: "Ask the provider again…" }));
    });
    expect(panel().getByText(/It never approves anyone/)).toBeTruthy();
    expect(stepUps).toEqual([]);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm and send" }));
    });
    expect(calls.filter((c) => c.name === "refresh").map((c) => c.args)).toEqual([["u2"]]);
  });

  it("says a failed read could not be loaded and retries on request", async () => {
    answers.enforcement = () => ({ ok: false, error: { kind: "network", error: "x" } });
    render(<Kyc ctx={draft} />);
    expect(await screen.findByText("Could not be loaded. Try again.")).toBeTruthy();
  });
});

describe("KYC review fixes", () => {
  it("offers to end grace only while a grant is unrevoked and not expired", async () => {
    answers.creator = () =>
      ok(
        creatorView({
          grace_grants: [
            {
              id: "g0",
              granted_at: "2026-01-01T00:00:00Z",
              expires_at: "2026-02-01T00:00:00Z",
              granted_by: "op",
              reason: "old",
              revoked_at: null,
              revoke_reason: null,
            },
          ],
        }),
      );
    const view = await pickCreator();
    expect(view.queryByRole("button", { name: "End grace…" })).toBeNull();
  });

  it("with both views open, starting a second change declines the first, and neither stays busy", async () => {
    const creator = await pickCreator();
    fireEvent.change(screen.getByLabelText("Email or username"), { target: { value: "ravi" } });
    await act(async () => {
      fireEvent.submit(screen.getByLabelText("Email or username").closest("form")!);
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "ravi@example.invalid" }));
    });
    const account = within(await screen.findByRole("region", { name: "ravi@example.invalid" }));
    await act(async () => {
      fireEvent.submit(creator.getByRole("button", { name: "Restrict…" }).closest("form")!);
    });
    expect(screen.getByText(/stops taking new donations and cannot be activated/)).toBeTruthy();
    await act(async () => {
      fireEvent.click(account.getByRole("button", { name: "Ask the provider again…" }));
    });
    expect(screen.queryByText(/stops taking new donations and cannot be activated/)).toBeNull(); // the first is declined
    expect(screen.getByText("The change was not confirmed.")).toBeTruthy(); // and the creator view is told so
    expect(creator.getByRole("button", { name: "Restrict…" }).matches(":disabled")).toBe(false); // not left busy
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm and send" }));
    });
    expect(names().filter((n) => n === "restrict" || n === "refresh")).toEqual(["refresh"]);
  });
});
