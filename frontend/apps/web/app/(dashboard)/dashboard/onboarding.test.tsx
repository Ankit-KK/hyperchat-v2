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
const ENDING = vi.hoisted(() => ["termination", "requestTermination", "withdrawTermination"]);
vi.mock("./creator-api", () => ({
  creatorApi: Object.fromEntries(
    [
      ...["creators", "onboarding", "access", "kyc", "acknowledgePan", "startKyc", "agency", "obsTokens"],
      ...ENDING,
    ].map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name, args });
        return answers[name]!(...args);
      },
    ]),
  ),
}));
// Their own tests: history-images.test.tsx.
vi.mock("./interactions", () => ({
  Interactions: ({ creator }: { creator: { name: string } }) => <p>history of {creator.name}</p>,
}));
vi.mock("./images", () => ({
  Images: ({ creator }: { creator: { name: string } }) => <p>images of {creator.name}</p>,
}));
vi.mock("./settings", () => ({
  SettingsView: ({ creator }: { creator: { name: string } }) => <p>settings of {creator.name}</p>,
}));
const { CreatorHome, KycReturn, PageLink } = await import("./onboarding");
const { googleConfirmUrl } = await import("./obs-links");

const HOME = "https://quicktestspace.site";
const wrap = (node: ReactNode, home: string | null = HOME) => (
  <PublicOriginProvider value={home}>{node}</PublicOriginProvider>
);
const names = () => calls.map((c) => c.name);
const row = (condition: string, state = "ok", blocking = false, detail: string | null = null) => ({
  condition,
  state,
  detail,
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
    row("kyc_approved", "missing", true, "owner_kyc_required"),
    row("background", "set", true, "validation_not_recorded"),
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
    access: () => ok({ access: "owner" }),
    kyc: () => ok(kyc()),
    agency: () => ok({ partnership: null }),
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
  await vi.waitFor(() => expect(names()).toEqual(expect.arrayContaining(["creators", "onboarding", "kyc"])));
  await act(async () => {}); // let the answers render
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

  it("says the steps are done but does not claim the page is ready unless the API says so", async () => {
    const done = { ...checklist("c1"), conditions: [row("application_approved"), row("kyc_approved")] };
    answers.onboarding = () => ok({ creators: [{ ...done, ready_for_activation: false }] });
    await home();
    expect(screen.getByText("Your steps are done. HyperChat still has to activate your page.")).toBeTruthy();
    expect(screen.queryByText("Everything is in place.")).toBeNull();
    cleanup();
    calls.length = 0;
    answers.onboarding = () => ok({ creators: [{ ...done, ready_for_activation: true }] });
    await home();
    expect(screen.getByText("Everything is in place.")).toBeTruthy();
  });

  it("switches between setup, interactions and images, marking the open section", async () => {
    await home();
    const nav = within(screen.getByRole("navigation", { name: "Dashboard sections" }));
    expect(nav.getByRole("button", { name: "Setup" }).getAttribute("aria-current")).toBe("page");
    fireEvent.click(nav.getByRole("button", { name: "Interactions" }));
    expect(screen.getByText("history of Tsukii")).toBeTruthy();
    expect(screen.queryByRole("region", { name: "Set up Tsukii" })).toBeNull();
    expect(nav.getByRole("button", { name: "Interactions" }).getAttribute("aria-current")).toBe("page");
    fireEvent.click(nav.getByRole("button", { name: "Images" }));
    expect(screen.getByText("images of Tsukii")).toBeTruthy();
    fireEvent.click(nav.getByRole("button", { name: "Settings" }));
    expect(screen.getByText("settings of Tsukii")).toBeTruthy();
  });

  it("shows nothing for a member without a checklist (403)", async () => {
    answers.onboarding = () =>
      fail(403, "Only a creator's owner or linked account has an onboarding checklist");
    await home();
    expect(screen.queryByText(/Only a creator's owner/)).toBeNull();
    expect(screen.queryByRole("region", { name: /Set up/ })).toBeNull();
  });
});

describe("whose turn a setup step is", () => {
  const YOURS = "Your step";
  const OWNERS = "The owner's step";
  const OURS = "Only HyperChat can do this";
  const SUPPORT = "Contact support";
  const PART = "Part of the identity check";
  const AGAIN = "Uploaded, upload again to validate";
  /** Shows one row to this account and returns it. */
  async function one(step: ReturnType<typeof row>, access: string | null = "owner") {
    answers.onboarding = () => ok({ creators: [{ ...checklist("c1"), conditions: [step] }] });
    answers.access = () => (access ? ok({ access }) : fail(503, "no"));
    await home();
    return within(within(screen.getByRole("region", { name: "Set up Tsukii" })).getByRole("listitem"));
  }

  // Every state and detail that backend/app/onboarding/checklist.py can answer for a step that is not done.
  it.each([
    ["application_approved", "missing", "submitted", OURS, OURS],
    ["application_approved", "missing", "legacy_unreviewed", OURS, OURS],
    ["application_approved", "missing", "no_application", OURS, OURS],
    ["application_approved", "missing", "rejected", SUPPORT, SUPPORT],
    ["invitation_accepted", "missing", "pending", "Not accepted yet", "Not accepted yet"],
    ["invitation_accepted", "missing", "expired", OURS, OURS],
    ["invitation_accepted", "missing", "revoked", OURS, OURS],
    ["invitation_accepted", "missing", "no_invitation", OURS, OURS],
    ["ownership_confirmed", "missing", "owner_not_invitee", OURS, OURS],
    ["ownership_confirmed", "missing", "owner_inactive", SUPPORT, SUPPORT],
    ["ownership_confirmed", "missing", "no_owner", SUPPORT, SUPPORT],
    ["kyc_approved", "missing", "owner_kyc_required", YOURS, OWNERS],
    ["kyc_approved", "missing", "no_owner", SUPPORT, SUPPORT],
    ["pan_policy", "missing", "kyc_not_approved", PART, PART],
    ["pan_policy", "missing", "pan_evidence_not_recorded", SUPPORT, SUPPORT],
    ["profile_picture", "missing", null, YOURS, YOURS],
    ["profile_picture", "missing", "legacy_path", YOURS, YOURS],
    ["profile_picture", "set", "validation_not_recorded", AGAIN, AGAIN],
    ["background", "missing", null, YOURS, YOURS],
    ["background", "missing", "legacy_path", YOURS, YOURS],
    ["background", "set", "validation_not_recorded", AGAIN, AGAIN],
    ["no_restriction", "blocked", "open_restriction", SUPPORT, SUPPORT],
    ["razorpay_account", "missing", "account_not_configured", OURS, OURS],
    ["lifecycle_eligible", "blocked", "restricted", SUPPORT, SUPPORT],
    ["lifecycle_eligible", "blocked", "no_owner", SUPPORT, SUPPORT],
    ["lifecycle_eligible", "blocked", "kyc_required", PART, PART],
    ["legal_accepted", "missing", "legal_acceptance_required", YOURS, OWNERS],
    ["legal_accepted", "missing", "no_owner", SUPPORT, SUPPORT],
  ])("%s / %s / %s", async (condition, state, detail, owner, linked) => {
    for (const [access, text] of [
      ["owner", owner],
      ["linked", linked],
    ] as const) {
      const step = await one(row(condition, state, true, detail), access);
      expect(step.getByText(text)).toBeTruthy();
      if (detail) expect(document.body.textContent).not.toContain(detail);
      cleanup();
      calls.length = 0;
    }
  });

  it.each([
    ["razorpay_account", "missing", "something_new"],
    ["razorpay_account", "missing", null],
    ["kyc_approved", "missing", null],
    ["profile_picture", "set", null],
    ["lifecycle_eligible", "blocked", "not_found"],
    ["kyc_approved", "a_new_state", "owner_kyc_required"],
    ["a_new_condition", "missing", "no_owner"],
  ])(
    "says only that the step is open when it does not know more: %s / %s / %s",
    async (condition, state, detail) => {
      const step = await one(row(condition, state, true, detail));
      expect(step.getByText("Open")).toBeTruthy();
      expect(step.queryByText(/Your step|HyperChat|support/)).toBeNull();
      expect(document.body.textContent).not.toMatch(/a_new|something_new|not_found/);
    },
  );

  it.each([["admin"], [null]])(
    "names the owner when the account's own part is not known (%s)",
    async (access) => {
      const step = await one(row("kyc_approved", "missing", true, "owner_kyc_required"), access);
      expect(step.getByText(OWNERS)).toBeTruthy();
      expect(step.queryByRole("link")).toBeNull();
    },
  );

  it.each([
    ["in_review", "owner", "Being reviewed"],
    ["in_review", "linked", OWNERS], // the answer is about the linked account's own check, not the owner's
    ["declined", "owner", YOURS],
  ])(
    "does not ask the owner for an identity check that is being reviewed (%s, %s)",
    async (state, access, text) => {
      answers.kyc = () => ok(kyc({ state }));
      const step = await one(row("kyc_approved", "missing", true, "owner_kyc_required"), access);
      expect(step.getByText(text)).toBeTruthy();
    },
  );

  it("keeps the words for a step that is done", async () => {
    expect(
      (await one(row("pan_policy", "payout_hold", false, "non_pan_kyc"))).getByText("Done, payouts on hold"),
    ).toBeTruthy();
    cleanup();
    calls.length = 0;
    expect((await one(row("pan_policy", "ok", false, "hold_cleared"))).getByText("Done")).toBeTruthy();
  });

  it("marks only a finished step as finished, whatever does not block", async () => {
    answers.onboarding = () =>
      ok({
        creators: [
          {
            ...checklist("c1"),
            conditions: [
              row("application_approved"),
              row("pan_policy", "missing", false, "kyc_not_approved"),
            ],
          },
        ],
      });
    await home();
    const [done, open] = within(screen.getByRole("region", { name: "Set up Tsukii" })).getAllByRole(
      "listitem",
    );
    expect(done!.querySelector("svg")).toBeTruthy();
    expect(open!.querySelector("svg")).toBeNull();
  });

  it("leads the owner to the identity check and to the pictures, and a linked account to the pictures only", async () => {
    await home();
    const setup = within(screen.getByRole("region", { name: "Set up Tsukii" }));
    const target = setup.getByRole("link", { name: "Go to the identity check" }).getAttribute("href")!;
    expect(document.querySelector(target)?.textContent).toBe("Identity verification");
    fireEvent.click(setup.getByRole("button", { name: "Open Images" }));
    expect(screen.getByText("images of Tsukii")).toBeTruthy();
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Images" }));
    cleanup();
    calls.length = 0;
    answers.access = () => ok({ access: "linked" });
    await home();
    expect(screen.queryByRole("link", { name: "Go to the identity check" })).toBeNull();
    expect(screen.getByRole("button", { name: "Open Images" })).toBeTruthy();
  });

  it("asks for the account's part of the shown creator only, and not once that creator is live", async () => {
    await home();
    expect(calls.filter((c) => c.name === "access").map((c) => c.args)).toEqual([["c1"]]);
    cleanup();
    calls.length = 0;
    answers.onboarding = () => ok({ creators: [checklist("c1", "active")] });
    await home();
    expect(names()).not.toContain("access");
  });
});

describe("the Account section", () => {
  const account = (
    <section aria-label="Account">
      <button type="button">Sign out</button>
    </section>
  );

  it("is its own entry in the navigation: not under Setup, shown when chosen, the same for every creator", async () => {
    answers.creators = () =>
      ok({
        is_admin: false,
        streamers: [
          { id: "c1", slug: "tsukii", name: "Tsukii" },
          { id: "c2", slug: "sensei", name: "Sensei" },
        ],
      });
    await home(<CreatorHome account={account} />);
    expect(screen.queryByRole("region", { name: "Account" })).toBeNull(); // Setup is shown, Account is not
    fireEvent.click(screen.getByRole("button", { name: "Account" }));
    expect(screen.getByRole("region", { name: "Account" })).toBeTruthy();
    expect(screen.queryByRole("region", { name: "Set up Tsukii" })).toBeNull();
    expect(screen.queryByLabelText("Creator page")).toBeNull(); // no creator switcher: Account is the person's
    fireEvent.click(screen.getByRole("button", { name: "Interactions" }));
    expect(screen.queryByRole("region", { name: "Account" })).toBeNull();
  });

  it.each([
    ["the creator pages are loading", () => new Promise<Result>(() => {})],
    ["the creator pages failed to load", () => fail(503, "Service unavailable")],
    ["the account has no creator page", () => ok({ is_admin: false, streamers: [] })],
  ])("keeps sign-out reachable while %s (there is no navigation then)", async (_case, answer) => {
    answers.creators = answer as () => Result;
    render(wrap(<CreatorHome account={account} />));
    await act(async () => {});
    expect(screen.queryByRole("navigation", { name: "Dashboard sections" })).toBeNull();
    expect(screen.getByRole("button", { name: "Sign out" })).toBeTruthy();
  });
});

describe("my page link (C10)", () => {
  const tsukii = { id: "c1", slug: "tsukii", name: "Tsukii" };
  it("copies the page address built from the configured public address, and says so", async () => {
    const writeText = vi.fn(async () => {});
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
    render(wrap(<PageLink creator={tsukii} />));
    expect(screen.getByText("quicktestspace.site/tsukii")).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Copy link to Tsukii's page" }));
    });
    expect(writeText).toHaveBeenCalledExactlyOnceWith("https://quicktestspace.site/tsukii");
    expect(screen.getByRole("status").textContent).toBe("Link to Tsukii's page copied.");
    // The button says it too, in words (its name keeps the visible word).
    expect(screen.getByRole("button", { name: "Copied: link to Tsukii's page" }).textContent).toBe("Copied");
  });

  it("shows the address to copy by hand when the clipboard is refused", async () => {
    vi.stubGlobal("navigator", {
      ...navigator,
      clipboard: { writeText: async () => Promise.reject(new Error("no")) },
    });
    render(wrap(<PageLink creator={tsukii} />));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Copy link to Tsukii's page" }));
    });
    expect((screen.getByLabelText(/Select and copy the page link/) as HTMLInputElement).value).toBe(
      "https://quicktestspace.site/tsukii",
    );
  });

  it("shows nothing on a host with no configured public address", () => {
    const { container } = render(wrap(<PageLink creator={tsukii} />, null));
    expect(container.textContent).toBe("");
  });
});

