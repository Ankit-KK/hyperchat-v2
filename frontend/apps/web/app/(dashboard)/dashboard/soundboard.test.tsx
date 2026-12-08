// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, (...args: unknown[]) => Result> = {};
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const refused = (status: number, code: string, error = "Refused"): Result => ({
  ok: false,
  error: { kind: "http", status, error, code },
});
const API = ["soundboardTerms", "board", "changeBoard", "restoreBoard", "playSound"];
vi.mock("./creator-api", () => ({
  creatorApi: Object.fromEntries(
    API.map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name, args });
        return answers[name]!(...args);
      },
    ]),
  ),
}));
const { SoundboardView } = await import("./soundboard");

const creator = { id: "c1", slug: "tsukii", name: "Tsukii" };
const terms = (over: object = {}) => ({
  current_version: "soundboard-2026-10-13",
  eligible: true,
  accepted: true,
  accepted_at: "2026-12-01T10:00:00Z",
  revoked: false,
  usable: true,
  can_accept: true,
  ...over,
});
const slot = (id: string, order: number | null, over: object = {}) => ({
  id,
  source: "platform",
  is_visible: order !== null,
  order_index: order,
  is_locked: false,
  swappable_index: null,
  last_swapped_at: null,
  display_name: `Sound ${id}`,
  audio_url: `https://bucket/sounds/${id}.mp3`,
  audio_duration_s: 3.2,
  image_url: `https://bucket/signed/${id}.png?sig=x`,
  image_type: "png",
  default_order_index: order,
  ...over,
});
const board = () => ({
  active: [slot("a", 0), slot("b", 1, { is_locked: true }), slot("c", 2, { source: "custom" })],
  hidden: [slot("h", null)],
  revision: 1,
  budget: {
    swaps_used: 0,
    swaps_limit: 15,
    window_days: 7,
    next_budget_slot_frees_at: null,
    slot_cooldowns: {},
  },
});
const names = () => calls.map((c) => c.name);
const played: string[] = [];

beforeEach(() => {
  calls.length = 0;
  played.length = 0;
  answers = {
    soundboardTerms: () => ok(terms()),
    board: () => ok(board()),
    changeBoard: () => ok({ visible_count: 3 }),
    restoreBoard: () => ok({ restored: true }),
    playSound: () => ok({ url: "https://bucket/signed-sound", expires_in: 120 }),
  };
  vi.stubGlobal(
    "Audio",
    class {
      src = "";
      pause() {}
      play() {
        played.push(this.src);
        return Promise.resolve();
      }
    },
  );
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function open() {
  render(<SoundboardView creator={creator} />);
  await screen.findByText("Sound a");
}
const row = (name: string) => screen.getByText(name).closest("li") as HTMLElement;

describe("Custom Soundboard terms: read only", () => {
  it.each([
    ["not enabled", terms({ eligible: false, usable: false }), "The Custom Soundboard is not available yet."],
    [
      "not accepted",
      terms({ accepted: false, accepted_at: null, usable: false }),
      "The Custom Soundboard is not available yet.",
    ],
    [
      "revoked",
      terms({ revoked: true, usable: false, can_accept: false }),
      "switched off for this creator by HyperChat",
    ],
  ])("%s: says so, offers nothing to accept and does not read the board", async (_, state, text) => {
    answers.soundboardTerms = () => ok(state);
    render(<SoundboardView creator={creator} />);
    expect(await screen.findByText(new RegExp(text.replace(".", "\\.")))).toBeTruthy();
    expect(screen.queryAllByRole("button")).toEqual([]);
    expect(screen.queryByText(/accept|agree/i)).toBeNull();
    expect(names()).toEqual(["soundboardTerms"]);
  });

  it("usable: shows the board, still with no accept control", async () => {
    await open();
    expect(screen.queryByRole("button", { name: /accept|agree/i })).toBeNull();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("switches the whole section when the API closes the gate mid-session", async () => {
    await open();
    answers.changeBoard = () => refused(403, "soundboard_terms_required");
    await act(async () => {
      fireEvent.click(within(row("Sound a")).getByRole("button", { name: "Hide" }));
    });
    expect(screen.getByText("The Custom Soundboard is not available yet.")).toBeTruthy();
    expect(screen.queryByText("Sound a")).toBeNull();
    expect(screen.queryAllByRole("button")).toEqual([]);
  });
});

describe("Custom Soundboard board", () => {
  it("gives locked sounds only Play", async () => {
    await open();
    const locked = within(row("Sound b"));
    expect(locked.getAllByRole("button").map((b) => b.textContent)).toEqual(["Play"]);
    expect(locked.getByText(/Locked/)).toBeTruthy();
  });

  it("moves a sound past a locked one by exchanging places with the next movable sound", async () => {
    await open();
    expect(within(row("Sound a")).getByRole("button", { name: "Move Sound a up" }).matches(":disabled")).toBe(
      true,
    );
    await act(async () => {
      fireEvent.click(within(row("Sound a")).getByRole("button", { name: "Move Sound a down" }));
    });
    expect(calls.find((c) => c.name === "changeBoard")!.args).toEqual([
      "c1",
      {
        reorder: [
          { id: "a", order_index: 2 },
          { id: "c", order_index: 0 },
        ],
      },
    ]);
    expect(names().filter((n) => n === "board")).toHaveLength(2); // read again after the change
  });

  it("hides a sound and shows a hidden one at the first free place", async () => {
    await open();
    await act(async () => {
      fireEvent.click(within(row("Sound h")).getByRole("button", { name: "Show" }));
    });
    expect(calls.find((c) => c.name === "changeBoard")!.args[1]).toEqual({
      unhide: [{ id: "h", order_index: 3 }],
    });
  });

  it("renames only to a valid name", async () => {
    await open();
    fireEvent.click(within(row("Sound c")).getByRole("button", { name: "Rename Sound c" }));
    const input = screen.getByLabelText("New name for Sound c");
    fireEvent.change(input, { target: { value: "   " } });
    expect(screen.getByText("Enter a name.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Save name" }).matches(":disabled")).toBe(true);
    fireEvent.change(input, { target: { value: " Airhorn " } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Save name" }));
    });
    expect(calls.find((c) => c.name === "changeBoard")!.args[1]).toEqual({
      update: [{ id: "c", display_name: "Airhorn" }],
    });
  });

  it("shows a refusal and keeps the board", async () => {
    await open();
    answers.changeBoard = () => refused(409, "visible_cap", "At most 45 sounds can be visible");
    await act(async () => {
      fireEvent.click(within(row("Sound h")).getByRole("button", { name: "Show" }));
    });
    expect(screen.getByText("At most 45 sounds can be visible")).toBeTruthy();
    expect(screen.getByText("Sound a")).toBeTruthy();
  });

  it("restores the defaults only after a confirmation", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Restore defaults…" }));
    expect(screen.getByText(/kept, not deleted/)).toBeTruthy();
    expect(names()).not.toContain("restoreBoard");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Restore the default board" }));
    });
    expect(names()).toContain("restoreBoard");
  });

  it("plays a sound through a signed URL asked on the click", async () => {
    await open();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Play Sound c" }));
    });
    expect(calls.find((c) => c.name === "playSound")!.args).toEqual(["c1", "https://bucket/sounds/c.mp3"]);
    expect(played).toEqual(["https://bucket/signed-sound"]);
  });
});
