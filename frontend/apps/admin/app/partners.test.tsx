// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import axe from "axe-core";
import { createHash } from "node:crypto";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, (...args: unknown[]) => Result>;
const NAMES = [
  "keys",
  "createKey",
  "revokeKey",
  "applications",
  "application",
  "approve",
  "reject",
  "agencies",
  "ownerInvite",
  "held",
  "release",
  "close",
  "classify",
  "affiliations",
  "affiliation",
  "resolve",
  "terminate",
  "rates",
  "setRate",
];
vi.mock("../lib/admin", async (original) => ({
  ...(await original<typeof import("../lib/admin")>()),
  partners: Object.fromEntries(
    NAMES.map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name, args });
        return answers[name]!(...args);
      },
    ]),
  ),
}));
const stepUps: { expect: unknown }[] = [];
vi.mock("../lib/stepup", () => ({
  withStepUp: async (args: {
    send: (g: string | null) => Promise<Result>;
    expect: unknown;
    approve: (a: unknown) => Promise<boolean>;
  }) => {
    stepUps.push({ expect: args.expect });
    const approved = await args.approve({ ...(args.expect as object), params: {} });
    return approved
      ? args.send("grant-1")
      : { ok: false, error: { kind: "http", status: 403, error: "no", code: "x" } };
  },
  grantHeaders: () => ({}),
}));
const { Partners, releaseDigest } = await import("./partners");

const application = {
  id: "a1",
  organization_name: "Bright Talent",
  organization_type: "agency",
  country_code: "IN",
  representative_name: "Meera",
  contact_email: "Meera@Bright.example",
  website: null,
  social_links: [],
  description: "We manage streamers.",
  created_at: "2026-12-01T10:00:00Z",
  review_status: "submitted",
  rejection_reason: null,
  agency_id: null,
};
const agency = {
  id: "g1",
  name: "Bright Talent",
  country_code: "IN",
  status: "active",
  created_at: "2026-12-02T10:00:00Z",
  contact_email: "meera@bright.example",
  owner_account_id: null,
  owner_last_login_at: null,
  owner_invite: null,
  classification: null,
};
const affiliation = {
  id: "f1",
  agency_id: "g1",
  agency_name: "Bright Talent",
  applicant_name: "Tsukii",
  applicant_email: "tsukii@example.invalid",
  state: "needs_admin_review",
  match_result: "exact",
  created_at: "2026-12-03T10:00:00Z",
  decided_at: null,
};
const names = () => calls.map((c) => c.name);
const recheck = vi.fn();
const draft = { admin: "u1", enforcement: "draft", recheck };
const active = { admin: "u1", enforcement: "active", recheck };
const confirmPanel = () =>
  within(screen.getByRole("region", { name: /Confirm this change|Approve with your passkey/ }));

beforeEach(() => {
  calls.length = 0;
  stepUps.length = 0;
  sessionStorage.clear();
  localStorage.clear();
  answers = {
    held: () => ok({ held: [] }),
    keys: () =>
      ok({
        keys: [
          {
            id: "k1",
            partner_slug: "streamlabs",
            key_prefix: "hc_streamlab",
            revoked: false,
            last_used_at: null,
            created_at: "2026-12-01T10:00:00Z",
          },
        ],
      }),
    createKey: () =>
      ok({ api_key: "hc_streamlabs_" + "a".repeat(64), key: { id: "k2", partner_slug: "streamlabs" } }),
    revokeKey: () => ok({ key: {}, changed: true }),
    applications: () => ok({ applications: [application], total: 1 }),
    application: () => ok({ application, events: [], agency: null }),
    approve: () =>
      ok({ application: { ...application, review_status: "approved" }, events: [], agency: null }),
    reject: () =>
      ok({ application: { ...application, review_status: "rejected" }, events: [], agency: null }),
    agencies: () => ok({ agencies: [agency] }),
    ownerInvite: () => ok({ invite_id: "i1", expires_at: "2026-12-15T10:00:00Z", replaced: 0 }),
    close: () => ok({ agency: { ...agency, status: "closed" } }),
    classify: () => ok({ agency: { ...agency, classification: "test" } }),
    affiliations: () => ok({ affiliations: [affiliation] }),
    affiliation: () => ok({ affiliation, events: [] }),
    resolve: () => ok({ affiliation: { ...affiliation, state: "pending_identity" }, events: [] }),
    terminate: () => ok({ affiliation: { ...affiliation, state: "terminated" }, events: [] }),
    rates: () =>
      ok({
        rates: [
          {
            id: "r1",
            rate_bp: 500,
            previous_rate_bp: null,
            effective_from: "2027-01-01T00:00:00Z",
            set_by: "u1",
            reason: "start",
            created_at: "2026-12-01T10:00:00Z",
            above_domestic_break_even: true,
          },
        ],
        ceiling_bp: null,
      }),
    setRate: () => ok({ rates: [], ceiling_bp: null }),
  };
});
afterEach(cleanup);

