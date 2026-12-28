"use client";

import { Alert, Button, Label } from "@hyperchat/ui";
import { useCallback, useEffect, useId, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { Field, failure, text, type Outcome } from "../../../components/forms";
import { FINAL_STATES, messageLimit, payWithRazorpay, tokenStore } from "./checkout-support";
import {
  donorApi,
  isStripe,
  type DonationStatus,
  type Gateway,
  type Order,
  type PaymentOptions,
} from "./donor-api";
import type { Creator, Pricing } from "./creator";
import { KIND_LABELS, kindsFor, minimumFor, SoundPicker, type Kind } from "./attachments";
import {
  ImagePicker,
  mediaLimitBytes,
  uploadAttachment,
  VOICE_TYPE,
  voiceMaxSeconds,
  VoiceRecorder,
} from "./uploads";
import { isTermsRefusal, useViewerTerms } from "./viewer-terms";
import { ViewerTermsBox } from "./viewer-terms-box";
import "./razorpay-checkout.css";

/** The currencies the API takes (backend/app/public/pricing.py); anything else is a 400 there. */
export const CURRENCIES = ["INR", "USD", "EUR", "GBP", "AED", "AUD", "CAD", "PHP"] as const;
export const POLL_MS = 5_000; // the status bucket (60/min per IP) is shared with payment-options
export const AI_PROMPT_MAX = 500; // backend/app/payments/rules.py AI_PROMPT_MAX
/** The website's pages for donors (forwarded on this host, so plain paths). */
export const DONOR_POLICIES = [
  ["Viewer Terms", "/viewer-terms"],
  ["Refunds", "/cancellation-refunds"],
  ["Privacy", "/privacy-policy"],
] as const;
export const POLL_LIMIT = 36; // three minutes, then the donor is told the check continues server-side

/** `first`: the order the first checkout returned, opened at once (a reload or a Stripe return has none). */
type Donation = { orderId: string; token: string; gateway: Gateway; name: string; first?: Order };
type Props = { creator: Creator; pricing: Pricing | null; accent: string };

/**
 * The donation flow of a creator page (Phase 2 spine: text donations). Success is shown only when the API's status
 * says `confirmed`; one POST /donations per donation, later tries go through /attempts with the same token.
 */
export function DonatePanel({ creator, pricing, accent }: Props) {
  const [options, setOptions] = useState<PaymentOptions | null>(null);
  const [picked, setDonation] = useState<Donation | null>(null);
  // The Stripe return: /{slug}?order_id=…&payment=stripe|cancelled. Read on the client only (the server sees "").
  const search = useSyncExternalStore(
    noSubscribe,
    () => window.location.search,
    () => "",
  );
  const { returned, resumed } = useMemo(() => stripeReturn(search), [search]);
  const donation = picked ?? resumed;

  useEffect(() => {
    // Asked from the browser: the API routes by this visitor's own country (P-1).
    void donorApi.paymentOptions(creator.slug).then((result) => {
      setOptions(result.ok ? result.data : { gateways: ["razorpay"], stripe_minimums: {} });
    });
  }, [creator.slug]);

  if (returned === "unknown") {
    return (
      <Alert tone="info">
        Your payment is being processed by the payment provider. If it went through, {creator.name} receives
        it shortly; this browser tab cannot show its status.
      </Alert>
    );
  }
  if (donation) {
    return (
      <DonationProgress
        creator={creator}
        accent={accent}
        donation={donation}
        cancelled={returned === "cancelled"}
        canUseRazorpay={!!options?.gateways.includes("razorpay")}
        onSwitch={setDonation}
      />
    );
  }
  return <DonateForm creator={creator} pricing={pricing} options={options} onStarted={setDonation} />;
}

const noSubscribe = () => () => {};

/**
 * The API's refusals of the uploaded file itself. It sends no reason code, only these texts (ATTACHMENT_ERRORS and
 * check_upload_age in backend/app/payments/rules.py, _attachment in service.py).
 */
const FILE_REFUSED = [
  "Invalid voice message",
  "Invalid media",
  "This upload has expired. Please upload the file again.",
  "Attachment not found",
];

const REPORTED_NOT_CONFIRMED: Outcome = {
  tone: "error",
  text: "Your payment was reported, but this page could not confirm it yet. Please don't pay again; it keeps checking.",
};

/**
 * After a payment is reported on a page that came back from Stripe with ?payment=cancelled: the URL says "stripe"
 * instead (order_id kept), so a reload resumes the donation without the "left Stripe unpaid" retry.
 */
function forgetStripeCancel() {
  const params = new URLSearchParams(window.location.search);
  if (params.get("payment") !== "cancelled") return;
  params.set("payment", "stripe");
  window.history.replaceState(window.history.state, "", `?${params}`); // same path, only the query changes
}

/** The token is this tab's, for that order only: without it the page cannot ask for the status. */
function stripeReturn(search: string): {
  returned: "stripe" | "cancelled" | "unknown" | null;
  resumed: Donation | null;
} {
  const params = new URLSearchParams(search);
  const orderId = params.get("order_id");
  const payment = params.get("payment");
  if (!orderId || (payment !== "stripe" && payment !== "cancelled")) return { returned: null, resumed: null };
  const token = tokenStore.get(orderId);
  if (!token) return { returned: "unknown", resumed: null };
  return { returned: payment, resumed: { orderId, token, gateway: "stripe", name: "" } };
}

function DonateForm({
  creator,
  pricing,
  options,
  onStarted,
}: Omit<Props, "accent"> & { options: PaymentOptions | null; onStarted: (d: Donation) => void }) {
  const ids = { currency: useId(), message: useId(), prompt: useId() };
  const kinds = kindsFor(creator);
  const [kind, setKind] = useState<Kind>("text");
  const [sound, setSound] = useState("");
  const [refusedSounds, setRefusedSounds] = useState(0); // each refusal loads the list again
  const [recording, setRecording] = useState<Blob | null>(null);
  const [picture, setPicture] = useState<File | null>(null);
  // The last file uploaded and its identifier (valid 23 h): a refused checkout tried again does not upload it again.
  const uploaded = useRef<{ file: Blob; id: string } | null>(null);
  const [stage, setStage] = useState<"upload" | "pay">("pay");
  const [currency, setCurrency] = useState<string>("INR");
  const [fetched, setFetched] = useState<{ currency: string; data: Pricing | null } | null>(null);
  const own = currency === (pricing?.currency ?? "INR") && pricing;
  const prices = own ? pricing : fetched?.currency === currency ? fetched.data : null;
  const [amount, setAmount] = useState("");
  const [gateway, setGateway] = useState<Gateway>("razorpay");
  const [pending, setPending] = useState(false);
  const inFlight = useRef(false); // state lags a render; two submits in one tick must still send once
  const [outcome, setOutcome] = useState<Outcome>(null);
  const terms = useViewerTerms();
  const both = !!options && options.gateways.includes("razorpay") && options.gateways.includes("stripe");
  const onlyStripe = !!options && options.gateways.length === 1 && options.gateways[0] === "stripe";
  const chosen: Gateway = onlyStripe ? "stripe" : both ? gateway : "razorpay";

  useEffect(() => {
    if (own) return;
    let live = true;
    void donorApi
      .pricing(creator.slug, currency)
      .then((r) => live && setFetched({ currency, data: r.ok ? r.data : null }));
    return () => {
      live = false;
    };
  }, [creator.slug, currency, own]);

  const limit = messageLimit(prices?.message_char_tiers, Number(amount) || 0);
  const voiceMax =
    kind === "voice" && prices ? voiceMaxSeconds(prices.voice_duration_tiers, Number(amount) || 0) : null;
  const stripeMinimum = chosen === "stripe" ? options?.stripe_minimums[currency] : undefined;

  async function onSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (inFlight.current) return; // one POST /donations per donation, never two from a double click
    inFlight.current = true;
    setPending(true);
    setOutcome(null);
    let leaving = false; // on the way to Stripe: the form stays locked until the page unloads
    try {
      const form = new FormData(event.currentTarget);
      const name = text(form, "name").trim();
      const message = text(form, "message").trim();
      if (kind === "hypersound" && !sound) return setOutcome({ tone: "error", text: "Choose a sound." });
      if (terms.doc && !terms.confirmation) {
        return setOutcome({ tone: "error", text: "Please confirm the Viewer Interaction Terms." });
      }
      const file = kind === "voice" ? recording : kind === "media" ? picture : null;
      if (kind === "voice" && !file)
        return setOutcome({ tone: "error", text: "Record a voice message first." });
      if (kind === "media" && !file) return setOutcome({ tone: "error", text: "Choose a picture first." });
      let uploadId: string | null = null;
      if (file) {
        if (uploaded.current?.file === file) uploadId = uploaded.current.id;
        else {
          setStage("upload");
          const up = await uploadAttachment(
            creator.slug,
            kind as "voice" | "media",
            file,
            kind === "voice" ? VOICE_TYPE : file.type,
          );
          setStage("pay");
          if (!up.ok) return setOutcome(up.outcome);
          uploaded.current = { file, id: up.id };
          uploadId = up.id;
        }
      }
      // One attachment per donation, and a message only with a text one: the API refuses anything else. Only the
      // identifier in use is sent: an API without these fields then still takes the other kinds.
      const result = await donorApi.checkout(creator.slug, {
        name,
        amount: text(form, "amount").trim(), // a decimal string: the API takes at most 2 decimals, exactly
        currency,
        message: kind === "text" ? message || null : null,
        ...(kind === "voice" && { voice_upload_id: uploadId }),
        ...(kind === "media" && { media_upload_id: uploadId }),
        ...(kind === "hypersound" && { sound_id: sound }),
        ai_kind: kind === "ai_sfx" ? "sfx" : kind === "ai_music" ? "music" : null,
        ai_prompt: kind === "ai_sfx" || kind === "ai_music" ? text(form, "prompt").trim() : null,
        gateway: chosen,
        ...(terms.confirmation && { viewer_terms: terms.confirmation }),
      });
      if (isTermsRefusal(result)) return setOutcome({ tone: "error", text: await terms.reload() });
      if (!result.ok) {
        const refused =
          result.error.kind === "http" && result.error.status === 400 ? result.error.error : null;
        // Forgotten, so the next try uploads the same file again without the donor picking it again.
        if (refused && FILE_REFUSED.includes(refused)) uploaded.current = null;
        if (refused !== "Invalid HyperSound") return setOutcome(failure(result));
        setSound("");
        setRefusedSounds((n) => n + 1);
        return setOutcome({
          tone: "error",
          text: "This sound was changed or is no longer available. Please choose a sound again.",
        });
      }
      const order = result.data;
      if (!order.status_token) {
        return setOutcome({ tone: "error", text: "The payment could not be started. Please try again." });
      }
      tokenStore.put(order.order_id, order.status_token);
      if (isStripe(order)) {
        leaving = true;
        window.location.assign(order.checkout_url); // Stripe returns to this page with ?order_id=&payment=
        return setOutcome({ tone: "info", text: "Opening Stripe Checkout…" });
      }
      onStarted({
        orderId: order.order_id,
        token: order.status_token,
        gateway: "razorpay",
        name,
        first: order,
      });
    } finally {
      if (!leaving) {
        inFlight.current = false;
        setPending(false);
      }
    }
  }

  return (
    <form method="post" onSubmit={onSubmit} className="mt-5 space-y-4">
      <Field label="Your name" name="name" required maxLength={100} autoComplete="nickname" />
      <div className="grid grid-cols-[1fr_auto] gap-3">
        <Field
          label="Amount"
          name="amount"
          required
          inputMode="decimal"
          pattern="[0-9]+(\.[0-9]{1,2})?"
          value={amount}
          onChange={(e) => setAmount(e.target.value)}
        />
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.currency}>Currency</Label>
          <select
            id={ids.currency}
            value={currency}
            onChange={(e) => setCurrency(e.target.value)}
            className="h-10 rounded-md border border-border bg-background px-3"
          >
            {CURRENCIES.map((c) => (
              <option key={c}>{c}</option>
            ))}
          </select>
        </div>
      </div>
      {kinds.length > 1 && (
        <fieldset className="space-y-2">
          <legend className="text-sm font-medium">What to send</legend>
          <div className="flex flex-wrap gap-x-4 gap-y-2">
            {kinds.map((k) => (
              <label key={k} className="flex items-center gap-2 text-sm">
                <input type="radio" name="kind" value={k} checked={kind === k} onChange={() => setKind(k)} />
                {KIND_LABELS[k]}
              </label>
            ))}
          </div>
        </fieldset>
      )}
      {prices && (
        <p className="text-sm text-muted-foreground">
          Minimum {formatMoney(minimumFor(prices, kind), prices.currency)}
          {kind === "text" && prices.tts_enabled && creator.tts_enabled
            ? `; messages from ${formatMoney(prices.min_tts, prices.currency)} are read aloud on stream`
            : ""}
          {kind === "ai_sfx" ? `; the sound plays for up to ${prices.ai_sfx_seconds} seconds` : ""}
          {kind === "ai_music" ? `; the music plays for up to ${prices.ai_music_seconds} seconds` : ""}.
        </p>
      )}
      {kind === "text" && (
        <div className="space-y-1">
          <Label htmlFor={ids.message}>Message (optional)</Label>
          <textarea
            id={ids.message}
            name="message"
            rows={3}
            maxLength={limit}
            aria-describedby={`${ids.message}-hint`}
            className="w-full rounded-md border border-border bg-background px-3 py-2"
          />
          <p id={`${ids.message}-hint`} className="text-xs text-muted-foreground">
            Up to {limit} characters for this amount.
          </p>
        </div>
      )}
      {kind === "voice" &&
        (voiceMax === null ? (
          <p className="text-sm text-muted-foreground">Loading the voice limits…</p>
        ) : (
          <VoiceRecorder maxSeconds={voiceMax} value={recording} onChange={setRecording} />
        ))}
      {kind === "media" && (
        <ImagePicker limitBytes={mediaLimitBytes(creator)} value={picture} onChange={setPicture} />
      )}
      {kind === "hypersound" && (
        <SoundPicker
          key={refusedSounds}
          creator={creator}
          value={sound}
          onChange={setSound}
          fresh={refusedSounds > 0}
        />
      )}
      {(kind === "ai_sfx" || kind === "ai_music") && (
        <div className="space-y-1">
          <Label htmlFor={ids.prompt}>Describe the {kind === "ai_sfx" ? "sound" : "music"}</Label>
          <textarea
            id={ids.prompt}
            name="prompt"
            rows={2}
            required
            maxLength={AI_PROMPT_MAX}
            aria-describedby={`${ids.prompt}-hint`}
            className="w-full rounded-md border border-border bg-background px-3 py-2"
          />
          <p id={`${ids.prompt}-hint`} className="text-xs text-muted-foreground">
            Up to {AI_PROMPT_MAX} characters. It is made after the payment and plays on stream when ready.
          </p>
        </div>
      )}
      {both && (
        <fieldset className="space-y-2">
          <legend className="text-sm font-medium">Pay with</legend>
          {(["razorpay", "stripe"] as const).map((g) => (
            <label key={g} className="flex items-center gap-2 text-sm">
              <input
                type="radio"
                name="gateway"
                value={g}
                checked={gateway === g}
                onChange={() => setGateway(g)}
              />
              {g === "razorpay" ? "Razorpay (UPI, cards, netbanking)" : "Stripe (international cards)"}
            </label>
          ))}
        </fieldset>
      )}
      {stripeMinimum && (
        <p className="text-sm text-muted-foreground">
          Stripe minimum: {formatMoney(Number(stripeMinimum), currency)}.
        </p>
      )}
      {terms.doc && <ViewerTermsBox doc={terms.doc} checked={terms.ticked} onChange={terms.setTicked} />}
      {outcome && <Alert tone={outcome.tone}>{outcome.text}</Alert>}
      <Button
        type="submit"
        size="lg"
        disabled={pending || !options}
        aria-busy={pending}
        className="w-full sm:w-auto"
      >
        {pending ? (stage === "upload" ? "Uploading…" : "Starting payment…") : "Send"}
      </Button>
      {/* The website's own policies (W-2, owner 2026-12-08): links only, never a V2 copy; a new tab keeps the form. */}
      <nav aria-label="Policies">
        <ul className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
          {DONOR_POLICIES.map(([label, href]) => (
            <li key={href}>
              <a href={href} target="_blank" rel="noopener" className="underline hover:text-foreground">
                {label}
              </a>
            </li>
          ))}
        </ul>
      </nav>
    </form>
  );
}

