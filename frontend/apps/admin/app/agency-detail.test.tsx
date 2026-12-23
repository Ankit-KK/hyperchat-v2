// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, () => Result>;
vi.mock("../lib/admin", async (original) => ({
  ...(await original<typeof import("../lib/admin")>()),
  agencyDetail: Object.fromEntries(
    ["suspend", "reinstate", "margins", "warnings", "profile", "logo"].map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name, args });
        return answers[name]!();
      },
    ]),
  ),
}));
const { AgencyMargins, AgencyProfile, AgencyStatus, MarginWarnings } = await import("./agency-detail");

const ctx = { admin: "u1", enforcement: "draft", recheck: vi.fn() };
const agency = (status: string) => ({
  id: "g1",
  name: "Bright Talent",
  country_code: "IN",
  status,
  created_at: "2026-12-01T00:00:00Z",
  contact_email: "owner@example.invalid",
  owner_account_id: "u9",
  owner_last_login_at: null,
  owner_invite: "accepted",
  classification: null,
});
const guarded: unknown[] = [];
const guard = (async (expect: unknown, preview: unknown, send: (g: null) => Promise<Result>) => {
  guarded.push([expect, preview]);
  return send(null);
}) as never;
const run = (async (send: () => Promise<Result>) => (await send()).ok) as never;

beforeEach(() => {
  calls.length = 0;
  guarded.length = 0;
  answers = { suspend: () => ok({}), reinstate: () => ok({}) };
});
afterEach(cleanup);

async function submit(label: string, button: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value: "asked by email" } });
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: button }));
  });
}

describe("agency profile", () => {
  it("reads the profile on request and shows the agency's own text without making it a link", async () => {
    answers.profile = () =>
      ok({
        profile: {
          website: "https://bright.example",
          social_links: [],
          description: "We manage <b>creators</b>",
          contact: { name: "Asha", email: "asha@bright.example", phone: null },
          logo: { url: "https://store.example/l?sig=1", width: 1, height: 1, expires_in: 600 },
          updated_at: "2026-12-01T10:00:00Z",
        },
        changes: [{ at: "2026-12-02T10:00:00Z", fields: ["contact_email", "logo"] }],
      });
    answers.logo = () => ({ ok: false, error: { kind: "http", status: 503, error: "down", code: null } });
    render(<AgencyProfile agencyId="g1" ctx={ctx} />);
    expect(calls).toEqual([]);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Show the agency's profile" }));
    });
    expect(calls).toEqual([
      { name: "profile", args: ["g1"] },
      { name: "logo", args: ["g1"] },
    ]);
    expect(screen.getByText("Contact: Asha · asha@bright.example · no phone")).toBeTruthy();
    expect(screen.getByText("We manage <b>creators</b>")).toBeTruthy();
    expect(screen.getByText(/: contact email, logo$/)).toBeTruthy();
    expect(screen.queryByRole("img")).toBeNull(); // the logo failed: a retry, and the rest of the profile stays
    answers.logo = () => ok("data:image/webp;base64,AAAA");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    });
    expect(screen.getByRole("img", { name: "The agency's logo" }).getAttribute("src")).toBe(
      "data:image/webp;base64,AAAA",
    );
    expect(screen.queryByRole("link")).toBeNull();
    expect(document.body.innerHTML).not.toContain("store.example");
  });
});

