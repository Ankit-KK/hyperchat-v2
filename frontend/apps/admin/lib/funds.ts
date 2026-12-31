import type { Payouts, PaymentBody, VerificationBody } from "./admin";
import { sha256Hex } from "./canonical";

/**
 * The forms of agency payment records and agency verification (backend 0104, 0106), as plain functions: what is typed
 * becomes the request body, or a sentence saying what is missing. The API checks everything again and its own
 * refusal sentence is what the administrator sees; nothing here decides whether a payment may be recorded.
 */
export type Built<T> = { ok: true; body: T } | { ok: false; text: string };

export const PAYMENT_METHODS: [PaymentBody["method"], string][] = [
  ["bank_transfer", "Bank transfer"],
  ["wire", "Wire"],
  ["other", "Other"],
];

/** A payment made by hand: the record moves no money (0106). paid_on is a calendar date, YYYY-MM-DD. */
export function paymentBody(input: {
  paid_on: string;
  method: string;
  reference: string;
  note: string;
}): Built<Omit<PaymentBody, "transferred_at" | "documents">> {
  const reference = input.reference.trim();
  const note = input.note.trim();
  if (!/^\d{4}-\d{2}-\d{2}$/.test(input.paid_on))
    return { ok: false, text: "Choose the date the payment was made." };
  if (!PAYMENT_METHODS.some(([m]) => m === input.method))
    return { ok: false, text: "Choose how it was paid." };
  if (!reference || reference.length > 64)
    return { ok: false, text: "Enter the bank's reference (up to 64 characters)." };
  if (note.length > 500) return { ok: false, text: "The note is too long (500 characters at most)." };
  return {
    ok: true,
    body: {
      paid_on: input.paid_on,
      method: input.method as PaymentBody["method"],
      reference,
      note: note || null,
    },
  };
}

/** The masked payee details the API knows (never a full account number: it refuses any other field). */
export const VERIFICATION_FIELDS: [string, string][] = [
  ["legal_name", "Legal name"],
  ["organization_type", "Organisation type"],
  ["registration_id", "Registration id"],
  ["tax_id_type", "Tax id type"],
  ["tax_id", "Tax id"],
  ["registered_address", "Registered address"],
  ["payout_method", "Payout method (bank_transfer or wire)"],
  ["account_last4", "Last four characters of the account"],
  ["bank_code", "Bank code (IFSC or SWIFT)"],
  ["beneficiary_ref", "Beneficiary reference in the bank portal"],
];

export function verificationBody(input: {
  action: "verify" | "revoke";
  fields: Record<string, string>;
  evidence: string;
  reason: string;
}): Built<VerificationBody> {
  const evidence = input.evidence.trim();
  const reason = input.reason.trim();
  if (input.action === "revoke") {
    if (!reason) return { ok: false, text: "Give the reason for revoking the verification." };
    return {
      ok: true,
      body: { action: "revoke", fields: {}, evidence: { note: evidence || reason }, reason },
    };
  }
  if (!evidence)
    return { ok: false, text: "Record the evidence: the documents or notes this verification rests on." };
  const fields = Object.fromEntries(
    Object.entries(input.fields)
      .map(([k, v]) => [k, v.trim()] as const)
      .filter(([, v]) => v),
  );
  return {
    ok: true,
    body: { action: "verify", fields, evidence: { note: evidence }, reason: reason || null },
  };
}

/** A tax or registration number may be long, so it is never refused: the page only asks for a second look. */
export function longNumberHint(fields: Record<string, string>): string | null {
  const long = VERIFICATION_FIELDS.filter(
    ([key]) =>
      (key === "tax_id" || key === "registration_id") &&
      /[0-9]{9}|[0-9]{3,6}([ -][0-9]{3,6}){2}/.test(fields[key] ?? ""),
  ).map(([, label]) => label);
  return long.length
    ? `Long number in: ${long.join(", ")}. Check that it is not a bank account number.`
    : null;
}

/**
 * What the passkey must cover for this body, worked out here so that an answer naming anything else is refused (backend
 * verification_params, migration 0133). The country is the API's to add: it is shown, not entered. The evidence is one
 * text, so its JSON is already canonical; the API refuses control characters in it. `current`: the verification this page
 * shows as the newest, the only one a revocation may end.
 */
export async function verificationApproval(
  body: VerificationBody,
  current: string | null,
): Promise<Record<string, unknown>> {
  const stored = {
    action: body.action,
    reason: body.reason,
    evidence_sha256: await sha256Hex(JSON.stringify(body.evidence)),
  };
  if (body.action === "revoke") return { ...stored, verification_id: current };
  return {
    ...stored,
    ...Object.fromEntries(VERIFICATION_FIELDS.map(([key]) => [key, body.fields[key] ?? null])),
  };
}

/** The API's reasons for a payout answer, in the administrator's words. */
export function payoutText(p: Payouts): string {
  const where: Record<string, string> = {
    ok: `Payouts are set up for this agency's country (${p.currencies.join(", ") || "no currency listed"}).`,
    country_not_enabled: "Payouts are not enabled in this agency's country yet.",
    unverified: "The agency is not verified, so nothing can be approved or paid.",
    not_found: "The agency was not found.",
  };
  return where[p.reason] ?? `Payouts: ${p.reason}.`;
}
