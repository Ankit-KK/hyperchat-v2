// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { withStepUp } from "../lib/stepup";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const NOT_TRIED = {
  status: "pending_delivery",
  attempts: 0,
  next_attempt_at: null,
  last_error: null,
  ended_because: null,
  resolved_at: null,
  resolved_by: null,
  resolved_reason: null,
};
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, (...args: unknown[]) => Result>;
vi.mock("../lib/admin", async (original) => ({
  ...(await original<typeof import("../lib/admin")>()),
  ops: Object.fromEntries(
    ["donations", "jobs", "alerts", "emails", "health", "integrity", "captures", "resolve", "audit"].map(
      (name) => [
        name,
        async (...args: unknown[]) => {
          calls.push({ name, args });
          return answers[name]!(...args);
        },
      ],
    ),
  ),
}));
const expected: unknown[] = [];
vi.mock("../lib/stepup", async (original) => ({
  ...(await original<typeof import("../lib/stepup")>()),
  withStepUp: async ({ send, expect, approve }: Parameters<typeof withStepUp>[0]) => {
    expected.push(expect);
    const first = await send(null);
    if (first.ok || first.error.kind !== "http" || !first.error.step_up) return first;
    if (await approve(first.error.step_up)) return send("grant-1");
    return {
      ok: false,
      error: { kind: "http", status: 403, error: "The action was not approved.", code: null },
    };
  },
}));
const { Operations } = await import("./operations");
const { captureApproval, CHECK_BEFORE_REFUND } = await import("../lib/refunds");

const capture = (over: object = {}) => ({
  id: "a1",
  created_at: "2026-12-01T10:00:00Z",
  code: "refund_required",
  payment_id: "pay_ABC123",
  provider: "razorpay",
  order_id: "order_1",
  account: "primary",
  amount_paise: 15000,
  currency: "INR",
  imported_donation_id: null,
  refunded_paise: 0,
  ...over,
});
/** The API's refusal without a grant, naming the case as migration 0134 does. */
const asks = (outcome: object, over: object = {}): Result => ({
  ok: false,
  error: {
    kind: "http",
    status: 403,
    error: "Approve this action with your passkey",
    code: null,
    reason: "step_up_required",
    step_up: {
      action: "payment.capture.resolve",
      target: "payment:pay_ABC123",
      params: {
        account: "primary",
        alert_id: "a1",
        amount_minor: 15000,
        currency: "INR",
        donation_id: null,
        order_id: "order_1",
        provider: "razorpay",
        refunded_minor: 0,
        ...outcome,
        ...over,
      },
    },
  },
});
const emails = (attention = { failed: 0, expired: 0, unknown: 0 }, total = 1) =>
  ok({
    total,
    attention,
    deliveries: [
      {
        id: "e1",
        kind: "creator_activated",
        subject_id: "c1",
        slug: "tsukii",
        status_shown: "active",
        state: "failed",
        tries: 1,
        reason: "http_422",
        as_of: "2026-12-15T10:00:00Z",
        next_try_at: null,
        finished_at: "2026-12-15T10:01:00Z",
      },
    ],
  });
const integrity = (captures = [capture(), capture({ id: "a2", payment_id: "pi_STRIPE1" })]) =>
  ok({
    total: 1,
    attention: 1,
    needs_attention: true,
    items: [
      {
        provider_ref: "disp_1",
        kind: "dispute",
        status: "open",
        streamer_slug: "tsukii",
        amount_paise: 5000,
        currency: "INR",
        attention: true,
        received_at: "2026-12-02T10:00:00Z",
      },
    ],
    accounting: { counts: { held: 1, review_both: 0, imported_with_evidence: 0 } },
    refund_snapshots: {
      counts: {
        missing_refund_evidence: 2,
        pending_refunds: 0,
        snapshot_behind: 1,
        consistent: 5,
        no_snapshot: 0,
      },
    },
    captured_without_donation: captures,
  });
const names = () => calls.map((c) => c.name);
const recheck = vi.fn();
const ctx = { admin: "u1", enforcement: "active", recheck };

