// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, (...args: unknown[]) => Result | Promise<Result>>;
const NAMES = [
  "list",
  "classify",
  "create",
  "status",
  "rename",
  "assignOwner",
  "transferOwner",
  "soundboard",
  "setFeeRate",
  "onboarding",
  "autoActivation",
];
vi.mock("../lib/admin", async (original) => ({
  ...(await original<typeof import("../lib/admin")>()),
  creators: Object.fromEntries(
    NAMES.map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name, args });
        return answers[name]!(...args);
      },
    ]),
  ),
  users: {
    one: async (id: string) => {
      calls.push({ name: "account", args: [id] });
      return answers.account!(id);
    },
  },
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
const { Creators } = await import("./creators");
const { Onboarding } = await import("./onboarding");

const creator = (over: object = {}) => ({
  id: "c1",
  slug: "tsukii",
  name: "Tsukii",
  status: "pending",
  razorpay_account: "primary",
  pusher_group: 1,
  order_prefix: "tsu_rp_",
  brand_color: null,
  text_approval_required: false,
  voice_approval_required: true,
  media_approval_required: true,
  claimed: true,
  created_at: "2026-12-01T10:00:00Z",
  classification: null,
  ...over,
});
const names = () => calls.map((c) => c.name);
const recheck = vi.fn();
const draft = { admin: "u1", enforcement: "draft", recheck };
const active = { admin: "u1", enforcement: "active", recheck };
const refused = (status: number, error: string): Result => ({
  ok: false,
  error: { kind: "http", status, error, code: null },
});
const noAnswer: Result = { ok: false, error: { kind: "network", error: "The API could not be reached" } };

beforeEach(() => {
  calls.length = 0;
  stepUps.length = 0;
  recheck.mockClear();
  answers = {
    account: (id) => ok({ user: { id, email: "new@example.invalid", role: "streamer", is_active: true } }),
    list: () => ok({ total: 1, creators: [creator()] }),
    classify: () => ok({ classification: "test", creator_ids: ["c1", "c2"] }),
    status: () => ok({ creator: creator({ status: "active" }), donation_block: "kyc_required" }),
    create: () => ok({ creator: creator({ id: "c2", slug: "new-one", name: "New One" }) }),
    transferOwner: () =>
      ok({
        creator: creator(),
        changed: true,
        previous_owner_id: "u-old",
        sessions_revoked: 2,
        old_owner_unlinked: true,
        active_obs_tokens: 0,
        donation_block: null,
      }),
    rename: () => ok({ result: "applied", name: "Tsukii Live", changes_remaining: 2 }),
    soundboard: () => ok({ creator_id: "c1", soundboard_enabled: true, changed: true }),
    onboarding: () =>
      ok({
        total: 1,
        creators: [
          {
            streamer_id: "c1",
            slug: "tsukii",
            status: "pending",
            track: "standard",
            qualifies_for_auto_activation: true,
            conditions: [
              { condition: "kyc_approved", state: "missing", detail: null, blocking: true },
              { condition: "background", state: "ok", detail: null, blocking: false },
            ],
            ready_for_activation: false,
            signup_id: "s1",
            invite_delivery: null,
          },
        ],
      }),
    autoActivation: () =>
      ok({
        enabled: false,
        changed_at: null,
        changed_by: null,
        approval_reference: null,
        total: 0,
        activations: [],
      }),
  };
});
afterEach(cleanup);

async function manage(ctx = draft, status = "pending") {
  answers.list = () => ok({ total: 1, creators: [creator({ status })] });
  render(<Creators ctx={ctx} />);
  fireEvent.click(await screen.findByRole("button", { name: "Manage Tsukii" }));
  return within(screen.getByRole("region", { name: /Tsukii/ }));
}
const confirmPanel = () =>
  within(screen.getByRole("region", { name: /Confirm this change|Approve with your passkey/ }));

