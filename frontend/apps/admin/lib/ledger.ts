import type { LedgerKind } from "./admin";

/**
 * The shadow ledger screen's wording (backend 9008). Everything here is a record of what the platform calculated:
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
];

export const kindText = (kind: string) => KINDS.find(([k]) => k === kind)?.[1] ?? kind;

/** A date input's value (YYYY-MM-DD) or nothing; the API refuses a range that runs backwards, so say so first. */
export function rangeProblem(from: string, to: string): string | null {
  return from && to && from > to ? "The first date is after the last date." : null;
}
