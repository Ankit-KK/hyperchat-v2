// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import axe from "axe-core";
import { createHash } from "node:crypto";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { indianSeconds, signedDocuments } from "../lib/transfers";

/** Agency transfers (clearance, evidence, reports, decisions), with only the network mocked. */
type Answer = { status: number; body: unknown };
const requests: { method: string; path: string; body: unknown; headers: Headers }[] = [];
let routes: Record<string, () => Answer>;
const answer = (body: unknown, status = 200): Answer => ({ status, body });
vi.stubGlobal("fetch", async (input: string | URL, init?: RequestInit) => {
  const url = new URL(String(input));
  const method = init?.method ?? "GET";
  requests.push({
    method,
    path: url.pathname + url.search,
    body: init?.body ? JSON.parse(String(init.body)) : undefined,
    headers: new Headers(init?.headers),
  });
  const route = routes[`${method} ${url.pathname}`];
  const { status, body } = route ? route() : answer({ error: `no route ${method} ${url.pathname}` }, 404);
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
});

const { Invoices } = await import("./invoices");
const { describe: words } = await import("./approval");

const active = { admin: "u1", enforcement: "active", recheck: vi.fn() };
const draft = { ...active, enforcement: "draft" };
const posts = () => requests.filter((r) => r.method === "POST");
const SHA = "a".repeat(64);
const invoice = (over: object = {}) => ({
  id: "inv1",
  currency: "INR",
  amount_minor: 1250050,
  invoice_number: "BT-001",
  invoice_date: "2026-12-01",
  state: "approved",
  document_state: "clean",
  decision_reason: null,
  decided_at: null,
  created_at: "2026-12-02T10:00:00Z",
  agency_id: "g1",
  legal_name: "Bright Talent LLP",
  tax_id: null,
  billing_address: "Bengaluru",
  scan: null,
  payment: null,
  voided_payment: null,
  clearance: null,
  exception: null,
  ...over,
});
const sign = {
  invoice_number: "BT-001",
  agency: "g1",
  amount_minor: 1250050,
  currency: "INR",
  payee_verification: "v2",
};
const event = (over: object = {}) => ({
  id: "v2",
  action: "verified",
  legal_name: "Bright Talent LLP",
  payout_method: "bank_transfer",
  account_last4: null,
  bank_code: "HDFC0001",
  ...over,
});
const report = (over: object = {}) => ({
  id: "x1",
  invoice_id: "inv1",
  agency_id: "g1",
  currency: "INR",
  amount_minor: 1250050,
  reference: "UTR9",
  paid_on: "2026-12-09",
  transferred_at: null,
  documents: [{ kind: "bank_receipt", sha256: SHA, name: "receipt.pdf" }],
  authorization: "none",
  failed_checks: ["not_cleared"],
  other_invoice_ids: [],
  corrects: null,
  corrected_by: null,
  payment_id: null,
  reason: "Seen on the statement",
  actor_user_id: "u1",
  recorded_at: "2026-12-10T10:00:00+00:00",
  resolution: null,
  ...over,
});
let invoiceList: object[];
let exceptions: object[];
let more: boolean;
let events: object[];
let checked: object;

beforeEach(() => {
  requests.length = 0;
  invoiceList = [invoice()];
  exceptions = [];
  more = false;
  events = [event()];
  checked = { result: "not_cleared", sign };
  routes = {
    "GET /api/v1/admin/agency-invoices": () => answer({ invoices: invoiceList, total: invoiceList.length }),
    "GET /api/v1/admin/agency-invoices/negative-balances": () => answer({ agencies: [] }),
    "GET /api/v1/admin/agencies": () =>
      answer({ agencies: [{ id: "g1", name: "Bright Talent", status: "active", country_code: "IN" }] }),
    "GET /api/v1/admin/agencies/g1/verification": () =>
      answer({ verified: true, events, payouts: { available: true, reason: "ok", currencies: ["INR"] } }),
    "GET /api/v1/admin/agency-invoices/inv1/clearance": () => answer(checked),
    "GET /api/v1/admin/agency-transfer-exceptions": () => answer({ exceptions, more }),
  };
});
afterEach(cleanup);

const show = async (ctx = draft) => {
  render(<Invoices ctx={ctx} />);
  await screen.findByText("BT-001");
};
const press = (name: string | RegExp) =>
  act(async () => fireEvent.click(screen.getByRole("button", { name })));
