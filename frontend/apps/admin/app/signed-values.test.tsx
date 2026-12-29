// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { b64url, canonicalJson, challengeOf, sha256Hex } from "../lib/canonical";
import type { Expected } from "../lib/stepup";

/**
 * Confirming a refund and resolving a captured payment: the approval is offered only for the values on the screen.
 * Only the network and the passkey are stand-ins: the real client, guard, comparison and ceremony run.
 */
type Json = Record<string, unknown>;
type Answer = { status: number; body: unknown };
const requests: { method: string; path: string; body: unknown; grant: string | null }[] = [];
let routes: Record<string, (grant: string | null, body: Json) => Answer | Promise<Answer>>;
const answer = (body: unknown, status = 200): Answer => ({ status, body });
vi.stubGlobal("fetch", async (input: string | URL, init?: RequestInit) => {
  const { pathname: path } = new URL(String(input));
  const method = init?.method ?? "GET";
  const grant = new Headers(init?.headers).get("x-step-up-grant");
  const sent = init?.body ? JSON.parse(String(init.body)) : undefined;
  requests.push({ method, path, body: sent, grant });
  const route = routes[`${method} ${path}`];
  const { status, body } = route ? await route(grant, sent) : answer({ error: "no route" }, 404);
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
});
const passed: Expected[] = [];
vi.mock("../lib/stepup", async (original) => {
  const real = await original<typeof import("../lib/stepup")>();
  return {
    ...real,
    withStepUp: (args: Parameters<typeof real.withStepUp>[0]) => {
      passed.push(args.expect);
      return real.withStepUp(args); // watched, not replaced
    },
  };
});
const { Operations } = await import("./operations");

/**
 * The names the passkey signs and the list field each is read from, out of the API's own test: there `Case.params` is
 * compared with the API's whole answer, and SHOWN with its lists. A name added or removed there fails here.
 */
const API_TEST = readFileSync(
  join(import.meta.dirname, "../../../../backend/tests/payments/test_refund_capture_passkeys_db.py"),
  "utf-8",
);
function between(start: string, end: string): string {
  const parts = API_TEST.split(start);
  if (parts.length !== 2 || !parts[1]!.includes(end)) throw new Error(`not found once: ${start}`);
  return parts[1]!.slice(0, parts[1]!.indexOf(end));
}
const keys = (dict: string) => [...dict.matchAll(/"(\w+)":/g)].map((m) => m[1]!);
const pairs = (dict: string) =>
  Object.fromEntries([...dict.matchAll(/"(\w+)": "(\w+)"/g)].map((m) => [m[1]!, m[2]!]));
const CASE = keys(between("self.case = {", "}"));

const PAYMENT = "pay_ABC123";
const GRANT = "grant-1";
const ADMIN = "6f1c2d3e-4a5b-4c6d-8e7f-001122334455";
const type = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });

const DIALOGS = [
  {
    name: "refund confirmation",
    tab: "Refunds",
    action: "payment.refund.confirm",
    list: "/api/v1/admin/payments/refund-queue",
    post: `/api/v1/admin/payments/refund-queue/${PAYMENT}/confirm`,
    fields: pairs(between("CONFIRM: {", "}")),
    outcomeNames: keys(between("outcome = ({", "} if action == CONFIRM")),
    outcome: { reason: "Duplicate", reference: "rfnd_XYZ" } as Json,
    body: { reason: "Duplicate", reference: "rfnd_XYZ" },
    row: {
      alert_id: "alert-1",
      alerted_at: "2026-12-05T10:00:00Z",
      provider: "razorpay",
      account: "primary",
      payment_id: PAYMENT,
      order_id: "order_1",
      donation_id: "donation-1",
      captured_paise: 50000,
      currency: "INR",
      state: "queued",
      refunded_paise: 0,
      evidence_overdue: false,
    } as Json,
    page: (rows: Json[]): unknown => ({ state: "open", limit: 50, offset: 0, refunds: rows }),
    fill: () => {
      type("Reason (required)", " Duplicate ");
      type("Refund reference (rfnd_… or re_…)", " rfnd_XYZ ");
    },
    button: "Record the refund…",
    moves: "amount_minor",
  },
  {
    name: "captured payment resolution",
    tab: "Payments",
    action: "payment.capture.resolve",
    list: "/api/v1/admin/payments/integrity",
    post: `/api/v1/admin/payments/captured-without-donation/${PAYMENT}/resolve`,
    fields: pairs(between("RESOLVE: {", "}")),
    outcomeNames: keys(between('else {"resolution"', "}").replace(/^/, '"resolution"')),
    outcome: { resolution: "refunded", refund_id: "rfnd_XYZ" } as Json,
    body: { reason: "refunded", refund_id: "rfnd_XYZ" },
    row: {
      id: "alert-1",
      created_at: "2026-12-01T10:00:00Z",
      code: "refund_required",
      payment_id: PAYMENT,
      provider: "razorpay",
      order_id: "order_1",
      account: "primary",
      amount_paise: 15000,
      currency: "INR",
      imported_donation_id: "donation-1",
      refunded_paise: 9000,
    } as Json,
    page: (rows: Json[]): unknown => ({
      total: 0,
      attention: 0,
      needs_attention: false,
      items: [],
      accounting: { counts: {} },
      refund_snapshots: { counts: {} },
      captured_without_donation: rows,
    }),
    fill: () => type("Razorpay refund id (rfnd_…)", "rfnd_XYZ"),
    button: "Record…",
    moves: "refunded_minor", // a signed refund can arrive while the page is open
  },
];
type Dialog = (typeof DIALOGS)[number];