async function open(ctx: typeof draft, view: string) {
  render(<Partners ctx={ctx} />);
  fireEvent.click(screen.getByRole("button", { name: view }));
}

describe("partners and agencies", () => {
  it("rejects an agency application with a passkey for exactly the reason typed, also in draft", async () => {
    await open(draft, "Agency applications");
    fireEvent.click(await screen.findByRole("button", { name: "Open Bright Talent" }));
    fireEvent.change(await screen.findByLabelText("Reason for rejecting (required)"), {
      target: { value: " Not   enough detail" },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Reject…" }));
    });
    expect(confirmPanel().getByText(/Reject the agency application of "Bright Talent"/)).toBeTruthy();
    expect(calls.some((c) => c.name === "reject")).toBe(false);
    await act(async () => {
      fireEvent.click(confirmPanel().getByRole("button", { name: "Approve with passkey" }));
    });
    expect(stepUps.at(-1)!.expect).toEqual({
      action: "agency.application.reject",
      target: "agency-application:a1",
      params: { reason: "Not enough detail" },
    });
    expect(calls.find((c) => c.name === "reject")!.args).toEqual(["a1", "Not enough detail", "grant-1"]);
  });

  it("approves an agency application through its passkey action, saying it creates no account or rate, and that the applicant is told by email", async () => {
    await open(active, "Agency applications");
    fireEvent.click(await screen.findByRole("button", { name: "Open Bright Talent" }));
    const approve = await screen.findByRole("button", { name: "Approve…" });
    await act(async () => {
      fireEvent.click(approve);
    });
    expect(stepUps[0]!.expect).toEqual({
      action: "agency.application.approve",
      target: "agency-application:a1",
    });
    expect(
      screen.getByText(
        /no account, no commission rate and no right to invoice yet. The applicant is told the decision by email/,
      ),
    ).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Approve with passkey" }));
    });
    expect(calls.find((c) => c.name === "approve")!.args).toEqual(["a1", "grant-1"]);
    expect(names().filter((n) => n === "application")).toHaveLength(2);
    expect(screen.getByText(/Nothing on these screens pays an agency/)).toBeTruthy();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("closes an agency only after saying what ends, for whom, and that no money moves", async () => {
    await open(draft, "Agencies");
    fireEvent.click(await screen.findByRole("button", { name: "Manage Bright Talent" }));
    const panel = within(screen.getByRole("region", { name: "Bright Talent" }));
    fireEvent.change(panel.getByLabelText("Note (required)"), { target: { value: "asked by email" } });
    await act(async () => {
      fireEvent.submit(panel.getByRole("button", { name: "Close the agency…" }).closest("form")!);
    });
    const words = confirmPanel();
    expect(
      words.getByText(
        /can never reopen; every partnership .* ends; .* signed out, but can sign in again .* No money moves: invoices already submitted stay reviewable/,
      ),
    ).toBeTruthy();
    expect(words.getByText('"agency_request"')).toBeTruthy();
    expect(names()).not.toContain("close");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm and send" }));
    });
    expect(calls.find((c) => c.name === "close")!.args).toEqual([
      "g1",
      { cause: "agency_request", note: "asked by email" },
      null,
    ]);
  });

  it("shows an unmarked agency as such and marks it only with a passkey, also in draft, after saying what changes", async () => {
    await open(draft, "Agencies");
    expect(await screen.findByText(/IN · active · Not classified/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Manage Bright Talent" }));
    const panel = within(screen.getByRole("region", { name: "Bright Talent" }));
    const mark = panel.getByRole("button", { name: "Mark as a test agency…" }) as HTMLButtonElement;
    expect(mark.disabled).toBe(true); // a reason first
    fireEvent.change(panel.getByLabelText(/Why it is real or a test/), { target: { value: " our demo " } });
    await act(async () => {
      fireEvent.click(mark);
    });
    expect(
      confirmPanel().getByText(
        /leave it and its creators out, and financial reports .* as test. Nothing else changes/,
      ),
    ).toBeTruthy();
    expect(stepUps[0]!.expect).toEqual({ action: "agency.classify", target: "agency:g1" });
    expect(names()).not.toContain("classify");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Approve with passkey" }));
    });
    expect(calls.find((c) => c.name === "classify")!.args).toEqual([
      "g1",
      { classification: "test", reason: "our demo" },
      "grant-1",
    ]);
  });

  it("releases exactly the items shown as releasable, with a passkey also in draft", async () => {
    const item = (donation_id: string, net_minor: number, refusal: string | null = null) => ({
      donation_id,
      affiliation_id: "f1",
      creator_name: "Tsukii",
      currency: "INR",
      net_minor,
      posted_at: "2026-12-10T10:00:00Z",
      ended_at: "2026-12-09T10:00:00Z",
      refusal,
    });
    const shown = [item("d2", 300), item("d1", 150), item("d3", 900, "payment_blocked")];
    answers.held = () => ok({ held: shown });
    answers.release = () => ok({ release_id: "r1", count: 2, net_minor: 450, currency: "INR" });
    await open(draft, "Agencies");
    fireEvent.click(await screen.findByRole("button", { name: "Manage Bright Talent" }));
    const held = within(await screen.findByRole("region", { name: "Held commission" }));
    expect(
      await held.findByText(/900.*|9\.00 INR.*a dispute or refund of the donation is still open/),
    ).toBeTruthy();
    const button = held.getByRole("button", { name: "Release 2 for Tsukii, 4.50 INR…" });
    expect(button.matches(":disabled")).toBe(true); // no reason yet
    fireEvent.change(held.getByLabelText("Reason for a release (required)"), {
      target: { value: " ended well " },
    });
    await act(async () => {
      fireEvent.click(button);
    });
    await screen.findByRole("region", { name: /Approve with your passkey/ });
    expect(stepUps[0]!.expect).toEqual({ action: "agency.commission.release", target: "agency:g1" });
    expect(names()).not.toContain("release");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Approve with|passkey/ }));
    });
    // sha256("d1:150\nd2:300"), as 0113 builds it
    const digest = createHash("sha256").update("d1:150\nd2:300").digest("hex");
    expect(await releaseDigest(shown.slice(0, 2) as never)).toBe(digest);
    expect(calls.find((c) => c.name === "release")!.args).toEqual([
      "g1",
      { donations: ["d2", "d1"], net_minor: 450, currency: "INR", digest, reason: "ended well" },
      "grant-1",
    ]);
    expect(await screen.findByText("Released 4.50 INR. Nothing was paid.")).toBeTruthy();
  });

  it("emails the owner invitation only after saying to whom", async () => {
    await open(active, "Agencies");
    fireEvent.click(await screen.findByRole("button", { name: "Manage Bright Talent" }));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Invite the owner…" }));
    });
    expect(stepUps[0]!.expect).toEqual({ action: "agency.owner.invite", target: "agency:g1" });
    expect(screen.getByText(/Email an owner invitation for the agency "Bright Talent"/)).toBeTruthy();
  });

  it("clears with a passkey and refuses with a plain confirmation, each with a note", async () => {
    await open(active, "Partnerships");
    fireEvent.click(await screen.findByRole("button", { name: "Open Bright Talent with Tsukii" }));
    const view = within(await screen.findByRole("region", { name: "Bright Talent with Tsukii" }));
    fireEvent.change(view.getByLabelText("Note (required)"), { target: { value: "checked" } });
    await act(async () => {
      fireEvent.click(view.getByRole("button", { name: "Refuse…" }));
    });
    expect(stepUps).toEqual([]); // refuse is not a passkey route
    expect(
      confirmPanel().getByText(/the agency sees the invitation as closed, with no reason given/),
    ).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    });
    await act(async () => {
      fireEvent.click(view.getByRole("button", { name: "Clear…" }));
    });
    expect(stepUps[0]!.expect).toEqual({
      action: "agency.affiliation.clear",
      target: "agency-affiliation:f1",
    });
  });

  it("sets a commission rate saying it pays nothing and changes nothing earlier; the break-even flag is not used", async () => {
    await open(draft, "Partnerships");
    fireEvent.click(await screen.findByRole("button", { name: "Open Bright Talent with Tsukii" }));
    const view = within(await screen.findByRole("region", { name: "Bright Talent with Tsukii" }));
    expect(await view.findByText(/5% from/)).toBeTruthy();
    expect(document.body.textContent).not.toMatch(/break.even/i); // waits for #316
    expect(view.getByText(/No ceiling is set yet, so the API refuses any new rate for now/)).toBeTruthy();
    fireEvent.change(view.getByLabelText("Commission rate (%)"), { target: { value: "7.5" } });
    fireEvent.change(view.getByLabelText("From (your local time)"), {
      target: { value: "2027-02-01T00:00" },
    });
    fireEvent.change(view.getByLabelText("Reason (required)"), { target: { value: "renegotiated" } });
    await act(async () => {
      fireEvent.submit(view.getByRole("button", { name: "Set the rate…" }).closest("form")!);
    });
    const words = confirmPanel();
    expect(
      words.getByText(
        /to 7.5% \(750 basis points\) .* Earlier rates, earlier earnings and invoices are not changed, and nothing is paid/,
      ),
    ).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm and send" }));
    });
    const sent = calls.find((c) => c.name === "setRate")!.args;
    expect(sent[0]).toBe("f1");
    expect(sent[1]).toEqual({
      rate_bp: 750,
      effective_from: new Date("2027-02-01T00:00").toISOString(),
      reason: "renegotiated",
    });
  });

  it("ends a partnership saying no commission is earned from now on and nothing earlier is cancelled", async () => {
    await open(active, "Partnerships");
    fireEvent.click(await screen.findByRole("button", { name: "Open Bright Talent with Tsukii" }));
    const view = within(await screen.findByRole("region", { name: "Bright Talent with Tsukii" }));
    await act(async () => {
      fireEvent.submit(view.getByRole("button", { name: "End the partnership…" }).closest("form")!);
    });
    expect(stepUps[0]!.expect).toEqual({
      action: "agency.affiliation.terminate",
      target: "agency-affiliation:f1",
    });
    expect(
      screen.getByText(
        /from now on it earns no commission .* nothing earned before is cancelled. No money moves/,
      ),
    ).toBeTruthy();
  });

  it("shows a new partner key once, hidden until asked for, and revokes only after asking", async () => {
    await open(active, "Partner API keys");
    fireEvent.change(await screen.findByLabelText("Partner (a-z, 0-9, _ or -)"), {
      target: { value: "StreamLabs" },
    });
    await act(async () => {
      fireEvent.submit(screen.getByRole("button", { name: "Create a key…" }).closest("form")!);
    });
    expect(stepUps[0]!.expect).toEqual({ action: "partner_key.create", target: "partner_key" });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Approve with passkey" }));
    });
    expect(calls.find((c) => c.name === "createKey")!.args).toEqual(["streamlabs", "grant-1"]);
    expect(screen.getByText("Partner API key. It will not be shown again.")).toBeTruthy();
    expect(document.body.textContent).not.toContain("a".repeat(64));
    expect(sessionStorage.length + localStorage.length).toBe(0);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Revoke hc_streamlab… of streamlabs" }));
    });
    expect(
      confirmPanel().getByText(
        /requests with it are refused from now on. The partner's other keys keep working/,
      ),
    ).toBeTruthy();
    expect(names()).not.toContain("revokeKey");
  });
});