describe("creators", () => {
  it("renames a creator with a passkey for exactly the new name, also in draft", async () => {
    const panel = await manage();
    fireEvent.change(panel.getByLabelText("New display name (at most 3 changes in 30 days)"), {
      target: { value: " Tsukii   Live " },
    });
    await act(async () => {
      fireEvent.click(panel.getByRole("button", { name: "Rename…" }));
    });
    expect(names()).not.toContain("rename");
    expect(confirmPanel().getByText(/Rename the creator/)).toBeTruthy();
    await act(async () => {
      fireEvent.click(confirmPanel().getByRole("button", { name: "Approve with passkey" }));
    });
    expect(stepUps.at(-1)!.expect).toEqual({
      action: "creator.rename",
      target: "creator:c1",
      params: { name: "Tsukii Live" },
    });
    expect(calls.find((c) => c.name === "rename")!.args).toEqual(["tsukii", "Tsukii Live", "grant-1"]);
    expect(await screen.findByText("Renamed to Tsukii Live.")).toBeTruthy();
  });

  it("classifies only creators chosen one by one, shown by name, with one reason and one passkey, also in draft", async () => {
    const other = creator({ id: "c2", slug: "mira", name: "Mira", classification: "real" });
    answers.list = () => ok({ total: 2, creators: [other, creator()] });
    render(<Creators ctx={draft} />);
    expect(await screen.findByText(/tsukii .* Not classified/)).toBeTruthy();
    expect(screen.queryByText(/select all/i)).toBeNull();
    fireEvent.click(screen.getByRole("checkbox", { name: "Choose Mira to classify" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Choose Tsukii to classify" }));
    const panel = within(screen.getByRole("region", { name: /Classify 2 creator/ }));
    expect(panel.getByText("Mira") && panel.getByText("Tsukii")).toBeTruthy();
    const mark = panel.getByRole("button", { name: "Mark as test…" }) as HTMLButtonElement;
    expect(mark.disabled).toBe(true); // a reason first
    fireEvent.change(panel.getByLabelText(/Why they are real or a test/), { target: { value: " demo " } });
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
    await act(async () => {
      fireEvent.click(mark);
    });
    const words = within(await screen.findByRole("region", { name: "Approve with your passkey" }));
    expect(words.getByText(/"Mira" \(\/mira\), "Tsukii" \(\/tsukii\)/)).toBeTruthy();
    expect(stepUps).toEqual([
      // printf 'c1,c2' | sha256sum
      {
        expect: {
          action: "creator.classify",
          target: "creators:442183c741eed348c8c62dd64b20e0b42d740cc7f92f0a189c973983c106c64d",
        },
      },
    ]);
    expect(names()).not.toContain("classify");
    await act(async () => {
      fireEvent.click(words.getByRole("button", { name: "Approve with passkey" }));
    });
    expect(calls.find((c) => c.name === "classify")!.args).toEqual([
      { creator_ids: ["c1", "c2"], classification: "test", reason: "demo" },
      "grant-1",
    ]);
    expect(screen.queryByRole("region", { name: /Classify/ })).toBeNull();
  });

  it("declines an open approval when the chosen list changes", async () => {
    render(<Creators ctx={draft} />);
    fireEvent.click(await screen.findByRole("checkbox", { name: "Choose Tsukii to classify" }));
    fireEvent.change(screen.getByLabelText(/Why they are real or a test/), { target: { value: "demo" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Mark as real…" }));
    });
    expect(await screen.findByRole("region", { name: "Approve with your passkey" })).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("checkbox", { name: "Choose Tsukii to classify" }));
    });
    expect(screen.queryByRole("region", { name: "Approve with your passkey" })).toBeNull();
    expect(names()).not.toContain("classify");
  });

  it("activates only after saying in plain words what goes live, sends once, reads the list again", async () => {
    const panel = await manage();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
    await act(async () => {
      fireEvent.click(panel.getByRole("button", { name: "Activate…" }));
    });
    expect(
      confirmPanel().getByText(/Activate "Tsukii" \(\/tsukii\): its public page goes live at once/),
    ).toBeTruthy();
    expect(confirmPanel().getByText('"pending"')).toBeTruthy();
    expect(names()).not.toContain("status");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm and send" }));
    });
    expect(calls.find((c) => c.name === "status")!.args).toEqual([
      "c1",
      "activate",
      { expected_status: "pending", reason: null },
      null,
    ]);
    expect(names().filter((n) => n === "list")).toHaveLength(2);
    expect(
      screen.getByText(/It cannot take new donations yet: its owner has no approved identity verification/),
    ).toBeTruthy();
  });

  it("always asks before suspending, even with enforcement active, and says what stops and for whom", async () => {
    const panel = await manage(active, "active");
    fireEvent.change(panel.getByLabelText("Reason for suspending (required)"), {
      target: { value: "Fraud  report" },
    });
    await act(async () => {
      fireEvent.click(panel.getByRole("button", { name: "Suspend…" }));
    });
    expect(
      confirmPanel().getByText(
        /Suspend "Tsukii" \(\/tsukii\): its public page disappears.*refuses new donations.*Reason: Fraud report/,
      ),
    ).toBeTruthy();
    expect(stepUps).toEqual([]); // no passkey route; asked all the same
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm and send" }));
    });
    expect(calls.find((c) => c.name === "status")!.args).toEqual([
      "c1",
      "suspend",
      { expected_status: "active", reason: "Fraud report" },
      null,
    ]);
  });

  it("moves the owner only through an approval of exactly that creator, naming who is signed out", async () => {
    const panel = await manage(active);
    fireEvent.change(panel.getByLabelText("Current owner's account id"), { target: { value: "u-old" } });
    fireEvent.change(panel.getByLabelText("New owner's account id"), { target: { value: "u-new" } });
    await act(async () => {
      fireEvent.submit(panel.getByRole("button", { name: "Move owner…" }).closest("form")!);
    });
    expect(stepUps[0]!.expect).toEqual({ action: "creator.owner.transfer", target: "creator:c1" });
    expect(screen.getByText(/The current owner is signed out everywhere/)).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Approve with passkey" }));
    });
    expect(calls.find((c) => c.name === "transferOwner")!.args).toEqual([
      "c1",
      { user_id: "u-new", expected_owner_id: "u-old" },
      "grant-1",
    ]);
    expect(
      screen.getByText(/2 session\(s\) of the old owner were ended. Its OBS links stopped working/),
    ).toBeTruthy();
  });

  const typeOwner = async (panel: Awaited<ReturnType<typeof manage>>, claimed: boolean, id = "u-new") => {
    if (claimed)
      fireEvent.change(panel.getByLabelText("Current owner's account id"), { target: { value: "u-old" } });
    fireEvent.change(panel.getByLabelText(claimed ? "New owner's account id" : "Owner's account id"), {
      target: { value: id },
    });
    await act(async () => {
      fireEvent.submit(
        panel.getByRole("button", { name: claimed ? "Move owner…" : "Make owner…" }).closest("form")!,
      );
    });
  };
  const manageOwner = async (claimed: boolean, ctx = draft) => {
    answers.list = () => ok({ total: 1, creators: [creator({ claimed })] });
    render(<Creators ctx={ctx} />);
    fireEvent.click(await screen.findByRole("button", { name: "Manage Tsukii" }));
    return within(screen.getByRole("region", { name: /Tsukii/ }));
  };

  it.each([true, false])(
    "shows the new owner's email and kind before it is approved (claimed: %s)",
    async (claimed) => {
      await typeOwner(await manageOwner(claimed), claimed);
      expect(
        confirmPanel().getByText(/The new owner is new@example\.invalid \(creator account\)\./),
      ).toBeTruthy();
      expect(names()).toContain("account");
      expect(names()).not.toContain(claimed ? "transferOwner" : "assignOwner");
    },
  );

  it.each([
    ["the read fails", () => noAnswer, /could not be read, so nothing was asked or sent/],
    [
      "there is no such account",
      () => refused(404, "User not found"),
      /could not be read, so nothing was asked or sent/,
    ],
    [
      "the account is deactivated",
      (id: unknown) => ok({ user: { id, email: "new@example.invalid", role: "streamer", is_active: false } }),
      /is deactivated, so it cannot own a creator/,
    ],
    [
      "the answer is another account",
      () => ok({ user: { id: "u-x", email: "x@example.invalid", role: "streamer", is_active: true } }),
      /could not be read, so nothing was asked or sent/,
    ],
  ])("offers no approval when %s", async (_, account, text) => {
    for (const ctx of [draft, active])
      for (const claimed of [true, false]) {
        answers.account = account;
        await typeOwner(await manageOwner(claimed, ctx), claimed);
        expect(screen.getByText(text)).toBeTruthy();
        expect(screen.queryByRole("region", { name: /Confirm this change|Approve with/ })).toBeNull();
        expect(stepUps).toEqual([]);
        expect(names()).not.toContain("transferOwner");
        expect(names()).not.toContain("assignOwner");
        cleanup();
      }
  });

  it("asks nothing when another creator is picked while the new owner is being read", async () => {
    let answer!: (r: Result) => void;
    answers.account = () => new Promise<Result>((resolve) => (answer = resolve)) as unknown as Result;
    await typeOwner(await manageOwner(true), true);
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await act(async () => {
      answer(ok({ user: { id: "u-new", email: "new@example.invalid", role: "user", is_active: true } }));
    });
    expect(screen.queryByRole("region", { name: "Confirm this change" })).toBeNull();
    expect(names()).not.toContain("transferOwner");
  });

  it("creates a creator through creator.create on creator:new", async () => {
    render(<Creators ctx={active} />);
    await screen.findByRole("button", { name: "Manage Tsukii" });
    fireEvent.change(screen.getByLabelText("Page address (slug)"), { target: { value: "New-One" } });
    fireEvent.change(screen.getByLabelText("Creator name"), { target: { value: "New One" } });
    await act(async () => {
      fireEvent.submit(screen.getByRole("button", { name: "Create…" }).closest("form")!);
    });
    expect(stepUps[0]!.expect).toEqual({ action: "creator.create", target: "creator:new" });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Approve with passkey" }));
    });
    expect(calls.find((c) => c.name === "create")!.args).toEqual([
      { slug: "New-One", name: "New One" },
      "grant-1",
    ]);
    expect(screen.getByText(/Created "New One" at \/new-one: pending/)).toBeTruthy();
  });

  it("with no clear answer reads again, says it may have gone through, and never resends", async () => {
    answers.status = () => noAnswer;
    const panel = await manage();
    await act(async () => {
      fireEvent.click(panel.getByRole("button", { name: "Activate…" }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm and send" }));
    });
    expect(screen.getByText(/It may have gone through/)).toBeTruthy();
    expect(names().filter((n) => n === "status")).toHaveLength(1);
    expect(names().filter((n) => n === "list")).toHaveLength(2);
  });

  type Scope = Pick<typeof screen, "getByRole" | "getByLabelText">;
  it.each<[string, string, string, Record<string, string>, object]>([
    ["a first owner", "assignOwner", "Make owner…", { "Owner's account id": "u-new" }, { claimed: false }],
    ["a new creator", "create", "Create…", { "Page address (slug)": "new-one", "Creator name": "New" }, {}],
    ["the soundboard switch", "soundboard", "Allow…", {}, {}],
    ["activating", "status", "Activate…", {}, {}],
    ["suspending", "status", "Suspend…", { "Reason for suspending (required)": "why" }, { status: "active" }],
    ["reactivating", "status", "Reactivate…", {}, { status: "suspended" }],
  ])("%s: locked while it runs; a busy API's words are shown and nothing closes", async (...row) => {
    const [, name, label, typed, over] = row;
    const text =
      "Nothing was changed, because another action had not finished. Please try again in a moment.";
    let finish!: (r: Result) => void;
    answers[name] = () => new Promise<Result>((resolve) => (finish = resolve));
    answers.list = () => ok({ total: 1, creators: [creator(over)] });
    render(<Creators ctx={draft} />);
    fireEvent.click(await screen.findByRole("button", { name: "Manage Tsukii" }));
    const at: Scope = name === "create" ? screen : within(screen.getByRole("region", { name: /Tsukii/ }));
    for (const [field, value] of Object.entries(typed))
      fireEvent.change(at.getByLabelText(field), { target: { value } });
    const button = at.getByRole<HTMLButtonElement>("button", { name: label });
    await act(async () => {
      fireEvent.click(button);
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm and send" }));
    });
    expect(button.disabled).toBe(true);
    fireEvent.click(button);
    await act(async () =>
      finish({ ok: false, error: { kind: "http", status: 503, error: text, code: "change_busy" } }),
    );
    expect(screen.getByText(text)).toBeTruthy();
    expect(screen.queryByText(/may have gone through/)).toBeNull();
    expect(names().filter((n) => n === name)).toHaveLength(1);
    expect(screen.getByRole("region", { name: /Tsukii/ })).toBeTruthy();
    for (const [field, value] of Object.entries(typed))
      expect((at.getByLabelText(field) as HTMLInputElement).value).toBe(value); // ready to try again
    expect(button.isConnected && !button.disabled).toBe(true);
  });

  it("sends the administrator back to the passkey step on mfa_required", async () => {
    answers.list = () => ({
      ok: false,
      error: { kind: "http", status: 403, error: "x", code: null, reason: "mfa_required" },
    });
    render(<Creators ctx={draft} />);
    await vi.waitFor(() => expect(recheck).toHaveBeenCalled());
  });
});

