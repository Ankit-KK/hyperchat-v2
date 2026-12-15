// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, (...args: unknown[]) => Result>;
const fake = (names: string[], prefix = "") =>
  Object.fromEntries(
    names.map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name: prefix + name, args });
        return answers[prefix + name]!(...args);
      },
    ]),
  );
vi.mock("../lib/admin", async (original) => ({
  ...(await original<typeof import("../lib/admin")>()),
  invoices: fake(["list", "negative", "decide", "document", "balance", "setThreshold"]),
  partners: fake(["allAgencies", "verification"], "partners."),
}));
const stepUps: { expect: unknown }[] = [];
vi.mock("../lib/stepup", () => ({
  withStepUp: async (args: {
    send: (g: string | null) => Promise<Result>;
    expect: unknown;
    approve: (a: unknown) => Promise<boolean>;
  }) => {
    stepUps.push({ expect: args.expect });
    const approved = await args.approve({ ...(args.expect as object), params: { action: "approve" } });
    return approved
      ? args.send("grant-1")
      : { ok: false, error: { kind: "http", status: 403, error: "no", code: "x" } };
  },
  grantHeaders: () => ({}),
}));
const { Invoices } = await import("./invoices");

const invoice = (over: object = {}) => ({
  id: "inv1",
  currency: "INR",
  amount_minor: 1250050,
  invoice_number: "BT-001",
  invoice_date: "2026-12-01",
  state: "under_review",
  document_state: "clean",
  decision_reason: null,
  decided_at: null,
  created_at: "2026-12-02T10:00:00Z",
  agency_id: "g1",
  legal_name: "Bright Talent LLP",
  tax_id: "29ABCDE1234F1Z5",
  billing_address: "Bengaluru",
  scan: { outcome: "pass", reason: null, uri: false, attempts: 1 },
  ...over,
});
const names = () => calls.map((c) => c.name);
const recheck = vi.fn();
const draft = { admin: "u1", enforcement: "draft", recheck };
const active = { admin: "u1", enforcement: "active", recheck };
const assign = vi.fn();

