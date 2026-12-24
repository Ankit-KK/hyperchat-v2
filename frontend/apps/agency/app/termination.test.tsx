// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const http = (status: number, error: string): Result => ({
  ok: false,
  error: { kind: "http", status, error, code: null },
});
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, () => Result>;
vi.mock("../lib/api", () => ({
  agency: Object.fromEntries(
    ["creators", "terminationRequests", "requestTermination", "withdrawTermination"].map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name, args });
        return answers[name]!();
      },
    ]),
  ),
}));
const { Creators } = await import("./roster");

const creator = (id: string, partnership: string, display_name: string | null) => ({
  invitation_id: id,
  display_name,
  onboarding: "active",
  partnership,
  joined_at: "2026-12-01T10:00:00Z",
  ended_at: null,
});
const request = (state: string, over: object = {}) => ({
  id: "t1",
  invitation_id: "i1",
  state,
  reason: null,
  created_at: "2026-12-05T10:00:00Z",
  closed_at: null,
  ...over,
});
const writes = () => calls.filter((c) => c.name.endsWith("Termination"));
const click = (name: string | RegExp) =>
  act(async () => {
    fireEvent.click(screen.getByRole("button", { name }));
  });
const open = () => act(async () => void render(<Creators signedOut={vi.fn()} />));

beforeEach(() => {
  calls.length = 0;
  answers = {
    creators: () => ok({ creators: [creator("i1", "active", "Tsukii")], total: 1 }),
    terminationRequests: () => ok({ requests: [] }),
  };
});
afterEach(cleanup);

describe("ending a partnership", () => {
  it("offers it only for a partnership that has not ended or been closed", async () => {
    answers.creators = () =>
      ok({
        creators: [
          creator("i1", "active", "Tsukii"),
          creator("i2", "pending", null),
          creator("i3", "terminated", "Gone"),
          creator("i4", "closed", null),
        ],
        total: 4,
      });
    await open();
    expect(
      screen.getAllByRole("button", { name: /^Ask to end/ }).map((b) => b.getAttribute("aria-label")),
    ).toEqual([
      "Ask to end the partnership with Tsukii",
      "Ask to end the partnership with the creator who joined 2026-12-01",
    ]);
  });

  it("asks in a second step, sends the reason once, and then shows the open request", async () => {
    await open();
    await click(/^Ask to end/);
    expect(writes()).toEqual([]);
    expect(screen.getByText(/The creator is not told/)).toBeTruthy();
    const found = await axe.run(document.body, {
      rules: { "color-contrast": { enabled: false }, region: { enabled: false } },
    });
    expect(found.violations).toEqual([]);
    fireEvent.change(screen.getByLabelText(/Reason/), { target: { value: " moving on " } });
    answers.requestTermination = () => ok({ request: request("open") });
    answers.terminationRequests = () => ok({ requests: [request("open")] });
    await click("Send the request");
    expect(writes()).toEqual([{ name: "requestTermination", args: ["i1", "moving on"] }]);
    expect(screen.getByText(/You asked on 2026-12-05 .* Until then nothing changes/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /^Ask to end/ })).toBeNull();
  });

  it("withdraws the open request, and reads the list again after a refusal", async () => {
    answers.terminationRequests = () => ok({ requests: [request("open"), request("refused", { id: "t0" })] });
    await open();
    answers.withdrawTermination = () => http(409, "This request is no longer open");
    answers.terminationRequests = () => ok({ requests: [request("refused")] });
    await click(/^Withdraw/);
    expect(writes()).toEqual([{ name: "withdrawTermination", args: ["t1"] }]);
    expect(screen.getByText("This request is no longer open")).toBeTruthy();
    expect(screen.getByText(/HyperChat declined your request of 2026-12-05/)).toBeTruthy();
    expect(screen.getByRole("button", { name: /^Ask to end/ })).toBeTruthy(); // it may ask again
  });

  it("offers nothing while the requests cannot be read, and keeps the creators", async () => {
    answers.terminationRequests = () => http(500, "x");
    await open();
    expect(screen.getByText("Tsukii")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /^Ask to end/ })).toBeNull();
    answers.terminationRequests = () => ok({ requests: [] });
    await click("Load the requests again");
    expect(screen.getByRole("button", { name: /^Ask to end/ })).toBeTruthy();
  });
});