describe("onboarding", () => {
  it("shows each creator's open steps and the automatic activation state, with no switch", async () => {
    render(<Onboarding ctx={draft} />);
    expect(await screen.findByText("Automatic activation: OFF")).toBeTruthy();
    expect(screen.getByText(/Only HyperChat's operator can switch it/)).toBeTruthy();
    expect(screen.getByText("Waiting for: Identity verified")).toBeTruthy();
    expect(screen.queryByRole("button")).toBeNull(); // nothing here changes anything
    expect(screen.queryByRole("checkbox")).toBeNull();
  });

  it("says what an ON switch means", async () => {
    answers.autoActivation = () =>
      ok({
        enabled: true,
        changed_at: "2026-12-01T10:00:00Z",
        changed_by: "operator",
        approval_reference: "OD-1",
        total: 0,
        activations: [],
      });
    render(<Onboarding ctx={draft} />);
    expect(await screen.findByText(/go live without a person activating them/)).toBeTruthy();
  });

  it("says a failed read could not be loaded and retries on request", async () => {
    answers.onboarding = () => noAnswer;
    render(<Onboarding ctx={draft} />);
    expect(await screen.findByText("Could not be loaded. Try again.")).toBeTruthy();
    answers.onboarding = () => ok({ total: 0, creators: [] });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    });
    expect(await screen.findByText("No creators here.")).toBeTruthy();
  });
});

