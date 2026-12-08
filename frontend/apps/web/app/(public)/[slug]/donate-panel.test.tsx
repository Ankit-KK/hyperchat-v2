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
const { CreatorScene } = await import("./creator-scene");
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

/** A matchMedia stub whose phone answer can be flipped, as rotating a phone would. */
function screenSize(phone: boolean) {
  const listeners = new Set<() => void>();
  vi.stubGlobal("matchMedia", () => ({
    get matches() {
      return phone;
    },
    addEventListener: (_: string, fn: () => void) => listeners.add(fn),
    removeEventListener: (_: string, fn: () => void) => listeners.delete(fn),
  }));
  return (next: boolean) =>
    act(() => {
      phone = next;
      listeners.forEach((fn) => fn());
    });
}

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
        voice_message_url: null,
        media_url: null,
        hypersound_url: null,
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

describe("the Creator Edition form (package 1b)", () => {
  it("suggests 1, 2 and 5 times the API's minimum for the kind, and sets the amount", async () => {
    await fill("", "");
    const group = screen.getByRole("group", { name: "Suggested amounts" });
    const buttons = Array.from(group.querySelectorAll("button"));
    expect(buttons.map((b) => b.textContent)).toEqual(["₹40.00", "₹80.00", "₹200.00"]); // min_text 40 from the pricing call
    fireEvent.click(buttons[1]!);
    expect((screen.getByLabelText("Amount") as HTMLInputElement).value).toBe("80");
    expect(buttons[1]!.getAttribute("aria-pressed")).toBe("true");
  });

  it("offers the kinds as a named radio group with icons hidden, and shows the total on Send without renaming it", async () => {
    await fill("120");
    const group = screen.getByRole("group", { name: "What to send" });
    expect(group.querySelectorAll('input[type="radio"][name="kind"]').length).toBeGreaterThan(1);
    expect(screen.getByRole("radio", { name: "Text" })).toBeTruthy();
    expect(group.querySelectorAll('[aria-hidden="true"] svg').length).toBeGreaterThan(0);
    const send = screen.getByRole("button", { name: "Send" });
    expect(send.textContent).toContain("₹120");
  });
});

