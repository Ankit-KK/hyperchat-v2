// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { isMarketingPath } from "../../../lib/marketing";
import type { Creator, Pricing } from "./creator";

// The donor API and Razorpay Checkout are replaced: each test sets the answers and records every call.
type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, (...args: unknown[]) => Result> = {};
const call =
  (name: string) =>
  async (...args: unknown[]) => {
    calls.push({ name, args });
    return (answers[name] ?? (() => ok({})))(...args);
  };
vi.mock("./donor-api", () => ({
  donorApi: Object.fromEntries(
    [
      "paymentOptions",
      "pricing",
      "checkout",
      "confirm",
      "status",
      "attempt",
      "hypersounds",
      "soundboard",
      "preview",
      "uploadGrant",
      "upload",
      "viewerTerms",
    ].map((n) => [n, call(n)]),
  ),
  isStripe: (order: object) => "checkout_url" in order,
}));
let razorpay: () => Promise<unknown> = async () => ({ kind: "dismissed" });
vi.mock("./checkout-support", async (actual) => ({
  ...(await actual<typeof import("./checkout-support")>()),
  payWithRazorpay: (...args: unknown[]) => {
    calls.push({ name: "razorpay", args });
    return razorpay();
  },
}));

const { DonatePanel, POLL_MS } = await import("./donate-panel");
const { tokenStore, messageLimit } = await import("./checkout-support");

const ok = (data: unknown, status = 200): Result => ({ ok: true, status, data });
const fail = (status: number, error: string): Result => ({
  ok: false,
  error: { kind: "http", status, error, code: null },
});
const TOKEN = "a".repeat(64);
const creator = { slug: "tsukii", name: "Tsukii", tts_enabled: true } as Creator;
const pricing = {
  currency: "INR",
  min_text: 40,
  min_tts: 40,
  tts_enabled: true,
  message_char_tiers: null,
} as Pricing;
const rzpOrder = {
  order_id: "hc_1_abc",
  razorpay_order_id: "order_TEST1",
  razorpay_key_id: "rzp_test_x",
  amount: 100,
  amount_subunits: 10000,
  currency: "INR",
  status_token: TOKEN,
};
const status = (state: string, message = state) =>
  ok({
    order_id: "hc_1_abc",
    payment_status: "pending",
    amount: 100,
    currency: "INR",
    state,
    message,
    can_retry: false,
  });
const names = () => calls.map((c) => c.name);

