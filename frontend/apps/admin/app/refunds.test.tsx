// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { withStepUp } from "../lib/stepup";

/** The refund queue with only the network mocked: the real admin client, guard and approval panel run. */
type Answer = { status: number; body: unknown };
const requests: { method: string; path: string; body: unknown; grant: string | null }[] = [];
let routes: Record<string, (grant: string | null) => Answer>;
const answer = (body: unknown, status = 200): Answer => ({ status, body });
vi.stubGlobal("fetch", async (input: string | URL, init?: RequestInit) => {
  const url = new URL(String(input));
  const method = init?.method ?? "GET";
  const grant = new Headers(init?.headers).get("x-step-up-grant");
  requests.push({
    grant,
    method,
    path: url.pathname + url.search,
    body: init?.body ? JSON.parse(String(init.body)) : undefined,
  });
  const route = routes[`${method} ${url.pathname}`];
  const { status, body } = route ? route(grant) : answer({ error: "no route" }, 404);
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
});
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
const { CHECK_BEFORE_REFUND, refundApproval } = await import("../lib/refunds");

const draft = { admin: "u1", enforcement: "draft", recheck: vi.fn() };
const row = (over: object = {}) => ({
  alert_id: "a1",
  alerted_at: "2026-12-05T10:00:00Z",
  provider: "razorpay",
  account: "primary",
  payment_id: "pay_ABC123",
  order_id: "order_1",
  donation_id: "d1",
  captured_paise: 50000,
  currency: "INR",
  state: "queued",
  refunded_paise: 0,
  evidence_overdue: false,
  operator_confirmed_at: null,
  operator_confirmed_by: null,
  refund_reference: null,
  operator_reason: null,
  resolved_at: null,
  resolved_reason: null,
  resolved_by: null,
  resolved_refund_id: null,
  ...over,
});
const list = (rows: object[]) => () => answer({ state: "open", limit: 50, offset: 0, refunds: rows });
const CONFIRM = "POST /api/v1/admin/payments/refund-queue/pay_ABC123/confirm";
/** The API's case for the row above, as migration 0134 names it. */
const params = (over: object = {}) => ({
  account: "primary",
  alert_id: "a1",
  amount_minor: 50000,
  currency: "INR",
  donation_id: "d1",
  order_id: "order_1",
  provider: "razorpay",
  refunded_minor: 0,
  reason: "Duplicate",
  reference: "rfnd_XYZ",
  ...over,
});
const asks = (values: object) =>
  answer(
    {
      error: "Approve this action with your passkey",
      code: "step_up_required",
      reason: "step_up_required",
      step_up: { action: "payment.refund.confirm", target: "payment:pay_ABC123", params: values },
    },
    403,
  );
const posts = () => requests.filter((r) => r.method === "POST");

beforeEach(() => {
  requests.length = 0;
  expected.length = 0;
  routes = {
    "GET /api/v1/admin/email-deliveries": () =>
      answer({ total: 0, attention: { failed: 0, expired: 0, unknown: 0 }, deliveries: [] }),
    "GET /api/v1/admin/payments/refund-queue": list([row()]),
    [CONFIRM]: (grant) =>
      grant
        ? answer({
            payment_id: "pay_ABC123",
            state: "operator_confirmed",
            confirmation_id: "c1",
            confirmed_at: "2026-12-09T10:00:00Z",
            confirmed_by: "u1",
            reference: "rfnd_XYZ",
          })
        : asks(params()),
  };
});
afterEach(cleanup);

async function open() {
  render(<Operations ctx={draft} />);
  fireEvent.click(screen.getByRole("button", { name: "Refunds" }));
  return screen.findByText(/pay_ABC123/);
}
const type = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
const record = () =>
  act(async () => void fireEvent.click(screen.getByRole("button", { name: "Record the refund…" })));
const confirm = () =>
  act(async () => void fireEvent.click(screen.getByRole("button", { name: "Approve with passkey" })));

