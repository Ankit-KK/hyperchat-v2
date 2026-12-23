// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, (...args: unknown[]) => unknown> = {};
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const fail = (status: number, error: string): Result => ({
  ok: false,
  error: { kind: "http", status, error, code: null },
});
vi.mock("./creator-api", () => ({
  creatorApi: Object.fromEntries(
    ["interactions", "stats", "exportCsv", "images", "uploadImage"].map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name, args });
        return answers[name]!(...args);
      },
    ]),
  ),
}));
const { Interactions, kindOf } = await import("./interactions");
const { Images } = await import("./images");

const creator = { id: "c1", slug: "tsukii", name: "Tsukii" };
const names = () => calls.map((c) => c.name);
const row = (over: object = {}) => ({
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
  moderation_status: "approved",
  created_at: "2026-12-08T10:00:00Z",
  ai_kind: null,
  ai_prompt: null,
  ai_blocked: false,
  reversed_inr: 0,
  net_inr: 100,
  reversal_flag: null,
  ...over,
});
const stats = {
  total_revenue_inr: 5000,
  total_donations: 42,
  today_revenue_inr: 300,
  month_revenue_inr: 1200,
  total_reversed_inr: 100,
  today_reversed_inr: 0,
  month_reversed_inr: 100,
  timezone: "Asia/Kolkata",
  as_of: "2026-12-08T10:00:00Z",
};