const assign = vi.fn();
beforeEach(() => {
  calls.length = 0;
  answers = { paymentOptions: () => ok({ gateways: ["razorpay"], stripe_minimums: {} }) };
  razorpay = async () => ({ kind: "dismissed" });
  assign.mockReset();
  sessionStorage.clear();
  vi.stubGlobal("location", { search: "", assign, origin: "https://hyperchat.space" });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

async function fill(amount = "100", message = "hi") {
  render(<DonatePanel creator={creator} pricing={pricing} accent="#4fb3a9" />);
  await screen.findByRole("button", { name: "Send", hidden: false });
  await vi.waitFor(() =>
    expect((screen.getByRole("button", { name: "Send" }) as HTMLButtonElement).disabled).toBe(false),
  );
  fireEvent.change(screen.getByLabelText("Your name"), { target: { value: "Ravi" } });
  fireEvent.change(screen.getByLabelText("Amount"), { target: { value: amount } });
  fireEvent.change(screen.getByLabelText("Message (optional)"), { target: { value: message } });
}
const send = () => fireEvent.submit(document.querySelector("form")!);

describe("the form", () => {
  it("asks payment options from the browser and hides the picker when only Razorpay is offered", async () => {
    await fill();
    expect(names()).toContain("paymentOptions");
    expect(screen.queryByRole("group", { name: "Pay with" })).toBeNull();
    // The page puts the panel inside <main>; alone here it has no landmark, so only that rule is off.
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("links the website's Viewer Terms, Refunds and Privacy by the Send button, in a new tab", async () => {
    await fill();
    const policies = within(screen.getByRole("navigation", { name: "Policies" }));
    expect(policies.getAllByRole("link").map((a) => [a.textContent, a.getAttribute("href")])).toEqual([
      ["Viewer Terms", "/viewer-terms"],
      ["Refunds", "/cancellation-refunds"],
      ["Privacy", "/privacy-policy"],
    ]);
    for (const a of policies.getAllByRole("link")) {
      expect(a.getAttribute("target")).toBe("_blank");
      expect(isMarketingPath(a.getAttribute("href")!)).toBe(true);
    }
  });

  it("offers Razorpay or Stripe before the first attempt, with Stripe's minimum", async () => {
    answers.paymentOptions = () =>
      ok({ gateways: ["razorpay", "stripe"], stripe_minimums: { INR: "50.00" } });
    await fill();
    fireEvent.click(screen.getByLabelText(/Stripe/));
    expect(screen.getByText(/Stripe minimum/).textContent).toMatch(/50/);
  });

  it("sends one checkout with the amount as a decimal string, even on a double click", async () => {
    answers.checkout = () => ok(rzpOrder, 201);
    answers.status = () => status("pending");
    await fill("100.50");
    send();
    send();
    await vi.waitFor(() => expect(names()).toContain("razorpay"));
    const checkouts = calls.filter((c) => c.name === "checkout");
    expect(checkouts).toHaveLength(1);
    expect(checkouts[0]!.args).toEqual([
      "tsukii",
      {
        name: "Ravi",
        amount: "100.50",
        currency: "INR",
        message: "hi",
        ai_kind: null,
        ai_prompt: null,
        gateway: "razorpay",
      },
    ]);
    expect(tokenStore.get("hc_1_abc")).toBe(TOKEN); // kept for this order only
  });

  it("shows the API's sentence for a refused checkout", async () => {
    answers.checkout = () => fail(400, "Text messages require minimum INR 40");
    await fill("10");
    send();
    expect((await screen.findByRole("alert")).textContent).toBe("Text messages require minimum INR 40");
  });

  it("limits the message to the creator's tier for the amount", () => {
    const tiers = [
      { min_amount: 40, max_chars: 100 },
      { min_amount: 200, max_chars: 300 },
    ];
    expect(messageLimit(null, 10)).toBe(500);
    expect(messageLimit(tiers, 250)).toBe(300);
    expect(messageLimit(tiers, 50)).toBe(100);
    expect(messageLimit(tiers, 10)).toBe(100);
  });
});

describe("paying with Razorpay", () => {
  it("opens Checkout with the API's order, confirms once, and shows success only on state confirmed", async () => {
    answers.checkout = () => ok(rzpOrder, 201);
    razorpay = async () => ({ kind: "paid", razorpay_payment_id: "pay_TEST1", razorpay_signature: "sig" });
    answers.confirm = () => status("processing", "Payment received, confirming…");
    await fill();
    send();
    expect(await screen.findByText("Payment received, confirming…")).toBeTruthy();
    expect(screen.queryByText(/Thank you/)).toBeNull(); // processing is not success
    const opened = calls.find((c) => c.name === "razorpay")!.args[0];
    expect(opened).toMatchObject({
      razorpay_order_id: "order_TEST1",
      razorpay_key_id: "rzp_test_x",
      amount_subunits: 10000,
    });
    expect(calls.filter((c) => c.name === "confirm")).toHaveLength(1);
    expect(calls.find((c) => c.name === "confirm")!.args).toEqual([
      "hc_1_abc",
      TOKEN,
      { razorpay_payment_id: "pay_TEST1", razorpay_signature: "sig" },
    ]);

    answers.status = () => status("confirmed", "Your message is on its way.");
    await vi.waitFor(() => expect(screen.getByText(/Thank you/)).toBeTruthy(), { timeout: POLL_MS + 2000 });
    expect(tokenStore.get("hc_1_abc")).toBeNull(); // final: the token is gone
  }, 15_000);

  it("after a dismissed Checkout, pays again through /attempts with the same token, never a second checkout", async () => {
    answers.checkout = () => ok(rzpOrder, 201);
    answers.status = () => status("pending", "Waiting for payment");
    answers.attempt = () => ok({ ...rzpOrder, status_token: undefined, reused: true });
    await fill();
    send();
    const again = await screen.findByRole("button", { name: "Pay again" });
    await vi.waitFor(() => expect((again as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(again);
    await vi.waitFor(() => expect(calls.filter((c) => c.name === "razorpay")).toHaveLength(2));
    expect(calls.filter((c) => c.name === "checkout")).toHaveLength(1);
    expect(calls.find((c) => c.name === "attempt")!.args).toEqual(["hc_1_abc", TOKEN, "razorpay"]);
  });

  it("shows the API's refusal of another attempt", async () => {
    answers.checkout = () => ok(rzpOrder, 201);
    answers.status = () => status("pending");
    answers.attempt = () =>
      fail(409, "This payment is still open. Finish it, or wait a moment and try again.");
    await fill();
    send();
    const again = await screen.findByRole("button", { name: "Pay again" });
    await vi.waitFor(() => expect((again as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(again);
    expect((await screen.findByRole("alert")).textContent).toMatch(/still open/);
  });
});

describe("paying again", () => {
  // The payment window reports paid, and the API's answer to that confirmation sets the state shown.
  async function answered(state: string, canRetry = false) {
    answers.checkout = () => ok(rzpOrder, 201);
    razorpay = async () => ({ kind: "paid", razorpay_payment_id: "pay_1", razorpay_signature: "s" });
    answers.confirm = () =>
      ok({
        order_id: "hc_1_abc",
        payment_status: "pending",
        amount: 100,
        currency: "INR",
        state,
        message: `message for ${state}`,
        can_retry: canRetry,
      });
    await fill();
    send();
    await screen.findByText(`message for ${state}`);
  }

  it.each(["delayed", "recovery", "uncertain"])(
    "offers no retry in %s, where the API says not to pay again",
    async (state) => {
      await answered(state, true);
      expect(screen.queryByRole("button", { name: "Pay again" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Pay with Razorpay instead" })).toBeNull();
    },
  );

  it("offers a retry when unsuccessful only if the API allows one", async () => {
    await answered("unsuccessful", true);
    expect(screen.getByRole("button", { name: "Pay again" })).toBeTruthy();
    cleanup();
    await answered("unsuccessful", false);
    expect(screen.queryByRole("button", { name: "Pay again" })).toBeNull();
  });

  it("offers Pay again, through /attempts, when the payment window could not be opened at all", async () => {
    answers.checkout = () => ok(rzpOrder, 201);
    answers.status = () => status("pending");
    answers.attempt = () => ok(rzpOrder);
    razorpay = async () => {
      throw new Error("checkout.js blocked"); // nothing can have been paid through a window that never opened
    };
    await fill();
    send();
    expect((await screen.findByRole("alert")).textContent).toMatch(/could not be opened/);
    const again = await screen.findByRole("button", { name: "Pay again" });
    await vi.waitFor(() => expect((again as HTMLButtonElement).disabled).toBe(false));
    razorpay = async () => ({ kind: "dismissed" });
    fireEvent.click(again);
    await vi.waitFor(() => expect(calls.filter((c) => c.name === "razorpay")).toHaveLength(2));
    expect(calls.filter((c) => c.name === "checkout")).toHaveLength(1); // one POST /donations, never two
    expect(calls.find((c) => c.name === "attempt")!.args).toEqual(["hc_1_abc", TOKEN, "razorpay"]);
  });

  it("offers no retry when only the confirmation after a reported payment fails", async () => {
    answers.checkout = () => ok(rzpOrder, 201);
    answers.status = () => status("pending");
    razorpay = async () => ({ kind: "paid", razorpay_payment_id: "pay_1", razorpay_signature: "s" });
    answers.confirm = () => {
      throw new Error("network down");
    };
    await fill();
    send();
    expect((await screen.findByRole("alert")).textContent).toMatch(/don.t pay again/i);
    expect(screen.queryByRole("button", { name: "Pay again" })).toBeNull();
  });

  it("says not to pay again, with no retry, when the confirmation cannot reach the API", async () => {
    answers.checkout = () => ok(rzpOrder, 201);
    answers.status = () => status("pending");
    razorpay = async () => ({ kind: "paid", razorpay_payment_id: "pay_1", razorpay_signature: "s" });
    answers.confirm = () => ({
      ok: false,
      error: { kind: "network", error: "The API could not be reached" },
    });
    await fill();
    send();
    expect((await screen.findByRole("alert")).textContent).toMatch(/don.t pay again/i);
    expect(screen.queryByText(/Please try again/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Pay again" })).toBeNull();
  });

  it("offers no retry while pending after a payment was reported (only after a closed window)", async () => {
    await answered("pending", true);
    expect(screen.queryByRole("button", { name: "Pay again" })).toBeNull();
  });
});

describe("the Send button", () => {
  it.each(["#111111", "#5a2a10"])(
    "keeps its readable primary colours with the creator colour %s",
    async (accent) => {
      render(<DonatePanel creator={creator} pricing={pricing} accent={accent} />);
      const button = await screen.findByRole("button", { name: "Send" });
      expect(button.getAttribute("style")).toBeNull(); // the accent is decoration only, never the label's background
    },
  );
});

describe("Stripe", () => {
  it("keeps the token for the order and goes to Stripe Checkout", async () => {
    answers.paymentOptions = () => ok({ gateways: ["razorpay", "stripe"], stripe_minimums: {} });
    answers.checkout = () =>
      ok(
        {
          order_id: "hc_2_s",
          gateway: "stripe",
          checkout_url: "https://checkout.stripe.com/c/pay/cs_test_1",
          amount: 5,
          amount_subunits: 500,
          currency: "USD",
          status_token: TOKEN,
        },
        201,
      );
    await fill("5");
    fireEvent.click(screen.getByLabelText(/Stripe/));
    send();
    await vi.waitFor(() =>
      expect(assign).toHaveBeenCalledWith("https://checkout.stripe.com/c/pay/cs_test_1"),
    );
    expect(tokenStore.get("hc_2_s")).toBe(TOKEN);
    expect(names()).not.toContain("razorpay");
  });

  it("on return, polls the status with this tab's token for that order", async () => {
    tokenStore.put("hc_2_s", TOKEN);
    vi.stubGlobal("location", {
      search: "?order_id=hc_2_s&payment=stripe",
      assign,
      origin: "https://hyperchat.space",
    });
    answers.status = () => status("confirmed", "Thanks!");
    const view = render(<DonatePanel creator={creator} pricing={pricing} accent="#000" />);
    expect(await screen.findByText(/Thank you/)).toBeTruthy();
    expect(calls.find((c) => c.name === "status")!.args).toEqual(["hc_2_s", TOKEN]);
    expect(tokenStore.get("hc_2_s")).toBeNull();
    // The token is gone now; a later render must keep the confirmed result, not fall back to "being processed".
    view.rerender(<DonatePanel creator={creator} pricing={pricing} accent="#111" />);
    expect(screen.getByText(/Thank you/)).toBeTruthy();
    expect(screen.queryByText(/being processed/)).toBeNull();
  });

  it("without a token (another tab or browser) says it is processing, never that it failed", async () => {
    vi.stubGlobal("location", {
      search: "?order_id=hc_9_x&payment=stripe",
      assign,
      origin: "https://hyperchat.space",
    });
    render(<DonatePanel creator={creator} pricing={pricing} accent="#000" />);
    const note = await screen.findByText(/being processed by the payment provider/);
    expect(note.textContent).not.toMatch(/fail/i);
    expect(names()).not.toContain("status");
  });

  it("after a cancelled Stripe Checkout offers only the switch to Razorpay", async () => {
    tokenStore.put("hc_2_s", TOKEN);
    vi.stubGlobal("location", {
      search: "?order_id=hc_2_s&payment=cancelled",
      assign,
      origin: "https://hyperchat.space",
    });
    answers.status = () => status("pending", "Waiting for payment");
    answers.attempt = () => ok({ ...rzpOrder, order_id: "hc_2_s", status_token: undefined }, 201);
    render(<DonatePanel creator={creator} pricing={pricing} accent="#000" />);
    const sw = await screen.findByRole("button", { name: "Pay with Razorpay instead" });
    expect(screen.queryByRole("button", { name: "Pay again" })).toBeNull();
    await act(async () => {
      fireEvent.click(sw);
    });
    await vi.waitFor(() => expect(names()).toContain("razorpay"));
    expect(calls.find((c) => c.name === "attempt")!.args).toEqual(["hc_2_s", TOKEN, "razorpay"]);
  });
});

describe("after a cancelled Stripe Checkout, paying with Razorpay instead", () => {
  const cancelledReturn = (search = "?order_id=hc_2_s&payment=cancelled") => {
    tokenStore.put("hc_2_s", TOKEN);
    vi.stubGlobal("location", { search, assign, origin: "https://hyperchat.space" });
    answers.status = () => status("pending", "Waiting for payment");
    answers.attempt = () => ok({ ...rzpOrder, order_id: "hc_2_s", status_token: undefined }, 201);
  };
  async function switchToRazorpay() {
    render(<DonatePanel creator={creator} pricing={pricing} accent="#000" />);
    const sw = await screen.findByRole("button", { name: "Pay with Razorpay instead" });
    await act(async () => {
      fireEvent.click(sw);
    });
    await vi.waitFor(() => expect(names()).toContain("razorpay"));
  }

  it("offers no retry once the payment is reported, nor after a reload with the resulting URL", async () => {
    cancelledReturn();
    razorpay = async () => ({ kind: "paid", razorpay_payment_id: "pay_1", razorpay_signature: "s" });
    answers.confirm = () => status("pending", "Payment reported, waiting for the provider");
    const replace = vi.spyOn(window.history, "replaceState");
    await switchToRazorpay();
    // Not the confirm's message: with no first order (a Stripe return) the next status poll runs at once and
    // replaces it. Wait for confirm, then for that poll's answer on screen: no retry before it or after it.
    await vi.waitFor(() => {
      const confirmed = names().lastIndexOf("confirm");
      expect(confirmed).toBeGreaterThanOrEqual(0);
      expect(names().slice(confirmed + 1)).toContain("status");
    });
    expect(await screen.findByText("Waiting for payment")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Pay again" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Pay with Razorpay instead" })).toBeNull();
    // The URL no longer says "cancelled" (order_id kept); a reload from it offers no retry either.
    const url = String(replace.mock.calls.at(-1)![2]);
    expect(url).toBe("?order_id=hc_2_s&payment=stripe");
    replace.mockRestore();
    cleanup();
    vi.stubGlobal("location", { search: url, assign, origin: "https://hyperchat.space" });
    render(<DonatePanel creator={creator} pricing={pricing} accent="#000" />);
    expect(await screen.findByText("Waiting for payment")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Pay again" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Pay with Razorpay instead" })).toBeNull();
  });

  it("still offers Pay again when the Razorpay window is closed unpaid", async () => {
    cancelledReturn();
    razorpay = async () => ({ kind: "dismissed" });
    await switchToRazorpay();
    const again = await screen.findByRole("button", { name: "Pay again" });
    expect(again).toBeTruthy();
    expect(names().filter((n) => n === "checkout")).toHaveLength(0); // retries go through /attempts only
  });
});

describe("the token store", () => {
  it("keeps a token per order and refuses malformed ids or tokens", () => {
    tokenStore.put("hc_1", TOKEN);
    expect(tokenStore.get("hc_1")).toBe(TOKEN);
    expect(tokenStore.get("hc_2")).toBeNull();
    expect(tokenStore.get("../x")).toBeNull();
    sessionStorage.setItem("hyperchat:donation:hc_3", "not-a-token");
    expect(tokenStore.get("hc_3")).toBeNull();
  });
});

/** An identifier together with an address is refused by the API, so no address field may be there at all. */
function expectNoAddress(body: Record<string, unknown>) {
  for (const field of ["voice_message_url", "media_url", "hypersound_url"]) {
    expect(body).not.toHaveProperty(field);
  }
}

describe("sounds", () => {
  const BASE = "https://acct.r2.cloudflarestorage.com/media";
  const lib = (name: string) => ({
    id: name,
    sound_id: `id-${name}`,
    display_name: name,
    audio_url: `${BASE}/hypersounds/${name}.mp3`,
    thumb_url: null,
  });
  const soundCreator = {
    ...creator,
    hypersound_enabled: true,
    ai_sfx_enabled: true,
    ai_music_enabled: false,
  } as Creator;
  const soundPricing = { ...pricing, min_hypersound: 75, min_ai_sfx: 150, ai_sfx_seconds: 10 } as Pricing;

  async function open(who: Creator = soundCreator) {
    render(<DonatePanel creator={who} pricing={soundPricing} accent="#000" />);
    await vi.waitFor(() =>
      expect((screen.getByRole("button", { name: "Send" }) as HTMLButtonElement).disabled).toBe(false),
    );
    fireEvent.change(screen.getByLabelText("Your name"), { target: { value: "Ravi" } });
    fireEvent.change(screen.getByLabelText("Amount"), { target: { value: "200" } });
  }
  const body = () => calls.find((c) => c.name === "checkout")!.args[1] as Record<string, unknown>;

  it("offers only the kinds the creator takes; text and voice always", async () => {
    await open();
    for (const label of ["Message", "Voice message", "HyperSound", "AI sound effect"]) {
      expect(screen.getByRole("radio", { name: label })).toBeTruthy();
    }
    expect(screen.queryByRole("radio", { name: "AI music" })).toBeNull();
    expect(screen.queryByRole("radio", { name: "Picture" })).toBeNull(); // media uploads are off
    cleanup();
    await open(creator);
    expect(screen.getAllByRole("radio").map((r) => r.getAttribute("value"))).toEqual(["text", "voice"]);
  });

  it("sells only library sounds, never the creator's own board audio, and sends no message with one", async () => {
    answers.hypersounds = () => fail(503, "Service unavailable"); // not needed: the board says what is sold
    answers.soundboard = () =>
      ok({
        sounds: [
          { ...lib("airhorn"), display_name: "Horn!", buyable: true },
          { ...lib("gone"), buyable: false },
          {
            id: "own",
            sound_id: "id-own",
            buyable: false,
            display_name: "My laugh",
            audio_url: `${BASE}/soundboards/tsukii/own.mp3`,
            thumb_url: null,
          },
        ],
      });
    await open({ ...soundCreator, soundboard_enabled: true } as Creator);
    fireEvent.click(screen.getByRole("radio", { name: "HyperSound" }));
    expect(await screen.findByRole("radio", { name: "Horn!" })).toBeTruthy();
    expect(screen.queryByText("My laugh")).toBeNull();
    expect(screen.queryByText("gone")).toBeNull();
    expect(screen.queryByLabelText("Message (optional)")).toBeNull();
    expect(screen.getByText(/Minimum ₹75/)).toBeTruthy();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
    fireEvent.click(screen.getByRole("radio", { name: "Horn!" }));
    send();
    await vi.waitFor(() => expect(names()).toContain("checkout"));
    expect(body()).toMatchObject({
      sound_id: "id-airhorn",
      message: null,
      ai_kind: null,
      ai_prompt: null,
    });
    expectNoAddress(body());
  });

  it("shows the board's error instead of guessing the list when the board is on but cannot be read", async () => {
    answers.hypersounds = () => ok({ sounds: [lib("boom")] });
    answers.soundboard = () => fail(503, "Service unavailable");
    await open({ ...soundCreator, soundboard_enabled: true } as Creator);
    fireEvent.click(screen.getByRole("radio", { name: "HyperSound" }));
    expect(await screen.findByText(/Service unavailable/)).toBeTruthy();
    expect(screen.queryByRole("radio", { name: "boom" })).toBeNull();
  });

  it("lists the library when the board answers 404 (off)", async () => {
    answers.hypersounds = () => ok({ sounds: [lib("boom")] });
    answers.soundboard = () => fail(404, "Soundboard not enabled");
    await open({ ...soundCreator, soundboard_enabled: true } as Creator);
    fireEvent.click(screen.getByRole("radio", { name: "HyperSound" }));
    expect(await screen.findByRole("radio", { name: "boom" })).toBeTruthy();
  });

  it("says so when a preview cannot be played", async () => {
    vi.stubGlobal(
      "Audio",
      class {
        src = "";
        pause() {}
        play() {
          return Promise.reject(new Error("blocked"));
        }
      },
    );
    answers.hypersounds = () => ok({ sounds: [lib("boom")] });
    answers.preview = () => ok({ url: "https://signed.example/boom?sig=1", expires_in: 60 });
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "HyperSound" }));
    const play = await screen.findByRole("button", { name: "Play boom" });
    await act(async () => {
      fireEvent.click(play);
    });
    expect(await screen.findByText("The preview could not be played. Please try again.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Play boom" })).toBeTruthy();
  });

  describe("a preview interrupted before it settles", () => {
    let audios: { src: string; played: boolean; reject?: (e: Error) => void }[];
    beforeEach(() => {
      audios = [];
      vi.stubGlobal(
        "Audio",
        class {
          src = "";
          played = false;
          reject?: (e: Error) => void;
          onerror: (() => void) | null = null;
          constructor() {
            audios.push(this);
          }
          pause() {
            this.reject?.(new DOMException("interrupted", "AbortError"));
          }
          play() {
            this.played = true;
            return new Promise<void>((_, reject) => (this.reject = reject)); // never settles on its own
          }
        },
      );
    });
    const deferred = () => {
      let resolve!: (r: Result) => void;
      const promise = new Promise<Result>((r) => (resolve = r));
      return { promise, resolve };
    };

    it("Stop before play() settles is not an error, and the button goes back to Play", async () => {
      answers.hypersounds = () => ok({ sounds: [lib("boom")] });
      answers.preview = () => ok({ url: "https://signed.example/boom", expires_in: 60 });
      await open();
      fireEvent.click(screen.getByRole("radio", { name: "HyperSound" }));
      const play = await screen.findByRole("button", { name: "Play boom" });
      await act(async () => {
        fireEvent.click(play);
      });
      expect(audios[0]!.played).toBe(true); // play() is pending
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Stop boom" }));
      });
      expect(screen.getByRole("button", { name: "Play boom" })).toBeTruthy();
      expect(screen.queryByText(/could not be played/)).toBeNull();
    });

    it("an answer arriving after the picker is gone plays nothing", async () => {
      const late = deferred();
      answers.hypersounds = () => ok({ sounds: [lib("boom")] });
      answers.preview = () => late.promise as unknown as Result;
      await open();
      fireEvent.click(screen.getByRole("radio", { name: "HyperSound" }));
      fireEvent.click(await screen.findByRole("button", { name: "Play boom" }));
      fireEvent.click(screen.getByRole("radio", { name: "Message" })); // the picker unmounts
      await act(async () => late.resolve(ok({ url: "https://signed.example/boom", expires_in: 60 })));
      expect(audios.some((a) => a.played)).toBe(false);
    });

    it("of two quick clicks, only the later sound plays, whatever order the answers come in", async () => {
      const first = deferred();
      answers.hypersounds = () => ok({ sounds: [lib("boom"), lib("horn")] });
      answers.preview = (_slug, id) =>
        (id === "id-boom"
          ? first.promise
          : ok({ url: "https://signed.example/horn", expires_in: 60 })) as unknown as Result;
      await open();
      fireEvent.click(screen.getByRole("radio", { name: "HyperSound" }));
      fireEvent.click(await screen.findByRole("button", { name: "Play boom" }));
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Play horn" }));
      });
      await act(async () => first.resolve(ok({ url: "https://signed.example/boom", expires_in: 60 })));
      expect(audios.filter((a) => a.played).map((a) => a.src)).toEqual(["https://signed.example/horn"]);
      expect(screen.getByRole("button", { name: "Stop horn" })).toBeTruthy();
      expect(screen.queryByText(/could not be played/)).toBeNull();
    });
  });

  it("marks only the chosen row and only the playing one when two rows are the same sound", async () => {
    const twice = { ...lib("boom"), id: "boom-2", display_name: "boom again", buyable: true };
    answers.soundboard = () => ok({ sounds: [{ ...lib("boom"), buyable: true }, twice] });
    answers.preview = () => new Promise(() => {}) as unknown as Result; // still being asked for
    await open({ ...soundCreator, soundboard_enabled: true } as Creator);
    fireEvent.click(screen.getByRole("radio", { name: "HyperSound" }));
    const row = (name: string) => screen.getByRole("radio", { name }) as HTMLInputElement;
    await screen.findByRole("radio", { name: "boom" });
    for (const [chosen, other] of [
      ["boom again", "boom"],
      ["boom", "boom again"],
    ] as const) {
      fireEvent.click(row(chosen));
      expect([row(chosen).checked, row(other).checked]).toEqual([true, false]);
      fireEvent.click(screen.getByRole("button", { name: `Play ${chosen}` }));
      expect(screen.getByRole("button", { name: `Stop ${chosen}` })).toBeTruthy();
      expect(screen.getByRole("button", { name: `Play ${other}` })).toBeTruthy();
    }
    // Back from another kind the list is new: the choice still shows, on one row.
    fireEvent.click(screen.getByRole("radio", { name: "Message" }));
    fireEvent.click(screen.getByRole("radio", { name: "HyperSound" }));
    await screen.findByRole("radio", { name: "boom" });
    expect([row("boom"), row("boom again")].filter((r) => r.checked)).toHaveLength(1);
    send();
    await vi.waitFor(() => expect(names()).toContain("checkout"));
    expect(body()).toMatchObject({ sound_id: "id-boom" });
  });

  it("asks for a sound before any checkout", async () => {
    answers.hypersounds = () => ok({ sounds: [lib("boom")] });
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "HyperSound" }));
    await screen.findByRole("radio", { name: "boom" });
    send();
    expect(await screen.findByText("Choose a sound.")).toBeTruthy();
    expect(names()).not.toContain("checkout");
  });

  it("drops a sound the API no longer sells, reads the list again and never picks another", async () => {
    answers.hypersounds = () => ok({ sounds: [lib("boom"), lib("horn")] });
    answers.checkout = () => fail(400, "Invalid HyperSound");
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "HyperSound" }));
    fireEvent.click(await screen.findByRole("radio", { name: "boom" }));
    answers.hypersounds = () => ok({ sounds: [lib("horn")] });
    send();
    expect(await screen.findByText(/no longer available\. Please choose a sound again/)).toBeTruthy();
    const horn = (await screen.findByRole("radio", { name: "horn" })) as HTMLInputElement;
    expect(horn.checked).toBe(false);
    expect(screen.queryByRole("radio", { name: "boom" })).toBeNull();
    expect(calls.filter((c) => c.name === "hypersounds").map((c) => c.args)).toEqual([[false], [true]]);
    send();
    expect(await screen.findByText("Choose a sound.")).toBeTruthy();
    expect(names().filter((n) => n === "checkout")).toHaveLength(1);
  });

  it("plays a preview from the URL the API signs, asked only on click", async () => {
    const played: string[] = [];
    vi.stubGlobal(
      "Audio",
      class {
        src = "";
        onended: (() => void) | null = null;
        pause() {}
        play() {
          played.push(this.src);
          return Promise.resolve();
        }
      },
    );
    answers.hypersounds = () => ok({ sounds: [lib("boom")] });
    answers.preview = () => ok({ url: "https://signed.example/boom?sig=1", expires_in: 60 });
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "HyperSound" }));
    const play = await screen.findByRole("button", { name: "Play boom" });
    expect(names()).not.toContain("preview");
    await act(async () => {
      fireEvent.click(play);
    });
    expect(calls.find((c) => c.name === "preview")!.args).toEqual(["tsukii", "id-boom"]);
    expect(played).toEqual(["https://signed.example/boom?sig=1"]);
    expect(screen.getByRole("button", { name: "Stop boom" })).toBeTruthy();
  });

  it("sends an AI sound effect with its prompt and no message", async () => {
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "AI sound effect" }));
    const prompt = screen.getByLabelText("Describe the sound") as HTMLTextAreaElement;
    expect(prompt.maxLength).toBe(500);
    expect(screen.getByText(/up to 10 seconds/)).toBeTruthy();
    fireEvent.change(prompt, { target: { value: "  thunder over a stadium " } });
    send();
    await vi.waitFor(() => expect(names()).toContain("checkout"));
    expect(body()).toMatchObject({
      ai_kind: "sfx",
      ai_prompt: "thunder over a stadium",
      message: null,
    });
    expectNoAddress(body());
    expect(body()).not.toHaveProperty("sound_id"); // an older API refuses a field it does not know, even null
  });
});

