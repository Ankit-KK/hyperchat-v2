// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import axe from "axe-core";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PublicOriginProvider } from "../../../components/public-origin";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, (...args: unknown[]) => Result | Promise<Result>> = {};
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const fail = (status: number, error: string): Result => ({
  ok: false,
  error: { kind: "http", status, error, code: null },
});
vi.mock("./creator-api", () => ({
  creatorApi: Object.fromEntries(
    ["creators", "onboarding", "terms", "acceptTerms", "kyc", "acknowledgePan", "startKyc"].map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name, args });
        return answers[name]!(...args);
      },
    ]),
  ),
}));
const { CreatorHome, KycReturn } = await import("./onboarding");

const HOME = "https://quicktestspace.site";
const wrap = (node: ReactNode, home: string | null = HOME) => (
  <PublicOriginProvider value={home}>{node}</PublicOriginProvider>
);
const names = () => calls.map((c) => c.name);
const row = (condition: string, state = "ok", blocking = false) => ({
  condition,
  state,
  detail: null,
  blocking,
});
const checklist = (id: string, status = "pending") => ({
  streamer_id: id,
  slug: id,
  status,
  track: "standard",
  qualifies_for_auto_activation: true,
  ready_for_activation: false,
  conditions: [
    row("application_approved"),
    row("kyc_approved", "missing", true),
    row("background", "set", true),
  ],
});
const kyc = (over: object = {}) => ({
  approved: false,
  state: "none",
  owns_creator: true,
  available: true,
  can_start: true,
  pan_status: "not_approved",
  payout_hold: { held: false, reason: null, since: null },
  pan_acknowledgement: { text: "Only use PAN card for verification.", text_version: "v1", current: false },
  ...over,
});

