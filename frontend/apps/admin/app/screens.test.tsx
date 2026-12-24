// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, (...args: unknown[]) => Result>;
const NAMES = [
  "applications",
  "application",
  "approve",
  "reject",
  "reopen",
  "note",
  "invite",
  "invites",
  "revokeInvite",
  "createInvite",
];
vi.mock("../lib/admin", async (original) => ({
  ...(await original<typeof import("../lib/admin")>()),
  admin: Object.fromEntries(
    NAMES.map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name, args });
        return answers[name]!(...args);
      },
    ]),
  ),
}));
// The step-up wrapper is tested on its own (lib/stepup.test.ts); here: what the screens pass it and do with its answer.
const stepUps: { expect: unknown }[] = [];
let stepUp: { action: string; target: string; params: Record<string, unknown> } | null = null;
vi.mock("../lib/stepup", () => ({
  withStepUp: async (args: {
    send: (g: string | null) => Promise<Result>;
    expect: unknown;
    approve: (a: unknown) => Promise<boolean>;
  }) => {
    stepUps.push({ expect: args.expect });
    if (!stepUp) return args.send(null);
    if (!(await args.approve(stepUp)))
      return {
        ok: false,
        error: {
          kind: "http",
          status: 403,
          error: "The action was not approved.",
          code: "step_up_not_approved",
        },
      };
    return args.send("grant-1");
  },
  grantHeaders: () => ({}),
}));
const { Applications } = await import("./applications");
const { Invites } = await import("./invites");

const application = {
  id: "s1",
  name: "Tsukii",
  email: "tsukii@example.invalid",
  mobile_number: "+91 90000 00000",
  youtube_channel: "youtube.com/@tsukii",
  instagram_handle: null,
  created_at: "2026-12-01T10:00:00Z",
  review_status: "submitted",
  reviewed_by: null,
  reviewed_at: null,
  rejection_reason: null,
  streamer_id: null,
  invite_id: null,
};
const detail = (over: object = {}, invite: object | null = null) => ({
  application: { ...application, ...over },
  events: [
    {
      action: "note",
      actor_user_id: "u1",
      note: "looks good",
      streamer_id: null,
      invite_id: null,
      created_at: "2026-12-02T10:00:00Z",
    },
  ],
  invite,
  invite_delivery: { status: null, auto_attempts: 0, last_failure: null },
});
const invite = {
  id: "i1",
  email: "new@example.invalid",
  role: "streamer",
  streamer_id: null,
  invited_by: "u1",
  created_at: "2026-12-01T10:00:00Z",
  expires_at: "2026-12-08T10:00:00Z",
  accepted_at: null,
  revoked_at: null,
  status: "pending",
};
const noAnswer: Result = { ok: false, error: { kind: "network", error: "The API could not be reached" } };
const mfa: Result = {
  ok: false,
  error: {
    kind: "http",
    status: 403,
    error: "Verify with your passkey to continue",
    code: null,
    reason: "mfa_required",
  },
};
const names = () => calls.map((c) => c.name);
const recheck = vi.fn();
const ctx = { admin: "u1", enforcement: "active", recheck };

beforeEach(() => {
  calls.length = 0;
  stepUps.length = 0;
  stepUp = null;
  recheck.mockClear();
  sessionStorage.clear();
  localStorage.clear();
  answers = {
    applications: () => ok({ applications: [application], total: 1 }),
    application: () => ok(detail()),
    approve: () => ok(detail({ review_status: "approved" })),
    reject: () => ok(detail({ review_status: "rejected" })),
    reopen: () => ok(detail()),
    note: () => ok(detail()),
    invite: () => ok({ invite_id: "i9", expires_at: "2026-12-15T10:00:00Z", replaced_invites: 0 }),
    invites: () => ok({ invites: [invite], total: 1 }),
    revokeInvite: () => ok({ success: true }),
    createInvite: () => ok({ invite_id: "i2", expires_at: "2026-12-15T10:00:00Z" }),
  };
});
afterEach(cleanup);

async function openApplication() {
  render(<Applications ctx={ctx} />);
  fireEvent.click(await screen.findByRole("button", { name: "Open Tsukii's application" }));
  await screen.findByRole("heading", { name: "Tsukii" });
}