describe("switching creators", () => {
  it("starts the next creator's panel empty, and an approval left open for the first is never sent", async () => {
    answers.list = () =>
      ok({
        total: 2,
        creators: [creator(), creator({ id: "c2", slug: "bee", name: "Bee", status: "active" })],
      });
    render(<Creators ctx={draft} />);
    fireEvent.click(await screen.findByRole("button", { name: "Manage Tsukii" }));
    const a = within(screen.getByRole("region", { name: /Tsukii/ }));
    fireEvent.change(a.getByLabelText("Current owner's account id"), { target: { value: "owner-of-a" } });
    await act(async () => {
      fireEvent.click(a.getByRole("button", { name: "Activate…" }));
    });
    expect(screen.getByRole("region", { name: "Confirm this change" })).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Manage Bee" }));
    });
    expect(screen.queryByRole("region", { name: "Confirm this change" })).toBeNull(); // A's approval is closed
    const b = within(screen.getByRole("region", { name: /Bee/ }));
    expect((b.getByLabelText("Current owner's account id") as HTMLInputElement).value).toBe("");
    expect((b.getByLabelText("Reason for suspending (required)") as HTMLInputElement).value).toBe("");
    expect(names()).not.toContain("status"); // nothing of A was sent, to A or to B
    expect(screen.getByText("The change was not confirmed.")).toBeTruthy();
  });
});

