// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, (...args: unknown[]) => Result> = {};
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const fail = (status: number, error: string): Result => ({
  ok: false,
  error: { kind: "http", status, error, code: null },
});
vi.mock("./creator-api", () => ({
  creatorApi: Object.fromEntries(
    [
      "queue",
      "moderate",
      "bans",
      "unban",
      "moderators",
      "addModerator",
      "updateModerator",
      "removeModerator",
    ].map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name, args });
        return answers[name]!(...args);
      },
    ]),
  ),
}));
// The live client has its own tests (live-updates.test.ts); here it reports a state and an event on demand.
let liveState: (s: string) => void = () => {};
let liveChange: () => void = () => {};
vi.mock("./live-updates", () => ({
  connectLive: (_id: string, onChange: () => void, onState: (s: string) => void) => {
    liveChange = onChange;
    liveState = onState;
    onState("off");
    return () => {};
  },
}));
const { Moderation, POLL_MS } = await import("./moderation");

const creator = { id: "c1", slug: "tsukii", name: "Tsukii" };
const names = () => calls.map((c) => c.name);
const count = (name: string) => names().filter((n) => n === name).length;
const item = (over: object = {}) => ({
  donation_id: "d1",
  donor_name: "Ravi",
  amount: 100,
  currency: "INR",
  amount_inr: 100,
  message: "hello",
  message_visible: true,
  voice_message_url: null,
  tts_audio_url: null,
  hypersound_url: null,
  media_url: null,
  media_type: null,
  moderation_status: "pending",
  created_at: "2026-12-08T10:00:00Z",
  ai_kind: null,
  ai_prompt: null,
  ai_blocked: false,
  reversed_inr: 0,
  net_inr: 100,
  reversal_flag: null,
  approved_at: null,
  approved_by_label: null,
  is_donor_banned: false,
  ...over,
});
const moderator = (over: object = {}) => ({
  moderator_id: "m1",
  mod_name: "Asha",
  telegram_user_id: "12345",
  discord_user_id: null,
  role: "moderator",
  can_approve: true,
  can_reject: true,
  can_hide_message: true,
  can_ban: false,
  can_replay: false,
  is_active: true,
  created_at: "2026-12-01T10:00:00Z",
  last_action_at: null,
  ...over,
});
const ban = {
  ban_id: "b1",
  donor_name: "Spam",
  banned_by_name: "Tsukii",
  reason: "spam",
  is_active: true,
  created_at: "2026-12-07T10:00:00Z",
  unbanned_at: null,
  unbanned_by_label: null,
};

