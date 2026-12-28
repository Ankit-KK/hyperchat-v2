// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/** Only the network is mocked: the real client, guard and approval panel run. */
type Answer = { status: number; body: unknown };
const requests: { method: string; path: string }[] = [];
let routes: Record<string, () => Answer>;
const answer = (body: unknown, status = 200): Answer => ({ status, body });
vi.stubGlobal("fetch", async (input: string | URL, init?: RequestInit) => {
  const url = new URL(String(input));
  const method = init?.method ?? "GET";
  requests.push({ method, path: url.pathname + url.search });
  const route = routes[`${method} ${url.pathname}`];
  const { status, body } = route ? route() : answer({ error: "no route" }, 404);
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
});
const { Settlements } = await import("./settlements");
const { b64url, canonicalJson, challengeOf, sha256Hex } = await import("../lib/canonical");

const BASE = "/api/v1/admin/ledger/settlements";
const ctx = { admin: "u1", enforcement: "draft", recheck: vi.fn() };
const state = (provider: string, over: object = {}) => ({
  provider,
  last_success_at: null,
  watermark: null,
  last_run_at: null,
  last_outcome: null,
  last_error: null,
  stale: false,
  request_pending: false,
  discrepancies_30d: 0,
  ...over,
});
const posts = () => requests.filter((r) => r.method === "POST");

beforeEach(() => {
  requests.length = 0;
  routes = {
    [`GET ${BASE}/sync`]: () =>
      answer({
        providers: [
          state("razorpay"),
          state("stripe", {
            last_success_at: "2026-12-10T10:00:00Z",
            last_run_at: "2026-12-12T10:00:00Z",
            last_outcome: "failed",
            last_error: "provider_unavailable",
            stale: true,
          }),
        ],
        discrepancies: [],
      }),
    [`GET ${BASE}/reconciliations`]: () =>
      answer({
        reconciliations: [
          {
            provider: "stripe",
            stage: "bank",
            settlement_ref: "po_1",
            receipt_id: null,
            basis: "line_sum",
            currency: "USD",
            provider_net_minor: 12345,
            receipt_total_minor: null,
            diff_minor: null,
            class: "receipt_missing",
            computed_at: "2026-12-12T11:00:00Z",
          },
        ],
      }),
    [`GET ${BASE}/batches`]: () => answer({ batches: [] }),
    [`GET ${BASE}/receipts`]: () => answer({ receipts: [] }),
  };
});
afterEach(cleanup);

async function open() {
  render(<Settlements ctx={ctx} />);
  await screen.findByRole("region", { name: "Razorpay sync" });
  await screen.findByText("po_1");
}

