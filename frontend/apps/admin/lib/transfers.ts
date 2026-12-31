/** Agency transfers (routers/agency_transfers.py): the owner's clearance, the bank evidence and the reports. Nothing moves money. */

export type DocumentKind = "bank_receipt" | "fira" | "partner_statement" | "other";
export const DOCUMENT_KINDS: [DocumentKind, string][] = [
  ["bank_receipt", "Bank receipt"],
  ["fira", "FIRA"],
  ["partner_statement", "Partner statement"],
  ["other", "Other"],
];
export type EvidenceDocument = { kind: DocumentKind; sha256: string; name: string };

/** What the passkey signs of the documents: no names, sorted by kind and then fingerprint. */
export function signedDocuments(documents: { kind: string; sha256: string }[]) {
  return documents
    .map(({ kind, sha256 }) => ({ kind, sha256 }))
    .sort((a, b) => (a.kind === b.kind ? (a.sha256 < b.sha256 ? -1 : 1) : a.kind < b.kind ? -1 : 1));
}

/** A "YYYY-MM-DDTHH:MM" field read as Indian time (+05:30), in seconds since 1970; null when not filled. */
export function indianSeconds(typed: string): number | null {
  const at = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(typed) ? Date.parse(`${typed}:00+05:30`) : NaN;
  return Number.isNaN(at) ? null : at / 1000;
}

/** An ISO time or seconds since 1970, shown in Indian time. */
export function indianText(at: string | number): string {
  return new Date(typeof at === "number" ? at * 1000 : at).toLocaleString("en-IN", {
    timeZone: "Asia/Kolkata",
    dateStyle: "medium",
    timeStyle: "short",
  });
}

export const AUTHORIZATION: Record<string, string> = {
  shown: "Authorized",
  not_shown: "Not shown as authorized",
  none: "Not authorized",
};

export const FAILED_CHECKS: Record<string, string> = {
  not_cleared: "No clearance by the owner",
  outside_clearance: "Outside the time of the clearance",
  time_not_shown: "The evidence does not show that it was inside the clearance",
  not_signed: "Recorded without a passkey",
  corrected: "Corrects an earlier record",
  reference_conflict: "The bank reference was also reported for another invoice",
  already_paid: "A second transfer for this invoice",
  invoice_not_approved: "The invoice was not approved",
  agency_suspended: "The agency was suspended",
  for_cause_hold: "The agency's payments were held",
  agency_closed: "The agency was closed",
  agency_unverified: "The agency was not verified",
  country_not_enabled: "The country was not enabled",
  currency_not_enabled: "The currency was not enabled",
  negative_balance: "The agency's balance was negative",
};

/** Why the last look before a transfer says no: the GET answers with a code only. */
export const CHECK_REASONS: Record<string, string> = {
  ...FAILED_CHECKS,
  invalid_state: "Only an approved invoice can be cleared",
  payments_disabled: "Agency payments are not switched on",
  payment_recorded:
    "A payment was already recorded for this invoice. A void does not say that the money came back",
  transfer_reported: "A transfer was reported for this invoice",
  reference_conflict:
    "A bank reference of this invoice was also reported for another one: the owner decides first",
  clearance_expired: "The clearance ended after 24 hours",
  clearance_changed: "The clearance ended because the bank details or the recorded owner changed",
};

/** The text for a clearance whose end has passed; `end` alone never says that it has. */
export function endedText(end: string | null | undefined): string {
  if (end === "expired") return "The clearance ended after 24 hours. No transfer may be made.";
  if (end === "changed")
    return "The clearance ended because the bank details or the recorded owner changed. No transfer may be made.";
  return "The clearance ended. No transfer may be made.";
}

export const stillValid = (c: { ends_at: string } | null | undefined) =>
  !!c && Date.parse(c.ends_at) > Date.now();

/** The bank account in words: never an empty place or "null". */
export const account = (p: { account_last4: string | null; bank_code: string | null }) =>
  (p.account_last4 ? `account ending ${p.account_last4}` : "no account digits recorded") +
  (p.bank_code ? `, bank code ${p.bank_code}` : "");
