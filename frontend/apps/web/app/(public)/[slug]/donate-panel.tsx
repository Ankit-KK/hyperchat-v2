"use client";

import {
  Alert,
  AudioLines,
  Button,
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogTitle,
  IconButton,
  ImageIcon,
  Input,
  Label,
  Mic,
  Music,
  Play,
  Segmented,
  Sparkles,
  Square,
  Type,
} from "@hyperchat/ui";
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
import { StreamPreview, type Draft } from "./stream-preview";
import { KIND_LABELS, kindsFor, minimumFor, SoundPicker, useSoundPreview, type Kind } from "./attachments";
import { usePhone } from "./phone";
import {
  ImagePicker,
  mediaLimitBytes,
  uploadAttachment,
  VOICE_TYPE,
  voiceMaxSeconds,
  VoiceRecorder,
  clock,
  useObjectUrl,
  usePlayback,
} from "./uploads";
import "./razorpay-checkout.css";

const KIND_ICONS: Record<Kind, React.ReactNode> = {
  text: <Type size={16} />,
  voice: <Mic size={16} />,
  media: <ImageIcon size={16} />,
  hypersound: <AudioLines size={16} />,
  ai_sfx: <Sparkles size={16} />,
  ai_music: <Music size={16} />,
};

/** The review's label for each kind's content. */
const DETAIL_LABELS: Record<Kind, string> = {
  text: "Message",
  voice: "Recording",
  media: "Picture",
  hypersound: "Sound",
  ai_sfx: "Description",
  ai_music: "Description",
};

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
type Props = {
  creator: Creator;
  pricing: Pricing | null;
  accent: string;
  /** The creator's background picture, for the preview in the phone review sheet. */
  background?: string | null;
  /**
   * Told the viewer's draft as it changes (the on-stream preview reads it); never sent anywhere. Null while a donation
   * is checked or a Stripe return is shown: nothing built from an empty draft may sit beside a payment's status.
   */
  onDraft?: (draft: Draft | null) => void;
};

/**
 * The donation flow of a creator page (Phase 2 spine: text donations). Success is shown only when the API's status
 * says `confirmed`; one POST /donations per donation, later tries go through /attempts with the same token.
 */
