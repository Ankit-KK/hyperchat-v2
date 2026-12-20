import type { ApiResult } from "@hyperchat/api-client";
import { adminApi } from "./api";
import { grantHeaders } from "./stepup";

/** The settlement routes (0094, 0099): evidence and sync status. Nothing here moves money. */
export type Provider = "razorpay" | "stripe";
export type SyncProvider = {
  provider: Provider;
  last_success_at: string | null;
  watermark: string | null;
  last_run_at: string | null;
  last_outcome: string | null;
  last_error: string | null;
  stale: boolean;
  request_pending: boolean;
  discrepancies_30d: number;
};
export type Discrepancy = {
  id: number;
  provider: Provider;
  settlement_ref: string | null;
  line_ref: string | null;
  code: string;
  reported_minor: number | null;
  computed_minor: number | null;
  detected_at: string;
};
export type Reconciliation = {
  provider: Provider;
  stage: string;
  settlement_ref: string | null;
  receipt_id: number | null;
  basis: string;
  currency: string;
  provider_net_minor: number | null;
  receipt_total_minor: number | null;
  diff_minor: number | null;
  class: string;
  computed_at: string;
};
export type Batch = {
  id: number;
  source: string;
  provider: Provider;
  label: string;
  sha256: string;
  amount_unit: string;
  rows: number;
  period_from: string | null;
  period_to: string | null;
  imported_at: string;
};
export type Receipt = {
  id: number;
  provider: Provider;
  stage: string;
  settlement_ref: string | null;
  currency: string;
  amount_minor: number;
  received_on: string;
  bank_last4: string | null;
  current: boolean;
};
export type ImportQuery = { provider: Provider; amount_unit: "minor" | "major"; filename: string };
export type ImportResult = { result?: string; rows: number; sha256: string; writes?: boolean };

const BASE = "/api/v1/admin/ledger/settlements";
const cast = <T>(r: ApiResult<unknown>) => r as ApiResult<T>;

export const settlements = {
  sync: async () =>
    cast<{ providers: SyncProvider[]; discrepancies: Discrepancy[] }>(await adminApi.get(`${BASE}/sync`)),
  /** Records a request only; step-up ledger.settlement.sync, asked for even in draft. */
  requestSync: async (provider: Provider, grant: string | null) =>
    cast<{ result: string }>(
      await adminApi.post(`${BASE}/sync`, { provider }, { init: grantHeaders(grant) }),
    ),
  reconciliations: async (openOnly: boolean) =>
    cast<{ reconciliations: Reconciliation[] }>(
      await adminApi.get(`${BASE}/reconciliations`, { query: openOnly ? { open_only: "true" } : {} }),
    ),
  batches: async () => cast<{ batches: Batch[] }>(await adminApi.get(`${BASE}/batches`)),
  receipts: async () => cast<{ receipts: Receipt[] }>(await adminApi.get(`${BASE}/receipts`)),
  /** The report file as the raw body. dryRun writes nothing; a real import is step-up ledger.settlement.import. */
  importFile: async (q: ImportQuery, file: Blob, dryRun: boolean, grant: string | null) =>
    cast<ImportResult>(
      await adminApi.post(`${BASE}/import`, undefined, {
        query: { ...q, dry_run: String(dryRun) },
        raw: { body: file, type: "text/csv" },
        timeoutMs: 60_000, // up to 10 MB: one attempt, never retried
        init: grantHeaders(grant),
      }),
    ),
};

/** The file's SHA-256, as the API computes it: the import's step-up target names it. */
export async function fileSha256(file: Blob): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}