describe("applications", () => {
  it("lists and opens an application without putting applicant data in the URL or storage", async () => {
    const href = window.location.href;
    await openApplication();
    expect(screen.getByText("+91 90000 00000")).toBeTruthy();
    expect(screen.getByText(/looks good/)).toBeTruthy();
    expect(window.location.href).toBe(href);
    expect(sessionStorage.length + localStorage.length).toBe(0);
    expect(calls.find((c) => c.name === "applications")!.args).toEqual(["submitted", 0]);
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("approves after showing what will happen and to whom, then reads everything again", async () => {
    stepUp = {
      action: "application.approve",
      target: "application:s1",
      params: {
        slug: "tsukii",
        name: "Tsukii",
        razorpay_account: "primary",
        email: "tsukii@example.invalid",
      },
    };
    await openApplication();
    fireEvent.change(screen.getByLabelText("Page address (slug)"), { target: { value: "tsukii" } });
    await act(async () => {
      fireEvent.submit(screen.getByRole("button", { name: "Approve…" }).closest("form")!);
    });
    const panel = within(screen.getByRole("region", { name: "Approve with your passkey" }));
    expect(
      panel.getByText(/create the creator "Tsukii" at \/tsukii .* for the applicant tsukii@example.invalid/),
    ).toBeTruthy();
    expect(panel.getByText('"primary"')).toBeTruthy(); // the exact values beside the words
    expect(names()).not.toContain("approve");
    const reads = names().filter((n) => n === "application").length;
    await act(async () => {
      fireEvent.click(panel.getByRole("button", { name: "Approve with passkey" }));
    });
    expect(stepUps[0]!.expect).toEqual({ action: "application.approve", target: "application:s1" });
    expect(calls.find((c) => c.name === "approve")!.args).toEqual([
      "s1",
      { slug: "tsukii", name: "Tsukii" },
      "grant-1",
    ]);
    expect(names().filter((n) => n === "application").length).toBe(reads + 1); // read back, never assumed
    expect(screen.getByText(/Approved/)).toBeTruthy();
  });

  it("sends nothing when the approval is cancelled", async () => {
    stepUp = {
      action: "application.approve",
      target: "application:s1",
      params: { slug: "x", name: "x", razorpay_account: "primary", email: "e" },
    };
    await openApplication();
    fireEvent.change(screen.getByLabelText("Page address (slug)"), { target: { value: "x" } });
    await act(async () => {
      fireEvent.submit(screen.getByRole("button", { name: "Approve…" }).closest("form")!);
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    });
    expect(names()).not.toContain("approve");
    expect(screen.getByText("The action was not approved.")).toBeTruthy();
  });

  it("rejects with a passkey for exactly the reason typed, also while enforcement is draft", async () => {
    stepUp = {
      action: "application.reject",
      target: "application:s1",
      params: { email: "tsukii@example.invalid", reason: "Not a fit", reviewed_at_us: null },
    };
    await openApplication();
    fireEvent.change(screen.getByLabelText("Reason (the applicant may be told)"), {
      target: { value: "  Not   a fit " },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    });
    expect(names()).not.toContain("reject");
    const panel = within(screen.getByRole("region", { name: "Approve with your passkey" }));
    expect(panel.getByText(/Reject the creator application of "Tsukii" .* Reason: Not a fit/)).toBeTruthy();
    await act(async () => {
      fireEvent.click(panel.getByRole("button", { name: "Approve with passkey" }));
    });
    expect(stepUps.at(-1)!.expect).toEqual({
      action: "application.reject",
      target: "application:s1",
      params: { reason: "Not a fit" },
    });
    expect(calls.find((c) => c.name === "reject")!.args).toEqual(["s1", "Not a fit", "grant-1"]);
  });

  it("with no clear answer reads again, says it may have gone through, and never resends", async () => {
    answers.reject = () => noAnswer;
    await openApplication();
    const reason = screen.getByLabelText("Reason (the applicant may be told)") as HTMLTextAreaElement;
    expect(reason.maxLength).toBe(500); // the API's ApplicationReject limit; notes keep 2000
    const note = screen.getByLabelText(
      "Note (admins only; never shown to the applicant)",
    ) as HTMLTextAreaElement;
    expect(note.maxLength).toBe(2000);
    fireEvent.change(reason, { target: { value: "Not a fit" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    });
    expect(screen.getByText(/It may have gone through/)).toBeTruthy();
    expect(names().filter((n) => n === "reject")).toHaveLength(1);
    expect(names().filter((n) => n === "application").length).toBeGreaterThanOrEqual(2);
  });

  it("sends the administrator back to the passkey step on mfa_required, not to an error", async () => {
    answers.note = () => mfa;
    await openApplication();
    fireEvent.change(screen.getByLabelText("Note (admins only; never shown to the applicant)"), {
      target: { value: "x" },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Add note" }));
    });
    expect(recheck).toHaveBeenCalled();
    expect(screen.queryByText(/Verify with your passkey to continue/)).toBeNull();
  });

  it("goes back to sign-in when the session is lost", async () => {
    answers.applications = () => ({
      ok: false,
      error: { kind: "unauthorized", status: 401, error: "Not signed in", code: null },
    });
    render(<Applications ctx={ctx} />);
    await vi.waitFor(() => expect(recheck).toHaveBeenCalled());
  });

  it("asks before sending an invitation again, and keeps a returned link hidden until asked for", async () => {
    answers.application = () =>
      ok(
        detail(
          { review_status: "approved" },
          {
            id: "i0",
            expires_at: "2026-12-10T00:00:00Z",
            accepted_at: null,
            revoked_at: null,
            accepted_user_id: null,
          },
        ),
      );
    answers.invite = () =>
      ok({
        invite_id: "i9",
        expires_at: "x",
        replaced_invites: 1,
        accept_url: "https://auth.example/invite?token=SECRET123",
      });
    await openApplication();
    fireEvent.click(screen.getByRole("button", { name: "Send the invitation again…" }));
    expect(screen.getByText(/to tsukii@example.invalid stops the earlier invitation link/)).toBeTruthy();
    expect(names()).not.toContain("invite");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Send it again to tsukii@example.invalid" }));
    });
    expect(stepUps).toEqual([]); // Q3: the invitation never needs a passkey
    expect(calls.find((c) => c.name === "invite")!.args).toEqual(["s1", null]);
    expect(screen.getByText("Invitation link. It will not be shown again.")).toBeTruthy();
    expect(document.body.textContent).not.toContain("SECRET123");
    fireEvent.click(screen.getByRole("button", { name: "Show link" }));
    expect(document.body.textContent).toContain("SECRET123");
    expect(sessionStorage.length + localStorage.length).toBe(0);
  });
});

describe("paged lists", () => {
  it("asks applications for the second page with offset 50, by the API's total", async () => {
    answers.applications = (_s, offset) =>
      ok({ applications: Array(offset === 0 ? 50 : 1).fill(application), total: 51 });
    render(<Applications ctx={ctx} />);
    expect(await screen.findByText("1-50 of 51")).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Next" }));
    });
    expect(await screen.findByText("51-51 of 51")).toBeTruthy();
    expect(calls.filter((c) => c.name === "applications").map((c) => c.args)).toEqual([
      ["submitted", 0],
      ["submitted", 50],
    ]);
  });

  it("pages invitations past 50 by the API's total, and starts a new filter on its first page", async () => {
    answers.invites = (_s, offset) =>
      ok({
        invites: Array.from({ length: offset === 0 ? 50 : 1 }, (_, n) => ({
          ...invite,
          id: `i${Number(offset) + n}`,
        })),
        total: 51,
      });
    render(<Invites ctx={ctx} />);
    expect(await screen.findByText("1-50 of 51")).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Next" }));
    });
    expect(await screen.findByText("51-51 of 51")).toBeTruthy();
    await act(async () => {
      fireEvent.change(screen.getByLabelText("Show"), { target: { value: "all" } });
    });
    expect(await screen.findByText("1-50 of 51")).toBeTruthy();
    expect(calls.filter((c) => c.name === "invites").map((c) => c.args)).toEqual([
      ["pending", 0],
      ["pending", 50],
      ["all", 0],
    ]);
  });
});