beforeEach(() => {
  calls.length = 0;
  answers = {
    queue: () => ok({ donations: [item()], pending_count: 1, next_cursor: null, has_more: false }),
    moderate: (_c, _d, action) =>
      ok({ result: "applied", action, previous_status: "pending", new_status: "approved", donation: item() }),
    bans: () => ok({ banned_donors: [ban], total: 1, truncated: false }),
    unban: () => ok({ result: "applied", bans_lifted: 1, ban: { ...ban, is_active: false } }),
    moderators: () => ok({ moderators: [moderator()] }),
    addModerator: (_c, body) => ok(moderator({ moderator_id: "m2", ...(body as object) })),
    updateModerator: (_c, _m, patch) =>
      ok({ result: "applied", changed: Object.keys(patch as object), moderator: moderator(patch as object) }),
    removeModerator: () => ok({ result: "removed", moderator: moderator({ is_active: false }) }),
  };
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

async function open() {
  render(<Moderation creator={creator} />);
  await screen.findByText("Ravi");
}

describe("the queue", () => {
  it("lists what waits, and reloads from the API after an action (the API decides where it goes)", async () => {
    await open();
    expect(screen.getByRole("heading", { name: "Moderation queue (1 waiting)" })).toBeTruthy();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    });
    expect(calls.find((c) => c.name === "moderate")!.args).toEqual(["c1", "d1", "approve", undefined]);
    await vi.waitFor(() => expect(count("queue")).toBe(2));
  });

  it("bans a donor only after a confirmation, with the reason", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Ban donor…" }));
    expect(names()).not.toContain("moderate");
    fireEvent.change(screen.getByLabelText(/Reason/), { target: { value: " abuse " } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Ban Ravi" }));
    });
    expect(calls.find((c) => c.name === "moderate")!.args).toEqual(["c1", "d1", "ban_donor", "abuse"]);
  });

  it("shows the API's refusal on the row", async () => {
    answers.moderate = () => fail(403, "You cannot reject this interaction");
    await open();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    });
    expect(screen.getByText(/You cannot reject this interaction/)).toBeTruthy();
  });

  it("asks the API for the chosen status", async () => {
    await open();
    fireEvent.change(screen.getByLabelText("Show"), { target: { value: "rejected" } });
    await vi.waitFor(() => expect(calls.at(-1)!.args).toEqual(["c1", "rejected", null]));
  });

  it("reloads on a live event, polls when live updates are off, and on Refresh", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    await open();
    const before = count("queue");
    await act(async () => liveChange());
    await vi.waitFor(() => expect(count("queue")).toBe(before + 1));
    await act(async () => {
      vi.advanceTimersByTime(POLL_MS);
    });
    await vi.waitFor(() => expect(count("queue")).toBe(before + 2));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    });
    await vi.waitFor(() => expect(count("queue")).toBe(before + 3));
    expect(screen.getByText(/Live updates are off/)).toBeTruthy();
  });

  it("stops polling while live updates are on", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    await open();
    await act(async () => liveState("live"));
    expect(screen.getByText(/Live: new interactions appear on their own/)).toBeTruthy();
    const before = count("queue");
    await act(async () => {
      vi.advanceTimersByTime(POLL_MS * 3);
    });
    expect(count("queue")).toBe(before);
  });
});

describe("bans and moderators", () => {
  it("lifts a ban only after a confirmation", async () => {
    await open();
    const bans = within(screen.getByRole("region", { name: "Banned donors" }));
    fireEvent.click(bans.getByRole("button", { name: "Lift ban…" }));
    expect(names()).not.toContain("unban");
    await act(async () => {
      fireEvent.click(bans.getByRole("button", { name: "Lift the ban on Spam" }));
    });
    expect(calls.find((c) => c.name === "unban")!.args).toEqual(["c1", "b1"]);
  });

  it("changes one permission at a time, as the API stores it", async () => {
    await open();
    const mods = within(screen.getByRole("region", { name: "Moderators" }));
    await act(async () => {
      fireEvent.click(mods.getByLabelText("Ban donors"));
    });
    expect(calls.find((c) => c.name === "updateModerator")!.args).toEqual(["c1", "m1", { can_ban: true }]);
    expect((mods.getByLabelText("Ban donors") as HTMLInputElement).checked).toBe(true);
  });

  it("removes a moderator only after a confirmation", async () => {
    await open();
    const mods = within(screen.getByRole("region", { name: "Moderators" }));
    fireEvent.click(mods.getByRole("button", { name: "Remove…" }));
    expect(names()).not.toContain("removeModerator");
    await act(async () => {
      fireEvent.click(mods.getByRole("button", { name: "Remove Asha" }));
    });
    expect(calls.find((c) => c.name === "removeModerator")!.args).toEqual(["c1", "m1"]);
  });

  it("adds a moderator with a name and at least one ID", async () => {
    await open();
    const mods = within(screen.getByRole("region", { name: "Moderators" }));
    fireEvent.change(mods.getByLabelText("Name"), { target: { value: "Kabir" } });
    await act(async () => {
      fireEvent.submit(mods.getByRole("button", { name: "Add moderator" }).closest("form")!);
    });
    expect(mods.getByText("Enter a Telegram or a Discord ID.")).toBeTruthy();
    expect(names()).not.toContain("addModerator");
    fireEvent.change(mods.getByLabelText("Discord user ID"), { target: { value: " 998877 " } });
    await act(async () => {
      fireEvent.submit(mods.getByRole("button", { name: "Add moderator" }).closest("form")!);
    });
    expect(calls.find((c) => c.name === "addModerator")!.args).toEqual([
      "c1",
      { mod_name: "Kabir", discord_user_id: "998877" },
    ]);
  });
});