describe("Creator Terms and Privacy (W-3)", () => {
  it("links the website's Creator Terms and Privacy by the public host's address, in a new tab", async () => {
    await home();
    const card = within(screen.getByRole("region", { name: "Creator Terms and Privacy" }));
    expect(card.getByRole("link", { name: "Creator Terms" }).getAttribute("href")).toBe(
      `${HOME}/terms-and-conditions`,
    );
    expect(card.getByRole("link", { name: "Privacy" }).getAttribute("href")).toBe(`${HOME}/privacy-policy`);
    expect(card.getByRole("link", { name: "Privacy" }).getAttribute("target")).toBe("_blank");
  });

  it("records no acceptance on this card (the legal screen does that) and shows no policy text of its own", async () => {
    await home();
    expect(screen.queryByRole("button", { name: /Accept/ })).toBeNull();
    expect(screen.queryByRole("checkbox", { name: /Creator Terms/ })).toBeNull();
  });

  it("shows no card where the website's address is unknown", async () => {
    await home(<CreatorHome />, null);
    expect(screen.queryByRole("region", { name: "Creator Terms and Privacy" })).toBeNull();
  });
});

describe("your agency", () => {
  const partnership = (over: object = {}) => ({
    partnership: {
      agency_name: "Bright Talent",
      status: "active",
      accepted_at: "2026-12-01T10:00:00Z",
      terminated_at: null,
      ...over,
    },
  });

  it("shows nothing for a creator who did not join through an agency", async () => {
    await home();
    expect(screen.queryByRole("region", { name: "Your agency" })).toBeNull();
  });

  it("shows the agency, its status and dates, and no commission", async () => {
    answers.agency = () => ok(partnership({ status: "terminated", terminated_at: "2026-12-10T10:00:00Z" }));
    await home();
    const card = screen.getByRole("region", { name: "Your agency" });
    expect(card.textContent).toContain("Bright Talent · Ended by HyperChat");
    expect(card.textContent).toContain("accepted the partnership on 1 December 2026");
    expect(card.textContent).toContain("It ended on 10 December 2026");
    expect(card.textContent).not.toMatch(/commission|%/i);
    expect(calls.find((c) => c.name === "agency")!.args).toEqual(["c1"]);
  });

  const request = (state: string) => ({
    id: "t1",
    state,
    reason: null,
    created_at: "2026-12-05T10:00:00Z",
    closed_at: null,
  });
  const press = (name: string) =>
    act(async () => {
      fireEvent.click(screen.getByRole("button", { name }));
    });

  it("lets the owner ask to end the partnership in two steps, then withdraw", async () => {
    answers.agency = () => ok(partnership());
    answers.termination = () => ok({ request: null });
    await home();
    await press("Ask to end the partnership");
    expect(names()).not.toContain("requestTermination");
    expect(screen.getByText(/Your agency is not told/)).toBeTruthy();
    answers.requestTermination = () => ok({ request: request("open") });
    answers.termination = () => ok({ request: request("open") });
    await press("Send the request");
    expect(calls.find((c) => c.name === "requestTermination")!.args).toEqual(["c1", null]);
    expect(screen.getByText(/You asked on 5 December 2026/)).toBeTruthy();
    answers.withdrawTermination = () => ok({ id: "t1", state: "withdrawn" });
    answers.termination = () => ok({ request: request("withdrawn") });
    await press("Withdraw the request");
    expect(calls.find((c) => c.name === "withdrawTermination")!.args).toEqual(["c1"]);
    expect(screen.getByRole("button", { name: "Ask to end the partnership" })).toBeTruthy();
  });

  it("offers it neither to a linked account nor for a partnership that has ended", async () => {
    answers.agency = () => ok(partnership());
    answers.termination = () => ({
      ok: false,
      error: { kind: "http", status: 403, error: "Only the creator's owner can ask", code: "owner_only" },
    });
    await home();
    expect(screen.queryByRole("button", { name: /end the partnership/ })).toBeNull();
    expect(screen.queryByText(/Only the creator's owner/)).toBeNull();
    cleanup();
    calls.length = 0;
    answers.agency = () => ok(partnership({ status: "terminated", terminated_at: "2026-12-10T10:00:00Z" }));
    await home();
    expect(names()).not.toContain("termination");
  });

  it("says so when the agency cannot be read", async () => {
    answers.agency = () => ({
      ok: false,
      error: { kind: "http", status: 500, error: "Agency is unavailable" },
    });
    await home();
    expect(screen.getByText("Agency is unavailable")).toBeTruthy();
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

  it("asks for the tick and records the notice again even when one is current, and refuses a non-https address", async () => {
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
    const box = screen.getByLabelText("Only use PAN card for verification.") as HTMLInputElement;
    expect(box.checked).toBe(false); // a retry after a decline must not reuse an acknowledgement bound to that session
    expect(box.disabled).toBe(false);
    expect((screen.getByRole("button", { name: "Verify my identity" }) as HTMLButtonElement).disabled).toBe(
      true,
    );
    fireEvent.click(box);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Verify my identity" }));
    });
    expect(names().filter((n) => n === "acknowledgePan" || n === "startKyc")).toEqual([
      "acknowledgePan",
      "startKyc",
    ]);
    expect(assign).not.toHaveBeenCalled();
    expect(screen.getByText("Verification could not be started. Please try again.")).toBeTruthy();
  });

  it("shows the API's refusal and the state, with no start when the review is running", async () => {
    answers.kyc = () => ok(kyc({ state: "in_review", can_start: false }));
    await home();
    expect(
      within(screen.getByRole("region", { name: "Identity verification" })).getByText(/Being reviewed/),
    ).toBeTruthy();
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

describe("back from the Google confirmation of an OBS link", () => {
  const at = (result: string) =>
    window.history.replaceState(null, "", `/?keep=1&obs_link_confirm=${encodeURIComponent(result)}`);
  beforeEach(() => {
    vi.unstubAllGlobals(); // the real address
    answers.obsTokens = () => ok({ tokens: [] });
  });
  afterEach(() => window.history.replaceState(null, "", "/"));

  it.each([
    ["done", /Confirmed with Google.*within 5 minutes/],
    ["invalid_state", /expired or was started in another browser/],
    ["google_cancelled", /was cancelled/],
    ["auth_time_stale", /more than 5 minutes old. Sign out of Google/],
    ["auth_time_missing", /did not say when you signed in/],
    ["auth_time_invalid", /could not be read/],
    ["auth_time_in_future", /in the future/],
    ["not_the_owners_google_account", /not the Google account linked/],
    ["google_email_not_verified", /not verified with Google/],
    ["google_token_endpoint_unreachable", /Google could not confirm your sign-in/],
  ])("opens the OBS section and says what %s means, once", async (result, text) => {
    at(result);
    render(wrap(<CreatorHome />));
    await screen.findByText("No OBS link yet.");
    expect(screen.getByRole("button", { name: "OBS" }).getAttribute("aria-current")).toBe("page");
    expect(await screen.findByText(text)).toBeTruthy();
    expect(document.body.textContent).not.toContain("obs_link_confirm");
    const again = screen.queryByRole("link", { name: "Confirm with Google again for Tsukii" });
    expect(again?.getAttribute("href") ?? null).toBe(
      result === "auth_time_stale" ? googleConfirmUrl("c1") : null,
    );
    expect(window.location.search).toBe("?keep=1"); // a reload does not show it again
    fireEvent.click(screen.getByRole("button", { name: "Setup" }));
    expect(screen.queryByText(text)).toBeNull();
  });

  it.each(["<img src=x onerror=alert(1)>", "constructor", "call this number", ""])(
    "never shows an unknown value itself (%s)",
    async (result) => {
      at(result);
      render(wrap(<CreatorHome />));
      expect(await screen.findByText(/Google could not confirm your sign-in/)).toBeTruthy();
      if (result) expect(document.body.innerHTML).not.toContain(result);
      expect(document.querySelector("img")).toBeNull();
    },
  );

  it("without a result, opens Setup as before", async () => {
    await home();
    expect(screen.getByRole("button", { name: "Setup" }).getAttribute("aria-current")).toBe("page");
  });
});
