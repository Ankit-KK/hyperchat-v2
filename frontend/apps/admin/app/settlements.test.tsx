// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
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
    expect(screen.getByText(/does not say whether the sync unit is switched on/)).toBeTruthy();
    expect(screen.getByText("123.45 USD")).toBeTruthy();
    expect(screen.getByText("receipt missing")).toBeTruthy();
    expect(screen.getAllByText("not given")).toHaveLength(2); // never a zero for an unknown amount
    expect(requests.map((r) => r.path)).toContain(`${BASE}/reconciliations?open_only=true`);
    expect(posts()).toEqual([]);
  });

  it("asks for the passkey before a sync even in draft, and sends nothing without it", async () => {
    let first = true;
    routes[`POST ${BASE}/sync`] = () =>
      first
        ? ((first = false),
          answer(
            {
              error: "Approve this action with your passkey",
              code: null,
              reason: "step_up_required",
              step_up: {
                action: "ledger.settlement.sync",
                target: "settlement-sync:razorpay",
                params: { provider: "razorpay" },
              },
            },
            403,
          ))
        : answer({ result: "requested" }, 202);
    await open();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Request a Razorpay sync…" }));
    });
    expect(await screen.findByRole("button", { name: "Approve with passkey" })).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    });
    expect(posts()).toHaveLength(1); // only the refused first try
    expect(screen.queryByText(/Sync requested/)).toBeNull();
  });

  it("checks a file without storing it", async () => {
    routes[`POST ${BASE}/import`] = () =>
      answer({ result: "preview", rows: 3, sha256: "a".repeat(64), writes: false });
    await open();
    const file = new File(["a,b\n"], "report.csv", { type: "text/csv" });
    fireEvent.change(screen.getByLabelText("Report file (up to 10 MB)"), { target: { files: [file] } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Check the file" }));
    });
    expect(screen.getByText("Checked: 3 rows can be read. Nothing was stored.")).toBeTruthy();
    expect(posts()[0]!.path).toBe(
      `${BASE}/import?provider=razorpay&amount_unit=minor&filename=report.csv&dry_run=true`,
    );
  });

  it("says the data is unavailable when the sync read fails", async () => {
    routes[`GET ${BASE}/sync`] = () => answer({ error: "down" }, 503);
    render(<Settlements ctx={ctx} />);
    expect(await screen.findByText("Settlement data is unavailable.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Try again" })).toBeTruthy();
  });
});
