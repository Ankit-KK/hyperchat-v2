import type { LedgerExclusion, LedgerKind, LedgerPayoutBlock } from "./admin";

/**
 * The shadow ledger screen's wording (backend 0093). Everything here is a record of what the platform calculated:
 * nothing is paid, and nothing on the screen can pay.
 */
export const LEDGER_NOTICE =
  "Shadow ledger. These are records of what HyperChat calculated, not payments: nothing here is paid, and no button on this screen can pay anyone.";

export const KINDS: [LedgerKind | "", string][] = [
  ["", "Every kind"],
  ["gross_recognized", "Gross recognized"],
  ["platform_allocation", "Platform share"],
  ["creator_entitlement", "Creator entitlement"],
  ["tds_withheld", "TDS withheld"],
  ["agency_commission_accrued", "Agency commission accrued"],
  ["component_reversal", "Reversal (refund or dispute)"],
  ["fx_settlement_adjustment", "Settlement FX adjustment"],
  ["fx_final_share", "Share at the final exchange rate"],
  ["fx_refund_difference", "HyperChat's exchange difference on a refund"],
  ["held_move", "Money of a rejected donation, to or from the held account"],
];

/** The summary's balance is the ledger's, before anything below is applied: say so wherever it is shown. */
export const BALANCE_BASIS = "Ledger balance before payout blocks and exclusions";

export const EXCLUSIONS: Record<LedgerExclusion, string> = {
  account_missing: "the creator has no payout account",
  account_unverified: "the creator's payout account is not verified",
  fx_unreconciled: "a foreign-currency donation of the creator does not match its settlement evidence",
  payout_gate_closed: "the payout gate of a provider the creator was paid through is closed",
  payout_block: "a payout block is in force for the creator",
};

export const blockText = (b: LedgerPayoutBlock) =>
  `${b.scope === "creator" ? "Creator" : "Donation"} block: ${b.reason.replace(/_/g, " ")} (${b.count})`;

export const kindText = (kind: string) => KINDS.find(([k]) => k === kind)?.[1] ?? kind;

/** A date input's value (YYYY-MM-DD) or nothing; the API refuses a range that runs backwards, so say so first. */
export function rangeProblem(from: string, to: string): string | null {
  return from && to && from > to ? "The first date is after the last date." : null;
}