describe("uploads", () => {
  const VOICE_URL = "https://acct.r2.cloudflarestorage.com/media/voice-messages/tsukii_1_a.webm";
  const MEDIA_URL = "https://acct.r2.cloudflarestorage.com/media/donation-media/tsukii_1_b.png";
  const upPricing = {
    ...pricing,
    min_voice: 50,
    min_media: 100,
    voice_duration_tiers: [
      { min_amount: 50, max_duration_seconds: 15 },
      { min_amount: 150, max_duration_seconds: 30 },
    ],
  } as Pricing;
  const upCreator = { ...creator, media_upload_enabled: true, media_max_file_size_mb: 1 } as Creator;
  const recorders: { state: string; mimeType: string }[] = [];
  const trackStops: number[] = [];

  class FakeRecorder {
    static isTypeSupported = (type: string): boolean => type === "audio/webm;codecs=opus";
    state = "inactive";
    mimeType: string;
    ondataavailable: ((e: { data: Blob }) => void) | null = null;
    onstop: (() => void) | null = null;
    constructor(_stream: unknown, opts: { mimeType: string }) {
      this.mimeType = opts.mimeType;
      recorders.push(this);
    }
    start() {
      this.state = "recording";
    }
    stop() {
      this.state = "inactive";
      this.ondataavailable?.({ data: new Blob(["voice"], { type: "audio/webm" }) });
      this.onstop?.();
    }
  }

  beforeEach(() => {
    recorders.length = 0;
    trackStops.length = 0;
    URL.createObjectURL = () => "blob:local";
    URL.revokeObjectURL = () => {};
    vi.stubGlobal("MediaRecorder", FakeRecorder);
    Object.defineProperty(navigator, "mediaDevices", {
      configurable: true,
      value: { getUserMedia: async () => ({ getTracks: () => [{ stop: () => trackStops.push(1) }] }) },
    });
    answers.uploadGrant = (_slug, kind) => ok({ grant: `grant-${String(kind)}`, expires_at: "later" }, 201);
  });

  async function open(who: Creator = upCreator, amount = "200") {
    render(<DonatePanel creator={who} pricing={upPricing} accent="#000" />);
    await vi.waitFor(() =>
      expect((screen.getByRole("button", { name: "Send" }) as HTMLButtonElement).disabled).toBe(false),
    );
    fireEvent.change(screen.getByLabelText("Your name"), { target: { value: "Ravi" } });
    fireEvent.change(screen.getByLabelText("Amount"), { target: { value: amount } });
  }
  const fileInput = () => document.querySelector<HTMLInputElement>('input[type="file"]')!;
  const png = (bytes = 10) => new File([new Uint8Array(bytes)], "a.png", { type: "image/png" });
  const body = () => calls.find((c) => c.name === "checkout")!.args[1] as Record<string, unknown>;

  it("uploads the picture with a fresh grant, then sends its identifier and no message", async () => {
    answers.upload = () => ok({ upload_id: "up-media", media_url: MEDIA_URL, media_type: "image" }, 201);
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Picture" }));
    expect(screen.getByText(/up to 1 MB/)).toBeTruthy();
    const file = png();
    fireEvent.change(fileInput(), { target: { files: [file] } });
    expect(screen.getByRole("img", { name: "Preview of what you will send" })).toBeTruthy();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
    send();
    await vi.waitFor(() => expect(names()).toContain("checkout"));
    expect(names().filter((n) => n.startsWith("upload"))).toEqual(["uploadGrant", "upload"]);
    expect(calls.find((c) => c.name === "uploadGrant")!.args).toEqual(["tsukii", "media"]);
    expect(calls.find((c) => c.name === "upload")!.args).toEqual([
      "tsukii",
      "media",
      "grant-media",
      file,
      "image/png",
    ]);
    expect(body()).toMatchObject({ media_upload_id: "up-media", message: null });
    expect(body()).not.toHaveProperty("voice_upload_id");
    expectNoAddress(body());
  });

  it("refuses a picture of the wrong type or over the creator's limit before any upload", async () => {
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Picture" }));
    fireEvent.change(fileInput(), { target: { files: [png(1024 * 1024 + 1)] } });
    expect(screen.getByText("The picture is too large. The maximum is 1 MB.")).toBeTruthy();
    fireEvent.change(fileInput(), {
      target: { files: [new File(["x"], "a.svg", { type: "image/svg+xml" })] },
    });
    expect(screen.getByText("Choose a JPG, PNG, WebP or GIF picture.")).toBeTruthy();
    send();
    expect(await screen.findByText("Choose a picture first.")).toBeTruthy();
    expect(names()).not.toContain("uploadGrant");
  });

  it("shows the API's refusal of an upload and starts no payment", async () => {
    answers.upload = () => fail(415, "File content does not match its type");
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Picture" }));
    fireEvent.change(fileInput(), { target: { files: [png()] } });
    send();
    expect(await screen.findByText(/File content does not match its type/)).toBeTruthy();
    expect(names()).not.toContain("checkout");
  });

  it("does not upload the same picture again when a refused checkout is sent again", async () => {
    let n = 0;
    answers.upload = () => ok({ upload_id: "up-media", media_url: MEDIA_URL, media_type: "image" }, 201);
    answers.checkout = () => (++n === 1 ? fail(400, "Media requires minimum INR 100") : ok(rzpOrder, 201));
    answers.status = () => status("pending");
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Picture" }));
    fireEvent.change(fileInput(), { target: { files: [png()] } });
    send();
    expect(await screen.findByText(/Media requires minimum/)).toBeTruthy();
    send();
    await vi.waitFor(() => expect(names().filter((x) => x === "checkout")).toHaveLength(2));
    expect(names().filter((x) => x === "upload")).toHaveLength(1);
    expect(names().filter((x) => x === "uploadGrant")).toHaveLength(1);
  });

  // Every refusal of the file itself: a voice message gets the last two in the same words (backend/app/payments).
  const REFUSED = ["This upload has expired. Please upload the file again.", "Attachment not found"];

  it.each(["Invalid media", ...REFUSED])("uploads the same picture again after %s", async (refusal) => {
    let n = 0;
    answers.upload = () => ok({ upload_id: `up-${++n}`, media_type: "image" }, 201);
    answers.checkout = () => (n === 1 ? fail(400, refusal) : ok(rzpOrder, 201));
    answers.status = () => status("pending");
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Picture" }));
    fireEvent.change(fileInput(), { target: { files: [png()] } });
    send();
    expect(await screen.findByText(new RegExp(refusal))).toBeTruthy();
    send(); // the very same file: the browser reports no change when it is picked again
    await vi.waitFor(() => expect(names().filter((x) => x === "checkout")).toHaveLength(2));
    const sent = calls.filter((c) => c.name === "checkout").map((c) => c.args[1]);
    expect(sent).toMatchObject([{ media_upload_id: "up-1" }, { media_upload_id: "up-2" }]);
  });

  it.each(["Invalid voice message", ...REFUSED])(
    "uploads the same recording again after %s",
    async (refusal) => {
      let n = 0;
      answers.upload = () => ok({ upload_id: `up-${++n}` }, 201);
      answers.checkout = () => (n === 1 ? fail(400, refusal) : ok(rzpOrder, 201));
      answers.status = () => status("pending");
      await open();
      fireEvent.click(screen.getByRole("radio", { name: "Voice message" }));
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Record a voice message" }));
      });
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Stop recording" }));
      });
      send();
      expect(await screen.findByText(new RegExp(refusal))).toBeTruthy();
      send();
      await vi.waitFor(() => expect(names().filter((x) => x === "checkout")).toHaveLength(2));
      const sent = calls.filter((c) => c.name === "checkout").map((c) => c.args[1]);
      expect(sent).toMatchObject([{ voice_upload_id: "up-1" }, { voice_upload_id: "up-2" }]);
    },
  );

  it("starts no payment when the upload's answer has no identifier, whatever address it has", async () => {
    answers.upload = () => ok({ media_url: MEDIA_URL, media_type: "image" }, 201);
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Picture" }));
    fireEvent.change(fileInput(), { target: { files: [png()] } });
    send();
    expect(await screen.findByText("The upload could not be completed. Please try again.")).toBeTruthy();
    expect(names()).not.toContain("checkout");
  });

  it("records WebM/Opus within the amount's limit, plays it back, then uploads it as audio/webm", async () => {
    answers.upload = () => ok({ upload_id: "up-voice", voice_message_url: VOICE_URL }, 201);
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Voice message" }));
    expect(screen.getByText("Up to 30 seconds for this amount.")).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record a voice message" }));
    });
    expect(recorders[0]!.mimeType).toBe("audio/webm;codecs=opus");
    expect(screen.getByRole("status").textContent).toMatch(/Recording/);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Stop recording" }));
    });
    expect(trackStops).toHaveLength(1); // the microphone is released
    expect(screen.getByLabelText("Your voice message")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Record again" })).toBeTruthy();
    send();
    await vi.waitFor(() => expect(names()).toContain("checkout"));
    const [, kind, grant, blob, type] = calls.find((c) => c.name === "upload")!.args;
    expect([kind, grant, type]).toEqual(["voice", "grant-voice", "audio/webm;codecs=opus"]);
    expect((blob as Blob).type).toBe("audio/webm");
    expect(body()).toMatchObject({ voice_upload_id: "up-voice", message: null });
    expect(body()).not.toHaveProperty("media_upload_id");
    expectNoAddress(body());
  });

  it("stops the recording by itself at the amount's limit", async () => {
    await open(upCreator, "60");
    fireEvent.click(screen.getByRole("radio", { name: "Voice message" }));
    expect(screen.getByText("Up to 15 seconds for this amount.")).toBeTruthy();
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record a voice message" }));
    });
    await act(async () => {
      vi.advanceTimersByTime(14_000);
    });
    expect(recorders[0]!.state).toBe("recording");
    await act(async () => {
      vi.advanceTimersByTime(1_000);
    });
    expect(recorders[0]!.state).toBe("inactive");
    expect(screen.getByLabelText("Your voice message")).toBeTruthy();
  });

  it("starts one stream and one recorder however often Record is clicked during the permission prompt", async () => {
    let grant!: (s: unknown) => void;
    let asked = 0;
    Object.defineProperty(navigator, "mediaDevices", {
      configurable: true,
      value: {
        getUserMedia: () => {
          asked += 1;
          return new Promise((resolve) => (grant = resolve));
        },
      },
    });
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Voice message" }));
    const record = screen.getByRole("button", { name: "Record a voice message" });
    fireEvent.click(record);
    fireEvent.click(record);
    await act(async () => grant({ getTracks: () => [{ stop: () => trackStops.push(1) }] }));
    expect(asked).toBe(1);
    expect(recorders).toHaveLength(1);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Stop recording" }));
    });
    expect(recorders[0]!.state).toBe("inactive");
    expect(trackStops).toHaveLength(1);
  });

  it("releases the microphone and says so when the recorder cannot start", async () => {
    vi.stubGlobal(
      "MediaRecorder",
      class extends FakeRecorder {
        override start() {
          throw new DOMException("busy", "InvalidStateError");
        }
      },
    );
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Voice message" }));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record a voice message" }));
    });
    expect(screen.getByText(/The microphone is not available/)).toBeTruthy();
    expect(trackStops).toHaveLength(1);
    expect(screen.queryByRole("status")).toBeNull(); // not shown as recording
    expect(screen.getByRole("button", { name: "Record a voice message" })).toBeTruthy(); // and a new try is possible
  });

  describe("a browser that cannot record WebM (Safari)", () => {
    const refused = async () => {
      await open();
      fireEvent.click(screen.getByRole("radio", { name: "Voice message" }));
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Record a voice message" }));
      });
    };
    const told = () =>
      expect(screen.getByText(/cannot record voice messages in the format HyperChat plays/)).toBeTruthy();

    it("is told before recording when it reports no WebM/Opus support", async () => {
      vi.stubGlobal(
        "MediaRecorder",
        class extends FakeRecorder {
          static override isTypeSupported = () => false;
        },
      );
      await open();
      fireEvent.click(screen.getByRole("radio", { name: "Voice message" }));
      told();
      expect(screen.queryByRole("button", { name: "Record a voice message" })).toBeNull();
    });

    it("is told, with the microphone released, when the recorder refuses WebM", async () => {
      vi.stubGlobal(
        "MediaRecorder",
        class extends FakeRecorder {
          constructor(stream: unknown, opts: { mimeType: string }) {
            super(stream, opts);
            throw new DOMException("unsupported", "NotSupportedError");
          }
        },
      );
      await refused();
      told();
      expect(trackStops).toHaveLength(1);
    });

    it("is told, and nothing is uploaded, when the recording comes out in another type", async () => {
      vi.stubGlobal(
        "MediaRecorder",
        class extends FakeRecorder {
          override stop() {
            this.state = "inactive";
            this.ondataavailable?.({ data: new Blob(["voice"], { type: "audio/mp4" }) });
            this.onstop?.();
          }
        },
      );
      await refused();
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Stop recording" }));
      });
      told();
      send();
      expect(await screen.findByText("Record a voice message first.")).toBeTruthy();
      expect(names()).not.toContain("uploadGrant");
    });
  });

  it("asks for a recording before any upload, and says so where recording is not possible", async () => {
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Voice message" }));
    send();
    expect(await screen.findByText("Record a voice message first.")).toBeTruthy();
    expect(names()).not.toContain("uploadGrant");
    cleanup();
    vi.stubGlobal("MediaRecorder", undefined);
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Voice message" }));
    expect(screen.getByText(/cannot record voice messages/)).toBeTruthy();
  });
});