describe("agency status", () => {
  it("suspends an active agency with the cause in the approval and the note in the request", async () => {
    render(<AgencyStatus agency={agency("active")} guard={guard} busy={false} run={run} who="x" />);
    await submit("Suspension note (required)", "Suspend the agency…");
    expect(guarded).toEqual([
      [{ action: "agency.suspend", target: "agency:g1" }, { cause: "agency_request" }],
    ]);
    expect(calls[0]!.args).toEqual(["g1", { cause: "agency_request", note: "asked by email" }, null]);
  });

  it("reinstates a suspended agency and offers nothing for a closed one", async () => {
    render(<AgencyStatus agency={agency("suspended")} guard={guard} busy={false} run={run} who="x" />);
    await submit("Reinstatement note (required)", "Reinstate the agency…");
    expect(calls[0]!.name).toBe("reinstate");
    expect(calls[0]!.args).toEqual(["g1", { note: "asked by email" }, null]);
    cleanup();
    const { container } = render(
      <AgencyStatus agency={agency("closed")} guard={guard} busy={false} run={run} who="x" />,
    );
    expect(container.innerHTML).toBe("");
  });
});

const warning = {
  agency_id: "g1",
  affiliation_id: "a1",
  warning: "margin_below_zero",
  rate_bp: 1000,
  fee_bp: 800,
  cost_bp: null,
  margin_bp: -200,
};

describe("margins and warnings", () => {
  it("reads margins only when asked and shows them per currency with the estimate said", async () => {
    answers.margins = () =>
      ok({
        warnings: [warning],
        partnerships: [
          {
            affiliation_id: "a1",
            currency: "INR",
            donations: 3,
            cost_unknown: 1,
            gross_minor: 100000,
            platform_minor: 10000,
            commission_minor: 5000,
            commission_held_minor: 1000,
            cost_minor: 2500,
            margin_minor: 2500,
          },
        ],
        summary: { inr_total: { net_margin_paise: 2500, loss_paise: 0 } },
      });
    render(<AgencyMargins agencyId="g1" ctx={ctx} />);
    expect(calls).toEqual([]);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Show commission margins" }));
    });
    expect(
      screen.getByText("margin below zero: commission 10%, platform fee 8%, cost unknown, margin -2%"),
    ).toBeTruthy();
    expect(screen.getByText(/1000.00 INR/)).toBeTruthy();
    expect(screen.getByText("50.00 INR (10.00 INR held)")).toBeTruthy();
    expect(screen.getAllByText("25.00 INR partial: 1 of 3 donation(s) without a known cost")).toHaveLength(2);
    expect(screen.getByText(/Partial: 1 donation\(s\) left out for unknown cost\./)).toBeTruthy();
    expect(screen.getByText(/Cost is an estimate/)).toBeTruthy();
  });

  it("never shows a zero cost or margin when no donation has a known cost", async () => {
    answers.margins = () =>
      ok({
        warnings: [],
        partnerships: [
          {
            affiliation_id: "a1",
            currency: "INR",
            donations: 2,
            cost_unknown: 2,
            gross_minor: 100000,
            platform_minor: 10000,
            commission_minor: 5000,
            commission_held_minor: 0,
            cost_minor: 0,
            margin_minor: 0,
          },
        ],
        summary: { inr_total: { net_margin_paise: 0, loss_paise: 0 } },
      });
    render(<AgencyMargins agencyId="g1" ctx={ctx} />);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Show commission margins" }));
    });
    expect(screen.getAllByText("unknown")).toHaveLength(2);
    expect(
      screen.getByText(
        "Net margin unknown: 2 donation(s) left out for unknown cost, and no donation has a known cost.",
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/(^|\s)0\.00 INR/)).toBeNull();
  });

  it("names the agency on each warning and offers a retry when the read fails", async () => {
    answers.warnings = () => ok({ warnings: [warning] });
    render(<MarginWarnings ctx={ctx} names={new Map([["g1", "Bright Talent"]])} />);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Show renegotiation warnings" }));
    });
    expect(screen.getByText("Bright Talent")).toBeTruthy();
    cleanup();
    answers.warnings = () => ({ ok: false, error: { kind: "http", status: 500, error: "boom", code: null } });
    render(<MarginWarnings ctx={ctx} names={new Map()} />);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Show renegotiation warnings" }));
    });
    expect(screen.getByRole("button", { name: "Try again" })).toBeTruthy();
  });
});
