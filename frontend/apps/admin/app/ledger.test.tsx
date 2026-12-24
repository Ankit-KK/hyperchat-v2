// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/** The shadow ledger view with only the network mocked: the real admin client and screens run. */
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
const { Operations } = await import("./operations");

const ctx = { admin: "u1", enforcement: "draft", recheck: vi.fn() };
const creator = { id: "s1", slug: "tsukii", name: "Tsukii", status: "active" };
const summary = {
  mode: "shadow",
  streamer_id: "s1",
  as_of: "2026-12-09T10:00:00Z",
  basis: "ledger balance before payout blocks and exclusions",
  payout_blocks: [
    { scope: "creator", reason: "gate_closed", count: 1 },
    { scope: "donation", reason: "chargeback_open", count: 2 },
  ],
  payout_gate: [
    { provider: "razorpay", ok: true, reasons: [] as string[] },
    { provider: "stripe", ok: false, reasons: ["monitor_stale", "no_reconciler"] },
  ],
  excluded_reason: "fx_unreconciled",
  eligible_net_inr_paise: 1000000,
  reserved_inr_paise: 50000,
  adjustments_inr_paise: 0,
  instructed_before_inr_paise: 100000,
  balance_inr_paise: 850000,
  retained_platform_inr_paise: 120000,
  waived_inr_paise: 0,
  held_inr_paise: 30000,
  totals: [
    { entry_kind: "creator_entitlement", component: "creator", entries: 12, amount_inr_paise: 1200000 },
    { entry_kind: "component_reversal", component: "creator", entries: 1, amount_inr_paise: 20000 },
  ],
  unsettled_fx: 2,
};
const entry = (id: number, over: object = {}) => ({
  id,
  donation_id: `d${id}`,
  streamer_id: "s1",
  entry_kind: "creator_entitlement",
  component: "creator",
  currency: "INR",
  amount_minor: 1000,
  amount_inr_paise: 1000,
  provider: "razorpay",
  source_version: 0,
  fee_bp: 1100,
  tds_bp: 0,
  rate_bp: null,
  posted_at: "2026-12-08T10:00:00Z",
  ...over,
});
const ledgerPaths = () => requests.map((r) => r.path).filter((p) => p.startsWith("/api/v1/admin/ledger"));

beforeEach(() => {
  requests.length = 0;
  routes = {
    "GET /api/v1/admin/creators": () => answer({ total: 1, creators: [creator] }),
    "GET /api/v1/admin/email-deliveries": () =>
      answer({ total: 0, attention: { failed: 0, expired: 0, unknown: 0 }, deliveries: [] }),
    "GET /api/v1/admin/ledger/creators/s1/summary": () => answer(summary),
    "GET /api/v1/admin/ledger/entries": () =>
      answer({
        mode: "shadow",
        limit: 50,
        offset: 0,
        entries: [entry(2), entry(1, { currency: "USD", amount_minor: 100, provider: "stripe" })],
      }),
    "GET /api/v1/admin/ledger/fx": () =>
      answer({
        mode: "shadow",
        limit: 50,
        unsettled_count: 1,
        unsettled_inr_paise: 8907,
        records: [
          {
            donation_id: "d1",
            streamer_id: "s1",
            currency: "USD",
            amount_minor: 100,
            amount_inr_paise: 8907,
            exchange_rate_inr: 89.074,
            rate_date: "2026-12-05",
            rate_source: "frankfurter_ecb",
            recorded_at: "2026-12-06T10:00:00Z",
            settled: false,
          },
          {
            donation_id: "d2",
            streamer_id: "s1",
            currency: "USD",
            amount_minor: 200,
            amount_inr_paise: 17814,
            exchange_rate_inr: 89.07,
            rate_date: "2026-12-04",
            rate_source: "frankfurter_ecb",
            recorded_at: "2026-12-05T10:00:00Z",
            settled: true,
          },
        ],
      }),
  };
});
afterEach(cleanup);

async function open() {
  render(<Operations ctx={ctx} />);
  fireEvent.click(screen.getByRole("button", { name: "Ledger (shadow)" }));
  return screen.findByText(/Shadow ledger\. These are records of what HyperChat calculated, not payments/);
}
const pick = async () => {
  const select = await screen.findByLabelText("Creator");
  await screen.findByRole("option", { name: "Tsukii (/tsukii)" });
  fireEvent.change(select, { target: { value: "s1" } });
};