beforeEach(() => {
  calls.length = 0;
  sessionStorage.clear();
  localStorage.clear();
  answers = {
    donations: () =>
      ok({
        donations: [
          {
            donation_id: "d1",
            streamer_slug: "tsukii",
            donor_name: "Asha",
            amount: 150,
            currency: "INR",
            amount_inr: 150,
            net_inr: 150,
            message: "hello",
            message_visible: true,
            has_voice: false,
            has_hypersound: false,
            has_media: true,
            ai_kind: null,
            moderation_status: "approved",
            reversal_flag: null,
            created_at: "2026-12-01T10:00:00Z",
          },
        ],
        next_cursor: "cur2",
        has_more: true,
      }),
    jobs: () =>
      ok({
        jobs: [
          {
            id: "j1",
            kind: "donation_audio",
            status: "failed",
            attempts: 3,
            max_attempts: 3,
            last_error: "tts_failed",
            created_at: "2026-12-01T10:00:00Z",
            completed_at: null,
          },
        ],
      }),
    alerts: () =>
      ok({
        alerts: [
          {
            id: "x1",
            source: "worker",
            severity: "error",
            code: "job_failed",
            kind: "job_failed",
            created_at: "2026-12-01T10:00:00Z",
            notified_at: null,
            delivery: NOT_TRIED,
          },
        ],
      }),
    emails: () => emails(),
    health: () =>
      ok({
        account: "primary",
        configured: true,
        mode: "test",
        status: "ok",
        checked_at: "2026-12-08T10:00:00Z",
      }),
    integrity: () => integrity(),
    resolve: (_id, _body, grant) =>
      grant
        ? ok({
            payment_id: "pay_ABC123",
            reason: "refunded",
            refund_id: "rfnd_XYZ",
            resolved_at: "2026-12-08T10:00:00Z",
          })
        : asks({ resolution: "refunded", refund_id: "rfnd_XYZ" }),
  };
});
afterEach(cleanup);

