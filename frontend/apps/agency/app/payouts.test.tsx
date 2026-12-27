// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { payoutNotice, paymentLine } from "../lib/payouts";

/** Payout status and paid invoices in the portal, with only the network mocked (the real client and screens run). */
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: vi.fn() }) }));
const asked: string[] = [];
let routes: Record<string, () => unknown>;
vi.stubGlobal("fetch", async (input: string | URL, init?: RequestInit) => {
  const path = new URL(String(input)).pathname;
  asked.push(`${init?.method ?? "GET"} ${path}`);
  const body = routes[path]?.() ?? { error: `no route ${path}` };
  return new Response(JSON.stringify(body), {
    status: routes[path] ? 200 : 404,
    headers: { "content-type": "application/json" },
  });
});
const { Portal } = await import("./portal");

const who = {
  account: { id: "a1", email: "owner@bright.example", role: "owner" },
  agency: { id: "g1", name: "Bright Talent", status: "active" },
  session_expires_at: "2026-12-30T00:00:00Z",
  csrf_token: "c",
};
const dashboard = (reason: string, currencies: string[] = []) => ({
  agency: who.agency,
  invitations: { active: 0, redeemed: 0, closed: 0, expired: 0, revoked: 0, total: 0 },
  affiliations: { pending: 0, active: 0, closed: 0, total: 0 },
  payouts: { available: reason === "ok", reason, currencies },
});
const invoice = (over: object = {}) => ({
  id: "inv1",
  currency: "INR",
  amount_minor: 1250050,
  invoice_number: "BT-001",
  invoice_date: "2026-12-01",
  state: "paid",
  document_state: "clean",
  decision_reason: null,
  decided_at: null,
  created_at: "2026-12-02T10:00:00Z",
  payment: { paid_on: "2026-12-09", method: "bank_transfer", reference: "UTR-123" },
  ...over,
});

beforeEach(() => {
  asked.length = 0;
  routes = {
    "/api/v1/agency/auth/session": () => who,
    "/api/v1/agency/dashboard": () => dashboard("country_not_enabled"),
    "/api/v1/agency/invoices": () => ({
      balance: [
        {
          currency: "INR",
          eligible_minor: 0,
          reserved_minor: 0,
          available_minor: 0,
          threshold_minor: null,
          paid_minor: 1250050,
        },
      ],
      invoices: [invoice()],
    }),
  };
});
afterEach(cleanup);

describe("payout status on the overview", () => {
  it.each([
    [
      "country_not_enabled",
      [],
      /Payments are not yet available in your country\. You can still submit invoices/,
    ],
    [
      "unverified",
      [],
      /has not verified your agency's payment details yet.*cannot approve or pay them until it has/,
    ],
    ["ok", ["INR"], /set up for payouts in INR\..*never pays you/],
  ])("tells an agency whose reason is %s in plain words", async (reason, currencies, expected) => {
    routes["/api/v1/agency/dashboard"] = () => dashboard(reason, currencies);
    render(<Portal />);
    expect((await screen.findByRole("region", { name: "Payments" })).textContent).toMatch(expected);
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("says nothing about payments when the API sends no payout answer", async () => {
    routes["/api/v1/agency/dashboard"] = () => ({ ...dashboard("ok"), payouts: undefined });
    render(<Portal />);
    await screen.findByText(/Counts only/);
    expect(screen.queryByRole("region", { name: "Payments" })).toBeNull();
  });

  it("never says payments are switched on, and shows no identity or payment-detail field", () => {
    for (const reason of ["ok", "country_not_enabled", "unverified", "not_found"]) {
      const text = payoutNotice({ available: reason === "ok", reason, currencies: ["INR"] })!;
      expect(text).not.toMatch(/switched on|enabled|PAN|identity|hash|account number/i);
    }
    expect(payoutNotice(undefined)).toBeNull();
  });
});

describe("a paid invoice", () => {
  it("shows its state, date, method and reference, and what was paid in the balance", async () => {
    render(<Portal />);
    await screen.findByRole("region", { name: "Payments" });
    fireEvent.click(screen.getByRole("button", { name: "Invoices" }));
    expect(await screen.findByText(paymentLine(invoice().payment))).toBeTruthy();
    expect(screen.getByText(/BT-001 · 2026-12-01 · 12500.50 INR · paid/)).toBeTruthy();
    expect(screen.getByText(/, paid 12500.50 INR\)/)).toBeTruthy();
    expect(paymentLine(invoice().payment)).toBe("Paid on 2026-12-09 by bank transfer, reference UTR-123");
  });

  it("shows no payment line for an approved invoice, which is still only a claim", async () => {
    routes["/api/v1/agency/invoices"] = () => ({
      balance: [],
      invoices: [invoice({ state: "approved", payment: null })],
    });
    render(<Portal />);
    await screen.findByRole("region", { name: "Payments" });
    fireEvent.click(screen.getByRole("button", { name: "Invoices" }));
    expect(await screen.findByText(/BT-001 · 2026-12-01 · 12500.50 INR · approved as a claim/)).toBeTruthy();
    expect(screen.queryByText(/Paid on/)).toBeNull();
    await act(async () => {});
    await waitFor(() => expect(asked).toContain("GET /api/v1/agency/invoices"));
  });
});