const assign = vi.fn();
beforeEach(() => {
  calls.length = 0;
  assign.mockReset();
  vi.stubGlobal("location", { assign, origin: "https://dashboard.quicktestspace.site" });
  answers = {
    creators: () => ok({ is_admin: false, streamers: [{ id: "c1", slug: "tsukii", name: "Tsukii" }] }),
    onboarding: () => ok({ creators: [checklist("c1")] }),
    terms: () => ok({ current_version: "2026-07-03", accepted: false, is_admin: false }),
    acceptTerms: () => ok({ accepted: true, current_version: "2026-07-03" }),
    kyc: () => ok(kyc()),
    acknowledgePan: () => ok({}),
    startKyc: () =>
      ok({ session_id: "s", status: "Not Started", url: "https://verify.didit.me/session/abc" }),
  };
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function home(node: ReactNode = <CreatorHome />, origin: string | null = HOME) {
  render(wrap(node, origin));
  await screen.findByRole("heading", { name: "Creator Terms" });
}

describe("the creator home", () => {
  it("shows the setup checklist in the creator's words, and no switcher for one creator", async () => {
    await home();
    const setup = within(screen.getByRole("region", { name: "Set up Tsukii" }));
    expect(setup.getByText("2 steps left before your page goes live.")).toBeTruthy();
    expect(setup.getByText("Identity verified")).toBeTruthy();
    expect(setup.getByText("Uploaded, upload again to validate")).toBeTruthy();
    expect(screen.queryByLabelText("Creator page")).toBeNull();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("offers a switcher for several creators, and hides the checklist once a creator is live", async () => {
    answers.creators = () =>
      ok({
        is_admin: false,
        streamers: [
          { id: "c1", slug: "tsukii", name: "Tsukii" },
          { id: "c2", slug: "sensei", name: "Sensei" },
        ],
      });
    answers.onboarding = () => ok({ creators: [checklist("c1"), checklist("c2", "active")] });
    await home();
    expect(screen.getByRole("region", { name: "Set up Tsukii" })).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Creator page"), { target: { value: "c2" } });
    expect(screen.queryByRole("region", { name: "Set up Sensei" })).toBeNull(); // never Tsukii's rows under Sensei
    await vi.waitFor(() => expect(names().filter((n) => n === "onboarding")).toHaveLength(2));
    await vi.waitFor(() => expect(screen.queryByText("Loading your setup…")).toBeNull());
    expect(screen.queryByRole("region", { name: /Set up/ })).toBeNull();
  });

  it("shows nothing for a member without a checklist (403)", async () => {
    answers.onboarding = () =>
      fail(403, "Only a creator's owner or linked account has an onboarding checklist");
    await home();
    expect(screen.queryByText(/Only a creator's owner/)).toBeNull();
    expect(screen.queryByRole("region", { name: /Set up/ })).toBeNull();
  });
});

describe("Creator Terms (W-3)", () => {
  it("links the website's Creator Terms and Privacy by the public host's address, in a new tab", async () => {
    await home();
    const terms = within(screen.getByRole("region", { name: "Creator Terms" }));
    expect(terms.getByRole("link", { name: "Creator Terms" }).getAttribute("href")).toBe(
      `${HOME}/terms-and-conditions`,
    );
    expect(terms.getByRole("link", { name: "Privacy" }).getAttribute("href")).toBe(`${HOME}/privacy-policy`);
    expect(terms.getByRole("link", { name: "Privacy" }).getAttribute("target")).toBe("_blank");
  });

  it("records acceptance of the version the API names, only after the box is ticked", async () => {
    await home();
    const accept = screen.getByRole("button", { name: "Accept" }) as HTMLButtonElement;
    expect(accept.disabled).toBe(true);
    fireEvent.click(screen.getByLabelText(/I accept the Creator Terms/));
    await act(async () => {
      fireEvent.click(accept);
    });
    expect(calls.find((c) => c.name === "acceptTerms")!.args).toEqual(["2026-07-03"]);
    expect(screen.getByText("Accepted (version 2026-07-03).")).toBeTruthy();
  });

  it("asks for the terms again when the version changed (409)", async () => {
    answers.acceptTerms = () => fail(409, "Terms version is not current");
    await home();
    fireEvent.click(screen.getByLabelText(/I accept the Creator Terms/));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Accept" }));
    });
    expect(screen.getByText(/Terms version is not current/)).toBeTruthy();
    await vi.waitFor(() => expect(names().filter((n) => n === "terms")).toHaveLength(2));
  });

  it("offers no acceptance where the website's address is unknown", async () => {
    await home(<CreatorHome />, null);
    expect(screen.queryByRole("button", { name: "Accept" })).toBeNull();
    expect(screen.getByText(/cannot be opened from this address/)).toBeTruthy();
  });
});

describe("identity verification", () => {
  it("shows the API's PAN notice, records it, then opens the provider's page", async () => {
    await home();
    const box = screen.getByLabelText("Only use PAN card for verification.");
    const start = screen.getByRole("button", { name: "Verify my identity" }) as HTMLButtonElement;
    expect(start.disabled).toBe(true);
    fireEvent.click(box);
    fireEvent.click(start);
    fireEvent.click(start);
    await vi.waitFor(() => expect(assign).toHaveBeenCalledWith("https://verify.didit.me/session/abc"));
    expect(names().filter((n) => n === "acknowledgePan" || n === "startKyc")).toEqual([
      "acknowledgePan",
      "startKyc",
    ]);
  });

  it("does not record the notice again while it is current, and refuses a non-https provider address", async () => {
    answers.kyc = () =>
      ok(
        kyc({
          pan_acknowledgement: {
            text: "Only use PAN card for verification.",
            text_version: "v1",
            current: true,
          },
        }),
      );
    answers.startKyc = () => ok({ session_id: "s", status: "Not Started", url: "javascript:alert(1)" });
    await home();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Verify my identity" }));
    });
    expect(names()).not.toContain("acknowledgePan");
    expect(assign).not.toHaveBeenCalled();
    expect(screen.getByText("Verification could not be started. Please try again.")).toBeTruthy();
  });

  it("shows the API's refusal and the state, with no start when the review is running", async () => {
    answers.kyc = () => ok(kyc({ state: "in_review", can_start: false }));
    await home();
    expect(screen.getByText(/Being reviewed/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Verify my identity" })).toBeNull();
  });

  it("is hidden for an account that does not own the creator", async () => {
    answers.kyc = () => ok(kyc({ owns_creator: false }));
    await home();
    expect(screen.queryByRole("heading", { name: "Identity verification" })).toBeNull();
  });

  it("the return page only reads the state", async () => {
    answers.kyc = () => ok(kyc({ state: "in_progress" }));
    render(wrap(<KycReturn />));
    expect(await screen.findByText(/can take a few minutes/)).toBeTruthy();
    expect(names()).toEqual(["kyc"]);
    expect(screen.getByRole("link", { name: "Back to your dashboard" }).getAttribute("href")).toBe("/");
  });
});
