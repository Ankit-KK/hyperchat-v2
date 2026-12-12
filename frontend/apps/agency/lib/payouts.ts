/**
 * What the portal tells an agency about getting paid (backend 9001/9002/9005): the API's payout availability for the
 * agency's country, and a paid invoice's date and reference. It is only ever words about the state: the portal never
 * pays, never shows an identity check or the details HyperChat verified, and never says payments are switched on.
 */
export type Payouts = { available: boolean; reason: string; currencies: string[] };

export function payoutNotice(p: Payouts | undefined): string | null {
  if (!p) return null; // an API before 9001
  switch (p.reason) {
    case "ok":
      return (
        `Your agency is set up for payouts${p.currencies.length ? ` in ${p.currencies.join(", ")}` : ""}. ` +
        "HyperChat records a payment on an invoice after it has paid it; this portal shows that and never pays you."
      );
    case "country_not_enabled":
      return "Payments are not yet available in your country. You can still submit invoices; they are reviewed as usual.";
    case "unverified":
      return (
        "HyperChat has not verified your agency's payment details yet. You can still submit invoices, but " +
        "HyperChat cannot approve or pay them until it has."
      );
    default:
      return "Whether payments are available to your agency could not be read.";
  }
}

export type Payment = { paid_on: string; method: string; reference: string };

export const paymentLine = (p: Payment) =>
  `Paid on ${p.paid_on} by ${p.method.replace(/_/g, " ")}, reference ${p.reference}`;
