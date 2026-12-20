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
const API = [
  "soundboardTerms",
  "acceptSoundboardTerms",
  "board",
  "changeBoard",
  "restoreBoard",
  "playSound",
  "addSound",
  "swapSound",
  "replaceSoundFile",
  "deleteSound",
];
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
  current_version: "soundboard-2026-12-20",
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
  active: [
    slot("a", 0, { swappable_index: 1 }),
    slot("b", 1, { is_locked: true }),
    slot("c", 2, { source: "custom", swappable_index: 3 }),
  ],
  hidden: [slot("h", null)],
  revision: 1,
  budget: {
    swaps_used: 4,
    swaps_limit: 15,
    window_days: 7,
    next_budget_slot_frees_at: null,
    slot_cooldowns: { "3": "2026-12-09T10:00:00Z" },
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
    addSound: () => ok({ slot_id: "new" }),
    swapSound: () =>
      ok({ slot_id: "a", slot_cooldown_ends_at: "2026-12-09T10:00:00Z", swaps_used: 5, swaps_limit: 15 }),
    replaceSoundFile: () => ok({ result: "replaced" }),
    deleteSound: () => ok({ result: "removed" }),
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

describe("Custom Soundboard closed, or on a version whose text is not held here", () => {
  it.each([
    ["not enabled", terms({ eligible: false, usable: false }), "The Custom Soundboard is not available yet."],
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
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(names()).toEqual(["soundboardTerms"]);
  });

  it("not accepted: says so, offers the owner the unticked acceptance and does not read the board", async () => {
    answers.soundboardTerms = () => ok(terms({ accepted: false, accepted_at: null, usable: false }));
    render(<SoundboardView creator={creator} />);
    expect(await screen.findByText(/The Custom Soundboard is not available yet\./)).toBeTruthy();
    expect((screen.getByRole("checkbox") as HTMLInputElement).checked).toBe(false);
    const buttons = screen.getAllByRole("button") as HTMLButtonElement[];
    expect(buttons.map((button) => button.textContent)).toEqual(["Accept the terms"]);
    expect(buttons[0]!.disabled).toBe(true);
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
      fireEvent.click(within(row("Sound a")).getByRole("button", { name: "Hide Sound a" }));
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
    expect(locked.getAllByRole("button").map((b) => b.getAttribute("aria-label"))).toEqual(["Play Sound b"]); // icon buttons: named by label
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
      fireEvent.click(within(row("Sound h")).getByRole("button", { name: "Show Sound h" }));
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
      fireEvent.click(within(row("Sound h")).getByRole("button", { name: "Show Sound h" }));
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

const mp3 = () => new File([new Uint8Array(1000)], "laugh.mp3", { type: "audio/mpeg" });
const png = () => new File([new Uint8Array(1000)], "laugh.png", { type: "image/png" });
const pick = (input: HTMLElement, file: File) => fireEvent.change(input, { target: { files: [file] } });

describe("Custom sounds (3d-2c)", () => {
  it("adds a sound only with a name, an MP3 and a picture that pass the API's rules", async () => {
    await open();
    const form = within(screen.getByRole("region", { name: "Add a sound" }));
    pick(form.getByLabelText("Sound"), new File(["x"], "a.wav", { type: "audio/wav" }));
    await act(async () => {
      fireEvent.click(form.getByRole("button", { name: "Add sound" }));
    });
    expect(form.getByText("Enter a name.")).toBeTruthy();
    expect(form.getByText(/Sound: MP3, at most 7 seconds/)).toBeTruthy();
    expect(names()).not.toContain("addSound");
    fireEvent.change(form.getByLabelText("Name"), { target: { value: " My laugh " } });
    const audio = mp3();
    const image = png();
    pick(form.getByLabelText("Sound"), audio);
    pick(form.getByLabelText("Picture"), image);
    await act(async () => {
      fireEvent.click(form.getByRole("button", { name: "Add sound" }));
    });
    expect(calls.find((c) => c.name === "addSound")!.args).toEqual([
      "c1",
      { display_name: "My laugh", audio, image },
    ]);
    expect(names().filter((n) => n === "board")).toHaveLength(2);
  });

  it("shows the API's swap budget and a place's cooldown, and swaps only an open place", async () => {
    await open();
    expect(screen.getByText(/Swaps: 4 of 15 used in the last 7 days/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Change Sound c" }));
    expect(within(row("Sound c")).getByText(/This place can be swapped again/)).toBeTruthy();
    expect(within(row("Sound c")).getByText(/Sound c and its picture are removed for good/)).toBeTruthy(); // own
    expect(within(row("Sound c")).queryByRole("button", { name: "Swap in this sound" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Change Sound a" }));
    const a = within(row("Sound a"));
    expect(a.getByText(/It uses one swap/)).toBeTruthy();
    expect(a.getByText(/Sound a is hidden, not deleted/)).toBeTruthy(); // HyperChat's sound
    expect(a.queryByText(/removed for good/)).toBeNull();
    fireEvent.change(a.getByLabelText("Name"), { target: { value: "Boom" } });
    const audio = mp3();
    const image = png();
    pick(a.getAllByLabelText("Sound")[1]!, audio); // [0] is the panel's "new sound file"
    pick(a.getAllByLabelText("Picture")[1]!, image);
    await act(async () => {
      fireEvent.click(a.getByRole("button", { name: "Swap in this sound" }));
    });
    expect(calls.find((c) => c.name === "swapSound")!.args).toEqual([
      "c1",
      1,
      { display_name: "Boom", audio, image },
    ]);
  });

  it("replaces a sound file after saying the old one is removed", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Change Sound a" }));
    const a = within(row("Sound a"));
    expect(a.getByText("The sound file of Sound a is replaced, and the old one is removed.")).toBeTruthy();
    const button = a.getByRole("button", { name: "Replace the sound file" });
    expect(button.matches(":disabled")).toBe(true);
    const file = mp3();
    pick(a.getAllByLabelText("Sound")[0]!, file);
    await act(async () => {
      fireEvent.click(button);
    });
    expect(calls.find((c) => c.name === "replaceSoundFile")!.args).toEqual(["c1", "a", "audio", file]);
  });

  it("deletes only the creator's own sounds, after a confirmation", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Change Sound a" }));
    expect(within(row("Sound a")).queryByRole("button", { name: "Delete…" })).toBeNull(); // HyperChat's sound
    fireEvent.click(screen.getByRole("button", { name: "Change Sound c" }));
    const c = within(row("Sound c"));
    fireEvent.click(c.getByRole("button", { name: "Delete…" }));
    expect(c.getByText(/Sound c and its files are removed for good. This cannot be undone/)).toBeTruthy();
    expect(names()).not.toContain("deleteSound");
    await act(async () => {
      fireEvent.click(c.getByRole("button", { name: "Delete this sound" }));
    });
    expect(calls.find((c) => c.name === "deleteSound")!.args).toEqual(["c1", "c"]);
  });

  it("uploads nothing when the board is not usable", async () => {
    answers.soundboardTerms = () => ok(terms({ accepted: false, usable: false }));
    render(<SoundboardView creator={creator} />);
    await screen.findByText("The Custom Soundboard is not available yet.");
    expect(screen.queryByLabelText("Sound")).toBeNull();
    expect(names()).toEqual(["soundboardTerms"]);
  });
});

describe("Custom Soundboard terms: the owner's acceptance", () => {
  const NEW = "soundboard-2026-12-20";
  const pending = (over: object = {}) =>
    terms({
      current_version: NEW,
      accepted: false,
      accepted_at: null,
      usable: false,
      can_accept: true,
      ...over,
    });
  const show = async () => {
    render(<SoundboardView creator={creator} />);
    await screen.findByRole("heading", { name: /Terms and Conditions/ });
  };
  const accepts = () => calls.filter((c) => c.name === "acceptSoundboardTerms");
  const accept = async () => {
    fireEvent.click(screen.getByRole("checkbox", { name: "I have read and accept these terms." }));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Accept the terms" }));
    });
  };

  it("shows the whole text, says acceptance grants nothing by itself, and names no penalty", async () => {
    answers.soundboardTerms = () => ok(pending({ eligible: false }));
    await show();
    expect(screen.getAllByRole("listitem")).toHaveLength(9);
    expect(screen.getByText(/does not by itself give you the Custom Soundboard/)).toBeTruthy();
    expect(document.body.textContent).not.toMatch(/penalt|fine\b|₹|INR/i);
    expect((screen.getByRole("button", { name: "Accept the terms" }) as HTMLButtonElement).disabled).toBe(
      true,
    );
    expect(accepts()).toEqual([]);
  });

  it("echoes the server's version, and says accepted only from the server's next answer", async () => {
    let state = pending();
    answers.soundboardTerms = () => ok(state);
    answers.acceptSoundboardTerms = () => {
      state = pending({ accepted: true, accepted_at: "2026-12-21T10:00:00Z" });
      return ok(state);
    };
    await show();
    expect(screen.queryByText(/Accepted on/)).toBeNull();
    await accept();
    expect(accepts()[0]!.args).toEqual(["c1", NEW]);
    expect(screen.getByText("Accepted on 21 December 2026.")).toBeTruthy();
    expect(screen.getByText("The Custom Soundboard is not available yet.")).toBeTruthy();
  });

  it("shows the API's refusal and no success", async () => {
    answers.soundboardTerms = () => ok(pending());
    answers.acceptSoundboardTerms = () => refused(409, "terms_version_mismatch");
    await show();
    await accept();
    expect(screen.queryByText(/Accepted on/)).toBeNull();
    expect(screen.getByRole("alert")).toBeTruthy();
  });

  it("is read only for a moderator or linked account", async () => {
    answers.soundboardTerms = () => ok(pending({ can_accept: false }));
    await show();
    expect(screen.getAllByRole("listitem")).toHaveLength(9);
    expect(screen.queryByRole("button", { name: "Accept the terms" })).toBeNull();
    expect(screen.getByText(/Only the creator page.s owner can accept/)).toBeTruthy();
  });

  it("offers nothing to accept for a version whose text it does not hold", async () => {
    answers.soundboardTerms = () => ok(pending({ current_version: "soundboard-2026-10-13" }));
    render(<SoundboardView creator={creator} />);
    expect(await screen.findByText(/terms are being updated/)).toBeTruthy();
    expect(screen.queryAllByRole("button")).toEqual([]);
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(names()).toEqual(["soundboardTerms"]);
    expect(accepts()).toEqual([]);
  });
});
