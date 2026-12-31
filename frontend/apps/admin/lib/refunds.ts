import { major, type Capture, type RefundRow, type Resolution } from "./admin";

/** Shown above both lists of payments to refund; also in docs/operations/legacy-cutover.md. */
export const CHECK_BEFORE_REFUND =
  "Check the payment at the provider before you refund it. For a Stripe payment, ask first whether the partner has already been asked.";

/** The refund-confirmation form (POST /admin/payments/refund-queue/{payment_id}/confirm): a reason and a reference. */
export type Built<T> = { ok: true; body: T } | { ok: false; text: string };

export function refundBody(input: {
  reason: string;
  reference: string;
}): Built<{ reason: string; reference: string }> {
  const reason = input.reason.trim();
  const reference = input.reference.trim();
  if (!reason || reason.length > 500) return { ok: false, text: "Give the reason (up to 500 characters)." };
  // the passkey signs the reason, and the signed form takes no control characters
  if (/\p{Cc}/u.test(reason)) return { ok: false, text: "Write the reason as one line of plain text." };
  if (!reference || reference.length > 120)
    return { ok: false, text: "Enter the provider's refund reference (up to 120 characters)." };
  return { ok: true, body: { reason, reference } };
}

/** An amount in the currency's smallest unit; what is not known is said so, never shown as 0. */
export const amountText = (minor: unknown, currency: unknown): string =>
  typeof minor !== "number"
    ? "amount not known"
    : typeof currency === "string" && currency
      ? major(minor, currency)
      : `${minor} in the smallest unit, currency not known`;

/** What signed evidence shows as refunded: 0 means none is on record. */
export const refundedText = (minor: unknown, currency: unknown): string =>
  minor === 0 ? "none recorded" : amountText(minor, currency);

/**
 * The values of an approval that this screen shows or sent itself, under the names the passkey signs (0134). The API
 * names all of them in its answer, and it must name exactly these.
 */
export const refundApproval = (r: RefundRow, body: { reason: string; reference: string }) => ({
  account: r.account ?? null,
  alert_id: r.alert_id,
  amount_minor: r.captured_paise,
  currency: r.currency,
  donation_id: r.donation_id,
  order_id: r.order_id,
  provider: r.provider,
  refunded_minor: r.refunded_paise,
  ...body,
});
export const captureApproval = (c: Capture, body: Resolution) => ({
  account: c.account,
  alert_id: c.id,
  amount_minor: c.amount_paise,
  currency: c.currency,
  donation_id: c.imported_donation_id,
  order_id: c.order_id,
  provider: c.provider,
  refunded_minor: c.refunded_paise,
  resolution: body.reason,
  refund_id: body.refund_id ?? null,
});

const STATES: Record<RefundRow["state"], string> = {
  queued: "queued: no refund recorded yet",
  operator_confirmed: "confirmed by an operator, waiting for the provider's signed evidence",
  refund_partial: "partly refunded",
  refunded: "refunded",
  resolved: "resolved",
};
export const refundStateText = (state: RefundRow["state"]) => STATES[state] ?? state;
