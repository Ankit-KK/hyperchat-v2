// @vitest-environment jsdom
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/** Only the network is mocked: the real client, guard and approval panel run. */
type Answer = { status: number; body: unknown };
const requests: { method: string; path: string }[] = [];
let routes: Record<string, () => Answer>;
const answer = (body: unknown, status = 200): Answer => ({ status, body });
vi.stubGlobal("fetch", async (input: string | URL, init?: RequestInit) => {
  const url = new URL(String(input));
  const method = init?.method ?? "GET";
  requests.push({ method, path: url.pathname + url.search });
  const route = routes[`${method} ${url.pathname}`];
  const { status, body } = route ? route() : answer({ error: "no route" }, 404);
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
});
const { Settlements } = await import("./settlements");

const BASE = "/api/v1/admin/ledger/settlements";
const ctx = { admin: "u1", enforcement: "draft", recheck: vi.fn() };
const state = (provider: string, over: object = {}) => ({
  provider,
  last_success_at: null,
  watermark: null,
  last_run_at: null,
  last_outcome: null,
  last_error: null,
  stale: false,
  request_pending: false,
  discrepancies_30d: 0,
  ...over,
});
const posts = () => requests.filter((r) => r.method === "POST");

beforeEach(() => {
  requests.length = 0;
  routes = {
    [`GET ${BASE}/sync`]: () =>
      answer({
        providers: [
          state("razorpay"),
          state("stripe", {
            last_success_at: "2026-12-10T10:00:00Z",
            last_run_at: "2026-12-12T10:00:00Z",
            last_outcome: "failed",
            last_error: "provider_unavailable",
            stale: true,
          }),
        ],
        discrepancies: [],
      }),
    [`GET ${BASE}/reconciliations`]: () =>
      answer({
        reconciliations: [
          {
            provider: "stripe",
            stage: "bank",
            settlement_ref: "po_1",
            receipt_id: null,
            basis: "line_sum",
            currency: "USD",
            provider_net_minor: 12345,
            receipt_total_minor: null,
            diff_minor: null,
            class: "receipt_missing",
            computed_at: "2026-12-12T11:00:00Z",
          },
        ],
      }),
    [`GET ${BASE}/batches`]: () => answer({ batches: [] }),
    [`GET ${BASE}/receipts`]: () => answer({ receipts: [] }),
  };
});
afterEach(cleanup);

async function open() {
  render(<Settlements ctx={ctx} />);
  await screen.findByRole("region", { name: "Razorpay sync" });
  await screen.findByText("po_1");
}

describe("settlements", () => {
  it("keeps the providers apart, shows failures and staleness, and says what the API does not give", async () => {
    await open();
    const razorpay = within(screen.getByRole("region", { name: "Razorpay sync" }));
    expect(razorpay.getByText("Last successful sync: none recorded")).toBeTruthy();
    expect(razorpay.queryByText(/failed|stale/)).toBeNull();
    const stripe = within(screen.getByRole("region", { name: "Stripe sync" }));
    expect(stripe.getByText("The last run failed: provider_unavailable")).toBeTruthy();
    expect(stripe.getByText(/data is stale/)).toBeTruthy();
    expect(screen.getByText(/provider fees, the FX rate applied and payment\s+hold reasons/)).toBeTruthy();
    expect(screen.getByText(/Sync is disabled\. This screen is read only/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /sync|store|import|check the file/i })).toBeNull();
    expect(screen.getByText("123.45 USD")).toBeTruthy();
    expect(screen.getByText("receipt missing")).toBeTruthy();
    expect(screen.getAllByText("not given")).toHaveLength(2); // never a zero for an unknown amount
    expect(requests.map((r) => r.path)).toContain(`${BASE}/reconciliations?open_only=true`);
    expect(posts()).toEqual([]);
  });

  it.each([
    ["succeeded", "succeeded"],
    ["started", "started, not finished"],
  ])("does not call a %s run a failure, even with an older failure on record", async (outcome, words) => {
    routes[`GET ${BASE}/sync`] = () =>
      answer({
        providers: [
          state("razorpay", {
            last_run_at: "2026-12-12T10:00:00Z",
            last_outcome: outcome,
            last_error: "provider_unavailable",
          }),
        ],
        discrepancies: [],
      });
    await open();
    const card = within(screen.getByRole("region", { name: "Razorpay sync" }));
    expect(card.getByText(new RegExp(`· ${words}$`))).toBeTruthy();
    expect(card.queryByText(/failed|provider_unavailable/)).toBeNull();
  });

  const row = (over: object) => ({
    provider: "razorpay",
    stage: "bank_credit",
    settlement_ref: "po_1",
    receipt_id: null,
    basis: "line_sum",
    currency: "INR",
    provider_net_minor: 10000,
    receipt_total_minor: 500,
    diff_minor: null,
    class: "unreconcilable",
    computed_at: "2026-12-12T11:00:00Z",
    ...over,
  });

  it("gives no currency to a receipt total on an unreconcilable row", async () => {
    routes[`GET ${BASE}/reconciliations`] = () => answer({ reconciliations: [row({})] });
    await open();
    expect(screen.getByText("100.00 INR")).toBeTruthy(); // the lines' own net
    expect(screen.getByText("not shown: currency unknown")).toBeTruthy();
    expect(screen.queryByText("5.00 INR")).toBeNull();
  });

  it("never prints a null currency for mixed lines", async () => {
    routes[`GET ${BASE}/reconciliations`] = () =>
      answer({ reconciliations: [row({ currency: null, provider_net_minor: null })] });
    await open();
    expect(screen.getByText("not shown: currency unknown")).toBeTruthy();
    expect(screen.queryByText(/null|NaN/)).toBeNull();
  });

  it("says the data is unavailable when the sync read fails", async () => {
    routes[`GET ${BASE}/sync`] = () => answer({ error: "down" }, 503);
    render(<Settlements ctx={ctx} />);
    expect(await screen.findByText("Settlement data is unavailable.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Try again" })).toBeTruthy();
  });
});
