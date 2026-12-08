// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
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
    ["settings", "saveSettings", "rename"].map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name, args });
        return answers[name]!(...args);
      },
    ]),
  ),
}));
const { SettingsView, changesFrom } = await import("./settings");

const creator = { id: "c1", slug: "tsukii", name: "Tsukii" };
// A legacy creator: voice minimum Rs 50, below today's floor for a new value (Rs 150).
const stored = {
  slug: "tsukii",
  name: "Tsukii",
  status: "active",
  text_approval_required: false,
  voice_approval_required: true,
  media_approval_required: true,
  telegram_moderation_enabled: false,
  discord_moderation_enabled: false,
  tts_enabled: true,
  tts_language_boost: "Hindi",
  el_voice_id: "abcdefghij12",
  media_upload_enabled: false,
  message_min_amount: null,
  voice_min_amount: 50,
  media_min_amount: null,
  message_char_tiers: null,
  voice_tiers: [],
  brand_color: "#c8743a",
  alert_box_scale: 1.0,
  alert_overlay_id: 1,
  leaderboard_overlay_id: 0,
  goal_overlay_id: 0,
  overlay_adjust_mode: false,
  leaderboard_bg_enabled: true,
  leaderboard_widget_enabled: true,
  goal_name: null,
  goal_target_amount: null,
  goal_is_active: false,
  goal_activated_at: null,
  hypersound_enabled: true,
  ai_sfx_enabled: false,
  ai_music_enabled: false,
  ai_sfx_min_amount: null,
  ai_music_min_amount: null,
  ai_sfx_seconds: 5,
  ai_music_seconds: 20,
};
const names = () => calls.map((c) => c.name);

beforeEach(() => {
  calls.length = 0;
  answers = {
    settings: () => ok(stored),
    saveSettings: (_id, changes) =>
      ok({ settings: { ...stored, ...(changes as object) }, changed: Object.keys(changes as object) }),
    rename: (_id, name) => ok({ result: "applied", name, changes_remaining: 2 }),
  };
});
afterEach(cleanup);

async function open() {
  render(<SettingsView creator={creator} />);
  await screen.findByRole("group", { name: "Minimum amounts (INR)" });
}
const save = () =>
  fireEvent.submit(screen.getByRole("button", { name: /^(Save [0-9]|No changes)/ }).closest("form")!);

