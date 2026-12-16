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

/** Rejected, expired and exported end a batch (0097); a manifest alone does not. */
const ENDED = ["rejected", "expired", "exported"];
export const isEnded = (b: PayoutBatch) => !!b.closed_as && ENDED.includes(b.closed_as);
/** Its manifest is built and it is not ended: it can still be rejected, and nothing else is offered here. */
export const isManifested = (b: PayoutBatch) =>
  !isEnded(b) && (b.closed_as === "manifested" || !!b.manifest_sha256);

/** What happened to a batch, in words. */
export function batchState(b: PayoutBatch): string {
  if (b.closed_as === "exported") return "closed: exported as a file (nothing paid)";
  if (isEnded(b)) return `closed: ${b.closed_as}`;
  if (isManifested(b)) return "shadow manifest built, not exported, not paid";
  if (b.approvals > 0) return `approved by ${b.approvals} (shadow), not paid`;
  return "open: waiting for the owner's approval (shadow, not paid)";
}

/** Said before any passkey step: the API refuses every other account only after it. */
export const OWNER_ONLY_NOTICE =
  "Only the platform owner's recorded account can approve, reject or build the manifest of a batch. Another administrator is refused, and only after the passkey step.";

/** The manifest is offered only when the SHA-256 of its bytes is the one the database recorded. */
export async function manifestMatches(text: string, recorded: string | null): Promise<boolean> {
  if (!recorded) return false;
  try {
    return (await sha256Hex(text)) === recorded;
  } catch {
    return false;
  }
}