describe("creator platform fee", () => {
  const fill = async (percent = "12.5", reason = "agreed with the creator") => {
    answers.list = () => ok({ total: 1, creators: [creator({ status: "active" })] });
    render(<Creators ctx={draft} />);
    fireEvent.click(await screen.findByRole("button", { name: "Manage Tsukii" }));
    fireEvent.change(screen.getByLabelText("New fee (%)"), { target: { value: percent } });
    fireEvent.change(screen.getByLabelText("Reason for the new fee (required)"), {
      target: { value: reason },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Set the fee…" }));
    });
  };
  const sent = () => calls.filter((c) => c.name === "setFeeRate");

  it("always uses the passkey step, even in draft, and says it is set only after the API answers", async () => {
    answers.setFeeRate = () => ok({ rate_id: 1, streamer_id: "c1", fee_bp: 1250, effective_from: null });
    await fill();
    expect(stepUps.map((s) => s.expect)).toEqual([{ action: "creator.fee_rate.set", target: "creator:c1" }]);
    expect(screen.queryByText(/platform fee is set/)).toBeNull(); // nothing before the approval and the answer
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Approve with passkey" }));
    });
    expect(sent()[0]!.args).toEqual([
      "c1",
      { fee_bp: 1250, effective_from: null, reason: "agreed with the creator" },
      "grant-1",
    ]);
    expect(screen.getByText("Tsukii's platform fee is set to 12.5% from now.")).toBeTruthy();
    expect(screen.getByText(/The current fee is not shown here/)).toBeTruthy();
  });

  it("sends nothing without an approval, and shows no success", async () => {
    await fill();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    });
    expect(sent()).toEqual([]);
    expect(screen.queryByText(/platform fee is set/)).toBeNull();
  });

  it.each([
    [409, "not_after_latest", "effective_from must be after the creator's newest rate"],
    [
      503,
      "fee_protections_unverified",
      "Platform fees cannot be changed: the database's protections are not confirmed",
    ],
  ])("shows the API's refusal (%i %s) as a refusal", async (status, code, text) => {
    answers.setFeeRate = () => ({ ok: false, error: { kind: "http", status, error: text, code } });
    await fill();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Approve with passkey" }));
    });
    expect(screen.getByText(text)).toBeTruthy();
    expect(screen.queryByText(/platform fee is set|may have gone through/)).toBeNull();
  });

  it("says a change with no answer may have gone through, never that it did", async () => {
    answers.setFeeRate = () => noAnswer;
    await fill();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Approve with passkey" }));
    });
    expect(screen.getByText(/may have gone through/)).toBeTruthy();
    expect(screen.queryByText(/platform fee is set/)).toBeNull();
  });

  it.each([
    ["101", "agreed with the creator", /percentage from 0 to 100/],
    ["1.234", "agreed with the creator", /percentage from 0 to 100/],
    ["10", "short", /10 to 500 characters/],
  ])("refuses %s / %s before any approval", async (percent, reason, text) => {
    await fill(percent, reason);
    expect(screen.getByRole("alert").textContent).toMatch(text);
    expect(stepUps).toEqual([]);
  });
});