describe("invitations", () => {
  it("revokes an invitation only after asking, then reads the list again", async () => {
    render(<Invites ctx={ctx} />);
    fireEvent.click(
      await screen.findByRole("button", { name: "Revoke the invitation for new@example.invalid" }),
    );
    expect(screen.getByText(/stops this invitation link at once/)).toBeTruthy();
    expect(names()).not.toContain("revokeInvite");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Revoke this invitation" }));
    });
    expect(calls.find((c) => c.name === "revokeInvite")!.args).toEqual(["i1"]);
    expect(names().filter((n) => n === "invites")).toHaveLength(2);
  });

  it("invites an administrator through a passkey approval of exactly that", async () => {
    stepUp = {
      action: "admin.invite",
      target: "invite",
      params: { email: "boss@example.invalid", role: "admin", streamer_id: null },
    };
    render(<Invites ctx={ctx} />);
    await screen.findByText("new@example.invalid");
    fireEvent.change(screen.getByLabelText("Email"), { target: { value: "boss@example.invalid" } });
    fireEvent.change(screen.getByLabelText("Account"), { target: { value: "admin" } });
    await act(async () => {
      fireEvent.submit(screen.getByRole("button", { name: "Send invitation…" }).closest("form")!);
    });
    expect(screen.getByText(/Invite boss@example.invalid as an ADMINISTRATOR/)).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Approve with passkey" }));
    });
    expect(stepUps[0]!.expect).toEqual({ action: "admin.invite", target: "invite" });
    expect(calls.find((c) => c.name === "createInvite")!.args).toEqual([
      { email: "boss@example.invalid", role: "admin", streamer_id: null },
      "grant-1",
    ]);
    expect(names().filter((n) => n === "invites")).toHaveLength(2);
  });
});

