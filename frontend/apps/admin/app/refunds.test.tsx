// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/** The refund queue with only the network mocked: the real admin client, guard and approval panel run. */
type Answer = { status: number; body: unknown };
const requests: { method: string; path: string; body: unknown }[] = [];
let routes: Record<string, () => Answer>;
const answer = (body: unknown, status = 200): Answer => ({ status, body });
vi.stubGlobal("fetch", async (input: string | URL, init?: RequestInit) => {
  const url = new URL(String(input));
  const method = init?.method ?? "GET";
  requests.push({
    method,
    path: url.pathname + url.search,
    body: init?.body ? JSON.parse(String(init.body)) : undefined,
  });
  const route = routes[`${method} ${url.pathname}`];
  const { status, body } = route ? route() : answer({ error: "no route" }, 404);
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
});
const { Operations } = await import("./operations");

const draft = { admin: "u1", enforcement: "draft", recheck: vi.fn() };
const row = (over: object = {}) => ({
  alert_id: "a1",
  alerted_at: "2026-12-05T10:00:00Z",
  provider: "razorpay",
  payment_id: "pay_ABC123",
  order_id: "order_1",
  donation_id: "d1",
  captured_paise: 50000,
  currency: "INR",
  state: "queued",
  refunded_paise: null,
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
const posts = () => requests.filter((r) => r.method === "POST");

beforeEach(() => {
  requests.length = 0;
  routes = {
    "GET /api/v1/admin/email-deliveries": () =>
      answer({ total: 0, attention: { failed: 0, expired: 0, unknown: 0 }, deliveries: [] }),
    "GET /api/v1/admin/payments/refund-queue": list([row()]),
    "POST /api/v1/admin/payments/refund-queue/pay_ABC123/confirm": () =>
      answer({
        payment_id: "pay_ABC123",
        state: "operator_confirmed",
        confirmation_id: "c1",
        confirmed_at: "2026-12-09T10:00:00Z",
        confirmed_by: "u1",
        reference: "rfnd_XYZ",
      }),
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
  act(async () => void fireEvent.click(screen.getByRole("button", { name: "Confirm and send" })));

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
    expect(screen.getByText(/amount not recorded/)).toBeTruthy();
    expect(screen.queryByText(/Refunded so far/)).toBeNull();
    expect(screen.queryByText(/NaN|null|undefined/)).toBeNull();
  });

  it("records a refund only after a confirmation, with the exact body, and says it is not yet refunded", async () => {
    await open();
    type("Reason (required)", " Duplicate of order_1, refunded in the dashboard ");
    type("Refund reference (rfnd_… or re_…)", " rfnd_XYZ ");
    await record();
    expect(
      screen.getByText(/The payment then reads "confirmed", not "refunded".*never refunds anything/),
    ).toBeTruthy();
    expect(posts()).toEqual([]);
    await confirm();
    expect(posts()).toEqual([
      {
        method: "POST",
        path: "/api/v1/admin/payments/refund-queue/pay_ABC123/confirm",
        body: { reason: "Duplicate of order_1, refunded in the dashboard", reference: "rfnd_XYZ" },
      },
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

  it("asks for a reason and a reference before sending anything", async () => {
    await open();
    await record();
    expect(screen.getByRole("alert").textContent).toBe("Give the reason (up to 500 characters).");
    type("Reason (required)", "Duplicate");
    await record();
    expect(screen.getByRole("alert").textContent).toBe(
      "Enter the provider's refund reference (up to 120 characters).",
    );
    expect(posts()).toEqual([]);
  });

  it.each([
    [409, "not_queued", "This payment is already confirmed, resolved or refunded"],
    [400, "bad_reference", "The refund reference does not fit this payment's provider"],
    [404, "not_found", "No refund is queued for this payment"],
  ])("shows the API's %s %s refusal in its own words", async (status, code, text) => {
    routes["POST /api/v1/admin/payments/refund-queue/pay_ABC123/confirm"] = () =>
      answer({ error: text, code }, status);
    await open();
    type("Reason (required)", "Duplicate");
    type("Refund reference (rfnd_… or re_…)", "rfnd_XYZ");
    await record();
    await confirm();
    expect(await screen.findByText(text)).toBeTruthy();
    expect(screen.queryByText(/Recorded for/)).toBeNull();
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
