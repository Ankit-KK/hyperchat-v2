import { describe, expect, it } from "vitest";
import { outcomeOf } from "./admin";
import { longNumberHint, payoutText, paymentBody, verificationApproval, verificationBody } from "./funds";

describe("a payment record's body", () => {
  const input = { paid_on: "2026-12-09", method: "bank_transfer", reference: " UTR-1 ", note: " " };
  it("trims the reference, makes an empty note null, and keeps the method", () => {
    expect(paymentBody(input)).toEqual({
      ok: true,
      body: { paid_on: "2026-12-09", method: "bank_transfer", reference: "UTR-1", note: null },
    });
  });
  it.each([
    [{ paid_on: "" }, "Choose the date the payment was made."],
    [{ paid_on: "09/12/2026" }, "Choose the date the payment was made."],
    [{ method: "cash" }, "Choose how it was paid."],
    [{ reference: "   " }, "Enter the bank's reference (up to 64 characters)."],
    [{ reference: "x".repeat(65) }, "Enter the bank's reference (up to 64 characters)."],
    [{ note: "n".repeat(501) }, "The note is too long (500 characters at most)."],
  ])("refuses %j before anything is sent", (over, text) => {
    expect(paymentBody({ ...input, ...over })).toEqual({ ok: false, text });
  });
});

describe("a verification body", () => {
  it("sends only the filled fields and the evidence, and never a field it was not given", () => {
    const built = verificationBody({
      action: "verify",
      fields: { legal_name: " Bright Talent LLP ", tax_id: "", account_last4: "6789" },
      evidence: " Certificate ",
      reason: "",
    });
    expect(built).toEqual({
      ok: true,
      body: {
        action: "verify",
        fields: { legal_name: "Bright Talent LLP", account_last4: "6789" },
        evidence: { note: "Certificate" },
        reason: null,
      },
    });
  });
  it("asks for a second look at a long tax or registration number only", () => {
    expect(longNumberHint({ tax_id: "29ABCDE1234F1Z5", registration_id: "AAA-1234" })).toBeNull();
    expect(longNumberHint({ beneficiary_ref: "123456789012" })).toBeNull(); // the API refuses that one
    expect(longNumberHint({ tax_id: "123456789012", registration_id: "1234 5678 9012" })).toBe(
      "Long number in: Registration id, Tax id. Check that it is not a bank account number.",
    );
  });

  it("needs evidence to verify and a reason to revoke", () => {
    expect(verificationBody({ action: "verify", fields: {}, evidence: " ", reason: "" }).ok).toBe(false);
    expect(verificationBody({ action: "revoke", fields: {}, evidence: "", reason: " " }).ok).toBe(false);
    expect(
      verificationBody({ action: "revoke", fields: { tax_id: "x" }, evidence: "", reason: "Closed" }),
    ).toEqual({
      ok: true,
      body: { action: "revoke", fields: {}, evidence: { note: "Closed" }, reason: "Closed" },
    });
  });
});

describe("what the API's payout answer means to an administrator", () => {
  it("says each reason in words, and never claims payments are on", () => {
    expect(payoutText({ available: true, reason: "ok", currencies: ["INR"] })).toMatch(
      /set up for this agency's country \(INR\)/,
    );
    expect(payoutText({ available: false, reason: "unverified", currencies: [] })).toMatch(/not verified/);
    expect(payoutText({ available: false, reason: "country_not_enabled", currencies: [] })).toMatch(
      /not enabled/,
    );
  });
});

describe("a switched-off payment record", () => {
  it("is a refusal, not an unclear answer: the 503 is sent before anything is written", () => {
    const off = {
      ok: false,
      error: {
        kind: "http",
        status: 503,
        error: "Agency payment records are switched off",
        code: "payments_unavailable",
      },
    } as const;
    expect(outcomeOf(off)).toEqual({ kind: "refused", text: "Agency payment records are switched off" });
    const other = { ok: false, error: { kind: "http", status: 503, error: "down", code: null } } as const;
    expect(outcomeOf(other).kind).toBe("unsure");
  });
});

describe("what the passkey of a verification covers", () => {
  it("hashes the evidence as the API does (same constant in backend test_payee_approval_binding_units.py)", async () => {
    const built = verificationBody({
      action: "verify",
      fields: {},
      evidence: 'Zertifikat "ä" \\ 日本 😀',
      reason: "",
    });
    if (!built.ok) throw new Error(built.text);
    expect((await verificationApproval(built.body, null)).evidence_sha256).toBe(
      "a3fcb9a3b1348b09f7437ab46a7bf04258b22330eb6680d7a1a9a6ea228c899a",
    );
  });
});
