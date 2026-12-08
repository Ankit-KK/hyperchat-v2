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
const ctx = { admin: "u1", recheck };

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
    invites: () => ok({ invites: [invite] }),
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

  it("with no clear answer reads again, says it may have gone through, and never resends", async () => {
    answers.reject = () => noAnswer;
    await openApplication();
    fireEvent.change(screen.getByLabelText("Reason (the applicant may be told)"), {
      target: { value: "Not a fit" },
    });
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
    expect(screen.getByText(/stops the earlier invitation link/)).toBeTruthy();
    expect(names()).not.toContain("invite");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Send it again" }));
    });
    expect(stepUps[0]!.expect).toEqual({ action: "application.invite", target: "application:s1" });
    expect(screen.getByText("Invitation link. It will not be shown again.")).toBeTruthy();
    expect(document.body.textContent).not.toContain("SECRET123");
    fireEvent.click(screen.getByRole("button", { name: "Show link" }));
    expect(document.body.textContent).toContain("SECRET123");
    expect(sessionStorage.length + localStorage.length).toBe(0);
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