describe("paging", () => {
  const many = (n: number, from: number) =>
    Array.from({ length: n }, (_, i) => ({ ...agency, id: `g${from + i}`, name: `Agency ${from + i}` }));

  it("reaches the agencies past the first 50, offering Next while a full page comes back", async () => {
    answers.agencies = (offset) => ok({ agencies: offset === 0 ? many(50, 0) : many(3, 50) });
    await open(draft, "Agencies");
    await screen.findByText("1-50");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Next" }));
    });
    expect(await screen.findByRole("button", { name: "Manage Agency 52" })).toBeTruthy();
    expect(calls.filter((c) => c.name === "agencies").map((c) => c.args)).toEqual([[0], [50]]);
    expect(screen.getByText("51-53")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Next" }).matches(":disabled")).toBe(true);
    expect(screen.getByRole("button", { name: "Previous" }).matches(":disabled")).toBe(false);
  });

  it("keeps the rows already shown when a page fails to load, labelled as the page they are, and retries it", async () => {
    let failNext = true;
    answers.agencies = (offset) =>
      offset === 0
        ? ok({ agencies: many(50, 0) })
        : failNext
          ? { ok: false, error: { kind: "network", error: "The API could not be reached" } }
          : ok({ agencies: many(3, 50) });
    await open(draft, "Agencies");
    await screen.findByText("1-50");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Next" }));
    });
    expect(await screen.findByRole("button", { name: "Try again" })).toBeTruthy();
    // The first page's rows stay, still labelled 1-50 (never as the page that failed).
    expect(screen.getByRole("button", { name: "Manage Agency 1" })).toBeTruthy();
    expect(screen.getByText("1-50")).toBeTruthy();
    expect(screen.queryByText("51-100")).toBeNull();
    failNext = false;
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    });
    expect(await screen.findByRole("button", { name: "Manage Agency 52" })).toBeTruthy();
    expect(screen.getByText("51-53")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  });

  it("pages applications by their total and partnerships by full pages, back to the start on a new filter", async () => {
    answers.applications = (_status, offset) =>
      ok({ applications: offset === 0 ? Array(50).fill(application) : [application], total: 51 });
    await open(draft, "Agency applications");
    expect(await screen.findByText("1-50 of 51")).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Next" }));
    });
    expect(await screen.findByText("51-51 of 51")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Show"), { target: { value: "all" } });
    await vi.waitFor(() => expect(calls.at(-1)!.args).toEqual(["all", 0]));
    cleanup();
    answers.affiliations = (_state, offset) =>
      ok({ affiliations: offset === 0 ? Array(50).fill(affiliation) : [] });
    await open(draft, "Partnerships");
    await screen.findByText("1-50");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Next" }));
    });
    expect(await screen.findByText("none")).toBeTruthy();
    expect(calls.filter((c) => c.name === "affiliations").at(-1)!.args).toEqual(["needs_admin_review", 50]);
  });
});