describe("while passkey enforcement is not active (draft)", () => {
  const draft = { ...ctx, enforcement: "draft" };

  it("confirms an approval in plain words with the values about to be sent, says no passkey is used, then sends once", async () => {
    stepUp = { action: "application.approve", target: "application:s1", params: {} }; // never reached in draft
    render(<Applications ctx={draft} />);
    fireEvent.click(await screen.findByRole("button", { name: "Open Tsukii's application" }));
    await screen.findByRole("heading", { name: "Tsukii" });
    expect(screen.getByText(/You confirm the exact values first/)).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Page address (slug)"), { target: { value: "tsukii" } });
    await act(async () => {
      fireEvent.submit(screen.getByRole("button", { name: "Approve…" }).closest("form")!);
    });
    const panel = within(screen.getByRole("region", { name: "Confirm this change" }));
    expect(
      panel.getByText(/create the creator "Tsukii" at \/tsukii .* for the applicant tsukii@example.invalid/),
    ).toBeTruthy();
    expect(panel.getByText(/No passkey is used yet/)).toBeTruthy();
    expect(names()).not.toContain("approve");
    await act(async () => {
      fireEvent.click(panel.getByRole("button", { name: "Confirm and send" }));
    });
    expect(stepUps).toEqual([]);
    expect(calls.filter((c) => c.name === "approve").map((c) => c.args)).toEqual([
      ["s1", { slug: "tsukii", name: "Tsukii" }, null],
    ]);
  });

  it("sends nothing when the confirmation is cancelled", async () => {
    answers.application = () => ok(detail({ review_status: "rejected", rejection_reason: "no" }));
    render(<Applications ctx={draft} />);
    fireEvent.click(await screen.findByRole("button", { name: "Open Tsukii's application" }));
    const reopen = await screen.findByRole("button", { name: "Reopen for review" });
    await act(async () => {
      fireEvent.click(reopen);
    });
    expect(screen.getByText("Reopen this rejected application, so it can be reviewed again.")).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    });
    expect(names()).not.toContain("reopen");
    expect(screen.getByText("The change was not confirmed.")).toBeTruthy();
  });

  it("confirms an administrator invitation first, but not a plain creator-account one", async () => {
    render(<Invites ctx={draft} />);
    await screen.findByText("new@example.invalid");
    expect(screen.getByText(/is confirmed first \(passkey approval is not switched on yet\)/)).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Email"), { target: { value: "Boss@Example.invalid" } });
    fireEvent.change(screen.getByLabelText("Account"), { target: { value: "admin" } });
    await act(async () => {
      fireEvent.submit(screen.getByRole("button", { name: "Send invitation…" }).closest("form")!);
    });
    expect(screen.getByText(/Invite boss@example.invalid as an ADMINISTRATOR/)).toBeTruthy();
    expect(names()).not.toContain("createInvite");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm and send" }));
    });
    expect(calls.filter((c) => c.name === "createInvite")).toHaveLength(1);
    fireEvent.change(screen.getByLabelText("Account"), { target: { value: "streamer" } });
    fireEvent.change(screen.getByLabelText("Email"), { target: { value: "plain@example.invalid" } });
    await act(async () => {
      fireEvent.submit(screen.getByRole("button", { name: "Send invitation…" }).closest("form")!);
    });
    expect(screen.queryByRole("region", { name: "Confirm this change" })).toBeNull();
    expect(calls.filter((c) => c.name === "createInvite").map((c) => c.args[1])).toEqual([null, null]);
  });
});

describe("failed reads", () => {
  it("say they could not be loaded, never that a change may have gone through, and retry on request", async () => {
    answers.applications = () => noAnswer;
    render(<Applications ctx={ctx} />);
    expect(await screen.findByText("Could not be loaded. Try again.")).toBeTruthy();
    expect(screen.queryByText(/gone through/)).toBeNull();
    answers.applications = () => ok({ applications: [application], total: 1 });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    });
    expect(await screen.findByRole("button", { name: "Open Tsukii's application" })).toBeTruthy();
    expect(screen.queryByText("Could not be loaded. Try again.")).toBeNull();
  });

  it("covers one application and the invitations too", async () => {
    answers.application = () => noAnswer;
    render(<Applications ctx={ctx} />);
    fireEvent.click(await screen.findByRole("button", { name: "Open Tsukii's application" }));
    expect(await screen.findByText("Could not be loaded. Try again.")).toBeTruthy();
    cleanup();
    answers.invites = () => noAnswer;
    render(<Invites ctx={ctx} />);
    expect(await screen.findByText("Could not be loaded. Try again.")).toBeTruthy();
    expect(screen.queryByText(/gone through/)).toBeNull();
  });
});