beforeEach(() => {
  calls.length = 0;
  stepUps.length = 0;
  assign.mockReset();
  vi.stubGlobal("location", { ...window.location, assign });
  answers = {
    list: () => ok({ invoices: [invoice()] }),
    negative: () => ok({ agencies: [] }),
    decide: () => ok({ id: "inv1", state: "approved" }),
    document: () =>
      ok({ url: "https://acct.r2.cloudflarestorage.com/bucket/inv.pdf?X-Amz-Signature=s", expires_in: 60 }),
    balance: () =>
      ok({
        balance: [
          {
            currency: "INR",
            eligible_minor: 2000000,
            reserved_minor: 1250050,
            available_minor: 749950,
            threshold_minor: 500000,
          },
        ],
        thresholds: [
          {
            id: "t1",
            currency: "INR",
            minimum_minor: 500000,
            previous_minor: null,
            set_by: "u1",
            reason: "start",
            created_at: "2026-12-01T10:00:00Z",
          },
        ],
      }),
    setThreshold: () => ok({ balance: [], thresholds: [] }),
    "partners.allAgencies": () => ok({ agencies: [{ id: "g1", name: "Bright Talent", status: "active" }] }),
    "partners.verification": () =>
      ok({
        verified: false,
        events: [],
        payouts: { available: false, reason: "country_not_enabled", currencies: [] },
      }),
  };
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("agency invoices", () => {
  it("says when the list is cut at the API's 500 (it has no paging), and not before", async () => {
    answers.list = () =>
      ok({
        invoices: Array.from({ length: 500 }, (_, n) => invoice({ id: `inv${n}`, invoice_number: `N-${n}` })),
      });
    render(<Invoices ctx={draft} />);
    // One state is chosen (the default, submitted): only that older ones are not listed.
    expect(
      await screen.findByText(/newest 500 invoices in this state.*Older ones are not listed/),
    ).toBeTruthy();
    expect(screen.queryByText(/Choose one state/)).toBeNull();
    fireEvent.change(screen.getByLabelText("Show"), { target: { value: "all" } });
    expect(
      await screen.findByText(/newest 500 invoices, the most the API returns. Choose one state/),
    ).toBeTruthy();
    cleanup();
    answers.list = () => ok({ invoices: Array.from({ length: 499 }, (_, n) => invoice({ id: `inv${n}` })) });
    render(<Invoices ctx={draft} />);
    await vi.waitFor(() => expect(names()).toContain("list"));
    await vi.waitFor(() => expect(screen.getAllByRole("listitem").length).toBeGreaterThan(0));
    expect(screen.queryByText(/Showing the newest 500 invoices/)).toBeNull();
  }, 20_000); // about 1,000 rows rendered in jsdom: near the 5 s default under a parallel run

  it("approves only as a claim, saying it is not a payment, through agency.invoice.decide on that invoice", async () => {
    render(<Invoices ctx={active} />);
    const approve = await screen.findByRole("button", { name: "Approve as a claim (not a payment)…" });
    await act(async () => {
      fireEvent.click(approve);
    });
    expect(stepUps[0]!.expect).toEqual({ action: "agency.invoice.decide", target: "agency-invoice:inv1" });
    expect(
      screen.getByText(
        /Mark the invoice BT-001 of Bright Talent \(12500.50 INR\) as an approved claim. This is not a payment: nothing is paid to the agency/,
      ),
    ).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Approve with passkey" }));
    });
    expect(calls.find((c) => c.name === "decide")!.args).toEqual([
      "inv1",
      { action: "approve", reason: null },
      "grant-1",
    ]);
    expect(names().filter((n) => n === "list")).toHaveLength(2);
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("rejects only with a reason, and cannot start a review before the document passed its scan", async () => {
    answers.list = () =>
      ok({
        invoices: [
          invoice({
            state: "submitted",
            document_state: "quarantined",
            scan: { outcome: "pending", reason: null, uri: false, attempts: 0 },
          }),
        ],
      });
    render(<Invoices ctx={draft} />);
    expect((await screen.findByRole("button", { name: "Start the review…" })).matches(":disabled")).toBe(
      true,
    );
    expect(screen.queryByRole("button", { name: "Download the PDF" })).toBeNull();
    expect(screen.getByRole("button", { name: "Reject…" }).matches(":disabled")).toBe(true);
    fireEvent.change(screen.getByLabelText("Reason (required to reject or invalidate)"), {
      target: { value: "wrong amount" },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Reject…" }));
    });
    expect(
      screen.getByText(/the amount it reserved goes back to the agency's available balance. No money moves/),
    ).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm and send" }));
    });
    expect(calls.find((c) => c.name === "decide")!.args).toEqual([
      "inv1",
      { action: "reject", reason: "wrong amount" },
      null,
    ]);
  });

  it("downloads the PDF through its signed address, never showing it in the page, and warns about links", async () => {
    answers.list = () =>
      ok({ invoices: [invoice({ scan: { outcome: "pass", reason: null, uri: true, attempts: 1 } })] });
    render(<Invoices ctx={draft} />);
    expect(await screen.findByText("This PDF contains links. Do not follow them.")).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Download the PDF" }));
    });
    expect(assign).toHaveBeenCalledWith(
      "https://acct.r2.cloudflarestorage.com/bucket/inv.pdf?X-Amz-Signature=s",
    );
    expect(document.querySelector("iframe, embed, object")).toBeNull();
  });

  it("sets a threshold in minor units, saying it only controls when an invoice may be submitted", async () => {
    render(<Invoices ctx={active} />);
    await screen.findByRole("option", { name: /Bright Talent/ }); // the agency list must have loaded first
    fireEvent.change(screen.getByLabelText("Agency"), { target: { value: "g1" } });
    expect(await screen.findByText(/INR: available 7499.50 INR/)).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Minimum balance to invoice"), { target: { value: "5000.25" } });
    fireEvent.change(screen.getByLabelText("Reason (required)"), { target: { value: "policy" } });
    await act(async () => {
      fireEvent.submit(screen.getByRole("button", { name: "Set the threshold…" }).closest("form")!);
    });
    expect(stepUps[0]!.expect).toEqual({ action: "agency.invoice_threshold.set", target: "agency:g1" });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Approve with passkey" }));
    });
    expect(calls.find((c) => c.name === "setThreshold")!.args).toEqual([
      "g1",
      { currency: "INR", minimum_minor: 500025, reason: "policy" },
      "grant-1",
    ]);
  });

  it("says what a threshold does before it is sent", async () => {
    render(<Invoices ctx={draft} />);
    await screen.findByRole("option", { name: /Bright Talent/ }); // the agency list must have loaded first
    fireEvent.change(screen.getByLabelText("Agency"), { target: { value: "g1" } });
    await screen.findByText(/INR: available/);
    fireEvent.change(screen.getByLabelText("Minimum balance to invoice"), { target: { value: "100" } });
    fireEvent.change(screen.getByLabelText("Reason (required)"), { target: { value: "policy" } });
    await act(async () => {
      fireEvent.submit(screen.getByRole("button", { name: "Set the threshold…" }).closest("form")!);
    });
    const panel = within(screen.getByRole("region", { name: "Confirm this change" }));
    expect(
      panel.getByText(
        /to 100.00 INR \(10000 in minor units\). It only controls when the agency may submit an invoice; it moves no money and pays nothing/,
      ),
    ).toBeTruthy();
  });

  it("flags a negative balance, and says a failed read could not be loaded", async () => {
    answers.negative = () =>
      ok({
        agencies: [
          { agency_id: "g1", currency: "INR", eligible_minor: 0, reserved_minor: 100, available_minor: -100 },
        ],
      });
    answers.list = () => ({ ok: false, error: { kind: "network", error: "x" } });
    render(<Invoices ctx={draft} />);
    expect(await screen.findByText(/Negative available balance: Bright Talent -1.00 INR/)).toBeTruthy();
    expect(screen.getByText("Could not be loaded. Try again.")).toBeTruthy();
  });
});