describe("Viewer Interaction Terms (L-C)", () => {
  const HASH = "c0d0299f".padEnd(64, "e");
  const terms = (required: boolean, version = "2026-10-24", sha256 = HASH, path = "/viewer-terms") =>
    ok({
      required,
      viewer_terms: { version, sha256, public_path: path, effective_at: "2026-11-06T18:30:00Z" },
      privacy_policy: { version: "2026-10-24", public_path: "/privacy-policy" },
    });
  const refused = (code: string): Result => ({
    ok: false,
    error: { kind: "http", status: 409, error: "refused", code },
  });
  const box = () =>
    screen.queryByRole("checkbox", { name: /Viewer Interaction Terms/ }) as HTMLInputElement | null;
  const checkouts = () => calls.filter((c) => c.name === "checkout");
  const termsReads = () => calls.filter((c) => c.name === "viewerTerms").map((c) => c.args[0] ?? false);

  it("shows no box and sends no field while the API does not require the terms", async () => {
    answers.viewerTerms = () => terms(false);
    answers.checkout = () => ok(rzpOrder, 201);
    await fill();
    expect(box()).toBeNull();
    send();
    await vi.waitFor(() => expect(checkouts()).toHaveLength(1));
    expect(checkouts()[0]!.args[1]).not.toHaveProperty("viewer_terms");
  });

  it("shows no box and still sends when the terms cannot be read (an API without L-C)", async () => {
    answers.viewerTerms = () => fail(404, "Not Found");
    answers.checkout = () => ok(rzpOrder, 201);
    await fill();
    expect(box()).toBeNull();
    send();
    await vi.waitFor(() => expect(checkouts()).toHaveLength(1));
  });

  it("when required: an unticked box of its own, the terms' page in a new tab, and no checkout until it is ticked", async () => {
    answers.viewerTerms = () => terms(true);
    answers.checkout = () => ok(rzpOrder, 201);
    await fill();
    await vi.waitFor(() => expect(box()).not.toBeNull());
    expect(box()!.checked).toBe(false);
    expect(box()!.required).toBe(true);
    const label = box()!.closest("div")!;
    expect(label.textContent).toBe("I agree to the Viewer Interaction Terms (version 2026-10-24).");
    expect(label.textContent).not.toMatch(/Privacy/); // the Privacy Policy is a notice, never part of this
    const link = within(label).getByRole("link", { name: "Viewer Interaction Terms" });
    expect([link.getAttribute("href"), link.getAttribute("target")]).toEqual(["/viewer-terms", "_blank"]);
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);

    send();
    expect((await screen.findByRole("alert")).textContent).toBe(
      "Please confirm the Viewer Interaction Terms.",
    );
    expect(checkouts()).toHaveLength(0);

    fireEvent.click(box()!);
    send();
    await vi.waitFor(() => expect(checkouts()).toHaveLength(1));
    expect(checkouts()[0]!.args[1]).toMatchObject({ viewer_terms: { version: "2026-10-24", sha256: HASH } });
  });

  it.each(["viewer_terms_version_mismatch", "viewer_terms_required"])(
    "after a 409 %s: reads the terms again past the cache, unticked, and sends nothing by itself",
    async (code) => {
      // mismatch: the box was shown and ticked, then a new version took effect; required: the switch went on.
      let current = terms(code === "viewer_terms_version_mismatch");
      answers.viewerTerms = () => current;
      answers.checkout = () => refused(code);
      await fill();
      if (code === "viewer_terms_version_mismatch") {
        await vi.waitFor(() => expect(box()).not.toBeNull());
        fireEvent.click(box()!);
      } else expect(box()).toBeNull();
      current = terms(true, "2026-12-01", "d".repeat(64));
      send();
      expect((await screen.findByRole("alert")).textContent).toBe(
        "The Viewer Interaction Terms have been updated. Please read them and confirm again.",
      );
      expect(termsReads()).toEqual([false, true]); // the second read skips every cache
      expect(box()!.checked).toBe(false);
      expect(box()!.closest("div")!.textContent).toMatch(/version 2026-12-01/);
      expect(checkouts()).toHaveLength(1);

      answers.checkout = () => ok(rzpOrder, 201);
      fireEvent.click(box()!);
      send();
      await vi.waitFor(() => expect(checkouts()).toHaveLength(2));
      expect(checkouts()[1]!.args[1]).toMatchObject({
        viewer_terms: { version: "2026-12-01", sha256: "d".repeat(64) },
      });
    },
  );

  it("links the registered page whatever its depth, and the known page for a path 0091 would refuse", async () => {
    for (const [path, href] of [
      ["/legal/viewer-terms", "/legal/viewer-terms"],
      ["/Viewer-Terms", "/viewer-terms"],
      ["/a/../b", "/viewer-terms"],
      ["//evil.invalid", "/viewer-terms"],
    ] as const) {
      answers.viewerTerms = () => terms(true, "2026-10-24", HASH, path);
      await fill();
      await vi.waitFor(() => expect(box()).not.toBeNull());
      const link = within(box()!.closest("div")!).getByRole("link", { name: "Viewer Interaction Terms" });
      expect(link.getAttribute("href")).toBe(href);
      cleanup();
    }
  });

  it("does not say the terms were updated when they were never read, after a failed first read", async () => {
    let current: Result = fail(503, "unavailable");
    answers.viewerTerms = () => current;
    answers.checkout = () => refused("viewer_terms_required");
    await fill();
    expect(box()).toBeNull();
    current = terms(true);
    send();
    expect((await screen.findByRole("alert")).textContent).toBe(
      "Please read the Viewer Interaction Terms and confirm them before you send.",
    );
    expect(box()!.checked).toBe(false);
  });

  it("asks for a new tick after a 409 even when the read gives the same version back", async () => {
    answers.viewerTerms = () => terms(true);
    answers.checkout = () => refused("viewer_terms_version_mismatch");
    await fill();
    await vi.waitFor(() => expect(box()).not.toBeNull());
    fireEvent.click(box()!);
    send();
    await screen.findByRole("alert");
    expect(termsReads()).toEqual([false, true]);
    expect(box()!.checked).toBe(false);
  });

  it("says to try later, without looping, when the read after a 409 has nothing to confirm", async () => {
    answers.viewerTerms = () => terms(true);
    answers.checkout = () => refused("viewer_terms_version_mismatch");
    await fill();
    await vi.waitFor(() => expect(box()).not.toBeNull());
    fireEvent.click(box()!);
    answers.viewerTerms = () => fail(503, "unavailable");
    send();
    expect((await screen.findByRole("alert")).textContent).toBe(
      "Your message could not be sent right now. Please try again in a moment.",
    );
    expect(box()).toBeNull();
    expect(checkouts()).toHaveLength(1);
    expect(termsReads()).toEqual([false, true]);
  });
});
