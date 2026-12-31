// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, () => Result>;
vi.mock("../lib/api", () => ({
  agency: Object.fromEntries(
    ["creators", "agreements", "terminationRequests"].map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name, args });
        return answers[name]!();
      },
    ]),
  ),
}));
const { Creators, Agreements } = await import("./roster");

const creator = (over: object = {}) => ({
  invitation_id: "i1",
  display_name: "Tsukii",
  onboarding: "active",
  partnership: "active",
  joined_at: "2026-12-01T10:00:00Z",
  ended_at: null,
  ...over,
});
const agreement = (over: object = {}) => ({
  invitation_id: "i1",
  display_name: "Tsukii",
  partnership: "active",
  agreement: { version: "agency-2026-12-01", sha256: "a".repeat(64), accepted_at: "2026-12-01T10:00:00Z" },
  rate: { current_bp: 750, schedule: [{ rate_bp: 750, effective_from: "2026-12-02T00:00:00Z" }] },
  ended_at: null,
  ...over,
});
const signedOut = vi.fn();

beforeEach(() => {
  calls.length = 0;
  signedOut.mockClear();
  answers = {
    creators: () => ok({ total: 1, creators: [creator()] }),
    agreements: () => ok({ total: 1, agreements: [agreement()] }),
    terminationRequests: () => ok({ requests: [] }),
  };
});
afterEach(cleanup);

describe("the agency's creators", () => {
  it("shows names, states and dates, no money, and no name for a partnership in review", async () => {
    answers.creators = () =>
      ok({
        total: 2,
        creators: [
          creator(),
          creator({ invitation_id: "i2", display_name: null, onboarding: null, partnership: "pending" }),
        ],
      });
    render(<Creators signedOut={signedOut} />);
    expect(await screen.findByText("Tsukii")).toBeTruthy();
    expect(screen.getByText("partnership active · live · joined 2026-12-01")).toBeTruthy();
    expect(screen.getByText("Name not shown")).toBeTruthy();
    expect(screen.getByText("partnership pending · joined 2026-12-01")).toBeTruthy();
    expect(document.body.textContent).not.toMatch(/₹|INR|USD|donation|KYC/i);
    expect(calls[0]!.args).toEqual([50, 0]);
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("pages through more than one page and says when there are none", async () => {
    answers.creators = () => ok({ total: 60, creators: [creator()] });
    render(<Creators signedOut={signedOut} />);
    const next = await screen.findByRole("button", { name: "Next" });
    await act(async () => {
      fireEvent.click(next);
    });
    expect(calls.at(-1)!.args).toEqual([50, 50]);
    cleanup();
    answers.creators = () => ok({ total: 0, creators: [] });
    render(<Creators signedOut={signedOut} />);
    expect(await screen.findByText("No creator has joined yet.")).toBeTruthy();
  });

  it("offers a retry when the read fails and leaves on a lost session", async () => {
    answers.creators = () => ({ ok: false, error: { kind: "http", status: 500, error: "boom" } });
    render(<Creators signedOut={signedOut} />);
    expect(await screen.findByRole("button", { name: "Try again" })).toBeTruthy();
    cleanup();
    answers.creators = () => ({ ok: false, error: { kind: "unauthorized", status: 401, error: "x" } });
    render(<Creators signedOut={signedOut} />);
    await act(async () => {});
    expect(signedOut).toHaveBeenCalled();
  });
});

describe("a failed later page", () => {
  it.each([
    ["creators", Creators, () => ok({ total: 60, creators: [creator()] })],
    ["agreements", Agreements, () => ok({ total: 60, agreements: [agreement()] })],
  ] as const)("keeps the %s on screen under their own page numbers", async (name, Screen, first) => {
    answers[name] = first;
    render(<Screen signedOut={signedOut} />);
    const next = await screen.findByRole("button", { name: "Next" });
    answers[name] = () => ({ ok: false, error: { kind: "http", status: 500, error: "boom" } });
    await act(async () => {
      fireEvent.click(next);
    });
    expect(screen.getByRole("button", { name: "Try again" })).toBeTruthy();
    expect(screen.getByText("1 to 1 of 60")).toBeTruthy();
    expect(screen.queryByText(/^51 to/)).toBeNull();
  });
});

describe("the agency's agreements", () => {
  it("shows the rate in force, the schedule and what was accepted", async () => {
    render(<Agreements signedOut={signedOut} />);
    expect(await screen.findByText("Commission rate in force: 7.5%")).toBeTruthy();
    expect(screen.getByText("7.5% from 2026-12-02")).toBeTruthy();
    expect(screen.getByText(/Agreement agency-2026-12-01, accepted 2026-12-01/).textContent).toContain(
      "a".repeat(64),
    );
  });

  it("says none, never 0%, when no rate is in force", async () => {
    answers.agreements = () =>
      ok({ total: 1, agreements: [agreement({ rate: { current_bp: null, schedule: [] } })] });
    render(<Agreements signedOut={signedOut} />);
    expect(await screen.findByText("Commission rate in force: none")).toBeTruthy();
    expect(screen.queryByText(/\b0%/)).toBeNull();
  });
});
