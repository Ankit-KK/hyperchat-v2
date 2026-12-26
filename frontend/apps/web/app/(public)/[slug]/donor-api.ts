"use client";

import { createApiClient, type ApiResult, type Schemas } from "@hyperchat/api-client";
import { API_BASE_URL } from "../../../lib/api";

/**
 * Every donor call: the donor tier is answered without credentials (no cookie is sent or set), and the status token
 * travels only in the X-Status-Token header, never in a URL. One attempt per call: nothing here retries a payment.
 * The payment routes' responses are untyped in the OpenAPI document, so they are typed here, at this one boundary
 * (backend request: response models for them).
 */
const api = createApiClient({ baseUrl: API_BASE_URL });
const DONOR = { credentials: "omit" as const };
/** The public lists may be cached for a minute; `fresh` skips the browser's, after a refusal showed they are outdated. */
const cached = (fresh: boolean) => (fresh ? { ...DONOR, init: { cache: "no-store" as const } } : DONOR);
const withToken = (token: string) => ({ ...DONOR, init: { headers: { "x-status-token": token } } });

export type Gateway = "razorpay" | "stripe";
export type PaymentOptions = { gateways: Gateway[]; stripe_minimums: Record<string, string> };
export type RazorpayOrder = {
  order_id: string;
  razorpay_order_id: string;
  razorpay_key_id: string;
  amount: number;
  amount_subunits: number;
  currency: string;
  status_token?: string;
  reused?: boolean;
};
export type StripeOrder = {
  order_id: string;
  gateway: "stripe";
  checkout_url: string;
  amount: number;
  amount_subunits: number;
  currency: string;
  status_token?: string;
};
export type Order = RazorpayOrder | StripeOrder;
export type DonationState =
  "pending" | "processing" | "delayed" | "recovery" | "uncertain" | "unsuccessful" | "confirmed";
export type DonationStatus = {
  order_id: string;
  payment_status: "pending" | "success" | "failed";
  amount: number;
  currency: string;
  state: DonationState;
  message: string;
  can_retry: boolean;
};
export type CheckoutBody = Schemas["CheckoutRequest"];

export const isStripe = (order: Order): order is StripeOrder => "checkout_url" in order;

const cast = <T>(result: ApiResult<unknown>) => result as ApiResult<T>;

export type UploadKind = "voice" | "media";
export type Uploaded = { upload_id?: string };
const UPLOAD_TIMEOUT_MS = 60_000; // up to 10 MB on a slow connection; one attempt, never retried

export const donorApi = {
  /** A single-use grant for one upload, valid 10 minutes (it is a credential: header only, never stored). */
  uploadGrant: async (slug: string, kind: UploadKind) =>
    cast<{ grant: string; expires_at: string }>(
      await api.post(
        "/api/v1/public/streamers/{slug}/upload-grant",
        { kind },
        { ...DONOR, params: { slug } },
      ),
    ),
  /** The file itself as the raw body (not multipart), with its own Content-Type and the grant. */
  upload: async (slug: string, kind: UploadKind, grant: string, file: Blob, type: string) =>
    cast<Uploaded>(
      await api.post(
        kind === "voice"
          ? "/api/v1/public/streamers/{slug}/uploads/voice"
          : "/api/v1/public/streamers/{slug}/uploads/media",
        undefined,
        {
          ...DONOR,
          params: { slug },
          raw: { body: file, type },
          timeoutMs: UPLOAD_TIMEOUT_MS,
          init: { headers: { "x-upload-grant": grant } },
        },
      ),
    ),
  /** Asked from the browser only: the API routes by the client's own country (P-1). */
  paymentOptions: async (slug: string) =>
    cast<PaymentOptions>(
      await api.get("/api/v1/public/streamers/{slug}/payment-options", { ...DONOR, params: { slug } }),
    ),
  /** The creator's minimums in the donor's currency (the page itself renders INR). */
  pricing: (slug: string, currency: string) =>
    api.get("/api/v1/public/streamers/{slug}/pricing", { ...DONOR, params: { slug }, query: { currency } }),
  /** The first attempt of a donation: its answer carries the status token, the only time the API shows it. */
  checkout: async (slug: string, body: CheckoutBody) =>
    cast<Order>(
      await api.post("/api/v1/public/streamers/{slug}/donations", body, { ...DONOR, params: { slug } }),
    ),
  /** Reports the Razorpay handler's result; the API checks the signature and writes nothing. */
  confirm: async (
    orderId: string,
    token: string,
    paid: { razorpay_payment_id: string; razorpay_signature: string },
  ) =>
    cast<DonationStatus>(
      await api.post("/api/v1/public/donations/{order_id}/confirm", paid, {
        ...withToken(token),
        params: { order_id: orderId },
      }),
    ),
  status: async (orderId: string, token: string) =>
    cast<DonationStatus>(
      await api.get("/api/v1/public/donations/{order_id}/status", {
        ...withToken(token),
        params: { order_id: orderId },
      }),
    ),
  /**
   * The Viewer Interaction Terms in effect and whether the API requires them (L-C). The answer is cached 60 s;
   * `fresh` skips every cache, after a checkout refused for the terms (docs/legal-acceptance.md).
   */
  viewerTerms: (fresh = false) => api.get("/api/v1/public/legal/viewer-terms", cached(fresh)),
  /** The platform's HyperSound library: the only sounds a donor can buy (a creator's own board audio is not sold). */
  hypersounds: (fresh = false) => api.get("/api/v1/public/hypersounds", cached(fresh)),
  /** The creator's board, when it is on: `buyable` says which of its sounds were offered when the list was made. */
  soundboard: (slug: string, fresh = false) =>
    api.get("/api/v1/public/streamers/{slug}/soundboard", { ...cached(fresh), params: { slug } }),
  /** A short-lived signed URL to hear a sound before buying it (the API allows only what checkout would sell). */
  preview: (slug: string, soundId: string) =>
    api.post(
      "/api/v1/public/streamers/{slug}/sounds/play",
      { sound_id: soundId },
      { ...DONOR, params: { slug } },
    ),
  /** Another attempt of the same donation (no new token): an open Razorpay order comes back as it is (`reused`). */
  attempt: async (orderId: string, token: string, gateway: Gateway) =>
    cast<Order>(
      await api.post(
        "/api/v1/public/donations/{order_id}/attempts",
        { gateway },
        { ...withToken(token), params: { order_id: orderId } },
      ),
    ),
};
