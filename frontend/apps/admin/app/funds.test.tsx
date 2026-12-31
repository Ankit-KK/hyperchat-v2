// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import axe from "axe-core";
import { createHash } from "node:crypto";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/**
 * The agency payment, verification and activation screens, with only the network mocked: the real admin client, guard
 * and approval panel run. "draft" is the approval step while step-up enforcement is not active (a confirmation sends it);
 * "active" runs the step-up check, which stops at the approval panel here (no passkey in jsdom).
 */
type Answer = { status: number; body: unknown };
const requests: { method: string; path: string; body: unknown; headers: Headers }[] = [];
let routes: Record<string, () => Answer>;
const answer = (body: unknown, status = 200): Answer => ({ status, body });

vi.stubGlobal("fetch", async (input: string | URL, init?: RequestInit) => {
  const url = new URL(String(input));
  const method = init?.method ?? "GET";
  const path = url.pathname;
  requests.push({
    method,
    path: path + url.search,
    body: init?.body ? JSON.parse(String(init.body)) : undefined,
    headers: new Headers(init?.headers),
  });
  const route = routes[`${method} ${path}`];
  const { status, body } = route ? route() : answer({ error: `no route ${method} ${path}` }, 404);
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
});

const { Invoices } = await import("./invoices");
const { Partners } = await import("./partners");

const recheck = vi.fn();
const draft = { admin: "u1", enforcement: "draft", recheck };
const active = { admin: "u1", enforcement: "active", recheck };
const posts = () => requests.filter((r) => r.method === "POST");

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
  tax_id: "29ABCDE1234F1Z5",
  billing_address: "Bengaluru",
  scan: { outcome: "pass", reason: null, uri: false, attempts: 1 },
  payment: null,
  ...over,
});
const verification = (over: object = {}) => ({
  verified: false,
  events: [],
  payouts: { available: false, reason: "country_not_enabled", currencies: [] },
  ...over,
});
const balance = {
  balance: [
    {
      currency: "INR",
      eligible_minor: 2000000,
      reserved_minor: 0,
      available_minor: 2000000,
      threshold_minor: 500000,
      paid_minor: 1250050,
    },
  ],
  thresholds: [],
};

beforeEach(() => {
  requests.length = 0;
  routes = {
    "GET /api/v1/admin/agency-invoices": () => answer({ invoices: [invoice()] }),
    "GET /api/v1/admin/agency-invoices/negative-balances": () => answer({ agencies: [] }),
    "GET /api/v1/admin/agencies": () =>
      answer({ agencies: [{ id: "g1", name: "Bright Talent", status: "active", country_code: "IN" }] }),
    "GET /api/v1/admin/agencies/g1/invoice-balance": () => answer(balance),
    "GET /api/v1/admin/agencies/g1/verification": () => answer(verification()),
    "POST /api/v1/admin/agency-invoices/inv1/payment": () =>
      answer({ id: "inv1", state: "paid", payment_id: "p1" }, 201),
    "POST /api/v1/admin/agency-invoices/inv1/payment/void": () =>
      answer({ id: "inv1", state: "approved", payment_id: "p1" }),
    "GET /api/v1/admin/agency-transfer-exceptions": () => answer({ exceptions: [] }),
  };
});
afterEach(cleanup);

const confirm = () =>
  act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Confirm and send" }));
  });
const type = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
const opened = async () => screen.findByRole("form", { name: "Record a payment of the invoice BT-001" });
/** The bank evidence a payment record needs: no time shown, one file. */
const proof = async () => {
  const form = await opened();
  fireEvent.click(within(form).getByLabelText("The evidence shows no time"));
  fireEvent.change(within(form).getByLabelText("Evidence files"), {
    target: { files: [new File(["paid"], "receipt.pdf")] },
  });
  await within(form).findByText("receipt.pdf");
};
const PROOF = {
  transferred_at: null,
  documents: [{ kind: "bank_receipt", sha256: createHash("sha256").update("paid").digest("hex") }],
};

