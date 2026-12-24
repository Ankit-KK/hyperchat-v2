// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, () => Result>;
vi.mock("../lib/admin", async (original) => ({
  ...(await original<typeof import("../lib/admin")>()),
  terminationRequests: Object.fromEntries(
    ["list", "approve", "refuse"].map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name, args });
        return answers[name]!();
      },
    ]),
  ),
}));
const { TerminationRequests } = await import("./termination-requests");
const { describe: words } = await import("./approval");

const request = (over: object = {}) => ({
  id: "t1",
  affiliation_id: "f1",
  side: "creator",
  state: "open",
  reason: "No longer working together",
  created_at: "2026-12-05T10:00:00Z",
  closed_at: null,
  decision_note: null,
  agency_name: "Bright Talent",
  applicant_name: "Asha",
  affiliation_state: "active",
  ...over,
});
const ctx = { admin: "u1", enforcement: "active", recheck: vi.fn() };
const guarded: unknown[] = [];
const guard = (async (
  expect: unknown,
  preview: unknown,
  send: (g: string) => Promise<Result>,
  o: unknown,
) => {
  guarded.push([expect, preview, o]);
  return send("grant-1");
}) as never;
const cancel = vi.fn();
const click = (name: RegExp) =>
  act(async () => {
    fireEvent.click(screen.getByRole("button", { name }));
  });
async function open() {
  await act(async () => void render(<TerminationRequests ctx={ctx} guard={guard} cancel={cancel} />));
}

beforeEach(() => {
  calls.length = 0;
  guarded.length = 0;
  answers = { list: () => ok({ requests: [request()] }), approve: () => ok({}), refuse: () => ok({}) };
});
afterEach(cleanup);

describe("requests to end a partnership", () => {
  it.each([
    ["creator", "creator_request"],
    ["agency", "agency_request"],
  ])("approves a request by the %s as the end of the partnership, with that cause", async (side, cause) => {
    answers.list = () => ok({ requests: [request({ side })] });
    await open();
    expect(calls).toEqual([{ name: "list", args: ["open", 0] }]);
    const button = screen.getByRole("button", { name: /^End the partnership/ }) as HTMLButtonElement;
    expect(button.disabled).toBe(true); // a note is required
    fireEvent.change(screen.getByLabelText(/Note/), { target: { value: " agreed by email " } });
    await click(/^End the partnership/);
    expect(guarded).toEqual([
      [
        { action: "agency.affiliation.terminate", target: "agency-affiliation:f1" },
        { cause },
        { who: 'of "Bright Talent" with Asha' },
      ],
    ]);
    expect(calls[1]).toEqual({ name: "approve", args: ["t1", "agreed by email", "grant-1"] });
    expect(calls[2]!.name).toBe("list");
    expect(screen.getByText("Approved: the partnership has ended.")).toBeTruthy();
  });

  it("refuses a request with its own passkey action, in words of its own", async () => {
    await open();
    fireEvent.change(screen.getByLabelText(/Note/), { target: { value: "contract runs on" } });
    await click(/^Refuse the request/);
    const expected = { action: "agency.termination_request.refuse", target: "agency-termination-request:t1" };
    expect(guarded).toEqual([[expected, {}, { who: 'of "Bright Talent" with Asha' }]]);
    expect(calls[1]).toEqual({ name: "refuse", args: ["t1", "contract runs on", "grant-1"] });
    expect(words({ ...expected, params: {} }, "of X with Y")).toMatch(
      /of X with Y: the partnership continues unchanged/,
    );
  });

  it("shows a decided request with its note and offers no decision", async () => {
    answers.list = () =>
      ok({
        requests: [
          request({ state: "refused", closed_at: "2026-12-06T10:00:00Z", decision_note: "contract runs on" }),
        ],
      });
    await open();
    expect(screen.getByText("Decision note: contract runs on")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /partnership|Refuse/ })).toBeNull();
    fireEvent.change(screen.getByLabelText("Show"), { target: { value: "all" } });
    await act(async () => {});
    expect(calls.at(-1)).toEqual({ name: "list", args: ["all", 0] });
    expect(cancel).toHaveBeenCalled(); // an open approval never outlives the list it was asked from
    const found = await axe.run(document.body, {
      rules: { "color-contrast": { enabled: false }, region: { enabled: false } },
    });
    expect(found.violations).toEqual([]);
  });
});