describe("settings", () => {
  it("sends only the changed field, never an untouched old value the current rules would refuse", async () => {
    await open();
    expect((screen.getByLabelText("Voice message") as HTMLInputElement).value).toBe("50"); // legacy, below the floor
    fireEvent.click(screen.getByLabelText("Pictures and GIFs"));
    expect(screen.getByRole("button", { name: "Save 1 change" })).toBeTruthy();
    await act(async () => save());
    expect(calls.find((c) => c.name === "saveSettings")!.args).toEqual([
      "c1",
      { media_upload_enabled: true },
    ]);
    expect(screen.getByText("Saved.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "No changes" })).toBeTruthy();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("shows no alert, leaderboard or goal style number, and a save never sends or changes them", async () => {
    answers.settings = () =>
      ok({ ...stored, alert_overlay_id: 7, leaderboard_overlay_id: 3, goal_overlay_id: 2 });
    await open();
    for (const label of ["Alert style", "Leaderboard style", "Goal style"])
      expect(screen.queryByLabelText(label)).toBeNull();
    fireEvent.change(screen.getByLabelText("Goal target (INR)"), { target: { value: "5000" } });
    await act(async () => save());
    const [, body] = calls.find((c) => c.name === "saveSettings")!.args as [string, Record<string, unknown>];
    expect(body).toEqual({ goal_target_amount: 5000 });
    for (const key of ["alert_overlay_id", "leaderboard_overlay_id", "goal_overlay_id"])
      expect(key in body).toBe(false);
  });

  it("shows the API's own refusal and keeps the edits", async () => {
    answers.saveSettings = () => fail(400, "voice_min_amount must be 150-10000");
    await open();
    fireEvent.change(screen.getByLabelText("Voice message"), { target: { value: "100" } });
    await act(async () => save());
    expect(calls.find((c) => c.name === "saveSettings")!.args).toEqual(["c1", { voice_min_amount: 100 }]);
    expect(screen.getByText(/voice_min_amount must be 150-10000/)).toBeTruthy();
    expect((screen.getByLabelText("Voice message") as HTMLInputElement).value).toBe("100");
  });

  it("sends nothing for an edit put back to the stored value, and offers undo", async () => {
    await open();
    const sfx = screen.getByLabelText("AI sound effect length (seconds)");
    fireEvent.change(sfx, { target: { value: "7" } });
    expect(screen.getByRole("button", { name: "Save 1 change" })).toBeTruthy();
    fireEvent.change(sfx, { target: { value: "5" } });
    expect(screen.getByRole("button", { name: "No changes" })).toBeTruthy();
    fireEvent.change(sfx, { target: { value: "8" } });
    fireEvent.click(screen.getByRole("button", { name: "Undo changes" }));
    expect((sfx as HTMLInputElement).value).toBe("5");
    expect(names()).not.toContain("saveSettings");
  });

  it("says an emptied amount cannot be saved, keeps Undo, and shows Platform minimum only for unset ones", async () => {
    await open();
    const voice = screen.getByLabelText("Voice message") as HTMLInputElement;
    expect(voice.placeholder).toBe(""); // a stored value: no "Platform minimum" behind it
    expect((screen.getByLabelText("Text message") as HTMLInputElement).placeholder).toBe("Platform minimum");
    fireEvent.change(voice, { target: { value: "" } });
    expect(
      screen.getByText("Voice message cannot be empty. Enter an amount or undo the change."),
    ).toBeTruthy();
    const saveButton = screen.getByRole("button", { name: /^(Save [0-9]|No changes)/ }) as HTMLButtonElement;
    expect(saveButton.disabled).toBe(false);
    await act(async () => save());
    expect(names()).not.toContain("saveSettings");
    fireEvent.click(screen.getByRole("button", { name: "Undo changes" }));
    expect(voice.value).toBe("50");
    expect(screen.queryByText(/cannot be empty/)).toBeNull();
  });

  it("locks the fields while a save runs, so no edit is lost when it ends", async () => {
    let finish!: (r: Result) => void;
    answers.saveSettings = () => new Promise<Result>((resolve) => (finish = resolve)) as never;
    await open();
    fireEvent.click(screen.getByLabelText("Pictures and GIFs"));
    await act(async () => save());
    expect(screen.getByLabelText("HyperSounds").matches(":disabled")).toBe(true); // the fieldset is disabled
    expect(screen.getByLabelText("Goal name").matches(":disabled")).toBe(true);
    await act(async () => finish(ok({ settings: { ...stored, media_upload_enabled: true }, changed: [] })));
    expect(screen.getByLabelText("HyperSounds").matches(":disabled")).toBe(false);
  });

  it("shows a stored choice the list does not name, instead of the first option", async () => {
    answers.settings = () => ok({ ...stored, tts_language_boost: "hindi-legacy" });
    await open();
    expect((screen.getByLabelText("Text-to-speech language") as HTMLSelectElement).value).toBe(
      "hindi-legacy",
    );
    expect(screen.getByText(/starts its progress from that moment/)).toBeTruthy();
  });

  it("changes the display name on its own route and reports the changes left", async () => {
    await open();
    fireEvent.change(screen.getByLabelText("Display name"), { target: { value: "  Tsukii Live " } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Change name" }));
    });
    expect(calls.find((c) => c.name === "rename")!.args).toEqual(["c1", "Tsukii Live"]);
    expect(screen.getByText("Saved. 2 more changes allowed in the next 30 days.")).toBeTruthy();
    expect(names()).not.toContain("saveSettings");
  });

  it("shows the API's refusal of a rename", async () => {
    answers.rename = () => fail(429, "Display name changed too often. Try again later.");
    await open();
    fireEvent.change(screen.getByLabelText("Display name"), { target: { value: "New" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Change name" }));
    });
    expect(screen.getByText(/changed too often/)).toBeTruthy();
  });
});

describe("changesFrom", () => {
  const base = stored as never;
  it("converts each kind back to the API's type, and clears only the nullable voice ID", () => {
    expect(
      changesFrom(
        {
          alert_box_scale: "1.25",
          goal_target_amount: "5000",
          goal_name: "New mic",
          el_voice_id: "",
          tts_enabled: false,
          brand_color: "#112233",
        },
        base,
      ),
    ).toEqual({
      changes: {
        alert_box_scale: 1.25,
        goal_target_amount: 5000,
        goal_name: "New mic",
        el_voice_id: null,
        tts_enabled: false,
        brand_color: "#112233",
      },
      problem: null,
    });
  });

  it("refuses an emptied stored value (the API cannot clear it), and a non-number", () => {
    expect(changesFrom({ voice_min_amount: "" }, base).problem).toBe(
      "Voice message cannot be empty. Enter an amount or undo the change.",
    );
    expect(changesFrom({ goal_target_amount: "1e" }, base).problem).toBe(
      "Goal target (INR) must be a number.",
    );
    expect(changesFrom({ message_min_amount: "" }, base)).toEqual({ changes: {}, problem: null }); // stored null
  });
});