/**
 * One donation after its first attempt: pays (Razorpay), confirms once, then polls the API's status until it is final
 * or the poll budget is spent. Only `confirmed` is shown as success.
 */
function DonationProgress({
  creator,
  accent,
  donation,
  cancelled,
  canUseRazorpay,
  onSwitch,
}: {
  creator: Creator;
  accent: string;
  donation: Donation;
  cancelled: boolean;
  canUseRazorpay: boolean;
  onSwitch: (d: Donation) => void;
}) {
  const [status, setStatus] = useState<DonationStatus | null>(null);
  const [note, setNote] = useState<Outcome>(null);
  const [busy, setBusy] = useState(false);
  const [dismissed, setDismissed] = useState(false); // the donor closed the Razorpay window unpaid
  // A payment was reported in this tab: from then on no retry is offered in pending, whatever the URL says.
  const [reported, setReported] = useState(false);
  const [polls, setPolls] = useState(0);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const delay = useRef(POLL_MS);

  const poll = useCallback(async () => {
    const result = await donorApi.status(donation.orderId, donation.token);
    if (result.ok) {
      delay.current = POLL_MS;
      setStatus(result.data);
      if (FINAL_STATES.has(result.data.state)) {
        if (result.data.state === "confirmed") tokenStore.clear(donation.orderId);
        return;
      }
    } else if (result.error.kind === "http" && result.error.status === 429) {
      delay.current = Math.min(delay.current * 2, 60_000); // slow down; not a failure
    }
    setPolls((n) => n + 1);
  }, [donation.orderId, donation.token]);

  useEffect(() => {
    if (status && FINAL_STATES.has(status.state)) return;
    if (polls >= POLL_LIMIT) return;
    timer.current = setTimeout(() => void poll(), polls === 0 && !donation.first ? 0 : delay.current);
    return () => {
      if (timer.current) clearTimeout(timer.current);
    };
  }, [poll, polls, status, donation.first]);

  const pay = useCallback(
    async (order: Order) => {
      if (isStripe(order)) {
        window.location.assign(order.checkout_url);
        return;
      }
      setBusy(true);
      try {
        let outcome: Awaited<ReturnType<typeof payWithRazorpay>>;
        try {
          outcome = await payWithRazorpay(order, {
            creator: creator.name,
            donor: donation.name,
            color: accent,
          });
        } catch {
          // The window never opened (checkout.js blocked or failed to load): nothing can have been paid through it,
          // so it counts as a closed window and Pay again is offered (through /attempts).
          setDismissed(true);
          setNote({ tone: "error", text: "Razorpay Checkout could not be opened. Please try again." });
          return;
        }
        setDismissed(outcome.kind === "dismissed");
        if (outcome.kind === "paid") {
          setReported(true);
          forgetStripeCancel(); // a reload must not offer a retry either (the URL said "cancelled")
          // Reported once; the status poll below is what decides what the donor sees.
          const confirmed = await donorApi.confirm(donation.orderId, donation.token, {
            razorpay_payment_id: outcome.razorpay_payment_id,
            razorpay_signature: outcome.razorpay_signature,
          });
          if (confirmed.ok) setStatus(confirmed.data);
          else setNote(REPORTED_NOT_CONFIRMED); // any failure here, a network one included: never "try again"
        }
      } catch {
        // After a reported payment: never offer a retry here; the status poll decides what the donor sees.
        setNote(REPORTED_NOT_CONFIRMED);
      } finally {
        setBusy(false);
        setPolls(0); // a fresh poll budget after each try
      }
    },
    [accent, creator.name, donation.name, donation.orderId, donation.token],
  );

  // The first Razorpay attempt opens at once with the order the checkout call returned.
  const opened = useRef(false);
  useEffect(() => {
    if (opened.current || !donation.first || isStripe(donation.first)) return;
    opened.current = true;
    void pay(donation.first);
  }, [donation.first, pay]);

  /** Another try of the same donation: /attempts, never a second POST /donations. */
  async function retry(gateway: Gateway) {
    setBusy(true);
    setNote(null);
    try {
      const result = await donorApi.attempt(donation.orderId, donation.token, gateway);
      if (!result.ok) return setNote(failure(result));
      if (gateway !== donation.gateway) onSwitch({ ...donation, gateway });
      await pay(result.data);
    } finally {
      setBusy(false);
    }
  }

  const state = status?.state;
  if (state === "confirmed") {
    return (
      <Alert tone="info">
        Thank you! Your message to {creator.name} is confirmed. {status?.message}
      </Alert>
    );
  }
  const waiting = !state || !FINAL_STATES.has(state);
  // In delayed, recovery and uncertain the API's own message says not to pay again, so no retry is offered there.
  const retryable =
    state === "unsuccessful"
      ? status!.can_retry
      : (!state || state === "pending") && (dismissed || (cancelled && !reported));
  return (
    <div className="mt-5 space-y-3" aria-live="polite">
      {cancelled && !status && <Alert tone="info">You left Stripe Checkout before paying.</Alert>}
      {status ? (
        <p>{status.message}</p>
      ) : (
        <p>{busy ? "Waiting for the payment…" : "Checking your payment…"}</p>
      )}
      {waiting && polls >= POLL_LIMIT && (
        <p className="text-sm text-muted-foreground">
          Still checking. The payment provider can take a few minutes; reload this page later to see the
          result.
        </p>
      )}
      {note && <Alert tone={note.tone}>{note.text}</Alert>}
      {retryable && (
        <div className="flex flex-wrap gap-2">
          {donation.gateway === "razorpay" && (
            <Button type="button" disabled={busy} onClick={() => void retry("razorpay")}>
              Pay again
            </Button>
          )}
          {donation.gateway === "stripe" && canUseRazorpay && (
            // Stripe → Razorpay only; Razorpay → Stripe stays blocked until V-RZP (the API refuses it too).
            <Button type="button" disabled={busy} onClick={() => void retry("razorpay")}>
              Pay with Razorpay instead
            </Button>
          )}
        </div>
      )}
    </div>
  );
}

function formatMoney(value: number, currency: string) {
  return new Intl.NumberFormat("en-IN", { style: "currency", currency, maximumFractionDigits: 2 }).format(
    value,
  );
}
