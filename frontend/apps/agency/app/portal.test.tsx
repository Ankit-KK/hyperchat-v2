// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const http = (status: number, error: string): Result => ({
  ok: false,
  error: { kind: status === 401 ? "unauthorized" : "http", status, error, code: null },
});
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, (...args: unknown[]) => Result>;
const NAMES = ["session", "login", "acceptInvite", "logout", "dashboard", "invitations", "invite", "revoke"];
const MORE = ["invoices", "upload", "submit", "document"];
vi.mock("../lib/api", () => ({
  agency: Object.fromEntries(
    [...NAMES, ...MORE].map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name, args });
        return answers[name]!(...args);
      },
    ]),
  ),
  onRestricted: () => () => {}, // access changes have their own tests (access.test.tsx)
}));
const replace = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace }) }));
const { Portal } = await import("./portal");
const { AcceptInvite } = await import("./accept-invite/accept-form");

const who = {
  account: { id: "a1", email: "owner@bright.example", role: "owner" },
  agency: { id: "g1", name: "Bright Talent", status: "active" },
  session_expires_at: "2026-12-30T00:00:00Z",
  csrf_token: "c",
};
const names = () => calls.map((c) => c.name);
const assign = vi.fn();
const fetchMock = vi.fn();

beforeEach(() => {
  calls.length = 0;
  assign.mockReset();
  replace.mockReset();
  fetchMock.mockReset();
  fetchMock.mockResolvedValue(new Response(null, { status: 200 }));
  vi.stubGlobal("fetch", fetchMock);
  vi.stubGlobal("location", { ...window.location, assign });
  answers = {
    session: () => ok(who),
    login: () => ok({ csrf_token: "c" }),
    logout: () => ok({ success: true }),
    dashboard: () =>
      ok({
        agency: who.agency,
        invitations: { active: 2, redeemed: 0, closed: 1, expired: 0, revoked: 0, total: 3 },
        affiliations: { pending: 1, active: 0, closed: 0, total: 1 },
      }),
    invitations: () =>
      ok({
        invitations: [
          {
            id: "i1",
            email: "creator@example.com",
            created_at: "2026-12-01T00:00:00Z",
            expires_at: "2026-12-15T00:00:00Z",
            status: "active",
          },
          {
            id: "i2",
            email: "old@example.com",
            created_at: "2026-11-01T00:00:00Z",
            expires_at: "2026-11-15T00:00:00Z",
            status: "terminated",
          },
        ],
      }),
    invite: () =>
      ok({
        id: "i3",
        expires_at: "2026-12-22T00:00:00Z",
        url: "https://quicktestspace.site/apply?agency_invite=t0k",
      }),
    revoke: () => ok({ id: "i1", status: "revoked" }),
    invoices: () =>
      ok({
        balance: [
          {
            currency: "INR",
            eligible_minor: 0,
            reserved_minor: 0,
            available_minor: 0,
            threshold_minor: 500000,
          },
        ],
        invoices: [
          {
            id: "v1",
            currency: "INR",
            amount_minor: 1250050,
            invoice_number: "BT-001",
            invoice_date: "2026-12-01",
            state: "submitted",
            document_state: "clean",
            decision_reason: null,
            decided_at: null,
            created_at: "2026-12-02T00:00:00Z",
          },
        ],
      }),
    upload: () =>
      ok({
        document_id: "d1",
        upload_url: "https://acct.r2.cloudflarestorage.com/q/d1.pdf?X-Amz-Signature=s",
        content_type: "application/pdf",
        size: 9,
      }),
    submit: () => http(422, "The eligible balance has not reached this agency's invoice threshold"),
    document: () =>
      ok({ url: "https://acct.r2.cloudflarestorage.com/inv.pdf?X-Amz-Signature=s", expires_in: 60 }),
  };
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const open = async (tab: string) => {
  await screen.findByRole("button", { name: tab }); // after the session check
  await click(tab);
};
const click = (name: string | RegExp) =>
  act(async () => {
    fireEvent.click(screen.getByRole("button", { name }));
  });
const submitForm = (button: string) =>
  act(async () => {
    fireEvent.submit(screen.getByRole("button", { name: button }).closest("form")!);
  });
const type = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });

describe("agency portal", () => {
  it("signs in through the agency routes only, then shows the agency's counts", async () => {
    answers.session = () => http(401, "Not signed in");
    render(<Portal />);
    await screen.findByRole("button", { name: "Sign in" });
    expect(screen.getByRole("button", { name: "Sign in" }).closest("form")!.method).toBe("post");
    expect(
      document.querySelector(".hc-auth-card.hc-surface-ivory canvas, .hc-auth > canvas.hc-smoke"),
    ).toBeTruthy();
    expect((await axe.run(document.body, { rules: { region: { enabled: false } } })).violations).toEqual([]);
    type("Email", "owner@bright.example");
    type("Password", "pw");
    answers.session = () => ok(who);
    await submitForm("Sign in");
    expect(calls.find((c) => c.name === "login")!.args).toEqual(["owner@bright.example", "pw"]);
    expect(await screen.findByText("Bright Talent")).toBeTruthy();
    expect(await screen.findByText("Creator invitations: 3")).toBeTruthy();
    expect(screen.getByText("open: 2")).toBeTruthy();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("shows the API's own sentence when the portal is closed", async () => {
    answers.session = () => http(503, "The agency portal is not configured");
    render(<Portal />);
    expect(await screen.findByText("The agency portal is not configured")).toBeTruthy();
  });

  it("shows a new invitation link once, hidden until asked for, and keeps it nowhere", async () => {
    render(<Portal />);
    await open("Creator invitations");
    type("The creator's email", "new@example.com");
    await submitForm("Create the invitation link");
    expect(calls.find((c) => c.name === "invite")!.args).toEqual(["new@example.com"]);
    expect(screen.getByText(/HyperChat sends no email/)).toBeTruthy();
    expect(screen.queryByLabelText("Invitation link")).toBeNull();
    await click("Show the link");
    expect((screen.getByLabelText("Invitation link") as HTMLInputElement).value).toContain(
      "agency_invite=t0k",
    );
    await click("I have shared it: hide the link");
    expect(screen.queryByLabelText("Invitation link")).toBeNull();
    expect(document.body.innerHTML).not.toContain("t0k");
    expect(localStorage.length + sessionStorage.length).toBe(0);
    expect(await screen.findByText("ended")).toBeTruthy(); // statuses the counts lack are still named
  });

  it("revokes only after asking, once", async () => {
    render(<Portal />);
    await open("Creator invitations");
    await click("Revoke…");
    expect(names()).not.toContain("revoke");
    expect(screen.getByText(/Its link stops working at once. This cannot be undone/)).toBeTruthy();
    await click("Revoke the invitation");
    expect(calls.filter((c) => c.name === "revoke").map((c) => c.args)).toEqual([["i1"]]);
  });

  it("uploads the PDF to its signed address, then submits with an Idempotency-Key kept for a repeat", async () => {
    render(<Portal />);
    await open("Invoices");
    expect(await screen.findByText(/Nothing in this portal pays your agency/)).toBeTruthy();
    const pdf = new File(["%PDF-1.7\n"], "inv.pdf", { type: "application/pdf" });
    fireEvent.change(screen.getByLabelText("Invoice PDF (one file, at most 5 MB)"), {
      target: { files: [pdf] },
    });
    type("Amount", "12500.5");
    type("Invoice number", "BT-002");
    type("Invoice date", "2026-12-08");
    type("Legal name", "Bright Talent LLP");
    type("Billing address", "Bengaluru");
    await submitForm("Upload and submit the invoice");
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe("https://acct.r2.cloudflarestorage.com/q/d1.pdf?X-Amz-Signature=s");
    expect(init).toMatchObject({
      method: "PUT",
      credentials: "omit",
      headers: { "content-type": "application/pdf" },
    });
    await vi.waitFor(() => expect(names()).toContain("submit")); // hashing is not a microtask
    const first = calls.find((c) => c.name === "submit")!;
    expect(first.args[0]).toMatchObject({
      document_id: "d1",
      currency: "INR",
      amount_minor: 1250050,
      tax_id: null,
    });
    expect((first.args[0] as { document_sha256: string }).document_sha256).toMatch(/^[0-9a-f]{64}$/);
    expect(
      await screen.findByText("The eligible balance has not reached this agency's invoice threshold"),
    ).toBeTruthy();
    await submitForm("Upload and submit the invoice"); // the same invoice again: no second upload, the same key
    await vi.waitFor(() => expect(names().filter((n) => n === "submit")).toHaveLength(2));
    const submits = calls.filter((c) => c.name === "submit");
    expect(names().filter((n) => n === "upload")).toHaveLength(1);
    expect(submits).toHaveLength(2);
    expect(submits[1]!.args[1]).toBe(submits[0]!.args[1]);
  });

  it("refuses a file that is not a PDF before asking the API, and downloads by navigation", async () => {
    render(<Portal />);
    await open("Invoices");
    await screen.findByText(/BT-001/);
    const fake = new File(["hello"], "inv.pdf", { type: "application/pdf" });
    fireEvent.change(screen.getByLabelText("Invoice PDF (one file, at most 5 MB)"), {
      target: { files: [fake] },
    });
    type("Amount", "10");
    await submitForm("Upload and submit the invoice");
    expect(screen.getByText("The file is not a PDF.")).toBeTruthy();
    expect(names()).not.toContain("upload");
    await click("Download the PDF");
    expect(assign).toHaveBeenCalledWith("https://acct.r2.cloudflarestorage.com/inv.pdf?X-Amz-Signature=s");
    expect(document.querySelector("iframe, embed, object")).toBeNull();
  });
});

describe("owner invitation", () => {
  it("accepts with a matching password, then opens the portal without the token in the address", async () => {
    answers.acceptInvite = () => ok({ csrf_token: "c" });
    render(<AcceptInvite token="t1" />);
    type("Password", "a long password");
    type("Repeat the password", "different");
    await submitForm("Create the account");
    expect(names()).not.toContain("acceptInvite");
    type("Repeat the password", "a long password");
    await submitForm("Create the account");
    expect(calls.find((c) => c.name === "acceptInvite")!.args).toEqual(["t1", "a long password"]);
    expect(replace).toHaveBeenCalledWith("/");
  });
});