describe("settlements", () => {
  it("keeps the providers apart, shows failures and staleness, and says what the API does not give", async () => {
    await open();
    const razorpay = within(screen.getByRole("region", { name: "Razorpay sync" }));
    expect(razorpay.getByText("Last successful sync: none recorded")).toBeTruthy();
    expect(razorpay.queryByText(/failed|stale/)).toBeNull();
    const stripe = within(screen.getByRole("region", { name: "Stripe sync" }));
    expect(stripe.getByText("The last run failed: provider_unavailable")).toBeTruthy();
    expect(stripe.getByText(/data is stale/)).toBeTruthy();
    expect(screen.getByText(/provider fees, the FX rate applied and payment\s+hold reasons/)).toBeTruthy();
    expect(screen.getByText(/Sync is disabled: it cannot be requested from here/)).toBeTruthy();
    const syncs = screen.getAllByRole("button", { name: /sync is disabled/ }) as HTMLButtonElement[];
    expect(syncs.map((b) => b.disabled)).toEqual([true, true]);
    for (const b of syncs) fireEvent.click(b);
    expect(screen.queryByRole("button", { name: "Approve with passkey" })).toBeNull();
    expect(screen.getByText("123.45 USD")).toBeTruthy();
    expect(screen.getByText("receipt missing")).toBeTruthy();
    expect(screen.getAllByText("not given")).toHaveLength(2); // never a zero for an unknown amount
    expect(requests.map((r) => r.path)).toContain(`${BASE}/reconciliations?open_only=true`);
    expect(posts()).toEqual([]);
  });

  it.each([
    ["succeeded", "succeeded"],
    ["started", "started, not finished"],
  ])("does not call a %s run a failure, even with an older failure on record", async (outcome, words) => {
    routes[`GET ${BASE}/sync`] = () =>
      answer({
        providers: [
          state("razorpay", {
            last_run_at: "2026-12-12T10:00:00Z",
            last_outcome: outcome,
            last_error: "provider_unavailable",
          }),
        ],
        discrepancies: [],
      });
    await open();
    const card = within(screen.getByRole("region", { name: "Razorpay sync" }));
    expect(card.getByText(new RegExp(`· ${words}$`))).toBeTruthy();
    expect(card.queryByText(/failed|provider_unavailable/)).toBeNull();
  });

  const row = (over: object) => ({
    provider: "razorpay",
    stage: "bank_credit",
    settlement_ref: "po_1",
    receipt_id: null,
    basis: "line_sum",
    currency: "INR",
    provider_net_minor: 10000,
    receipt_total_minor: 500,
    diff_minor: null,
    class: "unreconcilable",
    computed_at: "2026-12-12T11:00:00Z",
    ...over,
  });

  it("gives no currency to a receipt total on an unreconcilable row", async () => {
    routes[`GET ${BASE}/reconciliations`] = () => answer({ reconciliations: [row({})] });
    await open();
    expect(screen.getByText("100.00 INR")).toBeTruthy(); // the lines' own net
    expect(screen.getByText("not shown: currency unknown")).toBeTruthy();
    expect(screen.queryByText("5.00 INR")).toBeNull();
  });

  it("never prints a null currency for mixed lines", async () => {
    routes[`GET ${BASE}/reconciliations`] = () =>
      answer({ reconciliations: [row({ currency: null, provider_net_minor: null })] });
    await open();
    expect(screen.getByText("not shown: currency unknown")).toBeTruthy();
    expect(screen.queryByText(/null|NaN/)).toBeNull();
  });

  it.each([
    ["matched", "matched: The stored lines add up to the bank receipt."],
    [
      "over",
      "over: The bank receipt is higher than the stored lines. Lines may be missing, or the bank amount differs.",
    ],
    [
      "short",
      "short: The bank receipt is lower than the stored lines. Lines may be missing, or the bank amount differs.",
    ],
    [
      "no_receipt",
      "no receipt: No bank receipt is recorded for this settlement yet. Not known whether all lines are stored.",
    ],
    [
      "late",
      "late: No bank receipt is recorded for this settlement, and it is overdue. Not known whether all lines are stored.",
    ],
    ["unreconcilable", "unreconcilable: The amounts are in different currencies, so they are not compared."],
    ["unexpected_receipt", "unexpected receipt: No stored settlement belongs to this bank receipt."],
    [
      "accounted",
      "accounted: The settlement of this bank receipt is stored. Its own row says whether the amounts agree.",
    ],
    ["withdrawn", "withdrawn: This bank receipt was withdrawn or replaced."],
    ["a_new_status", "a new status"], // one this page does not know keeps its name alone
  ])("says what the status %s means, and never that every line is stored", async (name, text) => {
    routes[`GET ${BASE}/reconciliations`] = () => answer({ reconciliations: [row({ class: name })] });
    await open();
    const table = within(screen.getByRole("table", { name: "Reconciliation per settlement or receipt" }));
    expect(table.getByText(text)).toBeTruthy(); // the whole cell
    expect(table.queryByText(/complete/i)).toBeNull();
  });

  it("calls the sum of the stored lines what it is", async () => {
    await open();
    expect(screen.getByRole("columnheader", { name: "Sum of stored lines" })).toBeTruthy();
    expect(screen.queryByText(/provider net/i)).toBeNull();
  });

  const MISSING = /other lines of the same settlement are missing/;
  const choose = () => {
    const file = new File(["a,b\n"], "report.csv", { type: "text/csv" });
    fireEvent.change(screen.getByLabelText("Report file (up to 10 MB and 10,000 lines)"), {
      target: { files: [file] },
    });
  };

  it("checks a file without storing it", async () => {
    routes[`POST ${BASE}/import`] = () =>
      answer({ result: "preview", rows: 3, sha256: "a".repeat(64), writes: false });
    await open();
    choose();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Check the file" }));
    });
    expect(screen.getByText("Checked: 3 rows can be read. Nothing was stored.")).toBeTruthy();
    expect(posts().map((r) => r.path)).toEqual([
      `${BASE}/import?provider=razorpay&amount_unit=minor&filename=report.csv&dry_run=true`,
    ]);
  });

  it.each([
    [
      "imported",
      "Stored: 3 rows. HyperChat cannot tell whether other lines of the same settlement are missing. Compare with the provider's total.",
    ],
    ["already_imported", "This file is already stored; nothing changed."],
  ])(
    "after storing a file (%s): says what it cannot tell only when lines were stored",
    async (result, text) => {
      routes[`POST ${BASE}/import`] = () => answer({ result, rows: 3, sha256: "a".repeat(64) });
      await open();
      choose();
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Store the file…" }));
      });
      expect(await screen.findByText(text)).toBeTruthy(); // the whole message
    },
  );

  it("asks for the passkey before storing a file, even in draft, and stores nothing without it", async () => {
    const sha = await sha256Hex("a,b\n");
    routes[`POST ${BASE}/import`] = () =>
      answer(
        {
          error: "Approve this action with your passkey",
          code: null,
          reason: "step_up_required",
          step_up: {
            action: "ledger.settlement.import",
            target: `settlement-file:${sha}`,
            params: { provider: "razorpay", rows: "3", sha256: sha, amount_unit: "minor" },
          },
        },
        403,
      );
    await open();
    choose();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Store the file…" }));
    });
    expect(await screen.findByRole("button", { name: "Approve with passkey" })).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    });
    expect(posts()).toHaveLength(1); // only the refused first try
    expect(screen.queryByText(/Stored:/)).toBeNull();
    expect(screen.queryByText(MISSING)).toBeNull();
  });

  const noAnswer = (): Answer => {
    throw new TypeError("no answer");
  };
  const UNFINISHED = "The check was not finished. A check never stores anything. Try again.";
  const UNKNOWN = "HyperChat does not know whether this file was stored. TEST-ONLY: what to do.";
  const HOW =
    "HyperChat does not know whether this file was stored. Wait one minute, then choose the same file, unchanged, and press Check the file. It says whether the file is already stored.";
  it.each([
    [
      "Check the file",
      "not_stored",
      () => answer({ error: UNFINISHED, code: "not_stored" }, 503),
      UNFINISHED,
    ],
    ["Check the file", "no answer", noAnswer, UNFINISHED],
    [
      "Check the file",
      "502",
      () => answer({ error: "Bad gateway.", code: null }, 502),
      `Bad gateway. ${UNFINISHED}`,
    ],
    [
      "Store the file…",
      "outcome_unknown",
      () => answer({ error: UNKNOWN, code: "outcome_unknown" }, 503),
      UNKNOWN,
    ],
    ["Store the file…", "no answer", noAnswer, HOW],
  ])("%s, then %s: says only what is certain and what to do", async (button, _, reply, text) => {
    routes[`POST ${BASE}/import`] = reply;
    await open();
    choose();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: button }));
    });
    expect(await screen.findByText(text)).toBeTruthy(); // the whole message
    expect(screen.queryByText(/may have gone through|details below/)).toBeNull();
    expect(screen.queryByText(MISSING)).toBeNull();
    expect(posts()).toHaveLength(1); // never sent again by itself
  });

  it("no answer to the approved request: says the same and sends nothing again", async () => {
    const sha = await sha256Hex("a,b\n");
    const step_up = {
      action: "ledger.settlement.import",
      target: `settlement-file:${sha}`,
      params: { provider: "razorpay", rows: "3", sha256: sha, amount_unit: "minor" },
    };
    const params_hash = await sha256Hex(canonicalJson(step_up.params));
    const now = Math.floor(Date.now() / 1000);
    const canonical = canonicalJson({
      v: 1,
      purpose: "action",
      rp_id: "localhost",
      admin: ctx.admin,
      session: "a".repeat(64),
      ...step_up,
      params_hash,
      nonce: "n",
      issued_at: now,
      expires_at: now + 180,
    });
    const public_key = { rpId: "localhost", challenge: await challengeOf(canonical), allowCredentials: [] };
    const MFA = "/api/v1/auth/mfa/assertion";
    routes[`POST ${MFA}/options`] = () => answer({ challenge_id: "c1", canonical, public_key });
    routes[`POST ${MFA}/verify`] = () =>
      answer({ grant_id: "g1", action: step_up.action, target: step_up.target, params_hash });
    const imports = () => posts().filter((r) => r.path.startsWith(`${BASE}/import`));
    routes[`POST ${BASE}/import`] = () =>
      imports().length > 1
        ? noAnswer()
        : answer({ error: "Approve this action", code: null, reason: "step_up_required", step_up }, 403);
    const bytes = new Uint8Array([1]).buffer;
    const get = vi.fn(async () => ({
      id: b64url(new Uint8Array([7])),
      rawId: bytes,
      type: "public-key",
      response: { clientDataJSON: bytes, authenticatorData: bytes, signature: bytes, userHandle: null },
      getClientExtensionResults: () => ({}),
    }));
    render(<Settlements ctx={{ ...ctx, credentials: { get } as never }} />);
    await screen.findByRole("button", { name: "Store the file…" });
    choose();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Store the file…" }));
    });
    const approve = await screen.findByRole("button", { name: "Approve with passkey" });
    await act(async () => {
      fireEvent.click(approve);
    });
    expect(await screen.findByText(HOW)).toBeTruthy(); // the whole message
    expect(screen.queryByText(/may have gone through|details below/)).toBeNull();
    expect(screen.queryByText(MISSING)).toBeNull();
    expect(get).toHaveBeenCalledTimes(1);
    expect(imports()).toHaveLength(2); // the refused first try and the approved one
  });

  it("says the data is unavailable when the sync read fails", async () => {
    routes[`GET ${BASE}/sync`] = () => answer({ error: "down" }, 503);
    render(<Settlements ctx={ctx} />);
    expect(await screen.findByText("Settlement data is unavailable.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Try again" })).toBeTruthy();
  });
});