describe("operations", () => {
  it("lists paid donations read only, pages by cursor, and never loads a stored picture address", async () => {
    render(<Operations ctx={ctx} />);
    expect(await screen.findByText("Asha")).toBeTruthy();
    expect(screen.getByText(/· picture/)).toBeTruthy();
    expect(document.querySelector("img")).toBeNull();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Older" }));
    });
    expect(calls.filter((c) => c.name === "donations").map((c) => c.args)).toEqual([
      ["", null],
      ["", "cur2"],
    ]);
    expect(sessionStorage.length + localStorage.length).toBe(0);
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("shows jobs and alerts read only, with their filters", async () => {
    render(<Operations ctx={ctx} />);
    fireEvent.click(screen.getByRole("button", { name: "Jobs" }));
    expect(await screen.findByText(/donation_audio · failed · attempt 3 of 3/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Alerts" }));
    expect(await screen.findByText(/job_failed · job_failed/)).toBeTruthy();
    expect(calls.find((c) => c.name === "jobs")!.args).toEqual(["failed", "", 0]);
  });

  it("says how many emails did not arrive, and lists them by state without a way to send again", async () => {
    answers.emails = () => emails({ failed: 1, expired: 2, unknown: 3 }, 51);
    render(<Operations ctx={ctx} />);
    expect(await screen.findByText(/1 not accepted, 2 expired, 3 maybe delivered/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Emails" }));
    const list = within(await screen.findByRole("region", { name: "Emails" }));
    expect(await list.findByText(/tsukii · Not accepted · 1 try · http 422/)).toBeTruthy();
    expect(list.getAllByRole("button").map((b) => b.textContent)).toEqual(["Previous", "Next"]);
    await act(async () => {
      fireEvent.click(list.getByRole("button", { name: "Next" }));
    });
    await act(async () => {
      fireEvent.change(list.getByLabelText("State"), { target: { value: "unknown" } });
    });
    expect(calls.filter((c) => c.name === "emails").map((c) => c.args)).toEqual([
      ["", 0],
      ["failed", 0],
      ["failed", 50],
      ["unknown", 0],
    ]);
  });

  it("says nothing about emails while none needs a look", async () => {
    render(<Operations ctx={ctx} />);
    await screen.findByText("Asha");
    expect(screen.queryByText(/Emails that need a look/)).toBeNull();
  });

  it("pages jobs and alerts past 50, asking for the second page with offset 50", async () => {
    const job = (n: number) => ({
      id: `j${n}`,
      kind: "donation_audio",
      status: "failed",
      attempts: 1,
      max_attempts: 3,
      last_error: `err_${n}`,
      created_at: "2026-12-01T10:00:00Z",
      completed_at: null,
    });
    const alert = (n: number) => ({
      id: `x${n}`,
      source: "worker",
      severity: "error",
      code: `code_${n}`,
      kind: "job_failed",
      created_at: "2026-12-01T10:00:00Z",
      notified_at: null,
      delivery: NOT_TRIED,
    });
    const pages =
      <T,>(make: (n: number) => T) =>
      (offset: unknown) =>
        Array.from({ length: offset === 0 ? 50 : 1 }, (_, n) => make(Number(offset) + n + 1));
    answers.jobs = (_s, _k, offset) => ok({ jobs: pages(job)(offset) });
    answers.alerts = (_k, offset) => ok({ alerts: pages(alert)(offset) });
    render(<Operations ctx={ctx} />);
    for (const [tab, name, last] of [
      ["Jobs", "jobs", /err_51/],
      ["Alerts", "alerts", /code_51/],
    ] as const) {
      fireEvent.click(screen.getByRole("button", { name: tab }));
      expect(await screen.findByText("1-50")).toBeTruthy();
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Next" }));
      });
      expect(await screen.findByText("51-51")).toBeTruthy();
      expect(screen.getByText(last)).toBeTruthy();
      expect(calls.filter((c) => c.name === name).map((c) => c.args.at(-1))).toEqual([0, 50]);
      expect((screen.getByRole("button", { name: "Next" }) as HTMLButtonElement).disabled).toBe(true);
    }
  });

  it("asks Razorpay for the account's health only on request", async () => {
    render(<Operations ctx={ctx} />);
    fireEvent.click(screen.getByRole("button", { name: "Payments" }));
    await screen.findByText(/Integrity: 1 dispute or refund record/);
    expect(names()).not.toContain("health");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Check the payment account" }));
    });
    expect(screen.getByText(/primary: configured · test mode · ok/)).toBeTruthy();
  });

  it("records a hand-made refund only with the passkey's grant, in draft too, then reads again", async () => {
    render(<Operations ctx={ctx} />);
    fireEvent.click(screen.getByRole("button", { name: "Payments" }));
    await screen.findByText(/Captured without a donation \(2\)/);
    expect(screen.getByText(CHECK_BEFORE_REFUND)).toBeTruthy();
    expect(screen.getByText("A Stripe payment cannot be recorded here.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /confirm.*refund/i })).toBeNull(); // B5: no refund-queue list route
    const row = within(screen.getByText("pay_ABC123").closest("li")!);
    expect(row.getByRole("button", { name: "Record…" }).matches(":disabled")).toBe(true); // a refund id is required
    fireEvent.change(row.getByLabelText("Razorpay refund id (rfnd_…)"), { target: { value: "rfnd_XYZ" } });
    await act(async () => {
      fireEvent.submit(row.getByRole("button", { name: "Record…" }).closest("form")!);
    });
    const panel = within(screen.getByRole("region", { name: "Approve with your passkey" }));
    expect(
      panel.getByText(
        /payment pay_ABC123 \(150\.00 INR, razorpay account primary, order order_1; signed refunds so far: none recorded\) was refunded by hand in the Razorpay dashboard \(refund rfnd_XYZ\). It then leaves this list. This only records it: it never refunds anything and moves no money/,
      ),
    ).toBeTruthy();
    expect(expected).toContainEqual({
      action: "payment.capture.resolve",
      target: "payment:pay_ABC123",
      params: {
        account: "primary",
        alert_id: "a1",
        amount_minor: 15000,
        currency: "INR",
        donation_id: null,
        order_id: "order_1",
        provider: "razorpay",
        refunded_minor: 0,
        resolution: "refunded",
        refund_id: "rfnd_XYZ",
      },
    });
    const body = { reason: "refunded", refund_id: "rfnd_XYZ" };
    const sent = () => calls.filter((c) => c.name === "resolve").map((c) => c.args);
    expect(sent()).toEqual([["pay_ABC123", body, null]]); // refused by the API: nothing is recorded yet
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Approve with passkey" }));
    });
    expect(sent()).toEqual([
      ["pay_ABC123", body, null],
      ["pay_ABC123", body, "grant-1"],
    ]);
    expect(names().filter((n) => n === "integrity")).toHaveLength(2);
  });

  it("with no clear answer reads again and never records twice", async () => {
    answers.resolve = (_id, _body, grant) =>
      grant
        ? { ok: false, error: { kind: "timeout", error: "No answer" } }
        : asks({ resolution: "duplicate", refund_id: null });
    render(<Operations ctx={ctx} />);
    fireEvent.click(screen.getByRole("button", { name: "Payments" }));
    await screen.findByText(/Captured without a donation/);
    const row = within(screen.getByText("pay_ABC123").closest("li")!);
    fireEvent.change(row.getByLabelText("What happened"), { target: { value: "duplicate" } });
    await act(async () => {
      fireEvent.submit(row.getByRole("button", { name: "Record…" }).closest("form")!);
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Approve with passkey" }));
    });
    expect(screen.getByText(/It may have gone through/)).toBeTruthy();
    expect(calls.filter((c) => c.name === "resolve").map((c) => c.args)).toEqual([
      ["pay_ABC123", { reason: "duplicate" }, null],
      ["pay_ABC123", { reason: "duplicate" }, "grant-1"],
    ]);
  });

  it("says in the approval that an amount is not known, and never shows it as 0", async () => {
    answers.integrity = () => integrity([capture({ amount_paise: null, currency: null })]);
    answers.resolve = () =>
      asks({ resolution: "not_charged", refund_id: null }, { amount_minor: null, currency: null });
    render(<Operations ctx={ctx} />);
    fireEvent.click(screen.getByRole("button", { name: "Payments" }));
    const row = within((await screen.findByText("pay_ABC123")).closest("li")!);
    expect(row.getByText(/amount not known/)).toBeTruthy();
    expect(
      row.getByText(
        "razorpay account primary · order order_1 · donation none recorded · signed refunds so far: none recorded",
      ),
    ).toBeTruthy();
    fireEvent.change(row.getByLabelText("What happened"), { target: { value: "not_charged" } });
    await act(async () => {
      fireEvent.submit(row.getByRole("button", { name: "Record…" }).closest("form")!);
    });
    const text = screen.getByText(/Record that the payment pay_ABC123/).textContent!;
    expect(text).toContain("(amount not known, razorpay account primary, order order_1;");
    expect(text).toContain("was never charged, with no refund id");
    expect(text).not.toMatch(/\b0(\.00)?\b|null|NaN/);
  });

  it("knows the values it shows under the API's names, so the two can be compared", () => {
    const shown = captureApproval(capture() as Parameters<typeof captureApproval>[0], {
      reason: "duplicate",
    });
    const named = asks({ resolution: "duplicate", refund_id: null }) as unknown as {
      error: { step_up: { params: object } };
    };
    expect(named.error.step_up.params).toEqual(shown); // every value, none left out
  });

  it("says a failed read could not be loaded and retries on request", async () => {
    answers.donations = () => ({ ok: false, error: { kind: "network", error: "x" } });
    render(<Operations ctx={ctx} />);
    expect(await screen.findByText("Could not be loaded. Try again.")).toBeTruthy();
    answers.donations = () => ok({ donations: [], next_cursor: null, has_more: false });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    });
    expect(await screen.findByText("No paid donations here.")).toBeTruthy();
  });
});

