// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const calls: { name: string; args: unknown[] }[] = [];
let answer: (changes: object) => Result;
vi.mock("./creator-api", () => ({
  creatorApi: {
    saveSettings: async (...args: unknown[]) => {
      calls.push({ name: "saveSettings", args });
      return answer(args[1] as object);
    },
  },
}));
const { TierEditor, rowsFrom, tierProblem } = await import("./tiers");

const creator = { id: "c1", slug: "tsukii", name: "Tsukii" };
const saved: unknown[] = [];
beforeEach(() => {
  calls.length = 0;
  saved.length = 0;
  answer = (changes) => ({
    ok: true,
    status: 200,
    data: { settings: { ...changes }, changed: Object.keys(changes) },
  });
});
afterEach(cleanup);

const chars = [
  { min_amount: 100, max_chars: 300 },
  { min_amount: 40, max_chars: 200 },
];
function show(kind: "message_char_tiers" | "voice_tiers", stored: unknown) {
  render(<TierEditor creator={creator} kind={kind} stored={stored} onSaved={(s) => saved.push(s)} />);
}
const field = (name: string) => screen.getByLabelText(name) as HTMLInputElement;
const save = async () => {
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Save tiers" }));
  });
};

describe("tier editor", () => {
  it("shows the saved tiers lowest first and says what happens below the lowest", async () => {
    show("message_char_tiers", chars);
    expect(field("Tier 1 from (INR)").value).toBe("40");
    expect(field("Tier 2 characters").value).toBe("300");
    expect(
      screen.getByText(/below your lowest tier can be up to HyperChat.s standard 500 characters/),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: "Save tiers" }).matches(":disabled")).toBe(true);
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("sends only its own list, whole, as whole numbers", async () => {
    show("message_char_tiers", chars);
    fireEvent.change(field("Tier 2 characters"), { target: { value: "350" } });
    await save();
    expect(calls[0]!.args).toEqual([
      "c1",
      {
        message_char_tiers: [
          { min_amount: 40, max_chars: 200 },
          { min_amount: 100, max_chars: 350 },
        ],
      },
    ]);
    expect(saved).toHaveLength(1);
    expect(screen.getByText("Saved.")).toBeTruthy();
  });

  it("sends nothing while a tier is out of range or does not go up", async () => {
    show("voice_tiers", [{ min_amount: 150, max_duration_seconds: 10 }]);
    fireEvent.click(screen.getByRole("button", { name: "Add a tier" }));
    fireEvent.change(field("Tier 2 from (INR)"), { target: { value: "300" } });
    fireEvent.change(field("Tier 2 seconds"), { target: { value: "8" } });
    await save();
    expect(
      screen.getByText("Tier 2 must have a higher amount and a longer length than tier 1."),
    ).toBeTruthy();
    fireEvent.change(field("Tier 2 seconds"), { target: { value: "40" } });
    await save();
    expect(screen.getByText(/from 5 to 30 seconds/)).toBeTruthy();
    expect(calls).toHaveLength(0);
  });

  it("says what an empty list means before it is saved, and saves it as []", async () => {
    show("voice_tiers", [{ min_amount: 150, max_duration_seconds: 10 }]);
    fireEvent.click(screen.getByRole("button", { name: "Remove tier 1" }));
    expect(screen.getByText(/HyperChat's standard voice message lengths apply/)).toBeTruthy();
    await save();
    expect(calls[0]!.args).toEqual(["c1", { voice_tiers: [] }]);
  });

  it("shows the API's refusal as it words it and keeps the edits", async () => {
    answer = () => ({
      ok: false,
      error: {
        kind: "http",
        status: 400,
        error: "message_char_tiers allows at most 5 tiers",
        code: "invalid_pricing",
      },
    });
    show("message_char_tiers", chars);
    fireEvent.change(field("Tier 1 characters"), { target: { value: "100" } });
    await save();
    expect(screen.getByText("message_char_tiers allows at most 5 tiers")).toBeTruthy();
    expect(field("Tier 1 characters").value).toBe("100");
    expect(saved).toHaveLength(0);
  });

  it("allows at most five tiers", () => {
    show("message_char_tiers", []);
    expect(
      screen.getByText(/a message of any amount can be up to HyperChat.s standard 500 characters/),
    ).toBeTruthy();
    for (let i = 0; i < 5; i++) fireEvent.click(screen.getByRole("button", { name: "Add a tier" }));
    expect(screen.getByRole("button", { name: "Add a tier" }).matches(":disabled")).toBe(true);
  });

  it("says when stored entries in an older form are left out, and saving unchanged rows replaces them", async () => {
    show("message_char_tiers", [{ min_amount: 40, max_chars: 200 }, { min_amount: "x" }]);
    expect(screen.getByText(/older form and are not shown here/)).toBeTruthy();
    await save();
    expect(calls[0]!.args).toEqual(["c1", { message_char_tiers: [{ min_amount: 40, max_chars: 200 }] }]);
    expect(rowsFrom("message_char_tiers", null)).toEqual({ rows: [], skipped: false });
    expect(rowsFrom("message_char_tiers", { a: 1 }).skipped).toBe(true);
    expect(tierProblem("message_char_tiers", [{ amount: "40.5", size: "100" }])).toMatch(
      /whole number of rupees/,
    );
  });
});