export function DonatePanel({ creator, pricing, accent, background = null, onDraft }: Props) {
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
  const showsStatus = !!donation || returned === "unknown";
  useEffect(() => {
    if (showsStatus) onDraft?.(null);
  }, [showsStatus, onDraft]);

  useEffect(() => {
    // Asked from the browser: the API routes by this visitor's own country (P-1).
    void donorApi.paymentOptions(creator.slug).then((result) => {
      setOptions(result.ok ? result.data : { gateways: ["razorpay"], stripe_minimums: {} });
    });
  }, [creator.slug]);

  if (returned === "unknown") {
    return (
      <Alert tone="info" className="mt-5">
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
  return (
    <DonateForm
      creator={creator}
      pricing={pricing}
      options={options}
      background={background}
      onStarted={setDonation}
      onDraft={onDraft}
    />
  );
}

const noSubscribe = () => () => {};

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
  background,
  onStarted,
  onDraft,
}: Omit<Props, "accent"> & { options: PaymentOptions | null; onStarted: (d: Donation) => void }) {
  const ids = { currency: useId(), message: useId(), prompt: useId(), amount: useId(), minimum: useId() };
  // The name is read for the preview as it is typed. The message and the AI prompt are held here (controlled), so a
  // tab change never empties a field the preview still shows, and nothing typed is lost.
  const [typed, setTyped] = useState({ name: "", message: "", prompt: "" });
  const kinds = kindsFor(creator);
  const [kind, setKind] = useState<Kind>("text");
  const [sound, setSound] = useState("");
  const [soundName, setSoundName] = useState("");
  const [recording, setRecording] = useState<Blob | null>(null);
  const [recordedSeconds, setRecordedSeconds] = useState(0);
  const [picture, setPicture] = useState<File | null>(null);
  // The last file uploaded and its URL (valid 23 h): a refused checkout tried again does not upload it again.
  const uploaded = useRef<{ file: Blob; url: string } | null>(null);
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
  const formRef = useRef<HTMLFormElement>(null);
  const pictureUrl = useObjectUrl(kind === "media" ? picture : null); // the review's thumbnail
  const sendRef = useRef<HTMLButtonElement>(null);
  // The review sheet (Creator Edition's review step): a snapshot of the draft. It sends nothing itself: "Pay" submits
  // the form once, through the same onSubmit (and its one-request guard) as before.
  const [review, setReview] = useState<{ name: string; detail: string } | null>(null);
  // Enter in a text field opens the review, as Enter would submit a form; it never pays directly.
  const enterReviews = (e: React.KeyboardEvent<HTMLInputElement>) => {
    // Not while an input method is composing (Enter then confirms a word, e.g. on Hindi or Japanese keyboards).
    if (e.key !== "Enter" || e.nativeEvent.isComposing) return;
    e.preventDefault();
    openReview();
  };
  function openReview() {
    const form = formRef.current;
    // Not before the payment options are known (Send is disabled until then), and never while sending.
    if (!form || pending || !options || !form.reportValidity()) return;
    setOutcome(null);
    if (kind === "hypersound" && !sound) return setOutcome({ tone: "error", text: "Choose a sound." });
    if (kind === "voice" && !recording)
      return setOutcome({ tone: "error", text: "Record a voice message first." });
    if (kind === "media" && !picture) return setOutcome({ tone: "error", text: "Choose a picture first." });
    // A message typed for a higher amount: the browser does not flag a value it did not see typed (maxLength).
    if (kind === "text" && typed.message.length > limit)
      return setOutcome({
        tone: "error",
        text: `Shorten the message to ${limit} characters for this amount.`,
      });
    const data = new FormData(form);
    const detail =
      kind === "text"
        ? text(data, "message").trim()
        : kind === "ai_sfx" || kind === "ai_music"
          ? text(data, "prompt").trim()
          : kind === "hypersound"
            ? soundName
            : kind === "voice"
              ? `${clock(recordedSeconds)} long`
              : (picture?.name ?? "");
    setReview({ name: text(data, "name").trim(), detail });
  }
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

  // Suggested amounts: 1, 2 and 5 times the API's own minimum for this kind and currency, or Stripe's when it is
  // higher and Stripe is chosen (never fixed rates).
  const presets =
    prices && prices.currency === currency
      ? [1, 2, 5].map((k) => {
          const stripe = chosen === "stripe" ? Number(options?.stripe_minimums[currency] ?? 0) : 0;
          return String(Math.round(Math.max(minimumFor(prices, kind), stripe) * k * 100) / 100);
        })
      : [];
  const total =
    /^[0-9]+(\.[0-9]{1,2})?$/.test(amount) && Number(amount) > 0
      ? formatMoney(Number(amount), currency)
      : null;
  const limit = messageLimit(prices?.message_char_tiers, Number(amount) || 0);
  const voiceMax =
    kind === "voice" && prices ? voiceMaxSeconds(prices.voice_duration_tiers, Number(amount) || 0) : null;
  const stripeMinimum = chosen === "stripe" ? options?.stripe_minimums[currency] : undefined;
  const phone = usePhone();
  const [sheet, setSheet] = useState(false);
  // A sheet belongs to the phone layout: when the layout changes (rotation), it closes and never reopens by itself.
  const [sheetLayout, setSheetLayout] = useState(phone);
  if (sheetLayout !== phone) {
    setSheetLayout(phone);
    setSheet(false);
  }
  const opener = useRef<HTMLButtonElement>(null); // the sheet has no trigger: focus returns here (Safari too)
  const sounds = useSoundPreview(creator.slug);
  const listen = usePlayback(useObjectUrl(kind === "voice" ? recording : null));
  const picker =
    kind === "voice" && voiceMax !== null
      ? {
          title: "Record a voice message",
          hint: `Up to ${voiceMax} seconds for this amount.`,
          summary: recording
            ? `Voice message ready, ${clock(recordedSeconds)}`
            : "No voice message recorded yet.",
          open: recording ? "Change" : "Record",
          // The summary row's play: the recording itself, local.
          play: recording
            ? {
                label: listen.on ? "Stop your voice message" : "Play your voice message",
                on: listen.on,
                run: listen.toggle,
              }
            : null,
          thumb: null,
          body: (
            <VoiceRecorder
              maxSeconds={voiceMax}
              recordedSeconds={recordedSeconds}
              value={recording}
              onChange={(blob, seconds) => {
                setRecording(blob);
                setRecordedSeconds(seconds ?? 0);
              }}
              onInterrupted={() =>
                setOutcome({
                  tone: "info",
                  text: "The recording stopped before it was finished, so it was not kept. Please record it again.",
                })
              }
            />
          ),
        }
      : kind === "media"
        ? {
            title: "Choose a picture",
            hint: "It shows on stream with your name.",
            summary: picture ? `Picture: ${picture.name}` : "No picture chosen yet.",
            open: picture ? "Change" : "Choose",
            play: null,
            thumb: pictureUrl, // the summary row's preview
            body: <ImagePicker limitBytes={mediaLimitBytes(creator)} value={picture} onChange={setPicture} />,
          }
        : kind === "hypersound"
          ? {
              title: "Choose a sound",
              hint: "It plays on stream with your name.",
              summary: sound ? `Sound: ${soundName}` : "No sound chosen yet.",
              open: sound ? "Change" : "Choose",
              play: sound
                ? {
                    label: `${sounds.playing === sound ? "Stop" : "Play"} ${soundName}`,
                    on: sounds.playing === sound,
                    run: () => sounds.toggle(sound),
                  }
                : null,
              thumb: null,
              body: (
                <SoundPicker
                  creator={creator}
                  value={sound}
                  preview={sounds}
                  inSheet={phone}
                  onChange={(url, name) => {
                    setSound(url);
                    setSoundName(name);
                  }}
                />
              ),
            }
          : null;
  // Read aloud at this amount: the creator's TTS minimum from the pricing call (the preview's alert line).
  const spoken = !!prices && prices.tts_enabled && !!creator.tts_enabled && Number(amount) >= prices.min_tts;
  const draft = useMemo<Draft>(
    () => ({
      name: typed.name.trim(),
      // Before an amount is typed the preview shows the smallest one this kind allows, as an example (never "sent ₹0").
      amount: Number(amount) || (prices ? minimumFor(prices, kind) : 0),
      example: !Number(amount),
      currency,
      kind,
      message: typed.message.trim(),
      picture: pictureUrl,
      spoken,
    }),
    [typed.name, typed.message, amount, currency, kind, pictureUrl, spoken, prices],
  );
  useEffect(() => {
    onDraft?.(draft);
  }, [onDraft, draft]);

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
      const file = kind === "voice" ? recording : kind === "media" ? picture : null;
      if (kind === "voice" && !file)
        return setOutcome({ tone: "error", text: "Record a voice message first." });
      if (kind === "media" && !file) return setOutcome({ tone: "error", text: "Choose a picture first." });
      let fileUrl: string | null = null;
      if (file) {
        if (uploaded.current?.file === file) fileUrl = uploaded.current.url;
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
          uploaded.current = { file, url: up.url };
          fileUrl = up.url;
        }
      }
      // One attachment per donation, and a message only with a text one: the API refuses anything else.
      const result = await donorApi.checkout(creator.slug, {
        name,
        amount: text(form, "amount").trim(), // a decimal string: the API takes at most 2 decimals, exactly
        currency,
        message: kind === "text" ? message || null : null,
        voice_message_url: kind === "voice" ? fileUrl : null,
        media_url: kind === "media" ? fileUrl : null,
        hypersound_url: kind === "hypersound" ? sound : null,
        ai_kind: kind === "ai_sfx" ? "sfx" : kind === "ai_music" ? "music" : null,
        ai_prompt: kind === "ai_sfx" || kind === "ai_music" ? text(form, "prompt").trim() : null,
        gateway: chosen,
      });
      if (!result.ok) return setOutcome(failure(result));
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
    <form
      method="post"
      ref={formRef}
      onSubmit={onSubmit}
      onChange={(e) => {
        const t: EventTarget = e.target;
        if (t instanceof HTMLInputElement && t.name === "name") setTyped((d) => ({ ...d, name: t.value }));
      }}
      className="mt-4 space-y-3 phone:mt-0 roomy:space-y-4"
    >
      <Field
        label="Your name"
        name="name"
        required
        maxLength={100}
        autoComplete="nickname"
        onKeyDown={enterReviews}
      />
      {kinds.length > 1 && (
        // The website's segmented tabs (package 1a), real radio buttons underneath: keyboard and screen readers as before.
        // The owner's short names (the visible label is the accessible name), never cut off: see .hc-kinds in
        // globals.css (a 3x2 grid on phones, one line where the width allows it).
        <Segmented
          legend="What to send"
          className="hc-kinds grid grid-cols-3"
          name="kind"
          value={kind}
          onChange={(next) => {
            sounds.stop(); // leaving HyperSound: a preview still loading or playing stops
            setKind(next);
          }}
          options={kinds.map((k) => ({ value: k, label: KIND_LABELS[k], icon: KIND_ICONS[k] }))}
        />
      )}
      {kind === "text" && (
        <div className="space-y-1">
          <div className="flex flex-wrap items-baseline justify-between gap-x-3">
            <Label htmlFor={ids.message}>Message (optional)</Label>
            <span id={`${ids.message}-hint`} className="text-xs text-muted-foreground">
              Up to {limit} characters
            </span>
          </div>
          {/* Two lines to start, growing with the text (field-sizing; older browsers keep two lines and scroll). */}
          <textarea
            id={ids.message}
            name="message"
            rows={2}
            maxLength={limit}
            value={typed.message}
            onChange={(e) => setTyped((d) => ({ ...d, message: e.target.value }))}
            aria-describedby={`${ids.message}-hint`}
            className="block max-h-40 w-full rounded-md border border-border bg-background px-3 py-2 [field-sizing:content] roomy:min-h-16"
          />
        </div>
      )}
      {kind === "voice" && voiceMax === null && (
        <p className="text-sm text-muted-foreground">Loading the voice limits…</p>
      )}
      {picker &&
        (phone ? (
          // Phones: the picker opens in a bottom sheet; the form keeps a one-line summary of the choice. The choice
          // lives in this form, so closing the sheet never loses it; closing the recorder while recording stops it.
          <>
            {/* One line: the choice, play or preview, and change. */}
            <div className="flex items-center gap-2 rounded-[10px] border border-border/70 py-1.5 pl-3 pr-1.5">
              {picker.thumb && (
                // eslint-disable-next-line @next/next/no-img-element -- a local object URL: next/image cannot load it
                <img src={picker.thumb} alt="" className="size-10 shrink-0 rounded object-cover" />
              )}
              <p className="min-w-0 flex-1 truncate text-sm">{picker.summary}</p>
              {picker.play && (
                <IconButton label={picker.play.label} onClick={picker.play.run}>
                  {picker.play.on ? <Square size={16} /> : <Play size={16} />}
                </IconButton>
              )}
              <Button
                ref={opener}
                type="button"
                variant="secondary"
                className="min-h-11"
                onClick={() => {
                  listen.stop(); // never record the playback, nor a preview
                  sounds.stop();
                  setSheet(true);
                }}
              >
                {picker.open}
              </Button>
            </div>
            <Dialog open={sheet} onOpenChange={setSheet}>
              <DialogContent
                layout="sheet"
                closeLabel="Close"
                onCloseAutoFocus={(e) => {
                  e.preventDefault();
                  opener.current?.focus();
                }}
              >
                <DialogTitle>{picker.title}</DialogTitle>
                <DialogDescription>{picker.hint}</DialogDescription>
                <div className="mt-4">{picker.body}</div>
                <DialogClose asChild>
                  <Button className="hc-action mt-4 w-full">Done</Button>
                </DialogClose>
              </DialogContent>
            </Dialog>
          </>
        ) : (
          picker.body
        ))}
      {(kind === "ai_sfx" || kind === "ai_music") && (
        <div className="space-y-1">
          <Label htmlFor={ids.prompt}>Describe the {kind === "ai_sfx" ? "sound" : "music"}</Label>
          <textarea
            id={ids.prompt}
            name="prompt"
            rows={2}
            required
            maxLength={AI_PROMPT_MAX}
            value={typed.prompt}
            onChange={(e) => setTyped((d) => ({ ...d, prompt: e.target.value }))}
            aria-describedby={`${ids.prompt}-hint`}
            className="block max-h-40 w-full rounded-md border border-border bg-background px-3 py-2 [field-sizing:content]"
          />
          <p id={`${ids.prompt}-hint`} className="text-xs text-muted-foreground">
            Up to {AI_PROMPT_MAX} characters. It is made after the payment and plays on stream when ready.
          </p>
        </div>
      )}
      {/* Amount, currency, the kind's minimum and the suggested amounts together. */}
      <div className="space-y-2">
        {/* Labels in the first row (one baseline), fields in the second. */}
        <div className="grid grid-cols-[1fr_auto] items-baseline gap-x-3 gap-y-1">
          <div className="flex flex-wrap items-baseline justify-between gap-x-3">
            <Label htmlFor={ids.amount}>Amount</Label>
            {prices && (
              <span id={ids.minimum} className="text-xs text-muted-foreground">
                Minimum {formatMoney(minimumFor(prices, kind), prices.currency)}
              </span>
            )}
          </div>
          <Label htmlFor={ids.currency}>Currency</Label>
          <Input
            id={ids.amount}
            name="amount"
            required
            inputMode="decimal"
            pattern="[0-9]+(\.[0-9]{1,2})?"
            value={amount}
            aria-describedby={prices ? ids.minimum : undefined}
            onChange={(e) => setAmount(e.target.value)}
            onKeyDown={enterReviews}
          />
          <select
            id={ids.currency}
            value={currency}
            onChange={(e) => setCurrency(e.target.value)}
            className="block h-10 w-full rounded-md border border-border bg-background px-3"
          >
            {CURRENCIES.map((c) => (
              <option key={c}>{c}</option>
            ))}
          </select>
        </div>
        {presets.length > 0 && (
          <div role="group" aria-label="Suggested amounts" className="grid grid-cols-3 gap-2">
            {presets.map((p) => (
              <button
                key={p}
                type="button"
                aria-pressed={amount === p}
                onClick={() => setAmount(p)}
                className="min-h-11 rounded-[7px] border border-border/70 px-2 text-sm tabular-nums hover:border-primary aria-pressed:border-primary aria-pressed:bg-muted"
              >
                {formatMoney(Number(p), currency)}
              </button>
            ))}
          </div>
        )}
        {prices &&
          ((kind === "text" && prices.tts_enabled && creator.tts_enabled) ||
            kind === "ai_sfx" ||
            kind === "ai_music") && (
            <p className="text-xs text-muted-foreground">
              {kind === "text"
                ? `Messages from ${formatMoney(prices.min_tts, prices.currency)} are read aloud on stream.`
                : `The ${kind === "ai_sfx" ? "sound" : "music"} plays for up to ${kind === "ai_sfx" ? prices.ai_sfx_seconds : prices.ai_music_seconds} seconds.`}
            </p>
          )}
      </div>
      {both && (
        // Two options side by side, each a 44 px target.
        <fieldset>
          <legend className="mb-1 text-sm font-medium">Pay with</legend>
          <div className="grid grid-cols-2 gap-2">
            {(["razorpay", "stripe"] as const).map((g) => (
              <label
                key={g}
                className="flex min-h-11 cursor-pointer items-center gap-2 rounded-[7px] border border-border/70 px-2 text-sm leading-tight has-checked:border-primary has-checked:bg-muted"
              >
                <input
                  type="radio"
                  name="gateway"
                  value={g}
                  checked={gateway === g}
                  onChange={() => setGateway(g)}
                />
                <span>
                  {g === "razorpay" ? "Razorpay" : "Stripe"}
                  <span className="block text-xs text-muted-foreground">
                    {g === "razorpay" ? "UPI, cards, netbanking" : "International cards"}
                  </span>
                </span>
              </label>
            ))}
          </div>
        </fieldset>
      )}
      {stripeMinimum && (
        <p className="text-sm text-muted-foreground">
          Stripe minimum: {formatMoney(Number(stripeMinimum), currency)}.
        </p>
      )}
      {outcome && <Alert tone={outcome.tone}>{outcome.text}</Alert>}
      {/* Phones: the main action stays reachable at the bottom (sticky; focused fields scroll clear of it). */}
      <div className="hc-sticky-action">
        <Button
          ref={sendRef}
          type="button"
          onClick={openReview}
          size="lg"
          disabled={pending || !options}
          aria-busy={pending}
          className="hc-action w-full justify-between"
        >
          {pending ? (stage === "upload" ? "Uploading…" : "Starting payment…") : "Send"}
          {/* The total, as on the website's button; the button's name stays "Send" (the amount field says it). */}
          {!pending && total && (
            <span aria-hidden="true" className="tabular-nums">
              {total}
            </span>
          )}
        </Button>
      </div>
      <Dialog open={!!review} onOpenChange={(open) => !open && setReview(null)}>
        <DialogContent
          layout="sheet"
          closeLabel="Back to the form"
          className="flex flex-col overflow-hidden p-0"
          onCloseAutoFocus={(e) => {
            e.preventDefault();
            sendRef.current?.focus();
          }}
        >
          {/* Two rows: the details scroll in their own area; Pay and Back are a row of their own below it, so nothing
              is ever painted under them (the owner's brief: the payment action stays in reach). */}
          {/* Focusable, so a keyboard can scroll the details (arrow keys); named for screen readers. */}
          <div
            data-review-details
            role="region"
            aria-label="Interaction details"
            // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- a scrolling region must be focusable (WCAG 2.1.1; axe scrollable-region-focusable)
            tabIndex={0}
            className="min-h-0 flex-1 overflow-y-auto p-6 pr-12 focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ring"
          >
            <DialogTitle>Review your interaction</DialogTitle>
            <DialogDescription>
              Nothing is sent or paid until you choose Pay. Going back keeps your draft.
            </DialogDescription>
            {/* Phones have no preview on the page: it is shown here, from the same draft. */}
            {phone && review && (
              <div className="mt-4">
                {/* Cropped low (the stage keeps its width and crops the bottom), so the details and Pay stay close. */}
                <StreamPreview
                  draft={draft}
                  brandColor={creator.brand_color}
                  background={background ?? null}
                  className="max-h-28"
                />
              </div>
            )}
            {review && (
              <dl className="mt-4 grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-sm">
                <dt className="text-muted-foreground">For</dt>
                <dd className="break-words">{creator.name}</dd>
                <dt className="text-muted-foreground">From</dt>
                <dd className="break-words">{review.name}</dd>
                <dt className="text-muted-foreground">What</dt>
                <dd>{KIND_LABELS[kind]}</dd>
                {review.detail && (
                  <>
                    <dt className="text-muted-foreground">{DETAIL_LABELS[kind]}</dt>
                    <dd className="break-words whitespace-pre-wrap">
                      {kind === "media" && pictureUrl && (
                        // eslint-disable-next-line @next/next/no-img-element -- a local object URL: next/image cannot load it
                        <img
                          src={pictureUrl}
                          alt=""
                          className="mb-1 max-h-24 rounded border border-border object-contain"
                        />
                      )}
                      {review.detail}
                    </dd>
                  </>
                )}
                <dt className="text-muted-foreground">Amount</dt>
                <dd className="tabular-nums">{total}</dd>
                <dt className="text-muted-foreground">Pay with</dt>
                <dd>{chosen === "stripe" ? "Stripe" : "Razorpay"}</dd>
              </dl>
            )}
          </div>
          <div className="grid shrink-0 grid-cols-[auto_1fr] gap-3 border-t border-border/60 px-6 pt-3 pb-[calc(1rem+env(safe-area-inset-bottom))] sm:flex sm:justify-end sm:pb-4">
            <DialogClose asChild>
              <Button variant="secondary">Back</Button>
            </DialogClose>
            <Button
              className="hc-action"
              onClick={() => {
                setReview(null);
                formRef.current?.requestSubmit(); // the one checkout, through onSubmit
              }}
            >
              Pay {total}
            </Button>
          </div>
        </DialogContent>
      </Dialog>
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
        const outcome = await payWithRazorpay(order, {
          creator: creator.name,
          donor: donation.name,
          color: accent,
        });
        setDismissed(outcome.kind === "dismissed");
        if (outcome.kind === "paid") {
          // Reported once; the status poll below is what decides what the donor sees.
          const confirmed = await donorApi.confirm(donation.orderId, donation.token, {
            razorpay_payment_id: outcome.razorpay_payment_id,
            razorpay_signature: outcome.razorpay_signature,
          });
          if (confirmed.ok) setStatus(confirmed.data);
          else setNote(failure(confirmed));
        }
      } catch {
        setNote({ tone: "error", text: "Razorpay Checkout could not be opened. Please try again." });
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
      <Alert tone="info" className="mt-5">
        Thank you! Your message to {creator.name} is confirmed. {status?.message}
      </Alert>
    );
  }
  const waiting = !state || !FINAL_STATES.has(state);
  // In delayed, recovery and uncertain the API's own message says not to pay again, so no retry is offered there.
  const retryable =
    state === "unsuccessful"
      ? status!.can_retry
      : (!state || state === "pending") && (dismissed || cancelled);
  return (
    // One panel that changes step by step (the website prototype's status steps), driven only by the API's state.
    <div
      className="mt-5 space-y-3 rounded-[10px] border border-border/70 bg-background/60 p-4"
      aria-live="polite"
    >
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
            <Button
              type="button"
              className="hc-action"
              disabled={busy}
              onClick={() => void retry("razorpay")}
            >
              Pay again
            </Button>
          )}
          {donation.gateway === "stripe" && canUseRazorpay && (
            // Stripe → Razorpay only; Razorpay → Stripe stays blocked until V-RZP (the API refuses it too).
            <Button
              type="button"
              className="hc-action"
              disabled={busy}
              onClick={() => void retry("razorpay")}
            >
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