describe("the review sheet (package 1b)", () => {
  it("shows the draft, sends nothing until Pay, keeps the draft on Back, and pays with exactly one checkout", async () => {
    answers.checkout = () => ok(rzpOrder, 201);
    await fill("120", "great stream");
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    const sheet = await screen.findByRole("dialog", { name: "Review your interaction" });
    expect(sheet.textContent).toContain("Tsukii");
    expect(sheet.textContent).toContain("Ravi");
    expect(sheet.textContent).toContain("great stream");
    expect(sheet.textContent).toContain("₹120.00");
    expect(names()).not.toContain("checkout");
    fireEvent.click(within(sheet).getByRole("button", { name: "Back" }));
    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect((screen.getByLabelText("Message (optional)") as HTMLTextAreaElement).value).toBe("great stream");
    expect(names()).not.toContain("checkout");
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    const again = await screen.findByRole("dialog", { name: "Review your interaction" });
    await act(async () => {
      fireEvent.click(within(again).getByRole("button", { name: /^Pay / }));
    });
    await vi.waitFor(() => expect(names().filter((n) => n === "checkout")).toHaveLength(1));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("returns focus to Send when the sheet closes by Back or Escape", async () => {
    await fill("120");
    const send = screen.getByRole("button", { name: "Send" });
    fireEvent.click(send);
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Back" }));
    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await vi.waitFor(() => expect(document.activeElement).toBe(send)); // Radix restores focus after unmounting
    fireEvent.click(send);
    fireEvent.keyDown(await screen.findByRole("dialog"), { key: "Escape" });
    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await vi.waitFor(() => expect(document.activeElement).toBe(send)); // Radix restores focus after unmounting
  });

  it("opens the review on Enter in the name or amount field, never paying directly", async () => {
    answers.checkout = () => ok(rzpOrder, 201);
    await fill("120");
    fireEvent.keyDown(screen.getByLabelText("Your name"), { key: "Enter" });
    expect(await screen.findByRole("dialog", { name: "Review your interaction" })).toBeTruthy();
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.keyDown(screen.getByLabelText("Amount"), { key: "Enter" });
    const sheet = await screen.findByRole("dialog", { name: "Review your interaction" });
    expect(names()).not.toContain("checkout");
    await act(async () => {
      fireEvent.click(within(sheet).getByRole("button", { name: /^Pay / }));
    });
    await vi.waitFor(() => expect(names().filter((n) => n === "checkout")).toHaveLength(1));
  });

  it("bases the suggested amounts on Stripe's minimum when it is higher and Stripe is chosen", async () => {
    answers.paymentOptions = () =>
      ok({ gateways: ["razorpay", "stripe"], stripe_minimums: { INR: "500.00" } });
    await fill("120");
    const presets = () =>
      Array.from(screen.getByRole("group", { name: "Suggested amounts" }).querySelectorAll("button")).map(
        (b) => b.textContent,
      );
    expect(presets()).toEqual(["₹40.00", "₹80.00", "₹200.00"]);
    fireEvent.click(screen.getByLabelText(/Stripe/));
    expect(presets()).toEqual(["₹500.00", "₹1,000.00", "₹2,500.00"]);
  });

  it("does not open the review on Enter before the payment options have arrived", async () => {
    answers.paymentOptions = () => new Promise(() => {}) as unknown as Result; // never answers
    render(<DonatePanel creator={creator} pricing={pricing} accent="#4fb3a9" />);
    fireEvent.change(screen.getByLabelText("Your name"), { target: { value: "Ravi" } });
    fireEvent.change(screen.getByLabelText("Amount"), { target: { value: "100" } });
    fireEvent.keyDown(screen.getByLabelText("Amount"), { key: "Enter" });
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("ignores Enter while an input method is composing a word", async () => {
    await fill("120");
    fireEvent.keyDown(screen.getByLabelText("Your name"), { key: "Enter", isComposing: true });
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.keyDown(screen.getByLabelText("Your name"), { key: "Enter" });
    expect(await screen.findByRole("dialog", { name: "Review your interaction" })).toBeTruthy();
  });

  it("does not open while the form is incomplete", async () => {
    await fill("120");
    fireEvent.change(screen.getByLabelText("Your name"), { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(names()).not.toContain("checkout");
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
    expect((await screen.findByText(/Thank you/)).closest("[role=status]")!.className).toMatch(/\bmt-5\b/); // spaced like the panel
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

describe("sounds", () => {
  const BASE = "https://acct.r2.cloudflarestorage.com/media";
  const lib = (name: string) => ({
    id: name,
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

  it("still opens the review when the chosen sound is filtered out by the search", async () => {
    answers.hypersounds = () => ok({ sounds: [lib("boom"), lib("airhorn")] });
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "HyperSound" }));
    fireEvent.click(await screen.findByRole("radio", { name: "airhorn" }));
    fireEvent.change(screen.getByRole("searchbox", { name: "Search sounds" }), { target: { value: "boom" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    const sheet = await screen.findByRole("dialog", { name: "Review your interaction" });
    expect(within(sheet).getByText("airhorn")).toBeTruthy();
  });

  it("on a phone, chooses the sound in a sheet and keeps it after the sheet closes", async () => {
    vi.stubGlobal("matchMedia", () => ({ matches: true, addEventListener() {}, removeEventListener() {} }));
    answers.hypersounds = () => ok({ sounds: [lib("boom"), lib("airhorn")] });
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "HyperSound" }));
    expect(screen.getByText("No sound chosen yet.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Choose" }));
    const sheet = await screen.findByRole("dialog", { name: "Choose a sound" });
    fireEvent.click(await within(sheet).findByRole("radio", { name: "airhorn" }));
    fireEvent.click(within(sheet).getByRole("button", { name: "Done" }));
    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByText("Sound: airhorn")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(await screen.findByRole("dialog", { name: "Review your interaction" })).toBeTruthy();
  });
  it("on a phone, returns focus to the sheet's opener after Done, Escape and the close button", async () => {
    screenSize(true);
    answers.hypersounds = () => ok({ sounds: [lib("boom")] });
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "HyperSound" }));
    for (const close of ["Done", "Escape", "Close"]) {
      const opener = screen.getByRole("button", { name: /^(Choose|Change)$/ });
      opener.focus();
      fireEvent.click(opener);
      const sheet = await screen.findByRole("dialog", { name: "Choose a sound" });
      if (close === "Escape") fireEvent.keyDown(sheet, { key: "Escape" });
      else fireEvent.click(within(sheet).getByRole("button", { name: close }));
      await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      await vi.waitFor(() => expect(document.activeElement).toBe(opener), { timeout: 500 });
    }
  });

  it("on a phone, names the sheet once (title, not legend), and the summary row plays the chosen sound", async () => {
    screenSize(true);
    answers.hypersounds = () => ok({ sounds: [lib("boom")] });
    answers.preview = () => ok({ url: "https://signed.example/boom", expires_in: 60 });
    const played: string[] = [];
    vi.stubGlobal(
      "Audio",
      class {
        src = "";
        play() {
          played.push(this.src);
          return Promise.resolve();
        }
        pause() {}
      },
    );
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "HyperSound" }));
    fireEvent.click(screen.getByRole("button", { name: "Choose" }));
    const sheet = await screen.findByRole("dialog", { name: "Choose a sound" });
    expect(within(sheet).getByText("Choose a sound", { selector: "legend" }).className).toBe("sr-only");
    fireEvent.click(await within(sheet).findByRole("radio", { name: "boom" }));
    fireEvent.click(within(sheet).getByRole("button", { name: "Done" }));
    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Play boom" }));
    });
    expect(played).toEqual(["https://signed.example/boom"]);
    expect(screen.getByRole("button", { name: "Stop boom" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Change" })).toBeTruthy();
  });

  it("rotating with the sheet open closes it, keeps the choice, and never reopens it by itself", async () => {
    const rotate = screenSize(true);
    answers.hypersounds = () => ok({ sounds: [lib("boom"), lib("airhorn")] });
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "HyperSound" }));
    fireEvent.click(screen.getByRole("button", { name: "Choose" }));
    const sheet = await screen.findByRole("dialog", { name: "Choose a sound" });
    fireEvent.click(await within(sheet).findByRole("radio", { name: "airhorn" }));
    await rotate(false); // landscape tablet layout: the list is inline
    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect((screen.getByRole("radio", { name: "airhorn" }) as HTMLInputElement).checked).toBe(true);
    await rotate(true);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByText("Sound: airhorn")).toBeTruthy();
  });

  it("searches the loaded sounds by name, and names the chosen sound in the review", async () => {
    answers.hypersounds = () => ok({ sounds: [lib("boom"), lib("airhorn"), lib("applause")] });
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "HyperSound" }));
    const search = await screen.findByRole("searchbox", { name: "Search sounds" });
    fireEvent.change(search, { target: { value: "AIR" } });
    expect(screen.getByRole("radio", { name: "airhorn" })).toBeTruthy();
    expect(screen.queryByRole("radio", { name: "boom" })).toBeNull();
    fireEvent.change(search, { target: { value: "zzz" } });
    expect(screen.getByText(/No sound matches/)).toBeTruthy();
    fireEvent.change(search, { target: { value: "" } });
    fireEvent.click(screen.getByRole("radio", { name: "applause" }));
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    const sheet = await screen.findByRole("dialog", { name: "Review your interaction" });
    expect(within(sheet).getByText("Sound")).toBeTruthy();
    expect(within(sheet).getByText("applause")).toBeTruthy();
    expect(names()).not.toContain("checkout");
  });

  it("offers only the kinds the creator takes; text and voice always", async () => {
    await open();
    for (const label of ["Text", "Voice", "HyperSound", "AI Sound"]) {
      expect(screen.getByRole("radio", { name: label })).toBeTruthy();
    }
    expect(screen.queryByRole("radio", { name: "AI Music" })).toBeNull();
    expect(screen.queryByRole("radio", { name: "Media" })).toBeNull(); // media uploads are off
    cleanup();
    await open(creator);
    expect(screen.getAllByRole("radio").map((r) => r.getAttribute("value"))).toEqual(["text", "voice"]);
  });

  it("sells only library sounds, never the creator's own board audio, and sends no message with one", async () => {
    answers.hypersounds = () => ok({ sounds: [lib("boom"), lib("airhorn")] });
    answers.soundboard = () =>
      ok({
        sounds: [
          { ...lib("airhorn"), display_name: "Horn!" },
          {
            id: "own",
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
    expect(screen.queryByText("boom")).toBeNull(); // not on this creator's board
    expect(screen.queryByLabelText("Message (optional)")).toBeNull();
    expect(screen.getByText(/Minimum ₹75/)).toBeTruthy();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
    fireEvent.click(screen.getByRole("radio", { name: "Horn!" }));
    send();
    await vi.waitFor(() => expect(names()).toContain("checkout"));
    expect(body()).toMatchObject({
      hypersound_url: `${BASE}/hypersounds/airhorn.mp3`,
      message: null,
      ai_kind: null,
      ai_prompt: null,
    });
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
      fireEvent.click(screen.getByRole("radio", { name: "Text" })); // the picker unmounts
      await act(async () => late.resolve(ok({ url: "https://signed.example/boom", expires_in: 60 })));
      expect(audios.some((a) => a.played)).toBe(false);
    });

    it("of two quick clicks, only the later sound plays, whatever order the answers come in", async () => {
      const first = deferred();
      answers.hypersounds = () => ok({ sounds: [lib("boom"), lib("horn")] });
      answers.preview = (_slug, url) =>
        (String(url).includes("boom")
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

  it("asks for a sound before any checkout", async () => {
    answers.hypersounds = () => ok({ sounds: [lib("boom")] });
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "HyperSound" }));
    await screen.findByRole("radio", { name: "boom" });
    send();
    expect(await screen.findByText("Choose a sound.")).toBeTruthy();
    expect(names()).not.toContain("checkout");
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
    expect(calls.find((c) => c.name === "preview")!.args).toEqual(["tsukii", `${BASE}/hypersounds/boom.mp3`]);
    expect(played).toEqual(["https://signed.example/boom?sig=1"]);
    expect(screen.getByRole("button", { name: "Stop boom" })).toBeTruthy();
  });

  it("sends an AI sound effect with its prompt and no message", async () => {
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "AI Sound" }));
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
      hypersound_url: null,
    });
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

  it("takes a dropped picture like a chosen one, shows it in the review by name and thumbnail, and removes it", async () => {
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Media" }));
    const zone = screen.getByText(/Or drop it here/).closest("div")!;
    fireEvent.drop(zone, { dataTransfer: { files: [png()] } });
    expect(screen.getByAltText("Preview of what you will send")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    const sheet = await screen.findByRole("dialog", { name: "Review your interaction" });
    expect(within(sheet).getByText("a.png")).toBeTruthy();
    expect(sheet.querySelector("img")).not.toBeNull();
    fireEvent.click(within(sheet).getByRole("button", { name: "Back" }));
    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "Remove the picture" }));
    expect(screen.queryByAltText("Preview of what you will send")).toBeNull();
    expect(names()).not.toContain("upload");
  });

  it("names the picture that is current after a drop replaces a chosen one, and clears a refused choice", async () => {
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Media" }));
    fireEvent.change(fileInput(), { target: { files: [png()] } });
    expect(screen.getByText("Chosen: a.png")).toBeTruthy();
    const zone = screen.getByText(/Or drop it here/).closest("div")!;
    const b = new File([new Uint8Array(10)], "b.png", { type: "image/png" });
    fireEvent.drop(zone, { dataTransfer: { files: [b] } });
    expect(screen.getByText("Chosen: b.png")).toBeTruthy();
    expect(fileInput().value).toBe("");
    const big = new File([new Uint8Array(11 * 1024 * 1024)], "big.png", { type: "image/png" });
    fireEvent.change(fileInput(), { target: { files: [big] } });
    expect(fileInput().value).toBe("");
    expect(screen.queryByText(/^Chosen:/)).toBeNull();
  });
  it("refuses a dropped picture over the creator's limit, as a chosen one", async () => {
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Media" }));
    const zone = screen.getByText(/Or drop it here/).closest("div")!;
    const big = new File([new Uint8Array(11 * 1024 * 1024)], "big.png", { type: "image/png" });
    fireEvent.drop(zone, { dataTransfer: { files: [big] } });
    expect(screen.getByRole("alert")).toBeTruthy();
    expect(screen.queryByAltText("Preview of what you will send")).toBeNull();
  });

  it("on a phone, the summary's playback stops when the recorder opens or the tab changes, and a late play() is ignored", async () => {
    screenSize(true);
    const players: { src: string; paused: boolean; started: () => void }[] = [];
    vi.stubGlobal(
      "Audio",
      class {
        src = "";
        paused = true;
        started = () => {};
        onended: (() => void) | null = null;
        constructor() {
          players.push(this);
        }
        play() {
          this.paused = false;
          return new Promise<void>((resolve) => (this.started = resolve)); // the test decides when it starts
        }
        pause() {
          this.paused = true;
        }
      },
    );
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Voice" }));
    fireEvent.click(screen.getByRole("button", { name: "Record" }));
    const sheet = await screen.findByRole("dialog", { name: "Record a voice message" });
    await act(async () => {
      fireEvent.click(within(sheet).getByRole("button", { name: "Record a voice message" }));
    });
    await act(async () => {
      fireEvent.click(within(sheet).getByRole("button", { name: "Stop recording" }));
    });
    fireEvent.click(within(sheet).getByRole("button", { name: "Done" }));
    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const play = async () => {
      fireEvent.click(screen.getByRole("button", { name: "Play your voice message" }));
      await act(async () => players[0]!.started());
      expect(screen.getByRole("button", { name: "Stop your voice message" })).toBeTruthy();
    };
    // Opening the recorder stops the playback (it must not be recorded).
    await play();
    fireEvent.click(screen.getByRole("button", { name: "Change" }));
    await screen.findByRole("dialog", { name: "Record a voice message" });
    expect(players[0]!.paused).toBe(true);
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByRole("button", { name: "Play your voice message" })).toBeTruthy();
    // Another tab stops it, and coming back offers Play, not Stop.
    await play();
    fireEvent.click(screen.getByRole("radio", { name: "Text" }));
    expect(players[0]!.paused).toBe(true);
    fireEvent.click(screen.getByRole("radio", { name: "Voice" }));
    expect(screen.getByRole("button", { name: "Play your voice message" })).toBeTruthy();
    // A play() that resolves after the tab changed does nothing.
    fireEvent.click(screen.getByRole("button", { name: "Play your voice message" }));
    fireEvent.click(screen.getByRole("radio", { name: "Text" }));
    await act(async () => players[0]!.started());
    fireEvent.click(screen.getByRole("radio", { name: "Voice" }));
    expect(screen.getByRole("button", { name: "Play your voice message" })).toBeTruthy();
  });

  it("deletes a recording, and gives its length in the review", async () => {
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Voice" }));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record a voice message" }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Stop recording" }));
    });
    expect(screen.getByText(/Your recording: 0:00/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    const sheet = await screen.findByRole("dialog", { name: "Review your interaction" });
    expect(within(sheet).getByText("Recording")).toBeTruthy();
    expect(within(sheet).getByText("0:00 long")).toBeTruthy();
    fireEvent.click(within(sheet).getByRole("button", { name: "Back" }));
    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "Delete the recording" }));
    expect(screen.queryByLabelText("Your voice message")).toBeNull();
    expect(screen.getByRole("button", { name: "Record a voice message" })).toBeTruthy();
  });
  const body = () => calls.find((c) => c.name === "checkout")!.args[1] as Record<string, unknown>;

  it("uploads the picture with a fresh grant, then sends its URL and no message", async () => {
    answers.upload = () => ok({ media_url: MEDIA_URL, media_type: "image" }, 201);
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Media" }));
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
    expect(body()).toMatchObject({ media_url: MEDIA_URL, voice_message_url: null, message: null });
  });

  it("refuses a picture of the wrong type or over the creator's limit before any upload", async () => {
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Media" }));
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
    fireEvent.click(screen.getByRole("radio", { name: "Media" }));
    fireEvent.change(fileInput(), { target: { files: [png()] } });
    send();
    expect(await screen.findByText(/File content does not match its type/)).toBeTruthy();
    expect(names()).not.toContain("checkout");
  });

  it("does not upload the same picture again when a refused checkout is sent again", async () => {
    let n = 0;
    answers.upload = () => ok({ media_url: MEDIA_URL, media_type: "image" }, 201);
    answers.checkout = () => (++n === 1 ? fail(400, "Media requires minimum INR 100") : ok(rzpOrder, 201));
    answers.status = () => status("pending");
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Media" }));
    fireEvent.change(fileInput(), { target: { files: [png()] } });
    send();
    expect(await screen.findByText(/Media requires minimum/)).toBeTruthy();
    send();
    await vi.waitFor(() => expect(names().filter((x) => x === "checkout")).toHaveLength(2));
    expect(names().filter((x) => x === "upload")).toHaveLength(1);
    expect(names().filter((x) => x === "uploadGrant")).toHaveLength(1);
  });

  it("records WebM/Opus within the amount's limit, plays it back, then uploads it as audio/webm", async () => {
    answers.upload = () => ok({ voice_message_url: VOICE_URL }, 201);
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Voice" }));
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
    expect(body()).toMatchObject({ voice_message_url: VOICE_URL, media_url: null, message: null });
  });

  it("keeps the recording's length when the voice tab is left and opened again", async () => {
    await open(upCreator, "60");
    fireEvent.click(screen.getByRole("radio", { name: "Voice" }));
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record a voice message" }));
    });
    await act(async () => {
      vi.advanceTimersByTime(3_000);
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Stop recording" }));
    });
    expect(screen.getByText(/Your recording: 0:03/)).toBeTruthy();
    fireEvent.click(screen.getByRole("radio", { name: "Text" }));
    fireEvent.click(screen.getByRole("radio", { name: "Voice" }));
    expect(screen.getByText(/Your recording: 0:03/)).toBeTruthy();
  });

  it("on a phone, records in a sheet; closing the sheet while recording stops the microphone", async () => {
    vi.stubGlobal("matchMedia", () => ({ matches: true, addEventListener() {}, removeEventListener() {} }));
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Voice" }));
    fireEvent.click(screen.getByRole("button", { name: "Record" }));
    const sheet = await screen.findByRole("dialog", { name: "Record a voice message" });
    await act(async () => {
      fireEvent.click(within(sheet).getByRole("button", { name: "Record a voice message" }));
    });
    expect(recorders[0]!.state).toBe("recording");
    await act(async () => {
      fireEvent.keyDown(sheet, { key: "Escape" });
    });
    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(recorders[0]!.state).toBe("inactive");
    expect(trackStops).toHaveLength(1); // the microphone is released
    expect(screen.getByText("No voice message recorded yet.")).toBeTruthy(); // a cut-off recording is dropped
    expect(screen.getByText(/recording stopped before it was finished/)).toBeTruthy(); // never silently
  });
  it("stops the recording by itself at the amount's limit", async () => {
    await open(upCreator, "60");
    fireEvent.click(screen.getByRole("radio", { name: "Voice" }));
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
    fireEvent.click(screen.getByRole("radio", { name: "Voice" }));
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
    fireEvent.click(screen.getByRole("radio", { name: "Voice" }));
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
      fireEvent.click(screen.getByRole("radio", { name: "Voice" }));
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
      fireEvent.click(screen.getByRole("radio", { name: "Voice" }));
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
    fireEvent.click(screen.getByRole("radio", { name: "Voice" }));
    send();
    expect(await screen.findByText("Record a voice message first.")).toBeTruthy();
    expect(names()).not.toContain("uploadGrant");
    cleanup();
    vi.stubGlobal("MediaRecorder", undefined);
    await open();
    fireEvent.click(screen.getByRole("radio", { name: "Voice" }));
    expect(screen.getByText(/cannot record voice messages/)).toBeTruthy();
  });
});

