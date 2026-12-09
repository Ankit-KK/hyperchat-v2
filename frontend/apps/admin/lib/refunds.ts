import type { RefundRow } from "./admin";

/** The refund-confirmation form (POST /admin/payments/refund-queue/{payment_id}/confirm): a reason and a reference. */
export type Built<T> = { ok: true; body: T } | { ok: false; text: string };

export function refundBody(input: {
  reason: string;
  reference: string;
}): Built<{ reason: string; reference: string }> {
  const reason = input.reason.trim();
  const reference = input.reference.trim();
  if (!reason || reason.length > 500) return { ok: false, text: "Give the reason (up to 500 characters)." };
  if (!reference || reference.length > 120)
    return { ok: false, text: "Enter the provider's refund reference (up to 120 characters)." };
  return { ok: true, body: { reason, reference } };
}

const STATES: Record<RefundRow["state"], string> = {
  queued: "queued: no refund recorded yet",
  operator_confirmed: "confirmed by an operator, waiting for the provider's signed evidence",
  refund_partial: "partly refunded",
  refunded: "refunded",
  resolved: "resolved",
};
export const refundStateText = (state: RefundRow["state"]) => STATES[state] ?? state;
