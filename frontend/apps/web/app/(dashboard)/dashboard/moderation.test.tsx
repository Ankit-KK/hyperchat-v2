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
      "donationMedia",
      "replay",
      "transcription",
      "requestTranscription",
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
const { LIVE_GAP_MS, Moderation, POLL_MS } = await import("./moderation");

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
  has_voice: false,
  has_tts: false,
  has_hypersound: false,
  has_media: false,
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
    expect(screen.getByText(/The ban also rejects this interaction/)).toBeTruthy();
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

  it("groups live events: the first at once, then one reload per gap, the last one never lost", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    await act(async () => void render(<Moderation creator={creator} />));
    const before = count("queue");
    const pass = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
    await act(async () => {
      for (let n = 0; n < 10; n++) liveChange();
    });
    expect(count("queue")).toBe(before + 1);
    await pass(LIVE_GAP_MS - 1);
    expect(count("queue")).toBe(before + 1);
    await pass(1);
    expect(count("queue")).toBe(before + 2); // the nine others, as one
    await pass(LIVE_GAP_MS);
    expect(count("queue")).toBe(before + 2); // nothing new: no reload
    await act(async () => liveChange());
    expect(count("queue")).toBe(before + 3);
    await act(async () => liveChange());
    cleanup(); // leaving the tab ends it
    await pass(LIVE_GAP_MS);
    expect(count("queue")).toBe(before + 3);
  });

  it("polls every minute whatever the live state does (reconnects must not reset it)", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    await open();
    const before = count("queue");
    for (const state of ["connecting", "off", "connecting", "live", "off", "connecting"]) {
      await act(async () => {
        liveState(state);
        vi.advanceTimersByTime(POLL_MS / 6);
      });
    }
    await vi.waitFor(() => expect(count("queue")).toBe(before + 1));
  });

  it("shows only the chosen filter's rows: loading after a change, nothing stale after a failure", async () => {
    await open();
    let finish!: (r: Result) => void;
    answers.queue = () => new Promise<Result>((resolve) => (finish = resolve)) as never;
    fireEvent.change(screen.getByLabelText("Show"), { target: { value: "rejected" } });
    expect(screen.queryByText("Ravi")).toBeNull();
    expect(screen.getByText("Loading…")).toBeTruthy();
    await act(async () => finish(fail(503, "Service unavailable")));
    expect(screen.queryByText("Ravi")).toBeNull();
    expect(screen.getByText(/Service unavailable/)).toBeTruthy();
  });

  it("loads one more page at a time, and drops a page that answers after a reload", async () => {
    let page!: (r: Result) => void;
    answers.queue = (_c, _s, cursor) =>
      cursor
        ? (new Promise<Result>((resolve) => (page = resolve)) as never)
        : ok({ donations: [item()], pending_count: 1, next_cursor: "c2", has_more: true });
    await open();
    const more = screen.getByRole("button", { name: "Load more" });
    fireEvent.click(more);
    fireEvent.click(more);
    expect(calls.filter((c) => c.name === "queue" && c.args[2] === "c2")).toHaveLength(1);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    });
    await act(async () =>
      page(
        ok({
          donations: [item({ donation_id: "d9", donor_name: "Stale" })],
          pending_count: 1,
          next_cursor: null,
          has_more: false,
        }),
      ),
    );
    expect(screen.queryByText("Stale")).toBeNull();
  });

  it("plays a voice message and shows a picture from signed URLs asked on click only", async () => {
    const played: string[] = [];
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
    answers.queue = () =>
      ok({
        donations: [
          item({ message: null, has_voice: true }),
          item({
            donation_id: "d2",
            donor_name: "Mei",
            message: null,
            has_media: true,
            media_type: "image",
          }),
        ],
        pending_count: 2,
        next_cursor: null,
        has_more: false,
      });
    answers.donationMedia = (_c, id) =>
      ok({
        voice_url: id === "d1" ? "https://signed/voice" : null,
        tts_url: null,
        hypersound_url: null,
        media_url: id === "d2" ? "https://signed/picture" : null,
        expires_in: 120,
      });
    await open();
    expect(names()).not.toContain("donationMedia");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Play voice message" }));
    });
    expect(calls.find((c) => c.name === "donationMedia")!.args).toEqual(["c1", "d1"]);
    expect(played).toEqual(["https://signed/voice"]);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Play voice message" }));
    });
    expect(count("donationMedia")).toBe(2); // asked again: the URL is never kept for later
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Show picture" }));
    });
    expect(screen.getByRole("img", { name: "Sent by Mei" }).getAttribute("src")).toBe(
      "https://signed/picture",
    );
    vi.unstubAllGlobals();
  });

  const queueOf = (row: object) => () =>
    ok({ donations: [row], pending_count: 1, next_cursor: null, has_more: false });
  const approve = () => screen.getByRole<HTMLButtonElement>("button", { name: "Approve" });
  const press = (name: string) =>
    act(async () => {
      fireEvent.click(screen.getByRole("button", { name }));
    });
  const media = (over: object = {}) =>
    ok({ voice_url: null, tts_url: null, hypersound_url: null, media_url: null, expires_in: 120, ...over });

  it("does not approve when the API says neither has_* nor the old field; reject still works", async () => {
    const { has_media, ...unknown } = item();
    void has_media;
    answers.queue = queueOf(unknown);
    await open();
    expect(screen.getByText("Kind unknown")).toBeTruthy();
    expect(approve().disabled).toBe(true);
    expect(screen.getByText(/cannot tell whether .* is attached/).id).toBe(
      approve().getAttribute("aria-describedby"),
    );
    await press("Reject");
    expect(calls.find((c) => c.name === "moderate")!.args[2]).toBe("reject");
  });

  it("offers Show and Approve on an API from before has_*", async () => {
    const { has_voice, has_tts, has_hypersound, has_media, ...rest } = item();
    void [has_voice, has_tts, has_hypersound, has_media];
    const old = {
      voice_message_url: null,
      tts_audio_url: null,
      hypersound_url: null,
      media_url: "https://b/p",
    };
    answers.queue = queueOf({ ...rest, ...old });
    await open();
    expect(screen.getByRole("button", { name: "Show picture" })).toBeTruthy();
    expect(approve().disabled).toBe(false);
  });

  it("does not approve a picture that failed to open until it has really loaded", async () => {
    answers.queue = queueOf(item({ has_media: true, media_type: "image" }));
    answers.donationMedia = () => media();
    await open();
    expect(approve().disabled).toBe(false); // not tried yet
    await press("Show picture");
    expect(approve().disabled).toBe(true);
    answers.donationMedia = () => fail(503, "Media playback is not available");
    await press("Show picture");
    expect(approve().disabled).toBe(true);
    answers.donationMedia = () => media({ media_url: "https://signed/picture" });
    await press("Show picture");
    expect(approve().disabled).toBe(true); // a link is not yet a picture
    fireEvent.error(screen.getByRole("img"));
    expect(screen.queryByRole("img")).toBeNull();
    expect(screen.getByText("This picture could not be shown.")).toBeTruthy();
    expect(approve().disabled).toBe(true);
    await press("Show picture");
    fireEvent.load(screen.getByRole("img"));
    expect(approve().disabled).toBe(false);
    expect(screen.queryByText("This picture could not be shown.")).toBeNull();
  });

  it("does not approve a voice message that failed to play until it plays", async () => {
    let plays = false;
    vi.stubGlobal(
      "Audio",
      class {
        src = "";
        pause() {}
        play() {
          return plays ? Promise.resolve() : Promise.reject(new Error("no"));
        }
      },
    );
    answers.queue = queueOf(item({ has_voice: true }));
    answers.donationMedia = () => media({ voice_url: "https://signed/voice" });
    await open();
    await press("Play voice message");
    expect(approve().disabled).toBe(true);
    plays = true;
    await press("Play voice message");
    expect(approve().disabled).toBe(false);
    vi.unstubAllGlobals();
  });

  it("corrects a decision: reject an approved one after a warning about the total, approve a rejected one", async () => {
    answers.queue = () =>
      ok({
        donations: [
          item({ moderation_status: "approved" }),
          item({ donation_id: "d2", donor_name: "Mei", moderation_status: "rejected" }),
        ],
        pending_count: 0,
        next_cursor: null,
        has_more: false,
      });
    await open();
    const ravi = within(screen.getByText("Ravi").closest("li")!);
    expect(ravi.queryByRole("button", { name: "Approve" })).toBeNull();
    fireEvent.click(ravi.getByRole("button", { name: "Reject…" }));
    expect(ravi.getByText(/also takes what it added off Ravi's total/)).toBeTruthy();
    expect(names()).not.toContain("moderate");
    await act(async () => {
      fireEvent.click(ravi.getByRole("button", { name: "Reject it" }));
    });
    expect(calls.find((c) => c.name === "moderate")!.args).toEqual(["c1", "d1", "reject", undefined]);
    const mei = within(screen.getByText("Mei").closest("li")!);
    expect(mei.getByRole("button", { name: "Approve" })).toBeTruthy();
  });
  it("replays an approved interaction's audio on stream", async () => {
    answers.queue = () =>
      ok({
        donations: [item({ moderation_status: "approved", message: null, has_voice: true })],
        pending_count: 0,
        next_cursor: null,
        has_more: false,
      });
    answers.replay = () => ok({ result: "queued", donation_id: "d1" });
    await open();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Replay on stream" }));
    });
    expect(calls.find((c) => c.name === "replay")!.args).toEqual(["c1", "d1"]);
    expect(screen.getByText(/^Added to the end of the queue/)).toBeTruthy();
  });

  it("does not send a second replay within the 10 seconds the API refuses it", async () => {
    answers.queue = () =>
      ok({
        donations: [
          item({
            moderation_status: "approved",
            message: null,
            has_voice: true,
            voice_message_url: "stored",
          }),
        ],
        pending_count: 0,
        next_cursor: null,
        has_more: false,
      });
    answers.replay = () => ok({ result: "queued", donation_id: "d1" });
    await open();
    const button = screen.getByRole("button", { name: "Replay on stream" }) as HTMLButtonElement;
    const sent = () => calls.filter((c) => c.name === "replay").length;
    const click = () =>
      act(async () => {
        fireEvent.click(button);
      });
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      await click();
      await click();
      expect([sent(), button.disabled]).toEqual([1, true]);
      act(() => void vi.advanceTimersByTime(9_999));
      expect(button.disabled).toBe(true);
      act(() => void vi.advanceTimersByTime(1));
      expect(button.disabled).toBe(false);
      answers.replay = () => ({
        ok: false,
        error: {
          kind: "http",
          status: 409,
          error: "This alert was replayed a moment ago",
          code: "replayed_just_now",
        },
      });
      await click();
      expect([sent(), button.disabled]).toEqual([2, true]);
      expect(screen.getByText(/replayed a moment ago/)).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it("reads a transcript, asks for one once, and reads it again", async () => {
    answers.queue = () =>
      ok({
        donations: [item({ message: null, has_voice: true })],
        pending_count: 1,
        next_cursor: null,
        has_more: false,
      });
    let reads = 0;
    answers.transcription = () =>
      ++reads === 1
        ? ok({ status: "none", transcript: null })
        : ok({ status: "completed", transcript: "great stream" });
    answers.requestTranscription = () => ok({ status: "queued", transcript: null });
    await open();
    expect(screen.queryByRole("button", { name: "Replay on stream" })).toBeNull(); // waiting: nothing to replay
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Transcript" }));
    });
    expect(screen.getByText("Not transcribed yet.")).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Transcribe" }));
    });
    expect(screen.getByText("Being transcribed…")).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Check again" }));
    });
    expect(screen.getByText("great stream")).toBeTruthy();
    expect(names().filter((n) => n === "requestTranscription")).toHaveLength(1);
  });

  // the API's three refusals (app/audio/transcriptions.py REFUSALS): the creator sees each one as it is
  it.each([
    [409, "This voice message is too old to be transcribed. You can still play it."],
    [
      409,
      "This voice message was already tried the maximum number of times and cannot be transcribed again.",
    ],
    [503, "Transcription is not available right now."],
  ])("says why a voice message cannot be transcribed (%i %s)", async (status, text) => {
    answers.queue = () =>
      ok({
        donations: [item({ message: null, has_voice: true })],
        pending_count: 1,
        next_cursor: null,
        has_more: false,
      });
    answers.transcription = () => ok({ status: "none", transcript: null });
    answers.requestTranscription = () => fail(status, text);
    await open();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Transcript" }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Transcribe" }));
    });
    expect(screen.getByText(text)).toBeTruthy();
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

  it("lets the role decide: checkboxes only for a moderator, and Owner only after a confirmation", async () => {
    answers.moderators = () =>
      ok({ moderators: [moderator(), moderator({ moderator_id: "m2", mod_name: "Kabir", role: "viewer" })] });
    await open();
    const kabir = within(screen.getByText("Kabir").closest("li")!);
    expect(kabir.getByText("View only")).toBeTruthy();
    expect(kabir.queryByRole("checkbox")).toBeNull();
    const asha = within(screen.getByText("Asha").closest("li")!);
    fireEvent.change(asha.getByLabelText("Role of Asha"), { target: { value: "owner" } });
    expect(names()).not.toContain("updateModerator");
    await act(async () => {
      fireEvent.click(asha.getByRole("button", { name: "Make Asha an owner" }));
    });
    expect(calls.find((c) => c.name === "updateModerator")!.args).toEqual(["c1", "m1", { role: "owner" }]);
    expect(asha.getByText("All permissions")).toBeTruthy();
    expect(asha.queryByRole("checkbox")).toBeNull();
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
    expect(mods.getByText("(removed)")).toBeTruthy(); // from the DELETE answer, at once
    expect(mods.queryByRole("button", { name: "Remove…" })).toBeNull();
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

describe("stored donor text", () => {
  it("is shown decoded, as text only, while the API still gets back exactly what it sent", async () => {
    answers.queue = () =>
      ok({
        donations: [
          item({
            donor_name: "Ravi &amp; Co",
            message: "I &lt;3 &#x27;it&#x27; &amp;lt;b&amp;gt;",
            ai_kind: "sfx",
            ai_prompt: "rain &amp; thunder",
          }),
        ],
        pending_count: 1,
        next_cursor: null,
        has_more: false,
      });
    answers.bans = () =>
      ok({ banned_donors: [{ ...ban, donor_name: "Sp&amp;m" }], total: 1, truncated: false });
    render(<Moderation creator={creator} />);
    expect(await screen.findByText("Ravi & Co")).toBeTruthy();
    expect(screen.getByText("I <3 'it' &lt;b&gt;")).toBeTruthy(); // &amp; last: never turned into markup
    expect(screen.getByText("Prompt: rain & thunder")).toBeTruthy();
    expect(document.querySelector("b")).toBeNull();
    expect(await screen.findByText("Sp&m")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Ban donor…" }));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Ban Ravi & Co" }));
    });
    expect(calls.find((c) => c.name === "moderate")!.args).toEqual(["c1", "d1", "ban_donor", undefined]);
  });
});