const type = (label: string, value: string, scope: HTMLElement = document.body) =>
  fireEvent.change(within(scope).getByLabelText(label), { target: { value } });
/** Choose files and wait until their fingerprints are computed and listed. */
const attach = async (scope: HTMLElement, ...files: File[]) => {
  fireEvent.change(within(scope).getByLabelText("Evidence files"), { target: { files } });
  await within(scope).findByText(files[0]!.name);
};
const receipt = () => new File(["paid"], "receipt.pdf");
const sent = {
  amount_minor: 1250050,
  currency: "INR",
  reference: "UTR9",
  documents: [{ kind: "bank_receipt", sha256: createHash("sha256").update("paid").digest("hex") }],
};
const asks = (action: string, target: string, params: object) =>
  answer({ error: "Approve it", reason: "step_up_required", step_up: { action, target, params } }, 403);

describe("transfer evidence", () => {
  it("reads the typed time as Indian time, whatever the computer's zone", () => {
    expect(indianSeconds("2027-01-02T05:30")).toBe(Date.UTC(2027, 0, 2, 0, 0) / 1000);
    expect(indianSeconds("")).toBeNull();
  });
  it("signs the documents without their names, sorted by kind and then fingerprint", () => {
    const d = (kind: string, sha256: string) => ({ kind, sha256, name: "n" });
    expect(signedDocuments([d("other", "b"), d("fira", "c"), d("other", "a")])).toEqual([
      { kind: "fira", sha256: "c" },
      { kind: "other", sha256: "a" },
      { kind: "other", sha256: "b" },
    ]);
  });

  it("sends the time and the documents with a payment, and drops a file chosen twice", async () => {
    routes["POST /api/v1/admin/agency-invoices/inv1/payment"] = () =>
      answer({ id: "inv1", state: "paid", payment_id: "p1" }, 201);
    await show();
    const form = screen.getByRole("form", { name: "Record a payment of the invoice BT-001" });
    expect(within(form).getByText(/will be recorded as an exception/)).toBeTruthy();
    type("Paid on", "2026-12-09", form);
    type("Bank reference", "UTR-1", form);
    type("Time shown by the bank (Indian time)", "2026-12-09T14:05", form);
    await attach(form, receipt(), new File(["paid"], "copy.pdf"));
    await press("Record the payment…");
    expect(screen.getByText(/reference 'UTR-1'. Evidence: bank_receipt \(fingerprint/)).toBeTruthy();
    await press("Confirm and send");
    const body = posts()[0]!.body as { documents: object[] };
    expect(posts()[0]).toMatchObject({ body: { transferred_at: Date.UTC(2026, 11, 9, 8, 35) / 1000 } });
    expect(body.documents).toEqual([
      { kind: "bank_receipt", sha256: expect.stringMatching(/^[0-9a-f]{64}$/), name: "receipt.pdf" },
    ]);
  });

  it("asks for the time or the tick, and for a file, before anything is sent", async () => {
    await show();
    const form = screen.getByRole("form", { name: "Record a payment of the invoice BT-001" });
    type("Paid on", "2026-12-09", form);
    type("Bank reference", "UTR-1", form);
    await press("Record the payment…");
    expect(screen.getByRole("alert").textContent).toBe(
      "Give the time the bank's evidence shows, or tick that it shows none.",
    );
    fireEvent.click(within(form).getByLabelText("The evidence shows no time"));
    await press("Record the payment…");
    expect(screen.getByRole("alert").textContent).toBe("Choose at least one evidence file.");
    expect(posts()).toEqual([]);
  });
});

describe("the exception warning on a payment form", () => {
  const cleared = invoice({
    clearance: {
      valid_from: "2026-12-09T08:00:00+00:00",
      ends_at: "2026-12-10T08:00:00+00:00",
      end: "expired",
    },
  });
  const warned = () => screen.queryByText(/will be recorded as an exception/) !== null;
  const open = async (ctx: typeof draft) => {
    invoiceList = [cleared];
    await show(ctx);
    return screen.getByRole("form", { name: "Record a payment of the invoice BT-001" });
  };
  it.each([
    ["inside the clearance", "2026-12-09T14:05", false],
    ["before it", "2026-12-09T09:00", true],
    ["after it", "2026-12-11T09:00", true],
  ])("follows the typed time: %s", async (_, time, expected) => {
    const form = await open(active);
    type("Time shown by the bank (Indian time)", time, form);
    expect(warned()).toBe(expected);
  });
  it("warns when the evidence shows no time, and in draft, where nothing is signed", async () => {
    const form = await open(active);
    fireEvent.click(within(form).getByLabelText("The evidence shows no time"));
    expect(warned()).toBe(true);
    cleanup();
    const second = await open(draft);
    type("Time shown by the bank (Indian time)", "2026-12-09T14:05", second);
    expect(warned()).toBe(true);
  });
});

/** An "ok" answer with a clearance that ends so many milliseconds from now. */
const okFor = (ms: number) => {
  const ends_at = new Date(Date.now() + ms).toISOString();
  return {
    result: "ok",
    sign,
    clearance: {
      valid_from: "2026-12-09T08:00:00+00:00",
      valid_until: ends_at,
      ends_at,
      bank_remark: "HC0123",
    },
  };
};
const goAhead = () => screen.queryByText(/The transfer may be made now/);

describe("the go-ahead does not stay on screen", () => {
  it("after a second check that fails", async () => {
    checked = okFor(3_600_000);
    await show();
    await press("Check the clearance…");
    expect(goAhead()).toBeTruthy();
    routes["GET /api/v1/admin/agency-invoices/inv1/clearance"] = () => answer({ error: "Down" }, 500);
    await press("Check again (right before the transfer)");
    expect(goAhead()).toBeNull();
  });

  it("after a transfer is reported for the invoice", async () => {
    checked = okFor(3_600_000);
    routes["POST /api/v1/admin/agency-invoices/inv1/transfer-report"] = () => answer({ id: "x2" }, 201);
    await show();
    await press("Check the clearance…");
    fireEvent.click(screen.getByText("Report a transfer that happened…"));
    const form = screen.getByRole("form", { name: "Report a transfer for the invoice BT-001" });
    type("Day of the transfer", "2026-12-09", form);
    type("Bank reference", "UTR9", form);
    type("Reason (one line)", "Seen", form);
    fireEvent.click(within(form).getByLabelText("The evidence shows no time"));
    await attach(form, receipt());
    await press("Report the transfer…");
    expect(await screen.findByText(/Transfer reported/)).toBeTruthy();
    expect(goAhead()).toBeNull();
  });

  it("after the agency's verification is revoked further down the page", async () => {
    checked = okFor(3_600_000);
    routes["POST /api/v1/admin/agencies/g1/verification"] = () => answer({ error: "Not now" }, 409);
    await show();
    await press("Check the clearance…");
    expect(goAhead()).toBeTruthy();
    type("Agency", "g1");
    await screen.findByRole("button", { name: "Revoke the verification…" });
    type("Reason (required to revoke)", "Account closed");
    await press("Revoke the verification…");
    expect(await screen.findByText("Not now")).toBeTruthy();
    expect(goAhead()).toBeNull();
  });

  it("after the PC slept past the clearance", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"] });
    try {
      checked = okFor(3_600_000);
      render(<Invoices ctx={draft} />);
      await act(() => vi.advanceTimersByTimeAsync(0));
      await press("Check the clearance…");
      await act(() => vi.advanceTimersByTimeAsync(0));
      expect(goAhead()).toBeTruthy();
      vi.setSystemTime(Date.now() + 7_200_000); // the clock moves, the timers did not run
      await act(() => vi.advanceTimersByTimeAsync(1_000));
      expect(goAhead()).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("once the bank's minute no longer fits in the clearance", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"] });
    try {
      checked = okFor(120_000);
      render(<Invoices ctx={draft} />);
      await act(() => vi.advanceTimersByTimeAsync(0));
      await press("Check the clearance…");
      await act(() => vi.advanceTimersByTimeAsync(0));
      expect(goAhead()).toBeTruthy();
      await act(() => vi.advanceTimersByTimeAsync(61_000));
      expect(goAhead()).toBeNull();
      expect(screen.getByText(/Do not make the transfer\. The clearance ended/)).toBeTruthy();
      expect(screen.queryByText(/remark field|Valid until/)).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });
});

/** The success notice stays on the page: it must not carry what only a current "ok" or "wait" may show. */
describe("after signing, a later answer leaves no remark and no end time on the page", () => {
  const anywhere = () => document.body.textContent!.match(/HC0123|Valid until/);
  const sign1 = async () => {
    checked = { result: "not_cleared", sign };
    routes["POST /api/v1/admin/agency-invoices/inv1/clearance"] = () => {
      checked = okFor(3_600_000);
      return answer((checked as ReturnType<typeof okFor>).clearance, 201);
    };
    await press("Check the clearance…");
    await press("Clear one transfer…");
    await act(async () => {
      if (vi.isFakeTimers()) await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getByText(/bank's remark field: HC0123\. Valid until/)).toBeTruthy();
  };

  it.each([
    ["a refusal", () => answer({ ...okFor(3_600_000), result: "payment_recorded" })],
    ["an error", () => answer({ error: "Down" }, 500)],
  ])("when Check again answers with %s", async (_, later) => {
    await show();
    await sign1();
    routes["GET /api/v1/admin/agency-invoices/inv1/clearance"] = later;
    await press(/^Check (the clearance|again)/);
    expect(anywhere()).toBeNull();
  });

  it("when the agency's verification is revoked further down the page", async () => {
    routes["POST /api/v1/admin/agencies/g1/verification"] = () => answer({ error: "Not now" }, 409);
    await show();
    await sign1();
    type("Agency", "g1");
    await screen.findByRole("button", { name: "Revoke the verification…" });
    type("Reason (required to revoke)", "Account closed");
    await press("Revoke the verification…");
    expect(await screen.findByText("Not now")).toBeTruthy();
    expect(anywhere()).toBeNull();
  });

  it("when the clearance ends while the page is open", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"] });
    try {
      render(<Invoices ctx={draft} />);
      await act(() => vi.advanceTimersByTimeAsync(0));
      await sign1();
      await act(() => vi.advanceTimersByTimeAsync(3_600_000));
      expect(anywhere()).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("files chosen while other fields are being filled", () => {
  it("keeps what was typed and removed during the fingerprinting", async () => {
    await show();
    const form = screen.getByRole("form", { name: "Record a payment of the invoice BT-001" });
    await attach(form, receipt());
    fireEvent.change(within(form).getByLabelText("Evidence files"), {
      target: { files: [new File(["second"], "second.pdf")] },
    });
    type("Time shown by the bank (Indian time)", "2026-12-09T14:05", form);
    fireEvent.click(within(form).getByRole("button", { name: "Remove receipt.pdf" }));
    await within(form).findByText("second.pdf");
    expect(within(form).queryByText("receipt.pdf")).toBeNull();
    expect(
      (within(form).getByLabelText("Time shown by the bank (Indian time)") as HTMLInputElement).value,
    ).toBe("2026-12-09T14:05");
  });
});

describe("clearance", () => {
  it("shows the bank details of the signed verification and asks for the passkey in draft too", async () => {
    routes["POST /api/v1/admin/agency-invoices/inv1/clearance"] = () =>
      answer(
        {
          error: "Approve it",
          reason: "step_up_required",
          step_up: { action: "agency.invoice.clear", target: "agency-invoice:inv1", params: sign },
        },
        403,
      );
    await show();
    await press("Check the clearance…");
    expect(await screen.findByText(/Do not make the transfer\./)).toBeTruthy();
    expect(screen.getByText(/no account digits recorded, bank code HDFC0001/)).toBeTruthy();
    await press("Clear one transfer…");
    expect(
      await screen.findByText(
        /Allow one transfer of 12500.50 INR for the invoice BT-001 of the agency g1, to Bright Talent LLP, bank_transfer, no account digits recorded, bank code HDFC0001 \(verification v2\)/,
      ),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: "Approve with passkey" })).toBeTruthy();
    expect(document.body.textContent).not.toContain("null");
  });

  it("says in words that a payment was already recorded", async () => {
    checked = { result: "payment_recorded", sign };
    await show();
    await press("Check the clearance…");
    expect(await screen.findByText(/Do not make the transfer\. A payment was already recorded/)).toBeTruthy();
  });

  it.each([
    ["payment_recorded", false],
    ["clearance_changed", false],
    ["wait", true],
  ])(
    "shows the remark text of an open clearance only when a transfer may follow: %s",
    async (result, shown) => {
      checked = { ...okFor(3_600_000), result };
      await show();
      await press("Check the clearance…");
      expect(await screen.findByText(/BT-001 · agency/)).toBeTruthy();
      expect(screen.queryByText(/remark field: HC0123\. Valid until/) !== null).toBe(shown);
    },
  );

  it.each([
    ["revoked", { action: "revoked" }],
    ["without a name", { legal_name: null }],
    ["another one", { id: "v1" }],
  ])("has no clearance button when the signed verification is %s", async (_, over) => {
    events = [event(over)];
    await show();
    await press("Check the clearance…");
    expect(await screen.findByText(/bank details on record cannot be shown/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Clear one transfer…" })).toBeNull();
  });

  it("does not let the passkey be used when the values name another verification", async () => {
    routes["POST /api/v1/admin/agency-invoices/inv1/clearance"] = () =>
      asks("agency.invoice.clear", "agency-invoice:inv1", { ...sign, payee_verification: "v3" });
    await show();
    await press("Check the clearance…");
    await press("Clear one transfer…");
    expect(await screen.findByText(/are not the ones shown/)).toBeTruthy();
    expect((screen.getByRole("button", { name: "Approve with passkey" }) as HTMLButtonElement).disabled).toBe(
      true,
    );
  });

  it("says to make the transfer only once when the last look is ok", async () => {
    checked = {
      result: "ok",
      sign,
      clearance: {
        valid_until: "2099-01-01T00:00:00+00:00",
        ends_at: "2099-01-01T00:00:00+00:00",
        bank_remark: "HC0123456789",
      },
    };
    await show();
    await press("Check the clearance…");
    expect(await screen.findByText(/Make it only once/)).toBeTruthy();
    expect(screen.getByText(/bank's remark field: HC0123456789/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Clear one transfer…" })).toBeNull();
  });

  it("shows on an invoice its clearance and, paid or not, its exception", async () => {
    invoiceList = [
      invoice({
        clearance: { ends_at: "2000-01-01T00:00:00+00:00", end: "changed" },
      }),
      invoice({
        id: "inv2",
        invoice_number: "BT-002",
        state: "paid",
        clearance: { ends_at: "2000-01-01T00:00:00+00:00", end: "expired" },
        exception: { id: "x1", authorization: "none", failed_checks: ["not_cleared"], outcome: null },
      }),
    ];
    await show();
    expect(screen.getByText(/bank details or the recorded owner changed. No transfer/)).toBeTruthy();
    const paid = screen.getByText("BT-002").closest("li")!;
    expect(within(paid).getByText(/Not authorized/)).toBeTruthy();
    expect(within(paid).getByText(/Exception: the owner must decide/)).toBeTruthy();
    expect(within(paid).queryByText(/clearance ended/)).toBeNull();
  });
});

describe("reports and decisions", () => {
  it("sends a report and shows the server's refusal as it comes", async () => {
    routes["POST /api/v1/admin/agency-invoices/inv1/transfer-report"] = () =>
      answer({ error: "The amount or currency is not the invoice's.", code: "amount_differs" }, 409);
    await show();
    fireEvent.click(screen.getByText("Report a transfer that happened…"));
    const form = screen.getByRole("form", { name: "Report a transfer for the invoice BT-001" });
    type("Amount", "99", form);
    type("Day of the transfer", "2026-12-09", form);
    type("Bank reference", "UTR9", form);
    type("Reason (one line)", "Seen on the statement", form);
    fireEvent.click(within(form).getByLabelText("The evidence shows no time"));
    await attach(form, receipt());
    await press("Report the transfer…");
    expect((await screen.findByText(/not the invoice's/)).textContent).toContain("amount or currency");
    expect(posts()[0]).toMatchObject({
      path: "/api/v1/admin/agency-invoices/inv1/transfer-report",
      body: { currency: "INR", amount_minor: 9900, transferred_at: null, reference: "UTR9" },
    });
  });

  it("lists a report and, for a decision against it, always warns that the invoice can be paid again", async () => {
    exceptions = [report()];
    checked = { result: "not_cleared", sign, clearance: { ends_at: "2099-01-01T00:00:00+00:00" } };
    routes["POST /api/v1/admin/agency-transfer-exceptions/x1/resolution"] = () =>
      answer({ error: "Only the recorded owner account can do this", code: "not_owner" }, 403);
    await show();
    expect(await screen.findByText(/No clearance by the owner/)).toBeTruthy();
    expect(screen.getByText(/receipt.pdf/)).toBeTruthy();
    await press("Decide…");
    const form = screen.getByRole("form", { name: "Decide on the report UTR9" });
    type("Your decision", "not_this_invoice", form);
    expect(within(form).getByText(/it can be cleared and paid again/)).toBeTruthy();
    expect(await within(form).findByText(/clearance of this invoice stays open/)).toBeTruthy();
    expect(within(form).getByText(/does not make the transfer authorized/)).toBeTruthy();
    type("Reason (one line)", "Another invoice", form);
    await attach(form, receipt());
    await press("Record the decision…");
    expect(await screen.findByText("Only the recorded owner account can do this")).toBeTruthy();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("asks for the passkey for a report and for a decision while enforcement is draft", async () => {
    routes["POST /api/v1/admin/agency-invoices/inv1/transfer-report"] = () =>
      asks("agency.transfer.report", "agency-invoice:inv1", {
        ...sent,
        agency: "g1",
        paid_on: "2026-12-09",
        transferred_at: null,
        reason: "Seen",
        corrects: null,
      });
    routes["POST /api/v1/admin/agency-transfer-exceptions/x1/resolution"] = () =>
      asks("agency.transfer.exception.resolve", "agency-transfer-exception:x1", {
        ...sent,
        invoice: "inv1",
        agency: "g1",
        outcome: "not_this_invoice",
        reason: "Another",
      });
    exceptions = [report()];
    await show();
    fireEvent.click(screen.getByText("Report a transfer that happened…"));
    const form = screen.getByRole("form", { name: "Report a transfer for the invoice BT-001" });
    type("Day of the transfer", "2026-12-09", form);
    type("Bank reference", "UTR9", form);
    type("Reason (one line)", "Seen", form);
    fireEvent.click(within(form).getByLabelText("The evidence shows no time"));
    await attach(form, receipt());
    await press("Report the transfer…");
    expect(await screen.findByText(/left for the invoice BT-001 of Bright Talent/)).toBeTruthy();
    await press("Cancel");
    await press("Decide…");
    const decision = screen.getByRole("form", { name: "Decide on the report UTR9" });
    type("Your decision", "not_this_invoice", decision);
    type("Reason (one line)", "Another", decision);
    await attach(decision, receipt());
    await press("Record the decision…");
    expect(await screen.findByText(/No money moves by this/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Approve with passkey" })).toBeTruthy();
  });

  it("names the invoice by its number when a listed report is corrected", async () => {
    exceptions = [report()];
    await show();
    await press("Correct this report…");
    expect(screen.getByRole("form", { name: "Report a transfer for the invoice BT-001" })).toBeTruthy();
  });

  it.each([true, false])("says that there are more reports only when the API does (%s)", async (answered) => {
    exceptions = [report()];
    more = answered;
    await show();
    await screen.findByText(/Seen on the statement/);
    expect(screen.queryByText("There may be more reports than shown.") !== null).toBe(answered);
  });
});

describe("passkey sentences", () => {
  const documents = [{ kind: "fira", sha256: "c".repeat(64) }];
  const base = {
    invoice: "i9",
    agency: "g1",
    amount_minor: 500,
    currency: "INR",
    reference: "R1",
    documents,
    reason: "why",
  };
  const say = (action: string, params: object) =>
    words({ action, target: "t", params: params as Record<string, unknown> }, "BT-001 of Bright");
  it("names the values of a report, with the typed text in quotation marks and the reason last", () => {
    const text = say("agency.transfer.report", {
      ...base,
      paid_on: "2026-12-09",
      transferred_at: null,
      corrects: "x0",
    });
    expect(text).toContain("left for the invoice BT-001 of Bright of the agency g1");
    expect(text).toContain("no time shown by the bank, reference 'R1'");
    expect(text).toContain("It replaces the report x0");
    expect(text.endsWith("Reason: 'why'")).toBe(true);
  });
  it("warns in the decision against an invoice that it can be paid again", () => {
    const text = say("agency.transfer.exception.resolve", { ...base, outcome: "not_this_invoice" });
    expect(text).toContain("was not for the invoice i9");
    expect(text).toContain("it can be cleared and paid again");
    expect(say("agency.transfer.exception.resolve", { ...base, outcome: "confirmed" })).toContain(
      "that block can end",
    );
  });
});