beforeEach(() => {
  calls.length = 0;
  answers = {
    stats: () => ok(stats),
    interactions: (_id, cursor) =>
      cursor
        ? ok({
            donations: [row({ donation_id: "d3", donor_name: "Asha" })],
            next_cursor: null,
            has_more: false,
          })
        : ok({
            donations: [
              row(),
              // a partial refund: ₹100 of ₹500 (the API's figures, never computed here)
              row({
                donation_id: "d2",
                donor_name: "Mei",
                amount: 500,
                amount_inr: 500,
                message_visible: false,
                reversal_flag: "reversed",
                reversed_inr: 100,
                net_inr: 400,
              }),
              // held for review, with an amount already applied
              row({
                donation_id: "d4",
                donor_name: "Zoya",
                amount: 100,
                amount_inr: 100,
                reversal_flag: "under_review",
                reversed_inr: 50,
                net_inr: 50,
                moderation_status: "auto_approved",
              }),
            ],
            next_cursor: "cur-1",
            has_more: true,
          }),
    exportCsv: () => ({ ok: true, blob: new Blob(["a,b\n"], { type: "text/csv" }) }),
    images: () =>
      ok({
        profile: {
          url: "https://r2.example/p.webp?sig",
          validated: true,
          quality_warning: false,
          uploaded_at: "x",
        },
        background: { url: null, validated: false, quality_warning: null, uploaded_at: null },
      }),
    uploadImage: () => ok({ kind: "background", quality_warning: false }),
  };
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("interactions", () => {
  it("shows the totals net of refunds, and the history with each kind, hidden messages and refunds", async () => {
    render(<Interactions creator={creator} />);
    const totals = within(await screen.findByRole("region", { name: "Totals" }));
    expect(totals.getByText("42")).toBeTruthy();
    expect(totals.getByText("₹1,200.00")).toBeTruthy();
    expect(totals.getAllByText("₹100.00 refunded or lost to disputes")).toHaveLength(2); // month and all time
    expect(screen.getByText(/Net of refunds and lost disputes/)).toBeTruthy();
    const history = within(await screen.findByRole("region", { name: "Interactions" }));
    expect(await history.findByText("Ravi")).toBeTruthy();
    expect(history.getByText("(hidden on stream)")).toBeTruthy();
    expect(
      history.getByText("Approved interactions only. The totals and the export include every paid one."),
    ).toBeTruthy();
    expect(history.getAllByText("Approved")).toHaveLength(2);
    expect(history.getByText("Approved automatically")).toBeTruthy();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("shows a partial refund and a held amount from the API's figures, never as the whole amount", async () => {
    render(<Interactions creator={creator} />);
    const history = within(await screen.findByRole("region", { name: "Interactions" }));
    const mei = within((await history.findByText("Mei")).closest("tr")!);
    expect(mei.getByText("₹500.00")).toBeTruthy();
    expect(mei.getByText("Refunded or lost to a dispute")).toBeTruthy();
    expect(mei.getByText("₹100.00 refunded or lost to a dispute; net ₹400.00")).toBeTruthy();
    const zoya = within(history.getByText("Zoya").closest("tr")!);
    expect(zoya.getByText("Under review")).toBeTruthy();
    expect(zoya.getByText("₹50.00 refunded or lost to a dispute; net ₹50.00")).toBeTruthy();
    const ravi = within(history.getByText("Ravi").closest("tr")!);
    expect(ravi.queryByText(/refunded or lost/)).toBeNull(); // nothing reversed: no line
  });

  it("clears an earlier error when a retry of the next page succeeds", async () => {
    let first = true;
    const page = answers.interactions!;
    answers.interactions = (id, cursor) => {
      if (cursor && first) {
        first = false;
        return fail(503, "Service unavailable");
      }
      return page(id, cursor);
    };
    render(<Interactions creator={creator} />);
    const more = await screen.findByRole("button", { name: "Load more" });
    await act(async () => {
      fireEvent.click(more);
    });
    expect(screen.getByText(/Service unavailable/)).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    });
    expect(screen.queryByText(/Service unavailable/)).toBeNull();
    expect(screen.getByText("Asha")).toBeTruthy();
  });

  it("loads the next page with the API's cursor and appends it", async () => {
    render(<Interactions creator={creator} />);
    const more = await screen.findByRole("button", { name: "Load more" });
    await act(async () => {
      fireEvent.click(more);
    });
    expect(calls.filter((c) => c.name === "interactions").map((c) => c.args)).toEqual([
      ["c1", null],
      ["c1", "cur-1"],
    ]);
    expect(screen.getByText("Asha")).toBeTruthy();
    expect(screen.getByText("Ravi")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("names each kind as the creator would", () => {
    expect(kindOf(row() as never)).toBe("Message");
    expect(kindOf(row({ has_voice: true }) as never)).toBe("Voice message");
    expect(kindOf(row({ has_media: true, media_type: "gif" }) as never)).toBe("GIF");
    expect(kindOf(row({ has_hypersound: true }) as never)).toBe("HyperSound");
    expect(kindOf(row({ ai_kind: "music" }) as never)).toBe("AI music");
  });

  it("names the kind from an API before has_* too, and says when it cannot tell", () => {
    const { has_voice, has_tts, has_hypersound, has_media, ...neither } = row();
    void [has_voice, has_tts, has_hypersound, has_media];
    const old = { voice_message_url: null, tts_audio_url: null, hypersound_url: null, media_url: null };
    expect(kindOf({ ...neither, ...old } as never)).toBe("Message");
    expect(kindOf({ ...neither, ...old, voice_message_url: "https://b/v.webm" } as never)).toBe(
      "Voice message",
    );
    expect(kindOf({ ...neither, ...old, media_url: "https://b/p.png" } as never)).toBe("Picture");
    expect(kindOf(neither as never)).toBe("Kind unknown");
  });

  it("downloads the CSV for the chosen days, and shows the API's refusal", async () => {
    const created = vi.fn(() => "blob:csv");
    URL.createObjectURL = created;
    URL.revokeObjectURL = () => {};
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    render(<Interactions creator={creator} />);
    fireEvent.change(screen.getByLabelText("From"), { target: { value: "2026-12-01" } });
    fireEvent.change(screen.getByLabelText("To"), { target: { value: "2026-12-07" } });
    await act(async () => {
      fireEvent.submit(screen.getByRole("button", { name: "Download CSV" }).closest("form")!);
    });
    expect(calls.find((c) => c.name === "exportCsv")!.args).toEqual(["c1", "2026-12-01", "2026-12-07"]);
    expect(click).toHaveBeenCalledTimes(1);
    answers.exportCsv = () => ({ ok: false, error: "The date range is limited to 366 days" });
    await act(async () => {
      fireEvent.submit(screen.getByRole("button", { name: "Download CSV" }).closest("form")!);
    });
    expect(screen.getByText("The date range is limited to 366 days")).toBeTruthy();
    click.mockRestore();
  });

  it("says so when there is nothing yet", async () => {
    answers.interactions = () => ok({ donations: [], next_cursor: null, has_more: false });
    render(<Interactions creator={creator} />);
    expect(await screen.findByText("No approved interactions yet.")).toBeTruthy();
  });
});

describe("images", () => {
  const picker = (label: RegExp) => screen.getByLabelText(label) as HTMLInputElement;
  const file = (type: string, bytes: number) => new File([new Uint8Array(bytes)], "x", { type });

  it("shows each image as the API has it", async () => {
    render(<Images creator={creator} />);
    expect(await screen.findByRole("img", { name: "Your profile picture" })).toBeTruthy();
    expect(screen.getByText("In use.")).toBeTruthy();
    expect(screen.getByText("Not uploaded yet.")).toBeTruthy();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("refuses a wrong type or an oversize picture before any upload", async () => {
    render(<Images creator={creator} />);
    await screen.findByText("Not uploaded yet.");
    fireEvent.change(picker(/Upload background image/), { target: { files: [file("image/gif", 10)] } });
    expect(screen.getByText("Choose a JPG, PNG or WebP picture.")).toBeTruthy();
    fireEvent.change(picker(/Upload background image/), {
      target: { files: [file("image/png", 10 * 1024 * 1024 + 1)] },
    });
    expect(screen.getByText(/The picture is too large/)).toBeTruthy();
    expect(names()).not.toContain("uploadImage");
  });

  it("uploads the picture as it is, then shows the API's new state", async () => {
    render(<Images creator={creator} />);
    await screen.findByText("Not uploaded yet.");
    const picture = file("image/png", 100);
    await act(async () => {
      fireEvent.change(picker(/Upload background image/), { target: { files: [picture] } });
    });
    expect(calls.find((c) => c.name === "uploadImage")!.args).toEqual(["c1", "background", picture]);
    expect(screen.getByText("Saved.")).toBeTruthy();
    expect(names().filter((n) => n === "images")).toHaveLength(2);
  });

  it("shows the API's refusal, and uploads once however often the picker changes during an upload", async () => {
    let finish!: (r: Result) => void;
    answers.uploadImage = () => new Promise<Result>((resolve) => (finish = resolve));
    render(<Images creator={creator} />);
    await screen.findByText("Not uploaded yet.");
    fireEvent.change(picker(/Upload background image/), { target: { files: [file("image/png", 100)] } });
    fireEvent.change(picker(/Upload background image/), { target: { files: [file("image/png", 100)] } });
    await act(async () =>
      finish(fail(422, "Background must be at least 1920x1080 pixels after cropping to 16:9")),
    );
    expect(names().filter((n) => n === "uploadImage")).toHaveLength(1);
    expect(screen.getByText(/at least 1920x1080/)).toBeTruthy();
  });
});
