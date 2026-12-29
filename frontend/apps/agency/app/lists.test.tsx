// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import axe from "axe-core";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/**
 * Lists longer than one answer of the API. Only the network is a stand-in, and it cuts its lists where the API does:
 * the numbers are read from the API's own code.
 */
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: vi.fn() }) }));
const routers = join(import.meta.dirname, "../../../../backend/app/routers");
const number = (file: string, pattern: RegExp) => {
  const found = pattern.exec(readFileSync(join(routers, file), "utf-8"));
  if (!found) throw new Error(`limit not found in ${file}`);
  return Number(found[1]);
};
const INVOICES = number(
  "agency_invoices.py",
  /WHERE agency_id = %s "\s+"ORDER BY created_at DESC LIMIT (\d+)"/,
);
const REQUESTS = number(
  "agency_termination.py",
  /t\.side = 'agency' ORDER BY t\.created_at DESC, t\.id LIMIT (\d+)/,
);
const QUERY = "async def list_invitations\\(request: Request, limit: int = Query\\(";
const PER_CALL = number("agency_invitations.py", new RegExp(`${QUERY}(\\d+)`));
const MOST = number("agency_invitations.py", new RegExp(`${QUERY}\\d+, ge=1, le=(\\d+)`));

const who = {
  account: { id: "a1", email: "owner@bright.example", role: "owner" },
  agency: { id: "g1", name: "Bright Talent", status: "active" },
  session_expires_at: "2026-12-30T00:00:00Z",
  csrf_token: "c",
};
const invitation = (n: number) => ({
  id: `i${n}`,
  email: `creator${n}@example.com`,
  created_at: "2026-12-01T00:00:00Z",
  expires_at: "2026-12-15T00:00:00Z",
  status: "active",
});
const invoice = (n: number, over: object = {}) => ({
  id: `v${n}`,
  currency: "INR",
  amount_minor: 100,
  invoice_number: `BT-${n}`,
  invoice_date: "2026-12-01",
  state: "submitted",
  document_state: "clean",
  decision_reason: null,
  decided_at: null,
  created_at: "2026-12-02T00:00:00Z",
  payment: null,
  ...over,
});
const request = (n: number) => ({
  id: `t${n}`,
  invitation_id: `x${n}`,
  state: "withdrawn",
  reason: null,
  created_at: "2026-12-02T00:00:00Z",
  closed_at: "2026-12-03T00:00:00Z",
});
const many = <T,>(n: number, make: (i: number) => T) => Array.from({ length: n }, (_, i) => make(i + 1));

let invitations: ReturnType<typeof invitation>[];
let invoices: ReturnType<typeof invoice>[];
let requests: ReturnType<typeof request>[];
let down: string | null;
const writes: string[] = [];
vi.stubGlobal("fetch", async (input: string | URL, init?: RequestInit) => {
  const url = new URL(String(input));
  const path = url.pathname.replace("/api/v1/agency", "");
  const answer = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
  if (path === down) return answer({ error: "boom" }, 500);
  if (init?.method === "POST") {
    writes.push(path);
    if (path === "/invitations") {
      invitations = [{ ...invitation(0), email: "new@example.com" }, ...invitations];
      return answer({ id: "i0", expires_at: "2026-12-15T00:00:00Z", url: "https://site.example/apply" }, 201);
    }
    const id = path.split("/")[2];
    invitations = invitations.map((i) => (i.id === id ? { ...i, status: "revoked" } : i));
    return answer({ id, status: "revoked" });
  }
  if (path === "/auth/session") return answer(who);
  if (path === "/invitations") {
    const limit = Number(url.searchParams.get("limit") ?? PER_CALL);
    const offset = Number(url.searchParams.get("offset") ?? 0);
    if (limit > MOST) return answer({ error: "limit" }, 422);
    return answer({ invitations: invitations.slice(offset, offset + limit) });
  }
  if (path === "/invoices") return answer({ balance: [], invoices: invoices.slice(0, INVOICES) });
  if (path === "/termination-requests") return answer({ requests: requests.slice(0, REQUESTS) });
  if (path === "/creators") return answer({ total: 0, creators: [] });
  return answer({ agency: who.agency, invitations: {}, affiliations: {} });
});
const { Portal } = await import("./portal");

beforeEach(() => {
  invitations = many(2, invitation);
  invoices = [invoice(1)];
  requests = [];
  down = null;
  writes.length = 0;
});
afterEach(cleanup);

const click = (name: string) =>
  act(async () => {
    fireEvent.click(screen.getByRole("button", { name }));
  });
const open = async (tab: string) => {
  render(<Portal />);
  await screen.findByRole("button", { name: tab });
  await click(tab);
};