describe("operations review fixes", () => {
  it("shows stored donor text decoded, as text only", async () => {
    answers.donations = () =>
      ok({
        donations: [
          {
            donation_id: "d9",
            streamer_slug: "tsukii",
            donor_name: "Asha &amp; Co",
            amount: 50,
            currency: "INR",
            amount_inr: 50,
            net_inr: 50,
            message: "I &lt;3 this &#x27;show&#x27; &amp;lt;b&amp;gt;",
            message_visible: true,
            has_voice: false,
            has_hypersound: false,
            has_media: false,
            ai_kind: null,
            moderation_status: "approved",
            reversal_flag: null,
            created_at: "2026-12-01T10:00:00Z",
          },
        ],
        next_cursor: null,
        has_more: false,
      });
    render(<Operations ctx={ctx} />);
    expect(await screen.findByText("Asha & Co")).toBeTruthy();
    expect(screen.getByText(/50 INR \(₹50 after refunds\)/)).toBeTruthy(); // not "net": it is not the creator's credit
    expect(screen.getByText(/"I <3 this 'show' &lt;b&gt;"/)).toBeTruthy(); // &amp; last: never turned into markup
    expect(document.querySelector("b")).toBeNull();
  });

  it("names the attachment from an API before has_* too, and says when it cannot tell", async () => {
    const row = (donation_id: string, donor_name: string, over: object) => ({
      donation_id,
      streamer_slug: "tsukii",
      donor_name,
      amount: 50,
      currency: "INR",
      amount_inr: 50,
      net_inr: 50,
      message: null,
      message_visible: true,
      ai_kind: null,
      moderation_status: "approved",
      reversal_flag: null,
      created_at: "2026-12-01T10:00:00Z",
      ...over,
    });
    answers.donations = () =>
      ok({
        donations: [
          row("d1", "Old", { voice_message_url: "https://b/v.webm", hypersound_url: null, media_url: null }),
          row("d2", "Neither", {}),
        ],
        next_cursor: null,
        has_more: false,
      });
    render(<Operations ctx={ctx} />);
    await screen.findByText("Old");
    expect(screen.getAllByText(/· voice message/)).toHaveLength(1);
    expect(screen.getAllByText(/attachments unknown: reload the page/)).toHaveLength(1);
  });

  it("shows the refunds Razorpay reports that HyperChat has not recorded", async () => {
    render(<Operations ctx={ctx} />);
    fireEvent.click(screen.getByRole("button", { name: "Payments" }));
    const missing = await screen.findByText("2 not recorded by HyperChat");
    expect(missing.className).toContain("font-semibold");
    expect(screen.getByText(/1 snapshot\(s\) behind · 5 consistent/)).toBeTruthy();
  });

  it("shows an alert's ids as text, without the delivery bookkeeping", async () => {
    answers.alerts = () =>
      ok({
        alerts: [
          {
            id: "x2",
            source: "payments",
            severity: "warning",
            code: "hold",
            kind: "payment_on_hold",
            context: {
              streamer_id: "c1",
              donation_id: "d1",
              delivery_attempts: 2,
              delivery_error: "timeout",
            },
            created_at: "2026-12-01T10:00:00Z",
            notified_at: null,
            delivery: NOT_TRIED,
          },
        ],
      });
    render(<Operations ctx={ctx} />);
    fireEvent.click(screen.getByRole("button", { name: "Alerts" }));
    expect(await screen.findByText("streamer id: c1 · donation id: d1")).toBeTruthy();
    expect(screen.queryByText(/delivery/)).toBeNull();
  });

  it.each([
    [{ status: "pending_delivery" }, /^Discord: waiting to be sent$/],
    [
      // past the old limit of 5 tries: still a retry, never "stopped"
      {
        status: "scheduled_retry",
        attempts: 9,
        last_error: "discord_not_found",
        next_attempt_at: "2026-12-03T10:15:00Z",
      },
      /^Discord: not delivered yet \(discord_not_found\), next try .*2026/,
    ],
    [{ status: "delivered", attempts: 1 }, /^Discord: delivered$/],
    [
      { status: "manual_resolution_required", ended_because: "needs_manual_resolution" },
      /manual resolution required \(it failed for 7 days\)$/,
    ],
    [
      { status: "manual_resolution_required", attempts: 5, ended_because: "given_up_before_upgrade" },
      /manual resolution required \(sending had stopped before the upgrade\)$/,
    ],
    [
      {
        status: "manually_resolved",
        resolved_by: "ops.owner",
        resolved_at: "2026-12-12T10:00:00Z",
        resolved_reason: "refund made by hand, case 12",
      },
      /resolved by ops\.owner on .*2026.*: refund made by hand, case 12$/,
    ],
  ])("shows the backend's delivery status %o", async (d, text) => {
    answers.alerts = () =>
      ok({
        alerts: [
          {
            id: "x3",
            source: "payments",
            severity: "critical",
            code: "refund_required",
            kind: "captured_without_donation",
            context: { payment_id: "pay_1", delivery_attempts: 5 },
            created_at: "2026-12-03T10:00:00Z",
            notified_at: null,
            delivery: { ...NOT_TRIED, ...d },
          },
        ],
      });
    render(<Operations ctx={ctx} />);
    fireEvent.click(screen.getByRole("button", { name: "Alerts" }));
    expect(await screen.findByText(text)).toBeTruthy();
    expect(screen.queryByText(/stopped \(|not delivered yet/) !== null).toBe(d.status === "scheduled_retry");
  });

  it("records a duplicate only as a duplicate with no refund id, leaving the list", async () => {
    answers.resolve = () => asks({ resolution: "duplicate", refund_id: null });
    render(<Operations ctx={ctx} />);
    fireEvent.click(screen.getByRole("button", { name: "Payments" }));
    await screen.findByText(/Captured without a donation/);
    const row = within(screen.getByText("pay_ABC123").closest("li")!);
    fireEvent.change(row.getByLabelText("What happened"), { target: { value: "duplicate" } });
    await act(async () => {
      fireEvent.submit(row.getByRole("button", { name: "Record…" }).closest("form")!);
    });
    expect(
      screen.getByText(
        /Record the payment pay_ABC123 \(150\.00 INR, .*\) as a duplicate, with no refund id. It then leaves this list/,
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/needs no refund/)).toBeNull();
  });

  it.each([
    ["passkey", "proved by passkey"],
    ["session", "named by the server, no passkey"],
    [null, "no proof recorded"],
  ])("says in the audit log how the account was established: %s", async (proof, text) => {
    const event = {
      created_at: "2026-12-01T10:00:00Z",
      area: "creators",
      action: "suspend",
      actor_type: "account",
      actor_id: "admin-1",
      subject_type: "creator",
      subject_id: "c1",
      from_status: "active",
      to_status: "suspended",
      has_note: false,
      proof,
    };
    answers.audit = () => ok({ events: [event], total: 1, accounts_since: "2026-12-15T10:00:00Z" });
    render(<Operations ctx={ctx} />);
    fireEvent.click(screen.getByRole("button", { name: "Audit log" }));
    expect(await screen.findByText(`creator c1 · by account admin-1 · ${text}`)).toBeTruthy();
  });

  it("shows the audit log by area, subject and date, pages it, and says who without naming anyone", async () => {
    const event = {
      created_at: "2026-12-01T10:00:00Z",
      area: "creators",
      action: "suspend",
      actor_type: "account",
      actor_id: "admin-1",
      subject_type: "creator",
      subject_id: "c1",
      from_status: "active",
      to_status: "suspended",
      has_note: true,
      proof: "session",
    };
    const unknown = {
      ...event,
      action: "kyc_refreshed",
      actor_type: "unknown",
      actor_id: null,
      has_note: false,
    };
    answers.audit = () => ok({ events: [event, unknown], total: 51, accounts_since: "2026-12-15T10:00:00Z" });
    render(<Operations ctx={ctx} />);
    fireEvent.click(screen.getByRole("button", { name: "Audit log" }));
    expect(
      await screen.findByText(
        "creator c1 · by account admin-1 · named by the server, no passkey · has a note",
      ),
    ).toBeTruthy();
    expect(screen.getAllByText(/active → suspended/)).toHaveLength(2);
    expect(screen.getByText("creator c1 · by not recorded")).toBeTruthy();
    expect(screen.getByText(/Account changes are recorded since .*2026/)).toBeTruthy();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Next" }));
    });
    fireEvent.change(screen.getByLabelText("Area"), { target: { value: "creators" } });
    fireEvent.change(screen.getByLabelText(/^ID of the creator/), { target: { value: " c1 " } });
    fireEvent.change(screen.getByLabelText("From (UTC)"), { target: { value: "2026-11-01" } });
    expect(calls.filter((c) => c.name === "audit")).toHaveLength(2); // typing asks nothing
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Show" }));
    });
    const none = { area: "", subject: "", from: "", to: "" };
    expect(calls.filter((c) => c.name === "audit").map((c) => c.args)).toEqual([
      [none, 0],
      [none, 50],
      [{ area: "creators", subject: "c1", from: "2026-11-01", to: "" }, 0],
    ]);
  });
});