/** What the API asks to approve for this row: every name it signs, from the field its own test names. */
const signed = (d: Dialog, row: Json = d.row): Json => ({
  ...Object.fromEntries(CASE.map((name) => [name, row[d.fields[name]!]])),
  ...d.outcome,
});
/** The API's real refusal: {error, reason, step_up} (backend/app/stepup/grants.py). */
const asks = (d: Dialog, params: Json) =>
  answer(
    {
      error: "Approve this action with your passkey",
      reason: "step_up_required",
      step_up: { action: d.action, target: `payment:${PAYMENT}`, params },
    },
    403,
  );
const buf = (n: number) => new Uint8Array([n]).buffer;
const passkey = vi.fn(async () => ({
  id: "cred",
  rawId: buf(7),
  type: "public-key",
  response: { clientDataJSON: buf(1), authenticatorData: buf(2), signature: buf(3), userHandle: null },
  getClientExtensionResults: () => ({}),
}));
const ctx = {
  admin: ADMIN,
  enforcement: "draft",
  recheck: vi.fn(),
  credentials: { get: passkey } as unknown as CredentialsContainer,
};

/** The page with one row on it, and an API that asks to approve `params`. */
function serve(d: Dialog, params: Json, row: Json = d.row) {
  let asked: Json = {};
  routes = {
    "GET /api/v1/admin/email-deliveries": () =>
      answer({ total: 0, attention: { failed: 0, expired: 0, unknown: 0 }, deliveries: [] }),
    [`GET ${d.list}`]: () => answer(d.page([row])),
    [`POST ${d.post}`]: (grant) => (grant === GRANT ? answer({ payment_id: PAYMENT }) : asks(d, params)),
    "POST /api/v1/auth/mfa/assertion/options": async (_grant, want) => {
      asked = want;
      const now = Math.floor(Date.now() / 1000);
      const canonical = canonicalJson({
        v: 1,
        purpose: "action",
        rp_id: window.location.hostname,
        admin: ADMIN,
        session: "a".repeat(64),
        ...want,
        params_hash: await sha256Hex(canonicalJson(want.params)),
        nonce: "n",
        issued_at: now,
        expires_at: now + 180,
      });
      return answer({
        challenge_id: "11111111-1111-4111-8111-111111111111",
        canonical,
        public_key: {
          rpId: window.location.hostname,
          challenge: await challengeOf(canonical),
          allowCredentials: [{ id: b64url(new Uint8Array([7])), type: "public-key" }],
        },
      });
    },
    "POST /api/v1/auth/mfa/assertion/verify": async () =>
      answer({
        grant_id: GRANT,
        action: asked.action,
        target: asked.target,
        params_hash: await sha256Hex(canonicalJson(asked.params)),
      }),
  };
}
async function submit(d: Dialog) {
  d.fill();
  await act(async () => void fireEvent.click(screen.getByRole("button", { name: d.button })));
}
async function start(d: Dialog) {
  render(<Operations ctx={ctx} />);
  fireEvent.click(screen.getByRole("button", { name: d.tab }));
  await screen.findByText(new RegExp(PAYMENT));
  await submit(d);
}
const approval = () => screen.queryByRole("button", { name: "Approve with passkey" });
const sent = (d: Dialog) => requests.filter((r) => r.path === d.post);
const reads = (d: Dialog) => requests.filter((r) => r.path === d.list).length;
const STOPPED =
  "HyperChat asked to approve other values than the ones entered, so nothing was approved or sent.";
