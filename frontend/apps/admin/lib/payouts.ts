import { sha256Hex } from "./canonical";
import type { ApiResult } from "@hyperchat/api-client";
import type { PayoutApprover, PayoutBatch, PayoutEvent } from "./admin";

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

/** Rejected, expired and exported end a batch (0097); a manifest alone does not. An event unknown here ends it too. */
export const isEnded = (b: PayoutBatch) => !!b.closed_as && b.closed_as !== "manifested";
/** Its manifest is built and it is not ended: it can still be rejected, and nothing else is offered here. */
export const isManifested = (b: PayoutBatch) =>
  !isEnded(b) && (b.closed_as === "manifested" || !!b.manifest_sha256);

/** What happened to a batch, in words. */
export function batchState(b: PayoutBatch): string {
  if (b.closed_as === "exported") return "closed: exported as a file, final (nothing paid)";
  if (b.closed_as === "rejected" || b.closed_as === "expired") return `closed: ${b.closed_as} (nothing paid)`;
  if (isEnded(b)) return `closed: ${b.closed_as} (a state this page does not know)`;
  if (isManifested(b)) return "shadow manifest built, not exported, not paid; the owner can still reject it";
  if (b.approvals > 0) return `approved by ${b.approvals} (shadow), not paid`;
  return "open: waiting for the owner's approval (shadow, not paid)";
}

const WINDOW_MS = 3 * 24 * 3600 * 1000; // the database's cap (0090); the owner's policy can only shorten it
export type PastWindow = { window: "approval" | "export"; by: "database" | "estimate" };
/** Approving and building count from the build, exporting from the manifest (0097). */
export const windowOf = (b: PayoutBatch) => (isManifested(b) ? "export" : "approval");
/**
 * Display only: the window a batch that is not ended is past. The database's own answer (0141) is taken as it is. Only
 * an older API, which returns no window, gets an estimate by this computer's clock; the time of the manifest is then
 * in the batch's events alone.
 */
export function pastWindow(b: PayoutBatch, events: PayoutEvent[] = []): PastWindow | null {
  if (isEnded(b)) return null;
  const window = windowOf(b);
  if (b.window_has_passed !== undefined) return b.window_has_passed ? { window, by: "database" } : null;
  const from = window === "export" ? events.find((e) => e.event === "manifested")?.recorded_at : b.built_at;
  return from && Date.now() - Date.parse(from) > WINDOW_MS ? { window, by: "estimate" } : null;
}
/** The same in the list, in a few words. */
export const pastWindowMark = ({ window, by }: PastWindow) =>
  by === "database"
    ? `${window} window has passed, not recorded as expired`
    : `probably past its ${window} window (estimate)`;
/** `ended`: the database's end of the window as shown; an estimate has none. */
export function pastWindowNotice({ window, by }: PastWindow, ended: string): string {
  const refuses =
    window === "approval"
      ? "refuses to approve the batch or build its manifest once the window has passed, so neither is offered here. "
      : "refuses to export the batch once the window has passed. ";
  return (
    (by === "database"
      ? `The ${window} window of this batch has passed: it ended ${ended}, by the database's clock. The batch is not recorded as expired. This is information only and changes nothing: the database checks the window again itself, and `
      : (window === "approval"
          ? "This batch is probably past its approval window: it was built more than 3 days ago. "
          : "This batch is probably past its export window: its manifest was built more than 3 days ago. ") +
        "This is an estimate from that time and this computer's clock, not the database's recorded state. The real window can be shorter than 3 days, never longer. The database decides, and ") +
    refuses +
    "The next payout run records the expiry, unless every provider's payout gate is closed then. The owner can still reject the batch."
  );
}

/** Approve and Reject are left out only when the database says this account is not the approver (0141). */
export const mayDecide = (a: PayoutApprover) => a.you_are_approver !== false;
export const notApproverNotice = (a: PayoutApprover) =>
  (a.approver_recorded === false
    ? "No approver is recorded now, so nobody can approve or reject this batch, and neither is offered here."
    : "Your account is not the recorded approver, so Approve and Reject are not offered here.") +
  " The database decides in any case.";
/** Whether this account approved the batch: "you" (0141), or its own id from an older API. */
export const approvedBy = (events: PayoutEvent[], admin: string) =>
  events.some((e) => e.event === "approved" && (e.actor === "you" || e.actor_user_id === admin));

/** Said before any passkey step: the API refuses every other account only after it (0090, 0097). */
export const OWNER_ONLY_NOTICE =
  "Only the platform owner's recorded account can approve or reject a batch. Another administrator is refused, and only after the passkey step. Once the owner has approved a batch, any administrator can build its shadow manifest.";

const REBUILD = "The owner can reject this batch; a new one then has to be built.";
/** The refusals whose API sentence leaves the reader guessing. Each rolls back before anything is written. */
const REFUSALS: Record<string, string> = {
  payout_block: `A payment block is in force for a creator in this batch. Resolve the block and try again. ${REBUILD}`,
  payout_gate_closed:
    "The payout gate is closed for every provider, or for one that a creator in this batch was paid through. Check the payment monitors and their evidence, then try again.",
  balance_changed: `A creator's balance fell after this batch was built (a refund, a hold or a dispute). ${REBUILD}`,
  blocks_present: `A creator in this batch is blocked or on hold now, or payment accounting is not active. ${REBUILD}`,
  account_changed: `A creator's payout account changed after this batch was built. ${REBUILD}`,
  busy: "Another payout action or a payment update is in progress. Try again in a moment.",
};
export function plainly<T>(r: ApiResult<T>): ApiResult<T> {
  if (r.ok || r.error.kind !== "http") return r;
  const text = r.error.code && REFUSALS[r.error.code];
  return text
    ? { ...r, error: { ...r.error, error: `${text} Nothing was recorded and nothing was paid.` } }
    : r;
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