describe("recording an agency payment", () => {
  it("sends the exact record after a confirmation, says it moves no money, and reads the list again", async () => {
    render(<Invoices ctx={draft} />);
    await opened();
    type("Paid on", "2026-12-09");
    await proof();
    type("Paid by", "wire");
    type("Bank reference", "  UTR-123  ");
    type("Note (optional)", "December batch");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record the payment…" }));
    });
    expect(
      screen.getByText(
        /paid in full by wire on 2026-12-09, no time shown by the bank, reference 'UTR-123'. Evidence: bank_receipt/,
      ),
    ).toBeTruthy();
    expect(posts()).toEqual([]); // nothing is sent before the confirmation
    await confirm();
    expect(posts()).toHaveLength(1);
    expect(posts()[0]).toMatchObject({
      path: "/api/v1/admin/agency-invoices/inv1/payment",
      body: { paid_on: "2026-12-09", method: "wire", reference: "UTR-123", note: "December batch" },
    });
    expect(
      await screen.findByText(/Payment recorded: BT-001 is now paid. No money moved here./),
    ).toBeTruthy();
    await waitFor(() =>
      expect(
        requests.filter((r) => r.method === "GET" && r.path.startsWith("/api/v1/admin/agency-invoices?")),
      ).toHaveLength(2),
    );
  });

  it("asks for a date and a reference before it sends anything", async () => {
    render(<Invoices ctx={draft} />);
    await opened();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record the payment…" }));
    });
    expect(screen.getByRole("alert").textContent).toBe("Choose the date the payment was made.");
    type("Paid on", "2026-12-09");
    await proof();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record the payment…" }));
    });
    expect(screen.getByRole("alert").textContent).toBe("Enter the bank's reference (up to 64 characters).");
    expect(requests.some((r) => r.method === "POST")).toBe(false);
  });

  it.each([
    [503, "payments_unavailable", "Agency payment records are switched off"],
    [409, "agency_unverified", "The agency's identity and payment details are not verified"],
    [409, "country_not_enabled", "Agency payouts are not enabled in this agency's country"],
    [409, "reference_in_use", "This reference is already recorded for another payment"],
  ])("shows the API's refusal %s %s as a plain message, and shows no payment", async (status, code, text) => {
    routes["POST /api/v1/admin/agency-invoices/inv1/payment"] = () => answer({ error: text, code }, status);
    render(<Invoices ctx={draft} />);
    await opened();
    type("Paid on", "2026-12-09");
    await proof();
    type("Bank reference", "UTR-9");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record the payment…" }));
    });
    await confirm();
    expect(await screen.findByText(text)).toBeTruthy();
    expect(screen.queryByText(/Payment recorded/)).toBeNull();
    expect(screen.queryByText(/is now paid/)).toBeNull();
  });

  it("shows a paid invoice with its date and reference, and voids it only with a reason", async () => {
    routes["GET /api/v1/admin/agency-invoices"] = () =>
      answer({
        invoices: [
          invoice({
            state: "paid",
            payment: { paid_on: "2026-12-09", method: "bank_transfer", reference: "UTR-123" },
          }),
        ],
      });
    render(<Invoices ctx={draft} />);
    expect(await screen.findByText("Paid on 2026-12-09 by bank transfer · reference UTR-123")).toBeTruthy();
    expect(screen.queryByRole("form", { name: /Record a payment/ })).toBeNull();
    expect((screen.getByRole("button", { name: "Void the payment…" }) as HTMLButtonElement).disabled).toBe(
      true,
    );
    type("Reason for voiding (required)", "Wrong amount");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Void the payment…" }));
    });
    expect(screen.getByText(/the invoice reads approved again. This changes the record only/)).toBeTruthy();
    await confirm();
    expect(posts()[0]).toMatchObject({
      path: "/api/v1/admin/agency-invoices/inv1/payment/void",
      body: { reason: "Wrong amount" },
    });
    expect(await screen.findByText("Payment voided: BT-001 is approved again.")).toBeTruthy();
  });

  const voidedPayment = { id: "p1", reference: "R1", method: "wire", paid_on: "2026-12-09" };

  it("after a void, offers only the correction of exactly the voided payment, with its reference", async () => {
    let state: object = {
      state: "paid",
      payment: { paid_on: "2026-12-09", method: "wire", reference: "R1" },
    };
    routes["GET /api/v1/admin/agency-invoices"] = () => answer({ invoices: [invoice(state)], total: 1 });
    routes["POST /api/v1/admin/agency-invoices/inv1/payment/void"] = () => {
      state = { voided_payment: voidedPayment };
      return answer({ id: "inv1", state: "approved", payment_id: "p1" });
    };
    routes["POST /api/v1/admin/agency-invoices/inv1/payment/correct"] = () =>
      answer({ id: "inv1", state: "paid", payment_id: "p2", corrects_payment_id: "p1" }, 201);
    const { rerender } = render(<Invoices ctx={draft} />);
    await screen.findByText(/reference R1/);
    type("Reason for voiding (required)", "Wrong date");
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Void the payment…" })));
    await confirm();
    await opened();
    expect(screen.queryByRole("button", { name: "Record the payment…" })).toBeNull();
    expect((screen.getByLabelText("Bank reference") as HTMLInputElement).value).toBe("R1");
    expect((screen.getByLabelText("Paid by") as HTMLSelectElement).value).toBe("wire");
    type("Paid on", "2026-12-10");
    await proof();
    const send = () =>
      act(async () => fireEvent.click(screen.getByRole("button", { name: "Record the correction…" })));
    await send();
    expect(screen.getByRole("alert").textContent).toBe("Give the reason for the correction.");
    type("Reason for the correction (required)", "Paid on the 10th");
    // enforcement active: the approval asked is the correction's own, bound to the voided record
    routes["POST /api/v1/admin/agency-invoices/inv1/payment/correct"] = () =>
      answer(
        {
          error: "Approve it first",
          code: null,
          reason: "step_up_required",
          step_up: {
            action: "agency.invoice.payment.correct",
            target: "agency-invoice:inv1",
            params: { method: "wire", reference: "R1", paid_on: "2026-12-10", ...PROOF, corrects: "p1" },
          },
        },
        403,
      );
    rerender(<Invoices ctx={active} />);
    await send();
    expect(await screen.findByRole("button", { name: "Approve with passkey" })).toBeTruthy();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Cancel" })));
    routes["POST /api/v1/admin/agency-invoices/inv1/payment/correct"] = () =>
      answer({ id: "inv1", state: "paid", payment_id: "p2", corrects_payment_id: "p1" }, 201);
    requests.splice(requests.indexOf(posts()[1]!), 1);
    rerender(<Invoices ctx={draft} />);
    await send();
    expect(screen.getByText(/correcting the voided record p1/)).toBeTruthy();
    await confirm();
    expect(posts()).toHaveLength(2);
    expect(posts()[1]).toMatchObject({
      path: "/api/v1/admin/agency-invoices/inv1/payment/correct",
      body: {
        corrects_payment_id: "p1",
        correction_reason: "Paid on the 10th",
        reference: "R1",
        method: "wire",
      },
    });
  });

  it("after a reload, a voided invoice offers the correction and never the plain record", async () => {
    routes["GET /api/v1/admin/agency-invoices"] = () =>
      answer({ invoices: [invoice({ voided_payment: voidedPayment })], total: 1 });
    render(<Invoices ctx={draft} />);
    await opened();
    expect(screen.getByRole("button", { name: "Record the correction…" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Record the payment…" })).toBeNull();
    expect((screen.getByLabelText("Bank reference") as HTMLInputElement).value).toBe("R1");
  });

  it.each(["reference_voided", "correction_required"])(
    "a void made in another tab (%s): reads the list again and switches to the correction",
    async (code) => {
      let list: object = {};
      routes["GET /api/v1/admin/agency-invoices"] = () => answer({ invoices: [invoice(list)], total: 1 });
      routes["POST /api/v1/admin/agency-invoices/inv1/payment"] = () => {
        list = { voided_payment: voidedPayment }; // what the API now reads
        return answer({ error: "This invoice has a voided payment", code }, 409);
      };
      render(<Invoices ctx={draft} />);
      await opened();
      type("Paid on", "2026-12-10");
      await proof();
      type("Bank reference", "R2");
      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Record the payment…" })));
      await confirm();
      expect(await screen.findByRole("button", { name: "Record the correction…" })).toBeTruthy();
      expect(screen.queryByRole("button", { name: "Record the payment…" })).toBeNull();
      expect((screen.getByLabelText("Bank reference") as HTMLInputElement).value).toBe("R1");
    },
  );

  it("after the correction, the voided payment is null: a paid invoice shows no form, an approved one the plain record", async () => {
    routes["GET /api/v1/admin/agency-invoices"] = () =>
      answer({
        invoices: [
          invoice({
            state: "paid",
            payment: { paid_on: "2026-12-10", method: "wire", reference: "R1" },
            voided_payment: null,
          }),
        ],
        total: 1,
      });
    render(<Invoices ctx={draft} />);
    await screen.findByText(/reference R1/);
    expect(screen.queryByRole("form", { name: /Record a payment/ })).toBeNull();
    cleanup();
    routes["GET /api/v1/admin/agency-invoices"] = () =>
      answer({ invoices: [invoice({ voided_payment: null })], total: 1 });
    render(<Invoices ctx={draft} />);
    await opened();
    expect(screen.getByRole("button", { name: "Record the payment…" })).toBeTruthy();
  });

  it.each(["submitted", "under_review", "rejected", "invalidated"])(
    "offers no payment record for an invoice that is %s",
    async (state) => {
      routes["GET /api/v1/admin/agency-invoices"] = () => answer({ invoices: [invoice({ state })] });
      render(<Invoices ctx={draft} />);
      await screen.findByText(/BT-001/);
      expect(screen.queryByRole("form", { name: /Record a payment/ })).toBeNull();
      expect(screen.queryByRole("button", { name: "Void the payment…" })).toBeNull();
    },
  );

  it("lists paid invoices by state and shows what was paid in the agency's balance", async () => {
    render(<Invoices ctx={draft} />);
    await opened();
    fireEvent.change(screen.getByLabelText("Show"), { target: { value: "paid" } });
    await waitFor(() =>
      expect(
        requests.some((r) => r.path === "/api/v1/admin/agency-invoices?limit=50&offset=0&state=paid"),
      ).toBe(true),
    );
    fireEvent.change(screen.getByLabelText("Agency"), { target: { value: "g1" } });
    expect(await screen.findByText(/paid 12500.50 INR\)/)).toBeTruthy();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it.each([
    [
      "pay",
      "agency.invoice.pay",
      "agency-invoice:inv1",
      { method: "bank_transfer", reference: "UTR-1", paid_on: "2026-12-09", ...PROOF },
    ],
    ["void", "agency.invoice.payment.void", "agency-invoice:inv1", { action: "void" }],
  ])(
    "asks to approve exactly the %s action, and refuses a different one",
    async (which, action, target, params) => {
      routes["GET /api/v1/admin/agency-invoices"] = () =>
        answer({
          invoices: [
            which === "pay"
              ? invoice()
              : invoice({
                  state: "paid",
                  payment: { paid_on: "2026-12-09", method: "wire", reference: "R1" },
                }),
          ],
        });
      const path = `/api/v1/admin/agency-invoices/inv1/payment${which === "void" ? "/void" : ""}`;
      let want: { action: string; target: string; params: object } = { action, target, params };
      routes[`POST ${path}`] = () =>
        answer({ error: "Approve it first", code: null, reason: "step_up_required", step_up: want }, 403);
      render(<Invoices ctx={active} />);
      if (which === "pay") {
        await opened();
        type("Paid on", "2026-12-09");
        await proof();
        type("Bank reference", "UTR-1");
        await act(async () => fireEvent.click(screen.getByRole("button", { name: "Record the payment…" })));
      } else {
        await screen.findByText(/reference R1/);
        type("Reason for voiding (required)", "Wrong amount");
        await act(async () => fireEvent.click(screen.getByRole("button", { name: "Void the payment…" })));
      }
      expect(await screen.findByRole("button", { name: "Approve with passkey" })).toBeTruthy(); // the right action
      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Cancel" })));
      expect(await screen.findByText("The action was not approved.")).toBeTruthy();
      expect(posts()).toHaveLength(0); // asked before the first request
      want = { action: "agency.invoice.decide", target, params: {} };
      await act(async () =>
        fireEvent.click(
          screen.getByRole("button", { name: which === "pay" ? "Record the payment…" : "Void the payment…" }),
        ),
      );
      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Approve with passkey" })));
      expect(
        await screen.findByText(/asked to approve a different action, so nothing was approved or sent/),
      ).toBeTruthy();
      expect(screen.queryByRole("button", { name: "Approve with passkey" })).toBeNull();
      expect(posts()).toHaveLength(1); // nothing was sent with a grant
    },
  );
});

describe("agency verification", () => {
  const NOTE_SHA = "3988009c8603703766fd9b47cd849b9e92ab023bf8c2c811a32aa68d73f7f05e";
  const wants = (params: Record<string, unknown>) => () =>
    answer(
      {
        error: "Approve this action with your passkey",
        reason: "step_up_required",
        step_up: { action: "agency.verification.record", target: "agency:g1", params },
      },
      403,
    );
  const nothing = {
    legal_name: null,
    organization_type: null,
    registration_id: null,
    tax_id_type: null,
    tax_id: null,
    registered_address: null,
    payout_method: null,
    account_last4: null,
    bank_code: null,
    beneficiary_ref: null,
    reason: null,
  };
  const open = async () => {
    render(<Invoices ctx={draft} />);
    await opened();
    fireEvent.change(await screen.findByLabelText("Agency"), { target: { value: "g1" } });
    return screen.findByRole("form", { name: "Record a verification" });
  };

  it("says no country is enabled when the API does, and shows the refusal of a verification", async () => {
    routes["POST /api/v1/admin/agencies/g1/verification"] = () =>
      answer(
        { error: "Agency payouts are not enabled in this agency's country yet", code: "country_not_enabled" },
        409,
      );
    await open();
    expect(
      await screen.findByText(/Not verified. Payouts are not enabled in this agency's country yet./),
    ).toBeTruthy();
    type("Legal name", "Bright Talent LLP");
    type("Evidence (documents or notes; kept, never shown again)", "Registration certificate, 2026-12-05");
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Record the verification…" })));
    await waitFor(() => expect(posts()).toHaveLength(1)); // the page hashes the evidence first
    expect(posts()[0]).toMatchObject({
      path: "/api/v1/admin/agencies/g1/verification",
      body: {
        action: "verify",
        fields: { legal_name: "Bright Talent LLP" },
        evidence: { note: "Registration certificate, 2026-12-05" },
        reason: null,
      },
    });
    expect(
      await screen.findByText("Agency payouts are not enabled in this agency's country yet"),
    ).toBeTruthy();
  });

  it("needs evidence to verify and a reason to revoke, before anything is sent", async () => {
    routes["GET /api/v1/admin/agencies/g1/verification"] = () =>
      answer(
        verification({
          verified: true,
          payouts: { available: true, reason: "ok", currencies: ["INR"] },
          events: [
            {
              id: "e1",
              action: "verified",
              country_code: "IN",
              legal_name: "Bright Talent LLP",
              payout_method: "bank_transfer",
              bank_code: "HDFC0001234",
              account_last4: "6789",
              beneficiary_ref: "BEN-1",
              reason: null,
              verified_by: "u1",
              verified_at: "2026-12-05T10:00:00Z",
            },
          ],
        }),
      );
    await open();
    expect(
      await screen.findByText(/Verified for the agency's current country. Payouts are set up/),
    ).toBeTruthy();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Record the verification…" })));
    expect(screen.getByRole("alert").textContent).toMatch(/Record the evidence/);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Revoke the verification…" })));
    expect(screen.getByRole("alert").textContent).toBe("Give the reason for revoking the verification.");
    expect(posts()).toEqual([]);
    expect(screen.getByText(/account ending 6789/)).toBeTruthy();
    type("Reason (required to revoke)", "Account closed");
    routes["POST /api/v1/admin/agencies/g1/verification"] = wants({
      action: "revoke",
      reason: "Account closed",
      verification_id: "e1",
      evidence_sha256: "985a0e7d0e1e62408f82e80ae57e853809eb0e2f020dc40321624935b06b60d6",
    });
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Revoke the verification…" })));
    expect(
      await screen.findByText(
        /account ending 6789.*invoices stops at once. Reason: Account closed. The approval covers exactly this verification \(e1\)/,
      ),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: "Approve with passkey" })).toBeTruthy(); // in draft too
    expect(posts()[0]).toMatchObject({
      body: { action: "revoke", fields: {}, reason: "Account closed" },
    });
  });

  it.each([
    ["with another reason", { reason: "Other" }],
    ["of a verification this page does not show", { verification_id: "e2" }],
  ])("never offers the passkey for a revocation %s", async (_, change) => {
    routes["GET /api/v1/admin/agencies/g1/verification"] = () =>
      answer(
        verification({
          verified: true,
          events: [{ id: "e1", action: "verified", verified_at: "2026-12-05T10:00:00Z" }],
        }),
      );
    routes["POST /api/v1/admin/agencies/g1/verification"] = wants({
      action: "revoke",
      reason: "Account closed",
      verification_id: "e1",
      evidence_sha256: "985a0e7d0e1e62408f82e80ae57e853809eb0e2f020dc40321624935b06b60d6",
      ...change,
    });
    await open();
    await screen.findByRole("button", { name: "Revoke the verification…" });
    type("Reason (required to revoke)", "Account closed");
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Revoke the verification…" })));
    expect(await screen.findByText(/other values than the ones entered/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Approve with passkey" })).toBeNull();
  });

  const ask = async (ctx: typeof draft) => {
    render(<Invoices ctx={ctx} />);
    await opened();
    fireEvent.change(await screen.findByLabelText("Agency"), { target: { value: "g1" } });
    await screen.findByRole("form", { name: "Record a verification" });
    type("Legal name", " Bright Talent LLP ");
    type("Last four characters of the account", "6789");
    type("Evidence (documents or notes; kept, never shown again)", "Certificate");
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Record the verification…" })));
  };
  const entered = {
    ...nothing,
    action: "verify",
    country_code: "IN",
    legal_name: "Bright Talent LLP",
    account_last4: "6789",
    evidence_sha256: NOTE_SHA,
  };

  it.each([draft, active])(
    "shows every detail the passkey will cover, in every enforcement state",
    async (ctx) => {
      routes["POST /api/v1/admin/agencies/g1/verification"] = wants(entered);
      await ask(ctx);
      expect(await screen.findByRole("button", { name: "Approve with passkey" })).toBeTruthy();
      const text = screen.getByText(/The approval covers exactly these details/).textContent!;
      expect(text).toContain(
        "verified in IN with these identity and payment details: Legal name: Bright Talent LLP; Last four characters of the account: 6789.",
      );
      expect(text).toContain(`fingerprint ${NOTE_SHA.slice(0, 12)}`);
      expect(text).toMatch(/pays nothing/);
      expect(posts()).toHaveLength(1); // nothing was recorded: it waits for the passkey
    },
  );

  it.each([
    ["another payee", { account_last4: "9999" }],
    ["a detail nobody entered", { beneficiary_ref: "BEN-9" }],
    ["other evidence", { evidence_sha256: "0".repeat(64) }],
    ["no details at all", { legal_name: undefined }],
  ])("never offers the passkey for %s", async (_, change) => {
    routes["POST /api/v1/admin/agencies/g1/verification"] = wants({ ...entered, ...change });
    await ask(active);
    expect(await screen.findByText(/other values than the ones entered/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Approve with passkey" })).toBeNull();
    expect(posts()).toHaveLength(1);
  });
});

describe("activating a partnership", () => {
  const affiliation = (state: string) => ({
    id: "f1",
    agency_id: "g1",
    agency_name: "Bright Talent",
    applicant_name: "Tsukii",
    applicant_email: "t@example.com",
    state,
    match_result: "none",
    created_at: "2026-12-05T10:00:00Z",
    decided_at: null,
    activated_at: null,
  });
  const openPartnership = async (state: string) => {
    routes["GET /api/v1/admin/agency-affiliations"] = () => answer({ affiliations: [affiliation(state)] });
    routes["GET /api/v1/admin/agency-affiliations/f1"] = () =>
      answer({ affiliation: affiliation(state), events: [] });
    routes["GET /api/v1/admin/agency-affiliations/f1/commission-rates"] = () =>
      answer({ rates: [], ceiling_bp: null });
    render(<Partners ctx={draft} />);
    fireEvent.click(screen.getByRole("button", { name: "Partnerships" }));
  };

  it("offers the activation only to a partnership waiting for its identity check, and shows the API's refusal", async () => {
    routes["POST /api/v1/admin/agency-affiliations/f1/activate"] = () =>
      answer(
        {
          error: "The identity check against existing creators is not available yet (G7)",
          code: "identity_check_unavailable",
        },
        409,
      );
    await openPartnership("pending_identity");
    fireEvent.click(await screen.findByRole("button", { name: "Open Bright Talent with Tsukii" }));
    const activate = await screen.findByRole("button", { name: "Activate the partnership…" });
    await act(async () => fireEvent.click(activate));
    expect(
      screen.getByText(/It is refused while the identity check against existing creators is unavailable/),
    ).toBeTruthy();
    await confirm();
    expect(posts()).toHaveLength(1);
    expect(posts()[0]!.path).toBe("/api/v1/admin/agency-affiliations/f1/activate");
    expect(
      await screen.findByText("The identity check against existing creators is not available yet (G7)"),
    ).toBeTruthy();
    expect(screen.queryByText("The partnership is active.")).toBeNull();
  });

  it("does not offer it for a partnership that is already active or only waiting for review", async () => {
    await openPartnership("active");
    fireEvent.click(await screen.findByRole("button", { name: "Open Bright Talent with Tsukii" }));
    await screen.findByText(/· active/);
    expect(screen.queryByRole("button", { name: "Activate the partnership…" })).toBeNull();
  });
});