async function stopped(d: Dialog) {
  expect(await screen.findByText(STOPPED)).toBeTruthy();
  expect(approval()).toBeNull();
  expect(sent(d).map((r) => r.grant)).toEqual([null]); // only the first question; nothing was recorded
  expect(requests.filter((r) => r.path.includes("/mfa/"))).toEqual([]);
  expect(passkey).not.toHaveBeenCalled();
}

beforeEach(() => {
  requests.length = 0;
  passed.length = 0;
  passkey.mockClear();
});
afterEach(cleanup);

describe.each(DIALOGS)("$name: the approval covers the values on the screen", (d) => {
  it("passes on exactly the names the API signs, none missing and none extra", async () => {
    expect(CASE).toHaveLength(8);
    expect(d.outcomeNames).toEqual(Object.keys(d.outcome));
    expect(Object.keys(d.fields).sort()).toEqual([...CASE].sort());
    serve(d, signed(d));
    await start(d);
    expect(passed).toHaveLength(1);
    expect(Object.keys(passed[0]!.params ?? {}).sort()).toEqual([...CASE, ...d.outcomeNames].sort());
    expect(passed[0]).toEqual({ action: d.action, target: `payment:${PAYMENT}`, params: signed(d) });
  });

  it("shows the approval when the API asks for the same values, and records once with it", async () => {
    serve(d, signed(d));
    await start(d);
    expect(approval()).toBeTruthy();
    expect(sent(d).map((r) => r.grant)).toEqual([null]);
    await act(async () => void fireEvent.click(approval()!));
    await waitFor(() => expect(sent(d)).toHaveLength(2));
    expect(sent(d).map(({ body, grant }) => ({ body, grant }))).toEqual([
      { body: d.body, grant: null },
      { body: d.body, grant: GRANT },
    ]);
    expect(passkey).toHaveBeenCalledTimes(1);
    expect(await screen.findByText(new RegExp(`^Recorded for ${PAYMENT}`))).toBeTruthy();
  });

  it.each([...CASE, ...d.outcomeNames])("stops when only %s is another value", async (name) => {
    const value = signed(d)[name];
    serve(d, { ...signed(d), [name]: typeof value === "number" ? value + 1 : `${String(value)}x` });
    await start(d);
    await stopped(d);
  });

  const UNKNOWN = ["account", "amount_minor", "currency", "donation_id", "order_id"];
  const unknown = { ...d.row, ...Object.fromEntries(UNKNOWN.map((name) => [d.fields[name]!, null])) };

  it("offers the approval for values that are not known on both sides", async () => {
    serve(d, signed(d, unknown), unknown);
    await start(d);
    expect(passed[0]!.params).toMatchObject(Object.fromEntries(UNKNOWN.map((name) => [name, null])));
    expect(approval()).toBeTruthy();
  });

  it.each([
    ["amount_minor", 0],
    ["account", ""],
    ["currency", ""],
    ["donation_id", ""],
    ["order_id", ""],
  ])("an unknown %s on the screen is not %j", async (name, value) => {
    serve(d, { ...signed(d, unknown), [name]: value }, unknown);
    await start(d);
    await stopped(d);
  });

  it.each(UNKNOWN)("a known %s on the screen is not an unknown one", async (name) => {
    serve(d, { ...signed(d), [name]: null });
    await start(d);
    await stopped(d);
  });

  it.each(["amount_minor", "refunded_minor"])("%s as text is not the same number", async (name) => {
    serve(d, { ...signed(d), [name]: String(signed(d)[name]) });
    await start(d);
    await stopped(d);
  });

  it("reads the values again after a stop, so the next try is for the new ones", async () => {
    const changed = { ...d.row, [d.fields[d.moves]!]: 12345 };
    serve(d, signed(d, changed));
    routes[`GET ${d.list}`] = () => answer(d.page([reads(d) > 1 ? changed : d.row]));
    await start(d);
    await stopped(d);
    await screen.findByText(/123\.45 INR/); // read again by the page itself
    expect(reads(d)).toBe(2);
    await submit(d);
    expect(approval()).toBeTruthy();
  });
});

describe.each(["duplicate", "not_charged"])("captured payment resolved as %s: no refund id", (resolution) => {
  const d = { ...DIALOGS[1]!, fill: () => type("What happened", resolution) };
  const params = { ...signed(d), resolution, refund_id: null };

  it("offers the approval when the API signs null for it", async () => {
    serve(d, params);
    await start(d);
    expect(passed[0]!.params).toEqual(params);
    expect(approval()).toBeTruthy();
  });

  it.each(["", "rfnd_XYZ"])("stops when the API names the refund id %j", async (refund_id) => {
    serve(d, { ...params, refund_id });
    await start(d);
    await stopped(d);
  });
});