describe("ledger (shadow)", () => {
  it("says nothing is paid, and shows a creator's balance and totals with the unsettled FX", async () => {
    await open();
    await pick();
    expect(await screen.findByText(/\(not paid\)/)).toBeTruthy();
    expect(screen.getByText("8500.00 INR")).toBeTruthy();
    expect(screen.getByText(/held 300.00 INR/)).toBeTruthy();
    expect(screen.getByText("Creator entitlement")).toBeTruthy();
    expect(screen.getByText("Reversal (refund or dispute)")).toBeTruthy();
    expect(screen.getByText(/2 provisional FX records not yet settled/)).toBeTruthy();
    expect(screen.getByText(/Ledger balance before payout blocks and exclusions/)).toBeTruthy();
    expect(screen.getByText("Creator block: gate closed (1)")).toBeTruthy();
    expect(screen.getByText("Donation block: chargeback open (2)")).toBeTruthy();
    expect(
      screen.getByText(
        /would exclude this creator: a foreign-currency donation of the creator does not match/,
      ),
    ).toBeTruthy();
    expect(ledgerPaths()).toEqual(["/api/v1/admin/ledger/creators/s1/summary"]);
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it.each([
    ["payout_gate_closed", /the payout gate of a provider the creator was paid through is closed/],
    ["payout_block", /a payout block is in force for the creator/],
  ])("explains the batch close's reason %s", async (excluded_reason, text) => {
    routes["GET /api/v1/admin/ledger/creators/s1/summary"] = () => answer({ ...summary, excluded_reason });
    await open();
    await pick();
    expect(await screen.findByText(text)).toBeTruthy();
    expect(screen.queryByText(/No payout batch can close now/)).toBeNull(); // one provider's gate is open
  });

  it("says why no batch can close while every provider's gate is closed", async () => {
    const payout_gate = summary.payout_gate.map((g) => ({ ...g, ok: false, reasons: ["monitor_stale"] }));
    routes["GET /api/v1/admin/ledger/creators/s1/summary"] = () =>
      answer({ ...summary, excluded_reason: null, payout_gate });
    await open();
    await pick();
    expect(await screen.findByText(/No payout batch can close now/)).toHaveProperty(
      "textContent",
      "No payout batch can close now: the payout gate is closed for every provider (razorpay: monitor stale; stripe: monitor stale).",
    );
  });

  it("lists entries newest first with the exact filters, a foreign amount beside the rupees, and no payment id", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Entries" }));
    expect(await screen.findAllByText("Creator entitlement (creator)")).toHaveLength(2);
    expect(screen.getByText("10.00 INR (1.00 USD)")).toBeTruthy();
    expect(ledgerPaths()).toEqual(["/api/v1/admin/ledger/entries?limit=50&offset=0"]);
    expect(screen.queryByText(/pay_/)).toBeNull();
    requests.length = 0;
    fireEvent.change(screen.getByLabelText("Kind"), { target: { value: "tds_withheld" } });
    fireEvent.change(screen.getByLabelText("From (UTC date)"), { target: { value: "2026-12-01" } });
    fireEvent.change(screen.getByLabelText("To (UTC date)"), { target: { value: "2026-12-08" } });
    await waitFor(() =>
      expect(ledgerPaths().at(-1)).toBe(
        "/api/v1/admin/ledger/entries?limit=50&offset=0&kind=tds_withheld&date_from=2026-12-01T00%3A00%3A00Z&date_to=2026-12-08T23%3A59%3A59Z",
      ),
    );
  });

  it("filters by creator, and pages by 50", async () => {
    routes["GET /api/v1/admin/ledger/entries"] = () =>
      answer({
        mode: "shadow",
        limit: 50,
        offset: 0,
        entries: Array.from({ length: 50 }, (_, i) => entry(i + 1)),
      });
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Entries" }));
    await pick();
    await waitFor(() =>
      expect(ledgerPaths().at(-1)).toBe("/api/v1/admin/ledger/entries?limit=50&offset=0&streamer_id=s1"),
    );
    fireEvent.click(await screen.findByRole("button", { name: /Next/ }));
    await waitFor(() =>
      expect(ledgerPaths().at(-1)).toBe("/api/v1/admin/ledger/entries?limit=50&offset=50&streamer_id=s1"),
    );
  });

  it("refuses a range that runs backwards before asking the API", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Entries" }));
    await screen.findAllByText("Creator entitlement (creator)");
    requests.length = 0;
    fireEvent.change(screen.getByLabelText("From (UTC date)"), { target: { value: "2026-12-09" } });
    fireEvent.change(screen.getByLabelText("To (UTC date)"), { target: { value: "2026-12-01" } });
    expect(await screen.findByRole("alert")).toHaveProperty(
      "textContent",
      "The first date is after the last date.",
    );
    expect(ledgerPaths().filter((p) => p.includes("date_to=2026-12-01"))).toEqual([]); // never sent
  });

  it("shows the unsettled FX count and each record settled or not", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: "FX records" }));
    expect(await screen.findByText(/Unsettled: 1 provisional record, 89.07 INR/)).toBeTruthy();
    expect(screen.getByText(/Unsettled · 1.00 USD → 89.07 INR at 89.074/)).toBeTruthy();
    expect(screen.getByText(/Settled · 2.00 USD → 178.14 INR at 89.07/)).toBeTruthy();
    expect(ledgerPaths()).toEqual(["/api/v1/admin/ledger/fx?limit=50"]);
  });

  it("shows the API's refusal in its own words", async () => {
    routes["GET /api/v1/admin/ledger/entries"] = () =>
      answer({ error: "Only an active administrator can read the ledger", code: "not_authorized" }, 403);
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Entries" }));
    expect(await screen.findByText("Only an active administrator can read the ledger")).toBeTruthy();
  });

  it("only ever reads: no request but GET, and no button that pays or changes anything", async () => {
    await open();
    for (const name of ["Entries", "FX records", "Creator balance"])
      fireEvent.click(screen.getByRole("button", { name }));
    await screen.findByLabelText("Creator");
    expect(requests.every((r) => r.method === "GET")).toBe(true);
    for (const b of within(screen.getByRole("region", { name: "Ledger" })).getAllByRole("button"))
      expect(b.textContent).not.toMatch(/pay|approve|reject|void|submit|send/i);
  });
});