describe("creator invitations beyond the first page", () => {
  it("reaches every invitation, and an old open one can be revoked", async () => {
    invitations = many(PER_CALL + 1, invitation);
    await open("Creator invitations");
    const last = `creator${PER_CALL + 1}@example.com`;
    expect(await screen.findByText(`1 to ${PER_CALL}`)).toBeTruthy();
    expect(screen.queryByText(last)).toBeNull();
    await click("Next");
    expect(screen.getByText(`${PER_CALL + 1} to ${PER_CALL + 1}`)).toBeTruthy();
    expect(screen.getByRole<HTMLButtonElement>("button", { name: "Next" }).disabled).toBe(true);
    await act(async () => {
      fireEvent.click(within(screen.getByText(last).closest("tr")!).getByRole("button", { name: "Revoke…" }));
    });
    await click("Revoke the invitation");
    expect(writes).toEqual([`/invitations/i${PER_CALL + 1}/revoke`]);
    expect(within(screen.getByText(last).closest("tr")!).getByText("revoked")).toBeTruthy();
    await click("Previous");
    expect(screen.getByText("creator1@example.com")).toBeTruthy();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("offers no next page when the first one is exactly full", async () => {
    invitations = many(PER_CALL, invitation);
    await open("Creator invitations");
    expect(await screen.findByText(`creator${PER_CALL}@example.com`)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Next" })).toBeNull();
  });

  it("goes back to the first page after a new invitation, where it is listed", async () => {
    invitations = many(PER_CALL + 1, invitation);
    await open("Creator invitations");
    await screen.findByText(`1 to ${PER_CALL}`);
    await click("Next");
    fireEvent.change(screen.getByLabelText("The creator's email"), { target: { value: "new@example.com" } });
    await act(async () => {
      fireEvent.submit(screen.getByRole("button", { name: "Create the invitation link" }).closest("form")!);
    });
    expect(await screen.findByText("new@example.com")).toBeTruthy();
    expect(screen.getByText(`1 to ${PER_CALL}`)).toBeTruthy();
  });

  it("keeps the page on screen when the next one fails, and tries it again", async () => {
    invitations = many(PER_CALL + 1, invitation);
    await open("Creator invitations");
    await screen.findByText(`1 to ${PER_CALL}`);
    down = "/invitations";
    await click("Next");
    expect(screen.getByText(`1 to ${PER_CALL}`)).toBeTruthy();
    down = null;
    await click("Try again");
    expect(screen.getByText(`creator${PER_CALL + 1}@example.com`)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  });
});

describe("lists that the API cuts", () => {
  const cut = `At most your newest ${INVOICES} invoices are listed here.`;
  it.each([
    [INVOICES - 1, false],
    [INVOICES, true],
    [INVOICES + 1, true],
  ])("says so for %i invoices: %s", async (n, said) => {
    invoices = many(n, invoice);
    await open("Invoices");
    await screen.findByText(/BT-1 /);
    expect(!!screen.queryByText(cut)).toBe(said);
  });

  it.each([
    [REQUESTS - 1, false],
    [REQUESTS, true],
    [REQUESTS + 1, true],
  ])("says so for %i requests to end a partnership: %s", async (n, said) => {
    requests = many(n, request);
    await open("Creators");
    await screen.findByText("No creator has joined yet.");
    expect(!!screen.queryByText(new RegExp(`newest ${REQUESTS} requests to end a partnership`))).toBe(said);
  });
});

describe("the PDF of an invoice", () => {
  const waiting = "The PDF is checked before anyone can open it.";
  const refused = "This PDF did not pass HyperChat's check, so it cannot be opened.";
  it.each([
    ["quarantined", waiting, refused],
    ["rejected", refused, waiting],
  ])("says what is true while it is %s", async (document_state, said, other) => {
    invoices = [invoice(1, { document_state })];
    await open("Invoices");
    expect(await screen.findByText(said)).toBeTruthy();
    expect(screen.queryByText(other)).toBeNull();
    expect(screen.queryByRole("button", { name: "Download the PDF" })).toBeNull();
  });

  const next =
    "HyperChat will reject this invoice. After that you can send a new one, with a new invoice number and a new PDF.";
  it.each([
    ["rejected", "submitted", true],
    ["rejected", "rejected", false], // done: "will reject" is no longer true
    ["quarantined", "submitted", false],
    ["clean", "submitted", false],
  ])("a %s PDF of a %s invoice says what comes next: %s", async (document_state, state, said) => {
    invoices = [invoice(1, { document_state, state })];
    await open("Invoices");
    await screen.findByText(/BT-1 /);
    expect(!!screen.queryByText(next)).toBe(said);
  });
});
