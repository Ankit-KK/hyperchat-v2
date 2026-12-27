// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, () => Result>;
vi.mock("../lib/admin", async (original) => ({
  ...(await original<typeof import("../lib/admin")>()),
  identityMatches: Object.fromEntries(
    ["list", "resolve"].map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name, args });
        return answers[name]!();
      },
    ]),
  ),
}));
const stepUps: unknown[] = [];
vi.mock("../lib/stepup", () => ({
  withStepUp: async (args: {
    send: (g: string | null) => Promise<Result>;
    expect: object;
    approve: (a: unknown) => Promise<boolean>;
  }) => {
    stepUps.push(args.expect);
    return (await args.approve({ ...args.expect, params: { decision: "same_person" } }))
      ? args.send("grant-1")
      : { ok: false, error: { kind: "http", status: 403, error: "not approved", code: "x" } };
  },
  grantHeaders: () => ({}),
}));
const { IdentityMatches } = await import("./identity-matches");

const openCase = (over: object = {}) => ({
  case_id: "k1",
  opened_at: "2026-12-10T10:00:00Z",
  user_low: "u-a",
  email_low: "a@example.invalid",
  creators_low: ["alpha"],
  user_high: "u-b",
  email_high: "b@example.invalid",
  creators_high: [],
  decision: null,
  reason: null,
  reviewer_user_id: null,
  resolved_at: null,
  ...over,
});
const ctx = { admin: "u1", enforcement: "draft", recheck: vi.fn() };
const sent = () => calls.filter((c) => c.name === "resolve");

beforeEach(() => {
  calls.length = 0;
  stepUps.length = 0;
  answers = { list: () => ok({ cases: [openCase()] }), resolve: () => ok({ result: "resolved" }) };
});
afterEach(cleanup);

async function show() {
  render(<IdentityMatches ctx={ctx} />);
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Show the cases" }));
  });
}
async function decide(reason = "checked both accounts by phone") {
  fireEvent.change(screen.getByLabelText("Reason for the decision (required)"), {
    target: { value: reason },
  });
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Same person…" }));
  });
}
const approve = () =>
  act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Approve with passkey" }));
  });

describe("identity matches", () => {
  it("reads nothing until asked, then names both accounts and their pages", async () => {
    render(<IdentityMatches ctx={ctx} />);
    expect(calls).toEqual([]);
    cleanup();
    await show();
    expect(screen.getByText("a@example.invalid (/alpha)")).toBeTruthy();
    expect(screen.getByText("b@example.invalid")).toBeTruthy();
  });

  it("records a decision only after the passkey, even in draft, and says so only on the API's answer", async () => {
    await show();
    await decide();
    expect(stepUps).toEqual([{ action: "kyc.identity_match.resolve", target: "identity-match-case:k1" }]);
    expect(sent()).toEqual([]);
    expect(screen.queryByText(/Recorded:/)).toBeNull();
    await approve();
    expect(sent()[0]!.args).toEqual([
      "k1",
      { decision: "same_person", reason: "checked both accounts by phone" },
      "grant-1",
    ]);
    expect(screen.getByText("Recorded: same person. No account was changed.")).toBeTruthy();
  });

  it("shows the API's refusal for an administrator who is not the reviewer", async () => {
    answers.resolve = () => ({
      ok: false,
      error: {
        kind: "http",
        status: 403,
        error: "Only the named reviewer can resolve identity cases",
        code: "not_reviewer",
      },
    });
    await show();
    await decide();
    await approve();
    expect(screen.getByText("Only the named reviewer can resolve identity cases")).toBeTruthy();
    expect(screen.queryByText(/Recorded:/)).toBeNull();
  });

  it("needs a reason before any passkey, and offers nothing on a decided case", async () => {
    await show();
    await decide("short");
    expect(screen.getByRole("alert").textContent).toMatch(/10 to 500/);
    expect(stepUps).toEqual([]);
    cleanup();
    answers.list = () =>
      ok({
        cases: [
          openCase({
            decision: "different_people",
            reason: "two siblings",
            resolved_at: "2026-12-11T10:00:00Z",
          }),
        ],
      });
    await show();
    expect(screen.getByText(/Different people · two siblings/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Same person|Different people…/ })).toBeNull();
  });
});
