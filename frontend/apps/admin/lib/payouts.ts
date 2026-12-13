import { sha256Hex } from "./canonical";
import type { PayoutBatch } from "./admin";

/**
 * Shadow payout batches (backend 0090). Every batch, approval and manifest is shadow: this module only words what the
 * API says and checks what the screen is about to hand over. Nothing here, and nothing on the screen, can pay anyone.
 */
export const SHADOW_NOTICE =
  "Shadow payout batches. Nothing here pays anyone: no money moves, no instruction is sent to a bank, and no button on this screen causes a real payout.";

export type Built<T> = { ok: true; body: T } | { ok: false; text: string };

/** The reject form: the API wants 10 to 500 characters and hashes them as the definer trims them (spaces only). */
export function rejectReason(input: string): Built<string> {
  const reason = input.replace(/^ +| +$/g, "");
  if (reason.length < 10 || reason.length > 500)
    return { ok: false, text: "Give the reason in 10 to 500 characters." };
  return { ok: true, body: reason };
}

/** What happened to a batch, in words. */
export function batchState(b: PayoutBatch): string {
  if (b.closed_as) return `closed: ${b.closed_as}`;
  if (b.approvals > 0) return `approved by ${b.approvals} (shadow), not paid`;
  return "open: waiting for the owner's approval (shadow, not paid)";
}

/** The manifest is offered only when the SHA-256 of its bytes is the one the database recorded. */
export async function manifestMatches(text: string, recorded: string | null): Promise<boolean> {
  if (!recorded) return false;
  try {
    return (await sha256Hex(text)) === recorded;
  } catch {
    return false;
  }
}
