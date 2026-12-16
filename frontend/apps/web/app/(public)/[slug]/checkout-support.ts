"use client";

/**
 * The donation's status token, kept for one order only, in this tab's sessionStorage: it has to survive the Stripe
 * redirect and a reload, and nothing else (never localStorage, never a URL). Removed once the donation is final.
 */
const KEY = (orderId: string) => `hyperchat:donation:${orderId}`;
const ORDER_ID = /^[A-Za-z0-9_-]{1,64}$/;

export const tokenStore = {
  put(orderId: string, token: string) {
    try {
      sessionStorage.setItem(KEY(orderId), token);
    } catch {
      // Storage blocked (private mode): the page still holds the token in memory for this visit.
    }
  },
  get(orderId: string): string | null {
    if (!ORDER_ID.test(orderId)) return null;
    try {
      const token = sessionStorage.getItem(KEY(orderId));
      return token && /^[0-9a-f]{64}$/.test(token) ? token : null;
    } catch {
      return null;
    }
  },
  clear(orderId: string) {
    try {
      sessionStorage.removeItem(KEY(orderId));
    } catch {
      // nothing stored
    }
  },
};

/** What Razorpay Checkout reports. `failed` only says one try failed: the order stays open and can be paid again. */
export type RazorpayOutcome =
  { kind: "paid"; razorpay_payment_id: string; razorpay_signature: string } | { kind: "dismissed" };

type RazorpayOptions = {
  key: string;
  order_id: string;
  amount: number;
  currency: string;
  name: string;
  description: string;
  prefill?: { name?: string };
  theme?: { color?: string };
  handler: (response: { razorpay_payment_id: string; razorpay_signature: string }) => void;
  modal: { ondismiss: () => void };
};
type RazorpayInstance = { open(): void };
declare global {
  interface Window {
    Razorpay?: new (options: RazorpayOptions) => RazorpayInstance;
  }
}

export const RAZORPAY_SCRIPT = "https://checkout.razorpay.com/v1/checkout.js";
let loading: Promise<void> | null = null;

/** Loads checkout.js once. The CSP allows it because a nonce'd script inserts it ('strict-dynamic'). */
export function loadRazorpay(): Promise<void> {
  if (window.Razorpay) return Promise.resolve();
  loading ??= new Promise<void>((resolve, reject) => {
    const script = document.createElement("script");
    script.src = RAZORPAY_SCRIPT;
    script.async = true;
    script.onload = () => resolve();
    script.onerror = () => {
      loading = null;
      reject(new Error("Razorpay Checkout could not be loaded"));
    };
    document.head.appendChild(script);
  });
  return loading;
}

/**
 * Opens Razorpay Checkout for an order the API created. Every payment field comes from the API's answer (key, order,
 * amount in subunits, currency); only the labels are the page's own.
 */
export async function payWithRazorpay(
  order: { razorpay_key_id: string; razorpay_order_id: string; amount_subunits: number; currency: string },
  labels: { creator: string; donor: string; color?: string },
): Promise<RazorpayOutcome> {
  await loadRazorpay();
  const Razorpay = window.Razorpay;
  if (!Razorpay) throw new Error("Razorpay Checkout could not be loaded");
  return new Promise((resolve) => {
    new Razorpay({
      key: order.razorpay_key_id,
      order_id: order.razorpay_order_id,
      amount: order.amount_subunits,
      currency: order.currency,
      name: "HyperChat",
      description: `Support ${labels.creator}`,
      prefill: { name: labels.donor },
      theme: labels.color ? { color: labels.color } : undefined,
      handler: (response) => resolve({ kind: "paid", ...response }),
      modal: { ondismiss: () => resolve({ kind: "dismissed" }) },
    }).open();
  });
}

/** The longest message the creator allows for this amount: the highest tier the amount reaches (500 without tiers). */
export function messageLimit(
  tiers: { min_amount: number; max_chars: number }[] | null | undefined,
  amount: number,
): number {
  if (!tiers?.length) return 500;
  const reached = tiers.filter((tier) => amount >= tier.min_amount);
  const pool = reached.length ? reached : [tiers.reduce((a, b) => (a.max_chars <= b.max_chars ? a : b))];
  // Below every tier the amount is under the text minimum, which the API refuses anyway: the smallest limit.
  return Math.max(...pool.map((tier) => tier.max_chars));
}

/** The states the API stops changing on its own; the others are polled. */
export const FINAL_STATES = new Set(["confirmed", "unsuccessful"]);