describe("refund queue", () => {
  it("lists the open queue, oldest first as the API sends it, and says it never refunds", async () => {
    routes["GET /api/v1/admin/payments/refund-queue"] = list([
      row(),
      row({
        alert_id: "a2",
        payment_id: "pay_DEF456",
        state: "operator_confirmed",
        operator_confirmed_at: "2026-11-20T10:00:00Z",
        operator_confirmed_by: "u1",
        refund_reference: "rfnd_OLD",
        operator_reason: "refunded in the dashboard",
        evidence_overdue: true,
      }),
      row({ alert_id: "a3", payment_id: "pay_GHI789", state: "refund_partial", refunded_paise: 20000 }),
    ]);
    await open();
    expect(requests.map((q) => q.path)).toContain(
      "/api/v1/admin/payments/refund-queue?state=open&limit=50&offset=0",
    );
    expect(screen.getByText(/Recording never refunds anything and moves no money/)).toBeTruthy();
    expect(screen.getByText(CHECK_BEFORE_REFUND)).toBeTruthy();
    expect(screen.getByText(/queued: no refund recorded yet/)).toBeTruthy();
    expect(
      screen.getByText(/Confirmed more than 7 days ago and still no signed refund evidence/),
    ).toBeTruthy();
    expect(screen.getByText(/reference rfnd_OLD · refunded in the dashboard/)).toBeTruthy();
    expect(screen.getByText("Refunded so far: 200.00 INR of 500.00 INR")).toBeTruthy();
    expect(screen.getAllByRole("button", { name: "Record the refund…" })).toHaveLength(1); // only the queued one
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("words the overdue notice by what happened: a refund resolved by hand was never confirmed here", async () => {
    routes["GET /api/v1/admin/payments/refund-queue"] = list([
      row({
        state: "resolved",
        resolved_at: "2026-11-20T10:00:00Z",
        resolved_reason: "refunded",
        resolved_refund_id: "rfnd_HAND",
        evidence_overdue: true,
      }),
    ]);
    await open();
    expect(
      screen.getByText(/Recorded as refunded more than 7 days ago and still no signed refund evidence/),
    ).toBeTruthy();
    expect(screen.queryByText(/Confirmed more than 7 days ago/)).toBeNull();
  });

  it("shows a row whose alert carries no amount or currency, without a wrong figure", async () => {
    routes["GET /api/v1/admin/payments/refund-queue"] = list([
      row({ captured_paise: null, currency: null, refunded_paise: 1000 }),
    ]);
    await open();
    expect(screen.getByText(/amount not known/)).toBeTruthy();
    expect(screen.queryByText(/Refunded so far/)).toBeNull();
    expect(screen.queryByText(/NaN|null|undefined/)).toBeNull();
  });

  it("records a refund only with the passkey's grant, in draft too, and says it is not yet refunded", async () => {
    routes[CONFIRM] = (grant) =>
      grant
        ? answer({ payment_id: "pay_ABC123", state: "operator_confirmed" })
        : asks(params({ reason: "Duplicate of order_1, refunded in the dashboard" }));
    await open();
    type("Reason (required)", " Duplicate of order_1, refunded in the dashboard ");
    type("Refund reference (rfnd_… or re_…)", " rfnd_XYZ ");
    await record();
    expect(
      screen.getByText(/The payment then reads "confirmed", not "refunded".*never refunds anything/),
    ).toBeTruthy();
    // everything the approval covers is on the screen, from the API's own values
    expect(
      screen.getByText(
        /duplicate payment pay_ABC123 \(500\.00 INR, razorpay account primary, order order_1; signed refunds so far: none recorded\) was made in the provider's dashboard, reference rfnd_XYZ: "Duplicate of order_1/,
      ),
    ).toBeTruthy();
    expect(expected).toEqual([
      {
        action: "payment.refund.confirm",
        target: "payment:pay_ABC123",
        params: params({ reason: "Duplicate of order_1, refunded in the dashboard" }),
      },
    ]);
    const sent = {
      method: "POST",
      path: "/api/v1/admin/payments/refund-queue/pay_ABC123/confirm",
      body: { reason: "Duplicate of order_1, refunded in the dashboard", reference: "rfnd_XYZ" },
    };
    expect(posts()).toEqual([{ ...sent, grant: null }]); // refused by the API: nothing is recorded yet
    await confirm();
    expect(posts()).toEqual([
      { ...sent, grant: null },
      { ...sent, grant: "grant-1" },
    ]);
    expect(
      await screen.findByText(
        /Recorded for pay_ABC123: confirmed, waiting for the provider's signed evidence/,
      ),
    ).toBeTruthy();
    await waitFor(() =>
      expect(requests.filter((r) => r.path.startsWith("/api/v1/admin/payments/refund-queue?"))).toHaveLength(
        2,
      ),
    );
  });

  it("sends nothing more when the approval is cancelled", async () => {
    await open();
    type("Reason (required)", "Duplicate");
    type("Refund reference (rfnd_… or re_…)", "rfnd_XYZ");
    await record();
    await act(async () => void fireEvent.click(screen.getByRole("button", { name: "Cancel" })));
    expect(posts().map((r) => r.grant)).toEqual([null]);
    expect(await screen.findByText("The action was not approved.")).toBeTruthy();
  });

  it("says in the approval what is not known, and never shows it as 0", async () => {
    routes[CONFIRM] = () =>
      asks(params({ amount_minor: null, currency: null, account: null, order_id: null, provider: "stripe" }));
    await open();
    type("Reason (required)", "Duplicate");
    type("Refund reference (rfnd_… or re_…)", "re_XYZ");
    await record();
    const text = screen.getByText(/duplicate payment pay_ABC123/).textContent!;
    expect(text).toContain("(amount not known, stripe account not known, order not known;");
    expect(text).toContain("asked of the partner");
    expect(text).not.toMatch(/\b0(\.00)?\b|null|NaN/);
  });

  it("knows the values it shows under the API's names, so the two can be compared", async () => {
    const shown = refundApproval(row() as Parameters<typeof refundApproval>[0], {
      reason: "Duplicate",
      reference: "rfnd_XYZ",
    });
    expect(shown).toEqual(params());
  });

  it("sends the grant of a captured payment's resolution in the header", async () => {
    const { ops } = await import("../lib/admin");
    await ops.resolve("pay_ABC123", { reason: "duplicate" }, "grant-2");
    expect(posts()).toEqual([
      {
        method: "POST",
        path: "/api/v1/admin/payments/captured-without-donation/pay_ABC123/resolve",
        body: { reason: "duplicate" },
        grant: "grant-2",
      },
    ]);
  });

  it("asks for a reason and a reference before sending anything", async () => {
    await open();
    await record();
    expect(screen.getByRole("alert").textContent).toBe("Give the reason (up to 500 characters).");
    type("Reason (required)", "Duplicate");
    await record();
    expect(screen.getByRole("alert").textContent).toBe(
      "Enter the provider's refund reference (up to 120 characters).",
    );
    type("Reason (required)", "Dup\tlicate");
    await record();
    expect(screen.getByRole("alert").textContent).toBe("Write the reason as one line of plain text.");
    expect(posts()).toEqual([]);
  });

  it.each([
    [409, "not_queued", "This payment is already confirmed, resolved or refunded"],
    [400, "bad_reference", "The refund reference does not fit this payment's provider"],
    [404, "not_found", "No refund is queued for this payment"],
    [403, "step_up_refused", "The approval was not accepted. Approve the action again."],
  ])("shows the API's %s %s refusal in its own words", async (status, code, text) => {
    routes[CONFIRM] = (grant) => (grant ? answer({ error: text, code }, status) : asks(params()));
    await open();
    type("Reason (required)", "Duplicate");
    type("Refund reference (rfnd_… or re_…)", "rfnd_XYZ");
    await record();
    await confirm();
    expect(await screen.findByText(text)).toBeTruthy();
    expect(screen.queryByText(/Recorded for/)).toBeNull();
    await waitFor(() => expect(requests.filter((r) => r.path.includes("refund-queue?"))).toHaveLength(2)); // read again
  });

  it("reads another state, from the first page, and offers no recording for settled refunds", async () => {
    routes["GET /api/v1/admin/payments/refund-queue"] = list([
      row({ state: "refunded", refunded_paise: 50000 }),
    ]);
    await open();
    fireEvent.change(screen.getByLabelText("Show"), { target: { value: "refunded" } });
    await waitFor(() =>
      expect(
        requests.some(
          (r) => r.path === "/api/v1/admin/payments/refund-queue?state=refunded&limit=50&offset=0",
        ),
      ).toBe(true),
    );
    expect(screen.queryByRole("button", { name: "Record the refund…" })).toBeNull();
  });

  it("says when nothing is waiting", async () => {
    routes["GET /api/v1/admin/payments/refund-queue"] = list([]);
    render(<Operations ctx={draft} />);
    fireEvent.click(screen.getByRole("button", { name: "Refunds" }));
    expect(await screen.findByText("No refunds here.")).toBeTruthy();
  });
});
