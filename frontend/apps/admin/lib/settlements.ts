import type { ApiResult } from "@hyperchat/api-client";
import { adminApi } from "./api";

/** The settlement reads (0094, 0099): evidence and sync status. Read only; no write is offered here. */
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
  currency: string | null; // null: the lines carry more than one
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
const BASE = "/api/v1/admin/ledger/settlements";
const cast = <T>(r: ApiResult<unknown>) => r as ApiResult<T>;

export const settlements = {
  sync: async () =>
    cast<{ providers: SyncProvider[]; discrepancies: Discrepancy[] }>(await adminApi.get(`${BASE}/sync`)),
  reconciliations: async (openOnly: boolean) =>
    cast<{ reconciliations: Reconciliation[] }>(
      await adminApi.get(`${BASE}/reconciliations`, { query: openOnly ? { open_only: "true" } : {} }),
    ),
  batches: async () => cast<{ batches: Batch[] }>(await adminApi.get(`${BASE}/batches`)),
  receipts: async () => cast<{ receipts: Receipt[] }>(await adminApi.get(`${BASE}/receipts`)),
};