describe("the draft and the on-stream preview", () => {
  const scene = () =>
    render(
      <CreatorScene
        creator={creator}
        pricing={pricing}
        accent="#000"
        background={null}
        identity={<h1>Tsukii</h1>}
        more={null}
      />,
    );

  it("keeps the message and the AI prompt when the tab changes, so the preview never shows what is not sent", async () => {
    const aiCreator = { ...creator, ai_sfx_enabled: true } as Creator;
    render(
      <DonatePanel creator={aiCreator} pricing={{ ...pricing, min_ai_sfx: 50 } as Pricing} accent="#000" />,
    );
    await vi.waitFor(() =>
      expect((screen.getByRole("button", { name: "Send" }) as HTMLButtonElement).disabled).toBe(false),
    );
    fireEvent.change(screen.getByLabelText("Message (optional)"), { target: { value: "hello there" } });
    fireEvent.click(screen.getByRole("radio", { name: "AI Sound" }));
    fireEvent.change(screen.getByLabelText("Describe the sound"), { target: { value: "a tiny trumpet" } });
    fireEvent.click(screen.getByRole("radio", { name: "Text" }));
    expect((screen.getByLabelText("Message (optional)") as HTMLTextAreaElement).value).toBe("hello there");
    fireEvent.click(screen.getByRole("radio", { name: "AI Sound" }));
    expect((screen.getByLabelText("Describe the sound") as HTMLTextAreaElement).value).toBe("a tiny trumpet");
  });

  it("refuses a message longer than a lowered amount allows, which the browser itself does not flag", async () => {
    const tiered = {
      ...pricing,
      message_char_tiers: [
        { min_amount: 40, max_chars: 10 },
        { min_amount: 100, max_chars: 50 },
      ],
    } as Pricing;
    render(<DonatePanel creator={creator} pricing={tiered} accent="#000" />);
    await vi.waitFor(() =>
      expect((screen.getByRole("button", { name: "Send" }) as HTMLButtonElement).disabled).toBe(false),
    );
    fireEvent.change(screen.getByLabelText("Your name"), { target: { value: "Ravi" } });
    fireEvent.change(screen.getByLabelText("Amount"), { target: { value: "100" } });
    fireEvent.change(screen.getByLabelText("Message (optional)"), {
      target: { value: "a message of 26 characters" },
    });
    fireEvent.change(screen.getByLabelText("Amount"), { target: { value: "40" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(await screen.findByText("Shorten the message to 10 characters for this amount.")).toBeTruthy();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("shows the draft with the minimum as an example until an amount is entered", async () => {
    scene();
    await vi.waitFor(() =>
      expect((screen.getByRole("button", { name: "Send" }) as HTMLButtonElement).disabled).toBe(false),
    );
    expect(screen.getByText(/You sent ₹40/)).toBeTruthy();
    expect(screen.getByText(/The amount is an example until you enter one/)).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Amount"), { target: { value: "120" } });
    expect(screen.getByText(/You sent ₹120/)).toBeTruthy();
    expect(screen.queryByText(/an example/)).toBeNull();
  });

  it("after a Stripe return shows no alert built from the empty draft beside the payment's status", async () => {
    tokenStore.put("hc_2_s", TOKEN);
    vi.stubGlobal("location", {
      search: "?order_id=hc_2_s&payment=stripe",
      assign,
      origin: "https://hyperchat.space",
    });
    answers.status = () => status("delayed", "The payment provider is taking longer than usual.");
    scene();
    expect(await screen.findByText(/taking longer than usual/)).toBeTruthy();
    await vi.waitFor(() => expect(screen.queryByText(/sent ₹/)).toBeNull());
    expect(screen.getByText("On stream: alerts from viewers appear over this scene.")).toBeTruthy();
  });

  it("drops the drafted alert once a payment has started and its status is shown", async () => {
    answers.checkout = () => ok(rzpOrder, 201);
    scene();
    await vi.waitFor(() =>
      expect((screen.getByRole("button", { name: "Send" }) as HTMLButtonElement).disabled).toBe(false),
    );
    fireEvent.change(screen.getByLabelText("Your name"), { target: { value: "Ravi" } });
    fireEvent.change(screen.getByLabelText("Amount"), { target: { value: "100" } });
    expect(screen.getByText(/Ravi sent ₹100/)).toBeTruthy();
    send();
    expect(await screen.findByText(/Checking your payment|Waiting for the payment/)).toBeTruthy();
    await vi.waitFor(() => expect(screen.queryByText(/sent ₹/)).toBeNull());
    expect(screen.getByText("On stream: alerts from viewers appear over this scene.")).toBeTruthy();
  });

  it("without a token on return (being processed) shows no alert either", async () => {
    vi.stubGlobal("location", {
      search: "?order_id=hc_9_x&payment=stripe",
      assign,
      origin: "https://hyperchat.space",
    });
    scene();
    expect(await screen.findByText(/being processed/)).toBeTruthy();
    await vi.waitFor(() => expect(screen.queryByText(/sent ₹/)).toBeNull());
  });

  it("on a phone, shows the on-stream preview in the review sheet, from the same draft", async () => {
    screenSize(true);
    await fill("120", "great stream");
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    const sheet = await screen.findByRole("dialog", { name: "Review your interaction" });
    expect(within(sheet).getByText(/Ravi sent ₹120/)).toBeTruthy();
    expect(within(sheet).getByText(/On stream: your draft/)).toBeTruthy();
  });
});
